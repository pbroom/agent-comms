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

import json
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
from test_supervised_launch import (SID, SIB, WAIT, Sup, blocked_in_go, host_config, hsup,  # noqa
                                    install_stand_in, rsup, sup, wait_for)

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
            # (DESIGN_NOTES_FINAL_READS.md) the pass's look, with no lock held, as `pass_once` makes it first: an ended
            # process's stderr read waited for there (bounded), and the pass's 0.25 s budget for its reaps granted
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
    real_reserve, real_detach, real_apply = w.host._reserve, w.host._detach, w.host.apply_observation
    w.host._reserve = lambda s, argv: (order.append(("reserve", s.launch, s.child)), real_reserve(s, argv))[1]
    # (C3-2b-4c, review, finding 1) the release's detach, now run inside the lift's registry transition
    w.host._detach = lambda s: (order.append(("released", s.launch)), real_detach(s))[1]

    def apply(s, obs, rel, now):
        got = real_apply(s, obs, rel, now)
        if s.sup_seen == "exit" and not any(o[0] == "exit" for o in order):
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
    assert w.until(lambda: w.s.sup_settled or w.s.launch is not la, tick=False)
    ends = w.reported("turn_ended", 2)
    assert len(ends) == 1 and ends[0]["ok"] and "TWO" in ends[0]["text"], ends
    assert w.until(lambda: w.s.launch is None)


# ---------------------------------------------------------------- 2: a member survives the CLI


def test_2_a_cli_that_exits_while_a_member_survives_is_fenced_at_once_settled_once_released_when_it_goes(world,
                                                                                                         tmp_path):
    """Pin 2: the CLI ends its turn, leaves a member of its group alive and exits. The turn is settled once (its
    native result). From the exit's application the checkout is FENCED: a sibling start in that window is refused,
    nothing spawned. The handle and the record are kept, and the release is KEPT while the member lives; once the
    member is gone the shim proves the group empty and the release is applied. (Addendum to review round 2, M5) A
    message sent in that window is neither written nor answered by a respawn: the launch stays attached and the
    session takes no step until the release is applied; then it respawns, through a new launch, for that message.
    (C3-2b-4c, Q1) The member IGNORES TERM, and the grace is long: the cleanup stop's TERM is asked once the exit is
    settled, and the member lives on through the window."""
    w = world
    go = tmp_path / "member-go"
    w.host.kill_grace = 30.0        # (no cleanup KILL within this test: the member ends when the test says)
    w.send(f"one stubborn-member {go} exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: w.s.sup_seen == "exit")
    assert w.until(lambda: w.s.sup_cleanup and w.s.stopping_since is not None), "the cleanup stop, its TERM asked"
    spawned = []
    assert w.host.groups.start(w.s.cwd, ("run", "sibling"), lambda: spawned.append(1)) == (False, None)
    assert spawned == [] and w.host.groups.blocked(w.s.cwd)
    w.send("two")
    for _ in range(5):
        w.step()
    assert w.s.launch is la and la.launch_id in w.sup.ids() and la.handle.shim_poll() is None, "kept: no proof"
    assert [m.id for m in w.s.inbox] == ["2"] and w.s.writing is None and w.s.in_flight is None, \
        "the message waits: nothing written while the release is pending"
    assert w.reported("turn_ended", 2) == [] and w.s.attempt is None, "no respawn, nothing failed"
    go.write_text("")
    assert w.until(lambda: w.s.launch is not la)
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in w.sup.ids()
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and ends[0]["ok"], ends
    assert w.until(lambda: w.reported("turn_ended", 2)), "it respawned for the message once the release was applied"
    assert w.reported("turn_ended", 2)[0]["ok"] and w.s.launch is not la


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
    assert w.until(lambda: w.s.sup_seen == "lost" and w.s.sup_settled)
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
    assert w.until(lambda: w.s.sup_seen == "lost" and w.s.sup_settled)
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
    assert w.until(lambda: w.s.sup_seen == "refused" or w.s.launch is not la, tick=False), \
        (w.s.launch, w.s.sup_seen, la.handle.shim_poll(), la.handle.events, getattr(w.s.child, "proof", None))
    assert la.handle.refused()
    assert w.until(lambda: w.s.launch is not la, tick=False)
    (gate / "fail-boot").unlink()           # (only now: a respawn may boot)
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in sup.ids()
    assert [m.id for m in w.s.inbox] == ["1"] and w.reported("turn_ended") == [], "it waits, as for no start"
    # (Review round 3, R7) never stranded: the starting message, requeued, is retried by a new start, and answered
    assert w.until(lambda: w.reported("turn_ended", 1)), "retried by a new start"
    assert w.reported("turn_ended", 1)[0]["ok"] and w.s.launch is not la


def test_l5_a_refusing_supervisor_is_retried_with_a_bound(sup, tmp_path):
    """L5: a shim that refuses EVERY start (exits 2 before any fork, after GO went). The starting message is retried
    a bounded number of times (REFUSED_STARTS_MAX starts in all), each start only after the previous refusal's
    release (never beside an unproved group), with a growing backoff between them; at the bound the message fails
    ONCE with the stated reason (a start that could not be made). When the shim stops refusing, the session runs its
    next message as usual."""
    gate = tmp_path / "gate"
    gate.mkdir()
    (gate / "fail-boot").write_text("")
    w = World(sup, tmp_path, gate=str(gate))
    starts = []

    def started(la):
        starts.append((time.monotonic(), [x.lifecycle for x in sup.seen if x is not la]))
        la.handle._kill_shim(signal.SIGSTOP)
    sup.at["started"] = started
    sup.at["went"] = lambda la: la.handle._kill_shim(signal.SIGCONT)
    def step(tick=True):
        if tick:
            try:
                with w.runner.lock:
                    w.runner._emit(w.host.tick())
            except SupervisedRouteUnfinished:
                pass    # (a write into a refused shim's pipe before its refusal is observed: the pass refuses that
                #         stop loudly, C3-2b-4b's, and completes, as the runner's own pass does)
        w.runner._launch_phase()
    w.step = step
    w.send("one")
    assert w.until(lambda: w.reported("turn_ended", 1), timeout=WAIT), (
        len(starts), w.s.inbox, w.s.writing, w.s.in_flight, w.s.launch and w.s.launch.lifecycle, w.s.sup_seen,
        w.s.sup_settled, w.s.child and (w.s.child.leader_code, w.s.child.shim_status, w.s.child.proof), w.s.ended,
        w.s.attempt, [e["kind"] for _, e in w.runner.pending])
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and not ends[0]["ok"] and ends[0]["detail"] == SessionHost.REFUSED_STARTS[:300], ends
    assert len(starts) == session_host.REFUSED_STARTS_MAX, starts
    assert all(all(state == shimlaunch.Launch.RELEASED for state in prior) for _, prior in starts), \
        "each start only after every earlier refusal's release"
    gaps = [b[0] - a[0] for a, b in zip(starts, starts[1:])]
    assert all(gap >= backoff for gap, backoff in zip(gaps, session_host.REFUSED_BACKOFF_SECONDS)), gaps
    for _ in range(3):
        w.step()
    assert len(w.reported("turn_ended", 1)) == 1 and len(starts) == session_host.REFUSED_STARTS_MAX, "no more"
    (gate / "fail-boot").unlink()
    sup.at.clear()
    w.send("two")
    assert w.until(lambda: w.reported("turn_ended", 2))
    assert w.reported("turn_ended", 2)[0]["ok"], "usable again once the shim stops refusing"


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
    w.host.apply_observation = lambda s, obs, rel, now: (applied.append((s.sup_seen, obs)), real(s, obs, rel, now),
                                                          applied.append((s.sup_seen, None)))[1]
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
    before = (w.s.launch, w.s.sup_seen, w.s.child.leader_code, w.host.groups.state(la2.token))
    with w.runner.lock:
        assert real(old) == []
    assert (w.s.launch, w.s.sup_seen, w.s.child.leader_code, w.host.groups.state(la2.token)) == before
    la2.handle.close_commands()             # (its CLI stopped through the shim's own EOF route: the test's cleanup)
    assert w.until(lambda: w.s.launch is None)
    w.host.close(SID)
    w.host.forget(SID)
    w.host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    with w.runner.lock:
        assert real(old) == [] and real([r for r in kept if r[2] is la2]) == []
    assert w.s.child is None and w.s.launch is None and w.s.sup_seen is None and not w.s.sup_settled


# ---------------------------------------------------------------- 7: a blocked proof read delays no sibling's KILL


class BlockedReads:
    """(C3-2b-4a, review round 1, R2) Every marker read made on a proof READER thread blocks until `gate` is set (a
    read on any other thread, the loop's included, is recorded in `elsewhere`: there must be none from the host's
    proof phase). `started` counts the reads begun by readers, per marker path."""

    def __init__(self, monkeypatch):
        self.gate, self.inside, self.elsewhere, self.started = threading.Event(), threading.Event(), [], {}
        real = shimchild.read_marker

        def read_marker(path, *args, **kw):
            if threading.current_thread().name.startswith("proof-reader-"):
                self.started[path] = self.started.get(path, 0) + 1
                self.inside.set()
                assert self.gate.wait(WAIT * 3)
            else:
                self.elsewhere.append((threading.current_thread().name, path))
            return real(path, *args, **kw)
        monkeypatch.setattr(shimchild, "read_marker", read_marker)


def test_7_a_blocked_proof_read_never_delays_a_siblings_due_kill(rsup, monkeypatch, tmp_path):
    """Pin 7: the marker read is made to block, ON ITS PROOF READER THREAD (C3-2b-4a review round 1, R2: no marker
    is read on the loop thread any more). The loop's passes go on meanwhile; an ordinary sibling's grace runs out: the
    deadline watchdog takes the runner lock and sends its KILL in under a second, and the loop's NEXT passes reap it
    while the read is still blocked (the limit that the loop's next pass waits for the read is retired for marker
    reads); exactly one read was started for the launch across those passes. (Review round 1, decision 1) A marker is read only for
    a launch whose shim's end is applied, so the read blocked here is that of a launch whose shim is gone."""
    from test_hosted_sessions import P2, msg, start
    from test_session_host import init, result
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    sib = start(senv, "sibling", project=P2)["session_id"]
    a = start(senv, f"one exit-on {tmp_path / 'quit'}")["session_id"]
    rsup.chosen.add(a)
    runner.pass_once()
    runner.pass_once()
    [child] = rsup.spawner.children
    assert host.sessions[a].supervised and host.sessions[sib].in_flight is not None
    la = host.sessions[a].launch
    (tmp_path / "quit").write_text("")
    assert wait_for(lambda: la.handle._pump() and la.handle._observe() is not None), "its shim is gone"
    reads = BlockedReads(monkeypatch)
    try:
        for _ in range(3):
            runner.pass_once()              # (each returns: the loop thread never waits for the read)
        assert reads.inside.wait(WAIT), "the proof read is blocked, on its reader thread"
        child.exits_on_terminate = False
        child.emit(init(sib), result(sib, text="SIBLING"))      # (its result, written while the read is blocked)
        with runner.lock:
            runner.host._stop(host.sessions[sib], runner.clock())
        stopped = host.sessions[sib].stopping_since
        assert wait_for(lambda: runner.clock() - stopped >= host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        runner.enforce_deadlines()
        assert child.killed == 1 and time.monotonic() - began < 1.0
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sib].child is None)[1]), \
            "the killed sibling reaped by the loop's passes, the read still blocked"
        assert host.readers.outstanding and reads.started == {la.handle.marker: 1}, "one read, still outstanding"
        assert reads.elsewhere == [], reads.elsewhere
    finally:
        reads.gate.set()
    assert wait_for(lambda: (runner.pass_once(), host.sessions[a].launch is None)[1]), "released once it returns"
    monkeypatch.undo()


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


# ---------------------------------------------------------------- D: (C3-2b-4b-1) its stop is built, by command


def test_d_a_busy_supervised_sessions_self_stop_is_made_by_command_as_an_ordinary_siblings(rsup, tmp_path):
    """D, and N3 for real; rewritten by C3-2b-4b-1 (the stop of a running supervised CLI is built). A supervised
    session and an ordinary sibling are BUSY; the node goes past its self-stop deadline. The pass's self-stop
    (`stop_turns`, through `_served`) fails BOTH turns with the SAME reason and stops both processes: the sibling's
    as on main, the supervised one's by COMMAND (fenced, its stdin cut off, TERM queued; never a number). Nothing is
    refused. The deadline watchdog then sends the sibling its due KILL on time."""
    from test_hosted_sessions import P2, msg, start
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
    la = sa.launch
    real = runner._silent
    runner._silent = lambda now=None: True
    try:
        runner.pass_once()                  # (no refusal)
        assert ss.in_flight is None and child.terminated == 1, "the sibling's turn failed and its process stopped"
        assert sa.in_flight is None and sa.stopping_since is not None and sa.child.cut and sa.sup_cmd is None, \
            "the supervised turn failed and its stop committed, TERM queued"
        runner._silent = real
        assert wait_for(lambda: (runner.pass_once(), msg(senv, a, 1)["state"] == msg(senv, sib, 1)["state"]
                                 == "failed")[1]), "both turns' failures reach the hub"
        assert msg(senv, a, 1)["detail"] == msg(senv, sib, 1)["detail"], (msg(senv, a, 1), msg(senv, sib, 1))
        runner._silent = lambda now=None: True
        stopped = ss.stopping_since
        assert wait_for(lambda: runner.clock() - stopped >= host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        runner.enforce_deadlines()
        assert child.killed == 1 and time.monotonic() - began < 1.0
        assert wait_for(lambda: la.handle.shim_poll() is not None), "the supervised CLI stopped by its supervisor"
    finally:
        runner._silent = real
        hold.write_text("")


def test_d_a_supervised_binding_restart_inside_the_hosts_pass_is_made_by_command(sup, tmp_path):
    """D, at the host's own pass; rewritten by C3-2b-4b-1. An idle supervised session's binding changes, so its next
    message needs its process restarted: its stop is made by COMMAND inside its pass (committed: fenced, stdin cut
    off, TERM queued), the message waits in its inbox, and the ordinary sibling after it in the same pass still gets
    its turn written. Nothing is refused. Once the stopped launch is released on proof, the next process takes the
    message."""
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id == SID
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                       probe=lambda pid, start: "gone", start_of=lambda pid: None)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    other = tmp_path / "sib-checkout"       # (its own checkout: the stop fences the supervised one's, as main's does)
    other.mkdir()
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.send(SID, "first", message_id="1")
    host.tick()
    runner._launch_phase()
    s = host.sessions[SID]
    assert s.supervised
    host.tick()
    assert wait_for(lambda: (host.tick(), runner._launch_phase(), s.in_flight is None)[2]), "its first turn ended"
    la = s.launch
    s.bind = "3" * 64                       # (a re-grant: its process now runs with a binding it no longer has)
    host.send(SID, "second", message_id="2")
    host.send(SIB, "hello", message_id="1")
    host.tick()                             # (no refusal)
    [child] = spawner.children
    assert child.turns() == ["hello"], "the sibling after it was served in the same pass"
    assert [m.id for m in s.inbox] == ["2"] and s.stopping_since is not None and s.child.cut and s.launch is la
    assert host.groups.state(la.token) == node_groups.Groups.STOPPING
    assert wait_for(lambda: (host.tick(), runner._launch_phase(), s.launch is not None and s.launch is not la)[2]), \
        "released on proof, then a new process for the message"
    assert la.lifecycle == shimlaunch.Launch.RELEASED


# ---------------------------------------------------------------- 9: production cannot select it


def open_fds() -> int:
    """The process's open descriptors, after a collection (what an unreachable object would have closed is closed)."""
    import gc
    gc.collect()
    return len(os.listdir("/dev/fd"))


def _life(w, text="two exit-after 0.2"):
    """One whole supervised life through the seam: start, two turns, the exit, the release on proof."""
    n = w.n
    w.send("one")
    la = attached(w) if w.s.launch is None else w.s.launch
    assert w.until(lambda: w.reported("turn_ended", n + 1))
    w.send(text)
    assert w.until(lambda: w.reported("turn_ended", n + 2))
    assert w.until(lambda: w.s.launch is None)
    assert la.lifecycle == shimlaunch.Launch.RELEASED
    return la


def test_fds_i_a_whole_supervised_life_leaves_no_descriptor_open(world):
    """(Review round 4) A whole supervised life through the seam (start, two turns, exit, release on proof) leaves
    no descriptor open in the node: the count after a second life equals the count after the first."""
    w = world
    _life(w)
    first = open_fds()
    _life(w)
    second = open_fds()
    assert second == first, (first, second)


def test_fds_ii_a_refused_start_leaves_no_descriptor_open(sup, tmp_path):
    """(Review round 4) A refused start (the shim exits 2 before any fork), released on that evidence, leaves no
    descriptor open: the count after a second refused start equals the count after the first."""
    gate = tmp_path / "gate"
    gate.mkdir()
    w = World(sup, tmp_path, gate=str(gate))
    _life(w)
    counts = []
    for n in range(2):
        (gate / "fail-boot").write_text("")
        sup.at["started"] = lambda la: la.handle._kill_shim(signal.SIGSTOP)
        sup.at["went"] = lambda la: la.handle._kill_shim(signal.SIGCONT)
        w.send(f"refused {n}")
        w.step(tick=True)
        la = w.s.launch
        assert la is not None and w.until(lambda: w.s.launch is not la, tick=False)
        assert la.lifecycle == shimlaunch.Launch.RELEASED and la.handle.refused()
        (gate / "fail-boot").unlink()
        sup.at.clear()
        assert w.until(lambda: not w.s.inbox and w.s.in_flight is None), "the message retried and answered"
        assert w.until(lambda: (w.s.launch is not None) and w.s.child is not None)
        _settle_idle(w)
        counts.append(open_fds())
    assert counts[1] == counts[0], counts


def _settle_idle(w):
    """End the session's current process the ordinary way (it exits by itself, released on proof), so a count is taken
    with no process attached."""
    w.send("bye exit-after 0.2")
    assert w.until(lambda: w.s.launch is None)


def test_fds_iii_a_start_withdrawn_after_go_and_swept_leaves_no_descriptor_open(hsup):
    """(Review round 4) A start withdrawn after GO went, given up and released by the sweep on its proof, leaves no
    descriptor open: the count after a second such start equals the count after the first."""
    host = hsup.host
    counts = []
    for n in range(2):
        host.send(SID, f"go {n}", message_id=str(10 + n))
        host.tick()
        hsup.at["went"] = lambda la: host.close(SID)
        [a] = host.reserved_attempts()
        host.run_attempt(a)
        give_up = host.attach_attempts()
        host.give_up(give_up)
        la = a.launch
        assert give_up == [la] and la.lifecycle == shimlaunch.Launch.ABANDONED
        assert wait_for(lambda: la.handle.shim_poll() is not None)
        assert wait_for(lambda: (host.sweep(), la.lifecycle == shimlaunch.Launch.RELEASED)[1]), "the host's sweep"
        hsup.at.clear()
        host.forget(SID)
        host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
        counts.append(open_fds())      # (the test still holds `a` and `la`: the product must close them itself)
    assert counts[1] == counts[0], counts


def test_review_f2_a_swept_launch_whose_job_still_runs_is_closed_once_it_completes(hsup, monkeypatch):
    """(C3-2b-4c, Sol's review F2) A start withdrawn after GO and given up (parked). The sweep hands its release to a
    worker, whose journal removal is HELD. A pass's application scans the parked launches meanwhile: the job still
    runs, so the launch is left recorded. The removal completes; the launch is released and unparked (no later sweep
    sees it again); the next collection closes its handle."""
    host = hsup.host
    host.send(SID, "go 0", message_id="10")
    host.tick()
    hsup.at["went"] = lambda la: host.close(SID)
    [a] = host.reserved_attempts()
    host.run_attempt(a)
    give_up = host.attach_attempts()
    host.give_up(give_up)
    la = a.launch
    assert give_up == [la] and la.lifecycle == shimlaunch.Launch.ABANDONED
    assert wait_for(lambda: la.handle.shim_poll() is not None)
    closes, real_close = [], la.handle.close
    monkeypatch.setattr(la.handle, "close", lambda: (closes.append(1), real_close())[1])
    gate, inside, real_remove = threading.Event(), threading.Event(), hsup.journal.remove

    def remove(launch_id):
        inside.set()
        assert gate.wait(WAIT * 2)
        return real_remove(launch_id)
    monkeypatch.setattr(hsup.journal, "remove", remove)
    try:
        assert wait_for(lambda: (host.sweep(), inside.is_set())[1]), "its release job inside the removal"
        host.apply_removed()
        assert la.launch_id in host.releasers.outstanding and closes == []
    finally:
        gate.set()
    assert wait_for(lambda: la.lifecycle == shimlaunch.Launch.RELEASED), "released by its job"
    assert la not in hsup.owners.parked()
    assert wait_for(lambda: (host.apply_removed(), closes == [1])[1]), "its handle closed once its job was collected"
    hsup.at.clear()


def test_fds_iv_a_settled_lost_launch_keeps_a_bounded_set_open(world):
    """(Review round 4) A LOST launch, settled (HELD for a person), keeps its handle attached, so its descriptors stay
    open: exactly FOUR per launch (DESIGN_NOTES): the command pipe's write end, the CLI's stdin and stdout pipe ends
    (the view's I/O), and the session's transcript. The event pipe is closed (drained to its EOF); the marker, the
    journal and the logs hold none open. Passes after it open nothing more."""
    w = world
    _life(w)
    before = open_fds()
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", w.n))
    la.handle._kill_shim()
    assert w.until(lambda: w.s.sup_seen == "lost" and w.s.sup_settled)
    held = open_fds()
    for _ in range(4):
        w.step()
    assert open_fds() == held, "nothing more opened by later passes"
    assert held - before == 4, (before, held)
    assert la.handle._evt is None and la.handle._cmd is not None and w.s.transcript_fd is not None
    assert w.s.child._io is la.handle.piped_io


def test_l6_a_release_whose_bookkeeping_raises_still_closes_the_launchs_pipes(world):
    """(C3-2b-4a, L6(a)) The release is applied and its I/O raises after the attachment was cleared (its state save
    fails once; C3-2b-4c: `_released_io`, after the detach). The launch phase still closes that released launch's
    handle (its command pipe's raw descriptor among them): a whole life with that failure leaves no descriptor open."""
    import errno
    w = world
    _life(w)
    before = open_fds()
    real_save, real_io, armed = w.host._save_state, w.host._released_io, {"on": False, "n": 0}

    def released_io(s, *a, **k):
        armed["on"] = True
        try:
            return real_io(s, *a, **k)
        finally:
            armed["on"] = False

    def save():
        if armed["on"] and armed["n"] == 0:
            armed["n"] = 1
            raise OSError(errno.ENOSPC, "injected: the state save failed")
        return real_save()
    w.host._released_io, w.host._save_state = released_io, save
    la = _life(w)
    assert armed["n"] == 1, "the failure was injected"
    assert la.handle._cmd is None, "its command pipe closed"
    assert open_fds() == before, (before, open_fds())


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


# ---------------------------------------------------------------- review round 1


def releases_spy(monkeypatch, w: World, la_of=lambda: None):
    """Every release the proof phase asks (`shimlaunch.release`, or since C3-2b-4c Q2 the worker's half of an attached
    launch's, `shimlaunch.remove_record`): (the launch, the turn reports seen then, a mark set by the test), in order.
    (The report count is taken on the worker's thread when it runs: after the request, never before it.)"""
    calls, mark = [], {"after": None}
    real, real_remove = shimlaunch.release, shimlaunch.remove_record

    def release(groups, journal, owners, la, *a, **k):
        calls.append((la, len(w.reported("turn_ended")), mark["after"]))
        return real(groups, journal, owners, la, *a, **k)

    def remove_record(groups, journal, owners, la, *a, **k):
        calls.append((la, len(w.reported("turn_ended")), mark["after"]))
        return real_remove(groups, journal, owners, la, *a, **k)
    monkeypatch.setattr(shimlaunch, "release", release)
    monkeypatch.setattr(shimlaunch, "remove_record", remove_record)
    return calls, mark


