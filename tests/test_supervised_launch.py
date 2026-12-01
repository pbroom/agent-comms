"""Ownership C3-2b-3, B: hosted sessions started through the per-group supervisor in TWO PHASES, driven only by tests
through the session host's test-only seam (`SessionHost(supervision=...)`). DESIGN_NOTES "Ownership C3-2b-3".

The pass RESERVES one start attempt under the runner lock (`_reserve`); the loop thread launches it once it has let
the lock go (`run_attempt`: `shimlaunch.launch`, the journal's syncs and GO); under the lock again the attempt is
re-checked and the launch STORED on the session, then accepted (`attach_attempts`), or given up off the lock
(`give_up`), and the abandoned launches are released on their proof (`sweep`). Close, cancel, shutdown and the
watchdog WITHDRAW an attempt under the lock at any point; the GO boundary (`proceed`) honours it. Every route an
attached supervised process would need next (its reads, its stops) is C3-2b-4's and FAILS CLOSED here
(`SupervisedRouteUnfinished`), never through a numeric signal or probe.

REAL processes and REAL signals (macOS): the shims are this test's own children, through `shimlaunch.launch`; the CLI
is tests/stand_in_claude.py installed as `claude`. Nothing is signalled but through its own handle (and by the shims,
which signal only their own groups). Every wait is bounded; every shim is let go (its writer closed) and reaped
through its handle at the end."""
from __future__ import annotations

import ast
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
from agent_comms.dispatch import DispatchConfig, SessionsConfig   # noqa: E402
from agent_comms.node_sessions import SessionRunner   # noqa: E402
from agent_comms.session_host import SessionHost, Supervision, SupervisedRouteUnfinished   # noqa: E402

from conftest import PROJECT   # noqa: E402
from test_dispatch import FakeSpawner   # noqa: E402
from test_session_host import SHIPPED, FakeSessionChild   # noqa: E402

SID = "5b0c1f2e-7a6d-4e3b-9c8a-1d2e3f4a5b6c"
SIB = "b66694f5-8c10-476a-ba2f-489c99218ed7"
WAIT = 20.0
ROOT = Path(__file__).resolve().parents[1]
HELD, LIVE, STOPPING, PROVISIONAL = (node_groups.Groups.HELD, node_groups.Groups.LIVE, node_groups.Groups.STOPPING,
                                     node_groups.Groups.PROVISIONAL)


def wait_for(pred, timeout: float = WAIT, step: float = 0.01):
    deadline = time.monotonic() + timeout
    while True:
        v = pred()
        if v or time.monotonic() >= deadline:
            return v
        time.sleep(step)


def install_stand_in(directory: Path, pad: int = 0) -> list[str]:
    """The stand-in, as an executable named `claude` (the adapter goes by that name); `pad` bytes of one more argument
    make the GO frame larger than a pipe holds."""
    exe = directory / "claude"
    directory.mkdir(parents=True, exist_ok=True)
    exe.write_text(f"#!{sys.executable}\n" + (ROOT / "tests" / "stand_in_claude.py").read_text())
    exe.chmod(0o700)
    return [str(exe)] + SHIPPED[1:] + (["--append-system-prompt", "x" * pad] if pad else [])


class Sup:
    """One node's supervised-start world: a journal, owners, a private marker directory, and the test's hooks at
    `shimlaunch.launch`'s pauses (`at[step](launch)`). `launches()`: every launch it saw, for the cleanup."""

    def __init__(self, tmp: Path, select=None):
        self.tmp = tmp
        self.log_dir = tmp / "node-logs"
        self.journal = shimjournal.journal_for(self.log_dir)
        self.owners = shimlaunch.Owners()
        self.markers = shimchild.make_marker_dir(str(tmp / "markers"))
        self.at: dict = {}
        self.seen: list = []
        self.supervision = Supervision(journal=self.journal, owners=self.owners, marker_dir=self.markers,
                                       select=select, go_timeout=WAIT, pause=self._pause)

    def _pause(self, step, launch):
        if launch not in self.seen:
            self.seen.append(launch)
        hook = self.at.get(step)
        if hook is not None:
            hook(launch)

    def ids(self):
        return [r.launch_id for r in self.journal.load()]

    def sweep_until_released(self, groups) -> None:
        """The proof phase's sweep, repeated (bounded) until every parked launch is released on its proof."""
        assert wait_for(lambda: (shimlaunch.sweep_abandoned(groups, self.journal, self.owners),
                                 self.owners.parked() == [])[1]), [la.lifecycle for la in self.owners.parked()]

    def cleanup(self) -> None:
        for la in self.seen:
            h = la.handle
            if h is None:
                continue
            try:
                h._kill_shim(signal.SIGCONT)
            except OSError:
                pass
            if h.shim_poll() is None:
                h.close_commands()
                if not wait_for(lambda: h.shim_poll() is not None, 15):
                    h._kill_shim()
            wait_for(lambda: h.shim_poll() is not None, 10)
            h.close()
        # (Review round 4) every session host the test built: the transcripts of sessions it still holds (a raw
        # descriptor each, closed by the host only when a process is released or reaped, never by the collector)
        for host in getattr(self, "hosts", ()):
            for s in list(host.sessions.values()):
                if s.transcript_fd is not None:
                    try:
                        os.close(s.transcript_fd)
                    except OSError:
                        pass
                    s.transcript_fd = None

    def record_hosts(self, monkeypatch) -> None:
        """(Review round 4) Record every SessionHost built during the test, for `cleanup`."""
        self.hosts = []
        real_init = SessionHost.__init__

        def init(host, *a, **k):
            real_init(host, *a, **k)
            self.hosts.append(host)
        monkeypatch.setattr(SessionHost, "__init__", init)


@pytest.fixture
def sup(tmp_path, monkeypatch):
    s = Sup(tmp_path)
    s.record_hosts(monkeypatch)
    try:
        yield s
    finally:
        s.cleanup()


def host_config(tmp: Path, template: list[str], kill_grace: float = 1) -> DispatchConfig:
    work = tmp / "checkout"
    work.mkdir(exist_ok=True)
    return DispatchConfig.from_dict({"runners": {"claude-code": template}, "worktrees": {PROJECT: str(work)},
                                     "timeout_minutes": 30, "kill_grace_seconds": kill_grace})


