"""Ownership C3-2b-6: supervised steering, driven by tests through the session host's seam
(`SessionHost(supervision=...)`); a supervised session steers as any session does. DESIGN_NOTES "Ownership C3-2b-6:
supervised steering (test-driven only)".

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

    def __init__(self, sup, tmp: Path, monkeypatch, grace: float = 1, provider: str = "claude"):
        monkeypatch.setattr(claude, "VERIFIED", frozenset({STAND_IN_VERSION}))
        monkeypatch.setattr(claude, "STEER_MODES", {STAND_IN_VERSION: claude.NEXT_TURN})
        self.sup = sup
        if provider == "codex":
            import test_providers_codex as cx
            from agent_comms.dispatch import DispatchConfig
            from test_session_host import install_codex_stand_in
            work = tmp / "checkout"
            work.mkdir(exist_ok=True)
            exe = install_codex_stand_in(tmp / "bin")
            self.config = DispatchConfig.from_dict({
                "runners": {"codex-cli": [str(exe), "exec", "--cd", "{project}", "--sandbox", "read-only", "-c",
                                          cx.APPROVE, "{prompt}"]},
                "worktrees": {PROJECT: str(work)}, "kill_grace_seconds": grace, "timeout_minutes": 30,
                "sessions": {"codex": True}})
            self.open_as = {"agent": "codex", "runtime": "codex-cli"}
        else:
            self.config = host_config(tmp, install_stand_in(tmp / "bin"), kill_grace=grace)
            self.open_as = {"agent": "claude", "runtime": "claude-code"}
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
        self.host.open(SID, project=PROJECT, **self.open_as)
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


def test_claude_s_only_the_result_naming_only_s_inside_ns_bracket_is_ns_and_s_unconfirmed(sw):
    """Claude's third evidence shape: inside N's own bracket, after S's bytes went, the result names only S (gate M8's
    S-only result): it is N's end, S `unconfirmed` (`s_only`). Nothing is held, nothing is stopped."""
    sw.send("sleep 2 s-only a long turn")
    sw.in_turn("1")
    sw.offer("1")
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N ended"
    [end] = sw.reported("turn_ended", 1)
    assert end["steer"] == {"outcome": "unconfirmed", "why": "s_only"}, end
    assert sw.checkpoints == [] and sw.s.stopping_since is None and sw.numeric == []


def test_codex_in_turn_the_steer_is_answered_inside_ns_turn_and_codex_gains_no_held_mode(sup, tmp_path, monkeypatch):
    """Codex's own path, through a real shim: `turn/steer` into N's active turn is answered with N's turn id and its
    text comes in N's turn, so N's own end says `in_turn` (`answered`). Codex keeps its own correlation and outcome
    rules: it advertises `steer` and never `held`, and its steer is never held."""
    sw = SteerWorld(sup, tmp_path, monkeypatch, provider="codex")
    sw.send("sleep 2 a long turn")
    sw.in_turn("1")
    assert "held" not in sw.host.modes(SID)
    sw.offer("1")
    assert not sw.s.steer.holds, "a Codex steer is never held"
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N ended"
    [end] = sw.reported("turn_ended", 1)
    assert end["ok"] and "STEERED: CHANGE OF PLAN" in end["text"], end
    assert end["steer"] == {"outcome": "in_turn", "why": "answered"}, end
    assert sw.checkpoints == [] and sw.s.stopping_since is None and sw.numeric == []


# ---------------------------------------------------------------- Q5: a stale offer, authority or capability absent


@pytest.mark.parametrize("absent", ["offer", "node"])
def test_q5_a_stale_offer_without_authority_writes_nothing_to_a_supervised_session(sw, absent):
    """(Q4, Q5) A supervised session whose CLI steers takes an offer's slot as any session does, but with the
    authority absent nothing of S is ever written: an offer that held no authority (`offer`), or the node's own write
    authority gone (`node`). N runs on and ends natively, S `not_delivered`; nothing is stopped, nothing numeric."""
    sw.send("sleep 1.5 a long turn")
    sw.in_turn("1")
    if absent == "node":
        sw.host.steer_authority = lambda sess: False
    assert sw.host.steer_offer(SID, "1", S, "change of plan", authorized=absent != "offer") is None
    assert sw.s.steer is not None, "a slot, as for any session whose CLI steers"
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N ended"
    [end] = sw.reported("turn_ended", 1)
    assert end["ok"] and "CHANGE OF PLAN" not in end["text"], end
    assert end["steer"]["outcome"] == "not_delivered", end
    assert sw.checkpoints == [] and sw.s.stopping_since is None and sw.numeric == []