def once(fn, snapshot=None):
    """`fn` made to raise ONCE (an injected fault), then itself. `snapshot()`, if given, is taken AT the fault (what
    the session, the registry and the journal say then), into `state["at"]`."""
    state = {"n": 0, "at": None}

    def inner(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            if snapshot is not None:
                state["at"] = snapshot()
            raise RuntimeError("injected: the bookkeeping step raised once")
        return fn(*a, **k)
    inner.state = state
    return inner


def step_ignoring(w: World) -> None:
    try:
        w.step()
    except RuntimeError:
        pass


@pytest.mark.parametrize("where", ["final-read", "settle"])
def test_r1_an_exits_bookkeeping_that_raises_keeps_the_fence_and_is_finished_once_before_any_release(world,
                                                                                                    monkeypatch,
                                                                                                    where):
    """R1: the CLI exits mid-turn (code 3, before its turn's result). The exit is applied: FENCED at once. Its
    bookkeeping is made to raise once (the final read, or the turn's settlement). At that fault the checkout is fenced,
    the record there, no release attempted, the turn not settled; after it the fence is kept. A later apply finishes
    ONLY the unfinished work: the turn is settled exactly once; only then is the release authorized, and made on the
    proof. (Addendum to review round 2, M4) The shim's end is reaped (through its handle) BEFORE the first observation,
    so the exit and the shim's end are applied together and the proof is there to be read from that same pass on:
    only the unfinished bookkeeping keeps the release back, whatever the timing."""
    w = world
    w.send("crash")
    la = attached(w)
    calls, _ = releases_spy(monkeypatch, w)

    def tick_only():
        with w.runner.lock:
            w.runner._emit(w.host.tick())
    assert wait_for(lambda: (tick_only(), w.s.in_flight is not None)[1]), "the turn written (no proof phase yet)"
    assert wait_for(lambda: la.handle._pump() and la.handle._observe() is not None), "its CLI and its shim are gone"
    assert w.s.sup_seen is None
    reads = []
    real_reads = w.host._final_reads
    w.host._final_reads = lambda s, now, out: (reads.append(1), real_reads(s, now, out))[1]
    name = "_final_reads" if where == "final-read" else "_went_by_itself"
    hurt = once(getattr(w.host, name), lambda: (w.host.groups.state(la.token), w.host.groups.blocked(w.s.cwd),
                                                la.launch_id in w.sup.ids(), list(calls),
                                                len(w.reported("turn_ended", 1)), w.s.sup_settled))
    setattr(w.host, name, hurt)
    assert wait_for(lambda: (step_ignoring(w), hurt.state["n"] >= 1)[1]), "the exit's bookkeeping was reached"
    assert hurt.state["at"] == (STOPPING, True, True, [], 0, False), hurt.state["at"]
    assert w.host.groups.blocked(w.s.cwd) or w.s.launch is not la, "the fence kept after the fault"
    assert w.until(lambda: w.s.launch is not la)
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and not ends[0]["ok"] and "code 3" in ends[0]["detail"], ends
    assert calls and all(seen == 1 for _, seen, _ in calls), "every release came after the turn was settled once"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in w.sup.ids()
    if where == "settle":
        assert len(reads) == 1, "the final reads were made once: a later pass finished only the settlement"


def test_rr1_bookkeeping_still_failing_when_the_proof_result_arrives_keeps_the_release_back(world, monkeypatch):
    """(C3-2b-4a review round 1, R2) The proof read is now a reader's, so its result arrives a pass or more after the
    exit is applied: R1's fault-once above is healed before it. Here the exit's settlement keeps raising until twice
    AFTER the reader's result has been collected, so a proof step meets a proving result with its bookkeeping
    unfinished: no release is made then (only completed bookkeeping authorizes one); a later pass settles the turn
    once, then releases."""
    w = world
    w.send("crash")
    la = attached(w)
    calls, _ = releases_spy(monkeypatch, w)

    def tick_only():
        with w.runner.lock:
            w.runner._emit(w.host.tick())
    assert wait_for(lambda: (tick_only(), w.s.in_flight is not None)[1]), "the turn written (no proof phase yet)"
    assert wait_for(lambda: la.handle._pump() and la.handle._observe() is not None), "its CLI and its shim are gone"
    real = w.host._went_by_itself
    state = {"raised": 0, "after": 0}

    def went(*a, **k):
        present = any(key[2] == la.launch_id for key in w.host.readers.results)
        if not present or state["after"] < 2:
            state["raised"] += 1
            state["after"] += present
            raise RuntimeError("injected: the settlement raises until twice after the proof result is in")
        return real(*a, **k)
    w.host._went_by_itself = went
    assert w.until(lambda: w.s.launch is not la)
    assert state["raised"] >= 1
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and not ends[0]["ok"] and "code 3" in ends[0]["detail"], ends
    assert calls and all(seen == 1 for _, seen, _ in calls), "every release came after the turn was settled once"
    assert la.lifecycle == shimlaunch.Launch.RELEASED


def test_r1_lost_bookkeeping_that_raises_keeps_the_checkout_held_and_fails_the_turn_once_next_pass(world,
                                                                                                  monkeypatch,
                                                                                                  tmp_path):
    """R1, LOST: the shim is killed through its handle mid-turn; the loss is applied (HELD at once) and its
    bookkeeping raises once before the turn is failed. HELD stays; the next pass fails the turn ONCE with the stated
    reason; nothing is ever released."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    calls, _ = releases_spy(monkeypatch, w)
    assert w.until(lambda: w.s.in_flight is not None)
    hurt = once(w.host._final_reads, lambda: (w.host.groups.state(la.token), len(w.reported("turn_ended", 1))))
    w.host._final_reads = hurt
    la.handle._kill_shim()
    assert wait_for(lambda: (step_ignoring(w), hurt.state["n"] >= 1)[1])
    assert hurt.state["at"] == (HELD, 0), hurt.state["at"]
    assert w.host.groups.state(la.token) == HELD
    for _ in range(4):
        step_ignoring(w)
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and ends[0]["detail"] == SessionHost.LOST_DETAIL[:300], ends
    assert w.host.groups.state(la.token) == HELD and calls == [] and la.launch_id in w.sup.ids()
    hold.write_text("")


def test_r1_one_sessions_bookkeeping_that_raises_skips_no_other_session_in_the_same_apply(sup, tmp_path):
    """R1, across sessions: two supervised sessions (A first, B after it, each in its own checkout) both exit mid-turn
    before one proof pass observes them. A's settlement raises once. In that SAME apply, B's exit is still fenced and
    settled (one session's fault skips no other); A's fence is kept, and a later pass settles A once and releases it.
    (Part 0, P1) Both CLIs exit before ready, so each settlement needs its stderr text (the start-mode correction),
    read off the lock. A settlement whose text is not in memory yet WAITS for a later pass (not a skip), which made
    this pin fail once in a serial run. Both texts are now in memory before the first apply (the same read the
    settlement submits), and B's read is made slow on purpose, so the race is certain without that step."""
    other = tmp_path / "b-checkout"
    other.mkdir()
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id in (SID, SIB)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    # (The serial run's failure, made certain) B's stderr read, made off the lock for its start-mode correction, is
    # SLOW: in the apply in which A's settlement raises, B's text would not be in memory yet, so B would be seen and
    # fenced but its settlement would wait for a later pass (it is not skipped: it waits for its text)
    fr, real_read = host.final_reads, host.final_reads._read

    def slow_for_b(key, *args, **kw):
        if key[0] == SIB:
            time.sleep(1.0)
        return real_read(key, *args, **kw)
    fr._read = slow_for_b
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.send(SID, "crash", message_id="1")
    host.send(SIB, "crash", message_id="1")
    a, b = host.sessions[SID], host.sessions[SIB]

    def tick_only():
        with runner.lock:
            runner._emit(host.tick())

    def step():
        tick_only()
        try:
            runner._launch_phase()
        except RuntimeError:
            pass
    assert wait_for(lambda: (step(), a.launch is not None and b.launch is not None)[1]), "both started"
    la_a, la_b = a.launch, b.launch
    assert wait_for(lambda: (tick_only(), la_a.handle._pump(), la_b.handle._pump(),
                             la_a.handle.leader_code is not None and la_b.handle.leader_code is not None)[-1]), \
        "both CLIs exited, neither yet applied"
    assert a.sup_seen is None and b.sup_seen is None

    def text_in_memory(s) -> bool:
        # the read the settlement would submit (the same key and file), made now and waited for off the lock
        key = host._stderr_key(s)
        fr.submit(key, s.session_id, host.sessions_dir / f"{s.session_id}.stderr.log", s.stderr_from)
        fr.start()
        fr.wait_for(key, 0.2)
        return fr.result(key) is not None
    assert host._stderr_due(a) and host._stderr_due(b)
    assert wait_for(lambda: text_in_memory(a) and text_in_memory(b)), \
        "both start-mode texts in memory: neither settlement can wait for its text in the apply below"
    fault = {"n": 0}
    real_went = host._went_by_itself

    def went(s, *args):
        if s is a and fault["n"] == 0:
            fault["n"] = 1
            raise RuntimeError("injected: A's settlement raised once")
        return real_went(s, *args)
    host._went_by_itself = went
    at, real_apply = [], host.apply_proofs

    def apply(results):
        before = fault["n"]
        try:
            return real_apply(results)
        finally:
            if fault["n"] > before:         # (the apply in which A's fault happened)
                at.append((host.groups.state(la_a.token), a.sup_settled, host.groups.state(la_b.token),
                           b.sup_seen, b.sup_settled))
    host.apply_proofs = apply
    assert wait_for(lambda: (step(), fault["n"] == 1)[1]), "A's settlement was reached"
    assert at == [(STOPPING, False, STOPPING, "exit", True)], at
    assert wait_for(lambda: (step(), a.launch is not la_a and b.launch is not la_b)[1]), "both released on proof"
    for sid in (SID, SIB):
        ends = [e for s_, e in runner.pending if s_ == sid and e["kind"] == "turn_ended" and e.get("message") == 1]
        assert len(ends) == 1 and not ends[0]["ok"] and "code 3" in ends[0]["detail"], (sid, ends)
    assert la_a.lifecycle == la_b.lifecycle == shimlaunch.Launch.RELEASED


def test_r2_a_known_exit_is_fenced_before_another_launchs_proof_read_can_block(sup, tmp_path, monkeypatch):
    """R2: two supervised sessions (A, B, each in its own checkout) and an ordinary sibling. A's CLI ends its turn and
    exits while a member of its group survives; B's marker read is made to block. The proof phase observes every
    launch WITHOUT blocking first (events, the shim's status), and applies and FENCES every terminal observation
    under the runner lock before any marker read: so while B's read is blocked, a start in A's checkout is REFUSED,
    and the watchdog still sends the sibling its due KILL in under a second. (Decision 1: a marker is read only for a
    launch whose shim's end is applied, so B's blocked read is that of B's ended launch.) (C3-2b-4a, review round 1,
    R2: B's read now blocks on its proof READER thread, and the launch phase itself RETURNS while it is blocked: before,
    the loop thread was what blocked, and this asserted it was still inside the read.)"""
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    other, third = tmp_path / "b-checkout", tmp_path / "sib-checkout"
    other.mkdir()
    third.mkdir()
    OTHER = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id in (SID, SIB)
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                       probe=lambda pid, start: "gone", start_of=lambda pid: None)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    go, quit_b = tmp_path / "member-go", tmp_path / "b-quit"
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.open(OTHER, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(third))
    host.send(SIB, f"b exit-on {quit_b}", message_id="1")
    host.send(OTHER, "sibling", message_id="1")

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()
    assert wait_for(lambda: (step(), host.sessions[SIB].launch is not None and host.sessions[SIB].in_flight is None)[1])
    host.send(SID, f"one leave-member {go} exit-after 0.2", message_id="1")
    assert wait_for(lambda: (step(), host.sessions[SID].launch is not None)[1])
    a, b = host.sessions[SID], host.sessions[SIB]
    la_a, la_b = a.launch, b.launch

    def tick_only():                        # (the pass's locked section alone: no proof phase observes A yet)
        with runner.lock:
            runner._emit(host.tick())
    assert wait_for(lambda: (tick_only(), a.in_flight is None and a.writing is None and not a.inbox)[1]), \
        "A's turn written and answered"
    assert wait_for(lambda: (la_a.handle._pump(), la_a.handle.leader_code is not None)[1]), "A's CLI exited"
    assert host.groups.state(la_a.token) == LIVE and not host.groups.blocked(a.cwd), "not yet applied"
    quit_b.write_text("")
    assert wait_for(lambda: la_b.handle._pump() and la_b.handle._observe() is not None), "B's shim is gone"
    [child] = spawner.children
    child.exits_on_terminate = False
    gate, inside = threading.Event(), threading.Event()
    real = shimchild.read_marker

    def read_marker(path, *args, **kw):
        if path == la_b.handle.marker:
            inside.set()
            assert gate.wait(WAIT)
        return real(path, *args, **kw)
    monkeypatch.setattr(shimchild, "read_marker", read_marker)
    errors = []
    t = threading.Thread(target=lambda: _run(runner._launch_phase, errors), daemon=True)
    t.start()
    try:
        assert inside.wait(WAIT), "B's proof read is blocked"
        spawned = []
        assert host.groups.start(a.cwd, ("run", "x"), lambda: spawned.append(1)) == (False, None) and not spawned, \
            "A's checkout is fenced while B's read is blocked"
        assert host.groups.state(la_a.token) == STOPPING
        with runner.lock:
            host._stop(host.sessions[OTHER], runner.clock())
        stopped = host.sessions[OTHER].stopping_since
        assert wait_for(lambda: runner.clock() - stopped >= host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        runner.enforce_deadlines()
        assert child.killed == 1 and time.monotonic() - began < 1.0
        t.join(WAIT)
        assert not t.is_alive() and not gate.is_set(), "the launch phase returned, B's read still blocked"
        assert host.readers.outstanding == {
            la_b.launch_id: (SIB, b.gen, la_b.launch_id)}, "B's one read, outstanding on its reader"
    finally:
        gate.set()
        t.join(WAIT)
        go.write_text("")
    assert errors == [], errors


@pytest.fixture(params=["low-fds", "high-fds"])
def fds(request):
    """(Review round 4) "high-fds": about 1100 descriptors held for the whole test, so every descriptor it opens (the
    shims' pipes among them) is numbered above FD_SETSIZE (1024), as in a whole-suite run whose earlier tests left
    that many open. Nothing the test waits on may depend on a descriptor's number (`select.select` refuses one past
    FD_SETSIZE: `poll` does not). (C3-2b-4a, L6(b)) Skipped where the soft descriptor limit is too low to hold that
    many (macOS shells default to 256); every descriptor is opened inside the `try`, so one that fails to open leaks
    none of those already opened."""
    import resource
    held = []
    if request.param == "high-fds" and resource.getrlimit(resource.RLIMIT_NOFILE)[0] < 1200:
        pytest.skip("the soft RLIMIT_NOFILE is below 1200: descriptors past FD_SETSIZE cannot be held")
    try:
        if request.param == "high-fds":
            r, w = os.pipe()
            held += [r, w]
            while held[-1] < 1100:
                held.append(os.dup(w))
        yield request.param
    finally:
        for fd in held:
            os.close(fd)


def test_r2_an_exit_first_seen_by_the_second_sub_phase_is_fenced_before_the_next_targets_proof_read(sup, tmp_path,
                                                                                                   monkeypatch, fds):
    """R2's invariant, decision 1: no terminal observation made by ANY step is followed by a potentially blocking call
    before it is applied and fenced under the runner lock. Targets in order A, then B. B's CLI has exited (its shim
    gone); A's runs on. A's CLI exits, leaving a member of its group alive, AFTER the first sub-phase observed A still
    running: the second sub-phase's own observation of A is what sees it. B's proof read (its marker) is made to block.
    While it blocks, A is fenced (a start in A's checkout is refused) and the watchdog sends an ordinary sibling its
    due KILL in under a second. (Review round 4) Run with the shims' descriptors numbered low and above FD_SETSIZE.
    (C3-2b-4a, review round 1, R2) B's read blocks on its proof READER thread; the launch phase returns while it is
    blocked (before, the loop thread blocked in it, and this asserted the loop was still inside), and the proof reads
    requested are recorded (`full`) in place of the loop's former full observations."""
    import select
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    other, third = tmp_path / "b-checkout", tmp_path / "sib-checkout"
    other.mkdir()
    third.mkdir()
    OTHER = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id in (SID, SIB)
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                       probe=lambda pid, start: "gone", start_of=lambda pid: None)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    go, quit_a = tmp_path / "member-go", tmp_path / "a-quit"
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.open(OTHER, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(third))
    host.send(SIB, "b", message_id="1")
    host.send(OTHER, "sibling", message_id="1")
    a, b = host.sessions[SID], host.sessions[SIB]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def tick_only():                        # (the pass's locked section alone: no proof phase observes anything)
        with runner.lock:
            runner._emit(host.tick())
    assert wait_for(lambda: (step(), b.launch is not None and b.in_flight is None)[1])
    host.send(SID, f"one leave-member {go} exit-on {quit_a}", message_id="1")
    assert wait_for(lambda: (step(), a.launch is not None)[1])
    la_a, la_b = a.launch, b.launch
    assert wait_for(lambda: (tick_only(), a.in_flight is None and a.writing is None and not a.inbox)[1]), \
        "A's turn written and answered"
    host.send(SIB, "two exit-after 0", message_id="2")
    assert wait_for(lambda: (tick_only(), b.in_flight is None and b.writing is None and not b.inbox)[1]), \
        "B's second turn answered"
    assert wait_for(lambda: la_b.handle._pump() and la_b.handle._observe() is not None), "B's shim is gone"
    assert a.sup_seen is None and b.sup_seen is None and host.groups.state(la_a.token) == LIVE
    [child] = spawner.children
    child.exits_on_terminate = False
    seen_first, real_observe_targets, sub1 = [], host.observe_targets, []

    def observe_targets(targets):
        got = real_observe_targets(targets)
        sub1.append([(("A" if r[2] is la_a else "B" if r[2] is la_b else "?"), r[3]) for r in got])
        if not seen_first:                  # (the first sub-phase of the pass under test: A still running)
            seen_first.extend(r[3].leader_code for r in got if r[2] is la_a)
            quit_a.write_text("")
            ready = select.poll()           # (poll, not select: a descriptor past FD_SETSIZE is waited on all the same)
            ready.register(la_a.handle._evt, select.POLLIN)
            assert ready.poll(WAIT * 1000), "A's exit event is there (not read)"
        return got
    host.observe_targets = observe_targets
    proved, full, real_prove, real_take = [], [], host.prove, host.readers.take

    def prove(targets):
        got = real_prove(targets)
        proved.append([(("A" if t[2] is la_a else "B" if t[2] is la_b else "?"), t[3], t[4]) for t in targets]
                      + [("->", ("A" if r[2] is la_a else "B" if r[2] is la_b else "?"), r[3], r[4]) for r in got])
        return got
    host.prove = prove

    def take(key, snapshot, wait=True):
        full.append("A" if key[2] == la_a.launch_id else "B" if key[2] == la_b.launch_id else "?")
        return real_take(key, snapshot, wait=wait)
    host.readers.take = take
    gate, inside = threading.Event(), threading.Event()
    real = shimchild.read_marker

    def read_marker(path, *args, **kw):
        if path == la_b.handle.marker:
            inside.set()
            assert gate.wait(WAIT)
        return real(path, *args, **kw)
    monkeypatch.setattr(shimchild, "read_marker", read_marker)
    errors = []

    def why():
        """What the pass under test did, when B's proof read was not reached."""
        return {"errors": [repr(e) for e in errors], "thread alive": t.is_alive(), "first sub-phase": sub1,
                "prove calls (targets, then results)": proved, "proof reads requested": full,
                "A": (a.sup_seen, a.sup_read, a.sup_settled, a.child and (a.child.leader_code, a.child.shim_status,
                                                                         a.child.proof)),
                "B": (b.sup_seen, b.sup_read, b.sup_settled, b.child and (b.child.leader_code, b.child.shim_status,
                                                                         b.child.proof), b.launch is la_b),
                "registry": (host.groups.state(la_a.token), host.groups.state(la_b.token)),
                "B handle": (la_b.handle._status, la_b.handle._evt is None, la_b.handle.leader_code),
                "read_marker patched": shimchild.read_marker is read_marker}
    t = threading.Thread(target=lambda: _run(runner._launch_phase, errors), daemon=True)
    t.start()
    try:
        assert inside.wait(WAIT), ("B's proof read is blocked", why())
        assert seen_first == [None], "the first sub-phase saw A still running"
        spawned = []
        assert host.groups.start(a.cwd, ("run", "x"), lambda: spawned.append(1)) == (False, None) and not spawned, \
            "A's checkout is fenced while B's read is blocked"
        assert host.groups.state(la_a.token) == STOPPING
        with runner.lock:
            host._stop(host.sessions[OTHER], runner.clock())
        stopped = host.sessions[OTHER].stopping_since
        assert wait_for(lambda: runner.clock() - stopped >= host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        runner.enforce_deadlines()
        assert child.killed == 1 and time.monotonic() - began < 1.0
        t.join(WAIT)
        assert not t.is_alive() and not gate.is_set(), ("the launch phase returned, B's read still blocked", why())
        assert "A" not in full, "no proof read was requested for A, its member alive (its shim runs)"
    finally:
        gate.set()
        t.join(WAIT)
        go.write_text("")
        quit_a.write_text("")
    assert errors == [], errors


def test_r2_a_marker_is_read_only_once_the_shims_end_is_applied_and_fenced(world, monkeypatch):
    """R2's invariant, decision 1, the other half: a proof read (the marker) is never the step after an unapplied
    fact. While the shim runs, its marker is never read (nothing can be proved while it runs). The shim is then killed
    through its handle INSIDE the second sub-phase, after the targets were taken: the observation that first sees its
    end is applied (fenced: STOPPING) before the marker is read; the read that follows classifies it LOST (HELD)."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    reads, real = [], shimchild.read_marker

    def read_marker(path, *args, **kw):
        if path == la.handle.marker:
            reads.append((w.s.child.shim_status, w.host.groups.state(la.token)))
        return real(path, *args, **kw)
    monkeypatch.setattr(shimchild, "read_marker", read_marker)
    for _ in range(4):
        w.step()
    assert reads == [], "no marker read while the shim runs"
    killed, real_prove = [], w.host.prove

    def prove(targets):
        if not killed and any(t[2] is la for t in targets):
            la.handle._kill_shim()
            assert wait_for(lambda: la.handle._observe() is not None), "the shim is over"
            killed.append(1)                # (the targets taken with its end unseen; the proof read not yet made)
        return real_prove(targets)
    w.host.prove = prove
    assert w.until(lambda: w.host.groups.state(la.token) == HELD)
    assert killed and reads, reads
    assert all(status is not None and state != LIVE for status, state in reads), \
        f"every marker read came after the shim's end was applied and fenced: {reads}"


def test_r3_an_exit_then_lost_holds_the_checkout_and_leaves_the_settled_turn_alone(world, monkeypatch, tmp_path,
                                                                                  caplog):
    """R3, and the settlement guard: the CLI ends its turn (its native result) and exits while a member of its group
    survives (STOPPING; the turn settled; the release authorized but KEPT, no proof). Then the shim is killed through
    its handle. The ownership transition is applied on its own: the checkout becomes HELD, the loss is said once (facts
    only), no release is attempted from then on (the proof no longer supports it), and the settled turn is not
    touched: its result delivered once, the bookkeeping made exactly once."""
    from agent_comms import hostlog
    import logging
    w = world
    go = tmp_path / "member-go"
    caplog.set_level(logging.WARNING, logger="agent_comms")
    reads, settles = [], []
    real_reads, real_settle = w.host._final_reads, w.host._settle
    w.host._final_reads = lambda s, now, out: (reads.append(s.launch), real_reads(s, now, out))[1]
    w.host._settle = lambda s, now: (settles.append(s.launch), real_settle(s, now))[1]
    calls, mark = releases_spy(monkeypatch, w)
    w.host.kill_grace = 30.0        # (C3-2b-4c, Q1: the member ignores the cleanup TERM and no KILL comes meanwhile)
    w.send(f"one stubborn-member {go} exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: w.s.child is not None and w.s.child.over and w.reported("turn_ended", 1))
    assert w.host.groups.state(la.token) == STOPPING
    for _ in range(2):
        w.step()
    la.handle._kill_shim()
    assert w.until(lambda: w.host.groups.state(la.token) == HELD)
    mark["after"] = "held"                  # (the loss applied: from here the proof no longer supports a release)
    for _ in range(4):
        w.step()
    hostlog.flush(10)
    try:
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and ends[0]["ok"], ends
        assert [c for c in calls if c[2] == "held"] == [], "no release attempted once the loss is applied"
        assert reads.count(la) == 1 and settles.count(la) == 1, "the turn's bookkeeping made exactly once"
        lost = [r for r in caplog.records if SID in r.getMessage() and "was lost" in r.getMessage()]
        assert len(lost) == 1, [r.getMessage() for r in caplog.records]
        assert w.host.groups.state(la.token) == HELD and la.launch_id in w.sup.ids()
        assert la.lifecycle != shimlaunch.Launch.RELEASED
    finally:
        go.write_text("")


def test_r3_a_loss_first_seen_by_the_proof_read_is_never_released_on_its_old_authorization(world, monkeypatch,
                                                                                            tmp_path):
    """R3, the authorization withdrawn at the proof read itself: the CLI ends its turn and exits while a member of its
    group survives (STOPPING; settled; the release AUTHORIZED, kept for want of a proof). The shim is killed through its
    handle INSIDE the proof phase's second sub-phase: after the targets were taken (authorized) and before the proof
    read. That read sees LOST: no release is attempted on the authorization taken before it; the loss is applied
    (HELD), and the settled turn is untouched."""
    w = world
    go = tmp_path / "member-go"
    calls, mark = releases_spy(monkeypatch, w)
    w.host.kill_grace = 30.0        # (C3-2b-4c, Q1: the member ignores the cleanup TERM and no KILL comes meanwhile)
    w.send(f"one stubborn-member {go} exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: w.s.child is not None and w.s.child.over and w.s.sup_settled)
    assert w.host.groups.state(la.token) == STOPPING
    real_prove = w.host.prove

    def prove(targets):
        if mark["after"] is None and any(t[2] is la and t[3] for t in targets):
            la.handle._kill_shim()
            assert wait_for(lambda: la.handle._observe() is not None), "the shim is over"
            mark["after"] = "killed"        # (the targets taken authorized; the proof read not yet made)
        return real_prove(targets)
    w.host.prove = prove
    try:
        assert w.until(lambda: w.host.groups.state(la.token) == HELD)
        for _ in range(3):
            w.step()
        assert mark["after"] == "killed"
        assert [c for c in calls if c[2] == "killed"] == [], "no release on an authorization the proof no longer supports"
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and ends[0]["ok"], ends
        assert w.s.sup_seen == "lost" and la.lifecycle != shimlaunch.Launch.RELEASED and la.launch_id in w.sup.ids()
    finally:
        go.write_text("")


def test_d_a_session_whose_cli_is_over_is_closed_without_a_stop(world, tmp_path):
    """D, its boundary: once the supervised CLI is over (its exit applied, its release not yet), closing the session
    needs no stop: it ends (no refusal), and its release comes by proof alone, after which the session has no process."""
    w = world
    go = tmp_path / "member-go"
    w.send(f"one leave-member {go} exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: w.s.child is not None and w.s.child.over)
    w.host.close(SID)
    assert w.s.ended and w.s.launch is la, "ended; the launch kept until its proof"
    go.write_text("")
    assert w.until(lambda: w.s.launch is None)
    assert la.lifecycle == shimlaunch.Launch.RELEASED


# ---------------------------------------------------------------- review round 2


@pytest.mark.parametrize("by", ["final-reads", "pass-read"])
def test_r4_a_save_that_fails_after_a_frame_batch_left_the_pipe_fails_the_turn_once_and_releases_only_after(
        world, monkeypatch, by):
    """R4: the CLI writes its turn's `init` (the `ready` frame) and its native result and exits; that whole batch
    leaves the pipe in one read. The `ready` frame's state save fails (ENOSPC). (PS1, the shared read path keeps a
    batch's unprocessed frames) That save is after the frame's commit point: a RECOVERABLE fault, so the result,
    already out of the pipe, is no longer lost. Read by the pass's own read before the exit is applied: the result is
    handled after the fault (retained, then handled once). Read by the exit's application (main's final reads, the
    process NOT stopping: its CLI went by itself): the final read goes on until no tail is retained for that child
    (review F2), BEFORE the exit is settled. Either way the turn ends ONCE with its own native outcome and the session
    is NOT ended (on main the result was lost: the host error ended the session, or the exit failed the turn);
    nothing delivered twice (no consumed frame replayed); the journal record and the fence stay until the settlement
    is complete AND the proof is read; only then the release."""
    import errno
    w = world
    w.send("one exit-after 0")
    la = attached(w)
    calls, _ = releases_spy(monkeypatch, w)

    def tick_only():
        with w.runner.lock:
            w.runner._emit(w.host.tick())
    assert wait_for(lambda: (tick_only(), w.s.in_flight is not None)[1]), "the turn written (no proof phase yet)"
    assert wait_for(lambda: (la.handle._pump(), la.handle.leader_code is not None)[1]), "its CLI exited"
    assert not w.s.ready, "its init and result are still in the pipe, unread"
    fault, real_save = {"n": 0, "at": None}, w.host._save_state

    def save_state():
        if w.s.ready and fault["n"] == 0:     # (the `ready` frame's save, its batch already out of the pipe)
            fault["n"] = 1
            fault["at"] = (w.host.groups.state(la.token), la.launch_id in w.sup.ids(), list(calls),
                           len(w.reported("turn_ended", 1)), w.s.sup_settled)
            raise OSError(errno.ENOSPC, "injected: no space left on the device")
        return real_save()
    w.host._save_state = save_state
    refusals = []

    def step():
        try:
            tick_only()
        except SupervisedRouteUnfinished:
            refusals.append(1)
        w.runner._launch_phase()
    if by == "final-reads":
        assert w.until(lambda: w.s.sup_seen is not None, tick=False), "the exit applied before any pass reads"
    assert wait_for(lambda: (step(), w.s.launch is not la)[1])
    tick_only()     # (PS1, third review: the settlement may now come in the release's own pass: its end reported here)
    assert fault["n"] == 1, fault
    if by == "final-reads":
        assert fault["at"] == (STOPPING, True, [], 0, False) and refusals == [], (fault, refusals)
    else:
        assert fault["at"] == (LIVE, True, [], 0, False) and refusals == [], (fault, refusals)
    ends = w.reported("turn_ended")
    assert len(ends) == 1 and ends[0]["message"] == 1, ends
    # (PS1, and its review F2 for the final reads) the result read in the same batch as the faulting `ready` is
    # handled, either way: the turn's own native end, once
    assert ends[0]["ok"] and not w.s.ended, ends
    assert calls and all(seen == 1 for _, seen, _ in calls), "every release after the one settlement"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in w.sup.ids()


def test_r5_every_known_exit_is_fenced_before_any_bookkeeping_starts(sup, tmp_path):
    """R5: two supervised sessions (A first, B after it, each in its own checkout) whose CLIs both exit before they
    were ever ready, each leaving a member of its group alive; one apply takes both observations. A's bookkeeping
    stalls in its final reads (`_correct_start_mode` reading A's stderr log, main's existing read under the runner
    lock). While it stalls, B's checkout ALREADY refuses admission: every observation is applied and fenced, for all
    targets, before any target's bookkeeping starts."""
    other = tmp_path / "b-checkout"
    other.mkdir()
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id in (SID, SIB)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    go_a, go_b = tmp_path / "member-a", tmp_path / "member-b"
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.send(SID, f"crash leave-member {go_a}", message_id="1")
    host.send(SIB, f"crash leave-member {go_b}", message_id="1")
    a, b = host.sessions[SID], host.sessions[SIB]

    def tick_only():
        with runner.lock:
            runner._emit(host.tick())

    def step():
        tick_only()
        runner._launch_phase()
    try:
        assert wait_for(lambda: (step(), a.launch is not None and b.launch is not None)[1]), "both started"
        la_a, la_b = a.launch, b.launch
        assert wait_for(lambda: (tick_only(), la_a.handle._pump(), la_b.handle._pump(),
                                 la_a.handle.leader_code is not None and la_b.handle.leader_code is not None)[-1]), \
            "both CLIs exited, neither yet applied"
        assert a.sup_seen is None and b.sup_seen is None and not a.ready
        assert host.groups.state(la_b.token) == LIVE
        gate, inside, real_correct = threading.Event(), threading.Event(), host._correct_start_mode

        def correct_start_mode(s):
            if s is a:
                inside.set()
                assert gate.wait(WAIT)
            return real_correct(s)
        host._correct_start_mode = correct_start_mode
        errors = []
        t = threading.Thread(target=lambda: _run(runner._launch_phase, errors), daemon=True)
        t.start()
        try:
            assert inside.wait(WAIT), "A's bookkeeping stalls in its stderr read"
            spawned = []
            assert host.groups.start(b.cwd, ("run", "x"), lambda: spawned.append(1)) == (False, None) and not spawned, \
                "B's checkout refuses admission while A's bookkeeping stalls"
            assert host.groups.state(la_b.token) == STOPPING and host.groups.state(la_a.token) == STOPPING
            assert t.is_alive()
        finally:
            gate.set()
            t.join(WAIT)
        assert errors == [], errors
    finally:
        go_a.write_text("")
        go_b.write_text("")


def _steering_world(sup, tmp_path, monkeypatch):
    """(Review round 3 addendum, R8) One host, one runner: a SUPERVISED session (SIB, a real shim, its stand-in CLI in
    a held turn, message "1" in flight) FIRST in the dict, and an ORDINARY Claude session (SID, a fake process,
    verified) after it, with a steer offered into its turn "1", written whole, and N's end HELD, as on main."""
    from types import SimpleNamespace
    from agent_comms.providers import claude
    from test_claude_correlation import V, owned, uuid_of, vinit
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    monkeypatch.setattr(claude, "VERIFIED", frozenset({V}))
    monkeypatch.setattr(SessionHost, "claude_steer", lambda self: True, raising=False)
    monkeypatch.setattr(claude.ClaudeSession, "steering_on", True, raising=False)
    other = tmp_path / "ordinary-checkout"
    other.mkdir()
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id == SIB
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                       probe=lambda pid, start: "gone", start_of=lambda pid: None)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    runner.hub_features, runner.features_known = {"steer", "held"}, True     # (a hub that names the pair)
    host.steer_authority = lambda s: True
    hold = tmp_path / "hold"
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    sv, od = host.sessions[SIB], host.sessions[SID]
    host.send(SIB, f"one hold {hold}", message_id="1")

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()
    assert wait_for(lambda: (step(), sv.in_flight is not None and sv.supervised)[1]), "the supervised turn in flight"
    host.send(SID, "zero", message_id="0")
    assert ("delivered", "0") in [(e.kind, e.message_id) for e in host.tick()]
    child = spawner.children[-1]
    m0 = uuid_of(child)
    child.emit(vinit(m0), owned(m0))
    host.tick()
    host.send(SID, "a long turn", message_id="1")
    assert ("delivered", "1") in [(e.kind, e.message_id) for e in host.tick()]
    n = uuid_of(child)
    child.emit(vinit(n))
    host.tick()
    assert "steer" in host.modes(SID), "the ordinary verified incarnation steers"
    S_ = "5e7e7e7e-0000-4000-8000-000000000005"
    assert host.steer_offer(SID, "1", S_, "change of plan", authorized=True) is None and od.steer is not None
    host.tick()
    line = json.loads(child.stdin.split(b"\n")[-2])
    assert line == {"type": "user", "message": {"role": "user", "content": "change of plan"}, "uuid": S_}, \
        "the ordinary steer's frame written, as on main"
    child.emit(owned(n, text="N"))
    host.tick()
    assert od.held is not None, "the ordinary N's end held (the steer's evidence), as on main"
    return SimpleNamespace(host=host, runner=runner, sv=sv, od=od, child=child, hold=hold, step=step)


def test_q5_a_stale_offer_to_a_supervised_session_whose_cli_cannot_steer_installs_no_slot_beside_a_steering_sibling(
        sup, tmp_path, monkeypatch):
    """(C3-2b-6, Q5; replaces R8.1's blanket refusal, retired with it) A steer offered into a supervised session's turn
    whose CLI cannot steer (its version is not one that steers: the capability absent, a hub's stale view) installs NO
    slot and writes nothing, as for any session whose CLI cannot steer; the hub settles the steer at N's end. In the
    same host and runner the ordinary sibling's steer is offered, written and its evidence taken as on main."""
    w = _steering_world(sup, tmp_path, monkeypatch)
    try:
        assert not ({"steer", "held"} & set(w.host.modes(SIB))), "its CLI cannot steer"
        S2 = "5e7e7e7e-0000-4000-8000-0000000000b2"
        assert w.host.steer_offer(SIB, "1", S2, "change of plan", authorized=True) is None
        assert w.sv.steer is None and S2 not in w.sv.steered, "no slot: the capability is absent"
        w.step()
        assert w.sv.steer is None and w.sv.held is None
        assert w.od.steer is not None and w.od.held is not None, "the ordinary sibling's steer as on main"
    finally:
        w.hold.write_text("")


def test_q4_a_supervised_session_advertises_what_its_cli_says_and_nothing_before_attachment(
        sup, tmp_path, monkeypatch):
    """(C3-2b-6, Q4; replaces L2's filter, retired) A supervised session advertises what its CLI says it can do, as
    any session: made to say `steer` and `held` here, it says both once its view is attached; before its process is
    attached (a reserved start: no process) it says nothing at all. The ordinary sibling's modes are as on main."""
    from agent_comms import providers
    w = _steering_world(sup, tmp_path, monkeypatch)
    try:
        real = providers.modes
        assert not ({"steer", "held"} & set(w.host.modes(SIB))), "its CLI says nothing of steering"
        monkeypatch.setattr(providers, "modes",
                            lambda p: ("steer", "held") if p is w.sv.provider else real(p))
        assert w.sv.supervised and {"steer", "held"} <= set(w.host.modes(SIB)), w.host.modes(SIB)
        assert "steer" in w.host.modes(SID), "the ordinary sibling's modes are main's"
        later = "7c1e0d2b-3a4f-4b5c-8d6e-9f0a1b2c3d4e"
        sup.supervision.select = lambda s: s.session_id in (SIB, later)
        (tmp_path / "later").mkdir()
        w.host.open(later, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(tmp_path / "later"))
        p_later = w.host.sessions[later].provider
        monkeypatch.setattr(providers, "modes",
                            lambda p: ("steer", "held") if p in (w.sv.provider, p_later) else real(p))
        w.host.send(later, "one", message_id="1")
        with w.runner.lock:
            w.runner._emit(w.host.tick())
        assert w.host.sessions[later].attempt is not None, "its start is reserved, not yet attached"
        assert w.host.modes(later) == (), w.host.modes(later)
    finally:
        w.hold.write_text("")


def test_q5_the_hub_refuses_a_steer_up_front_for_a_supervised_session_whose_cli_cannot_steer(rsup, tmp_path):
    """(C3-2b-6, Q5, at the hub; replaces L2's hub pin) A supervised session whose CLI cannot steer (its version is not
    one that steers: the capability absent) reports modes without `steer` and `held`, so the hub refuses a steer for
    its running turn UP FRONT (`cli`: the session's modes do not name it)."""
    from agent_comms import hosted, hosted_steer
    from test_hosted_sessions import start
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "hold"
    sid = start(senv, f"hold {hold}")["session_id"]
    rsup.chosen.add(sid)
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sid].supervised
                                 and host.sessions[sid].in_flight is not None)[1]), "its turn runs, supervised"
        # (C3-2c-c part 2, Part 0 a; restated) before its turn's `init` is read the node reports no mode at all, and the
        # hub then says "not yet said" (`cli_unsaid`, pinned in tests/test_c3_2c_c_2_part0.py); once it is read the
        # node reports `restart` without `steer`, its word that this CLI cannot: waited for, so main's sentence is due
        assert wait_for(lambda: (runner.pass_once(), hosted._session(senv.board.conn, sid).get("modes"))[1]), \
            "the process said what it can do"
        reported = hosted._session(senv.board.conn, sid).get("modes") or []
        assert "steer" not in reported and "held" not in reported, reported
        r = senv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "change", "mode": "steer"})
        assert hosted_steer.REFUSED["cli"] in r.text, r.text
    finally:
        hold.write_text("")


def test_q7_through_the_hub_a_supervised_claude_steer_is_checkpointed_then_settled_next_turn(
        rsup, tmp_path, monkeypatch):
    """(C3-2b-6, Q4, Q5, Q7: the hub's checkpoint and outcome ordering, through a real hub) A supervised Claude session
    whose CLI steers advertises `steer` and `held`; the human's steer is accepted by the hub, offered to the node and
    written. N's result names only N, so N's end is HELD: the hub records the checkpoint (`held` on N's record, N still
    in flight in the view) while S's own turn runs, and only then, once S's turn ends, N settles ONCE: its native
    result, S `next_turn` with S's own result, the checkpoint cleared. Nothing is stopped."""
    from agent_comms import hosted, hosted_steer
    from agent_comms.providers import claude
    from test_hosted_sessions import msg, show, start
    from test_sup_steering import STAND_IN_VERSION
    monkeypatch.setattr(claude, "VERIFIED", frozenset({STAND_IN_VERSION}))
    monkeypatch.setattr(claude, "STEER_MODES", {STAND_IN_VERSION: claude.NEXT_TURN})
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "s-hold"
    sid = start(senv, "think 1.5 n")["session_id"]
    rsup.chosen.add(sid)
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sid].supervised
                                 and host.sessions[sid].in_flight is not None
                                 and "steer" in host.modes(sid))[1]), "N runs, supervised, its CLI steers"
        assert wait_for(lambda: (runner.pass_once(), {"steer", "held"}
                                 <= set(hosted._session(senv.board.conn, sid).get("modes") or []))[1]), \
            "the hub has the modes"
        r = senv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": f"hold {hold} s",
                                                                          "mode": "steer"})
        assert r.status_code == 200, r.text
        key = hosted._msg_key(sid, 1)
        assert wait_for(lambda: (runner.pass_once(), "held" in (hosted._get(senv.board.conn, key) or {}))[1]), \
            "the checkpoint at the hub"
        m = hosted._get(senv.board.conn, key)
        assert m["state"] == "delivered" and m["held"]["ok"] is True, m
        assert show(senv, sid)["in_flight"] == 1 and host.sessions[sid].held is not None, "N held while S runs"
        assert (hosted_steer.get(senv.board.conn, sid, 1) or {}).get("outcome") is None, "S not settled yet"
        hold.write_text("")
        assert wait_for(lambda: (runner.pass_once(), msg(senv, sid, 1)["state"] == "done")[1]), "N settled"
        rec = hosted_steer.get(senv.board.conn, sid, 1)
        assert rec["outcome"] == "next_turn" and rec["result"]["ok"] is True, rec
        assert "held" not in hosted._get(senv.board.conn, key), "the checkpoint cleared with N's settlement"
        assert host.sessions[sid].stopping_since is None and host.sessions[sid].supervised
    finally:
        hold.write_text("")