@pytest.fixture
def hsup(sup, tmp_path):
    """A real SessionHost through the seam, its CLI the stand-in (no FakeSpawner: nothing unsupervised starts)."""
    sup.config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.host = SessionHost(sup.config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    sup.host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    return sup


def reserve(hsup, *messages):
    for i, text in enumerate(messages or ("hello",), 1):
        hsup.host.send(SID, text, message_id=str(i))
    hsup.host.tick()
    s = hsup.host.sessions[SID]
    assert s.attempt is not None and s.child is None, "reserved, nothing started under the lock"
    return s


# ---------------------------------------------------------------- B.1 to B.4: reserve, launch off the lock, attach


def test_a_supervised_start_is_reserved_launched_off_the_lock_then_stored_and_accepted(hsup, monkeypatch):
    """B.1 to B.4, the whole first start: the pass reserves (nothing launched, nothing recorded, no entry; the session
    is "starting"); the launch happens apart from the pass (its record durable, its entry PROVISIONAL, parked in
    Owners); the attach STORES it on the session first and only then accepts it: LIVE, the session's own (unparked),
    the session's process is its narrow view (and `abandon` refuses it: an accepted launch is its receiver's to stop).
    (C3-2b-3b) The next pass writes the message to it, through the view."""
    host = hsup.host
    stored_at_accept = []
    real_accept = shimlaunch.Launch.accept

    def accept(self, groups, pause=None):
        stored_at_accept.append(host.sessions[SID].launch is self and host.sessions[SID].supervised)
        return real_accept(self, groups, pause)
    monkeypatch.setattr(shimlaunch.Launch, "accept", accept)
    s = reserve(hsup)
    assert s.state == "starting" and hsup.ids() == [] and host.groups.entries == {} and hsup.seen == []
    host.tick()
    [a] = host.reserved_attempts()
    assert host.reserved_attempts() == [], "taken once"
    host.run_attempt(a)
    la = a.launch
    assert la.outcome == shimlaunch.STARTED and a.go_begun and a.withdrawn() is None
    assert hsup.ids() == [la.launch_id] and host.groups.state(la.token) == PROVISIONAL
    assert hsup.owners.parked() == [la], "owned from the return until it is accepted"
    assert host.attach_attempts() == []
    assert isinstance(s.child, session_host.SupervisedView) and s.child.pid is None
    assert s.launch is la and s.supervised and s.attempt is None
    assert (s.group_token, s.group_key) == (la.token, la.key)
    assert host.groups.state(la.token) == LIVE and hsup.owners.parked() == []
    assert stored_at_accept == [True], "stored where every stop and shutdown path finds it, THEN accepted"
    assert s.proc_start == la.record.shim_start and s.proc_start is not None
    assert shimlaunch.abandon(host.groups, la) is False and host.groups.state(la.token) == LIVE
    assert la.handle._cmd is not None, "nothing was let go"
    events = host.tick()
    assert [(e.kind, e.message_id) for e in events] == [("delivered", "1")] and s.in_flight is not None, events


def test_a_second_message_during_a_pending_start_waits_in_the_inbox_and_starts_nothing_more(hsup):
    """B.1: while the start is pending, `tick` neither starts another process for the session nor writes to it; a
    second message waits in the inbox behind the first, exactly as behind a process that is starting. One launch
    only, then both messages still in order once it is attached."""
    host = hsup.host
    s = reserve(hsup)
    host.send(SID, "second", message_id="2")
    for _ in range(3):
        host.tick()
    assert len(host._attempts) == 1 and [m.id for m in s.inbox] == ["1", "2"] and s.child is None
    [a] = host.reserved_attempts()
    host.run_attempt(a)
    assert host.attach_attempts() == [] and s.launch is a.launch and s.supervised
    assert [m.id for m in s.inbox] == ["1", "2"] and len(hsup.ids()) == 1 and len(hsup.seen) == 1


def test_a_pending_start_holds_its_slot(sup, tmp_path):
    """B.1: with `max_live` = 1, a session whose supervised start is pending holds the one slot, as the process it
    starts will: another session's message waits (no second start is reserved), and nothing idle is stopped for it."""
    d = {"runners": {"claude-code": install_stand_in(tmp_path / "bin")}, "worktrees": {PROJECT: str(tmp_path)},
         "timeout_minutes": 30, "kill_grace_seconds": 1, "sessions": {"enabled": True, "max_live": 1}}
    config = DispatchConfig.from_dict(d)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    SessionRunner(None, config, sup.log_dir, host=host)        # (it sets the host's admission: its slots)
    for sid in (SID, SIB):
        host.open(sid, agent="claude", runtime="claude-code", project=PROJECT)
    host.send(SID, "first", message_id="1")
    host.tick()
    assert host.sessions[SID].attempt is not None
    host.send(SIB, "second", message_id="1")
    for _ in range(2):
        host.tick()
    assert host.sessions[SIB].attempt is None and len(host._attempts) == 1, "its slot is taken by the pending start"


# ---------------------------------------------------------------- B.3: withdrawn at each point, never attached


POINTS = ["reserved", "started", "committed", "go", "went", "returned"]
BEFORE_GO = {"reserved", "started", "committed", "go"}


@pytest.mark.parametrize("action", ["close", "cancel", "shutdown", "reopened"])
@pytest.mark.parametrize("point", POINTS)
def test_a_start_withdrawn_at_each_point_is_never_attached_and_ends_owned(hsup, point, action):
    """B.3 and B.4: a close, a cancel of its turn, a shutdown, or the session closed, forgotten and opened again (a
    new incarnation), at each point from the reserve to the store: before the shim exists, after it started, after the
    commit, at the GO boundary (before GO), after GO went, and after the launch returned. Before GO: nothing is ever
    started (no launch at all, or WITHDRAWN: no byte of GO; the shim's never-started proof). From GO on: the launch is
    never attached and never accepted (never LIVE); it is given up off the lock (fenced STOPPING, its writer closed,
    ABANDONED, owned by `Owners`, the attempt recorded it), and the shim stops its CLI. In every case the session has
    no process and the sweep then releases everything on its proof: no record, no entry, no owner left."""
    host = hsup.host
    confirmed = []
    real_confirm = host.groups.confirm_live
    host.groups.confirm_live = lambda token: (confirmed.append(token), real_confirm(token))[1]
    s = reserve(hsup)

    def act(*_):
        if action == "close":
            host.close(SID)
        elif action == "cancel":
            host.cancel(SID, "1", "cancelled by its sender")
        elif action == "shutdown":
            host.stop_all()
        else:
            host.close(SID)
            host.forget(SID)
            host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
    if point == "reserved":
        act()
    elif point != "returned":
        hsup.at[point] = act
    [a] = host.reserved_attempts()
    host.run_attempt(a)
    if point == "returned":
        act()
    assert a.withdrawn() is not None
    give_up = host.attach_attempts()
    host.give_up(give_up)
    now = host.sessions[SID]
    assert now.child is None and now.launch is None and now.attempt is None and confirmed == []
    if point == "reserved":
        assert a.launch is None and hsup.seen == [], "withdrawn before it began: nothing launched"
    elif point in BEFORE_GO:
        la = a.launch
        assert la.outcome == shimlaunch.WITHDRAWN and not la.handle.went and give_up == []
        assert la in hsup.owners.parked() and la.lifecycle == shimlaunch.Launch.ABANDONED
        assert wait_for(lambda: la.handle.shim_poll() is not None) and la.handle.shim_poll() == groupshim.EXIT_NOGO
    else:
        la = a.launch
        assert la.outcome == shimlaunch.STARTED and give_up == [la] and a.go_begun
        assert la in hsup.owners.parked() and la.lifecycle == shimlaunch.Launch.ABANDONED, "owned when given up"
        assert host.groups.state(la.token) == STOPPING and host.groups.blocked(now.cwd), "fenced"
        assert wait_for(lambda: la.handle.shim_poll() is not None) and la.handle.shim_poll() == groupshim.EXIT_EMPTY
    hsup.sweep_until_released(host.groups)
    assert hsup.ids() == [] and host.groups.entries == {} and not host.groups.blocked(now.cwd)
    if action == "cancel":
        assert list(now.inbox) == []
    elif action == "shutdown":
        assert [m.id for m in now.inbox] == ["1"], "the message waits for the next node process"


# ---------------------------------------------------------------- B.4: accept refused or raising


@pytest.mark.parametrize("how", ["refused", "raised-before-live", "raised-after-live"])
def test_accept_refused_or_raising(hsup, monkeypatch, how):
    """B.4: the launch is STORED, then accepted. Refused (its entry was fenced meanwhile) or raised before the LIVE
    commit (`is_live` False): stopping: un-stored, given up (STOPPING, writer closed, owned), the message waits, the
    sweep releases it on its proof. Raised after the LIVE commit (`is_live` True): started, attached as normal.
    (C3-2b-3b Part 0.a) A refused or not-LIVE acceptance NEVER reaches main's "started" bookkeeping (`_started`: the
    session's process fields, the saved state file, the transcript), even though the attach's `finally` would un-store
    and give up a not-LIVE launch whatever `_attach` decided."""
    host = hsup.host
    s = reserve(hsup)
    [a] = host.reserved_attempts()
    host.run_attempt(a)
    la = a.launch
    started = []
    real_started = host._started
    host._started = lambda *args: (started.append(args), real_started(*args))[1]
    real_accept = shimlaunch.Launch.accept
    if how == "refused":
        host.groups.stopping(la.token)
    elif how == "raised-before-live":
        monkeypatch.setattr(shimlaunch.Launch, "accept", lambda self, groups, pause=None: 1 / 0)
    else:
        monkeypatch.setattr(shimlaunch.Launch, "accept",
                            lambda self, groups, pause=None: (real_accept(self, groups), 1 / 0)[1])
    give_up = host.attach_attempts()
    monkeypatch.undo()
    if how == "raised-after-live":
        assert give_up == [] and s.launch is la and s.supervised and host.groups.state(la.token) == LIVE
        assert len(started) == 1
        return
    assert give_up == [la] and s.child is None and s.launch is None and s.group_token is None
    assert started == [], "never main's started bookkeeping for a refused or not-LIVE acceptance"
    assert s.transcript_fd is None and s.proc_start is None and not host.transcript_path(SID).exists()
    state = host._state_path()
    assert not state.exists() or SID not in json.loads(state.read_text()), "never saved as a running process"
    assert [m.id for m in s.inbox] == ["1"], "the message waits"
    host.give_up(give_up)
    assert la in hsup.owners.parked() and host.groups.state(la.token) == STOPPING
    hsup.sweep_until_released(host.groups)
    assert hsup.ids() == [] and host.groups.entries == {}


# ---------------------------------------------------------------- the runner: nothing waits under its lock behind GO


@pytest.fixture
def rsup(tmp_path, monkeypatch):
    """A real SessionRunner against the test hub; sessions named in `chosen` are supervised, the rest get the test's
    fake processes (fake pids, never asked of the OS: a fake group probe and signaller)."""
    from test_hosted_sessions import node_config, session_env
    senv = session_env(tmp_path)
    chosen: set = set()
    (tmp_path / "sup").mkdir(exist_ok=True)
    sup = Sup(tmp_path / "sup", select=lambda s: s.session_id in chosen)
    sup.record_hosts(monkeypatch)
    sup.chosen, sup.senv = chosen, senv
    config = node_config(senv, runners={"claude-code": install_stand_in(tmp_path / "bin", pad=256 * 1024)},
                         kill_grace_seconds=1)
    sup.spawner = FakeSpawner(child=FakeSessionChild)
    sup.runner = SessionRunner(senv.laptop, config, tmp_path / "real-logs", long_poll=0, sync_seconds=0,
                               spawner=sup.spawner, supervision=sup.supervision, group_alive=lambda pid: False,
                               signal_group=lambda pid, sig: None, probe=lambda pid, start: "gone",
                               start_of=lambda pid: None)
    try:
        yield sup
    finally:
        sup.cleanup()


def blocked_in_go(rsup, text="b"):
    """A supervised session's pass, on its own thread, with its shim stopped (through its own handle) right after the
    commit and a GO frame larger than the pipe holds: the loop thread is blocked in GO, off the runner lock."""
    from test_hosted_sessions import start
    sid = start(rsup.senv, text)["session_id"]
    rsup.chosen.add(sid)
    stopped = []

    def committed(la):
        la.handle._kill_shim(signal.SIGSTOP)
        stopped.append(la)
    rsup.at["committed"] = committed
    errors = []
    t = threading.Thread(target=lambda: _run(rsup.runner.pass_once, errors), daemon=True)
    t.start()
    assert wait_for(lambda: stopped and stopped[0].handle._go_attempted), "GO is being written"
    assert t.is_alive() and not stopped[0].handle.went
    return sid, stopped[0], t, errors


def _run(fn, errors):
    try:
        fn()
    except BaseException as e:      # (reported by the test)
        errors.append(e)


def test_a_siblings_due_kill_is_served_on_time_while_a_launch_is_blocked_in_go(rsup):
    """B.5: an unsupervised sibling is being stopped (its process ignores TERM). A supervised session's launch is
    blocked in GO on the loop thread (its shim does not read). When the sibling's grace is over, the deadline watchdog
    takes the runner lock and sends the sibling its KILL at once: nothing waits under that lock behind GO. Then GO
    completes and the launch is attached and accepted."""
    from test_hosted_sessions import P2, start
    runner = rsup.runner
    sib = start(rsup.senv, "sibling", project=P2)["session_id"]
    runner.pass_once()
    [child] = rsup.spawner.children
    child.exits_on_terminate = False
    s_sib = runner.host.sessions[sib]
    sid, la, t, errors = blocked_in_go(rsup)
    with runner.lock:                       # (taken at once: the loop thread is in GO, off the lock)
        runner.host._stop(s_sib, runner.clock())
    stopped_at = s_sib.stopping_since
    assert stopped_at is not None and child.terminated == 1
    assert wait_for(lambda: runner.clock() - stopped_at >= runner.host.kill_grace, WAIT, 0.02)
    began = time.monotonic()
    runner.enforce_deadlines()
    took = time.monotonic() - began
    assert child.killed == 1 and took < 1.0, (child.killed, took)
    assert t.is_alive() and not la.handle.went, "GO was still blocked when the KILL went"
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    s = runner.host.sessions[sid]
    assert s.launch is la and s.supervised and runner.host.groups.state(la.token) == LIVE


def test_shutdown_returns_from_its_join_while_a_launch_is_blocked_and_the_launch_ends_owned_and_fenced(rsup):
    """B.5: the shutdown waits its one-second join for the loop thread, which is blocked in GO, then goes on without
    it: it withdraws the pending start under the runner lock and returns. The launch then completes, finds the node
    stopping, is never attached or accepted, and ends OWNED (found through `Owners`, ABANDONED) and FENCED (STOPPING,
    its record kept), its writer closed: the shim stops its CLI and proves the group gone, and the sweep releases it."""
    runner = rsup.runner
    sid, la, t, errors = blocked_in_go(rsup)
    host = runner.host
    given_up = []
    real_give_up = host.give_up

    def give_up(launches):
        real_give_up(launches)
        given_up.append((list(launches), rsup.owners.parked(), host.groups.state(la.token),
                         host.groups.blocked(la.cwd), rsup.ids()))
    host.give_up = give_up
    runner.thread = t
    began = time.monotonic()
    runner.shutdown()
    took = time.monotonic() - began
    assert 0.9 <= took < 10 and t.is_alive(), took
    s = host.sessions[sid]
    assert s.attempt is not None and s.attempt.withdrawn() == "shutdown"
    la.handle._kill_shim(signal.SIGCONT)
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    assert s.child is None and s.launch is None and s.attempt is None
    [(launches, parked, state, blocked, ids)] = given_up
    assert launches == [la] and la in parked, "owned: found through Owners"
    assert state == STOPPING and blocked and ids == [la.launch_id], "fenced, its record kept"
    assert la.lifecycle in (shimlaunch.Launch.ABANDONED, shimlaunch.Launch.RELEASED)
    assert wait_for(lambda: la.handle.shim_poll() is not None) and la.handle.shim_poll() == groupshim.EXIT_EMPTY
    rsup.sweep_until_released(runner.host.groups)
    assert rsup.ids() == [] and runner.host.groups.entries == {}


def test_the_watchdog_cancels_a_pending_start(rsup):
    """B.1 and B.5: past the node's self-stop deadline nothing starts: the deadline watchdog withdraws a pending
    supervised start under the runner lock (at once, while the loop thread is in the middle of the launch, off the
    lock), and the launch stops at the GO boundary: WITHDRAWN, nothing started, nothing attached; the message waits."""
    from test_hosted_sessions import start
    runner = rsup.runner
    sid = start(rsup.senv, "b")["session_id"]
    rsup.chosen.add(sid)
    inside, go_on = threading.Event(), threading.Event()
    rsup.at["started"] = lambda la: (inside.set(), go_on.wait(WAIT))
    errors = []
    t = threading.Thread(target=lambda: _run(runner.pass_once, errors), daemon=True)
    t.start()
    assert inside.wait(WAIT)
    real = runner._silent
    runner._silent = lambda now=None: True
    try:
        began = time.monotonic()
        runner.enforce_deadlines()
        assert time.monotonic() - began < 1.0
    finally:
        runner._silent = real
    s = runner.host.sessions[sid]
    assert s.attempt.withdrawn() == "self-stop"
    go_on.set()
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    [la] = rsup.seen
    assert la.outcome == shimlaunch.WITHDRAWN and not la.handle.went
    assert s.child is None and s.attempt is None and [m.id for m in s.inbox] != []
    rsup.sweep_until_released(runner.host.groups)


# ---------------------------------------------------------------- fail closed; no numeric signal or probe


def test_every_unfinished_route_fails_closed_and_no_numeric_signal_or_probe_reaches_a_supervised_process(
        sup, tmp_path, monkeypatch):
    """Until C3-2b-4, every route an attached supervised process would need next (its reads, its stops, the shutdown's
    steps and watch) raises SupervisedRouteUnfinished, LOUDLY and before anything of that session is changed.
    (C3-2b-4b-1, C3-2b-4b-2) Its stops are built now, by command, the node's shutdown's included: its steps and watch
    are taken through its supervisor, under the same tripwires. An
    unsupervised sibling is still served by the same calls (its TERM and KILL at shutdown). And across every one of
    those routes: the test's own thread (which drives them all) makes no `os.kill`/`os.killpg` and asks for no group
    listing at all; NO thread signals or probes any number of the supervised process (the shim's pid, the CLI's pid
    and process group, as its handle and journal record know them); the host's own group probe is never asked about
    them; and the supervised token is never asked `may_signal` nor vetoed. (Review round 3, G1: exact, not
    process-wide. A call from an unrelated thread about an unrelated pid, such as a watcher an earlier test left
    running, does not fail it. Every recorded call keeps its thread and a short stack, printed on failure.)"""
    me = threading.get_ident()
    calls: dict = {"kill": [], "killpg": [], "probe": [], "absent": [], "members": [], "may": [], "veto": [],
                   "signal_group": []}

    def record(kind, *args):
        t = threading.current_thread()
        stack = [f"{os.path.basename(f.filename)}:{f.lineno}" for f in traceback.extract_stack(limit=10)[:-2]]
        calls[kind].append((args, t.ident == me, t.name, stack))
        return args[0] if args else None
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    sup.supervision.select = lambda s: s.session_id == SID
    spawner = FakeSpawner(child=FakeSessionChild)
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1, spawner=spawner,
                       group_alive=lambda pid: (record("probe", pid), False)[1],
                       signal_group=lambda pid, sig: record("signal_group", pid, sig),
                       probe=lambda pid, start: (record("probe", pid), "gone")[1], start_of=lambda pid: None)
    for sid in (SID, SIB):
        host.open(sid, agent="claude", runtime="claude-code", project=PROJECT)
        host.send(sid, "hello", message_id="1")
    host.tick()
    [sib_child] = spawner.children
    sib_child.exits_on_terminate = False
    [a] = host.reserved_attempts()
    host.run_attempt(a)
    assert host.attach_attempts() == []
    la, s = a.launch, host.sessions[SID]
    assert s.supervised and not host.sessions[SIB].supervised
    assert wait_for(lambda: (la.handle._pump(), la.handle.cli_pid)[1]), "the CLI's pid, from its STARTED event"
    # the supervised process's numbers: the shim's pid (its handle, its journal record), the CLI's pid and its group
    # (it leads its own), and their negations (`kill(-pgid, ...)` signals a group)
    ours = {n for n in (la.handle.pid, la.record.shim_pid, la.handle.cli_pid) if n is not None}
    ours |= {-n for n in ours}
    real_kill, real_killpg = os.kill, os.killpg
    monkeypatch.setattr(os, "kill", lambda pid, sig: (record("kill", pid, sig), real_kill(pid, sig))[1])
    monkeypatch.setattr(os, "killpg", lambda pid, sig: (record("killpg", pid, sig), real_killpg(pid, sig))[1])
    monkeypatch.setattr(node_groups, "group_absent", lambda pgid: record("absent", pgid) and False)
    monkeypatch.setattr(node_groups, "group_members", lambda pgid: record("members", pgid) and None)
    real_may, real_veto = host.groups.may_signal, host.groups.veto
    host.groups.may_signal = lambda token: (record("may", token), real_may(token))[1]
    host.groups.veto = lambda token: (record("veto", token), real_veto(token))[1]
    runner = SessionRunner(None, config, sup.log_dir, host=host)
    assert [(e.kind, e.message_id) for e in host.tick() if e.session_id == SID] == [("delivered", "1")], \
        "(C3-2b-3b) its reads and writes are built: its turn is written through its view"
    # (C3-2b-4b-2) the shutdown's steps and watch are built now, by command, under the same tripwires: the sibling
    # gets main's TERM and KILL; the supervised CLI's stop is committed and its KILL owed through its supervisor; the
    # watch counts it unproved (never C1's numeric proof); `stop_all` fails its turn as an ordinary one's and keeps it
    # attached, its record and reservation retained
    runner.signal()
    assert sib_child.terminated == 1, "the sibling's TERM, as on main"
    assert s.stopping_since is not None and s.child.cut and host.groups.state(la.token) == node_groups.Groups.STOPPING
    runner.alive()
    runner.kill()
    assert sib_child.killed == 1, "the sibling's KILL, as on main"
    assert s.killed and s.sup_cmd is None, "the supervised KILL queued to its supervisor"
    assert runner.unproved(0.1) is True, "unproved until its release is applied"
    host.stop_all()
    assert host.sessions[SIB].child is None, "the sibling was shut down as on main"
    assert s.in_flight is None and s.launch is la and la.launch_id in sup.ids(), "its turn failed; its record retained"
    assert wait_for(lambda: la.handle.shim_poll() is not None), "the CLI stopped through its supervisor"
    monkeypatch.undo()
    mine = {k: [c for c in v if c[1]] for k, v in calls.items() if k in ("kill", "killpg", "absent", "members")}
    assert all(not v for v in mine.values()), f"a signal or a group listing from the test's own thread: {mine}"
    numbered = {k: [c for c in v if c[0] and c[0][0] in ours] for k, v in calls.items()
                if k in ("kill", "killpg", "absent", "members", "probe", "signal_group")}
    assert all(not v for v in numbered.values()), f"a supervised number signalled or probed: {numbered}"
    for kind in ("may", "veto"):
        assert all(c[0][0] != la.token for c in calls[kind]), (kind, calls[kind])
    others = [c for k in ("kill", "killpg") for c in calls[k] if not c[1]]
    if others:      # (allowed: another thread, another pid; said, so a leak stays visible)
        print("signals from other threads (not this test's, not its numbers):", others)
    state = json.loads((Path(sup.log_dir) / session_host.STATE_FILE).read_text())
    assert state[SID]["pid"] is None and state[SID]["proc_start"] is None, \
        "no shim pid in node-sessions.json: the legacy recovery signals a recorded pid by number"