def test_q5_a_stale_offer_to_a_supervised_session_whose_cli_cannot_steer_takes_no_slot(sup, tmp_path, monkeypatch):
    """(Q4, Q5) The capability absent: the supervised CLI's version is not one that steers (not in STEER_MODES). The
    session advertises neither `steer` nor `held`, and an offer (a hub's stale view) takes no slot and writes nothing,
    as for any session whose CLI cannot steer. N ends natively."""
    sw = SteerWorld(sup, tmp_path, monkeypatch)
    monkeypatch.setattr(claude, "STEER_MODES", {})
    sw.send("sleep 1 a long turn")
    assert sw.until(lambda: sw.s.in_flight is not None and sw.s.supervised and sw.s.begun), "N began (its init)"
    assert not ({"steer", "held"} & set(sw.host.modes(SID))), sw.host.modes(SID)
    assert sw.host.steer_offer(SID, "1", S, "change of plan", authorized=True) is None
    assert sw.s.steer is None and S not in sw.s.steered, "no slot"
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N ended"
    [end] = sw.reported("turn_ended", 1)
    assert end["ok"] and "steer" not in end and sw.numeric == [], end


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


def test_q1_a_frame_taken_in_part_is_cut_by_command_and_the_next_turn_waits_for_the_release(sw, monkeypatch):
    """(Q1, Q7: partial write; resume waits for release) The pipe takes ten bytes of S's frame and nothing more. Past
    the partial-frame limit the frame is CUT: no further byte of it reaches the CLI (stdin cut off), the stop is made by
    command, and N is failed with STEER_CUT, S `unconfirmed` (`partial`). The next message's process starts only after
    the cut launch is released on proof (its record removed), in the same session."""
    from agent_comms import session_host
    monkeypatch.setattr(session_host, "STEER_PARTIAL_SECONDS", 0.5)
    sw.send("sleep 5 a long turn")
    sw.in_turn("1")
    view, la = sw.s.child, sw.s.launch
    real, took = view.write, []

    def part(data):
        if took:
            return 0            # (the pipe takes nothing more)
        took.append(real(data[:10]))
        return took[0]
    sw.offer("1")
    view.write = part
    assert sw.until(lambda: sw.reported("turn_ended", 1)), "N ended"
    [end] = sw.reported("turn_ended", 1)
    assert not end["ok"] and end["detail"] == session_host.STEER_CUT, end
    assert end["steer"] == {"outcome": "unconfirmed", "why": "partial"}, end
    assert took == [10] and view.cut and SupervisedView.write(view, b"more") == 0, \
        "ten bytes went; from the cut on, the view writes nothing to the CLI"
    sw.send("sleep 1 again")
    assert sw.until(lambda: sw.s.launch is not None and sw.s.launch is not la), "a new launch for the next turn"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in sw.sup.ids(), "only after the release"
    # (Q6, Q7: stale intents after respawn) the detach left no kept decision; one keyed to the OLD launch, offered
    # while the new launch runs turn 2 (same message id), is rejected: turn 2 is not touched
    assert sw.s.sup_steer is None
    assert sw.until(lambda: sw.s.in_flight is not None and sw.s.in_flight.id == "2")
    sw.s.sup_steer = (la, "2", None, sw.host.SUP_FAIL, "a stale reason")
    with sw.runner.lock:
        sw.host._sup_steer_kept(sw.s)
    assert sw.s.sup_steer is None and sw.s.in_flight is not None and sw.s.stopping_since is None
    assert sw.until(lambda: sw.reported("turn_ended", 2)) and sw.reported("turn_ended", 2)[0]["ok"]
    assert sw.numeric == []