def test_q7_through_the_hub_a_held_end_cut_by_a_delayed_stop_settles_s_once_with_n(rsup, tmp_path, monkeypatch):
    """(C3-2b-6, Q7; Sol's review of 1a256be, finding 4) Through a real hub: a supervised Claude N is held and its
    checkpoint is at the hub while S's own turn runs. The node's write authority then goes, so the held end's cut is
    due, but the stop is DELAYED: the registry is held for several passes. Meanwhile nothing is settled at the hub: N
    stays in flight with its checkpoint, S has no outcome. Once the registry frees, the stop commits by command and N
    is reported with its native result and S `next_turn` (its own turn cut): the hub settles S ONCE, with N, and the
    checkpoint is cleared; later passes settle nothing again."""
    import threading
    from agent_comms import hosted, hosted_steer
    from agent_comms.providers import claude
    from test_hosted_sessions import msg, show, start
    from test_sup_steering import STAND_IN_VERSION
    monkeypatch.setattr(claude, "VERIFIED", frozenset({STAND_IN_VERSION}))
    monkeypatch.setattr(claude, "STEER_MODES", {STAND_IN_VERSION: claude.NEXT_TURN})
    settled: list = []
    real_settle = hosted_steer.settle

    def settle(c, r, n, ext, now):
        settled.append((r.get("session_id"), n, None if ext is None else ext.get("outcome")))
        return real_settle(c, r, n, ext, now)
    monkeypatch.setattr(hosted_steer, "settle", settle)
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "s-hold"
    sid = start(senv, "think 1.5 n")["session_id"]
    rsup.chosen.add(sid)
    got, go = threading.Event(), threading.Event()

    def busy():
        with host.groups.lock:
            got.set()
            go.wait(WAIT)
    t = None
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sid].supervised
                                 and host.sessions[sid].in_flight is not None
                                 and "steer" in host.modes(sid))[1]), "N runs, supervised, its CLI steers"
        assert wait_for(lambda: (runner.pass_once(), {"steer", "held"}
                                 <= set(hosted._session(senv.board.conn, sid).get("modes") or []))[1])
        r = senv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": f"hold {hold} s",
                                                                          "mode": "steer"})
        assert r.status_code == 200, r.text
        key = hosted._msg_key(sid, 1)
        s = host.sessions[sid]
        assert wait_for(lambda: (runner.pass_once(), "held" in (hosted._get(senv.board.conn, key) or {})
                                 and s.held is not None and s.held.s_turn)[1]), "the checkpoint; S's turn runs"
        t = threading.Thread(target=busy, daemon=True)
        t.start()
        assert got.wait(WAIT)
        host.steer_authority = lambda sess: False       # (the cut is due from now on)
        for _ in range(4):
            runner.pass_once()
            time.sleep(0.05)
        assert s.stopping_since is None and s.sup_steer is not None and s.child.cut, "the stop delayed; stdin cut"
        m = hosted._get(senv.board.conn, key)
        assert m["state"] == "delivered" and "held" in m and show(senv, sid)["in_flight"] == 1, "nothing settled"
        assert (hosted_steer.get(senv.board.conn, sid, 1) or {}).get("outcome") is None
        assert [x for x in settled if x[:2] == (sid, 1)] == []
        go.set()
        t.join(WAIT)
        assert wait_for(lambda: (runner.pass_once(), msg(senv, sid, 1)["state"] == "done")[1]), "N settled"
        rec = hosted_steer.get(senv.board.conn, sid, 1)
        assert rec["outcome"] == "next_turn", rec
        assert "held" not in hosted._get(senv.board.conn, key), "the checkpoint cleared with N's settlement"
        for _ in range(3):
            runner.pass_once()
        assert [x for x in settled if x[:2] == (sid, 1)] == [(sid, 1, "next_turn")], settled
        assert hosted_steer.get(senv.board.conn, sid, 1) == rec, "settled once"
    finally:
        go.set()
        hold.write_text("")


def test_l3_a_lost_session_is_ended_its_queue_answered_and_its_checkout_held(rsup, tmp_path):
    """L3, through the hub's own handling: a supervised session's turn runs and a second message waits behind it; the
    shim is killed through its handle (LOST). The session is ENDED with a stated reason through the existing terminal
    report: the hub shows it ended with that reason (the checkout held); the turn in flight failed once (the loss), the
    queued message failed once (the session's end), a further message is refused as for any ended session. The
    checkout stays HELD (registry entry and journal record untouched), nothing respawns, and the launch's handle stays
    findable on the ended session (`host.sessions[sid].launch`) for a later proof or restart path."""
    from agent_comms import hosted
    from test_hosted_sessions import start
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "hold"
    sid = start(senv, f"hold {hold}")["session_id"]
    rsup.chosen.add(sid)
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sid].supervised
                                 and host.sessions[sid].in_flight is not None)[1]), "its turn runs, supervised"
        r = senv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "two"})
        assert r.status_code == 200, r.text
        s = host.sessions[sid]
        assert wait_for(lambda: (runner.pass_once(), [m["n"] for m in runner.queue.get(sid, [])] == [2])[1]), \
            "m2 waits at the node (handed over only once the session is idle)"
        la = s.launch
        la.handle._kill_shim()
        assert wait_for(lambda: la.handle._observe() is not None)
        assert wait_for(lambda: (runner.pass_once(), s.ended)[1]), "the LOST session is ended"
        for _ in range(2):
            runner.pass_once()
        rec = hosted._session(senv.board.conn, sid)
        assert rec["state"] == "ended" and "held" in rec["error"], rec
        msgs = {m["n"]: m for m in hosted._messages(senv.board.conn, sid)}
        assert msgs[1]["state"] == "failed" and msgs[1]["detail"] == SessionHost.LOST_DETAIL[:300], msgs[1]
        assert msgs[2]["state"] == "failed" and msgs[2]["detail"].startswith("session ended:"), msgs[2]
        again = senv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "three"})
        assert again.status_code != 200, again.text
        assert host.groups.state(la.token) == HELD and la.launch_id in rsup.ids(), "the checkout held, the record kept"
        assert host.sessions[sid].launch is la and la.lifecycle != shimlaunch.Launch.RELEASED
        assert s.attempt is None, "no respawn"
    finally:
        hold.write_text("")


def test_c3_2b_6_the_watchdog_cuts_a_supervised_held_end_by_command_and_serves_the_ordinary_sibling(
        sup, tmp_path, monkeypatch):
    """(C3-2b-6; replaces R8.2's refusal, which this PR's supervised steering stop retires) The watchdog's boundary
    (`steer_deadlines`) meets a supervised session FIRST in the dict whose held end's cut is due (constructed). Its cut
    is now MADE, by command, in that same call, with nothing raised: its checkout fenced (STOPPING) on its launch's
    token, the stop-intent clock set, stdin cut off, TERM asked through the capability (never a number), and N handed
    to the finalizer, whose publication is bounded from this commit. The ordinary sibling after it is still served."""
    w = _steering_world(sup, tmp_path, monkeypatch)
    try:
        now = w.host.clock()
        w.sv.held = session_host._Held(session_host.HostEvent(SIB, "turn_ended", "1"), now, lost=True)
        w.od.held.lost = True                   # (its cut due: the process could not show S settled)
        out = []
        w.host.steer_deadlines(into=out, watchdog=True)
        assert w.od.stopping_since is not None, "the ordinary sibling's due cut was served in the same call"
        sv = w.sv
        assert sv.stopping_since is not None and sv.child.cut, "the supervised cut: intent clock set, stdin cut off"
        assert w.host.groups.state(sv.launch.token) == STOPPING, "fenced on its launch's token"
        assert sv.sup_cmd is None, "TERM asked through the capability (delivered or queued, never a number)"
        assert sv.held is not None and sv.held.decided == {"outcome": "unconfirmed", "why": "turn_cut"}
        assert sv.held.fenced_at is not None, "its publication is bounded from the commit (2 x kill grace)"
        # (Q7: the loop still stalled) once the grace is over, the watchdog's `kill_due` serves the ORDINARY sibling's
        # due SIGKILL on time (by its own handle, as on main) and owes the supervised one's KILL by command
        od_child = w.od.child
        time.sleep(w.host.kill_grace + 0.05)
        killed = dict(w.host.kill_due())
        assert SID in killed and od_child.killed, "the ordinary sibling's deadline was met while the loop stalled"
        assert sv.killed or sv.sup_cmd == "KILL", "the supervised one's KILL owed by command, never a number"
    finally:
        w.sv.held = None
        w.hold.write_text("")


def test_r8_a_held_end_with_no_cut_due_does_not_refuse(sup, tmp_path, monkeypatch):
    """R8.3: `_hold_cut` decides whether a cut is due BEFORE it asks whether the route is built: a supervised session
    holding an end with NO cut due (not lost, no steer whose contact ran out) does not refuse."""
    w = _steering_world(sup, tmp_path, monkeypatch)
    try:
        w.sv.held = session_host._Held(session_host.HostEvent(SIB, "turn_ended", "1"), w.host.clock(), lost=False)
        out = []
        w.host._hold_cut(w.sv, w.host.clock(), out)
        assert out == [] and w.sv.stopping_since is None and w.sv.held is not None
    finally:
        w.sv.held = None
        w.hold.write_text("")


def test_n5_the_views_io_is_io_only(world):
    """N5: the narrow view's pipe object (`ShimChild.piped_io`, the view's `_io`) holds the CLI's two pipe ends and the
    I/O methods the view needs, and nothing else: no process object, no pid, no signal method (a numeric `killpg`)."""
    w = world
    w.send("one")
    attached(w)
    io = w.s.child._io
    assert io is w.s.launch.handle.piped_io
    for name in ("proc", "pid", "terminate", "kill", "poll", "_signal"):
        assert not hasattr(io, name), name
    for name in ("write", "read_lines", "close_stdin", "close", "eof", "bytes_read"):
        assert hasattr(io, name), name
    assert w.until(lambda: w.reported("turn_ended", 1)), "the turn went through it"


def test_n5_nothing_under_agent_comms_reaches_a_popen_through_the_view():
    """N5, statically: the view touches its `_io` only through the I/O methods; `piped_io` is read only by the view's
    construction; and the class behind it declares only the pipe ends and the read state (`__slots__`), and no
    attribute of a process."""
    import ast
    root = Path(__file__).resolve().parents[1] / "agent_comms"
    tree = ast.parse((root / "session_host.py").read_text())
    [view] = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "SupervisedView"]
    used = {n.attr for n in ast.walk(view) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Attribute)
            and n.value.attr == "_io" and isinstance(n.value.value, ast.Name) and n.value.value.id == "self"}
    assert used <= {"write", "read_lines", "close_stdin", "close", "eof", "bytes_read"}, used
    readers = []
    for path in sorted(root.rglob("*.py")):
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.Attribute) and n.attr == "piped_io":
                readers.append(path.name)
    assert readers == ["session_host.py"], readers
    assert set(shimchild.PipedIO.__slots__) == {"_stdin", "_stdout", "_buf", "eof", "bytes_read"}
    assert not any(hasattr(shimchild.PipedIO, a) for a in ("proc", "pid", "terminate", "kill", "poll"))


def test_n6_a_lost_launch_is_neither_a_proof_target_nor_keeps_the_node_active(world, monkeypatch):
    """N6: once a LOST is applied and its bookkeeping complete (the shim killed through its handle after the turn's
    native result), the launch's proof is never waited for: it is no longer a proof target, so its marker is not read
    again on every pass; and it does not keep the node on its short cadence. HELD stays. (C3-2b-4a, L3) The session is
    ENDED (a further message is refused as for any ended session), and an ended session whose launch stays attached
    keeps the node on its short cadence no more than before."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    la.handle._kill_shim()
    assert w.until(lambda: w.s.sup_seen == "lost" and w.s.sup_settled)
    assert w.host.groups.state(la.token) == HELD
    reads, real = [], shimchild.read_marker
    monkeypatch.setattr(shimchild, "read_marker",
                        lambda path, *a, **k: (reads.append(path) if path == la.handle.marker else None,
                                               real(path, *a, **k))[1])
    assert w.s.ended
    with pytest.raises(ValueError):
        w.send("two")
    for _ in range(4):
        w.step()
    assert reads == [], f"its marker read again on {len(reads)} passes"
    assert [t for t in w.host.proof_targets() if t[2] is la] == []
    w.runner.pending.clear()                # (no hub here: what a hub would have taken)
    assert not w.runner.active(), "a LOST launch does not keep the node on its short cadence"
    assert w.host.groups.state(la.token) == HELD and w.s.launch is la


def test_r7_a_handshake_message_is_failed_once_when_the_supervisor_is_lost(sup, tmp_path):
    """R7: a supervised Codex session whose process is held in its handshake (the stand-in answers `thread/start` only
    once a file is gone): never ready, the message that made it start still in the inbox, nothing in flight or being
    written, and a second message queued behind it. The shim is killed through its handle (LOST). Exactly ONE failure
    report, for the starting message, with the LOST reason (main's `_fail_start`, as for a process that goes before it
    is ready); the second message stays in the inbox, not failed (it waits, as behind any held checkout); the checkout
    is HELD; nothing is released; no second report on later passes."""
    import test_providers_codex as cx
    from agent_comms.dispatch import DispatchConfig
    from test_session_host import install_codex_stand_in
    exe = install_codex_stand_in(tmp_path / "bin")
    hold = tmp_path / "bin" / "stand-in-codex" / "hold-thread-start"
    hold.parent.mkdir(parents=True, exist_ok=True)
    hold.write_text("")
    work = tmp_path / "checkout"
    work.mkdir()
    config = DispatchConfig.from_dict({
        "runners": {"codex-cli": [str(exe), "exec", "--cd", "{project}", "--sandbox", "read-only", "-c", cx.APPROVE,
                                  "{prompt}"]},
        "worktrees": {PROJECT: str(work)}, "kill_grace_seconds": 1, "sessions": {"codex": True}})
    sup.supervision.select = lambda s: s.session_id == SID
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    host.open(SID, agent="codex", runtime="codex-cli", project=PROJECT)
    host.send(SID, "one", message_id="1")
    host.send(SID, "two", message_id="2")
    s = host.sessions[SID]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def ends():
        return [e for sid, e in runner.pending if sid == SID and e["kind"] == "turn_ended"]
    try:
        assert wait_for(lambda: (step(), s.launch is not None)[1]), "started, supervised"
        la = s.launch
        assert s.supervised
        for _ in range(5):
            step()
        assert not s.ready and s.in_flight is None and s.writing is None and [m.id for m in s.inbox] == ["1", "2"], \
            "held in its handshake: the starting message still in the inbox"
        la.handle._kill_shim()
        assert wait_for(lambda: la.handle._observe() is not None), "the shim is over"
        assert wait_for(lambda: (step(), host.groups.state(la.token) == HELD)[1]), "LOST: HELD"
        for _ in range(4):
            step()
        got = ends()
        assert len(got) == 1 and got[0]["message"] == 1 and not got[0]["ok"], got
        assert got[0]["detail"] == SessionHost.LOST_DETAIL[:300], got
        # (C3-2b-4a, L3) the LOST session is then ended: the later message is not failed as a handshake's, it is
        # answered once by the session's end (the hub fails every message it had not settled with the reason)
        ended = [e for sid, e in runner.pending if sid == SID and e["kind"] == "ended"]
        assert s.ended and not s.inbox and len(ended) == 1, ended
        assert ended[0]["detail"] == SessionHost.LOST_ENDED[:300], ended
        assert host.groups.state(la.token) == HELD and s.launch is la, "held, attached"
        assert la.lifecycle != shimlaunch.Launch.RELEASED and la.launch_id in sup.ids(), "nothing released"
    finally:
        hold.unlink()


def _codex_host(sup, tmp_path, store_files=()):
    """(C3-2b-4a) A supervised Codex session (`waits_for_ready`): the stand-in, its store's control files created."""
    import test_providers_codex as cx
    from agent_comms.dispatch import DispatchConfig
    from test_session_host import install_codex_stand_in
    exe = install_codex_stand_in(tmp_path / "bin")
    store = tmp_path / "bin" / "stand-in-codex"
    store.mkdir(parents=True, exist_ok=True)
    for name in store_files:
        (store / name).write_text("")
    work = tmp_path / "checkout"
    work.mkdir(exist_ok=True)
    config = DispatchConfig.from_dict({
        "runners": {"codex-cli": [str(exe), "exec", "--cd", "{project}", "--sandbox", "read-only", "-c", cx.APPROVE,
                                  "{prompt}"]},
        "worktrees": {PROJECT: str(work)}, "kill_grace_seconds": 1, "sessions": {"codex": True}})
    sup.supervision.select = lambda s: s.session_id == SID
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    host.open(SID, agent="codex", runtime="codex-cli", project=PROJECT)
    return host, runner, store


@pytest.mark.parametrize("branch", ["exit", "lost"])
def test_l1_a_handshake_failure_settles_only_its_starting_message(sup, tmp_path, branch):
    """L1 (Sol's pin): a supervised Codex session; m1 starts its process, m2 is queued. The stand-in refuses
    `thread/start` and exits at once; that frame is read by the exit's (or the loss's) settlement, not by a pass. It
    fails m1 ONCE (the refused handshake, `_fail_start`). m2 is NOT failed by the settlement's handshake branch (lost's
    or the exit's `_went_by_itself` "before it was ready"). On the exit branch (recoverable), m2 stays queued and is
    run by the respawn after the release; on the lost branch the session is ended with its checkout HELD (L3) and m2 is
    answered by that end, once."""
    host, runner, store = _codex_host(sup, tmp_path, ["refuse-thread-start"])
    host.send(SID, "one", message_id="1")
    host.send(SID, "two", message_id="2")
    s = host.sessions[SID]

    def tick_only():
        with runner.lock:
            runner._emit(host.tick())

    def step():
        tick_only()
        runner._launch_phase()

    def ends(n=None):
        return [e for sid, e in runner.pending if sid == SID and e["kind"] == "turn_ended"
                and (n is None or e.get("message") == n)]
    assert wait_for(lambda: (step(), s.launch is not None)[1]), "started, supervised"
    la = s.launch
    written, real_write = [], s.child.write
    s.child.write = lambda data: (written.append(bytes(data)), real_write(data))[1]
    assert wait_for(lambda: (tick_only(), any(b"thread/start" in d for d in written))[1]), "the handshake written"
    if branch == "lost":
        la.handle._kill_shim()
    assert wait_for(lambda: (store / "thread-start-refused").exists()), "refused, the frame unread"
    assert not s.ready and s.in_flight is None and s.writing is None and [m.id for m in s.inbox] == ["1", "2"]
    if branch == "exit":
        assert wait_for(lambda: la.handle._pump() and la.handle._observe() is not None), "its shim is gone"
        (store / "refuse-thread-start").unlink()        # (the respawn's handshake is taken)
        assert wait_for(lambda: (runner._launch_phase(), s.sup_settled or s.launch is not la)[1]), \
            "the exit settled (and perhaps released), no pass read"
        assert len(ends(1)) == 1 and not ends(1)[0]["ok"] and "thread" in ends(1)[0]["detail"], ends()
        assert ends(2) == [] and [m.id for m in s.inbox] == ["2"], "m2 stays queued"
        assert wait_for(lambda: (step(), ends(2) != [])[1]), "the respawn after the release runs m2"
        assert la.lifecycle == shimlaunch.Launch.RELEASED and s.launch is not la
        assert len(ends(1)) == 1 and len(ends(2)) == 1 and ends(2)[0]["ok"], ends()
    else:
        assert wait_for(lambda: la.handle._observe() is not None), "the shim is over"
        assert wait_for(lambda: (runner._launch_phase(), s.sup_settled)[1]), "the loss settled, no pass read"
        assert host.groups.state(la.token) == HELD
        assert len(ends(1)) == 1 and not ends(1)[0]["ok"] and "thread" in ends(1)[0]["detail"], ends()
        assert ends(2) == [], "m2 is not failed by the handshake branch"
        for _ in range(3):
            runner._launch_phase()
        assert len(ends(1)) == 1 and ends(2) == [] and host.groups.state(la.token) == HELD
        ended = [e for sid, e in runner.pending if sid == SID and e["kind"] == "ended"]
        assert s.ended and not s.inbox and len(ended) == 1, "m2 answered by the session's end, once"
        assert ended[0]["detail"] == SessionHost.LOST_ENDED[:300], ended


def _proof_pending_world(sup, tmp_path, deadline=1.5, text=None):
    """(C3-2b-4a, L4) A supervised session (SID, a real shim, its turn "1" held open) and an ordinary sibling (OTHER,
    a fake process with its turn in flight), one host and runner; the proof-pending deadline shortened to `deadline`
    (production derives it from the runner's `shutdown_bound`). (Review round 1) `text`: SID's first message instead
    (its turn is then not waited for)."""
    from types import SimpleNamespace
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    third = tmp_path / "sib-checkout"
    third.mkdir()
    other = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id == SID
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                       probe=lambda pid, start: "gone", start_of=lambda pid: None)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    assert host.proof_deadline == runner.shutdown_bound, "derived from the shutdown budget"
    host.proof_deadline = deadline
    hold = tmp_path / "hold"
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(other, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(third))
    host.send(SID, text or f"hold {hold}", message_id="1")
    host.send(other, "sibling", message_id="1")
    a = host.sessions[SID]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()
    if text is not None:
        assert wait_for(lambda: (step(), a.supervised and a.launch is not None
                                 and host.sessions[other].in_flight is not None)[1])
        [child] = spawner.children
        return SimpleNamespace(host=host, runner=runner, a=a, la=a.launch, other=other, child=child, hold=hold,
                               step=step)
    assert wait_for(lambda: (step(), a.supervised and a.in_flight is not None
                             and host.sessions[other].in_flight is not None)[1])
    assert wait_for(lambda: (step(), a.begun)[1]), "its turn began (held open by the stand-in)"
    [child] = spawner.children
    return SimpleNamespace(host=host, runner=runner, a=a, la=a.launch, other=other, child=child, hold=hold,
                           step=step)


def _kill_due_sibling_and_watch(w):
    """The ordinary sibling's stop, its grace run out; then ONE watchdog pass (`enforce_deadlines`), timed."""
    w.child.exits_on_terminate = False
    with w.runner.lock:
        w.host._stop(w.host.sessions[w.other], w.runner.clock())
    stopped = w.host.sessions[w.other].stopping_since
    assert wait_for(lambda: w.runner.clock() - stopped >= w.host.kill_grace, WAIT, 0.02)
    began = time.monotonic()
    w.runner.enforce_deadlines()
    took = time.monotonic() - began
    with w.runner.lock:
        w.runner._emit([])
    assert w.child.killed == 1 and took < 1.0, (w.child.killed, took)


def _turn_ends(w, n="1"):
    return [e for sid, e in w.runner.pending if sid == SID and e["kind"] == "turn_ended" and e.get("message") == int(n)]


def test_l4_a_classifier_that_raises_forever_is_bounded_by_the_watchdog(sup, tmp_path, monkeypatch):
    """L4: the shim is killed through its handle while the turn runs; its classification raises on EVERY pass, so no
    proof result is ever applied. The deadline starts at the FIRST observation of the shim's terminal status and is
    not reset by the repeated exceptions; at its expiry the WATCHDOG (under the runner lock, from memory) fails the
    turn ONCE with the stated reason, makes the checkout HELD and ends the session, and the sibling's due KILL is still
    sent in under a second in that same pass. A classifier that later works changes nothing: no second failure, no
    release, no respawn. (C3-2b-4a, review round 1, R2) The classification is the proof READER's (`shimchild.
    read_proof`, off the loop thread): it raises there, the reader answers FAILED, and a later pass asks again (one
    read at a time for the launch)."""
    w = _proof_pending_world(sup, tmp_path)
    try:
        real_read = shimchild.read_proof
        broken = {"on": True, "calls": 0}

        def read_proof(snapshot):
            if snapshot.marker == w.la.handle.marker and broken["on"]:
                broken["calls"] += 1
                raise RuntimeError("injected: the classification keeps failing")
            return real_read(snapshot)
        monkeypatch.setattr(shimchild, "read_proof", read_proof)
        w.la.handle._kill_shim()
        assert wait_for(lambda: w.la.handle._observe() is not None)
        assert wait_for(lambda: (w.step(), w.a.child.shim_status is not None)[1]), "its end observed"
        first = w.a.sup_over_since
        assert first is not None
        assert wait_for(lambda: (w.step(), broken["calls"] >= 3)[1]), "the classification raised again and again"
        assert w.a.sup_over_since == first, "repeated exceptions never reset the deadline"
        assert not w.a.ended and _turn_ends(w) == [], "nothing settled while the proof is pending"
        assert wait_for(lambda: w.runner.clock() - first >= w.host.proof_deadline, WAIT, 0.02)
        _kill_due_sibling_and_watch(w)
        ends = _turn_ends(w)
        assert len(ends) == 1 and not ends[0]["ok"] and ends[0]["detail"] == SessionHost.PROOF_EXPIRED[:300], ends
        assert w.a.ended and w.host.groups.state(w.la.token) == HELD and w.la.launch_id in sup.ids()
        broken["on"] = False                # (the classifier works again)
        for _ in range(4):
            w.step()
        assert len(_turn_ends(w)) == 1, "no second failure"
        assert w.host.groups.state(w.la.token) == HELD and w.a.launch is w.la and w.a.attempt is None
        assert w.la.lifecycle != shimlaunch.Launch.RELEASED
    finally:
        w.hold.write_text("")


def test_l4_a_classifier_that_hangs_is_bounded_and_its_late_result_changes_nothing(sup, tmp_path, monkeypatch):
    """L4: the classification HANGS (C3-2b-4a review round 1, R2: on its proof READER thread; the loop's passes go
    on). The watchdog crosses the deadline: one failure, HELD, ended, the sibling's due KILL in under a second. The
    classifier then returns a late result, made "empty" here (a proof of the group gone, as a reader would answer
    it): nothing changes (no reopening, no release, HELD kept, no respawn, no second failure): the launch's turn was
    unsettled at the expiry, so its release was never authorized, and it is no proof target again (UNSETTLED AT
    EXPIRY: the late result is rejected; review round 1, R1)."""
    w = _proof_pending_world(sup, tmp_path)
    try:
        real_read = shimchild.read_proof
        gate, inside, calls = threading.Event(), threading.Event(), []

        def read_proof(snapshot):
            if snapshot.marker == w.la.handle.marker:
                calls.append(threading.current_thread().name)
                inside.set()
                assert gate.wait(WAIT)
                return shimchild.ProofRead(snapshot, "empty", {"outcome": "empty", "leader_exit": 0})
            return real_read(snapshot)
        monkeypatch.setattr(shimchild, "read_proof", read_proof)
        w.la.handle._kill_shim()
        assert wait_for(lambda: w.la.handle._observe() is not None)
        try:
            assert wait_for(lambda: (w.step(), inside.is_set())[1]), "the classification hangs, on its reader"
            first = w.a.sup_over_since
            assert first is not None
            assert wait_for(lambda: (w.step(), w.runner.clock() - first >= w.host.proof_deadline)[1], WAIT, 0.02), \
                "the loop's passes go on while it hangs"
            _kill_due_sibling_and_watch(w)
            assert not gate.is_set() and len(calls) == 1 and calls[0].startswith("proof-reader-"), calls
            ends = _turn_ends(w)
            assert len(ends) == 1 and ends[0]["detail"] == SessionHost.PROOF_EXPIRED[:300], ends
            assert w.a.ended and w.host.groups.state(w.la.token) == HELD
        finally:
            gate.set()
        assert wait_for(lambda: (w.step(), not w.host.readers.outstanding)[1]), "the late result came back"
        for _ in range(4):
            w.step()
        assert len(_turn_ends(w)) == 1, "no second failure from the late result"
        assert w.a.ended and w.host.groups.state(w.la.token) == HELD and w.la.launch_id in sup.ids()
        assert w.la.lifecycle != shimlaunch.Launch.RELEASED and w.a.launch is w.la and w.a.attempt is None
    finally:
        w.hold.write_text("")


@pytest.mark.parametrize("how", ["fresh", "staged"])
def test_r6_a_shims_end_stops_every_write_while_its_proof_is_pending(world, monkeypatch, how):
    """R6: the shim is killed through its handle before any LEADER_EXIT, while its stand-in CLI still reads stdin; the
    proof's classification is made to fail, so no proof result is ever applied. The shim's observed end alone stops
    every write to the session: a FRESH turn (a message queued after it) and the CONTINUATION of a turn already being
    written (a staged write). Across the next tick and a further one: zero bytes reach the CLI's stdin; the launch
    stays fenced and attached; nothing is released."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    view = w.s.child                        # (every write to the CLI goes through the view; its pipe object is I/O-only)
    written, real_write = [], view.write
    view.write = lambda data: (lambda n: (written.append(n if isinstance(n, int) else 0), n)[1])(real_write(data))
    if how == "staged":
        w.send("two " + "x" * (4 << 20))
        assert w.until(lambda: w.s.writing is not None and sum(written) > 0 and len(w.s.outbuf) > 0), \
            "a turn part written, the rest staged"
    real_read = shimchild.read_proof

    def read_proof(snapshot):              # (C3-2b-4a, review round 1, R2: the classification is the reader's)
        if snapshot.marker == la.handle.marker:
            raise RuntimeError("injected: the proof's classification failed")
        return real_read(snapshot)
    monkeypatch.setattr(shimchild, "read_proof", read_proof)
    la.handle._kill_shim()
    assert wait_for(lambda: la.handle._observe() is not None), "the shim is over (no LEADER_EXIT)"
    assert la.handle.leader_code is None
    assert w.until(lambda: w.s.child.shim_status is not None), "its end applied to the view"
    try:
        del written[:]
        if how == "fresh":
            w.send("two")
        w.step()
        w.step()
        assert sum(written) == 0, f"bytes written to the CLI's stdin after its shim's end: {sum(written)}"
        assert w.s.child.proof is None, "no proof result applied (its classification fails)"
        assert w.s.launch is la and w.host.groups.state(la.token) == STOPPING, "fenced and attached"
        assert la.lifecycle != shimlaunch.Launch.RELEASED and la.launch_id in w.sup.ids(), "nothing released"
        if how == "fresh":
            assert [m.id for m in w.s.inbox] == ["2"], "the fresh turn waits"
    finally:
        w.s.child.close()


# ---------------------------------------------------------------- C3-2b-4a, review round 1


def _exited_with_a_pending_proof(sup, tmp_path, monkeypatch):
    """(Review round 1, R1) A supervised session whose CLI answers its turn natively and then exits by itself (its
    group empty: the shim writes a GENUINE marker and exits EXIT_EMPTY); every marker read made by a proof reader
    blocks (`BlockedReads`). Returned once the exit is applied and settled (the release AUTHORIZED) and the proof read
    is outstanding: proof-pending, its deadline running from the shim's observed end."""
    reads = BlockedReads(monkeypatch)
    quit_ = tmp_path / "quit"
    w = _proof_pending_world(sup, tmp_path, text=f"one exit-on {quit_}")
    assert wait_for(lambda: (w.step(), len(_turn_ends(w)) == 1)[1]), "its turn answered"
    quit_.write_text("")
    assert wait_for(lambda: (w.step(), w.a.sup_settled and w.a.child.shim_status is not None
                             and reads.inside.is_set())[1]), "exit applied and settled; the proof read outstanding"
    assert w.a.sup_seen == "exit" and w.a.child.proof is None and w.host.groups.state(w.la.token) == STOPPING
    assert w.la.handle.shim_poll() == groupshim.EXIT_EMPTY and _turn_ends(w)[0]["ok"]
    return w, reads


def _closed(handle) -> bool:
    """Every pipe of the handle closed (`ShimChild.close`): the command pipe (closed by nothing else once the shim is
    over), the event pipe (closed by the drain at its EOF too) and the CLI's stdio (by the view's close too)."""
    io = handle.piped_io
    return handle._cmd is None and handle._evt is None and (
        io is None or ((io._stdout is None or io._stdout.closed) and (io._stdin is None or io._stdin.closed)))


