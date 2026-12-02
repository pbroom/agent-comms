"""Ownership C3-2b-6: supervised steering, driven only by tests through the session host's test-only seam
(`SessionHost(supervision=...)`, with `Supervision.steers`). DESIGN_NOTES "Ownership C3-2b-6: supervised steering
(test-driven only)".

REAL processes and REAL signals (macOS): the shims are this test's own children (through `shimlaunch.launch`); the
CLI is tests/stand_in_claude.py installed as `claude` (or tests/stand_in_codex.py as `codex`). Nothing is signalled
but through its own handle. Every wait is bounded; every shim is let go and reaped through its handle in the
fixture's `finally` (test_supervised_launch's `Sup.cleanup`)."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import node_groups, shimlaunch   # noqa: E402
from agent_comms.node_sessions import SessionRunner   # noqa: E402
from agent_comms.providers import claude   # noqa: E402
from agent_comms.session_host import SessionHost, SupervisedView   # noqa: E402

from conftest import PROJECT   # noqa: E402
from test_supervised_launch import SID, WAIT, host_config, install_stand_in, sup, wait_for  # noqa: E402,F401

STOPPING, HELD = node_groups.Groups.STOPPING, node_groups.Groups.HELD
S = "5e7e7e7e-0000-4000-8000-000000000005"
STAND_IN_VERSION = "2.1.330-stand-in"


class SteerWorld:
    """One supervised Claude session (SID, a real shim, the stand-in CLI) through the seam with its steering on, a
    real SessionRunner around it (no hub: its report queue, `pending`, keeps what it would report), the node's write
    authority granted. `step()` is one pass as the loop makes it."""

    def __init__(self, sup, tmp: Path, monkeypatch, grace: float = 1):
        monkeypatch.setattr(claude, "VERIFIED", frozenset({STAND_IN_VERSION}))
        monkeypatch.setattr(claude, "STEER_MODES", {STAND_IN_VERSION: claude.NEXT_TURN})
        self.sup = sup
        sup.supervision.steers = True
        self.config = host_config(tmp, install_stand_in(tmp / "bin"), kill_grace=grace)
        # (Q6) no numeric signal or probe may reach a supervised process: the host's own numeric calls, spied on
        self.numeric: list = []
        self.host = SessionHost(self.config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=grace,
                                group_alive=lambda pid: self.numeric.append(("probe", pid)) or True,
                                signal_group=lambda pid, sig: self.numeric.append(("signal", pid, sig)),
                                probe=lambda pid, start: self.numeric.append(("probe", pid)) or "alive")
        self.grace = grace
        self.runner = SessionRunner(None, self.config, sup.log_dir, host=self.host)
        self.runner.hub_features, self.runner.features_known = {"steer", "held"}, True
        # the checkpoint of a held end goes to its own sender (`_checkpoint`), never into the report queue: recorded
        # here, in order with what is reported (no hub)
        self.checkpoints: list = []
        self.runner._checkpoint = lambda e, ident=None: self.checkpoints.append((e, len(self.runner.pending)))
        self.host.steer_authority = lambda s: True
        self.host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
        self.n = 0

    @property
    def s(self):
        return self.host.sessions[SID]

    def send(self, text: str) -> str:
        self.n += 1
        return self.host.send(SID, text, message_id=str(self.n))

    def step(self, tick: bool = True) -> None:
        if tick:
            self.host.prefetch_final_reads()
            with self.runner.lock:
                self.runner._emit(self.host.tick())
        self.runner._launch_phase()

    def until(self, cond, tick: bool = True, timeout: float = WAIT) -> bool:
        deadline = time.monotonic() + timeout
        while not cond():
            if time.monotonic() >= deadline:
                return False
            self.step(tick)
            time.sleep(0.02)
        return True

    def reported(self, kind: str, n: int | None = None) -> list[dict]:
        return [e for sid, e in self.runner.pending if sid == SID and e["kind"] == kind
                and (n is None or e.get("message") == n)]

    def in_turn(self, mid: str) -> None:
        """N (`mid`) in flight in its own proved bracket, supervised: the CLI's `init` read, `steer` advertised."""
        assert self.until(lambda: self.s.launch is not None and self.s.in_flight is not None
                          and self.s.in_flight.id == mid and "steer" in self.host.modes(SID)), \
            (self.s.launch, self.s.in_flight, self.host.modes(SID) if self.s.child is not None else None)
        assert isinstance(self.s.child, SupervisedView) and self.s.supervised

    def offer(self, mid: str, text: str = "change of plan") -> None:
        assert self.host.steer_offer(SID, mid, S, text, authorized=True) is None
        assert self.s.steer is not None, "a slot for the supervised session"


@pytest.fixture
def sw(sup, tmp_path, monkeypatch):
    return SteerWorld(sup, tmp_path, monkeypatch)


# ---------------------------------------------------------------- Q7: both providers' native outcomes, supervised