@pytest.mark.parametrize("stall", ["proof", "journal"])
def test_q7_a_stalled_proof_read_or_journal_sync_after_a_cut_holds_back_only_the_replacement(sw, monkeypatch, stall):
    """(Q1, Q7: a stalled proof or journal sync) A frame taken in part is cut by command and N fails STEER_CUT at the
    commit. Then the release's proof read (`proof`: the marker read on its proof reader thread) or its journal removal
    (`journal`: on its release worker) stalls. Meanwhile the loop's passes return promptly, the next message waits: no
    replacement starts, the cut launch stays attached, fenced, its record kept. Once the stall ends, the launch is
    released on proof (its record removed) and only then does the next message's process start, in the same session."""
    import threading
    from agent_comms import session_host, shimchild, shimjournal
    monkeypatch.setattr(session_host, "STEER_PARTIAL_SECONDS", 0.5)
    gate, inside = threading.Event(), threading.Event()
    if stall == "proof":
        real_read = shimchild.read_marker

        def read_marker(path, *args, **kw):
            if threading.current_thread().name.startswith("proof-reader-"):
                inside.set()
                gate.wait(WAIT * 3)
            return real_read(path, *args, **kw)
        monkeypatch.setattr(shimchild, "read_marker", read_marker)
    else:
        real_remove = shimjournal.Journal.remove

        def remove(self, *args, **kw):
            if threading.current_thread() is not threading.main_thread():
                inside.set()
                gate.wait(WAIT * 3)
            return real_remove(self, *args, **kw)
        monkeypatch.setattr(shimjournal.Journal, "remove", remove)
    sw.send("sleep 5 a long turn")
    sw.in_turn("1")
    view, la = sw.s.child, sw.s.launch
    real, took = view.write, []
    view.write = lambda data: took.append(real(data[:10])) or took[-1] if not took else 0
    sw.offer("1")
    try:
        assert sw.until(lambda: sw.reported("turn_ended", 1)), "N ended"
        [end] = sw.reported("turn_ended", 1)
        assert end["detail"] == session_host.STEER_CUT and end["steer"] == {"outcome": "unconfirmed", "why": "partial"}
        sw.send("sleep 0.5 again")
        assert sw.until(lambda: inside.is_set()), f"the {stall} step of the cut launch's release is stalled"
        for _ in range(5):
            began = time.monotonic()
            sw.step()
            assert time.monotonic() - began < 1.0, "the loop's pass never waits for the stalled step"
        assert sw.s.launch is la and la.lifecycle != shimlaunch.Launch.RELEASED and la.launch_id in sw.sup.ids()
        assert sw.host.groups.state(la.token) in (STOPPING, HELD), "still fenced"
        assert [m.id for m in sw.s.inbox] == ["2"] and not sw.reported("turn_ended", 2), "the next message waits"
    finally:
        gate.set()
    assert sw.until(lambda: sw.s.launch is not None and sw.s.launch is not la), "a new launch once released"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in sw.sup.ids()
    assert sw.until(lambda: sw.reported("turn_ended", 2)) and sw.reported("turn_ended", 2)[0]["ok"]
    assert sw.numeric == []


def test_q1_lost_while_n_is_held_publishes_ns_native_end_once_and_keeps_the_checkout_held(sw, tmp_path):
    """(Q1, Q7: LOST) N's end is held and S's own turn runs; then the supervisor is LOST (the shim killed through its
    own handle). N still needed its outcome: it is published ONCE, its native result kept, S decided by the finalizer
    (`next_turn`, its own turn cut). The checkout stays HELD (nothing released), and the session's end says why,
    apart from N. No numeric signal or probe."""
    hold = _held_with_s_running(sw, tmp_path)
    s, la = sw.s, sw.s.launch
    try:
        la.handle._kill_shim()
        assert sw.until(lambda: sw.reported("turn_ended", 1)), "N published"
        [end] = sw.reported("turn_ended", 1)
        assert end["ok"] and end["steer"]["outcome"] == "next_turn" and end["steer"]["why"] == "own_turn_cut", end
        assert sw.until(lambda: s.ended), "the LOST session is ended"
        [ended] = sw.reported("ended")
        assert "held" in ended["detail"] and "supervisor" in ended["detail"], ended
        assert sw.host.groups.state(la.token) == HELD and la.launch_id in sw.sup.ids(), "the checkout held"
        for _ in range(3):
            sw.step()
        assert len(sw.reported("turn_ended", 1)) == 1 and sw.numeric == []
    finally:
        hold.write_text("")


@pytest.mark.parametrize("answer", ["pending", "closed"])
def test_q3_a_command_pending_or_closed_still_publishes_the_held_end_within_its_bound(sw, tmp_path, answer):
    """(Q3, Q7: command PENDING / CLOSED) The held end's cut commits (fenced, stdin cut off); its TERM meets the command
    capability PENDING twice (the command lock held: TERM stays owed and the watchdog asks again until it is queued),
    or CLOSED (nothing more can be sent). Either way N is published by the watchdog within 2 x kill grace of the
    commit, while the loop is stalled, and no deadline lifts the fence: the checkout stays fenced while the CLI runs."""
    from types import SimpleNamespace
    from agent_comms import shimchild
    hold = _held_with_s_running(sw, tmp_path)
    s, la = sw.s, sw.s.launch
    caps, asked = s.sup_commands, []

    def term():
        asked.append("TERM")
        if answer == "closed":
            return shimchild.CLOSED
        return shimchild.PENDING if len(asked) <= 2 else caps.term()
    s.sup_commands = SimpleNamespace(term=term, kill=caps.kill)
    sw.host.steer_authority = lambda sess: False
    out: list = []
    try:
        sw.host.steer_deadlines(into=out, watchdog=True)
        committed = time.monotonic()
        assert s.stopping_since is not None and s.child.cut and asked == ["TERM"]
        assert s.sup_cmd == ("TERM" if answer == "pending" else None), "PENDING: still owed; CLOSED: nothing to send"
        while time.monotonic() < committed + WAIT and not [e for e in out if e.kind == "turn_ended"]:
            sw.host.kill_due()
            sw.host.steer_deadlines(into=out, watchdog=True)
            time.sleep(0.02)
        assert time.monotonic() - committed <= 2 * sw.grace + 1.0, "published within the bound"
        [end] = [e for e in out if e.kind == "turn_ended" and e.message_id == "1"]
        assert end.steer["why"] == "own_turn_cut"
        if answer == "pending":
            assert len(asked) >= 3, "TERM asked again until queued"
        else:
            assert asked == ["TERM"] and s.sup_over_since is not None, "CLOSED: nothing more sent; L4's bound runs"
        assert sw.host.groups.state(la.token) in (STOPPING, HELD) and la.launch_id in sw.sup.ids(), "still fenced"
        assert sw.numeric == []
    finally:
        hold.write_text("")