def _released_spy(monkeypatch):
    """(C3-2b-4c, Q2) The answers of every release job's worker half for an attached launch (`remove_record`)."""
    answers = []
    real = shimlaunch.remove_record

    def remove_record(*a, **k):
        got = real(*a, **k)
        answers.append(got)
        return got
    monkeypatch.setattr(shimlaunch, "remove_record", remove_record)
    return answers


def test_rr1_r1_release_first_then_expiry_installs_nothing_and_the_apply_detaches(sup, tmp_path, monkeypatch):
    """R1, RELEASE FIRST: the genuine proof comes and the authorized release job is made (C3-2b-4c, Q2: on a worker,
    the journal record removed and synced, the registry entry left fenced); BEFORE its result is applied under the
    runner lock, the deadline watchdog expires the launch. The record already removed, the launch is released in
    substance: NOTHING is promoted (not HELD, not in the HELD index; its entry still fences the checkout only until the
    application). The release result is then APPLIED all the same: the entry lifted and the launch detached in one
    step (attachment cleared, pipes closed). Final state: the session ENDED (the expiry's reason: released), its turn
    answered once (natively, never resettled), no registry entry, no journal record, the launch RELEASED, nothing
    respawned."""
    w, reads = _exited_with_a_pending_proof(sup, tmp_path, monkeypatch)
    answers = _released_spy(monkeypatch)
    at_expiry = []
    try:
        first = w.a.sup_over_since
        assert wait_for(lambda: w.runner.clock() - first >= w.host.proof_deadline, WAIT, 0.02)
        reads.gate.set()
        assert wait_for(lambda: (w.step(), w.la.launch_id in w.host.releasers.outstanding or w.la.removed)[1]), \
            "the release job handed to a worker"
        assert wait_for(lambda: w.la.removed), "the job done: the record removed (no pass has applied it)"
        w.runner.enforce_deadlines()        # (the watchdog, between the job's completion and its application)
        at_expiry.append((w.a.ended, w.a.sup_expired, w.host.groups.state(w.la.token), w.la.token in
                          w.host.groups.held, w.host.groups.blocked(w.a.cwd), w.a.launch is w.la))
        # (Sol's review of C3-2b-4c, F4) the reason says the checkout is released WHEN the removal is applied, not
        # already: it is still fenced
        assert at_expiry == [(True, SessionHost.PROOF_EXPIRED_APPLYING, STOPPING, False, True, True)], \
            "expired (ended) with NOTHING promoted, still fenced and attached until the release is applied"
        assert wait_for(lambda: (w.step(), w.a.launch is None)[1]), "the release result applied: detached"
        for _ in range(3):
            w.step()
        assert answers.count(shimlaunch.REMOVED) == 1 and w.la.lifecycle == shimlaunch.Launch.RELEASED
        assert w.host.groups.state(w.la.token) is None and w.la.token not in w.host.groups.held
        assert not w.host.groups.blocked(w.a.cwd) and w.la.launch_id not in sup.ids(), "no entry, no record"
        assert w.a.ended and w.a.child is None and w.a.attempt is None, "ended, detached, nothing respawned"
        assert _closed(w.la.handle), "its pipes closed"
        assert len(_turn_ends(w)) == 1 and _turn_ends(w)[0]["ok"], "answered once, never resettled"
        ended = [e for sid, e in w.runner.pending if sid == SID and e["kind"] == "ended"]
        # (Review round 2, R5) the reason says what happened to the checkout: released, not held; (F4) on the
        # application, the record already removed
        assert len(ended) == 1 and ended[0]["detail"] == SessionHost.PROOF_EXPIRED_APPLYING[:300], ended
        assert "released" in ended[0]["detail"] and "held" not in ended[0]["detail"], ended
        assert ended[0]["detail"] != SessionHost.PROOF_EXPIRED_RELEASED[:300], "not reported as already released"
    finally:
        reads.gate.set()
        w.hold.write_text("")


def test_review_f4_an_expiry_that_finds_no_entry_and_no_removal_reports_the_checkout_released(sup, tmp_path,
                                                                                              monkeypatch):
    """(C3-2b-4a review round 2, R5, and review round 1, R1(a); kept by C3-2b-4c's review F4) The deadline passes with
    the proof read pending and no release job done (the record not removed), but the registry holds NO entry for the
    launch any more (dropped through the registry itself, so the expiry's real `try_hold` finds none and answers
    MISSING). The expiry promotes nothing and INSTALLS nothing: no entry, and the token not in the HELD index (R1(a):
    a hold promotes only an existing entry). Its reason says the checkout was released (PROOF_EXPIRED_RELEASED), not
    held and not "awaiting its application" (that is only for a removed record)."""
    w, reads = _exited_with_a_pending_proof(sup, tmp_path, monkeypatch)
    try:
        first = w.a.sup_over_since
        assert wait_for(lambda: (w.step(), w.runner.clock() - first >= w.host.proof_deadline)[1], WAIT, 0.02)
        assert not w.la.removed, "no release job done"
        assert w.host.groups.try_lift(w.la.token) == node_groups.Groups.RESERVED, "the entry dropped"
        assert w.host.groups.state(w.la.token) is None and w.la.token not in w.host.groups.held
        w.runner.enforce_deadlines()
        assert w.a.ended and w.a.sup_expired == SessionHost.PROOF_EXPIRED_RELEASED, w.a.sup_expired
        assert w.la.token not in w.host.groups.held, "nothing promoted, nothing put in the HELD index"
        assert w.host.groups.state(w.la.token) is None, "nothing installed"
    finally:
        reads.gate.set()
        w.hold.write_text("")


def test_rr1_r1_expiry_first_then_the_genuine_proof_clears_once_and_nothing_respawns(sup, tmp_path, monkeypatch):
    """R1, EXPIRY FIRST (the ruled exception): the release is AUTHORIZED (the exit settled), the proof read hangs, and
    the deadline watchdog expires the launch: its existing reservation PROMOTED to HELD, the session ended. The proof
    read then returns GENUINE: the late release is made on it and applied; the journal record and the fence cleared
    EXACTLY ONCE (one RELEASED answer, one record removal); the session stays ENDED; nothing is resettled (the turn
    answered once, natively; no settlement after the expiry) and nothing respawns."""
    w, reads = _exited_with_a_pending_proof(sup, tmp_path, monkeypatch)
    answers = _released_spy(monkeypatch)
    removed, real_remove = [], sup.journal.remove
    sup.journal.remove = lambda launch_id: (removed.append(launch_id), real_remove(launch_id))[1]
    settles, real_settle = [], w.host._settle
    w.host._settle = lambda s, now: (settles.append(s.launch), real_settle(s, now))[1]
    try:
        first = w.a.sup_over_since
        assert wait_for(lambda: (w.step(), w.runner.clock() - first >= w.host.proof_deadline)[1], WAIT, 0.02)
        w.runner.enforce_deadlines()
        assert w.a.ended and w.a.sup_expired and w.a.sup_seen == "exit", "expired; its release still authorized"
        assert w.host.groups.state(w.la.token) == HELD and w.la.launch_id in sup.ids(), "HELD: promoted, not installed"
        assert w.a.launch is w.la and answers == [] and removed == []
        with w.runner.lock:
            w.runner._emit([])
        ended = [e for sid, e in w.runner.pending if sid == SID and e["kind"] == "ended"]
        # (Review round 2, R5) a reservation WAS promoted: the reason says the checkout is held. (C3-2b-4b-1, P1) And
        # its turn had already ended (the release authorized, not applied): never "the turn is failed"
        assert len(ended) == 1 and ended[0]["detail"] == SessionHost.PROOF_EXPIRED_SETTLED[:300], ended
        assert "held" in ended[0]["detail"] and "turn is failed" not in ended[0]["detail"], ended
        reads.gate.set()
        assert wait_for(lambda: (w.step(), w.a.launch is None)[1]), "the late genuine proof released and applied"
        for _ in range(3):
            w.step()
        assert answers.count(shimlaunch.REMOVED) == 1 and removed == [w.la.launch_id], (answers, removed)
        assert w.host.groups.state(w.la.token) is None and not w.host.groups.blocked(w.a.cwd)
        assert w.la.launch_id not in sup.ids() and w.la.lifecycle == shimlaunch.Launch.RELEASED
        assert w.a.ended and w.a.attempt is None and w.a.child is None, "still ended; nothing respawned"
        assert settles == [] and len(_turn_ends(w)) == 1 and _turn_ends(w)[0]["ok"], "nothing resettled"
        assert _closed(w.la.handle), "detached: its pipes closed"
    finally:
        reads.gate.set()
        w.hold.write_text("")


def test_rr1_r2_1_a_hung_marker_read_never_keeps_the_hub_waiting(rsup, tmp_path, monkeypatch):
    """R2 pin (1), through a real hub: a supervised session's turn runs and m2 waits behind it; its shim is killed
    (no LEADER_EXIT, no marker) and its proof read HANGS on its reader thread. Meanwhile an ordinary sibling completes
    a turn (the hub shows it done); at the deadline the watchdog expires the launch, and the hub RECEIVES the turn's
    failure (the expiry's reason) and m2's outcome (failed by the session's end) while the read is still blocked.
    Exactly ONE reader was started for that launch across every pass. Then the read returns: the launch, unsettled at
    its expiry, stays ended and fenced (HELD, its record kept, attached), nothing released or respawned."""
    from agent_comms import hosted
    from test_hosted_sessions import P2, msg, start
    from test_session_host import init, result
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    host.proof_deadline = 1.5
    hold = tmp_path / "hold"
    sib = start(senv, "sibling", project=P2)["session_id"]
    sid = start(senv, f"hold {hold}")["session_id"]
    rsup.chosen.add(sid)
    reads = BlockedReads(monkeypatch)
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sid].supervised
                                 and host.sessions[sid].in_flight is not None
                                 and host.sessions[sib].in_flight is not None)[1])
        r = senv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "two"})
        assert r.status_code == 200, r.text
        assert wait_for(lambda: (runner.pass_once(), [m["n"] for m in runner.queue.get(sid, [])] == [2])[1])
        s = host.sessions[sid]
        la = s.launch
        la.handle._kill_shim()
        assert wait_for(lambda: la.handle._observe() is not None)
        assert wait_for(lambda: (runner.pass_once(), reads.inside.is_set())[1]), "its proof read hangs"
        [child] = rsup.spawner.children
        child.emit(init(sib), result(sib, text="SIBLING"))
        assert wait_for(lambda: (runner.pass_once(), msg(senv, sib, 1)["state"] == "done")[1]), \
            "the sibling completed a turn meanwhile"
        first = s.sup_over_since
        assert wait_for(lambda: (runner.pass_once(), runner.clock() - first >= host.proof_deadline)[1], WAIT, 0.02)
        runner.enforce_deadlines()

        def answered():
            m = {x["n"]: x for x in hosted._messages(senv.board.conn, sid)}
            return m[1]["state"] == "failed" and m.get(2, {}).get("state") == "failed"
        assert wait_for(lambda: (runner.pass_once(), answered())[1]), "the hub has every outcome"
        m = {x["n"]: x for x in hosted._messages(senv.board.conn, sid)}
        assert m[1]["detail"] == SessionHost.PROOF_EXPIRED[:300], m[1]
        assert m[2]["detail"].startswith("session ended:"), m[2]
        assert hosted._session(senv.board.conn, sid)["state"] == "ended"
        assert not reads.gate.is_set() and reads.started == {la.handle.marker: 1} and host.readers.started == 1, \
            "the read still blocked; ONE reader for the launch across every pass"
        assert reads.elsewhere == [], reads.elsewhere
    finally:
        reads.gate.set()
    try:
        assert wait_for(lambda: (runner.pass_once(), not host.readers.outstanding)[1]), "the read returned"
        for _ in range(3):
            runner.pass_once()
        assert s.ended and host.groups.state(la.token) == HELD and la.launch_id in rsup.ids()
        assert s.launch is la and la.lifecycle != shimlaunch.Launch.RELEASED and s.attempt is None
        assert len([x for x in hosted._messages(senv.board.conn, sid) if x["state"] == "failed"]) == 2
    finally:
        hold.write_text("")


def test_rr1_r2_2_exhausted_reader_capacity_never_stalls_the_loop_and_a_waiting_launch_still_expires(
        sup, tmp_path, monkeypatch):
    """R2 pin (2): every reader is taken by a hung read (the cap made 1 here: PROOF_READERS_MAX is the production
    constant, 4). A second supervised launch whose shim then ends needs a read and finds no capacity: it WAITS (no
    reader started for it), while the loop's passes go on and flush (an ordinary sibling's turn is settled and
    reported meanwhile); and its proof-pending deadline still expires ON TIME (the watchdog, from its first
    observation), with its checkout HELD and its session ended."""
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild, init, result
    assert session_host.PROOF_READERS_MAX == 4
    reads = BlockedReads(monkeypatch)
    other, third = tmp_path / "b-checkout", tmp_path / "sib-checkout"
    other.mkdir()
    third.mkdir()
    OTHER = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id in (SID, SIB)
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                       probe=lambda pid, start: "gone", start_of=lambda pid: None)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    host.proof_deadline = 1.5
    host.readers.cap = 1
    hold_a, hold_b = tmp_path / "hold-a", tmp_path / "hold-b"
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.open(OTHER, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(third))
    host.send(SID, f"hold {hold_a}", message_id="1")
    host.send(SIB, f"hold {hold_b}", message_id="1")
    host.send(OTHER, "sibling", message_id="1")
    a, b, o = host.sessions[SID], host.sessions[SIB], host.sessions[OTHER]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()
    try:
        assert wait_for(lambda: (step(), a.launch is not None and b.launch is not None and o.in_flight is not None
                                 and a.in_flight is not None and b.in_flight is not None)[1])
        la_a, la_b = a.launch, b.launch
        la_a.handle._kill_shim()
        assert wait_for(lambda: la_a.handle._observe() is not None)
        assert wait_for(lambda: (step(), reads.inside.is_set())[1]), "A's read hangs: the one reader taken"
        la_b.handle._kill_shim()
        assert wait_for(lambda: la_b.handle._observe() is not None)
        assert wait_for(lambda: (step(), b.sup_over_since is not None)[1]), "B's end observed"
        first_b = b.sup_over_since
        for _ in range(3):
            step()
        assert host.readers.outstanding == {la_a.launch_id: (SID, a.gen, la_a.launch_id)}, "B waits for capacity"
        assert reads.started == {la_a.handle.marker: 1}, reads.started
        [child] = spawner.children
        child.emit(init(OTHER), result(OTHER, text="SIBLING"))
        assert wait_for(lambda: (step(), any(sid == OTHER and e["kind"] == "turn_ended" and e["ok"]
                                             for sid, e in runner.pending))[1]), "the loop runs and flushes"
        assert wait_for(lambda: (step(), runner.clock() - first_b >= host.proof_deadline)[1], WAIT, 0.02)
        began = time.monotonic()
        runner.enforce_deadlines()
        assert time.monotonic() - began < 1.0
        assert b.ended and b.sup_expired and host.groups.state(la_b.token) == HELD, "B expired on time, waiting"
        assert runner.clock() - first_b < host.proof_deadline + 1.0
        assert la_b.launch_id not in host.readers.outstanding and not reads.gate.is_set()
    finally:
        reads.gate.set()
        hold_a.write_text("")
        hold_b.write_text("")


class _Recording:
    """A host lock, instrumented: the same lock, each acquirer's thread name recorded."""

    def __init__(self, real, seen, name):
        self._real, self._seen, self._name = real, seen, name

    def acquire(self, *a, **k):
        self._seen.append((self._name, threading.current_thread().name))
        return self._real.acquire(*a, **k)

    def release(self):
        self._real.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def test_rr1_r2_3_a_reader_takes_no_host_lock_and_calls_no_stateful_handle_api(world, monkeypatch):
    """R2 pin (3), by instrumentation: across a supervised session's life to its release on a proof READ BY A READER
    (the exit, the read, the release), no proof reader thread takes a host lock (the launch's `state_lock`, the runner
    lock, the registry lock) or calls a stateful handle API (`_pump`, `_observe`, `shim_poll`, `empty`, `refused`,
    `lost`, `poll`, `take_proof`, `proof_snapshot`). And statically: the reader's function reaches nothing but the
    marker reader and the result type, and the reader thread's body nothing but that function and its queue."""
    import ast
    import inspect
    import textwrap
    w = world
    seen = []
    w.runner.lock = _Recording(w.runner.lock, seen, "runner lock")
    w.host.groups.lock = _Recording(w.host.groups.lock, seen, "registry lock")
    for name in ("_pump", "_observe", "shim_poll", "empty", "refused", "lost", "poll", "take_proof",
                 "proof_snapshot"):
        real = getattr(shimchild.ShimChild, name)
        monkeypatch.setattr(shimchild.ShimChild, name,
                            (lambda n, r: lambda self, *a, **k: (seen.append((n, threading.current_thread().name)),
                                                                r(self, *a, **k))[1])(name, real))
    reader_ran = []
    real_read = shimchild.read_proof
    monkeypatch.setattr(shimchild, "read_proof",
                        lambda snap: (reader_ran.append(threading.current_thread().name), real_read(snap))[1])
    w.send("one")
    la = attached(w)
    la.state_lock = _Recording(la.state_lock, seen, "launch state_lock")
    assert w.until(lambda: w.reported("turn_ended", 1))
    w.send("two exit-after 0.2")
    assert w.until(lambda: w.s.launch is None)
    monkeypatch.undo()
    assert la.lifecycle == shimlaunch.Launch.RELEASED
    assert reader_ran and all(n.startswith("proof-reader-") for n in reader_ran), reader_ran
    assert [x for x in seen if x[1].startswith("proof-reader-")] == [], "a reader took a lock or a stateful API"
    assert any(x[0] == "launch state_lock" for x in seen), "the instrumentation saw the release's lock"
    fn = ast.parse(textwrap.dedent(inspect.getsource(shimchild.read_proof)))
    called = {n.func.id if isinstance(n.func, ast.Name) else n.func.attr
              for n in ast.walk(fn) if isinstance(n, ast.Call)}
    assert called == {"read_marker", "ProofRead"}, called
    body = ast.parse(textwrap.dedent(inspect.getsource(session_host.ProofReaders._proof_reader)))
    called = {ast.unparse(n.func) for n in ast.walk(body) if isinstance(n, ast.Call)}
    assert called == {"hostlog.enqueue_only", "shimchild.read_proof", "self._done.put"}, called
    snap = la.handle.proof_snapshot()
    assert set(vars(snap)) == {"marker", "key", "boot", "status"}, "the snapshot holds no handle"


def test_rr1_r2_the_release_takes_only_its_own_handles_genuine_result(world):
    """R2, how the evidence is carried: the reader's result goes into the serialized release as `evidence`, and the
    release reads NO marker; it accepts a result only through the handle that made the snapshot (`take_proof`: that
    handle's marker, secret and boot, and the exit status IT observed, with a pair in PROOF_PAIRS). A result for
    another launch's marker, a forged secret, another status, a lost result, or no evidence: KEPT, nothing removed,
    nothing lifted. Its own genuine result: RELEASED, once."""
    from dataclasses import replace
    w = world
    w.send("one exit-after 0.2")
    la = attached(w)
    real_take = w.host.readers.take
    w.host.readers.take = lambda key, snap, wait=True: None     # (no result is ever collected: the test feeds them)
    assert w.until(lambda: w.s.sup_settled and w.s.child.shim_status is not None), "exit applied and settled"
    snap = la.handle.proof_snapshot()
    assert snap is not None and snap.status == groupshim.EXIT_EMPTY
    genuine = shimchild.read_proof(snap)
    assert genuine.kind == "empty"
    sup = w.sup.supervision
    forged = [shimchild.ProofRead(replace(snap, marker=snap.marker + ".other"), "empty", genuine.record),
              shimchild.ProofRead(replace(snap, key=b"x" * len(snap.key)), "empty", genuine.record),
              shimchild.ProofRead(replace(snap, status=groupshim.EXIT_UNSYNCED), "empty", genuine.record),
              shimchild.ProofRead(snap, "lost", None), shimlaunch.NO_EVIDENCE]
    reads = []
    real_marker = shimchild.read_marker
    shimchild.read_marker = lambda *a, **k: (reads.append(a), real_marker(*a, **k))[1]
    try:
        for ev in forged:
            assert shimlaunch.release(w.host.groups, sup.journal, sup.owners, la, evidence=ev) == shimlaunch.KEPT, ev
            assert la.launch_id in w.sup.ids() and la.lifecycle != shimlaunch.Launch.RELEASED
        assert shimlaunch.release(w.host.groups, sup.journal, sup.owners, la, evidence=genuine) == shimlaunch.RELEASED
        assert shimlaunch.release(w.host.groups, sup.journal, sup.owners, la,
                                  evidence=genuine) == shimlaunch.ALREADY_RELEASED
    finally:
        shimchild.read_marker = real_marker
        w.host.readers.take = real_take
    assert reads == [], "the release read no marker"
    assert la.launch_id not in w.sup.ids() and w.host.groups.state(la.token) is None


def test_q2_the_workers_half_takes_only_its_own_handles_genuine_result(world):
    """(C3-2b-4c, Q2) As `test_rr1_r2_the_release_takes_only_its_own_handles_genuine_result`, for an ATTACHED launch's
    worker half (`shimlaunch.remove_record`): a result for another marker, a forged secret, another status, a lost
    result, or no evidence: KEPT, nothing removed. Its own genuine result: REMOVED (the record gone, the entry still
    fenced), then REMOVED again (idempotent); the receiver's `lift` makes it RELEASED. No marker read."""
    from dataclasses import replace
    w = world
    w.send("one exit-after 0.2")
    la = attached(w)
    real_take = w.host.readers.take
    w.host.readers.take = lambda key, snap, wait=True: None     # (no result is ever collected: the test feeds them)
    assert w.until(lambda: w.s.sup_settled and w.s.child.shim_status is not None), "exit applied and settled"
    snap = la.handle.proof_snapshot()
    genuine = shimchild.read_proof(snap)
    sup = w.sup.supervision
    forged = [shimchild.ProofRead(replace(snap, marker=snap.marker + ".other"), "empty", genuine.record),
              shimchild.ProofRead(replace(snap, key=b"x" * len(snap.key)), "empty", genuine.record),
              shimchild.ProofRead(replace(snap, status=groupshim.EXIT_UNSYNCED), "empty", genuine.record),
              shimchild.ProofRead(snap, "lost", None), shimlaunch.NO_EVIDENCE]
    reads = []
    real_marker = shimchild.read_marker
    shimchild.read_marker = lambda *a, **k: (reads.append(a), real_marker(*a, **k))[1]
    try:
        for ev in forged:
            assert shimlaunch.remove_record(w.host.groups, sup.journal, sup.owners, la, evidence=ev) == shimlaunch.KEPT
            assert la.launch_id in w.sup.ids() and not la.removed, ev
        assert shimlaunch.remove_record(w.host.groups, sup.journal, sup.owners, la,
                                        evidence=genuine) == shimlaunch.REMOVED
        assert la.launch_id not in w.sup.ids() and w.host.groups.blocked(w.s.cwd), "removed; still fenced"
        assert shimlaunch.remove_record(w.host.groups, sup.journal, sup.owners, la,
                                        evidence=genuine) == shimlaunch.REMOVED
        assert shimlaunch.lift(w.host.groups, sup.owners, la) == shimlaunch.RELEASED
    finally:
        shimchild.read_marker = real_marker
        w.host.readers.take = real_take
    assert reads == [], "the worker read no marker"
    assert w.host.groups.state(la.token) is None


def test_rr1_r3_a_released_handle_is_closed_before_the_next_targets_step(sup, tmp_path):
    """R3: two supervised sessions, A's target first; A's release succeeds in the pass under test (its proof read's
    result held back until then); the SECOND target's step (B's) then raises. At that moment A's pipes are ALREADY
    closed: each released handle is closed off the lock in its own target's `finally`, before the next target is
    proven (before, they were closed after the loop over every target, which B's step never let it reach)."""
    other = tmp_path / "b-checkout"
    other.mkdir()
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id in (SID, SIB)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    hold = tmp_path / "hold"
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.send(SID, "one exit-after 0.2", message_id="1")
    host.send(SIB, f"hold {hold}", message_id="1")
    a, b = host.sessions[SID], host.sessions[SIB]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()
    try:
        armed, real_take = [], host.readers.take
        host.readers.take = lambda key, snap, wait=True: real_take(key, snap, wait=wait) if armed else None
        assert wait_for(lambda: (step(), a.launch is not None and b.launch is not None)[1])
        la_a, la_b = a.launch, b.launch
        assert wait_for(lambda: (step(), a.sup_settled and a.child.shim_status is not None)[1]), "A authorized"
        key = (SID, a.gen, la_a.launch_id)
        assert real_take(key, la_a.handle.proof_snapshot()) is None
        assert wait_for(lambda: (host.readers.collect(), key in host.readers.results)[1]), "A's proof read done"
        armed.append(1)
        # (C3-2b-4c, Q2) A's release is a worker's job: one pass hands it over, the worker removes A's record; the
        # NEXT pass applies it (lifted, detached) and closes A's handle before any target is proven
        step()
        assert wait_for(lambda: la_a.removed), "A's release job done: its record removed"
        at_b, real_prove = [], host.prove

        def prove(targets):
            if any(t[2] is la_b for t in targets):
                at_b.append((la_a.lifecycle, _closed(la_a.handle)))
                raise RuntimeError("injected: the next target's step raises")
            return real_prove(targets)
        host.prove = prove
        assert list(host.sessions)[:2] == [SID, SIB], "A's target first, then B's"
        with pytest.raises(RuntimeError):
            runner._launch_phase()
        assert at_b == [(shimlaunch.Launch.RELEASED, True)], ("A's pipes closed before B's step", at_b)
    finally:
        hold.write_text("")


def test_rr1_handshake_expiry_with_two_queued_messages(sup, tmp_path, monkeypatch):
    """(Sol's pin) A supervised Codex session held in its handshake (never ready), m1 its starting message and m2
    queued behind it. Its shim is killed and its proof read hangs; at the deadline the watchdog expires it: m1 is
    failed ONCE with the expiry's reason (main's `_fail_start`), and m2 is answered ONCE by the session's end (the
    `ended` report, with the same reason; the hub fails every message it had not settled with it), never failed as a
    handshake's. Later passes, the read returned, add nothing."""
    reads = BlockedReads(monkeypatch)
    host, runner, store = _codex_host(sup, tmp_path, ["hold-thread-start"])
    host.proof_deadline = 1.5
    host.send(SID, "one", message_id="1")
    host.send(SID, "two", message_id="2")
    s = host.sessions[SID]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def ends(n=None):
        return [e for sid, e in runner.pending if sid == SID and e["kind"] == "turn_ended"
                and (n is None or e.get("message") == n)]
    try:
        assert wait_for(lambda: (step(), s.launch is not None)[1]), "started, supervised"
        la = s.launch
        for _ in range(5):
            step()
        assert not s.ready and s.in_flight is None and [m.id for m in s.inbox] == ["1", "2"], "in its handshake"
        la.handle._kill_shim()
        assert wait_for(lambda: la.handle._observe() is not None)
        assert wait_for(lambda: (step(), reads.inside.is_set())[1]), "its proof read hangs"
        first = s.sup_over_since
        assert wait_for(lambda: (step(), runner.clock() - first >= host.proof_deadline)[1], WAIT, 0.02)
        runner.enforce_deadlines()
        with runner.lock:
            runner._emit([])
        assert len(ends(1)) == 1 and not ends(1)[0]["ok"], ends()
        assert ends(1)[0]["detail"] == SessionHost.PROOF_EXPIRED[:300], ends()
        assert ends(2) == [], "m2 is never failed as a handshake's"
        ended = [e for sid, e in runner.pending if sid == SID and e["kind"] == "ended"]
        assert s.ended and not s.inbox and len(ended) == 1, "m2 answered once, by the session's end"
        assert ended[0]["detail"] == SessionHost.PROOF_EXPIRED[:300], ended
        reads.gate.set()
        for _ in range(4):
            step()
        assert len(ends()) == 1 and len([e for sid, e in runner.pending if sid == SID and e["kind"] == "ended"]) == 1
        assert host.groups.state(la.token) == HELD and s.launch is la and la.launch_id in sup.ids()
    finally:
        reads.gate.set()
        (store / "hold-thread-start").unlink()


# ---------------------------------------------------------------- C3-2b-4a, review round 2


def _failing_reader_starts(monkeypatch, n: int) -> list:
    """The next `n` starts of a proof reader thread raise (temporary thread exhaustion: `Thread.start`'s own
    RuntimeError); every other thread starts as usual. Returns the launch ids whose start failed, in order."""
    failed = []
    real = threading.Thread.start

    def start(self):
        if self.name.startswith("proof-reader-") and len(failed) < n:
            failed.append(self.name[len("proof-reader-"):])
            raise RuntimeError("can't start new thread")
        return real(self)
    monkeypatch.setattr(threading.Thread, "start", start)
    return failed