def test_the_state_file_records_no_number_for_a_supervised_process_even_if_its_view_carried_one(hsup):
    """(Addendum to C3-2b-3b review round 1, M3) The legacy state file is pid-free for a supervised session through two
    nets: the narrow view has no process identity (`SupervisedView.pid` None: row "C3-2b-3b A the view has no process
    identity"), and `_save_state` records no pid for a supervised session whatever its child says. Since C3-2b-3b the
    first makes the second unobservable in a whole life, so the second is pinned here on its own: a view made to carry
    the shim's number is still saved with none (the legacy recovery signals a recorded pid by number)."""
    host = hsup.host
    s = reserve(hsup)
    [a] = host.reserved_attempts()
    host.run_attempt(a)
    assert host.attach_attempts() == [] and s.supervised
    s.child.pid = a.launch.handle.pid        # (this view only: a number it must never carry into the file)
    host._save_state()
    state = json.loads((Path(hsup.log_dir) / session_host.STATE_FILE).read_text())
    assert state[SID]["pid"] is None and state[SID]["proc_start"] is None, state[SID]


# ---------------------------------------------------------------- the seam is test-only


def test_production_builds_the_supervision_seam_in_one_place_and_only_the_key_selects_it():
    """(Ownership C3-2b-5, the switch; this pin said "no config key selects it" until the switch) Production reaches the
    seam through ONE construction point and ONE key: no call under agent_comms/ passes `supervision=`; `Supervision(`
    is built only in `session_host.node_supervision`, and that is called only by `SessionRunner.__init__` (where it
    builds its own host); `[dispatch.sessions] supervisor` is False when omitted, and only a boolean is accepted."""
    found, built, called = [], [], []
    for path in sorted((ROOT / "agent_comms").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for n in ast.walk(fn):
                if not isinstance(n, ast.Call):
                    continue
                name = ast.unparse(n.func).rsplit(".", 1)[-1]
                if name == "Supervision":
                    built.append((path.name, fn.name))
                if name == "node_supervision":
                    called.append((path.name, fn.name))
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and any(k.arg == "supervision" for k in n.keywords):
                found.append((path.name, n.lineno))
    assert found == [], found
    assert built == [("session_host.py", "node_supervision")], built
    assert called == [("node_sessions.py", "__init__")], called
    assert SessionsConfig.from_dict({}).supervisor is False
    assert SessionsConfig.from_dict({"supervisor": False}).supervisor is False
    assert SessionsConfig.from_dict({"supervisor": True}).supervisor is True
    for bad in ("true", 1, None):
        with pytest.raises(ValueError, match="supervisor must be true or false"):
            SessionsConfig.from_dict({"supervisor": bad})


# ---------------------------------------------------------------- review round 1


def _spy_confirm(groups):
    confirmed = []
    real = groups.confirm_live
    groups.confirm_live = lambda token: (confirmed.append(token), real(token))[1]
    return confirmed


def test_r1_shutdown_between_the_launch_and_its_attachment_refuses_the_attachment(rsup):
    """R1 (a pin: it passes on 16679a1 too, see the notes): the launch phase is held after the launch returned and
    before its attachment (off the runner lock). The shutdown's first step (`signal`) runs meanwhile: under the runner
    lock it publishes its decision (every pending start withdrawn) and only then enumerates what to stop, which holds
    no supervised process. Released, the launch phase re-checks under that same lock: the launch is never stored and
    never accepted; it is given up (owned through `Owners`, fenced, its writer closed). Nothing is attached after
    the enumeration, so the enumeration and the outcome agree."""
    from test_hosted_sessions import start
    runner, host = rsup.runner, rsup.runner.host
    confirmed = _spy_confirm(host.groups)
    sid = start(rsup.senv, "a")["session_id"]
    rsup.chosen.add(sid)
    inside, go_on = threading.Event(), threading.Event()
    rsup.at["handed"] = lambda la: (inside.set(), go_on.wait(WAIT))
    errors = []
    t = threading.Thread(target=lambda: _run(runner.pass_once, errors), daemon=True)
    t.start()
    assert inside.wait(WAIT)
    began = time.monotonic()
    runner.signal()                         # (no supervised process is attached: nothing to refuse)
    assert time.monotonic() - began < 1.0, "the shutdown's step waited for nothing"
    s = host.sessions[sid]
    assert s.attempt.withdrawn() == "shutdown" and s.child is None
    go_on.set()
    t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
    [la] = rsup.seen
    assert s.child is None and s.launch is None and confirmed == [], "never stored, never accepted"
    assert la in rsup.owners.parked() and la.lifecycle == shimlaunch.Launch.ABANDONED
    assert host.groups.state(la.token) == STOPPING and host.groups.blocked(la.cwd)
    assert wait_for(lambda: la.handle.shim_poll() is not None) and la.handle.shim_poll() == groupshim.EXIT_EMPTY
    rsup.sweep_until_released(host.groups)


def test_r1_an_attachment_committed_before_the_shutdowns_enumeration_is_seen_by_it(rsup, monkeypatch):
    """R1, the mirror (a pin): the attachment is held INSIDE its critical section, under the runner lock, right before
    `accept()`. The shutdown's first step starts meanwhile: it sets `stopping` at once (the early steer cutoff, before
    the lock, unchanged), then waits for the lock, so it cannot enumerate yet. Released, the launch is accepted
    (LIVE); then the shutdown's enumeration runs and SEES it: (C3-2b-4b-2) its stop committed by command (fenced
    STOPPING, TERM queued to its supervisor; it was refused before this PR), the launch kept, its owner the session."""
    from test_hosted_sessions import start
    runner, host = rsup.runner, rsup.runner.host
    sid = start(rsup.senv, "a")["session_id"]
    rsup.chosen.add(sid)
    inside, go_on = threading.Event(), threading.Event()
    real_accept = shimlaunch.Launch.accept

    def accept(self, groups, pause=None):
        inside.set()
        assert go_on.wait(WAIT)
        return real_accept(self, groups, pause)
    monkeypatch.setattr(shimlaunch.Launch, "accept", accept)
    errors, shut = [], []
    t = threading.Thread(target=lambda: _run(runner.pass_once, errors), daemon=True)
    t.start()
    assert inside.wait(WAIT)
    st = threading.Thread(target=lambda: _run(runner.signal, shut), daemon=True)
    st.start()
    assert wait_for(runner.stopping.is_set), "the early steer cutoff is set before the lock"
    time.sleep(0.2)
    assert st.is_alive() and shut == [], "the enumeration waits for the attachment's critical section"
    go_on.set()
    t.join(WAIT)
    st.join(WAIT)
    assert errors == [] and not st.is_alive()
    assert shut == [], shut
    s = host.sessions[sid]
    assert s.supervised and s.stopping_since is not None and s.sup_cmd is None, "seen by it: its stop by command"
    assert host.groups.state(s.launch.token) == node_groups.Groups.STOPPING, "attached before the enumeration"


def test_r2_the_runners_pass_completes_before_a_refusal(rsup, tmp_path, monkeypatch):
    """(C3-2b-3 R2, re-pinned by C3-2b-4b-1) The runner's refusal machinery, kept for the routes a supervised session
    still refuses (steering's stops, the shutdown), none of which a supervised session reaches now: the refusal is
    CONSTRUCTED, a real `_unfinished` call put into the supervised session's own step (its take-back). A supervised
    session busy with a held turn, and an ordinary one started after it: the pass in which the ordinary one's message
    is handed over and written COMPLETES (`_served` keeps the refusal: the tick's events, its `delivered` included, are
    reported to the hub in that same pass) and raises once, at its end, naming the supervised session."""
    from test_hosted_sessions import P2, msg, start
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "hold-a"
    a = start(senv, f"hold {hold}")["session_id"]
    rsup.chosen.add(a)
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[a].supervised
                                 and host.sessions[a].in_flight is not None)[1])
        real = host._take_back

        def take_back(s, now, out):
            if s.session_id == a:
                host._unfinished(s, "a constructed route")
            return real(s, now, out)
        monkeypatch.setattr(host, "_take_back", take_back)
        o = start(senv, "one", project=P2)["session_id"]
        for _ in range(6):
            with pytest.raises(SupervisedRouteUnfinished) as e:
                runner.pass_once()
            assert a in str(e.value) and o not in str(e.value)
            if o in host.sessions and host.sessions[o].in_flight is not None:
                break
        assert host.sessions[o].in_flight is not None, "the ordinary session's turn was written"
        assert msg(senv, o, 1)["state"] == "delivered", \
            "its delivery reached the hub in the very pass that refused (the pass completed before the refusal)"
        monkeypatch.undo()
    finally:
        hold.write_text("")