@pytest.mark.parametrize("shim", ["pipe-full", "wedged-after-kill"])
def test_q3_a_shim_that_never_reports_an_end_is_ended_held_at_the_stop_intents_bound(sw, tmp_path, shim):
    """(Q3; Sol's review of 1a256be, finding 2) The held end's cut commits by command; then the shim never reports a
    terminal status. `pipe-full`: its command pipe stays full, so every TERM and KILL is PENDING (the L4 clock never
    starts from a CLOSED answer or an observed end). `wedged-after-kill`: TERM and then KILL are QUEUED but the shim
    does nothing (`killed` ends the node's asking). The loop is stalled throughout. N is published once within its own
    bound, which neither ends the session nor resolves the checkout; then, `proof_deadline` after the end of the kill
    grace from the stop intent, the session is ENDED visibly with STOP_EXPIRED, its checkout HELD, its reservation and
    journal record kept. Nothing numeric."""
    from types import SimpleNamespace
    from agent_comms import shimchild
    hold = _held_with_s_running(sw, tmp_path)
    s, la = sw.s, sw.s.launch
    answer = shimchild.PENDING if shim == "pipe-full" else shimchild.QUEUED
    asked: list = []
    s.sup_commands = SimpleNamespace(term=lambda: asked.append("TERM") or answer,
                                     kill=lambda: asked.append("KILL") or answer)
    sw.host.proof_deadline = 2.0        # (the stop intent's bound, 1 + 2 s, after N's own, 2 x 1 s from the fence)
    sw.host.steer_authority = lambda sess: False
    out: list = []
    n_alone = False
    try:
        sw.host.steer_deadlines(into=out, watchdog=True)
        intent = s.stopping_since
        assert intent is not None and s.child.cut and sw.host.groups.state(la.token) == STOPPING
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline and not [e for e in out if e.kind == "ended"]:
            sw.host.kill_due()
            sw.host.steer_deadlines(into=out, watchdog=True)
            sw.host.proof_deadlines(into=out)
            if [e for e in out if e.kind == "turn_ended"] and not [e for e in out if e.kind == "ended"]:
                n_alone = True
                assert not s.ended and sw.host.groups.state(la.token) == STOPPING, \
                    "N's bounded publication neither ends the session nor resolves the checkout"
            time.sleep(0.02)
        assert n_alone, "N was published within its own bound, before the stop intent's"
        assert sw.host.clock() - intent >= sw.grace + sw.host.proof_deadline - 0.05, "not before the bound"
        [ended] = [e for e in out if e.kind == "ended"]
        assert ended.detail == SessionHost.STOP_EXPIRED[:300] and s.ended, ended
        assert len([e for e in out if e.kind == "turn_ended" and e.message_id == "1"]) == 1, "N once"
        assert s.child.shim_status is None and s.sup_over_since is None, "no terminal status was ever reported"
        if shim == "pipe-full":
            assert "KILL" in asked and not s.killed and s.sup_cmd == "KILL", "KILL still owed, never queued"
        else:
            assert asked == ["TERM", "KILL"] and s.killed, "KILL queued once, then nothing more asked"
        assert sw.host.groups.state(la.token) == HELD and la.launch_id in sw.sup.ids(), "held; the record kept"
        for _ in range(3):
            sw.host.proof_deadlines(into=out)
        assert len([e for e in out if e.kind == "ended"]) == 1 and sw.numeric == []
    finally:
        hold.write_text("")