def test_rr2_r4_a_reader_that_could_not_start_is_retried_for_the_same_launch(world, monkeypatch):
    """R4: the proof reader's thread fails to START once (`Thread.start` raises). Its slot is not kept: the launch is
    not left "outstanding" with no reader to complete it. A later pass starts a reader for the SAME launch; its proof
    is read and it is released."""
    w = world
    failed = _failing_reader_starts(monkeypatch, 1)
    w.send("one exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: failed == [la.launch_id]), "the first reader's start failed"
    assert la.launch_id not in w.host.readers.outstanding, "no slot kept for a reader that never started"
    assert w.until(lambda: w.s.launch is None), "retried on a later pass: read and released"
    assert failed == [la.launch_id] and la.lifecycle == shimlaunch.Launch.RELEASED
    assert la.launch_id not in w.sup.ids() and w.host.readers.outstanding == {}


def test_rr2_r4_four_failed_starts_do_not_disable_reads_for_another_launch(world, monkeypatch, tmp_path):
    """R4: four reader starts fail in a row (as many as PROOF_READERS_MAX), for four other launches' reads. None of
    them keeps a slot, so another launch's proof is still read (a reader starts for it) and it is released."""
    w = world
    assert w.host.readers.cap == session_host.PROOF_READERS_MAX == 4
    failed = _failing_reader_starts(monkeypatch, 4)
    snap = shimchild.ProofSnapshot(str(tmp_path / "no-marker"), b"k" * 32, "boot", 0)
    for i in range(4):
        with pytest.raises(RuntimeError):
            w.host.readers.take(("other", 1, f"other-{i}"), snap)
    assert failed == [f"other-{i}" for i in range(4)] and w.host.readers.outstanding == {}, "no slot kept"
    w.send("one exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: w.s.launch is None), "another launch's proof still read, and it is released"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and len(failed) == 4


# ---------------------------------------------------------------- C3-2b-4b-1, Part 0


def _ended(w, sid=SID):
    with w.runner.lock:
        w.runner._emit([])
    return [e for x, e in w.runner.pending if x == sid and e["kind"] == "ended"]


def test_p2_a_journal_removal_that_raises_forever_is_bounded(sup, tmp_path, monkeypatch):
    """P2: the CLI exits mid-turn (code 3: its turn failed once by its settlement); the shim's proof is genuine, so the
    release is authorized and attempted, but the journal record's removal RAISES on every attempt. The proof deadline
    runs until a release is APPLIED, so the watchdog bounds it: ONE end, with PROOF_EXPIRED_UNREMOVED (the exit was
    proved, its record could not be removed), the turn's failure still the one from its settlement (not failed again),
    the checkout HELD, the record kept, and the sibling's due KILL in under a second in that same watchdog pass."""
    w = _proof_pending_world(sup, tmp_path, text="crash")
    attempts = []

    def remove(launch_id):
        attempts.append(launch_id)
        raise OSError(28, "injected: the record cannot be removed")
    monkeypatch.setattr(sup.journal, "remove", remove)
    try:
        assert wait_for(lambda: (w.step(), len(attempts) >= 2 and w.a.child.proof == "empty")[1]), \
            "proved, authorized, its removal failing again and again"
        ends = _turn_ends(w)
        assert len(ends) == 1 and not ends[0]["ok"] and "code 3" in ends[0]["detail"], ends
        first = w.a.sup_over_since
        assert wait_for(lambda: (w.step(), w.runner.clock() - first >= w.host.proof_deadline)[1], WAIT, 0.02)
        assert not w.a.ended, "not ended before the deadline"
        _kill_due_sibling_and_watch(w)
        ended = _ended(w)
        assert len(ended) == 1 and ended[0]["detail"] == SessionHost.PROOF_EXPIRED_UNREMOVED[:300], ended
        for _ in range(3):
            w.step()
        assert len(_ended(w)) == 1 and len(_turn_ends(w)) == 1, "one end; the turn failed once"
        assert w.host.groups.state(w.la.token) == HELD and w.la.launch_id in sup.ids(), "HELD, the record kept"
        assert w.la.lifecycle != shimlaunch.Launch.RELEASED and w.a.attempt is None
    finally:
        w.hold.write_text("")


def test_p2_a_hung_journal_sync_is_bounded_and_the_release_completes_later(sup, tmp_path, monkeypatch):
    """P2, apart from repeated errors: the release's journal removal HANGS (its sync), once the proof is taken. (C3-2b-4c,
    Q2) It hangs on a release WORKER, never on the loop: the loop's passes go on, fast, the launch staying attached and
    fenced, nothing respawned. The watchdog bounds it at the deadline: ended with PROOF_EXPIRED_UNREMOVED (the proof
    taken, its record not removed), HELD, the sibling's due KILL in under a second. When the sync returns, the release
    completes and is applied: the launch detached, the session still ENDED (one end), nothing respawned."""
    w = _proof_pending_world(sup, tmp_path, text="crash")
    gate, inside, real = threading.Event(), threading.Event(), sup.journal.remove

    def remove(launch_id):
        inside.set()
        assert gate.wait(WAIT * 3)
        return real(launch_id)
    monkeypatch.setattr(sup.journal, "remove", remove)
    try:
        assert wait_for(lambda: (w.step(), w.a.sup_settled and w.a.child.shim_status is not None)[1])
        assert wait_for(lambda: (w.step(), inside.is_set())[1]), "the release's removal hangs, on a worker"
        assert w.la.handle.proved and not w.la.removed, "the proof taken, the record not removed"
        slowest, first = 0.0, w.a.sup_over_since
        while w.runner.clock() - first < w.host.proof_deadline:
            t0 = time.monotonic()
            w.step()
            slowest = max(slowest, time.monotonic() - t0)
            assert w.a.launch is w.la and w.host.groups.blocked(w.a.cwd) and w.a.attempt is None, "fenced, kept"
            time.sleep(0.02)
        assert slowest < 1.0, ("the loop never waited for the sync", slowest)
        _kill_due_sibling_and_watch(w)
        ended = _ended(w)
        assert len(ended) == 1 and ended[0]["detail"] == SessionHost.PROOF_EXPIRED_UNREMOVED[:300], ended
        assert w.host.groups.state(w.la.token) == HELD
        gate.set()
        assert wait_for(lambda: (w.step(), w.a.launch is None)[1]), "the release completed and was applied"
        assert w.la.lifecycle == shimlaunch.Launch.RELEASED and w.la.launch_id not in sup.ids()
        assert w.a.ended and w.a.attempt is None and len(_ended(w)) == 1, "still ended, once; nothing respawned"
    finally:
        gate.set()
        w.hold.write_text("")


def test_p3a_an_expirys_ending_step_that_raises_strands_no_session_and_skips_no_other(sup, tmp_path, monkeypatch):
    """P3(a): two supervised sessions (A, B, each its own checkout), each with a turn held open, both shims killed
    and both proof reads hung; both deadlines pass. A's ending step RAISES once. In the same watchdog pass B is still
    expired and ended (A's raise skips no other); A is left expired, its turn failed once, not ended; the NEXT watchdog
    pass ends A with its expiry reason, once."""
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    reads = BlockedReads(monkeypatch)
    other = tmp_path / "b-checkout"
    other.mkdir()
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id in (SID, SIB)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1,
                       spawner=FakeSpawner(child=FakeSessionChild))
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    host.proof_deadline = 1.5
    hold_a, hold_b = tmp_path / "hold-a", tmp_path / "hold-b"
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.send(SID, f"hold {hold_a}", message_id="1")
    host.send(SIB, f"hold {hold_b}", message_id="1")
    a, b = host.sessions[SID], host.sessions[SIB]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def emitted(sid, kind):
        with runner.lock:
            runner._emit([])
        return [e for x, e in runner.pending if x == sid and e["kind"] == kind]
    real_end, raised = host._end_held, []

    def end_held(s, detail, now, out=None):
        if s is a and not raised:
            raised.append(1)
            raise RuntimeError("injected: the ending step raised")
        return real_end(s, detail, now, out)
    host._end_held = end_held
    try:
        assert wait_for(lambda: (step(), a.in_flight is not None and b.in_flight is not None
                                 and a.begun and b.begun)[1])
        la_a, la_b = a.launch, b.launch
        la_a.handle._kill_shim()
        la_b.handle._kill_shim()
        assert wait_for(lambda: la_a.handle._observe() is not None and la_b.handle._observe() is not None)
        assert wait_for(lambda: (step(), a.sup_over_since is not None and b.sup_over_since is not None)[1])
        last = max(a.sup_over_since, b.sup_over_since)
        assert wait_for(lambda: runner.clock() - last >= host.proof_deadline, WAIT, 0.02)
        runner.enforce_deadlines()
        assert raised and not a.ended and a.sup_expired == SessionHost.PROOF_EXPIRED, "A stranded once"
        assert b.ended and len(emitted(SIB, "ended")) == 1, "B expired and ended in the same pass"
        assert len(emitted(SID, "turn_ended")) == 1 and emitted(SID, "ended") == []
        runner.enforce_deadlines()
        ended = emitted(SID, "ended")
        assert a.ended and len(ended) == 1 and ended[0]["detail"] == SessionHost.PROOF_EXPIRED[:300], ended
        runner.enforce_deadlines()
        assert len(emitted(SID, "ended")) == 1 and len(emitted(SID, "turn_ended")) == 1, "once each"
        assert host.groups.state(la_a.token) == HELD and host.groups.state(la_b.token) == HELD
    finally:
        reads.gate.set()
        hold_a.write_text("")
        hold_b.write_text("")


def test_p3a_a_lost_session_whose_end_raised_is_ended_by_the_next_watchdog_pass(world):
    """P3(a), the other strand: a LOST launch (its shim killed: no marker) is applied and settled, but the step that
    ends the session (L3) RAISES once. The session is then held for good (no proof target) and not ended; the next
    watchdog pass, long before any proof deadline, ends it with LOST_ENDED, once."""
    w = world
    real_end, raised = w.host._end_held, []

    def end_held(s, detail, now, out=None):
        if not raised:
            raised.append(detail)
            raise RuntimeError("injected: the ending step raised")
        return real_end(s, detail, now, out)
    w.host._end_held = end_held
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    la.handle._kill_shim()
    assert w.until(lambda: w.host.held_for_good(w.s)), "LOST applied and settled"
    assert raised == [SessionHost.LOST_ENDED] and not w.s.ended, "its end raised: stranded"
    assert w.runner.clock() - w.s.sup_over_since < w.host.proof_deadline, "far from its deadline"
    w.runner.enforce_deadlines()
    with w.runner.lock:
        w.runner._emit([])
    ended = w.reported("ended")
    assert w.s.ended and len(ended) == 1 and ended[0]["detail"] == SessionHost.LOST_ENDED[:300], ended
    w.runner.enforce_deadlines()
    assert len(w.reported("ended")) == 1 and w.host.groups.state(la.token) == HELD


def test_p3b_the_expiry_never_waits_for_a_registry_held_across_an_ordinary_spawn(sup, tmp_path, monkeypatch):
    """P3(b): the deadline passes while an ORDINARY start holds the registry across its spawn (`Groups.start` runs the
    spawn under the registry lock; the spawn is made to block). The watchdog pass returns in under a second, with the
    sibling's due KILL sent: the expiry's promotion (`try_hold`) found the registry BUSY and changed nothing (not
    ended, nothing HELD). Once the spawn returns, the next watchdog pass expires the session: HELD, ended once."""
    reads = BlockedReads(monkeypatch)
    w = _proof_pending_world(sup, tmp_path)
    spawning, gate = threading.Event(), threading.Event()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def spawn():
        spawning.set()
        assert gate.wait(WAIT * 3)
    t = threading.Thread(target=lambda: w.host.groups.start(str(elsewhere), ("run", "spawn"), spawn), daemon=True)
    try:
        w.la.handle._kill_shim()
        assert wait_for(lambda: w.la.handle._observe() is not None)
        assert wait_for(lambda: (w.step(), w.a.sup_over_since is not None and reads.inside.is_set())[1])
        first = w.a.sup_over_since
        assert wait_for(lambda: w.runner.clock() - first >= w.host.proof_deadline, WAIT, 0.02)
        assert not w.a.ended and w.a.sup_expired is None
        holds, real_try = [], w.host.groups.try_hold
        w.host.groups.try_hold = lambda token: (lambda r: (holds.append(r), r)[1])(real_try(token))
        # (the sibling's stop is made BEFORE the spawn: main's `_stop` marks its group STOPPING through the registry)
        w.child.exits_on_terminate = False
        with w.runner.lock:
            w.host._stop(w.host.sessions[w.other], w.runner.clock())
        stopped = w.host.sessions[w.other].stopping_since
        t.start()
        assert spawning.wait(WAIT), "an ordinary spawn holds the registry"
        assert wait_for(lambda: w.runner.clock() - stopped >= w.host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        w.runner.enforce_deadlines()
        assert w.child.killed == 1 and time.monotonic() - began < 1.0, "the sibling's KILL, on time"
        assert holds == [node_groups.Groups.BUSY], holds
        assert not w.a.ended and w.a.sup_expired is None, "BUSY: nothing changed"
        gate.set()                          # (the spawn returns; `state` itself takes the registry, so only after it)
        t.join(WAIT)
        assert not t.is_alive()
        assert w.host.groups.state(w.la.token) == STOPPING, "nothing promoted while the registry was held"
        w.runner.enforce_deadlines()
        ended = _ended(w)
        assert w.a.ended and len(ended) == 1 and ended[0]["detail"] == SessionHost.PROOF_EXPIRED[:300], ended
        assert w.host.groups.state(w.la.token) == HELD
    finally:
        gate.set()
        reads.gate.set()
        w.hold.write_text("")


def test_p3d_a_proof_read_that_always_fails_backs_off(world, monkeypatch):
    """P3(d): the proof read RAISES every time. Readers are not started on every pass: after a failed read the next
    waits REFUSED_BACKOFF_SECONDS (1 s, then 2 s), so over about 2.5 s of continuous passes (at least ten) at most
    three reads start, and at least two (it is retried)."""
    w = world
    starts = []

    def read_proof(snapshot):
        starts.append(time.monotonic())
        raise RuntimeError("injected: the proof read fails")
    monkeypatch.setattr(shimchild, "read_proof", read_proof)
    w.send("one exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: bool(starts)), "the first read"
    passes, until = 0, time.monotonic() + 2.5
    while time.monotonic() < until:
        w.step()
        passes += 1
        time.sleep(0.02)
    assert passes >= 10 and 2 <= len(starts) <= 3, (passes, len(starts))     # (a read per pass would be >= 10)
    assert all(b - a >= session_host.REFUSED_BACKOFF_SECONDS[0] - 0.1 for a, b in zip(starts, starts[1:])), starts
    assert w.s.launch is la, "nothing released without a proof"


# ---------------------------------------------------------------- C3-2b-4b-1, Part 1: stops by command


def test_s1_the_command_capability_never_waits_contention_is_pending(world):
    """S1: the narrow capability (`ShimChild.commands`: TERM and KILL only) never waits for the command lock. While
    another thread holds it (as GO's write or the endpoint's close does), a command answers PENDING at once and
    writes nothing. Free, TERM is QUEUED (the CLI then stops through its supervisor). Once the shim is gone, a
    command answers CLOSED (the write's EPIPE, or the endpoint closed); nothing raises."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    cmds = la.handle.commands
    # ((switch follow-ups, F6: restated deliberately) one more slot, `_let_go`: a memory-only fact for what a CLOSED
    # answer is SAID as; it sends nothing and decides nothing)
    assert not hasattr(cmds, "pid") and not hasattr(cmds, "handle") and set(type(cmds).__slots__) == {"_send",
                                                                                                    "_let_go"}
    assert cmds.let_go() is False, "the channel open, no exit observed"
    held, release = threading.Event(), threading.Event()

    def hold():
        with la.handle._wlock:
            held.set()
            release.wait(WAIT)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    try:
        assert held.wait(WAIT)
        began = time.monotonic()
        assert cmds.term() == shimchild.PENDING and cmds.kill() == shimchild.PENDING
        assert time.monotonic() - began < 0.1, "never waited for the lock"
    finally:
        release.set()
        t.join(WAIT)
    assert la.handle.shim_poll() is None, "nothing was written: the CLI runs on"
    assert cmds.term() == shimchild.QUEUED
    assert wait_for(lambda: la.handle.shim_poll() is not None), "the CLI stopped through its supervisor"
    assert cmds.term() == shimchild.CLOSED and cmds.kill() == shimchild.CLOSED
    assert cmds.let_go() is True, "(F6) its supervisor's exit observed: the expected order"
    la.handle.close_commands()
    assert cmds.term() == shimchild.CLOSED


def test_s1_a_full_command_pipe_is_pending_and_never_waits(world):
    """S1: the shim is paused (SIGSTOP and SIGCONT to the node's own unreaped child, through its handle's test-only
    `_kill_shim`), so it reads no command; commands are written until the pipe is FULL. The next answers PENDING at
    once (no write waits), and so does every one after it until the shim reads again."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    cmds = la.handle.commands
    la.handle._kill_shim(signal.SIGSTOP)
    try:
        answers = []
        for _ in range(100000):
            began = time.monotonic()
            answers.append(cmds.term())
            assert time.monotonic() - began < 0.1, "a write waited"
            if answers[-1] != shimchild.QUEUED:
                break
        assert answers[-1] == shimchild.PENDING and len(answers) > 100, (answers[-1], len(answers))
        assert cmds.kill() == shimchild.PENDING
    finally:
        la.handle._kill_shim(signal.SIGCONT)
    assert wait_for(lambda: la.handle.shim_poll() is not None), "it read the TERMs once running again"


def test_s3_a_kill_queued_before_the_shim_reads_term_still_gets_the_full_grace(world, tmp_path):
    """S3: two clocks. The CLI ignores SIGTERM (it notes each one's wall-clock time). The shim is paused (SIGSTOP
    through its handle), the live turn is cancelled: the stop commits and TERM is QUEUED, which proves only that it
    was enqueued. The node's grace runs out on ITS clock and `kill_due` queues KILL (the node's part ends: `killed`).
    Only then is the shim let run (SIGCONT): it reads TERM and KILL together, attempts TERM first, and sends KILL no
    earlier than its OWN first TERM attempt + the full grace: measured from the CLI's noted TERM to the shim's
    observed exit. The cancelled turn is settled once, with the cancel's reason."""
    w = world
    hold, noted = tmp_path / "hold", tmp_path / "term-times"
    w.send(f"hold {hold} ignore-term {noted}")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.begun, tick=True), "its turn began"
        la.handle._kill_shim(signal.SIGSTOP)
        try:
            with w.runner.lock:
                w.runner._emit(w.host.cancel(SID, "1", "cancelled by the test"))
            assert w.s.stopping_since is not None and w.s.sup_cmd is None, "the stop committed; TERM queued"
            assert wait_for(lambda: w.runner.clock() - w.s.stopping_since >= w.host.kill_grace, WAIT, 0.02)
            with w.runner.lock:
                assert [sid for sid, _ in w.host.kill_due()] == [SID]
            assert w.s.killed and w.s.sup_cmd is None, "KILL queued before the shim read TERM"
            resumed = time.time()
        finally:
            la.handle._kill_shim(signal.SIGCONT)
        assert wait_for(lambda: la.handle._observe() is not None, WAIT, 0.005)
        exited = time.time()
        terms = [float(x) for x in noted.read_text().split()]
        assert terms and terms[0] >= resumed - 0.05, ("the shim's TERM came after it ran again", terms, resumed)
        assert exited - terms[0] >= w.host.kill_grace - 0.05, ("KILL before the full grace", exited - terms[0])
        assert w.until(lambda: w.s.launch is None), "released on its proof"
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and ends[0]["detail"] == "cancelled by the test", ends
    finally:
        hold.write_text("")


def test_s2_once_the_stop_commits_no_stdin_byte_reaches_the_cli(world):
    """S2: a turn is being written in pieces (4 MiB: part written, the rest staged). The session is closed: the stop
    commits (fenced, intent clock, the view's stdin cut off). From then on, across further passes, ZERO bytes reach
    the CLI's stdin through the view (the staged rest is never completed), until the launch is released."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    view = w.s.child
    written = []

    class Counting:                         # (every byte the view writes to the CLI's stdin, counted)
        def __init__(self, io):
            self.io = io

        def write(self, data):
            n = self.io.write(data)
            written.append(n)
            return n

        def __getattr__(self, name):
            return getattr(self.io, name)
    view._io = Counting(view._io)
    w.send("two " + "x" * (4 << 20))
    assert w.until(lambda: w.s.writing is not None and sum(written) > 0 and len(w.s.outbuf) > 0), "part written"
    with w.runner.lock:
        w.runner._emit(w.host.close(SID))
    assert w.s.stopping_since is not None and view.cut and w.host.groups.state(la.token) == STOPPING
    del written[:]
    assert view.write(b"anything\n") == 0, "the view writes nothing once cut"
    assert w.until(lambda: w.s.launch is None), "released on its proof"
    assert sum(written) == 0, f"bytes reached the CLI's stdin after the stop committed: {sum(written)}"


def test_s1_a_full_command_pipe_is_pending_retried_and_a_siblings_deadline_fires_on_time(sup, tmp_path):
    """S1: the supervised shim is paused and its command pipe filled (PENDING). The live turn's stop is asked (a
    cancel): it COMMITS (fenced, stdin cut off) but TERM is PENDING, so nothing about its delivery advances. The
    deadline watchdog's pass asks again (PENDING again, never waiting), and sends an ordinary sibling its due KILL
    in under a second meanwhile. The shim let run, a later retry QUEUES the command."""
    w = _proof_pending_world(sup, tmp_path)
    la = w.la
    cmds = la.handle.commands
    la.handle._kill_shim(signal.SIGSTOP)
    try:
        while cmds.term() == shimchild.QUEUED:      # (the pipe filled with TERMs the shim will read later)
            pass
        with w.runner.lock:
            w.runner._emit(w.host.cancel(SID, "1", "cancelled by the test"))
        assert w.a.stopping_since is not None and w.a.child.cut and w.a.sup_cmd == "TERM", "committed; TERM pending"
        _kill_due_sibling_and_watch(w)       # (asserts the sibling's KILL in under a second; the TERM asked again)
        assert w.a.sup_cmd in ("TERM", "KILL") and not w.a.killed, "still pending: nothing advanced"
    finally:
        la.handle._kill_shim(signal.SIGCONT)
    try:
        assert wait_for(lambda: (w.runner.enforce_deadlines(), w.a.sup_cmd is None)[1]), "a retry queued it"
        assert wait_for(lambda: la.handle.shim_poll() is not None), "the CLI stopped through its supervisor"
    finally:
        w.hold.write_text("")


def test_s1_closed_under_the_lock_raises_nothing_and_the_running_shim_ends_bounded_and_held(sup, tmp_path):
    """S1 and Sol's #3: the command channel answers CLOSED while the shim still RUNS (the capability stubbed to answer
    CLOSED; the real shim is untouched). The stop commits and the CLOSED answer raises nothing under the lock: no
    command is owed any more, and the proof deadline runs from that moment, so the outcome is bounded and visible:
    at the deadline the session is ended with its checkout HELD (the cancelled turn failed once, not again)."""
    w = _proof_pending_world(sup, tmp_path)
    try:
        w.a.sup_commands = shimchild.ShimCommands(lambda word: shimchild.CLOSED)
        with w.runner.lock:
            w.runner._emit(w.host.cancel(SID, "1", "cancelled by the test"))
        assert w.a.stopping_since is not None and w.a.sup_cmd is None and w.a.sup_over_since is not None
        assert w.la.handle.shim_poll() is None, "the shim still runs"
        first = w.a.sup_over_since
        assert wait_for(lambda: (w.step(), w.runner.clock() - first >= w.host.proof_deadline)[1], WAIT, 0.02)
        _kill_due_sibling_and_watch(w)
        ended = _ended(w)
        assert w.a.ended and len(ended) == 1, ended
        assert w.host.groups.state(w.la.token) == HELD and len(_turn_ends(w)) == 1, "HELD; the turn failed once"
        assert _turn_ends(w)[0]["detail"] == "cancelled by the test"
    finally:
        w.hold.write_text("")
        w.la.handle.close_commands()        # (the test's cleanup: the shim stops its CLI on EOF)


class Pair:
    """(C3-2b-4b-1) One host, two sessions running the SAME stand-in CLI: SID supervised (a real shim), SIB ordinary
    (the default spawner: the test's own child, in its own checkout). A route is made on both, so its outcome and
    reason can be compared: any difference is the host's, never the CLI's."""

    def __init__(self, sup, tmp: Path, codex: bool = False, store_files=()):
        other = tmp / "ordinary-checkout"
        other.mkdir()
        sup.supervision.select = lambda s: s.session_id == SID
        if codex:
            # (C3-2b-4b-2, P1) both sessions on the Codex stand-in (a handshake: `waits_for_ready`); its control
            # files (`store`) are shared, so a route's trigger reaches both alike
            import test_providers_codex as cx
            from agent_comms.dispatch import DispatchConfig
            from test_session_host import install_codex_stand_in
            exe = install_codex_stand_in(tmp / "bin")
            self.store = tmp / "bin" / "stand-in-codex"
            self.store.mkdir(parents=True, exist_ok=True)
            for name in store_files:
                (self.store / name).write_text("")
            work = tmp / "checkout"
            work.mkdir(exist_ok=True)
            self.config = DispatchConfig.from_dict({
                "runners": {"codex-cli": [str(exe), "exec", "--cd", "{project}", "--sandbox", "read-only", "-c",
                                          cx.APPROVE, "{prompt}"]},
                "worktrees": {PROJECT: str(work)}, "kill_grace_seconds": 1, "sessions": {"codex": True}})
            agent, runtime = "codex", "codex-cli"
        else:
            self.store = None
            self.config = host_config(tmp, install_stand_in(tmp / "bin"))
            agent, runtime = "claude", "claude-code"
        self.host = SessionHost(self.config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
        self.runner = SessionRunner(None, self.config, sup.log_dir, host=self.host)
        self.host.open(SID, agent=agent, runtime=runtime, project=PROJECT)
        self.host.open(SIB, agent=agent, runtime=runtime, project=PROJECT, cwd=str(other))
        self.n = {SID: 0, SIB: 0}

    def send(self, text: str) -> str:
        for sid in (SID, SIB):
            self.n[sid] += 1
            self.host.send(sid, text, message_id=str(self.n[sid]))
        return str(self.n[SID])

    def step(self):
        with self.runner.lock:
            self.runner._emit(self.host.tick())
        self.runner._launch_phase()

    def until(self, cond, timeout=WAIT) -> bool:
        return wait_for(lambda: (self.step(), cond())[1], timeout)

    def both(self, route) -> None:
        with self.runner.lock:
            for sid in (SID, SIB):
                self.runner._emit(route(sid) or [])

    def outcome(self, sid: str) -> tuple:
        """What the hub would see of the session: its turn ends (message, ok, detail) and its end (detail)."""
        ends = [(e["message"], e["ok"], e["detail"]) for x, e in self.runner.pending
                if x == sid and e["kind"] == "turn_ended"]
        ended = [e["detail"] for x, e in self.runner.pending if x == sid and e["kind"] == "ended"]
        return ends, ended

    def gone(self, sid: str) -> bool:
        s = self.host.sessions.get(sid)
        return s is None or s.child is None


ROUTES = ["close", "cancel", "turn-timeout", "park", "withdrawn-turn", "host-error", "broken-pipe"]


@pytest.mark.parametrize("route", ROUTES)
def test_each_built_route_gives_a_supervised_session_the_ordinary_outcome_and_reason(sup, tmp_path, monkeypatch,
                                                                                    route):
    """S5, per route: the same route made on a supervised and an ordinary session, both running the same stand-in CLI.
    Each turn's outcome and reason, and the session's end, are the SAME; the supervised process is stopped by command
    and released on its proof (its turn settled exactly once), the ordinary one as on main."""
    p = Pair(sup, tmp_path)
    hold = tmp_path / "hold"
    try:
        if route == "park":
            p.send("one")
            assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB))), "both turns ended"
            la = p.host.sessions[SID].launch
            p.both(lambda sid: (p.host.park(sid), None)[1])
        elif route == "broken-pipe":
            p.send("one")
            assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB))), "both turns ended"
            la = p.host.sessions[SID].launch

            def broken(data):
                raise BrokenPipeError(32, "injected: the process no longer reads")
            for sid in (SID, SIB):
                p.host.sessions[sid].child.write = broken
            p.send("two")
        elif route == "withdrawn-turn":
            p.send("one")
            assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB)))
            la = p.host.sessions[SID].launch
            p.send("two " + "x" * (4 << 20))
            assert p.until(lambda: all(p.host.sessions[s].writing is not None and len(p.host.sessions[s].outbuf) > 0
                                       for s in (SID, SIB))), "both part written"
            p.host.turn_gate = lambda s: False
        else:
            p.send(f"hold {hold}")
            assert p.until(lambda: all(p.host.sessions[s].begun for s in (SID, SIB))), "both turns began"
            la = p.host.sessions[SID].launch
            if route == "close":
                p.both(lambda sid: p.host.close(sid))
            elif route == "cancel":
                p.both(lambda sid: p.host.cancel(sid, "1", "cancelled by the test"))
            elif route == "turn-timeout":
                p.host.timeout_minutes = 0.0005
            elif route == "host-error":
                real, hit = p.host._decide, set()

                def decide(s, now, out):
                    if s.session_id not in hit:
                        hit.add(s.session_id)
                        raise RuntimeError("injected: a host error in its pass")
                    return real(s, now, out)
                p.host._decide = decide
        assert p.until(lambda: p.gone(SID) and p.gone(SIB)), "both processes stopped and let go"
        for _ in range(3):
            p.step()
        assert la.lifecycle == shimlaunch.Launch.RELEASED, "the supervised launch released on its proof"
        sup_out, ord_out = p.outcome(SID), p.outcome(SIB)
        assert sup_out == ord_out, (route, sup_out, ord_out)
        assert sup_out[0], "a turn was settled (nothing compared otherwise)"
        assert len({m for m, _, _ in sup_out[0]}) == len(sup_out[0]), "each turn settled once"
    finally:
        hold.write_text("")
        p.host.turn_gate = None


MORE_ROUTES = ["handshake-limit", "refused-handshake", "own-turn-wait", "binding-stop", "binding-restart",
               "no-progress-first", "no-progress-second"]


@pytest.mark.parametrize("route", MORE_ROUTES)
def test_each_handshake_and_binding_route_gives_a_supervised_session_the_ordinary_outcome(sup, tmp_path, route):
    """(C3-2b-4b-2, P1) The 4b-1 routes the comparison above lacked, made the same way: one host, the same stand-in CLI
    for a supervised and an ordinary session (Codex for the handshake and own-turn routes, Claude for the binding
    ones). Once every launch has reached its terminal state, each turn's outcome and reason, and the session's end,
    are the SAME; the supervised launch is released on its proof. A binding restart's waiting message survives and
    runs on the next process, which carries the session's NEW binding."""
    codex = route in ("handshake-limit", "refused-handshake", "own-turn-wait")
    files = {"handshake-limit": ["hold-thread-start"], "refused-handshake": ["refuse-thread-start"]}.get(route, [])
    p = Pair(sup, tmp_path, codex=codex, store_files=files)
    try:
        la = None
        if route in ("handshake-limit", "refused-handshake"):
            p.host.handshake_seconds = 0.5
            p.send("one")
            assert p.until(lambda: p.host.sessions[SID].launch is not None), "started, supervised"
            la = p.host.sessions[SID].launch
        elif route == "own-turn-wait":
            p.send("one autonomous-turn")
            assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB))), "both first turns ended"
            la = p.host.sessions[SID].launch
            p.host.timeout_minutes = 0.005        # (0.3 s: the next message waits past it behind Codex's own turn)
            p.send("two")
        elif route == "binding-stop":
            p.send("one")
            assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB))), "both first turns ended"
            la = p.host.sessions[SID].launch
            p.send("two " + "x" * (4 << 20))
            assert p.until(lambda: all(p.host.sessions[s].writing is not None and len(p.host.sessions[s].outbuf) > 0
                                       for s in (SID, SIB))), "both part written"
            for sid in (SID, SIB):
                p.host.sessions[sid].bind = "3" * 64
        elif route.startswith("no-progress"):
            # The budget's accounting is main's (counted time of a verified incarnation; pinned with fake processes
            # and a fake clock by tests/test_claude_correlation.py): here it is CONSTRUCTED, spent on the message at
            # the head of each idle session's inbox, and the route itself (`_spent`, as `_decide` calls it) is made
            # on both: its first expiry stops the process (the message waits for the next one), its second fails it
            p.send("one")
            assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB))), "both first turns ended"
            la = p.host.sessions[SID].launch
            p.send("two")
            with p.runner.lock:
                for sid in (SID, SIB):
                    s = p.host.sessions[sid]
                    msg = s.inbox[0]
                    msg.counted, msg.recovered = p.host.timeout_minutes * 60, route == "no-progress-second"
                    assert p.host._spent(s, msg, p.host.clock(), p.host._outbox) is True
                p.runner._emit([])
        else:   # binding-restart
            p.send("one")
            assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB))), "both first turns ended"
            la = p.host.sessions[SID].launch
            for sid in (SID, SIB):
                p.host.sessions[sid].bind = "3" * 64
            p.send("two")
        if route in ("binding-restart", "no-progress-first"):
            assert p.until(lambda: all(len(p.outcome(s)[0]) == 2 for s in (SID, SIB))), "m2 ran on the next process"
            assert all(not p.host.sessions[s].unbound for s in (SID, SIB)), "under the session's new binding"
            assert p.host.sessions[SID].launch is not la, "a new supervised launch"
        else:
            assert p.until(lambda: p.gone(SID) and p.gone(SIB)), "both processes stopped and let go"
        for _ in range(3):
            p.step()
        assert la.lifecycle == shimlaunch.Launch.RELEASED, "the supervised launch released on its proof"
        sup_out, ord_out = p.outcome(SID), p.outcome(SIB)
        assert sup_out == ord_out, (route, sup_out, ord_out)
        assert sup_out[0], "a turn was settled (nothing compared otherwise)"
        assert len({m for m, _, _ in sup_out[0]}) == len(sup_out[0]), "each turn settled once"
        last = sup_out[0][-1]
        expected = {"handshake-limit": lambda d: "not ready after" in d, "refused-handshake": lambda d: "thread" in d,
                    "own-turn-wait": lambda d: "busy with a turn of its own" in d,
                    "binding-stop": lambda d: d == session_host.BINDING_CHANGED[:300],
                    "no-progress-second": lambda d: d == SessionHost.HELD.format(m=p.host.timeout_minutes)[:300]}
        if route in ("binding-restart", "no-progress-first"):
            assert last[1] is True, ("m2 ran", sup_out)
        else:
            assert last[1] is False and expected[route](last[2]), ("the route's own reason", route, sup_out)
    finally:
        if p.store is not None:
            for name in files:
                (p.store / name).unlink(missing_ok=True)


def test_s1_command_lock_contention_during_a_close_is_pending_then_delivered(world):
    """S1 (Sol's #5): the command lock is held (as GO's write or the endpoint's close holds it) when the session is
    closed. The stop COMMITS (fenced, intent clock, stdin cut off) and its TERM answers PENDING at once: nothing
    waits, nothing about delivery advances. Once the lock is let go, the next pass delivers it (QUEUED), the CLI
    stops through its supervisor, and the launch is released on its proof; the session ends once."""
    w = world
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    held, release = threading.Event(), threading.Event()

    def hold():
        with la.handle._wlock:
            held.set()
            release.wait(WAIT)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    try:
        assert held.wait(WAIT)
        began = time.monotonic()
        with w.runner.lock:
            w.runner._emit(w.host.close(SID))
        assert time.monotonic() - began < 1.0, "the close never waited for the command lock"
        assert w.s.ended and w.s.stopping_since is not None and w.s.child.cut and w.s.sup_cmd == "TERM"
        assert w.host.groups.state(la.token) == STOPPING
    finally:
        release.set()
        t.join(WAIT)
    assert w.until(lambda: w.s.sup_cmd is None), "delivered by a later pass"
    assert w.until(lambda: w.s.launch is None), "stopped and released on its proof"
    assert len(w.reported("ended")) == 1