def test_r2_a_close_of_a_busy_supervised_session_ends_it_as_an_ordinary_close_does(rsup, tmp_path):
    """R2 (C3-2b-3b), rewritten by C3-2b-4b-1 (the close of a running supervised CLI is built now: its stop by
    command). A supervised session and an ordinary one are each busy with a turn; the human closes both at the hub.
    No pass refuses anything. Both sessions end; each turn fails ONCE with the SAME reason (the close's); the
    supervised CLI is stopped through its supervisor (fenced, TERM queued; never a number) and its launch released
    on the shim's proof; the ordinary one is stopped as on main."""
    from test_hosted_sessions import P2, msg, show, start
    runner, host, senv = rsup.runner, rsup.runner.host, rsup.senv
    hold = tmp_path / "hold-a"
    a = start(senv, f"hold {hold}")["session_id"]
    rsup.chosen.add(a)
    o = start(senv, "one", project=P2)["session_id"]
    try:
        assert wait_for(lambda: (runner.pass_once(), host.sessions[a].supervised and host.sessions[a].in_flight
                                 is not None and host.sessions[o].in_flight is not None)[1])
        la = host.sessions[a].launch
        for sid in (a, o):
            assert senv.human.post(f"/api/hosted-sessions/{sid}/close").status_code == 200
        assert wait_for(lambda: (runner.pass_once(), show(senv, a)["state"] == "ended"
                                 and show(senv, o)["state"] == "ended")[1]), "both ended, no pass refused"
        ma, mo = msg(senv, a, 1), msg(senv, o, 1)
        assert ma["state"] == mo["state"] == "failed" and ma["detail"] == mo["detail"], (ma, mo)
        assert wait_for(lambda: (runner.pass_once(), la.lifecycle == shimlaunch.Launch.RELEASED)[1]), \
            "released on the shim's proof"
        assert la.handle.shim_poll() is not None and la.launch_id not in rsup.ids()
    finally:
        hold.write_text("")