def test_q3_a_closed_session_whose_shim_never_reports_an_end_has_its_checkout_held_at_the_bound(sw, tmp_path):
    """(Q3; Sol's review of 1a256be, finding 2, for an ENDED session) N held, S's turn running; the session is CLOSED:
    its stop commits by command and the session ends at once (N published once). The shim's command pipe stays full
    (every command PENDING) and it reports nothing. The checkout stays fenced STOPPING until `proof_deadline` after
    the grace from the stop intent; then it is promoted to HELD, its record kept, and no second end is published."""
    from types import SimpleNamespace
    from agent_comms import shimchild
    hold = _held_with_s_running(sw, tmp_path)
    s, la = sw.s, sw.s.launch
    s.sup_commands = SimpleNamespace(term=lambda: shimchild.PENDING, kill=lambda: shimchild.PENDING)
    sw.host.proof_deadline = 1.5
    out: list = []
    try:
        with sw.runner.lock:
            out += sw.host.close(SID, "closed by its sender")
        intent = s.stopping_since
        assert intent is not None and s.ended and sw.host.groups.state(la.token) == STOPPING
        while sw.host.clock() - intent < sw.grace + sw.host.proof_deadline - 0.3:
            sw.host.kill_due()
            sw.host.steer_deadlines(into=out, watchdog=True)
            sw.host.proof_deadlines(into=out)
            time.sleep(0.02)
        assert sw.host.groups.state(la.token) == STOPPING, "not before the bound"
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline and (sw.host.groups.state(la.token) != HELD
                                               or not [e for e in out if e.kind == "ended"]):
            sw.host.kill_due()
            sw.host.steer_deadlines(into=out, watchdog=True)      # (N's held end, the close's end behind it)
            sw.host.proof_deadlines(into=out)
            time.sleep(0.02)
        assert sw.host.groups.state(la.token) == HELD and la.launch_id in sw.sup.ids(), "held; the record kept"
        assert s.sup_expired == SessionHost.STOP_EXPIRED
        for _ in range(3):
            sw.host.steer_deadlines(into=out, watchdog=True)
            sw.host.proof_deadlines(into=out)
        assert len([e for e in out if e.kind == "ended"]) == 1, ("no second end", [(e.kind, e.detail) for e in out])
        assert len([e for e in out if e.kind == "turn_ended" and e.message_id == "1"]) == 1 and sw.numeric == []
    finally:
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


def test_q7_shutdown_racing_a_kept_reservation_lets_the_bulk_stop_publish_n_once(sw, tmp_path):
    """(Q7: shutdown racing reservation) The held end's cut is kept on a busy registry; the node then begins to stop
    (the steering stop latch). When the registry frees, the kept STOP commits (stdin is cut: the process must go), but
    the kept DECISION is not made: after the latch the bulk stop owns the session. The stop of every turn then
    publishes N once, from the evidence adjudicated before the latch."""
    hold = _held_with_s_running(sw, tmp_path)
    s = sw.s
    sw.host.steer_authority = lambda sess: False
    busy = _Busy(sw.host.groups)
    try:
        sw.host.steer_deadlines(into=[], watchdog=True)
        assert s.sup_steer is not None and s.stopping_since is None
        sw.host.steer_stopping()                    # the node begins to stop
    finally:
        busy.free()
    sw.host.kill_due()
    assert s.stopping_since is not None and s.sup_steer is None, "the kept stop committed; its decision dropped"
    assert s.held is not None and s.held.decided is None, "nothing decided by the kept intent after the latch"
    events = sw.host.stop_turns("the node is stopping")
    ends = [e for e in events if e.kind == "turn_ended" and e.message_id == "1"]
    assert len(ends) == 1 and ends[0].steer["why"] == "own_turn_cut", ends
    assert sw.numeric == []
    hold.write_text("")


def test_q2_a_partial_frames_cut_on_a_busy_registry_decides_nothing_until_its_stop_commits(sw, monkeypatch):
    """(Q2 for the cut route) A frame taken in part is due to be cut while the registry is held: stdin is cut off, the
    stop and the cut's decision are kept, and N is NOT failed (nothing decided before the fence). Once the registry is
    free, the watchdog's `kill_due` commits the stop, then N fails STEER_CUT once."""
    from agent_comms import session_host
    monkeypatch.setattr(session_host, "STEER_PARTIAL_SECONDS", 0.3)
    sw.send("sleep 5 a long turn")
    sw.in_turn("1")
    view, s = sw.s.child, sw.s
    real, took = view.write, []
    view.write = lambda data: took.append(real(data[:10])) or took[-1] if not took else 0
    sw.offer("1")
    assert sw.until(lambda: took), "ten bytes of the frame went"
    time.sleep(0.4)
    busy = _Busy(sw.host.groups)
    out: list = []
    try:
        sw.host.steer_deadlines(into=out, watchdog=False)
        assert s.sup_steer is not None and s.sup_steer[3] == sw.host.SUP_CUT and view.cut, "kept; stdin cut off"
        assert s.stopping_since is None and s.in_flight is not None and not [e for e in out if e.kind == "turn_ended"]
    finally:
        busy.free()
    sw.host.kill_due()
    assert s.stopping_since is not None and s.sup_steer is None
    assert sw.until(lambda: sw.reported("turn_ended", 1))
    [end] = sw.reported("turn_ended", 1)
    assert end["detail"] == session_host.STEER_CUT and end["steer"] == {"outcome": "unconfirmed", "why": "partial"}