def test_s2_the_watchdogs_self_stop_never_waits_for_a_registry_held_by_a_spawn_while_the_loop_is_blocked(
        world, tmp_path):
    """S1/S2 and Sol's #2: the loop thread is BLOCKED (in its proof phase, holding no lock) and the node goes past its
    self-stop deadline while an ORDINARY start holds the registry across its spawn. The deadline watchdog's pass
    returns within the lock slack: the supervised stop TRIED the registry, found it BUSY and committed NOTHING (the
    turn not failed, no intent clock, no command) but cut its stdin off at once. Once the spawn returns, the
    watchdog's next pass commits it: the turn failed with the self-stop's reason, TERM queued; the CLI stops
    through its supervisor, all while the loop is still blocked."""
    from agent_comms.node_sessions import LOCK_SLACK_SECONDS
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    assert w.until(lambda: w.s.begun), "its turn runs"
    spawning, spawn_gate, loop_in, loop_gate = (threading.Event() for _ in range(4))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def spawn():
        spawning.set()
        assert spawn_gate.wait(WAIT * 3)
    real_prove = w.host.prove

    def prove(targets):
        loop_in.set()
        assert loop_gate.wait(WAIT * 3)
        return real_prove(targets)
    w.host.prove = prove
    loop = threading.Thread(target=w.runner._launch_phase, daemon=True)
    spawner = threading.Thread(target=lambda: w.host.groups.start(str(elsewhere), ("run", "spawn"), spawn),
                               daemon=True)
    real_silent = w.runner._silent
    try:
        loop.start()
        assert loop_in.wait(WAIT), "the loop thread is blocked, off the runner lock"
        spawner.start()
        assert spawning.wait(WAIT), "an ordinary spawn holds the registry"
        w.runner._silent = lambda now=None: True
        began = time.monotonic()
        w.runner.enforce_deadlines()
        assert time.monotonic() - began < LOCK_SLACK_SECONDS, "the watchdog never waited for the registry"
        assert w.s.in_flight is not None and w.s.stopping_since is None and w.s.sup_cmd is None, "nothing committed"
        assert w.s.child.cut, "but its stdin is cut off at once"
        spawn_gate.set()
        spawner.join(WAIT)
        w.runner.enforce_deadlines()
        assert w.s.in_flight is None and w.s.stopping_since is not None and w.s.sup_cmd is None, "committed"
        failed = [e for e in w.runner.watched if e.session_id == SID and e.kind == "turn_ended"]
        assert len(failed) == 1 and failed[0].detail == w.runner._self_stop_detail()[:300], failed
        assert wait_for(lambda: la.handle.shim_poll() is not None), "stopped through its supervisor"
        assert loop.is_alive(), "all while the loop was blocked"
    finally:
        w.runner._silent = real_silent
        spawn_gate.set()
        loop_gate.set()
        loop.join(WAIT)
        hold.write_text("")


def test_s5_a_stop_racing_the_clis_own_exit_settles_the_turn_once(world):
    """S5: the CLI exits mid-turn by itself (code 3) and, before the proof phase has applied that exit, the live turn
    is cancelled: the stop commits and TERM goes to a shim on its way out (QUEUED or CLOSED: either proves nothing).
    The exit is then applied: the committed stop is the stop mark, so the turn is settled ONCE, with the cancel's
    reason (never also as an exit), as main's reap does for a stopped process; the launch is released on proof."""
    w = world
    w.send("crash")
    la = attached(w)

    def tick_only():
        with w.runner.lock:
            w.runner._emit(w.host.tick())
    assert wait_for(lambda: (tick_only(), w.s.in_flight is not None)[1]), "the turn written (no proof phase yet)"
    assert wait_for(lambda: la.handle._pump() and la.handle._observe() is not None), "its CLI and shim are gone"
    assert w.s.sup_seen is None, "its exit not applied yet"
    with w.runner.lock:
        w.runner._emit(w.host.cancel(SID, "1", "cancelled by the test"))
    assert w.s.stopping_since is not None
    assert w.until(lambda: w.s.launch is None), "applied, settled and released"
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and ends[0]["detail"] == "cancelled by the test", ends


def test_s5_a_stop_during_proof_pending_settles_nothing_twice_and_sends_nothing(world, monkeypatch):
    """S5: the CLI exits mid-turn (its exit applied and its turn settled: "exited (code 3)"), and its proof read
    hangs: proof-pending. The session is closed then: the CLI is over, so its stop sends NO command and commits no
    clock; the session ends; its turn is not settled again. When the proof comes, the launch is released."""
    reads = BlockedReads(monkeypatch)
    w = world
    w.send("crash")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.sup_settled and reads.inside.is_set()), "settled; its proof read hangs"
        sent = []
        w.s.sup_commands = shimchild.ShimCommands(lambda word: (sent.append(word), shimchild.QUEUED)[1])
        # (C3-2b-4c, Q1) the CLI's exit may have been applied a moment before its shim's own end was observed: then the
        # cleanup stop was asked already (a TERM to a shim on its way out); the CLOSE adds nothing either way
        before = w.s.stopping_since
        with w.runner.lock:
            w.runner._emit(w.host.close(SID))
        assert w.s.ended and w.s.stopping_since == before and sent == [], "the close: no command, no clock"
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and "code 3" in ends[0]["detail"], ends
        reads.gate.set()
        assert w.until(lambda: w.s.launch is None), "released on its proof"
        assert len(w.reported("turn_ended", 1)) == 1 and sent == []
    finally:
        reads.gate.set()


def test_s5_a_native_end_competing_with_a_pending_stop_publishes_one_outcome_as_an_ordinary_session(sup, tmp_path):
    """S5 (Sol's #5): both CLIs ignore TERM. The live turn of each is cancelled; the supervised stop's TERM is held
    PENDING (its command lock taken). Each CLI then completes its turn natively, its result in the pipe while its stop
    is pending: a stopping process's late turn events are dropped (main's `_take_lines`), for both. Exactly ONE
    outcome is published for each turn, the cancel's, the same for both; both are KILLed after the grace (the
    supervised one by command) and let go."""
    p = Pair(sup, tmp_path)
    hold, noted = tmp_path / "hold", tmp_path / "noted"
    held, release = threading.Event(), threading.Event()
    t = None
    try:
        p.send(f"hold {hold} ignore-term {noted}")
        assert p.until(lambda: all(p.host.sessions[s].begun for s in (SID, SIB))), "both turns began"
        la = p.host.sessions[SID].launch

        def lock():
            with la.handle._wlock:
                held.set()
                release.wait(WAIT)
        t = threading.Thread(target=lock, daemon=True)
        t.start()
        assert held.wait(WAIT)
        p.both(lambda sid: p.host.cancel(sid, "1", "cancelled by the test"))
        assert p.host.sessions[SID].sup_cmd == "TERM", "the supervised TERM pending"
        hold.write_text("")                 # (both complete their turns natively, after their cancel)
        for _ in range(10):
            p.step()
            time.sleep(0.05)
        release.set()
        t.join(WAIT)
        assert p.until(lambda: p.gone(SID) and p.gone(SIB)), "both KILLed after the grace and let go"
        assert la.lifecycle == shimlaunch.Launch.RELEASED
        sup_out, ord_out = p.outcome(SID), p.outcome(SIB)
        assert sup_out == ord_out == ([(1, False, "cancelled by the test")], []), (sup_out, ord_out)
    finally:
        release.set()
        hold.write_text("")
        if t is not None:
            t.join(WAIT)


def test_s5_a_handshake_limit_stop_fails_only_its_starting_message(sup, tmp_path):
    """S5, the double settlement Sol blocks on: a supervised Codex session held in its handshake (never ready), m1 its
    starting message and m2 queued. The handshake limit fails m1 ONCE (main's `_fail_start`) and stops the CLI by
    command. When its exit is applied, the committed stop is the stop mark: m2 is NOT failed as a handshake's ("exited
    before it was ready"), as main's reap takes no `_went_by_itself` for a stopped process. m2 stays queued; once the
    handshake is let through, the next process runs it."""
    host, runner, store = _codex_host(sup, tmp_path, ["hold-thread-start"])
    host.handshake_seconds = 0.5
    host.send(SID, "one", message_id="1")
    host.send(SID, "two", message_id="2")
    s = host.sessions[SID]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def ends(n=None):
        return [e for sid, e in runner.pending if sid == SID and e["kind"] == "turn_ended"
                and (n is None or e.get("message") == n)]
    try:
        assert wait_for(lambda: (step(), s.launch is not None)[1]), "started, supervised"
        la = s.launch
        assert wait_for(lambda: (step(), la.lifecycle == shimlaunch.Launch.RELEASED)[1]), \
            "the handshake limit stopped it by command; released on its proof"
        assert len(ends(1)) == 1 and not ends(1)[0]["ok"] and "ready" in ends(1)[0]["detail"], ends()
        assert ends(2) == [] and [m.id for m in s.inbox] == ["2"], ("m2 not failed: it waits", ends())
    finally:
        (store / "hold-thread-start").unlink()
    assert wait_for(lambda: (step(), ends(2) != [])[1]), "the next process runs m2"
    assert len(ends(1)) == 1 and len(ends(2)) == 1 and ends(2)[0]["ok"], ends()


# ---------------------------------------------------------------- C3-2b-4b-1, review (Sol on 8e20c35)


def test_rv1_a_descendant_that_ignores_term_after_the_leader_exits_still_gets_its_kill(world, tmp_path):
    """Review, finding 1: the turn starts a member of the CLI's group that IGNORES SIGTERM. The live turn is
    cancelled: TERM ends the CLI (its leader exit observed and applied: the view is `over`), but the member lives on, so
    the shim keeps running. Escalation is gated on the SHIM's terminal status, not the leader's exit: once the grace
    after the stop intent is over, KILL is queued, the shim kills the group, and the launch is released on proof. The
    turn is settled once, with the cancel's reason."""
    w = world
    hold, gone = tmp_path / "hold", tmp_path / "member-go"
    w.send(f"hold {hold} stubborn-member {gone}")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs, the stubborn member started"
        with w.runner.lock:
            w.runner._emit(w.host.cancel(SID, "1", "cancelled by the test"))
        assert w.until(lambda: w.s.child is None or w.s.child.leader_code is not None), "the CLI (the leader) exited"
        assert la.handle.shim_poll() is None, "the shim runs on: the member ignored TERM"
        assert w.until(lambda: w.s.killed), "KILL queued after the grace, the leader's exit notwithstanding"
        assert w.until(lambda: w.s.launch is None), "the group killed, the launch released on its proof"
        assert la.lifecycle == shimlaunch.Launch.RELEASED and not gone.exists()
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and ends[0]["detail"] == "cancelled by the test", ends
    finally:
        hold.write_text("")
        gone.write_text("")


def test_rv4_a_close_then_a_closed_channel_with_the_shim_running_is_promoted_held_at_the_deadline(sup, tmp_path):
    """Review, finding 4: the session is CLOSED (ended first, then its stop asked) and its command channel answers
    CLOSED while the shim still runs (the capability stubbed; the real shim untouched). The proof deadline runs from
    the CLOSED answer and keeps tracking the attached launch of the ENDED session: at the deadline its reservation is
    promoted to HELD, and no second `ended` is published (the session ended once, with the close's reason)."""
    w = _proof_pending_world(sup, tmp_path)
    try:
        w.a.sup_commands = shimchild.ShimCommands(lambda word: shimchild.CLOSED)
        with w.runner.lock:
            w.runner._emit(w.host.close(SID))
        assert w.a.ended and w.a.sup_over_since is not None and w.la.handle.shim_poll() is None
        first = w.a.sup_over_since
        assert wait_for(lambda: (w.step(), w.runner.clock() - first >= w.host.proof_deadline)[1], WAIT, 0.02)
        assert w.host.groups.state(w.la.token) == STOPPING, "not yet held"
        _kill_due_sibling_and_watch(w)
        assert w.host.groups.state(w.la.token) == HELD, "promoted to HELD at the deadline"
        assert w.a.sup_expired is not None and w.a.launch is w.la
        ended = _ended(w)
        assert len(ended) == 1 and ended[0]["detail"] == "closed", ("one end, the close's", ended)
        assert len(_turn_ends(w)) == 1 and _turn_ends(w)[0]["detail"] == "session ended: closed"
    finally:
        w.hold.write_text("")
        w.la.handle.close_commands()


def test_rv2_a_loop_stop_never_waits_for_a_registry_held_by_a_spawn_and_the_sibling_is_killed_on_time(
        sup, tmp_path, monkeypatch):
    """Review, finding 2 (the loop first): an ORDINARY start holds the registry across its spawn, and the LOOP cancels
    the supervised session's live turn under the runner lock. The supervised stop only TRIES the registry: BUSY, so
    nothing is committed (no intent clock, no command), its stdin is cut off, the stop request is kept, and the
    runner lock is let go at once. The deadline watchdog meanwhile sends an ordinary sibling its due KILL in under a
    second. Once the spawn returns, the watchdog's next pass commits the kept stop: TERM queued, the CLI stopped, the
    launch released; the turn settled once, with the cancel's reason."""
    reads = BlockedReads(monkeypatch)
    w = _proof_pending_world(sup, tmp_path)
    spawning, gate = threading.Event(), threading.Event()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def spawn():
        spawning.set()
        assert gate.wait(WAIT * 3)
    spawner = threading.Thread(target=lambda: w.host.groups.start(str(elsewhere), ("run", "spawn"), spawn),
                               daemon=True)
    try:
        w.child.exits_on_terminate = False
        with w.runner.lock:                 # (the sibling's stop first: main's `_stop` waits for the registry)
            w.host._stop(w.host.sessions[w.other], w.runner.clock())
        stopped = w.host.sessions[w.other].stopping_since
        spawner.start()
        assert spawning.wait(WAIT), "an ordinary spawn holds the registry"
        done = threading.Event()

        def loop_cancel():
            with w.runner.lock:
                w.runner._emit(w.host.cancel(SID, "1", "cancelled by the test"))
            done.set()
        loop = threading.Thread(target=loop_cancel, daemon=True)
        loop.start()
        assert done.wait(1.0), "the loop's stop never waited for the registry"
        assert w.a.stopping_since is None and w.a.sup_cmd is None and w.a.child.cut, "BUSY: nothing committed"
        # (Review 2, finding 1) nothing settled before the fence: no turn outcome published while the registry is held
        assert w.a.in_flight is not None and _turn_ends(w) == [], ("no outcome while the registry is held",
                                                                   _turn_ends(w))
        # (the registry's state is not read here: reading it takes the registry, held by the spawn)
        assert wait_for(lambda: w.runner.clock() - stopped >= w.host.kill_grace, WAIT, 0.02)
        began = time.monotonic()
        w.runner.enforce_deadlines()
        assert w.child.killed == 1 and time.monotonic() - began < 1.0, "the sibling's KILL on time"
        assert _turn_ends(w) == [], "still none, the registry still held"
        gate.set()
        spawner.join(WAIT)
        w.runner.enforce_deadlines()
        assert w.a.stopping_since is not None and w.a.sup_cmd is None, "the kept stop committed, TERM queued"
        assert wait_for(lambda: w.la.handle.shim_poll() is not None), "stopped through its supervisor"
        reads.gate.set()
        assert wait_for(lambda: (w.step(), w.a.launch is None)[1]), "released on its proof"
        assert len(_turn_ends(w)) == 1 and _turn_ends(w)[0]["detail"] == "cancelled by the test"
    finally:
        gate.set()
        reads.gate.set()
        w.hold.write_text("")


def test_rv5_a_close_with_the_registry_held_publishes_nothing_until_the_kept_stop_is_fenced(world, tmp_path):
    """Review 2, finding 1, a session's END: the loop closes a busy supervised session while an ORDINARY spawn holds the
    registry. Nothing is decided or published (not ended, no `ended`, its turn unsettled, the checkout LIVE); the end
    is kept with the stop. Once the spawn returns, the watchdog's next pass commits the kept stop and makes the end:
    one `ended` (the close's reason), the turn failed once with it; the CLI stopped and released on its proof."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    assert w.until(lambda: w.s.begun), "its turn runs"
    spawning, gate = threading.Event(), threading.Event()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def spawn():
        spawning.set()
        assert gate.wait(WAIT * 3)
    spawner = threading.Thread(target=lambda: w.host.groups.start(str(elsewhere), ("run", "spawn"), spawn),
                               daemon=True)
    try:
        spawner.start()
        assert spawning.wait(WAIT)
        done = threading.Event()

        def loop_close():
            with w.runner.lock:
                w.runner._emit(w.host.close(SID))
            done.set()
        threading.Thread(target=loop_close, daemon=True).start()
        assert done.wait(1.0), "the close never waited for the registry"
        assert not w.s.ended and w.s.in_flight is not None and w.s.stopping_since is None and w.s.child.cut
        assert w.reported("ended") == [] and w.reported("turn_ended") == [], "nothing published"
        gate.set()                          # (the registry's state is read only once the spawn lets it go)
        spawner.join(WAIT)
        w.runner.enforce_deadlines()
        with w.runner.lock:
            w.runner._emit([])
        assert w.s.ended and w.s.stopping_since is not None, "the kept stop committed, then the end made"
        ended, ends = w.reported("ended"), w.reported("turn_ended", 1)
        assert len(ended) == 1 and ended[0]["detail"] == "closed", ended
        assert len(ends) == 1 and ends[0]["detail"] == "session ended: closed", ends
        assert w.until(lambda: w.s.launch is None), "stopped and released on its proof"
        assert len(w.reported("ended")) == 1 and len(w.reported("turn_ended", 1)) == 1
    finally:
        gate.set()
        hold.write_text("")


def test_rv6_a_handshake_broken_pipe_then_a_loss_answers_the_next_message_only_by_the_end(sup, tmp_path):
    """Review 2, finding 2: a supervised Codex session in its handshake (never ready), m1 its starting message and m2
    queued. Its stdin write fails (a broken pipe): the stop is committed and the failure deferred to the settlement,
    with that route's reason; its TERM is held PENDING (the command lock taken), and the shim is killed (LOST). The
    settlement fails m1 ONCE with the broken pipe's reason, and the loss takes NO handshake branch for m2: m2 is
    answered only by the session's terminal outcome (the `ended` of a LOST session, L3)."""
    host, runner, store = _codex_host(sup, tmp_path, ["hold-thread-start"])
    host.send(SID, "one", message_id="1")
    host.send(SID, "two", message_id="2")
    s = host.sessions[SID]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def ends(n=None):
        return [e for sid, e in runner.pending if sid == SID and e["kind"] == "turn_ended"
                and (n is None or e.get("message") == n)]
    held, release = threading.Event(), threading.Event()
    t = None
    try:
        assert wait_for(lambda: (step(), s.launch is not None)[1]), "started, supervised"
        la = s.launch

        def broken(data):
            raise BrokenPipeError(32, "injected: the process no longer reads")
        s.child.write = broken

        def lock():
            with la.handle._wlock:
                held.set()
                release.wait(WAIT)
        t = threading.Thread(target=lock, daemon=True)
        t.start()
        assert held.wait(WAIT)
        with runner.lock:
            runner._emit(host.tick())       # (its handshake write fails: the stop committed, TERM pending)
        assert s.stopping_since is not None and s.sup_stop_reason is not None and s.sup_cmd == "TERM"
        assert not s.ready and [m.id for m in s.inbox] == ["1", "2"]
        la.handle._kill_shim()
        assert wait_for(lambda: la.handle._observe() is not None), "the shim is gone: LOST"
        release.set()
        t.join(WAIT)
        assert wait_for(lambda: (step(), s.ended)[1]), "LOST: ended"
        for _ in range(3):
            step()
        assert len(ends(1)) == 1 and ends(1)[0]["detail"] == s.sup_stop_reason or \
            ends(1)[0]["detail"].startswith("could not write to the process"), ends()
        assert ends(2) == [], ("m2 is never failed by a handshake branch", ends())
        ended = [e for sid, e in runner.pending if sid == SID and e["kind"] == "ended"]
        assert len(ended) == 1 and ended[0]["detail"] == SessionHost.LOST_ENDED[:300], ended
        assert host.groups.state(la.token) == HELD
    finally:
        release.set()
        if t is not None:
            t.join(WAIT)
        (store / "hold-thread-start").unlink()


def test_rv9_a_native_result_during_a_busy_stop_stages_no_new_turn_and_its_reason_fails_nothing_else(world, tmp_path):
    """Review 3, finding 1: m1 runs and m2 is queued; the watchdog's self-stop meets a registry held by an ordinary
    spawn (BUSY: its stop kept with the self-stop's reason, bound to m1). m1's native result then arrives and is READ:
    m1 settles natively. While the stop is still pending, m2 is never staged (`writing` stays empty, nothing written).
    Once the kept stop commits and the CLI is released, the self-stop's reason fails NOTHING (m1 ended natively; m2
    is not the message it was kept for): m2 waits, and the next process runs it."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    assert w.until(lambda: w.s.begun), "m1 runs"
    w.send("two")
    spawning, gate = threading.Event(), threading.Event()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def spawn():
        spawning.set()
        assert gate.wait(WAIT * 3)
    spawner = threading.Thread(target=lambda: w.host.groups.start(str(elsewhere), ("run", "spawn"), spawn),
                               daemon=True)
    real_silent = w.runner._silent
    try:
        spawner.start()
        assert spawning.wait(WAIT)
        w.runner._silent = lambda now=None: True
        w.runner.enforce_deadlines()
        w.runner._silent = lambda now=None: False
        assert w.s.sup_stop_wanted and w.s.sup_stop_for == "1", "kept, bound to m1"
        hold.write_text("")                 # (m1 completes natively)
        assert w.until(lambda: w.reported("turn_ended", 1)), "m1's native result read and settled"
        assert w.reported("turn_ended", 1)[0]["ok"], "natively"
        for _ in range(5):
            w.step()
        assert w.s.writing is None and [m.id for m in w.s.inbox] == ["2"], "m2 never staged while the stop is kept"
        gate.set()
        spawner.join(WAIT)
        w.runner.enforce_deadlines()
        assert w.s.stopping_since is not None, "the kept stop committed"
        assert w.until(lambda: w.s.launch is not la and w.reported("turn_ended", 2)), "released, then m2 runs"
        assert len(w.reported("turn_ended", 1)) == 1 and w.reported("turn_ended", 2)[0]["ok"], \
            ("the self-stop's reason failed no other message", w.reported("turn_ended"))
    finally:
        w.runner._silent = real_silent
        gate.set()
        hold.write_text("")


def test_rv10_a_handshake_limit_then_a_loss_answers_the_next_message_only_by_the_end(sup, tmp_path):
    """Review 3, finding 2: a supervised Codex session held in its handshake, m1 its starting message and m2 queued.
    The handshake limit fails m1 ONCE and commits the stop; its TERM is held PENDING (the command lock taken) and the
    shim is killed (LOST before readiness). The loss takes NO handshake branch for m2: m2 is answered only by the LOST
    session's `ended` (L3)."""
    host, runner, store = _codex_host(sup, tmp_path, ["hold-thread-start"])
    host.handshake_seconds = 0.5
    host.send(SID, "one", message_id="1")
    host.send(SID, "two", message_id="2")
    s = host.sessions[SID]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def ends(n=None):
        return [e for sid, e in runner.pending if sid == SID and e["kind"] == "turn_ended"
                and (n is None or e.get("message") == n)]
    held, release = threading.Event(), threading.Event()
    t = None
    try:
        assert wait_for(lambda: (step(), s.launch is not None)[1]), "started, supervised"
        la = s.launch

        def lock():
            with la.handle._wlock:
                held.set()
                release.wait(WAIT)
        t = threading.Thread(target=lock, daemon=True)
        t.start()
        assert held.wait(WAIT)

        def tick_only():
            with runner.lock:
                runner._emit(host.tick())
        assert wait_for(lambda: (tick_only(), ends(1) != [])[1]), "the handshake limit failed m1"
        assert s.stopping_since is not None and s.sup_cmd == "TERM"
        la.handle._kill_shim()
        assert wait_for(lambda: la.handle._observe() is not None), "LOST before readiness"
        release.set()
        t.join(WAIT)
        assert wait_for(lambda: (step(), s.ended)[1]), "LOST: ended"
        for _ in range(3):
            step()
        assert len(ends(1)) == 1 and "ready" in ends(1)[0]["detail"], ends()
        assert ends(2) == [], ("m2 is never failed by a handshake branch", ends())
        ended = [e for sid, e in runner.pending if sid == SID and e["kind"] == "ended"]
        assert len(ended) == 1 and ended[0]["detail"] == SessionHost.LOST_ENDED[:300], ended
    finally:
        release.set()
        if t is not None:
            t.join(WAIT)
        (store / "hold-thread-start").unlink()


def test_s5_a_binding_restart_during_the_handshake_keeps_the_starting_message(sup, tmp_path):
    """S5, the stop mark where no route settles anything: a supervised Codex session is in its handshake (never ready),
    m1 its starting message. Its binding changes, so its process is restarted (the binding change's restart: a stop
    that settles nothing; the message stays for the next process). When the exit is applied, the committed stop is
    the stop mark: m1 is NOT failed as "exited before it was ready" (as main's reap takes no `_went_by_itself` for a
    stopped process); once the stopped launch is released, the next process (with the new binding) runs m1."""
    host, runner, store = _codex_host(sup, tmp_path, ["hold-thread-start"])
    host.send(SID, "one", message_id="1")
    s = host.sessions[SID]

    def step():
        with runner.lock:
            runner._emit(host.tick())
        runner._launch_phase()

    def ends(n=None):
        return [e for sid, e in runner.pending if sid == SID and e["kind"] == "turn_ended"
                and (n is None or e.get("message") == n)]
    try:
        assert wait_for(lambda: (step(), s.launch is not None)[1]), "started, supervised"
        la = s.launch
        for _ in range(3):
            step()
        assert not s.ready and [m.id for m in s.inbox] == ["1"], "in its handshake, m1 waiting"
        s.bind = "3" * 64                   # (a re-grant: its process runs with a binding it no longer has)
        assert wait_for(lambda: (step(), la.lifecycle == shimlaunch.Launch.RELEASED)[1]), \
            "restarted by command, released on its proof"
        assert ends(1) == [] and [m.id for m in s.inbox] == ["1"], ("m1 is not failed: it waits", ends())
    finally:
        (store / "hold-thread-start").unlink()
    assert wait_for(lambda: (step(), ends(1) != [])[1]), "the next process runs m1"
    assert len(ends(1)) == 1 and ends(1)[0]["ok"], ends()


def test_r2_a_refusal_in_the_hosts_pass_serves_every_other_session_first(sup, tmp_path, monkeypatch):
    """(C3-2b-3 R2, re-pinned by C3-2b-4b-1) The pass's refusal machinery, kept for the routes a supervised session
    still refuses (steering's stops, the shutdown): none is reachable by a supervised session now, so the refusal is
    CONSTRUCTED here, a real `_unfinished` call put into the supervised session's own step (its take-back). One host,
    the supervised session first and an ordinary one after it, both idle with a message each: the pass refuses for the
    supervised session ALONE, the ordinary one after it still gets its turn written in the same pass, and the pass
    raises once, at its end, naming only the supervised session."""
    p = Pair(sup, tmp_path)
    p.send("one")
    assert p.until(lambda: all(p.outcome(s)[0] for s in (SID, SIB))), "both first turns ended"
    real = p.host._take_back

    def take_back(s, now, out):
        if s.session_id == SID:
            p.host._unfinished(s, "a constructed route")
        return real(s, now, out)
    monkeypatch.setattr(p.host, "_take_back", take_back)
    p.send("two")
    with pytest.raises(SupervisedRouteUnfinished) as e:
        p.host.tick()
    assert SID in str(e.value) and SIB not in str(e.value), str(e.value)
    o = p.host.sessions[SIB]
    assert o.in_flight is not None and o.in_flight.id == "2", "the ordinary session after it was served"
    assert [m.id for m in p.host.sessions[SID].inbox] == ["2"], "nothing of the supervised one changed"
    monkeypatch.undo()


def test_rv11_a_close_kept_by_a_busy_registry_then_a_refused_launch_ends_the_session_once(sup, tmp_path):
    """(PR review bot) A supervised session whose supervisor will REFUSE its launch (the boot identity fails, as in
    L5), held paused (SIGSTOP through its handle) so it has not refused yet; m1 its starting message, m2 queued. The
    loop closes it while an ordinary spawn holds the registry: BUSY, nothing settled, the END kept. The supervisor is
    let run and refuses (exit 2); the spawn returns; the refusal is applied by the proof phase BEFORE any retry of the
    kept stop. The kept end is made by the refusal's settlement: the session ends ONCE, with the close's reason, its
    messages answered by that end; nothing is put back to run, and no other process is started for it."""
    gate = tmp_path / "gate"
    gate.mkdir()
    (gate / "fail-boot").write_text("")
    w = World(sup, tmp_path, gate=str(gate))
    sup.at["started"] = lambda la: la.handle._kill_shim(signal.SIGSTOP)     # (held: it has not refused yet)
    spawning, release = threading.Event(), threading.Event()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def spawn():
        spawning.set()
        assert release.wait(WAIT * 3)
    spawner = threading.Thread(target=lambda: w.host.groups.start(str(elsewhere), ("run", "spawn"), spawn),
                               daemon=True)
    la = None
    try:
        w.send("one")
        w.send("two")
        assert wait_for(lambda: (w.step(tick=True), w.s.launch is not None)[1]), "attached, its supervisor paused"
        la = w.s.launch
        spawner.start()
        assert spawning.wait(WAIT)
        with w.runner.lock:
            w.runner._emit(w.host.close(SID))
        assert not w.s.ended and w.s.sup_end_wanted == "closed" and w.s.stopping_since is None, "the end kept"
        la.handle._kill_shim(signal.SIGCONT)
        assert wait_for(lambda: la.handle._observe() is not None), "it refused (exit 2)"
        release.set()
        spawner.join(WAIT)
        w.runner._launch_phase()            # (the refusal applied and settled, before any retry of the kept stop)
        assert w.s.sup_seen in ("refused", None) or w.s.launch is None
        assert wait_for(lambda: (w.runner._launch_phase(), w.s.launch is None)[1]), "the refused launch released"
        for _ in range(4):
            w.step()
        with w.runner.lock:
            w.runner._emit([])
        ended = w.reported("ended")
        assert w.s.ended and len(ended) == 1 and ended[0]["detail"] == "closed", ("ended once, the close's", ended)
        assert not w.s.inbox and w.s.launch is None and w.s.attempt is None, "nothing put back to run"
        assert len(sup.seen) == 1, ("no other process started for it", len(sup.seen))
        assert all(not e["ok"] for e in w.reported("turn_ended")), w.reported("turn_ended")
    finally:
        release.set()
        sup.at.clear()
        (gate / "fail-boot").unlink()
        if la is not None:
            la.handle._kill_shim(signal.SIGCONT)