@pytest.mark.parametrize("how", ["never-runs", "raises"])
def test_r3_a_give_up_that_never_finishes_leaves_a_launch_the_sweep_releases_on_proof(hsup, monkeypatch, how):
    """R3: a STARTED launch is refused attachment (its start withdrawn after GO). Its cleanup eligibility is published
    under the lock, in the same step that drops the attempt: ABANDONED, parked, fenced STOPPING. Then the off-lock part
    of the give-up (its writer's close) never runs (the loop stopped) or raises. The plain abandoned-only sweep finds
    the launch and KEEPS it (no proof while its shim runs); the host's sweep finishes the close first (a closed writer
    is the shim's EOF), and the launch is released only once the shim has proved its group gone."""
    host = hsup.host
    reserve(hsup)
    [a] = host.reserved_attempts()
    host.run_attempt(a)
    host.close(SID)
    give_up = host.attach_attempts()
    la = a.launch
    assert give_up == [la] and a not in host._attempts
    if how == "raises":
        monkeypatch.setattr(shimlaunch, "let_go", lambda launch: 1 / 0, raising=False)
        host.give_up(give_up)
        monkeypatch.undo()
    assert la.lifecycle == shimlaunch.Launch.ABANDONED and la in hsup.owners.parked()
    assert host.groups.state(la.token) == STOPPING and host.groups.blocked(la.cwd)
    assert la.handle._cmd is not None and la.handle.shim_poll() is None, "its writer still open, its shim running"
    assert shimlaunch.sweep_abandoned(host.groups, hsup.journal, hsup.owners) == {la.launch_id: shimlaunch.KEPT}
    assert hsup.ids() == [la.launch_id]
    assert wait_for(lambda: (host.sweep(), hsup.owners.parked() == [])[1]), la.lifecycle
    assert la.handle.shim_poll() == groupshim.EXIT_EMPTY, "released only on its proof"
    assert hsup.ids() == [] and host.groups.entries == {}