def test_q3_the_watchdog_cuts_a_partial_claude_frame_by_command_while_the_loop_stalls(sw, monkeypatch):
    """(Q3; Sol's review of 1a256be, finding 1) A Claude frame is taken in part; from then on the LOOP IS STALLED (no
    pass at all). Past the partial-frame limit the watchdog's own call (`steer_deadlines`, watchdog) cuts it: nothing
    read first (no drain off the loop: what was read so far decides), the stop by command (fenced on the launch's
    token, stdin cut, TERM asked), and N failed STEER_CUT once, S `unconfirmed` (`partial`), published from the
    watchdog's boundary. No numeric signal or probe."""
    from agent_comms import session_host
    monkeypatch.setattr(session_host, "STEER_PARTIAL_SECONDS", 0.3)
    sw.send("sleep 5 a long turn")
    sw.in_turn("1")
    view, s, la = sw.s.child, sw.s, sw.s.launch
    real, took = view.write, []
    view.write = lambda data: took.append(real(data[:10])) or took[-1] if not took else 0
    sw.offer("1")
    assert sw.until(lambda: took), "ten bytes of the frame went"
    assert s.steer is not None and s.steer.holds and s.steer.sent > 0, "a Claude frame taken in part"
    drained = []
    real_drain = sw.host._drain_before_stop
    sw.host._drain_before_stop = lambda *a: drained.append(1) or real_drain(*a)
    time.sleep(0.4)                                     # (the loop is stalled from here: the watchdog's calls only)
    out: list = []
    sw.host.steer_deadlines(into=out, watchdog=True)
    assert drained == [], "nothing read on the watchdog's thread"
    assert s.stopping_since is not None and view.cut and sw.host.groups.state(la.token) == STOPPING
    ends = [e for e in out if e.kind == "turn_ended" and e.message_id == "1"]
    assert len(ends) == 1 and not ends[0].ok and ends[0].detail == session_host.STEER_CUT, ends
    assert ends[0].steer == {"outcome": "unconfirmed", "why": "partial"}, ends[0].steer
    # (C3-2b-5, Part 0, P3) the cut's commit lets the slot go at once, as the ordinary cut does, while the launch is
    # still attached (its CLI in its grace): no steer is live any more, so none is reported to the hub
    assert s.launch is la and s.steer is None and sw.host.steer_live(SID) is None
    sw.host.steer_deadlines(into=out, watchdog=True)
    sw.host.kill_due()
    assert len([e for e in out if e.kind == "turn_ended"]) == 1 and sw.numeric == []


def test_p1_a_cancel_kept_on_a_busy_registry_fails_n_with_its_reason_when_the_cli_exits_first(sw, tmp_path):
    """(C3-2b-5, Part 0, P1; the independent review of #146) A steer is written whole into N (a live attempt); a cancel
    of N comes while the registry is held: nothing is settled, the stop and the cancel's decision are kept, and the
    cancel's REASON is kept bound to N for the exit's settlement (`_sup_keep_reason`). The CLI then exits by itself
    mid-turn, before the kept stop can commit. The exit's settlement fails N ONCE, with the cancel's reason (not the
    exit's own)."""
    die = tmp_path / "die"
    sw.send(f"sleep 30 die-on {die} a long turn")
    sw.in_turn("1")
    sw.offer("1")
    s = sw.s
    assert sw.until(lambda: s.steer is not None and s.steer.mark is None and s.steer.sent > 0), "S written whole"
    busy = _Busy(sw.host.groups)
    try:
        with sw.runner.lock:
            assert sw.host.cancel(SID, "1", "cancelled by its sender") == []
        assert s.stopping_since is None and s.sup_steer is not None, "nothing committed; the cancel kept"
        die.write_text("")                                  # (the CLI exits by itself, mid-turn, no result)
        # (the exit's settlement takes the registry, so the loop's pass waits for it: freed a moment after the CLI
        # is gone, the settlement then comes first, before any retry of the kept stop, which needs a running shim)
        import threading
        threading.Timer(1.5, busy.free).start()
        assert sw.until(lambda: sw.reported("turn_ended", 1)), "N settled at the CLI's exit"
    finally:
        busy.free()
    [end] = sw.reported("turn_ended", 1)
    assert not end["ok"] and end["detail"] == "cancelled by its sender", end
    for _ in range(5):
        sw.step()
    assert len(sw.reported("turn_ended", 1)) == 1 and sw.numeric == []


