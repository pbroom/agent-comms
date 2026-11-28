"""Ownership C3-2b-3b: the three facts and the off-lock proof phase, driven only by tests through the session host's
test-only seam (`SessionHost(supervision=...)`). DESIGN_NOTES "Ownership C3-2b-3b".

A supervised session's `child` is a NARROW VIEW (`SupervisedView`): cached lifecycle facts and the piped I/O; its
full handle stays on `s.launch`, reached only by the proof phase, off the runner lock (`SessionRunner._launch_phase`:
targets under the lock, `prove` off it, `apply_proofs` under it again, keyed by session, incarnation and launch). The
facts are applied in Sol's order: FENCE, SETTLE, THEN RELEASE.

REAL processes and REAL signals (macOS): the shims are this test's own children (through `shimlaunch.launch`); the CLI
is tests/stand_in_claude.py installed as `claude`. Nothing is signalled but through its own handle (a shim killed by
its handle's test-only `_kill_shim`). Every wait is bounded; every shim is let go and reaped through its handle in the
fixtures' `finally` (test_supervised_launch's `Sup.cleanup`)."""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import groupshim, node_groups, session_host, shimchild, shimjournal, shimlaunch   # noqa: E402
from agent_comms.node_sessions import SessionRunner   # noqa: E402
from agent_comms.session_host import SessionHost, SupervisedRouteUnfinished, SupervisedView   # noqa: E402

from conftest import PROJECT   # noqa: E402
from test_supervised_launch import (SID, SIB, WAIT, Sup, blocked_in_go, host_config, install_stand_in,  # noqa
                                    rsup, sup, wait_for)

HELD, LIVE, STOPPING = node_groups.Groups.HELD, node_groups.Groups.LIVE, node_groups.Groups.STOPPING