@pytest.mark.parametrize("second", ["raises-in-its-end", "started-and-raises-in-its-attach"])
def test_r5_abandonment_is_published_per_attempt_before_a_later_one_can_raise(hsup, monkeypatch, tmp_path, second):
    """R5: two DONE attempts in ONE `attach_attempts` call. The first is a started launch whose start was withdrawn
    (its session closed after GO). The second raises while it is handled: a failed start whose `_end` raises, or a
    started launch whose attachment raises after storing it (before `accept`). The call raises; still the first launch
    is ABANDONED, parked and fenced, and so is the second when it was a started, rejected launch (un-stored): each
    published in the step that dropped its attempt. The abandoned-only sweep finds them (KEPT while their shims run),
    and they are released only on their proof (the host's sweep closes their writers first)."""
    host = hsup.host
    other = tmp_path / "other-checkout"         # (its own checkout: a PROVISIONAL entry fences its own)
    other.mkdir()
    host.open(SIB, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    host.send(SID, "hello", message_id="1")
    host.send(SIB, "hello", message_id="1")
    host.tick()
    first, sec = host.reserved_attempts()
    assert (first.session_id, sec.session_id) == (SID, SIB)
    host.run_attempt(first)
    host.close(SID)                             # (the first: withdrawn after GO)
    if second == "raises-in-its-end":
        monkeypatch.setattr(shimlaunch, "launch", lambda **kw: 1 / 0)
        host.run_attempt(sec)                   # (the launch raised: a failed start, nothing of it started)
        monkeypatch.undo()
        assert sec.error is not None and sec.launch is None
        monkeypatch.setattr(host, "_end", lambda *a, **k: 1 / 0)
    else:
        host.run_attempt(sec)
        assert sec.launch.outcome == shimlaunch.STARTED

        def attach(s, la, now, *rest):
            s.launch, s.child, s.group_token, s.group_key = la, la.handle, la.token, la.key
            raise RuntimeError("injected: the attachment's bookkeeping raised")
        monkeypatch.setattr(host, "_attach", attach)
    with pytest.raises((ZeroDivisionError, RuntimeError)):
        host.attach_attempts()
    monkeypatch.undo()
    rejected = [first.launch] + ([sec.launch] if second != "raises-in-its-end" else [])
    for la in rejected:
        assert la.lifecycle == shimlaunch.Launch.ABANDONED and la in hsup.owners.parked(), la.lifecycle
        assert host.groups.state(la.token) == STOPPING and host.groups.blocked(la.cwd)
    assert first not in host._attempts and sec not in host._attempts
    s2 = host.sessions[SIB]
    assert s2.child is None and s2.launch is None, "a rejected launch is never left stored"
    found = shimlaunch.sweep_abandoned(host.groups, hsup.journal, hsup.owners)
    assert all(found.get(la.launch_id) == shimlaunch.KEPT for la in rejected), found
    assert wait_for(lambda: (host.sweep(), hsup.owners.parked() == [])[1])
    assert all(la.handle.shim_poll() == groupshim.EXIT_EMPTY for la in rejected), "released only on proof"
    assert hsup.ids() == [] and host.groups.entries == {}


# ---------------------------------------------------------------- review round 3

B1, B2 = "1" * 64, "2" * 64


@pytest.mark.parametrize("now", ["re-granted", "revoked"])
def test_s1_a_binding_changed_between_the_reserve_and_the_attach_makes_the_process_unbound(sup, tmp_path, now):
    """S1: the attempt's environment carries the session's binding key from the RESERVE (B1). If the session's binding
    changes before the attach (a re-grant to B2, or a revoke), the process the attach records is still B1's
    (`proc_bind` from the attempt), so main's `unbound` sees it as stale."""
    config = host_config(tmp_path, install_stand_in(tmp_path / "bin"))
    host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
    host.open(SID, agent="claude", runtime="claude-code", project=PROJECT, bind=B1)
    host.send(SID, "hello", message_id="1")
    host.tick()
    s = host.sessions[SID]
    [a] = host.reserved_attempts()
    assert a.bind == B1 and a.env.get(session_host.BIND_ENV[1]) == B1, "the reserve's key, in the process's env"
    s.bind = B2 if now == "re-granted" else None
    host.run_attempt(a)
    assert host.attach_attempts() == [] and s.supervised
    assert s.proc_bind == B1 and s.unbound, (s.proc_bind, s.bind)


@pytest.mark.parametrize("where", ["at-the-go-boundary", "at-the-attach"])
def test_s2_past_the_start_gate_nothing_is_started_or_attached(hsup, where):
    """S2: the node's self-stop start gate (`may_start`) is asked at the reserve, AND again at the GO boundary (past
    it: WITHDRAWN, no byte of GO, nothing started) and at the attach (a launch whose GO went before the gate closed is
    given up, never attached). The message waits in the inbox either way; the launch is released on its proof."""
    host = hsup.host
    allowed = [True]
    host.may_start = lambda: allowed[0]
    s = reserve(hsup)
    [a] = host.reserved_attempts()
    if where == "at-the-go-boundary":
        hsup.at["go"] = lambda la: allowed.__setitem__(0, False)
    host.run_attempt(a)
    la = a.launch
    if where == "at-the-go-boundary":
        assert la.outcome == shimlaunch.WITHDRAWN and not la.handle.went and a.withdrawn() == "self-stop"
    else:
        assert la.outcome == shimlaunch.STARTED
        allowed[0] = False
    give_up = host.attach_attempts()
    host.give_up(give_up)
    assert s.child is None and s.launch is None and [m.id for m in s.inbox] == ["1"]
    assert give_up == ([] if where == "at-the-go-boundary" else [la])
    assert la.lifecycle == shimlaunch.Launch.ABANDONED and la in hsup.owners.parked()
    hsup.sweep_until_released(host.groups)


def test_n1_a_launch_phase_that_raises_waits_for_the_passs_reports(rsup, monkeypatch):
    """N1: the launch phase raises (here: its attachment). The pass still sends its reports first, every session's,
    the ordinary one's included (its message is "delivered" at the hub after this very pass), and then raises."""
    from test_hosted_sessions import P2, msg, start
    runner, senv = rsup.runner, rsup.senv
    o = start(senv, "one", project=P2)["session_id"]
    a = start(senv, "a")["session_id"]
    rsup.chosen.add(a)
    monkeypatch.setattr(runner.host, "attach_attempts", lambda stopping=False: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        runner.pass_once()
    assert rsup.spawner.children and rsup.spawner.children[0].turns() == ["one"]
    assert msg(senv, o, 1)["state"] == "delivered", "the pass's reports went before its launch phase's error"


def test_n3_the_passs_self_stop_call_keeps_a_supervised_refusal_for_the_end_of_the_pass():
    """N3 (a static pin: a supervised session cannot be busy before C3-2b-3b, which must pin it with a busy one): the
    loop's own self-stop call goes through `_served`, as its other host calls do."""
    src = (ROOT / "agent_comms" / "node_sessions.py").read_text()
    assert "self._emit(self._served(lambda: self.host.stop_turns(self._self_stop_detail())))" in src
    assert "self._emit(self.host.stop_turns(" not in src


# ---------------------------------------------------------------- C3-2b-3b, Part 0


def test_p0e_n2_a_failed_starts_ended_is_reported_in_the_same_pass(rsup, monkeypatch):
    """N2: the launch raises (a failed start): the attach ends the session as main ends one whose spawn failed, and
    its `ended` reaches the hub in THAT same pass, through the runner's one handoff (`_emit`) and its reports. (Addendum
    to C3-2b-3b review round 1, M1) It is handed off AT THE ATTACH: already out of the host's outbox when the sweep and
    the proof phase begin (either may block on a proof read), not only by the proof phase's later handoff."""
    from test_hosted_sessions import show, start
    runner, senv = rsup.runner, rsup.senv
    sid = start(senv, "a")["session_id"]
    rsup.chosen.add(sid)
    monkeypatch.setattr(shimlaunch, "launch", lambda **kw: 1 / 0)
    at_sweep, real_sweep = [], runner.host.sweep
    runner.host.sweep = lambda: (at_sweep.append((runner.host.outbox_head(),
                                                  [e["kind"] for s_, e in runner.pending if s_ == sid])),
                                 real_sweep())[1]
    runner.pass_once()
    assert runner.host.sessions[sid].ended
    assert at_sweep and at_sweep[0][0] is None and "ended" in at_sweep[0][1], at_sweep
    assert show(senv, sid)["state"] == "ended", show(senv, sid)["state"]


def test_p0e_n4_a_withdrawn_pending_start_is_not_starting_in_the_shutdowns_final_status(rsup):
    """N4: the shutdown withdraws a start whose launch is blocked in GO; the final status it reports for that session
    is not "starting" (it has no process, and none will be attached)."""
    runner = rsup.runner
    sid, la, t, errors = blocked_in_go(rsup)
    runner.thread = t
    runner.shutdown()
    try:
        assert runner.status[sid][0] != "starting", runner.status[sid]
        assert runner.host.sessions[sid].state == "idle"
    finally:
        la.handle._kill_shim(signal.SIGCONT)
        t.join(WAIT)
    assert not t.is_alive() and errors == [], errors