def test_p2_a_kept_decision_for_another_n_or_another_s_is_dropped(sw):
    """(C3-2b-5, Part 0, P2; the independent review of #146) `_sup_steer_kept` makes a kept decision only while its
    WHOLE key holds: the same launch (pinned by the respawn test), N still the turn in flight, and S's slot still the
    one it was kept for. Planted directly on the live launch: a decision kept for another N, or for another S, is
    dropped and decides nothing; one whose key holds fails N with its reason (the control)."""
    sw.send("sleep 5 a long turn")
    sw.in_turn("1")
    sw.offer("1")
    s = sw.s
    assert sw.until(lambda: s.steer is not None and s.steer.mark is None and s.steer.sent > 0), "S written whole"
    other_s = "5e7e7e7e-0000-4000-8000-0000000000ff"
    for stale in ((s.launch, "999", S, sw.host.SUP_FAIL, "kept for another N"),
                  (s.launch, "1", other_s, sw.host.SUP_FAIL, "kept for another S")):
        s.sup_steer = stale
        with sw.runner.lock:
            sw.host._sup_steer_kept(s)
        assert s.sup_steer is None and s.in_flight is not None and s.in_flight.id == "1", stale[4]
        assert not [e for e in sw.host._outbox.current() if e.kind == "turn_ended"], stale[4]
    s.sup_steer = (s.launch, "1", S, sw.host.SUP_FAIL, "kept for this N and S")
    with sw.runner.lock:
        sw.host._sup_steer_kept(s)
    ends = [e for e in sw.host._outbox.current() if e.kind == "turn_ended" and e.message_id == "1"]
    assert len(ends) == 1 and ends[0].detail == "kept for this N and S", ends


@pytest.mark.parametrize("commits", ["kill_due", "the-cut"])
def test_q2_a_cancel_kept_on_a_busy_registry_is_not_replaced_by_the_partial_frames_later_cut(sw, monkeypatch,
                                                                                           commits):
    """(Q2; Sol's reviews of 1a256be, finding 3, and of cf4b4a5) A frame is taken in part; a cancel of N comes while
    the registry is held: stdin is cut, the stop and the CANCEL's decision are kept. The frame's limit then passes and
    its cut is due, still on a busy registry: the kept decision stays the cancel's (one decision per launch, N and S).
    Then the stop commits, either by `kill_due`'s retry (`kill_due`), or (`the-cut`) by the frame's cut itself: the
    watchdog's `kill_due` still met the busy registry, the registry frees, and the cut's own call commits the stop
    before any `kill_due` could. Either way N fails ONCE, with the cancel's reason, never STEER_CUT."""
    from agent_comms import session_host
    monkeypatch.setattr(session_host, "STEER_PARTIAL_SECONDS", 0.3)
    sw.send("sleep 5 a long turn")
    sw.in_turn("1")
    view, s = sw.s.child, sw.s
    real, took = view.write, []
    view.write = lambda data: took.append(real(data[:10])) or took[-1] if not took else 0
    sw.offer("1")
    assert sw.until(lambda: took), "ten bytes of the frame went"
    busy = _Busy(sw.host.groups)
    out: list = []
    try:
        with sw.runner.lock:
            assert sw.host.cancel(SID, "1", "cancelled by its sender") == []
        assert s.sup_steer is not None and s.sup_steer[3:] == (sw.host.SUP_FAIL, "cancelled by its sender")
        time.sleep(0.4)
        for _ in range(3):
            sw.host.steer_deadlines(into=out, watchdog=False)       # (the frame's cut is due, the registry busy)
        assert s.sup_steer[3:] == (sw.host.SUP_FAIL, "cancelled by its sender"), "the cancel's decision stands"
        assert s.stopping_since is None and not [e for e in out if e.kind == "turn_ended"]
        sw.host.kill_due()                                           # (its retry meets the busy registry: nothing)
        assert s.stopping_since is None and s.sup_steer is not None
    finally:
        busy.free()
    if commits == "the-cut":
        sw.host.steer_deadlines(into=out, watchdog=False)           # (the cut's own call commits the stop)
        assert s.stopping_since is not None and s.sup_steer is None, "committed by the cut's call"
        ends = [e for e in out if e.kind == "turn_ended" and e.message_id == "1"]
        assert len(ends) == 1 and ends[0].detail == "cancelled by its sender", [(e.kind, e.detail) for e in ends]
    sw.host.kill_due()
    assert s.stopping_since is not None and s.sup_steer is None
    if commits == "kill_due":
        assert sw.until(lambda: sw.reported("turn_ended", 1))
        [end] = sw.reported("turn_ended", 1)
        assert not end["ok"] and end["detail"] == "cancelled by its sender", end
    for _ in range(3):
        sw.step()
        sw.host.steer_deadlines(into=out, watchdog=False)
    n_ends = len(sw.reported("turn_ended", 1)) + len([e for e in out if e.kind == "turn_ended"])
    assert n_ends == 1 and sw.numeric == [], "N ended once"