def test_claude_in_turn_the_steer_folded_into_ns_tool_call_is_answered_in_its_result(sw):
    """Claude's first evidence shape, through a real shim: S written whole while N runs a tool call is taken at that
    tool boundary, and N's own result lists [N, S]: `in_turn`. Nothing is stopped; the checkout stays live."""
    sw.send("sleep 2 a long turn")
    sw.in_turn("1")
    sw.offer("1")
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N ended"
    [end] = sw.reported("turn_ended", 1)
    assert end["ok"] and "STEERED: CHANGE OF PLAN" in end["text"], end
    assert end["steer"] == {"outcome": "in_turn", "why": "answered"}, end
    assert sw.s.stopping_since is None and sw.host.groups.state(sw.s.launch.token) not in (STOPPING, HELD)


def test_claude_held_n_then_ss_own_turn_is_next_turn_with_ns_native_end_kept(sw):
    """Claude's second evidence shape: S written whole while N thinks (no tool call) runs as its own turn after N's
    result. N's native end is HELD (the checkpoint `held` reported once, N still in flight), then S's own turn ends
    and N is published with its native result and S `next_turn`, S's result kept apart. Nothing is stopped."""
    sw.send("think 1.5 a long turn")
    sw.in_turn("1")
    sw.offer("1")
    assert sw.until(lambda: sw.checkpoints), "N's end held while S is unresolved: its checkpoint"
    [(held, before)] = sw.checkpoints
    assert held.kind == "held" and held.message_id == "1" and held.ok
    assert not [e for _, e in sw.runner.pending[:before] if e["kind"] == "turn_ended"], "the checkpoint before N's end"
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N published once S's own turn ended"
    assert len(sw.checkpoints) == 1, "the checkpoint went once"
    [end] = sw.reported("turn_ended", 1)
    assert end["ok"] and end["steer"]["outcome"] == "next_turn" and end["steer"]["why"] == "own_turn", end
    assert "CHANGE OF PLAN" in end["steer"]["result"]["text"] and "CHANGE OF PLAN" not in end["text"], end
    assert sw.s.stopping_since is None


# ---------------------------------------------------------------- Q1 to Q3: a held end's cut, the watchdog, the grace


def test_q3_the_watchdog_cuts_a_held_end_while_the_loop_stalls_and_the_shim_gives_its_full_grace(sw, tmp_path):
    """(Q1, Q3, Q7) N's end is held and S's own turn runs (a tool call held open); the CLI ignores SIGTERM. The node's
    write authority goes, and from then on the LOOP IS STALLED: only the deadline watchdog's calls run
    (`steer_deadlines`, `kill_due`). The watchdog makes the held end's cut, by command: the checkout fenced on the
    launch's token, the intent clock set, stdin cut off, TERM asked. KILL is owed only once the grace from that intent
    is over, and the shim sends none before ITS OWN first TERM attempt plus the grace (measured from the CLI's own
    record of the SIGTERM it got, against the moment its group is independently seen gone). N is published by the
    watchdog with its native result and S `next_turn` (its own turn cut), within 2 x kill grace of the commit, while the
    loop is still stalled. No numeric signal or probe was ever made."""
    terms, hold = tmp_path / "terms", tmp_path / "s-hold"
    sw.send(f"think 1 ignore-term {terms} n")
    sw.in_turn("1")
    sw.offer("1", text=f"hold {hold} s")
    assert sw.until(lambda: sw.checkpoints and sw.s.held is not None and sw.s.held.s_turn), "N held; S's turn runs"
    s, la = sw.s, sw.s.launch
    pgid = la.handle.cli_pid
    sw.host.steer_authority = lambda sess: False        # the node's write authority is gone: the cut is due
    out: list = []
    sw.host.steer_deadlines(into=out, watchdog=True)    # (the loop is stalled from here: the watchdog's calls only)
    committed = time.monotonic()
    assert s.stopping_since is not None and s.child.cut, "the cut: intent clock set, stdin cut off"
    assert sw.host.groups.state(la.token) == STOPPING, "fenced on the launch's token"
    assert s.held is not None and s.held.fenced_at is not None and s.held.decided["why"] == "own_turn_cut"
    gone_at = None
    while time.monotonic() < committed + WAIT:
        sw.host.kill_due()
        sw.host.steer_deadlines(into=out, watchdog=True)
        if gone_at is None and node_groups.group_members(pgid) == ():
            gone_at = time.time()
        if gone_at is not None and any(e.kind == "turn_ended" and e.message_id == "1" for e in out):
            break
        time.sleep(0.02)
    assert gone_at is not None, "the group went (seen by an independent listing)"
    first_term = float(terms.read_text().split()[0])
    assert gone_at - first_term >= sw.grace - 0.05, ("no KILL before the shim's own TERM attempt plus the grace",
                                                     gone_at - first_term)
    assert s.killed, "KILL was owed and asked by command once the grace from the intent was over"
    ends = [e for e in out if e.kind == "turn_ended" and e.message_id == "1"]
    assert len(ends) == 1, ([(e.kind, e.message_id) for e in out], s.held, s.stopping_since, gone_at)
    [end] = ends
    assert end.ok and end.steer["outcome"] == "next_turn" and end.steer["why"] == "own_turn_cut", end
    assert time.monotonic() - committed <= 2 * sw.grace + 1.0, "published within 2 x kill grace of the commit"
    assert sw.numeric == [], sw.numeric
    hold.write_text("")