def test_rv3_a_busy_self_stop_is_retried_after_hub_contact_returns(world, tmp_path):
    """Review, finding 3: the watchdog's self-stop meets a registry held by an ordinary spawn: BUSY, nothing
    committed, stdin cut off. Hub contact then RETURNS (the self-stop is not asked again). The kept stop request is
    retried all the same, by the watchdog's next pass (`kill_due`), independently of hub contact: committed, TERM
    queued, the CLI stopped and released on its proof; its turn failed once, with the self-stop's reason (never left
    attached with writes silently answering zero)."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    assert w.until(lambda: w.s.begun), "its turn runs"
    spawning, gate = threading.Event(), threading.Event()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def spawn():
        spawning.set()
        assert gate.wait(WAIT * 3)
    spawner = threading.Thread(target=lambda: w.host.groups.start(str(elsewhere), ("run", "spawn"), spawn),
                               daemon=True)
    real_silent = w.runner._silent
    try:
        spawner.start()
        assert spawning.wait(WAIT)
        w.runner._silent = lambda now=None: True
        detail = w.runner._self_stop_detail()[:300]
        w.runner.enforce_deadlines()
        assert w.s.in_flight is not None and w.s.stopping_since is None and w.s.child.cut, "BUSY: nothing committed"
        w.runner._silent = lambda now=None: False       # (hub contact is back: no further self-stop)
        gate.set()
        spawner.join(WAIT)
        w.runner.enforce_deadlines()
        assert w.s.stopping_since is not None and w.s.sup_cmd is None, "the kept stop committed, TERM queued"
        assert w.until(lambda: w.s.launch is None), "stopped and released on its proof"
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and ends[0]["detail"] == detail, ends
    finally:
        w.runner._silent = real_silent
        gate.set()
        hold.write_text("")


# ---------------------------------------------------------------- C3-2b-4b-2: the node's shutdown


def _node_shutdown(runner, grace: float, alive: list | None = None, after_signal=None) -> float:
    """The sessions' part of the node's own shutdown, in node.py `shut_down`'s order and windows: `signal`; the grace
    wait while anything is `alive`; `kill`; ONE post-KILL watch of `unproved`, POST_KILL_SECONDS from then, looked at
    every POST_KILL_STEP (`Node.await_kills`); then `shutdown`, sharing that watch's deadline. Returns its duration;
    `alive` collects each answer of the grace wait; `after_signal` runs once `signal` has returned."""
    began = time.monotonic()
    runner.signal()
    if after_signal is not None:
        after_signal()
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        going = runner.alive()
        if alive is not None:
            alive.append(going)
        if not going:
            break
        time.sleep(0.05)
    runner.kill()
    watch = time.monotonic() + node_groups.POST_KILL_SECONDS
    for _ in range(int(node_groups.POST_KILL_SECONDS / node_groups.POST_KILL_STEP) + 1):
        left = watch - time.monotonic()
        if not runner.unproved(max(left, 0.0)):
            break
        left = watch - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(node_groups.POST_KILL_STEP, left))
    runner.shutdown(watched_until=watch)
    return time.monotonic() - began


def _shutdown_budget(grace: float) -> float:
    """The node's existing budget for the sessions' shutdown: the grace, the post-KILL window, the loop's join, and
    the slack the steps themselves take (no new budget, no extension: H1)."""
    from agent_comms.node_sessions import JOIN_SECONDS
    return grace + node_groups.POST_KILL_SECONDS + JOIN_SECONDS + 1.0


def test_sd1_a_node_shutdown_stops_a_running_supervised_cli_by_command_as_an_ordinary_one(sup, tmp_path):
    """(C3-2b-4b-2, H1, H3, H5, H6) One host, the same stand-in CLI for a supervised and an ordinary session, each in a
    held turn. The node shuts down in its own order: the ordinary CLI gets main's SIGTERM; the supervised one is
    stopped by COMMAND (TERM to its supervisor); within the existing budget its shim's end is observed, its proof read
    by a reader and its release made by a worker and applied: released, its record gone. Each session's final status
    is the same: its turn failed with "the session host shut down". The next start finds no record."""
    p = Pair(sup, tmp_path)
    hold = tmp_path / "hold"
    try:
        p.send(f"hold {hold}")
        assert p.until(lambda: all(p.host.sessions[s].begun for s in (SID, SIB))), "both turns run"
        la = p.host.sessions[SID].launch
        took = _node_shutdown(p.runner, p.host.kill_grace)
        assert took < _shutdown_budget(p.host.kill_grace), took
        assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in sup.ids(), "proved and released"
        assert p.host.sessions[SID].launch is None, "detached"
        sup_out, ord_out = p.outcome(SID), p.outcome(SIB)
        assert sup_out == ord_out == ([(1, False, SessionHost.SHUT_DOWN)], []), (sup_out, ord_out)
    finally:
        hold.write_text("")


def test_sd2_a_cli_ignoring_term_with_its_commands_held_is_retained_and_its_supervisor_finishes_after(world, tmp_path):
    """(C3-2b-4b-2, H1, H5; Sol's #5) The CLI ignores TERM, and the command lock is held (as a GO's write or a close
    would hold it) for the whole shutdown: every command is PENDING, never waited for. The node's shutdown still ends
    within its budget; the launch is unproved, so its record and reservation are RETAINED (what the next start finds).
    Then the node is gone (its command pipe's EOF: the lock let go, the endpoint closed, as the exit closes it): the
    SUPERVISOR finishes the job, TERM at once and KILL a full grace after it, measured from the EOF to its exit."""
    w = world
    hold, noted = tmp_path / "hold", tmp_path / "term-times"
    w.send(f"hold {hold} ignore-term {noted}")
    la = attached(w)
    held, release = threading.Event(), threading.Event()

    def lock():
        with la.handle._wlock:
            held.set()
            release.wait(WAIT * 2)
    t = threading.Thread(target=lock, daemon=True)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        t.start()
        assert held.wait(WAIT)
        alive = []
        took = _node_shutdown(w.runner, w.host.kill_grace, alive)
        assert took < _shutdown_budget(w.host.kill_grace), ("the shutdown never waited for the lock", took)
        assert alive and all(alive), ("the grace wait saw its supervisor running (off the lock), all the grace", alive)
        assert la.handle.shim_poll() is None, "the CLI runs on: nothing was delivered"
        assert la.launch_id in w.sup.ids() and w.host.groups.state(la.token) == STOPPING, "record and fence retained"
        assert la.lifecycle != shimlaunch.Launch.RELEASED
        assert w.s.sup_cmd == "KILL" and not w.s.killed, "its KILL still owed: a PENDING command advanced nothing"
        release.set()
        t.join(WAIT)
        eof = time.monotonic()
        la.handle.close_commands()          # (the node's exit closes it: EOF for the supervisor)
        assert wait_for(lambda: la.handle._observe() is not None, WAIT, 0.01), "its supervisor finished the job"
        took = time.monotonic() - eof
        assert w.host.kill_grace - 0.1 <= took <= w.host.kill_grace + 2.0, ("KILL a full grace after its TERM", took)
        assert noted.exists(), "its supervisor's TERM reached the CLI (which ignored it)"
    finally:
        release.set()
        hold.write_text("")


def test_sd3_a_cli_ended_with_a_live_member_and_a_stuck_journal_sync_is_retained(world, tmp_path, monkeypatch):
    """(C3-2b-4b-2, H2, H3, H5; Sol's #4, #5) The CLI exits leaving a member of its group that IGNORES TERM: its shim
    runs on, so the shutdown's stop by command and its KILL reach the member (tracked by the shim, not the CLI). The
    group goes, the proof is read by a reader; the release's journal removal then HANGS (a stuck sync) on the
    worker's thread. The shutdown never waits for it: it ends within its budget with the launch unproved, its record
    and reservation RETAINED for the next start."""
    w = world
    gone, quit_ = tmp_path / "member-go", tmp_path / "quit"
    w.send(f"one stubborn-member {gone} exit-on {quit_}")
    la = attached(w)
    gate, inside, real = threading.Event(), threading.Event(), w.sup.journal.remove

    def remove(launch_id):
        inside.set()
        assert gate.wait(WAIT * 2)
        return real(launch_id)
    try:
        assert w.until(lambda: w.reported("turn_ended", 1)), "its turn answered"
        quit_.write_text("")
        assert w.until(lambda: w.s.child.over), "the CLI's exit applied: its view is over"
        # (C3-2b-4c, Q1) normal operation has asked the cleanup stop (TERM, which the member ignores); its KILL is not
        # due before the grace, and from here only the shutdown can owe it
        assert w.s.sup_cleanup and w.s.stopping_since is not None and not w.s.killed, "the cleanup stop, TERM only"
        assert la.handle.shim_poll() is None, "the shim runs on: the member lives"
        monkeypatch.setattr(w.sup.journal, "remove", remove)
        took = _node_shutdown(w.runner, w.host.kill_grace)
        assert took < _shutdown_budget(w.host.kill_grace), took
        assert la.handle.shim_poll() is not None, "the member killed through the supervisor: the group gone"
        assert inside.is_set(), "the release reached its journal removal, on a worker"
        assert la.launch_id in w.sup.ids() and la.lifecycle != shimlaunch.Launch.RELEASED, "retained"
    finally:
        gate.set()
        gone.write_text("")


def test_sd4_a_launch_in_go_parked_after_the_snapshot_outlives_the_join_owned_and_retained(rsup):
    """(C3-2b-4b-2, H2, H4; Sol's #3) A supervised launch is blocked in GO on the loop thread when the node shuts down.
    The node's full shutdown runs (its watch never sees the launch: not attached, not yet parked) and its join gives up
    on the blocked loop. GO then completes: the attempt sees the withdrawal, is never attached, and is given up OWNED
    (parked, ABANDONED) with its writer closed on the loop's own thread; its shim stops its CLI and proves the group
    gone. Nothing released it without a proof run here (the shutdown is over): its record is RETAINED for the next
    start, and its reservation fenced."""
    runner = rsup.runner
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    took = _node_shutdown(runner, runner.host.kill_grace)
    assert took < _shutdown_budget(runner.host.kill_grace) and t.is_alive(), took
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    s = runner.host.sessions[sid]
    assert s.launch is None and s.attempt is None, "never attached"
    assert la in rsup.owners.parked() and la.lifecycle == shimlaunch.Launch.ABANDONED, "owned, not released"
    assert la.launch_id in rsup.ids() and runner.host.groups.blocked(la.cwd), "its record retained, fenced"
    assert wait_for(lambda: la.handle.shim_poll() is not None), "its writer closed: its supervisor stopped it"


@pytest.mark.parametrize("before", ["nothing", "signal"])
def test_sd6_a_direct_shutdown_and_the_fallback_stop_by_command_and_retain(sup, tmp_path, before):
    """(C3-2b-4b-2; Sol's plan check #2) `SessionRunner.shutdown()` with nothing before it (node.py's loop exit), and
    the node's fallback (its `signal` ran, its `kill` raised: `shut_down` goes straight to `sessions.shutdown()` with no
    watch). The host's `stop_all` stops the supervised CLI by COMMAND (its TERM, then its KILL owed: never a number) and
    fails its turn as the ordinary sibling's; with no watch, nothing proves it: its record and fence are RETAINED for
    the next start, and its supervisor ends the CLI by itself."""
    p = Pair(sup, tmp_path)
    hold = tmp_path / "hold"
    try:
        p.send(f"hold {hold}")
        assert p.until(lambda: all(p.host.sessions[s].begun for s in (SID, SIB))), "both turns run"
        s = p.host.sessions[SID]
        la = s.launch
        began = time.monotonic()
        if before == "signal":
            p.runner.signal()
            assert s.stopping_since is not None and not s.killed, "signal: its TERM, by command"
        p.runner.shutdown()
        assert time.monotonic() - began < _shutdown_budget(p.host.kill_grace)
        assert s.stopping_since is not None and s.killed and s.sup_cmd is None, "its TERM, then its KILL, queued"
        sup_out, ord_out = p.outcome(SID), p.outcome(SIB)
        assert sup_out == ord_out == ([(1, False, SessionHost.SHUT_DOWN)], []), (sup_out, ord_out)
        assert s.launch is la and la.launch_id in sup.ids(), "unproved: attached, its record retained"
        assert p.host.groups.state(la.token) == STOPPING, "fenced"
        assert wait_for(lambda: la.handle.shim_poll() is not None), "its supervisor stopped the CLI"
    finally:
        hold.write_text("")


def test_sd7_once_stopping_the_loop_leaves_the_sweep_and_the_proof_phase_to_the_shutdowns_watch(rsup, monkeypatch):
    """(C3-2b-4b-2, H3, H4) ONE owner of the proof readers and of the releases at a time: once `stopping` is set, the
    loop's launch phase (a late pass, or one the join gave up on) still gives up a late attempt on its own thread, but
    makes no sweep (its parked launches are the shutdown watch's: `sup_shutdown_step`), and a second sub-phase already
    under way proves no further target once `stopping` is set during it."""
    runner = rsup.runner
    host = runner.host
    swept, proved = [], []
    monkeypatch.setattr(host, "sweep", lambda: swept.append(1))
    runner.stopping.set()
    runner._launch_phase()
    assert swept == [], "stopping: no sweep on the loop"
    runner.stopping.clear()         # (test only: the same phase, stopping set DURING its second sub-phase)
    monkeypatch.setattr(host, "proof_targets", lambda: ["t1", "t2"])
    monkeypatch.setattr(host, "observe_targets", lambda targets: [])

    def prove(targets, release_with=None):
        proved.append(list(targets))
        runner.stopping.set()       # (the shutdown's `signal`, meanwhile)
        return []
    monkeypatch.setattr(host, "prove", prove)
    runner._launch_phase()
    assert swept == [1] and proved == [["t1"]], (swept, proved)


def test_sd8_a_launch_parked_during_the_watch_is_unproved_until_the_watch_releases_it(rsup):
    """(C3-2b-4b-2, H2, H3, H4) A supervised launch is blocked in GO when the node shuts down; GO completes DURING the
    shutdown, before the join. The loop sees the withdrawal and gives it up OWNED (parked, its writer closed) on its own
    thread. The watch's next look takes it (parked launches are looked at, not only attached ones): unproved while it
    is not released; its supervisor stops its CLI, a reader proves the group gone, a worker releases it on that proof,
    and the watch then counts it proved. Its record is gone: the next start finds nothing of it."""
    runner = rsup.runner
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    runner.signal()
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    assert la in rsup.owners.parked() and la.lifecycle == shimlaunch.Launch.ABANDONED, "given up owned"
    assert runner.unproved(0.1) is True, "parked, not released: unproved"
    assert wait_for(lambda: not runner.unproved(0.1)), "proved and released by the watch"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in rsup.ids(), "released on its proof"
    assert runner.host.sessions[sid].launch is None, "never attached"
    runner.shutdown()


def test_review_f2_a_parked_release_collected_by_a_step_that_missed_the_lock_still_closes_its_handle(rsup,
                                                                                                    monkeypatch):
    """(C3-2b-4c, Sol's review F2) As sd8, a launch parked during the shutdown. Its release job is handed over and
    COLLECTED by the watch's steps while another thread holds the runner's lock: every such step misses the lock, so
    the list of completions it collected is dropped. The launch is released all the same, and its handle is closed by
    the next step that takes the lock (found from the launch's state, not from that list)."""
    runner = rsup.runner
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    runner.signal()
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    assert la in rsup.owners.parked() and la.lifecycle == shimlaunch.Launch.ABANDONED, "given up owned"
    closes, real = [], la.handle.close
    monkeypatch.setattr(la.handle, "close", lambda: (closes.append(1), real())[1])
    assert runner.unproved(0.1) is True, "the look takes it"
    taken, let_go = threading.Event(), threading.Event()

    def hold():
        with runner.lock:
            taken.set()
            let_go.wait(WAIT * 2)
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert taken.wait(WAIT)
        assert wait_for(lambda: (runner.unproved(0.0), la.lifecycle == shimlaunch.Launch.RELEASED
                                 and la.launch_id not in runner.host.releasers.outstanding)[1]), \
            "released by a worker; its completion collected by a step that missed the lock"
        assert closes == [], "nothing applied without the lock"
    finally:
        let_go.set()
    holder.join(WAIT)
    assert runner.unproved(0.1) is False
    assert closes == [1], "its handle closed by the next step that took the lock"
    runner.shutdown()


def test_sd9_a_registry_held_through_the_watch_never_holds_the_shutdown(world, tmp_path):
    """(C3-2b-4b-2, review finding 1) The supervised stop commits at `signal` (TERM delivered); then the registry's
    lock is held by another thread (as an ordinary spawn holds it across process creation) for the rest of the
    shutdown. The CLI exits on TERM and the watch observes it, but its fence cannot be made at once: the watch applies
    nothing of it (`try_stopping` BUSY) and never waits. The node's shutdown ends within its budget, the launch is
    unproved, and its record is retained. The fence was committed at `signal`: the checkout stays STOPPING."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    held, release = threading.Event(), threading.Event()

    def registry():
        with w.host.groups.lock:
            held.set()
            release.wait(WAIT * 2)
    t = threading.Thread(target=registry, daemon=True)

    def grab():
        t.start()
        assert held.wait(WAIT)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        took = _node_shutdown(w.runner, w.host.kill_grace, after_signal=grab)
        assert took < _shutdown_budget(w.host.kill_grace), ("the watch never waited for the registry", took)
        assert wait_for(lambda: la.handle.shim_poll() is not None), "its CLI went on its TERM"
        assert w.s.launch is la and la.lifecycle != shimlaunch.Launch.RELEASED and la.launch_id in w.sup.ids()
        assert w.s.sup_seen is None, "nothing of the exit applied without its fence"
    finally:
        release.set()
        hold.write_text("")
    t.join(WAIT)
    assert w.host.groups.state(la.token) == STOPPING, "fenced since the stop"


def test_sd10_a_stalled_final_read_never_holds_the_shutdown(world, tmp_path, monkeypatch):
    """(C3-2b-4b-2, review finding 1; review 2, finding 1) Every read of the session's output stalls for longer than the
    whole shutdown: its final reads (the startup stderr log), the pipe read itself (`_read`) and the transcript write
    it makes (`_tee`). The watch's settlement makes none of them (memory only); the exit is fenced and settled,
    released on its proof by a worker, and `stop_all` applies the release after the join WITHOUT a read (memory only;
    its final save records it). The shutdown ends within its budget and the turn is failed with the shutdown's
    reason."""
    w = world
    hold = tmp_path / "hold"
    gate, entered = threading.Event(), []

    def stalled(name):
        def stall(s, *a):
            entered.append((name, s.session_id))
            gate.wait(WAIT * 2)
            return 0
        return stall
    w.send(f"hold {hold}")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        for name in ("_final_reads", "_read", "_tee"):
            monkeypatch.setattr(w.host, name, stalled(name))
        took = _node_shutdown(w.runner, w.host.kill_grace)
        assert took < _shutdown_budget(w.host.kill_grace), ("no final read under the watch", took)
        assert entered == [], "no stalled final read on the shutdown's path"
        assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in w.sup.ids(), "released on proof"
        assert w.s.launch is None, "applied by stop_all"
        ends = w.reported("turn_ended", 1)
        assert [e["detail"] for e in ends] == [SessionHost.SHUT_DOWN], ends
    finally:
        gate.set()
        hold.write_text("")


def test_sd11_the_loops_sweep_and_the_watch_on_one_parked_launch_start_one_reader(rsup, monkeypatch):
    """(C3-2b-4b-2, review finding 2) A launch parked (ABANDONED, its shim over) during the shutdown. A loop pass that
    was already past its `stopping` check sweeps it while the shutdown's watch sweeps it too, both at once. Each first
    reader's construction is held until the other caller arrives, or for a second: the window between the
    outstanding check and its record. Exactly ONE reader is started for the launch, and the cap holds."""
    runner = rsup.runner
    host = runner.host
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    runner.signal()
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [] and la in rsup.owners.parked(), errors
    assert wait_for(lambda: la.handle.shim_poll() is not None), "its supervisor stopped it: a proof can be read"
    assert host.readers.started == 0
    real, arrived, both = threading.Thread, [], threading.Event()

    class Gated(real):
        def __init__(self, *a, **kw):
            if str(kw.get("name", "")).startswith("proof-reader-"):
                arrived.append(1)
                if len(arrived) >= 2:
                    both.set()
                both.wait(1.0)
            super().__init__(*a, **kw)
    monkeypatch.setattr(session_host.threading, "Thread", Gated)
    loop = real(target=host.sweep, daemon=True)
    watch = real(target=lambda: host.sup_shutdown_step([], [la]), daemon=True)
    loop.start()
    watch.start()
    loop.join(WAIT)
    watch.join(WAIT)
    monkeypatch.undo()
    assert host.readers.started == 1 and len(host.readers.outstanding) <= host.readers.cap, \
        (host.readers.started, arrived)
    runner.shutdown()


def test_sd14_a_delayed_reader_start_never_holds_the_watch(rsup, monkeypatch):
    """(C3-2b-4b-2, review 2, finding 2) A launch parked during the shutdown, its shim over. The loop's sweep reserves
    its reader, whose START is then delayed (`Thread.start` waits for the new thread). Meanwhile the watch steps on the
    same launch: it never waits for that start (the slot is reserved under the readers' lock, the reader started
    outside it), sees the read outstanding, and starts no second reader. Then, with the bookkeeping lock itself held
    (as by a loop pass paused in it), the node's whole post-KILL look (`SessionRunner.unproved`: its step, then its
    snapshot under the runner lock) returns at once: the step defers, and the snapshot is memory only (review 3,
    finding 2)."""
    runner = rsup.runner
    host = runner.host
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    runner.signal()
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [] and la in rsup.owners.parked(), errors
    assert wait_for(lambda: la.handle.shim_poll() is not None), "its supervisor stopped it: a proof can be read"
    real, entered, go = threading.Thread, threading.Event(), threading.Event()

    class Delayed(real):
        def start(self):
            if self.name.startswith("proof-reader-"):
                entered.set()
                go.wait(WAIT)
            super().start()
    with runner.lock:
        runner._sup_watch = host.sup_shutdown_watch()    # (the watch's look takes the parked launch: memory only)
    assert runner._sup_watch[1] == [la] and host.readers.started == 0
    monkeypatch.setattr(session_host.threading, "Thread", Delayed)
    loop = real(target=host.sweep, daemon=True)
    loop.start()
    try:
        assert entered.wait(WAIT), "the loop's reader start is under way"
        # (the node's post-KILL look: its step on the launch, then its locked look)
        watch = real(target=lambda: runner.unproved(0.5), daemon=True)
        t0 = time.monotonic()
        watch.start()
        watch.join(1.5)
        assert not watch.is_alive() and time.monotonic() - t0 < 1.5, "the watch never waited for a reader's start"
        assert host.readers.started == 1, "one reader for the launch"
    finally:
        go.set()
        loop.join(WAIT)
        monkeypatch.undo()
    with host.readers._book:        # (the bookkeeping held, as by a loop pass paused in it)
        watch = real(target=lambda: runner.unproved(0.5), daemon=True)
        watch.start()
        watch.join(1.0)
        deferred = not watch.is_alive()
    watch.join(WAIT)
    assert deferred, "the whole post-KILL look returned on the held bookkeeping, never waited for it"
    runner.shutdown()


def test_sd15_the_watchs_own_reads_and_releases_start_no_thread(rsup, monkeypatch):
    """(C3-2b-4b-2, review 3, finding 1) A launch parked during the shutdown, its shim over. From the moment the watch
    takes over, every thread START is held for longer than the whole shutdown (as a scheduler stalled on thread
    creation would hold it). The node's post-KILL looks request its proof read and then its release themselves: both
    are jobs for workers the loop started before the shutdown (at its launch), so no look waits for a thread's start,
    none is even asked to start one, and the launch is proved and released by the watch."""
    runner = rsup.runner
    host = runner.host
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    runner.signal()
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [] and la in rsup.owners.parked(), errors
    assert wait_for(lambda: la.handle.shim_poll() is not None), "its supervisor stopped it: a proof can be read"
    real, asked, go = threading.Thread, [], threading.Event()

    class Held(real):
        def start(self):
            asked.append(self.name)
            go.wait(WAIT)
            super().start()
    monkeypatch.setattr(session_host.threading, "Thread", Held)
    slowest, released = 0.0, False
    try:
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            t0 = time.monotonic()
            still = runner.unproved(0.5)
            slowest = max(slowest, time.monotonic() - t0)
            if not still:
                released = True
                break
            time.sleep(0.05)
    finally:
        go.set()
        monkeypatch.undo()
    assert asked == [] and slowest < 1.0, ("the watch started no thread and never waited for one", asked, slowest)
    assert released and la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in rsup.ids(), \
        "proved and released by jobs on workers started before the shutdown"
    runner.shutdown()


def test_sd16_a_refused_watch_read_gives_its_slot_back_without_waiting_for_the_bookkeeping():
    """(C3-2b-4b-2, review 4, finding 1) The watch asks a fresh read (`take`, `wait` False); its slot is reserved, and
    the pool REFUSES the job (no worker could be started). At that very moment a loop pass takes the readers' lock.
    The watch's request returns at once: the refusal is posted as the read's completion, and the next collection (once
    the lock is free) gives the slot back, with no result and no backoff."""
    readers = session_host.ProofReaders()
    held, release = threading.Event(), threading.Event()

    def loop_pass():
        with readers._book:
            held.set()
            release.wait(WAIT)

    class Refusing:
        def submit(self, job):
            threading.Thread(target=loop_pass, daemon=True).start()
            assert held.wait(WAIT)
            return False
    readers.workers = Refusing()
    key = ("s", 1, "L")
    watch = threading.Thread(target=lambda: readers.take(key, object(), wait=False), daemon=True)
    try:
        watch.start()
        watch.join(1.0)
        assert not watch.is_alive(), "the refused request never waited for the bookkeeping"
    finally:
        release.set()
    watch.join(WAIT)
    readers.collect()
    assert "L" not in readers.outstanding and readers.started == 0 and key not in readers.failed, \
        (readers.outstanding, readers.started, readers.failed)


def test_sd17_a_pool_closed_during_its_start_stays_closed_and_its_workers_exit(monkeypatch):
    """(C3-2b-4b-2, review 4, finding 2) The loop is inside a worker's `Thread.start` when the shutdown closes the pool
    (`stop`, at the end of `stop_all`). The closure is STICKY: the worker that was starting exits, no further worker is
    started (nor by a late `run_attempt`'s `start`), and every later job is refused."""
    pool = session_host.WatchPool(2, "t-pool")
    real, entered, go = threading.Thread, threading.Event(), threading.Event()

    class Slow(real):
        def start(self):
            if self.name.startswith("t-pool"):
                entered.set()
                go.wait(WAIT)
            super().start()
    monkeypatch.setattr(session_host.threading, "Thread", Slow)
    starter = real(target=pool.start, daemon=True)
    starter.start()
    try:
        assert entered.wait(WAIT), "the loop is starting a worker"
        pool.stop()             # (the shutdown, during that start)
    finally:
        go.set()
    starter.join(WAIT)
    monkeypatch.undo()
    pool.start()                # (a late run_attempt)
    assert len(pool._workers) <= 1, ("no worker started after the closure", pool._workers)
    assert pool.submit(lambda: None) is False, "closed for good"
    assert wait_for(lambda: all(not w.is_alive() for w in pool._workers)), "the worker that was starting exited"


def test_sd18_a_turn_the_shutdown_interrupts_keeps_the_shutdowns_reason_when_its_supervisor_is_lost(world, tmp_path):
    """(C3-2b-4b-2; the mutation script's miss on 8d51dd1) A supervised CLI is in a turn when the node shuts down: the
    shutdown's stop commits at `signal`, keeping the shutdown's reason for that turn (`_sup_keep_reason`). Right after,
    the supervisor is LOST (its shim killed through its handle). The watch applies the loss and settles it: the turn
    the shutdown's stop interrupted fails ONCE with the shutdown's reason, as an ordinary session's turn does at
    shutdown, not with the loss's; the session is then ended held (LOST), its record retained."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        took = _node_shutdown(w.runner, w.host.kill_grace, after_signal=lambda: la.handle._kill_shim())
        assert took < _shutdown_budget(w.host.kill_grace), took
        assert w.s.sup_seen == "lost" and w.s.ended, "the loss applied and settled by the watch"
        ends = w.reported("turn_ended", 1)
        assert [e["detail"] for e in ends] == [SessionHost.SHUT_DOWN], ends
        assert w.host.groups.state(la.token) == HELD and la.launch_id in w.sup.ids(), "held: its record retained"
    finally:
        hold.write_text("")


def test_sd19_an_ordinary_run_unproved_all_window_never_stops_the_supervised_watch(world, tmp_path):
    """(C3-2b-4b-2, the PR's review) node.py's own `shut_down` and its REAL post-KILL window (`Node.await_kills`), with
    a stand-in node whose dispatched ordinary run is never proved gone (a member survives: `_proved_gone` False all
    window), beside a supervised session in a turn whose CLI stops cleanly on its TERM. Every look of the window finds
    the run waiting, so it never asks `others`; the supervised watch still advances on each look: the launch is proved
    and released within the window, its record removed, and its turn failed with the shutdown's reason."""
    from types import SimpleNamespace
    from agent_comms import node as node_mod
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    looks = []

    def proved_gone(local):
        looks.append(time.monotonic())
        return False                # (the ordinary run's group is never proved gone)

    def sleep(seconds):
        # (C3-2b-4c) the stand-in node's sleep keeps to the time it is asked for: `time.sleep` can overshoot by a
        # tenth of a second or more (a busy or throttled host coalesces timers: 0.05 s measured at 0.16 to 0.20 s),
        # which would leave the real one-second window too few looks to count. The window, its clock and its
        # deadline are unchanged: real time. The wait yields the GIL throughout, so the node's threads run.
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            time.sleep(0)
    fake = SimpleNamespace(
        sessions=w.runner, config=SimpleNamespace(kill_grace_seconds=w.host.kill_grace), clock=time.monotonic,
        sleep=sleep, signal_runs=lambda: None, runs_alive=lambda: False, kill_runs=lambda: None,
        running={"run-1": object()}, _proved_gone=proved_gone, report_stopped=lambda: None, stop_all=lambda: None,
        # (a Node's status-owner stop, as shut_down asks and joins it: this stand-in runs no status thread)
        request_status_stop=lambda: None, join_status=lambda timeout: None,
        run_owner=None, sup_parked={})     # (C3-2c-a: a production node's, no supervised run seam)
    fake.await_kills = lambda others=None, supervised=None: node_mod.Node.await_kills(fake, others, supervised)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        began = time.monotonic()
        node_mod.shut_down(fake)
        took = time.monotonic() - began
        assert took >= node_groups.POST_KILL_SECONDS - 0.1 and len(looks) >= 10, ("the run unproved all window", took)
        assert took < _shutdown_budget(w.host.kill_grace), took
        assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in w.sup.ids(), "proved and released"
        assert w.s.launch is None, "applied by stop_all"
        assert [e["detail"] for e in w.reported("turn_ended", 1)] == [SessionHost.SHUT_DOWN]
    finally:
        hold.write_text("")


def test_sd20_a_node_with_no_supervision_keeps_mains_post_kill_window(tmp_path):
    """(C3-2b-4b-2, the PR's review) With no supervision seam, `watches_supervised` is False (memory only), so node.py
    gives its window no supervised step, and `Node.await_kills` is main's: while a run is unproved, the sessions'
    `unproved` (the runner lock's timed acquire) is never asked; once no run waits, it is asked as before."""
    from types import SimpleNamespace
    from agent_comms import node as node_mod
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    runner = SessionRunner(None, config, tmp_path / "logs", host=SessionHost(config, tmp_path / "logs"))
    assert runner.watches_supervised() is False
    gone, asked = [False], []
    fake = SimpleNamespace(running={"run-1": object()}, _proved_gone=lambda local: gone[0], clock=time.monotonic,
                           sleep=time.sleep, sup_parked={})    # (C3-2c-a: no supervised run seam)

    def others(budget):
        asked.append(budget)
        return False
    node_mod.Node.await_kills(fake, others, None)
    assert asked == [], "a run unproved all window: the sessions were never asked (main)"
    gone[0] = True
    node_mod.Node.await_kills(fake, others, None)
    assert len(asked) == 1, "no run waiting: asked once, as on main"


def test_sd12_a_pending_term_is_retried_on_every_grace_step_while_an_ordinary_run_lives(world, tmp_path):
    """(C3-2b-4b-2, review finding 3) node.py's own `shut_down`, with a stand-in node whose ordinary dispatched run
    survives the whole grace (`runs_alive` True, so the sessions' `alive` is never asked). The supervised TERM meets
    a held command lock at `signal` (PENDING); the lock is let go 0.3 s later. The TERM is delivered DURING the grace,
    before the node's KILL of its runs, not left owed until the sessions' KILL."""
    from types import SimpleNamespace
    from agent_comms import node as node_mod
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    held, release, seen, probes = threading.Event(), threading.Event(), {}, []

    def lock():
        with la.handle._wlock:
            held.set()
            release.wait(WAIT)

    def runs_alive():
        probes.append(time.monotonic())
        return True
    fake = SimpleNamespace(
        sessions=w.runner, config=SimpleNamespace(kill_grace_seconds=w.host.kill_grace), clock=time.monotonic,
        sleep=time.sleep, signal_runs=lambda: None, runs_alive=runs_alive,
        kill_runs=lambda: seen.setdefault("at_kill", (w.s.sup_cmd, w.s.stopping_since is not None)),
        await_kills=lambda others, supervised=None: time.monotonic(), report_stopped=lambda: None,
        stop_all=lambda: None,
        # (a Node's status-owner stop, as shut_down asks and joins it: this stand-in runs no status thread)
        request_status_stop=lambda: None, join_status=lambda timeout: None,
        run_owner=None, sup_parked={})     # (C3-2c-a: a production node's, no supervised run seam)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        threading.Thread(target=lock, daemon=True).start()
        assert held.wait(WAIT)
        threading.Timer(0.3, release.set).start()
        node_mod.shut_down(fake)
        assert len(probes) >= 3, "the ordinary run was probed on each grace step, as on main"
        assert seen["at_kill"] == (None, True), ("TERM delivered within the grace, not left owed", seen)
    finally:
        release.set()
        hold.write_text("")


def test_sd13_a_directory_sync_stalled_after_the_unlink_leaves_no_record_for_the_next_start(world, tmp_path,
                                                                                            monkeypatch):
    """(C3-2b-4b-2, review finding 4) A running CLI is stopped by the shutdown and proved gone; its release, on a
    worker, unlinks the journal record and then STALLS in the directory's sync. The shutdown ends within its budget,
    and the release is not completed: the launch counts as unproved, and its in-memory reservation stays (STOPPING).
    But the record is already gone: the next start's journal load finds none for it, and reserves nothing. That
    follows a genuine proof only."""
    w = world
    hold = tmp_path / "hold"
    gate, inside, real = threading.Event(), threading.Event(), shimjournal._sync_dir
    w.send(f"hold {hold}")
    la = attached(w)

    def stalled(path):
        inside.set()
        assert gate.wait(WAIT * 2)
        return real(path)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        monkeypatch.setattr(shimjournal, "_sync_dir", stalled)
        took = _node_shutdown(w.runner, w.host.kill_grace)
        assert took < _shutdown_budget(w.host.kill_grace), took
        assert inside.is_set() and la.lifecycle != shimlaunch.Launch.RELEASED, "proved; its release stalled in the sync"
        assert w.s.launch is la and w.host.groups.state(la.token) == STOPPING, "unproved here: reserved in memory"
        assert la.launch_id not in w.sup.ids(), "the next start finds no record: the unlink came before the sync"
    finally:
        gate.set()
        hold.write_text("")


_SECOND_SIGTERM_SCRIPT = r"""
import os, signal, sys, threading, time
from pathlib import Path
sys.path.insert(0, os.path.join(sys.argv[3], "tests"))
from agent_comms import node, node_groups
from agent_comms.node_sessions import SessionRunner
from agent_comms.session_host import SessionHost
from test_supervised_launch import Sup, host_config, install_stand_in, SID, wait_for
from conftest import PROJECT

say = lambda *w: print(*w, flush=True)
tmp = Path(sys.argv[2])
tmp.mkdir(parents=True, exist_ok=True)
sup = Sup(tmp, select=lambda s: True)
config = host_config(tmp, install_stand_in(tmp / "bin"))
host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
runner = SessionRunner(None, config, sup.log_dir, host=host)
hold, noted = tmp / "hold", tmp / "noted"
host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
host.send(SID, f"hold {hold} ignore-term {noted}", message_id="1")
s = host.sessions[SID]

def step():
    with runner.lock:
        runner._emit(host.tick())
    runner._launch_phase()
assert wait_for(lambda: (step(), s.launch is not None and s.begun)[1]), "its turn runs, supervised"
la = s.launch
held, release = threading.Event(), threading.Event()

def lock():                     # (every command PENDING: the watch spends its whole window)
    with la.handle._wlock:
        held.set()
        release.wait(60)
threading.Thread(target=lock, daemon=True).start()
held.wait(10)
latch = node.ShutdownLatch()    # (the node's ONE handler, as `_run` installs it)
signal.signal(signal.SIGTERM, latch.on_signal)
say("ready")
try:
    while True:
        time.sleep(0.05)
except KeyboardInterrupt:
    pass                        # (the FIRST real SIGTERM: the shutdown begins, as in `_run`)
runner.signal()
deadline = time.monotonic() + host.kill_grace
while runner.alive() and time.monotonic() < deadline:
    time.sleep(0.05)
runner.kill()
watch = time.monotonic() + node_groups.POST_KILL_SECONDS
say("watching")
for _ in range(int(node_groups.POST_KILL_SECONDS / node_groups.POST_KILL_STEP) + 1):
    left = watch - time.monotonic()
    if not runner.unproved(max(left, 0.0)):
        break
    left = watch - time.monotonic()
    if left <= 0:
        break
    time.sleep(min(node_groups.POST_KILL_STEP, left))
runner.shutdown(watched_until=watch)
say("shutdown done; further", latch.further)
say("retained" if la.launch_id in sup.ids() else "released")
release.set()
time.sleep(0.2)
la.handle.close_commands()      # (this process's exit closes it: EOF for the supervisor)
say("supervisor finished" if wait_for(lambda: la.handle.shim_poll() is not None, 15) else "supervisor still running")
la.handle.close()
hold.write_text("")
"""


def test_sd5_a_second_real_sigterm_during_the_watch_leaves_the_shutdown_whole(tmp_path):
    """(C3-2b-4b-2; Sol's #5) The test's OWN child holds a running supervised CLI (it ignores TERM; its commands are
    held PENDING, so the watch spends its whole window) and installs the node's one SIGTERM handler
    (`ShutdownLatch.on_signal`, as `_run` does). A first REAL SIGTERM (through the child's handle) starts the sessions'
    shutdown in the node's order; when the child says it is in the post-KILL watch, a SECOND real SIGTERM is sent. The
    original shutdown continues to its end: the second signal is only counted; the unproved launch's record is
    retained; after the child's simulated exit (EOF) its supervisor finishes the job; the child exits 0."""
    from test_shutdown_latch import _drive
    root = Path(__file__).resolve().parents[1]
    status, out, err, reached = _drive(
        tmp_path, _SECOND_SIGTERM_SCRIPT, str(tmp_path / "w"), str(root), wait=60, sessions=False,
        steps=[(lambda out, mark: "ready" in out, signal.SIGTERM),
               (lambda out, mark: "watching" in out, signal.SIGTERM)])
    assert reached == 2 and status == 0, (reached, status, out, err)
    assert "shutdown done; further 1" in out, (out, err)
    assert "retained" in out and "supervisor finished" in out, (out, err)
    assert "Traceback" not in err, err


# ---------------------------------------------------------------- C3-2b-4c, Q2: releases on workers


def test_q2_no_start_is_admitted_on_the_checkout_between_the_workers_removal_and_the_application(world, tmp_path):
    """(C3-2b-4c, Q2; Sol's #2) The CLI exits by itself, its group empty; its release job runs on a worker: proof taken,
    record removed and synced. Its registry entry is LEFT FENCED: a start on the same checkout asked in that window (the
    worker done, no pass has applied it) is REFUSED, nothing spawned. The next pass lifts the entry and detaches the
    launch in one critical section; from then on the checkout admits."""
    w = world
    w.send("one exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: la.launch_id in w.host.releasers.outstanding or la.removed), "its release job handed over"
    assert wait_for(lambda: la.removed), "the worker done: its record removed"
    assert la.launch_id not in w.sup.ids() and w.s.launch is la, "removed, not applied: still attached"
    spawned = []
    assert w.host.groups.start(w.s.cwd, ("run", "sibling"), lambda: spawned.append(1)) == (False, None)
    assert spawned == [] and w.host.groups.blocked(w.s.cwd), "the checkout still fenced"
    assert w.until(lambda: w.s.launch is None), "the next pass applied it"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and not w.host.groups.blocked(w.s.cwd), "lifted with the detach"


@pytest.mark.parametrize("by", ["a-pass", "stop_all"])
def test_review_f1_no_start_is_admitted_between_the_lift_and_the_detach(world, tmp_path, by):
    """(C3-2b-4c, Sol's review F1) A release job done (the record removed, the entry fenced). The receiver lifts it, by a
    pass or by `stop_all` at shutdown. The instant the registry's lock is let go by that lift, a dispatched run (it
    takes only the registry's lock) asks to start on the same checkout. It is admitted only once the session has let
    its launch go: the detach is inside the lift's registry transition, never after it."""
    w = world
    hold = tmp_path / "hold"
    w.send("one exit-after 0.2" if by == "a-pass" else f"hold {hold}")
    la = attached(w)
    seen, real = [], w.host.groups.try_lift

    def try_lift(token, during=None):
        answer = real(token, during)
        spawned = []
        admitted, _ = w.host.groups.start(w.s.cwd, ("run", "dispatched"), lambda: spawned.append(1))
        seen.append((answer, admitted, w.s.launch is la))
        return answer
    try:
        if by == "a-pass":
            assert w.until(lambda: la.launch_id in w.host.releasers.outstanding or la.removed), "its job handed over"
            assert wait_for(lambda: la.removed), "the worker done: its record removed"
            w.host.groups.try_lift = try_lift
            assert w.until(lambda: w.s.launch is None), "the next pass applied it"
        else:
            assert w.until(lambda: w.s.begun), "its turn runs"
            w.runner.signal()
            assert wait_for(lambda: not w.runner.unproved(0.1)), "its release job completed"
            assert la.removed and w.s.launch is la
            w.host.groups.try_lift = try_lift
            w.runner.kill()
            w.runner.shutdown()
            assert w.s.launch is None
    finally:
        hold.write_text("")
    lifted = [x for x in seen if x[0] == node_groups.Groups.RESERVED]
    assert lifted, seen
    assert all(not attached for _, _, attached in lifted), ("a start was asked while the launch was still attached",
                                                            seen)
    assert la.lifecycle == shimlaunch.Launch.RELEASED


@pytest.mark.parametrize("held", ["the-launch-lock", "the-registry"])
def test_q2_the_application_never_waits_for_a_held_lock(world, held):
    """(C3-2b-4c, Q2; Sol's #3) A release job done (the record removed). When the loop comes to apply it, the launch's
    own lock (as a release worker inside its I/O holds it) or the registry's (as an ordinary spawn holds it) is held by
    another thread. The pass never waits: it returns at once, the launch still attached and fenced. Once the lock is let
    go, a later pass lifts and detaches it."""
    w = world
    w.send("one exit-after 0.2")
    la = attached(w)
    assert w.until(lambda: la.launch_id in w.host.releasers.outstanding or la.removed), "its release job handed over"
    assert wait_for(lambda: la.removed), "the worker done"
    lock = la.state_lock if held == "the-launch-lock" else w.host.groups.lock
    taken, let_go = threading.Event(), threading.Event()

    def hold():
        with lock:
            taken.set()
            let_go.wait(WAIT)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    try:
        assert taken.wait(WAIT)
        step = threading.Thread(target=w.step, daemon=True)
        step.start()
        step.join(1.0)
        assert not step.is_alive(), "the pass never waited for the lock"
        assert w.s.launch is la and la.lifecycle != shimlaunch.Launch.RELEASED, "not applied: asked again"
    finally:
        let_go.set()
    t.join(WAIT)
    assert w.until(lambda: w.s.launch is None), "applied once the lock was let go"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and not w.host.groups.blocked(w.s.cwd)


def test_q2_release_jobs_are_bounded():
    """(C3-2b-4c, Q2; Sol's #3) At most RELEASE_JOBS_MAX release jobs are outstanding at once; one more is not taken (its
    launch asks again on a later pass), and a job for a launch already outstanding is never taken twice."""
    taken = []

    class Pool:
        def submit(self, job):
            taken.append(job)
            return True
    workers = session_host.ReleaseWorkers(Pool())
    for i in range(session_host.RELEASE_JOBS_MAX + 1):
        workers.submit(f"launch-{i}", lambda: shimlaunch.RELEASED)
    workers.submit("launch-0", lambda: shimlaunch.RELEASED)
    assert len(taken) == session_host.RELEASE_JOBS_MAX == len(workers.outstanding), len(taken)


def test_review_f3_two_submissions_racing_for_the_last_slot_take_one():
    """(C3-2b-4c, Sol's review F3) One slot left under the cap. Two threads (the loop's and the watch's) submit
    different launches at once; each one's look at the count is held until the other arrives, or for 0.3 s. The cap's
    check and the reservation are one operation: exactly one job is taken, never RELEASE_JOBS_MAX + 1."""
    taken, arrived, both = [], [], threading.Event()

    class Pool:
        def submit(self, job):
            taken.append(job)
            return True

    class Counted(dict):
        def __len__(self):
            n = dict.__len__(self)      # (counted first: the other's reservation may land during the hold)
            arrived.append(1)
            if len(arrived) >= 2:
                both.set()
            both.wait(0.3)
            return n
    workers = session_host.ReleaseWorkers(Pool())
    workers.outstanding = Counted({f"held-{i}": object() for i in range(session_host.RELEASE_JOBS_MAX - 1)})
    threads = [threading.Thread(target=workers.submit, args=(f"launch-{i}", lambda: shimlaunch.RELEASED),
                                daemon=True) for i in range(2)]
    threads[0].start()
    threads[1].start()
    for t in threads:
        t.join(WAIT)
    assert len(taken) <= 1 and dict.__len__(workers.outstanding) <= session_host.RELEASE_JOBS_MAX, \
        (len(taken), dict.__len__(workers.outstanding))


def test_review_f3_the_watch_only_tries_the_slots_lock(world, tmp_path):
    """(C3-2b-4c, Sol's review F3) The release slots' lock is held by another thread. A submission with `wait` False
    returns at once, nothing taken. A running supervised CLI is stopped by the node's shutdown (`signal`): while the
    lock is held, every post-KILL look (`unproved`, its step `sup_shutdown_step`) returns at once and hands nothing
    over. Once the lock is let go, a look hands its release over and it completes."""
    workers = session_host.ReleaseWorkers(None)
    with workers._slots:
        started = time.monotonic()
        workers.submit("launch-x", lambda: shimlaunch.RELEASED, wait=False)
        assert time.monotonic() - started < 0.5 and workers.outstanding == {}
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        with w.host.releasers._slots:
            w.runner.signal()
            assert wait_for(lambda: la.handle.shim_poll() is not None), "its CLI went on its TERM"
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                t = threading.Thread(target=w.runner.unproved, args=(0.1,), daemon=True)
                t.start()
                t.join(1.0)
                assert not t.is_alive(), "the watch's step waited for the slots' lock"
                assert la.launch_id not in w.host.releasers.outstanding and not la.removed
                time.sleep(0.05)
        assert wait_for(lambda: not w.runner.unproved(0.1)), "handed over once the lock was let go"
        assert la.removed
        w.runner.kill()
        w.runner.shutdown()
    finally:
        hold.write_text("")


def test_review_f3_the_watch_only_tries_the_slots_lock_for_a_parked_launch(rsup):
    """(C3-2b-4c, Sol's review F3) As sd8, a launch parked during the shutdown, its shim over. While the release slots'
    lock is held by another thread, every post-KILL look returns at once and hands nothing over; once let go, a look
    hands its release over and the launch is released."""
    runner = rsup.runner
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    runner.signal()
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    assert la in rsup.owners.parked() and la.lifecycle == shimlaunch.Launch.ABANDONED, "given up owned"
    assert wait_for(lambda: la.handle.shim_poll() is not None)
    with runner.host.releasers._slots:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            look = threading.Thread(target=runner.unproved, args=(0.1,), daemon=True)
            look.start()
            look.join(1.0)
            assert not look.is_alive(), "the watch's step waited for the slots' lock"
            assert la.launch_id not in runner.host.releasers.outstanding
            assert la.lifecycle == shimlaunch.Launch.ABANDONED
            time.sleep(0.05)
    assert wait_for(lambda: not runner.unproved(0.1)), "released once the lock was let go"
    assert la.lifecycle == shimlaunch.Launch.RELEASED
    runner.shutdown()


def test_q2_a_sweeps_hung_journal_sync_never_stalls_the_loop(rsup, monkeypatch):
    """(C3-2b-4c, Q2) A supervised start given up while GO was in flight (its session closed): parked, ABANDONED, its
    writer closed, its shim ends. Its release, the sweep's, BLOCKS in the journal removal: on a worker. The loop's launch
    phase returns at once meanwhile; once the removal completes the launch is released (unparked)."""
    runner, host = rsup.runner, rsup.runner.host
    sid, la, t, errors = blocked_in_go(rsup)
    with runner.lock:
        host.close(sid)
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [] and la in rsup.owners.parked(), errors
    assert wait_for(lambda: la.handle.shim_poll() is not None), "its supervisor stopped it"
    gate, inside, real = threading.Event(), threading.Event(), rsup.journal.remove

    def remove(launch_id):
        inside.set()
        assert gate.wait(WAIT * 2)
        return real(launch_id)
    monkeypatch.setattr(rsup.journal, "remove", remove)
    try:
        assert wait_for(lambda: (runner._launch_phase(), inside.is_set())[1]), "the sweep's removal hangs, on a worker"
        phase = threading.Thread(target=runner._launch_phase, daemon=True)
        phase.start()
        phase.join(1.0)
        assert not phase.is_alive(), "the launch phase never waited for the sync"
        assert la.lifecycle == shimlaunch.Launch.ABANDONED, "not released while its removal hangs"
        gate.set()
        assert wait_for(lambda: (runner._launch_phase(), la.lifecycle == shimlaunch.Launch.RELEASED)[1])
        assert la not in rsup.owners.parked() and la.launch_id not in rsup.ids()
    finally:
        gate.set()


def test_q2_the_watch_counts_a_completed_release_job_as_proved_before_stop_all_lifts_it(world, tmp_path):
    """(C3-2b-4c, Q2) A running supervised CLI, stopped by the node's shutdown (`signal`). Its release job, handed over by
    the watch, completes on a worker (its record removed; its entry still fenced). From then on the post-KILL look counts
    it PROVED (`unproved` False), with the launch still attached and not lifted; `stop_all` lifts and detaches it."""
    w = world
    hold = tmp_path / "hold"
    w.send(f"hold {hold}")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.begun), "its turn runs"
        w.runner.signal()
        assert wait_for(lambda: not w.runner.unproved(0.1)), "proved once its release job completed"
        assert la.removed and la.lifecycle != shimlaunch.Launch.RELEASED and w.s.launch is la, "not lifted yet"
        assert w.host.groups.blocked(w.s.cwd), "still fenced"
        io = la.handle.piped_io
        assert io is not None and not io._stdout.closed, "the view's pipes open while it is attached"
        w.runner.kill()
        w.runner.shutdown()
        assert la.lifecycle == shimlaunch.Launch.RELEASED and w.s.launch is None, "lifted and detached by stop_all"
        # (Sol's review of C3-2b-4c, F1) after the lift's registry transition, its I/O: the view's pipe ends closed
        assert (io._stdout is None or io._stdout.closed) and (io._stdin is None or io._stdin.closed), \
            "the released view's pipes closed by stop_all"
    finally:
        hold.write_text("")


def test_q2_a_hung_journal_sync_never_keeps_the_hub_waiting(rsup, tmp_path, monkeypatch):
    """(C3-2b-4c, Q2) Through a real hub. A supervised CLI crashes mid-turn (its turn failed with its own exit) and m2
    waits behind it; its release job's journal removal HANGS on a worker. Meanwhile an ordinary sibling completes a turn
    and the hub shows it done; the supervised launch stays attached and fenced, and m2 is never started. At the deadline
    the session is ended HELD (`PROOF_EXPIRED_UNREMOVED`), and the hub receives the end and m2's outcome while the sync
    still hangs. When it completes, the release is applied, the session staying ended: nothing reopens or respawns."""
    from agent_comms import hosted
    from test_hosted_sessions import P2, msg, start
    from test_session_host import init, result
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    host.proof_deadline = 1.5
    gate, inside, real = threading.Event(), threading.Event(), rsup.journal.remove

    def remove(launch_id):
        inside.set()
        assert gate.wait(WAIT * 2)
        return real(launch_id)
    monkeypatch.setattr(rsup.journal, "remove", remove)
    sib = start(senv, "sibling", project=P2)["session_id"]
    sid = start(senv, "crash")["session_id"]
    rsup.chosen.add(sid)
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sid].launch is not None
                                 and host.sessions[sib].in_flight is not None)[1])
        s = host.sessions[sid]
        la = s.launch
        r = senv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "two"})
        assert r.status_code == 200, r.text
        assert wait_for(lambda: (runner.pass_once(), inside.is_set())[1]), "its release's removal hangs on a worker"
        [child] = rsup.spawner.children
        child.emit(init(sib), result(sib, text="SIBLING"))
        assert wait_for(lambda: (runner.pass_once(), msg(senv, sib, 1)["state"] == "done")[1]), \
            "the sibling's turn reached the hub meanwhile"
        assert s.launch is la and host.groups.blocked(s.cwd) and s.attempt is None, "fenced, attached, m2 not started"
        first = s.sup_over_since
        assert wait_for(lambda: (runner.pass_once(), runner.clock() - first >= host.proof_deadline)[1], WAIT, 0.02)
        runner.enforce_deadlines()

        def answered():
            m = {x["n"]: x for x in hosted._messages(senv.board.conn, sid)}
            return m[1]["state"] == "failed" and m.get(2, {}).get("state") == "failed"
        assert wait_for(lambda: (runner.pass_once(), answered())[1]), "the hub has every outcome"
        m = {x["n"]: x for x in hosted._messages(senv.board.conn, sid)}
        assert "code 3" in m[1]["detail"], m[1]
        assert m[2]["detail"] == f"session ended: {SessionHost.PROOF_EXPIRED_UNREMOVED}"[:300], m[2]
        assert hosted._session(senv.board.conn, sid)["state"] == "ended" and not gate.is_set()
        gate.set()
        assert wait_for(lambda: (runner.pass_once(), s.launch is None)[1]), "the late release applied"
        assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in rsup.ids()
        assert s.ended and s.attempt is None, "still ended; nothing respawned"
    finally:
        gate.set()


@pytest.mark.parametrize("sync", ["completes-in-the-watch", "completes-after-the-exit"])
def test_q2_a_release_job_blocked_in_its_sync_crosses_the_shutdown_once(world, tmp_path, monkeypatch, sync):
    """(C3-2b-4c, Q2; Sol's #3) The CLI exits by itself (its group empty) and the loop hands its release job to a worker,
    which BLOCKS in the journal removal. The node shuts down: its watch asks the same launch's release and the job is
    NOT duplicated (one job per launch, whoever asks). The shutdown stays within its budget. Completed during the
    watch: the launch counts as proved and `stop_all` lifts and detaches it. Completed only after the shutdown: it was
    unproved at exit (record and fence retained); the late completion removes the record after its genuine proof."""
    w = world
    gate, inside, real = threading.Event(), threading.Event(), w.sup.journal.remove
    jobs, real_remove = [], shimlaunch.remove_record

    def remove(launch_id):
        inside.set()
        assert gate.wait(WAIT * 2)
        return real(launch_id)

    def remove_record(*a, **k):
        jobs.append(1)
        return real_remove(*a, **k)
    monkeypatch.setattr(w.sup.journal, "remove", remove)
    monkeypatch.setattr(shimlaunch, "remove_record", remove_record)
    w.send("one exit-after 0.2")
    la = attached(w)
    try:
        assert w.until(lambda: inside.is_set()), "the loop's release job blocks in its removal, on a worker"
        hook = (lambda: threading.Timer(0.5, gate.set).start()) if sync == "completes-in-the-watch" else None
        took = _node_shutdown(w.runner, w.host.kill_grace, after_signal=hook)
        assert took < _shutdown_budget(w.host.kill_grace), took
        assert len(jobs) == 1, ("one job for the launch, across the loop and the watch", len(jobs))
        if sync == "completes-in-the-watch":
            assert la.lifecycle == shimlaunch.Launch.RELEASED and w.s.launch is None, "proved; lifted and detached"
            assert la.launch_id not in w.sup.ids()
        else:
            assert w.s.launch is la and la.launch_id in w.sup.ids() and w.host.groups.blocked(w.s.cwd), "retained"
            gate.set()
            assert wait_for(lambda: la.removed), "the late completion, on its genuine proof"
            assert la.launch_id not in w.sup.ids() and len(jobs) == 1
    finally:
        gate.set()


# ---------------------------------------------------------------- C3-2b-4c, Q3: end-to-end pins


def test_q3_a_full_command_pipe_during_a_stop_through_the_runner_and_the_hub(rsup, tmp_path):
    """(C3-2b-4c, Q3; Sol's #4) Through the real runner and hub: a supervised turn runs beside an ordinary sibling's. The
    supervisor is paused and its command pipe filled; the turn is cancelled: its stop COMMITS (fenced, stdin cut off)
    and its TERM is PENDING. The loop's passes go on, fast, the TERM still owed, and the sibling's turn reaches the hub
    meanwhile. Once the supervisor reads again, a pass's retry QUEUES the TERM; the CLI stops through its supervisor,
    the launch is released on its proof, and the hub shows the turn failed once with the cancel's reason."""
    from test_hosted_sessions import P2, msg, start
    from test_session_host import init, result
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "hold"
    sib = start(senv, "sibling", project=P2)["session_id"]
    sid = start(senv, f"hold {hold}")["session_id"]
    rsup.chosen.add(sid)
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[sid].supervised
                                 and host.sessions[sid].in_flight is not None
                                 and host.sessions[sib].in_flight is not None)[1])
        s = host.sessions[sid]
        la = s.launch
        la.handle._kill_shim(signal.SIGSTOP)
        try:
            while la.handle.commands.term() == shimchild.QUEUED:     # (the pipe filled: the shim reads them later)
                pass
            with runner.lock:
                runner._emit(host.cancel(sid, "1", "cancelled by the test"))
            assert s.stopping_since is not None and s.child.cut and s.sup_cmd == "TERM", "committed; TERM pending"
            [child] = rsup.spawner.children
            child.emit(init(sib), result(sib, text="SIBLING"))
            slowest = 0.0

            def timed_pass():
                nonlocal slowest
                t0 = time.monotonic()
                runner.pass_once()
                slowest = max(slowest, time.monotonic() - t0)
            assert wait_for(lambda: (timed_pass(), msg(senv, sib, 1)["state"] == "done")[1]), "the sibling reported"
            assert slowest < 1.0 and s.sup_cmd == "TERM", ("the loop never waited; TERM still owed", slowest)
        finally:
            la.handle._kill_shim(signal.SIGCONT)
        assert wait_for(lambda: (runner.pass_once(), s.sup_cmd is None)[1]), "a pass's retry queued the TERM"
        assert wait_for(lambda: (runner.pass_once(), s.launch is None)[1]), "stopped, proved and released"
        assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in rsup.ids()
        m = msg(senv, sid, 1)
        assert m["state"] == "failed" and m["detail"] == "cancelled by the test", m
    finally:
        hold.write_text("")