@pytest.mark.parametrize("route", ["cancel", "close"])
def test_q1_a_cancel_or_close_of_a_held_n_stops_by_command_then_settles_once(sw, tmp_path, route):
    """(Q1: steering-related cancel and close) N's end is held and S's own turn runs. A CANCEL of N, or a CLOSE of the
    session, stops it by command first (fenced on the launch's token, stdin cut off, TERM asked), then decides: N goes
    to the finalizer, published once within the bound, its native result kept. A close also ends the session."""
    hold = _held_with_s_running(sw, tmp_path)
    s, la = sw.s, sw.s.launch
    try:
        with sw.runner.lock:
            if route == "cancel":
                sw.runner._emit(sw.host.cancel(SID, "1", "cancelled by its sender"))
            else:
                sw.runner._emit(sw.host.close(SID, "closed by its sender"))
        assert s.stopping_since is not None and s.child.cut and sw.host.groups.state(la.token) == STOPPING
        assert s.held is not None and s.held.decided is not None and s.held.fenced_at is not None
        assert sw.until(lambda: sw.reported("turn_ended", 1)), "N published"
        [end] = sw.reported("turn_ended", 1)
        assert end["ok"] and end["steer"]["why"] == "own_turn_cut", end
        if route == "close":
            assert sw.until(lambda: sw.reported("ended")) and s.ended
        for _ in range(3):
            sw.step()
        assert len(sw.reported("turn_ended", 1)) == 1 and sw.numeric == []
    finally:
        hold.write_text("")


def test_q2_a_cancel_of_a_held_n_on_a_busy_registry_settles_nothing_and_after_the_latch_decides_nothing(sw, tmp_path):
    """(Q2 for cancel; the latch) A cancel of held N while the registry is held settles nothing (stdin cut off, the
    stop and the decision kept). After the node's stop latch, a cancel decides nothing either: the bulk stop owns it
    and publishes N once."""
    hold = _held_with_s_running(sw, tmp_path)
    s = sw.s
    busy = _Busy(sw.host.groups)
    try:
        with sw.runner.lock:
            assert sw.host.cancel(SID, "1", "cancelled") == []
        assert s.stopping_since is None and s.sup_steer is not None and s.held.decided is None and s.child.cut
        sw.host.steer_stopping()
        with sw.runner.lock:
            assert sw.host.cancel(SID, "1", "cancelled again") == []
        assert s.held.decided is None, "after the latch a cancel decides nothing"
    finally:
        busy.free()
    with sw.runner.lock:
        assert sw.host.cancel(SID, "1", "cancelled, the registry free") == []
    assert s.held.decided is None and s.stopping_since is None, "after the latch, nothing even with the registry free"
    events = sw.host.stop_turns("the node is stopping")
    assert len([e for e in events if e.kind == "turn_ended" and e.message_id == "1"]) == 1
    hold.write_text("")


def test_q1_a_broken_pipe_on_the_steer_frame_fails_n_at_the_commit_not_at_the_exit(sup, tmp_path, monkeypatch):
    """(Q1: the steer frame's own write fails) As the ordinary route does (the reserved stop, N failed with the
    write's reason at the commit), never later: N fails with the write's reason as soon as the stop is committed by
    command, while the CLI (which ignores SIGTERM) is still running out its grace."""
    sw = SteerWorld(sup, tmp_path, monkeypatch, grace=5)
    terms = tmp_path / "terms"
    sw.send(f"sleep 8 ignore-term {terms} a long turn")
    sw.in_turn("1")
    view = sw.s.child

    def broken(data):
        raise BrokenPipeError(32, "Broken pipe")
    sw.offer("1")
    view.write = broken
    started = time.monotonic()
    assert sw.until(lambda: sw.reported("turn_ended", 1), timeout=3), "N failed within the grace, at the commit"
    assert time.monotonic() - started < 3
    [end] = sw.reported("turn_ended", 1)
    assert not end["ok"] and end["detail"].startswith("could not write to the process"), end
    assert sw.s.stopping_since is not None and sw.s.launch is not None, "stopped by command; still attached"
    assert sw.numeric == []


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