class _Busy:
    """The registry's lock held by another thread (as an ordinary spawn holds it across process creation), until
    `free()`."""

    def __init__(self, groups):
        import threading
        self.got, self.go = threading.Event(), threading.Event()
        self.t = threading.Thread(target=self._hold, args=(groups,), daemon=True)
        self.t.start()
        assert self.got.wait(WAIT)

    def _hold(self, groups):
        with groups.lock:
            self.got.set()
            self.go.wait(WAIT)

    def free(self):
        self.go.set()
        self.t.join(WAIT)


def _held_with_s_running(sw, tmp_path, n_text="think 1 n"):
    hold = tmp_path / "s-hold"
    sw.send(n_text)
    sw.in_turn("1")
    sw.offer("1", text=f"hold {hold} s")
    assert sw.until(lambda: sw.checkpoints and sw.s.held is not None and sw.s.held.s_turn), "N held; S's turn runs"
    return hold


def test_q2_a_busy_registry_cuts_stdin_keeps_the_intent_and_commits_it_once_when_free(sw, tmp_path):
    """(Q2, Q7: registry BUSY, repeated observations) The held end's cut is due while the registry is held: nothing is
    fenced or decided, stdin is cut off at once, and the stop and the decision are KEPT, keyed to the launch, N and S.
    Asked again while still busy (the watchdog's calls, repeatedly): nothing more. Once the registry is free, the
    watchdog's `kill_due` commits the kept stop, then the kept decision, ONCE; N is published once."""
    hold = _held_with_s_running(sw, tmp_path)
    s, la = sw.s, sw.s.launch
    sw.host.steer_authority = lambda sess: False
    busy = _Busy(sw.host.groups)
    out: list = []
    try:
        for _ in range(3):
            sw.host.steer_deadlines(into=out, watchdog=True)
            sw.host.kill_due()
            assert s.stopping_since is None and s.child.cut and s.sup_stop_wanted, "stdin cut; the stop kept"
            assert s.sup_steer is not None and s.sup_steer[:3] == (la, "1", S), s.sup_steer
            assert s.held is not None and s.held.decided is None and s.held.fenced_at is None, "nothing decided"
            assert not [e for e in out if e.kind == "turn_ended"]
    finally:
        busy.free()
    sw.host.kill_due()
    assert s.stopping_since is not None and sw.host.groups.state(la.token) == STOPPING, "the kept stop committed"
    assert s.sup_steer is None and s.held.decided["why"] == "own_turn_cut", "the kept decision committed once"
    hold.write_text("")
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N published"
    assert sw.until(lambda: sw.s.launch is not la), "released on proof"
    assert len(sw.reported("turn_ended", 1)) == 1 and sw.numeric == []


def test_q2_a_native_end_racing_a_kept_cut_wins_and_the_stale_intent_is_dropped(sw, tmp_path):
    """(Q2, Q6: stale intent; Q7: native completion racing a cut) The cut is kept on a busy registry (stdin cut off);
    S's own turn then ends natively, so N is published by the evidence (`next_turn`, `own_turn`) before the stop
    commits. When the registry frees, the kept STOP commits (stdin is cut, so the process must go), but the kept
    DECISION no longer matches (N is no longer held or in flight): it is dropped, and N is never published twice."""
    hold = _held_with_s_running(sw, tmp_path)
    s, la = sw.s, sw.s.launch
    sw.host.steer_authority = lambda sess: False
    busy = _Busy(sw.host.groups)
    try:
        sw.host.steer_deadlines(into=[], watchdog=True)
        assert s.sup_steer is not None and s.child.cut
        sw.host.steer_authority = lambda sess: True     # (authority back: no new cut is due meanwhile)
        hold.write_text("")                             # S's own turn ends natively
        assert sw.until(lambda: sw.reported("turn_ended", 1)), "N published by the evidence"
    finally:
        busy.free()
    [end] = sw.reported("turn_ended", 1)
    assert end["steer"]["outcome"] == "next_turn" and end["steer"]["why"] == "own_turn", end
    sw.host.kill_due()
    assert s.sup_steer is None and s.stopping_since is not None, "the stop committed, the stale decision dropped"
    assert sw.until(lambda: sw.s.launch is not la), "released on proof"
    assert len(sw.reported("turn_ended", 1)) == 1 and sw.numeric == []