def test_q3_a_closed_command_channel_racing_a_valid_proof_releases_on_the_proof(world):
    """(C3-2b-4c, Q3; Sol's #4) The CLI crashes mid-turn and its supervisor proves the group empty (a genuine marker),
    before the proof phase has applied anything. The turn is cancelled then: the stop commits and its TERM answers
    CLOSED (the channel gone with the shim), which starts the proof deadline and proves nothing. The proof phase then
    applies the exit and its VALID proof: the launch is RELEASED on it (never HELD), the record removed, and the turn
    is settled once, with the cancel's reason."""
    w = world
    w.send("crash")
    la = attached(w)

    def tick_only():
        with w.runner.lock:
            w.runner._emit(w.host.tick())
    assert wait_for(lambda: (tick_only(), w.s.in_flight is not None)[1]), "the turn written (no proof phase yet)"
    assert wait_for(lambda: la.handle._pump() and la.handle._observe() is not None), "its CLI and shim are gone"
    assert w.s.sup_seen is None, "nothing applied yet"
    w.s.sup_commands = shimchild.ShimCommands(lambda word: shimchild.CLOSED)
    with w.runner.lock:
        w.runner._emit(w.host.cancel(SID, "1", "cancelled by the test"))
    assert w.s.stopping_since is not None and w.s.sup_cmd is None and w.s.sup_over_since is not None, "CLOSED"
    assert w.until(lambda: w.s.launch is None), "applied: released on the proof"
    assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in w.sup.ids()
    assert w.host.groups.state(la.token) is None and not w.host.groups.blocked(w.s.cwd), "never held"
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and ends[0]["detail"] == "cancelled by the test", ends


# ---------------------------------------------------------------- C3-2b-4c, Q1: a CLI that exits by itself


def _count_commands(s):
    """Each command the node asks of this launch's supervisor, with when it was asked (`ShimCommands`)."""
    asked, real = [], s.sup_commands

    class Counting:
        def term(self):
            answer = real.term()
            asked.append(("TERM", time.monotonic(), answer))
            return answer

        def kill(self):
            answer = real.kill()
            asked.append(("KILL", time.monotonic(), answer))
            return answer
    s.sup_commands = Counting()
    return asked


def test_q1_a_cli_that_exits_leaving_a_member_that_ignores_term_is_cleaned_up_by_command_once(world, tmp_path):
    """(C3-2b-4c, Q1) A supervised CLI answers its turn natively and then EXITS BY ITSELF, leaving a member of its group
    that IGNORES SIGTERM: its supervisor runs on. Once the exit is settled (the turn's natural outcome stands), the node
    asks ONE stop by command: TERM, then KILL a full grace later. The member is gone no sooner than a grace after the
    TERM; the shim's end is proved and the launch released; a message queued meanwhile (never failed) runs in the next
    process."""
    w = world
    gone, quit_ = tmp_path / "member-go", tmp_path / "quit"
    w.send(f"one stubborn-member {gone} exit-on {quit_}")
    la = attached(w)
    asked = _count_commands(w.s)
    try:
        assert w.until(lambda: w.reported("turn_ended", 1)), "its turn answered natively"
        quit_.write_text("")
        assert w.until(lambda: w.s.child.over and w.s.sup_settled), "the exit applied and settled"
        w.send("two")       # (queued behind the attached launch: nothing is written to an over CLI)
        assert w.until(lambda: la.handle.shim_poll() is not None), "the member gone: the supervisor ended"
        ended = time.monotonic()
        terms = [a for a in asked if a[0] == "TERM"]
        kills = [a for a in asked if a[0] == "KILL"]
        assert len(terms) == 1 and len(kills) == 1, ("one stop: one TERM, one KILL", asked)
        assert ended - terms[0][1] >= w.host.kill_grace - 0.1, ("a full grace after the TERM", ended - terms[0][1])
        assert w.until(lambda: w.reported("turn_ended", 2)), "the queued message ran after the release"
        assert la.lifecycle == shimlaunch.Launch.RELEASED and la.launch_id not in w.sup.ids(), "proved, released"
        ones, twos = w.reported("turn_ended", 1), w.reported("turn_ended", 2)
        assert len(ones) == 1 and ones[0]["ok"] and len(twos) == 1 and twos[0]["ok"], (ones, twos)
        assert w.s.launch is not la, "the queued message ran in a new process"
    finally:
        gone.write_text("")


def test_q1_a_cli_exiting_mid_turn_keeps_its_natural_outcome_before_the_cleanup(world, tmp_path):
    """(C3-2b-4c, Q1; Sol's #1) The CLI exits by itself in the middle of its turn, leaving a member of its group. The
    natural-exit bookkeeping is made FIRST: the turn fails once with the process's own exit ("the process exited ...
    before the turn ended"), as main's reap fails it. Only then is the cleanup stop committed: no stop clock was set
    while the turn was settled, and the stop fails nothing else."""
    w = world
    go = tmp_path / "member-go"
    w.send(f"crash leave-member {go}")
    la = attached(w)
    try:
        assert w.until(lambda: w.s.sup_settled and w.s.sup_cleanup), "settled, then cleaned up"
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and not ends[0]["ok"], ends
        assert ends[0]["detail"].startswith("the process exited (code 3)"), ends[0]["detail"]
        assert w.until(lambda: la.lifecycle == shimlaunch.Launch.RELEASED), "the member stopped on TERM: released"
        assert len(w.reported("turn_ended", 1)) == 1, "nothing settled twice"
    finally:
        go.write_text("")


def test_q1_one_cleanup_stop_across_repeated_observations_and_a_settlement_retry(world, tmp_path, monkeypatch):
    """(C3-2b-4c, Q1; Sol's #1) The CLI exits by itself after its turn, leaving a member. Its settlement RAISES on the
    first pass (`_went_by_itself`): no cleanup stop is committed while the exit is unsettled. The next pass settles it
    and commits the stop, once; every later pass observing the same exit (until its release) asks nothing more."""
    w = world
    go = tmp_path / "member-go"
    w.send(f"one leave-member {go} exit-after 0.2")
    la = attached(w)
    asked = _count_commands(w.s)
    real, calls, real_stop, stops = w.host._went_by_itself, [], w.host._sup_stop, []

    def went(*a, **kw):
        calls.append((w.s.stopping_since, w.s.sup_cleanup))
        if len(calls) == 1:
            raise RuntimeError("a settlement that fails once")
        return real(*a, **kw)

    def stop(s, now):
        stops.append(s.sup_settled)
        return real_stop(s, now)
    monkeypatch.setattr(w.host, "_went_by_itself", went)
    monkeypatch.setattr(w.host, "_sup_stop", stop)
    try:
        assert w.until(lambda: w.s.sup_settled and w.s.sup_cleanup), "settled on a retry, then cleaned up"
        assert len(calls) == 2 and calls == [(None, False), (None, False)], ("no stop before each try", calls)
        for _ in range(5):
            w.step()        # (the same exit observed again, until its release)
        assert stops == [True], ("one stop, asked only once settled", stops)
        assert w.until(lambda: la.lifecycle == shimlaunch.Launch.RELEASED), "released on its proof"
        assert [a[0] for a in asked] == ["TERM"], ("one stop, asked once", asked)
        ends = w.reported("turn_ended", 1)
        assert len(ends) == 1 and ends[0]["ok"], ends
    finally:
        go.write_text("")


# ---------------------------------------------------------------- PS1: the shared read path, the supervised golden


def test_ps1_golden_a_supervised_sessions_multi_frame_turns_are_reported_and_kept_as_on_main(world, request):
    """(PS1, the shared read path keeps a batch's unprocessed frames) When nothing raises, a supervised session's
    turns, their frames written together (a zero-turn notification, a compaction boundary and a second `init` before
    the result: one read through the supervisor's pipes, or more), are reported, kept in the transcript and saved
    exactly as on main. The recording (tests/fixtures/read_path_multiframe_main.json, key "supervised") was made by THIS
    test run against origin/main's package (0e84952), where it was missing. The host's per-turn message uuids (echoed
    by the stand-in) are normalized; nothing else. (PS1b, A2) A missing recording FAILS; one is written only with the
    explicit opt-in `--record-goldens` (conftest)."""
    import re
    from conftest import golden_compare
    golden_path = Path(__file__).resolve().parent / "fixtures" / "read_path_multiframe_main.json"
    uuid4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
    w = world
    first = w.send("hello notify-in reinit")
    attached(w)
    assert w.until(lambda: len(w.reported("turn_ended")) == 1)
    w.send("second notify-after")
    assert w.until(lambda: len(w.reported("turn_ended")) == 2)
    state = (w.sup.log_dir / session_host.STATE_FILE).read_text().replace(str(w.s.cwd), "<work>")
    got = {"reported": [e for _, e in w.runner.pending],
           "transcript": uuid4.sub("<uuid4>", w.host.transcript_path(SID).read_text()),
           "state": json.loads(state)}
    assert first == "1"
    golden_compare(request, golden_path, "supervised", json.loads(json.dumps(got, default=list)),
                   base="0e84952874f6c993eab601e1aed02e8263a8a5ee")     # (C3-3 T1: the commit it was recorded at)