class World:
    """A real SessionHost through the seam, wrapped by a real SessionRunner (no hub: its report queue, `pending`,
    keeps what it would report). `step()` is one pass as the loop makes it: the host's tick under the runner lock, then
    the launch phase and the proof phase (`_launch_phase`), off it."""

    def __init__(self, sup: Sup, tmp: Path, gate: str | None = None):
        self.sup = sup
        sup.supervision.test_gate = gate
        self.config = host_config(tmp, install_stand_in(tmp / "bin"))
        self.host = SessionHost(self.config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
        self.runner = SessionRunner(None, self.config, sup.log_dir, host=self.host)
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


@pytest.fixture
def world(sup, tmp_path):
    return World(sup, tmp_path)


def attached(w: World):
    """The first start, through the launch phase: the session's process is its narrow view."""
    assert w.until(lambda: w.s.launch is not None)
    assert isinstance(w.s.child, SupervisedView) and w.s.child.pid is None
    return w.s.launch


# ---------------------------------------------------------------- 1, 3: whole lives; final output with the exit


def test_1_two_turns_then_an_exit_by_itself_is_released_on_proof_and_the_session_respawns_after(world):
    """Pin 1: two full turns through a supervised session, then its CLI exits by itself (idle). The exit is applied
    under the lock: the checkout FENCED at once, the launch kept ATTACHED (no respawn); the release is authorized only
    then, and made off the lock on the shim's proof (the record removed, then the entry lifted); applying it clears the
    attachment. The session is preserved and respawns for a later message only after that, through a NEW launch."""
    w = world
    order = []
    real_reserve, real_released, real_apply = w.host._reserve, w.host._released, w.host.apply_observation
    w.host._reserve = lambda s, argv: (order.append(("reserve", s.launch, s.child)), real_reserve(s, argv))[1]
    w.host._released = lambda s: (order.append(("released", s.launch)), real_released(s))[1]

    def apply(s, obs, rel, now):
        got = real_apply(s, obs, rel, now)
        if s.sup_done == "exit" and not any(o[0] == "exit" for o in order):
            order.append(("exit", s.launch, w.host.groups.blocked(s.cwd), s.child.over))
        return got
    w.host.apply_observation = apply
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    w.send("two exit-after 0.4")
    assert w.until(lambda: w.reported("turn_ended", 2))
    assert [e["ok"] for e in w.reported("turn_ended")] == [True, True]
    assert w.until(lambda: any(o[0] == "exit" for o in order))
    w.send("three")                         # (sent once the exit is applied: it waits, the process still attached)
    assert w.until(lambda: w.s.launch is not None and w.s.launch is not la)
    kinds = [o[0] for o in order]
    assert kinds == ["reserve", "exit", "released", "reserve"], order
    assert order[1][1] is la and order[1][2] and order[1][3], "fenced from the moment the exit is applied"
    assert order[3][1] is None and order[3][2] is None, "the respawn reserved only after the release was applied"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.handle.shim_poll() == groupshim.EXIT_EMPTY
    assert la.launch_id not in w.sup.ids(), "the record gone"
    assert not w.s.ended and len(w.reported("turn_ended")) == 2, "the session preserved; nothing failed"
    assert w.until(lambda: w.reported("turn_ended", 3)), "it respawned for the later message"
    assert w.s.launch is not None and w.s.launch is not la and w.reported("turn_ended", 3)[0]["ok"]


def test_3_final_output_arriving_with_the_exit_is_delivered(world):
    """Pin 3: the CLI writes its turn's result and exits at once. The pass's own read is kept away (no tick) until
    the exit is known on the full handle, so that output is read by the exit's application, through main's final-read
    path: the turn is settled ONCE, with its native result, never failed as an exit."""
    w = world
    w.send("one")
    la = attached(w)
    w.send("two exit-after 0")
    assert w.until(lambda: w.reported("turn_ended", 1))
    assert w.until(lambda: w.s.in_flight is not None and w.s.in_flight.id == "2")
    assert wait_for(lambda: (la.handle._pump(), la.handle.leader_code)[1] is not None), "its exit is known"
    assert w.until(lambda: w.s.sup_done is not None, tick=False)
    ends = w.reported("turn_ended", 2)
    assert len(ends) == 1 and ends[0]["ok"] and "TWO" in ends[0]["text"], ends
    assert w.until(lambda: w.s.launch is None)


# ---------------------------------------------------------------- 2: a member survives the CLI


def test_2_a_cli_that_exits_while_a_member_survives_is_fenced_at_once_settled_once_released_when_it_goes(world,
                                                                                                         tmp_path):
    """Pin 2: the CLI ends its turn, leaves a member of its group alive and exits. The turn is settled once (its
    native result). From the exit's application the checkout is FENCED: a sibling start in that window is refused,
    nothing spawned. The handle and the record are kept, and the release is KEPT while the member lives; once the
    member is gone the shim proves the group empty and the release is applied."""
    w = world
    go = tmp_path / "member-go"
    w.send(f"one leave-member {go} exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: w.s.sup_done == "exit")
    spawned = []
    assert w.host.groups.start(w.s.cwd, ("run", "sibling"), lambda: spawned.append(1)) == (False, None)
    assert spawned == [] and w.host.groups.blocked(w.s.cwd)
    for _ in range(5):
        w.step()
    assert w.s.launch is la and la.launch_id in w.sup.ids() and la.handle.shim_poll() is None, "kept: no proof"
    go.write_text("")
    assert w.until(lambda: w.s.launch is None)
    assert la.lifecycle == shimlaunch.Launch.RELEASED and w.sup.ids() == [] and w.host.groups.entries == {}
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and ends[0]["ok"], ends


# ---------------------------------------------------------------- 4: LOST


def test_4_the_shim_killed_mid_turn_fails_the_turn_once_and_holds_the_checkout(world, tmp_path):
    """Pin 4: the shim is killed through its own handle while the turn runs (LOST: the anchor gone without a proof).
    The turn is failed ONCE with the stated reason; the checkout is HELD; nothing is released, however many passes
    observe it again (the bookkeeping is apart from the proof)."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    assert w.until(lambda: w.s.in_flight is not None)
    la.handle._kill_shim()
    assert w.until(lambda: w.s.sup_done == "lost")
    for _ in range(5):
        w.step()
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and not ends[0]["ok"] and ends[0]["detail"] == SessionHost.LOST_DETAIL[:300], ends
    assert w.host.groups.state(la.token) == HELD and w.host.groups.blocked(w.s.cwd)
    assert w.s.launch is la and la.launch_id in w.sup.ids() and la.lifecycle != shimlaunch.Launch.RELEASED
    hold.write_text("")                     # (the orphaned CLI ends its turn by itself; it is no child of this test)


def test_4_lost_after_the_turns_native_result_fails_nothing(world):
    """Pin 4: LOST arriving AFTER the turn's native result: the result stands; nothing is failed; HELD."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    la.handle._kill_shim()
    assert w.until(lambda: w.s.sup_done == "lost")
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and ends[0]["ok"], ends
    assert w.host.groups.state(la.token) == HELD and la.launch_id in w.sup.ids()


# ---------------------------------------------------------------- 5: REFUSED; START_UNKNOWN


def test_5_refused_never_started_is_released_and_its_message_waits(sup, tmp_path):
    """Pin 5: the shim exits 2 before any fork (its boot identity unreadable: test gate `fail-boot`), after GO was
    written into its pipe (the shim held stopped, through its own handle, until GO went). REFUSED: never started; the
    message goes back to wait (never failed, never written to a process), and the launch is released on that
    evidence (the record removed, the entry lifted)."""
    gate = tmp_path / "gate"
    gate.mkdir()
    (gate / "fail-boot").write_text("")
    w = World(sup, tmp_path, gate=str(gate))
    sup.at["started"] = lambda la: la.handle._kill_shim(signal.SIGSTOP)
    sup.at["went"] = lambda la: la.handle._kill_shim(signal.SIGCONT)
    w.send("one")
    w.step(tick=True)                       # (the reserve, and the launch)
    la = w.s.launch or (sup.seen[0] if sup.seen else None)
    assert la is not None and la.outcome == shimlaunch.STARTED, la and la.outcome
    assert w.until(lambda: w.s.sup_done == "refused" or w.s.launch is not la, tick=False), \
        (w.s.launch, w.s.sup_done, la.handle.shim_poll(), la.handle.events, getattr(w.s.child, "proof", None))
    assert la.handle.refused()
    assert w.until(lambda: w.s.launch is not la, tick=False)
    (gate / "fail-boot").unlink()           # (only now: a respawn may boot)
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in sup.ids()
    assert [m.id for m in w.s.inbox] == ["1"] and w.reported("turn_ended") == [], "it waits, as for no start"


def test_5_start_unknown_is_a_run_that_may_have_touched_the_checkout(sup, tmp_path):
    """Pin 5: the child exits after RELEASE and before its exec (test gate `pause.after-release` with an exit):
    START_UNKNOWN. It is the EXIT path (fenced, settled, released on the proof), never REFUSED's "never started"."""
    gate = tmp_path / "gate"
    gate.mkdir()
    (gate / "pause.after-release").write_text('{"exit": 0}')
    w = World(sup, tmp_path, gate=str(gate))
    w.send("one")
    w.step(tick=True)
    la = sup.seen[0]
    assert la.outcome == shimlaunch.STARTED
    applied = []
    real = w.host.apply_observation
    w.host.apply_observation = lambda s, obs, rel, now: (applied.append((s.sup_done, obs)), real(s, obs, rel, now),
                                                          applied.append((s.sup_done, None)))[1]
    assert w.until(lambda: w.s.launch is not la, tick=False), (la.handle.events, applied)
    (gate / "pause.after-release").unlink()     # (only now: a respawn may exec)
    assert la.handle.start_unknown
    done = [d for d, obs in applied if obs is None and d is not None]
    assert done and done[0] == "exit", f"the exit path, never REFUSED's: {applied}"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in sup.ids()


# ---------------------------------------------------------------- 6: stale results


def test_6_a_stale_result_is_never_applied(world, monkeypatch):
    """Pin 6: a result is applied only to its own session, incarnation and launch. The exit observation of the first
    launch, applied again after the session respawned (a REPLACED launch), and again after the session was closed,
    forgotten and opened anew (an OLD incarnation), changes nothing."""
    w = world
    kept = []
    real = w.host.apply_proofs
    w.host.apply_proofs = lambda results: (kept.extend(results), real(results))[1]
    w.send("one exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: w.s.launch is not la)
    old = [r for r in kept if r[2] is la and r[3].leader_code is not None]
    assert old, "an exit observation of the first launch"
    w.send("two")
    assert w.until(lambda: w.s.launch is not None)
    la2 = w.s.launch
    assert w.until(lambda: w.reported("turn_ended", 2))
    before = (w.s.launch, w.s.sup_done, w.s.child.leader_code, w.host.groups.state(la2.token))
    with w.runner.lock:
        assert real(old) == []
    assert (w.s.launch, w.s.sup_done, w.s.child.leader_code, w.host.groups.state(la2.token)) == before
    la2.handle.close_commands()             # (its CLI stopped through the shim's own EOF route: the test's cleanup)
    assert w.until(lambda: w.s.launch is None)
    w.host.close(SID)
    w.host.forget(SID)
    w.host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    with w.runner.lock:
        assert real(old) == [] and real([r for r in kept if r[2] is la2]) == []
    assert w.s.child is None and w.s.launch is None and w.s.sup_done is None


# ---------------------------------------------------------------- 7: a blocked proof read delays no sibling's KILL


def test_7_a_blocked_proof_read_never_delays_a_siblings_due_kill(rsup, monkeypatch, tmp_path):
    """Pin 7: the proof phase's marker read is made to block (on the loop thread, off the runner lock). Meanwhile an
    ordinary sibling's grace runs out: the deadline watchdog takes the runner lock and sends its KILL in under a
    second, and its turn's result, written meanwhile, is settled natively by the next pass once the read is let go
    (nothing about it is failed or changed by the wait). Stated limit: the loop's own next pass waits for the read."""
    from test_hosted_sessions import P2, msg, start
    from test_session_host import init, result
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    sib = start(senv, "sibling", project=P2)["session_id"]
    a = start(senv, f"hold {tmp_path / 'hold'}")["session_id"]
    rsup.chosen.add(a)
    runner.pass_once()
    runner.pass_once()
    [child] = rsup.spawner.children
    assert host.sessions[a].supervised and host.sessions[sib].in_flight is not None
    gate, inside = threading.Event(), threading.Event()
    real = shimchild.read_marker
    loop = []

    def read_marker(*args, **kw):
        if threading.current_thread() is loop[0]:
            inside.set()
            assert gate.wait(WAIT)
        return real(*args, **kw)
    monkeypatch.setattr(shimchild, "read_marker", read_marker)
    errors = []
    t = threading.Thread(target=lambda: _run(runner.pass_once, errors), daemon=True)
    loop.append(t)
    t.start()
    try:
        assert inside.wait(WAIT), "the proof read is blocked, on the loop thread"
        child.exits_on_terminate = False
        child.emit(init(sib), result(sib, text="SIBLING"))      # (its result, written while the loop is blocked)
        with runner.lock:                   # (taken at once: the loop thread holds no lock while it reads)
            runner.host._stop(host.sessions[sib], runner.clock())
        stopped = host.sessions[sib].stopping_since
        assert wait_for(lambda: runner.clock() - stopped >= host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        runner.enforce_deadlines()
        assert child.killed == 1 and time.monotonic() - began < 1.0
        assert t.is_alive(), "the read was still blocked when the KILL went"
    finally:
        gate.set()
        t.join(WAIT)
    assert errors == [], errors
    monkeypatch.undo()
    (tmp_path / "hold").write_text("")


def _run(fn, errors):
    try:
        fn()
    except BaseException as e:      # (reported by the test)
        errors.append(e)


# ---------------------------------------------------------------- 8: nothing under the runner lock; no numbers


class OwnedLock:
    """The runner lock, instrumented: the same native lock, with its owner recorded."""

    def __init__(self):
        self._lock = threading.Lock()
        self.owner = None

    def acquire(self, blocking=True, timeout=-1):
        got = self._lock.acquire(blocking, timeout)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self):
        self.owner = None
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()

    def mine(self) -> bool:
        return self.owner == threading.get_ident()


def test_8_no_marker_read_waitpid_or_journal_sync_under_the_runner_lock_and_no_number_on_any_thread(world, monkeypatch,
                                                                                                   tmp_path):
    """Pin 8 (A's pin): across a supervised session's whole life (the reserve, the launch, two turns, its exit, the
    release on proof), nothing reached while the runner lock is held by the calling thread reads a marker, waits on
    the shim's status (`waitpid`), syncs the journal, or takes a launch's own lock (held across those, by `release`).
    And no thread signals or probes a number of the supervised process (`os.kill`, `os.killpg`, the group listing),
    and its token is never asked `may_signal` nor vetoed."""
    w = world
    lock = OwnedLock()
    w.runner.lock = lock
    under, numbers = [], []

    def watch(name, real):
        def inner(*args, **kw):
            if lock.mine():
                under.append((name, [f"{os.path.basename(f.filename)}:{f.lineno}"
                                     for f in traceback.extract_stack(limit=8)[:-1]]))
            return real(*args, **kw)
        return inner
    monkeypatch.setattr(shimchild, "read_marker", watch("read_marker", shimchild.read_marker))
    monkeypatch.setattr(shimchild.ShimChild, "_observe", watch("waitpid", shimchild.ShimChild._observe))
    monkeypatch.setattr(shimjournal, "_sync_dir", watch("journal sync", shimjournal._sync_dir))
    monkeypatch.setattr(shimjournal, "_fullsync", watch("journal fullsync", shimjournal._fullsync))
    real_release = shimlaunch.release
    monkeypatch.setattr(shimlaunch, "release", watch("release (a launch's own lock)", real_release))
    real_kill, real_killpg = os.kill, os.killpg
    monkeypatch.setattr(os, "kill", lambda pid, sig: (numbers.append(("kill", pid, sig)), real_kill(pid, sig))[1])
    monkeypatch.setattr(os, "killpg", lambda pid, sig: (numbers.append(("killpg", pid, sig)),
                                                        real_killpg(pid, sig))[1])
    monkeypatch.setattr(node_groups, "group_members", lambda pgid: numbers.append(("members", pgid)) or None)
    tokens = []
    real_may, real_veto = w.host.groups.may_signal, w.host.groups.veto
    w.host.groups.may_signal = lambda token: (tokens.append(("may", token)), real_may(token))[1]
    w.host.groups.veto = lambda token: (tokens.append(("veto", token)), real_veto(token))[1]
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    w.send("two exit-after 0.2")
    assert w.until(lambda: w.s.launch is None)
    monkeypatch.undo()
    assert under == [], f"reached under the runner lock: {under}"
    ours = {n for n in (la.handle.pid, la.record.shim_pid, la.handle.cli_pid) if n is not None}
    ours |= {-n for n in ours}
    assert [c for c in numbers if c[1] in ours] == [], numbers
    assert [c for c in tokens if c[1] == la.token] == [], tokens
    assert la.lifecycle == shimlaunch.Launch.RELEASED


# ---------------------------------------------------------------- D: still failing closed while its CLI runs


def test_d_a_busy_supervised_sessions_stop_is_refused_while_an_ordinary_sibling_settles_and_is_killed_on_time(
        rsup, tmp_path):
    """D, and N3 for real: a supervised session is BUSY; the node goes past its self-stop deadline. The pass's
    self-stop (`stop_turns`, through `_served`) fails and stops the ordinary sibling's turn, refuses the supervised one
    (its turn neither failed nor its process signalled) and keeps the refusal for the end of the pass, which raises it
    once; the deadline watchdog then sends the sibling its due KILL on time, its own refusal for the supervised
    session said after the sibling was served."""
    from test_hosted_sessions import P2, start
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "hold"
    sib = start(senv, "sibling", project=P2)["session_id"]
    a = start(senv, f"hold {hold}")["session_id"]
    rsup.chosen.add(a)
    runner.pass_once()
    runner.pass_once()
    [child] = rsup.spawner.children
    child.exits_on_terminate = False
    sa, ss = host.sessions[a], host.sessions[sib]
    assert sa.supervised and sa.in_flight is not None and ss.in_flight is not None
    real = runner._silent
    runner._silent = lambda now=None: True
    try:
        with pytest.raises(SupervisedRouteUnfinished) as e:
            runner.pass_once()
        assert a in str(e.value)
        assert ss.in_flight is None and child.terminated == 1, "the sibling's turn failed and its process stopped"
        assert sa.in_flight is not None and not sa.ended, "the supervised turn neither failed nor stopped"
        stopped = ss.stopping_since
        assert wait_for(lambda: runner.clock() - stopped >= host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        runner.enforce_deadlines()          # (its stop_turns refuses the supervised one, after the sibling: logged)
        assert child.killed == 1 and time.monotonic() - began < 1.0
    finally:
        runner._silent = real
        hold.write_text("")


def test_d_a_supervised_refusal_inside_the_hosts_pass_skips_no_sibling(sup, tmp_path):
    """D, at the host's own pass: an idle supervised session's binding changes, so its next message would need its
    process restarted (a stop of a running CLI: C3-2b-4's). That route refuses for it ALONE, inside its pass; the
    ordinary sibling after it in the same pass still gets its turn written; the pass raises once, at its end, naming
    the supervised session; nothing of the supervised one changed."""
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id == SID
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                       probe=lambda pid, start: "gone", start_of=lambda pid: None)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT)
    host.send(SID, "first", message_id="1")
    host.tick()
    runner._launch_phase()
    s = host.sessions[SID]
    assert s.supervised
    host.tick()
    assert wait_for(lambda: (host.tick(), runner._launch_phase(), s.in_flight is None)[2]), "its first turn ended"
    s.bind = "3" * 64                       # (a re-grant: its process now runs with a binding it no longer has)
    host.send(SID, "second", message_id="2")
    host.send(SIB, "hello", message_id="1")
    with pytest.raises(SupervisedRouteUnfinished) as e:
        host.tick()
    assert SID in str(e.value) and SIB not in str(e.value)
    [child] = spawner.children
    assert child.turns() == ["hello"], "the sibling after it was served in the same pass"
    assert [m.id for m in s.inbox] == ["2"] and s.stopping_since is None and s.launch is not None


# ---------------------------------------------------------------- 9: production cannot select it


def test_9_the_view_is_reachable_only_through_the_seam():
    """Pin 9 (beside test_supervised_launch's static pins, kept): nothing under agent_comms/ constructs the view but
    the session host's attach, and nothing passes the seam."""
    import ast
    root = Path(__file__).resolve().parents[1] / "agent_comms"
    made = []
    for path in sorted(root.rglob("*.py")):
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == "SupervisedView":
                made.append(path.name)
            if isinstance(n, ast.Call) and any(k.arg == "supervision" for k in n.keywords):
                made.append(("supervision=", path.name))
    assert made == ["session_host.py"], made
