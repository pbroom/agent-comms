"""Final reads off the runner lock (DESIGN_NOTES_FINAL_READS.md): a process's stderr log, read for its start-mode
correction, and the provider ids' file are never read under the runner lock on a node; a stalled read delays no
sibling's deadline; the outcome is main's when the read is prompt."""
from __future__ import annotations

import builtins
import inspect
import json
import logging
import pathlib
import threading
import time
import uuid

import httpx
import pytest

import golden_final_reads as golden
from agent_comms import session_host
from agent_comms.dispatch import DispatchConfig
from agent_comms.node_sessions import SessionRunner
from conftest import PROJECT
from test_hosted_sessions import children, init, install_stand_in, msg, result, send, show, start, tick
from test_session_host import SHIPPED
from test_supervised_launch import sup  # noqa: F401  (the fixture: the test-only supervision seam)

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "final_reads_main.json"
A, B = str(uuid.UUID(int=0xA1)), str(uuid.UUID(int=0xB2))


class NoHub:
    """The hub, unreachable: every call fails as a refused connection (nothing reaches anyone)."""

    def request(self, method, path, **kw):
        raise httpx.ConnectError("connection refused")


class Stuck:
    """The stderr log's open, blocked for these sessions until `release` (an injected slow open: a dead mount, a FIFO
    nobody writes). Every other open is the real one."""

    def __init__(self, *sids):
        self.sids, self.entered, self.release, self.began, self.threads = sids, threading.Event(), threading.Event(), None, []

    def __call__(self, path, mode="r", *a, **kw):
        if any(str(path).endswith(f"{sid}.stderr.log") for sid in self.sids) and "r" in mode:
            self.threads.append(threading.current_thread().name)
            if not self.entered.is_set():
                self.began = time.monotonic()
                self.entered.set()
            self.release.wait(60)       # (every open of that log, whoever makes it, until the test lets it go)
        return builtins.open(path, mode, *a, **kw)


def real_runner(tmp_path, self_stop=90.0, grace=1):
    """A real node's session runner and host: the stand-in CLI as each session's real process, two checkouts, a hub
    that cannot be reached (so nothing but the host's own work and the deadlines happen)."""
    exe = install_stand_in(tmp_path / "bin")
    work, other = tmp_path / "checkout", tmp_path / "other"
    work.mkdir()
    other.mkdir()
    config = DispatchConfig.from_dict({"runners": {"claude-code": [str(exe)] + SHIPPED[1:]},
                                       "worktrees": {PROJECT: str(work)}, "timeout_minutes": 30,
                                       "kill_grace_seconds": grace})
    runner = SessionRunner(NoHub(), config, tmp_path / "logs", self_stop_seconds=self_stop, watch_seconds=0.1,
                           long_poll=0, sync_seconds=0)
    with runner.lock:
        runner.host.open(A, agent="claude", runtime="claude-code", project=PROJECT)
        runner.host.open(B, agent="claude", runtime="claude-code", project=PROJECT, cwd=str(other))
    return runner


def put(runner, sid, text, n="1"):
    with runner.lock:
        runner.host.send(sid, text, message_id=n)


def ends(runner, sid):
    return [e for x, e in list(runner.pending) if x == sid and e["kind"] == "turn_ended"]


def until(cond, seconds=15.0, step=0.02) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(step)
    return cond()


# ------------------------------------------------------------ prompt: main's outcome, recorded on main


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_prompt_start_mode_correction_is_mains_request_for_request(tmp_path, provider):
    """The scripted run (tests/golden_final_reads.py) on this branch equals main's (recorded on an untouched
    checkout of 0d7a8df): every request and answer, every stored row, the session's view, each process's start mode,
    the saved state and the provider ids' file. Claude: its stderr says the session does not exist (a real file), so
    the next process creates it. Codex: its thread/resume is refused, so the fresh start is put on record."""
    got = (golden.run_claude if provider == "claude" else golden.run_codex)(tmp_path)
    assert got == json.loads(FIXTURE.read_text())[provider]


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_the_correction_reads_no_file_under_the_runner_lock(tmp_path, monkeypatch, provider):
    """In the same runs: the stderr log is opened only by a final-reads worker, never by a thread holding the runner
    lock (Claude); Codex's correction reads no stderr at all; and the provider ids' file is never read by the
    fresh start's record (`_record_fresh_start` takes the copy in memory)."""
    opened, ids_readers = [], []
    real_open = builtins.open

    def spy_open(path, mode="r", *a, **kw):
        if str(path).endswith(".stderr.log") and "r" in mode:
            opened.append(threading.current_thread().name)
        return real_open(path, mode, *a, **kw)
    monkeypatch.setattr(session_host, "open", spy_open, raising=False)

    def hook(env):
        host = env.node.sessions.host
        real_ids = host._provider_ids

        def spy_ids():
            ids_readers.append(inspect.stack()[1].function)
            return real_ids()
        host._provider_ids = spy_ids
    (golden.run_claude if provider == "claude" else golden.run_codex)(tmp_path, hook=hook)
    if provider == "claude":
        assert opened and all(n.startswith("hosted-sessions-final-reads-") for n in opened), opened
    else:
        assert opened == [], "Codex decides from its protocol: no stderr read"
    assert "_record_fresh_start" not in ids_readers, ids_readers


# ------------------------------------------------------------ a stalled read: the watchdog, the bound, a stale result


def test_a_stalled_stderr_read_never_delays_a_siblings_deadline_through_the_real_watchdog(tmp_path, monkeypatch):
    """A's real process exits before it was ready (the stand-in's `crash`), so its stderr log is read for its
    start-mode correction; that read's open is stuck (an injected slow open), and the loop waits for it (its bound is
    FINAL_READ_SECONDS, 5 s). Meanwhile B's real process is in a long turn and the hub cannot be reached: B's self-stop
    is set to fall due 2 s into A's read, DURING the loop's wait. The REAL watchdog thread stops B on time (within its
    interval and the lock slack), before A's read was given up and before A settled: the loop waits with the runner
    lock let go; on main the read held the lock, and the watchdog with it. Then the read returns and A settles."""
    stuck = Stuck(A)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    runner = real_runner(tmp_path)
    fr = runner.host.final_reads
    assert fr.seconds == session_host.FINAL_READ_SECONDS == 5.0
    b, a = runner.host.sessions[B], runner.host.sessions[A]
    stops = []
    real_stop = runner.host.stop_turns

    def spy_stop(*args, **kw):
        got = real_stop(*args, **kw)
        if got and B in [x.session_id for x in got]:
            stops.append((runner.clock(), threading.current_thread().name, a.child is not None, not ends(runner, A),
                          any(k[0] == A for k in list(fr.outstanding))))
        return got
    runner.host.stop_turns = spy_stop
    put(runner, B, "sleep 30 a long turn")
    runner.start()
    try:
        # (B's turn written first: past the self-stop deadline nothing new is written)
        assert until(lambda: b.in_flight is not None and b.child is not None, 5), "B's turn is in flight"
        put(runner, A, "crash")
        assert until(lambda: stuck.entered.is_set()), "A's stderr read began, and is stuck"
        runner.self_stop_seconds = stuck.began + 2.0 - runner.last_contact      # (B's deadline: 2 s into the wait)
        due = runner._self_stop_due()
        assert until(lambda: stops, 4.5), "B was stopped"
        at, thread, a_unsettled, a_no_end, a_waiting = stops[0]
        assert thread == runner.watch_thread.name, f"stopped by {thread}, not the watchdog"
        assert 0 <= at - due <= runner.watch_seconds + 0.5, f"B's self-stop came {at - due:.2f} s after its deadline"
        assert at < stuck.began + fr.seconds, "before A's read reached its bound"
        assert a_unsettled and a_no_end and a_waiting, "A's read still outstanding, A not settled"
        assert not stuck.release.is_set()
        assert all(n.startswith("hosted-sessions-final-reads-") for n in stuck.threads), stuck.threads
    finally:
        stuck.release.set()
    try:
        assert until(lambda: runner.host.sessions[A].child is None and ends(runner, A), 15), "A settles"
        assert len(ends(runner, A)) == 1 and not ends(runner, A)[0]["ok"]
    finally:
        runner.shutdown()


class OwnedLock:
    """The runner lock, the same lock, its holder known (a plain Lock has no owner): `held()` is whether THIS thread
    holds it."""

    def __init__(self, inner):
        self.inner, self.owner = inner, None

    def acquire(self, *a, **kw):
        got = self.inner.acquire(*a, **kw)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self):
        self.owner = None
        self.inner.release()

    def locked(self):
        return self.inner.locked()

    def held(self):
        return self.owner == threading.get_ident()

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()


def test_a_never_ready_process_timed_out_with_its_stderr_a_fifo_is_never_signalled_once_reaped(tmp_path, monkeypatch):
    """(The independent review, B1: the ownership invariant) A real stand-in process whose turn never becomes ready
    (`wait-init`) times out (its turn's timeout cut to 1 s, the kill grace to 1 s), so the host stops it (SIGTERM)
    and it exits. Its stderr log is then a FIFO nobody writes: its final read stalls (given up at its 5 s bound).
    Through the REAL loop and the REAL watchdog: every reap of the process (`poll()`, which collects its status and
    frees its pid) is made by the thread that holds the runner lock; and NO signal is sent to its group by number once
    its leader is reaped (every signal recorded, with whether its leader had been reaped then): the empty list main
    gives. (On the reviewed head, the pass's look reaped it off the lock while its group was still signallable, and the
    watchdog's SIGKILL came 0.8 s later.)"""
    import os
    import signal as signal_mod
    from agent_comms import dispatch
    runner = real_runner(tmp_path, grace=1)
    runner.lock = OwnedLock(runner.lock)
    host = runner.host
    host.timeout_minutes = 1 / 60
    a = host.sessions[A]
    polls, signals, procs = [], [], []
    real_poll = dispatch.PipedChild.poll

    def spy_poll(self, *args, **kw):
        if self in procs:
            polls.append((threading.current_thread().name, runner.lock.held()))
        return real_poll(self, *args, **kw)
    monkeypatch.setattr(dispatch.PipedChild, "poll", spy_poll)
    real_killpg = os.killpg

    def spy_killpg(pid, sig):
        child = procs[0] if procs else None
        if sig != 0 and child is not None and pid == child.pid:
            signals.append((signal_mod.Signals(sig).name, child.proc.returncode, threading.current_thread().name))
        return real_killpg(pid, sig)
    monkeypatch.setattr(os, "killpg", spy_killpg)
    gate = tmp_path / "never"
    put(runner, A, f"wait-init {gate} hello")
    fifo = None
    runner.start()
    try:
        assert until(lambda: a.child is not None and a.in_flight is not None, 10), "A's turn written"
        procs.append(a.child)
        log_path = host.sessions_dir / f"{A}.stderr.log"
        log_path.unlink()
        os.mkfifo(log_path)
        fifo = log_path
        assert until(lambda: procs[0].proc.returncode is not None, 15), "stopped at its timeout, and reaped"
        time.sleep(3.0)     # (past the kill grace, the stalled read still within its 5 s bound)
        assert signals == [s for s in signals if s[1] is None], f"a signal to a reaped leader's group: {signals}"
        assert polls and all(held for _, held in polls), f"a reap without the runner lock: {polls}"
    finally:
        if fifo is not None:
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))     # (the stalled reader, let go)
            except OSError:
                pass
        runner.shutdown()


OFF_LOCK = ["prefetch_final_reads", "_start_final_reads", "_ids_submit", "_ids_take", "_ids_known", "_ids_copy",
            "_provider_ids", "_parse_ids", "_write_provider_ids", "_stderr_key", "enable_final_reads"]
REAPING = {"poll", "wait", "communicate", "waitpid", "wait3", "wait4", "waitid"}


def test_no_code_this_pr_runs_off_the_runner_lock_reaps_a_process():
    """(The independent review, B1; static) What this PR runs WITHOUT the runner lock (the pass's look and every
    SessionHost method it calls, the provider ids' helpers it uses, and the reader's whole class, its workers
    included) makes no call that can REAP a process (`poll`, `wait`, `communicate`, `os.wait*`): only the locked reap
    reaps. The one `wait` allowed is the reader's own (`FinalReads.wait`, on its result queue), called on `fr`. And the
    look calls no SessionHost method outside that list, so a new callee is reviewed here first."""
    import ast
    import textwrap

    def calls(fn):
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    bad = []
    fns = [getattr(session_host.SessionHost, name) for name in OFF_LOCK]
    fns += [m for _, m in inspect.getmembers(session_host.FinalReads, inspect.isfunction)]
    for fn in fns:
        for c in calls(fn):
            receiver = ast.unparse(c.func.value)
            if c.func.attr in REAPING and not (c.func.attr == "wait" and receiver in ("fr", "self.final_reads")):
                bad.append(f"{fn.__qualname__}: {ast.unparse(c)}")
    assert bad == [], bad
    look_calls = {c.func.attr for c in calls(session_host.SessionHost.prefetch_final_reads)
                  if ast.unparse(c.func.value) == "self"}
    assert look_calls <= set(OFF_LOCK), look_calls - set(OFF_LOCK)


def test_a_stalled_stderr_read_that_completes_in_time_settles_the_session_as_main(tmp_path, monkeypatch):
    """A's process has exited (not yet reaped by the host); its stderr read is stuck for a second, then completes (well
    within its bound, and well past the reap's 0.25 s budget under the lock). The pass that reaps A (under the runner
    lock) submits the read, waits out its budget and no longer, and defers: A unsettled, its group HELD (fenced: never
    signalled by number again). The NEXT pass's look waits for the rest of the read with the lock let go, and that
    pass's reap applies it. A's turn fails once as main fails it ("the process exited (code 3) before the turn
    ended"), its process is let go and its checkout admits again. (The independent review, B1: the look no longer
    probes a process; a reap made under the lock is what submits the read.)"""
    stuck = Stuck(A)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    runner = real_runner(tmp_path)
    put(runner, A, "crash")
    timer = threading.Timer(1.0, stuck.release.set)
    try:
        runner.pass_once()          # (A's process started, its message written)
        s = runner.host.sessions[A]
        child = s.child
        # (the test's own wait for the exit; the runner is not started: no watchdog runs beside it)
        assert child is not None and until(lambda: child.poll() is not None, 10), "A's process exited"
        assert not ends(runner, A) and s.child is child, "not reaped by the host yet"
        timer.start()
        began = time.monotonic()
        runner.pass_once()
        took = time.monotonic() - began
        assert not ends(runner, A) and s.final_read_wait and s.child is child, "the reap waits for the text"
        assert not runner.host.groups.may_signal(s.group_token), "its group HELD: no signal by number"
        assert took < BUDGET + MARGIN + 0.3, f"the locked reap waited {took:.2f} s: its budget, no longer"
        began = time.monotonic()
        runner.pass_once()
        took = time.monotonic() - began
        assert ends(runner, A), "settled in the next pass"
        assert took >= 0.4, f"the pass waited {took:.2f} s for the read: the look's wait, off the lock"
        assert stuck.entered.is_set(), "the read was stuck, then completed"
        [end] = ends(runner, A)
        assert (end["ok"], end["detail"]) == (False, "the process exited (code 3) before the turn ended")
        s = runner.host.sessions[A]
        assert s.child is None and not runner.host.groups.blocked(s.cwd)
        assert stuck.release.is_set() and all(n.startswith("hosted-sessions-final-reads-") for n in stuck.threads)
    finally:
        stuck.release.set()
        timer.cancel()
        runner.shutdown()


def test_a_read_that_never_completes_is_bounded_and_a_late_result_after_a_respawn_changes_nothing(
        tmp_path, monkeypatch, caplog):
    """A's stderr read never returns (until the test lets it go at the end). At its bound (FINAL_READ_SECONDS, cut to
    1 s here) it is given up: one content-free line, main's decision for an unreadable log (no correction), and A
    settles as main settles a failed read: its turn fails once, its process is let go, its checkout admits again. The
    wedged read keeps its worker. A's next message starts a fresh process. Then the stuck read returns, with a text
    that WOULD correct the start mode ("Session ID ... is already in use"): it is for a process since replaced, so it
    is dropped: A's start mode is unchanged, its new turn goes on."""
    caplog.set_level(logging.WARNING)
    stuck = Stuck(A)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    runner = real_runner(tmp_path)
    fr = runner.host.final_reads
    fr.seconds = 1.0
    put(runner, A, "crash")
    try:
        began = time.monotonic()
        assert until(lambda: (runner.pass_once(), bool(ends(runner, A)))[1], 15)
        took = time.monotonic() - began
        [end] = ends(runner, A)
        assert (end["ok"], end["detail"]) == (False, "the process exited (code 3) before the turn ended")
        s = runner.host.sessions[A]
        assert s.child is None and not runner.host.groups.blocked(s.cwd), "let go; its checkout admits again"
        assert took < 10, took
        lines = [r.getMessage() for r in caplog.records if "stderr log" in r.getMessage()]
        assert lines == [f"session {A}: its process's stderr log could not be read within 1 s; its start mode is "
                         "decided without it"], lines
        assert len(fr.running) == 1 and not stuck.release.is_set(), "the wedged read keeps its worker"
        resume = s.resume
        put(runner, A, "hello again", n="2")
        assert until(lambda: (runner.pass_once(), s.child is not None and s.in_flight is not None)[1], 15)
        with open(runner.host.sessions_dir / f"{A}.stderr.log", "a") as f:
            f.write(f"Error: Session ID {A} is already in use.\n")
    finally:
        stuck.release.set()
    try:
        assert until(lambda: (fr.collect(), not fr.running)[1], 10), "the stuck read returned"
        assert not any("already in use" in text for text in fr.results.values()), "given up already: dropped"
        for _ in range(5):
            runner.pass_once()
        assert not any(r.getMessage().startswith(f"session {A}: its process said") for r in caplog.records), \
            "a result for a replaced process is never applied: no correction"
        assert not any("already in use" in text for text in fr.results.values()), "the stale text was dropped"
        assert resume is False and s.child is not None, "A's new process goes on (its own start, untouched)"
    finally:
        runner.shutdown()


def test_with_every_reader_held_by_a_wedged_read_a_new_one_is_given_up_at_once(tmp_path, caplog):
    """The pool is FIXED: two wedged reads (each past its bound, its worker never returned) hold both workers; a third
    read is not queued behind them, nor given a new worker: it is given up at once (main's unreadable decision), with
    one content-free line. Before they passed their bound, the same third read was QUEUED, not given up."""
    caplog.set_level(logging.WARNING)
    fifo = tmp_path / "nobody-writes"
    import os
    os.mkfifo(fifo)
    fr = session_host.FinalReads(size=2, seconds=0.5)
    fr.start()
    try:
        fr.submit(("a",), "sa", fifo, 0)
        fr.submit(("b",), "sb", fifo, 0)
        assert len(fr.running) == 2 and fr.result(("a",)) is None
        fr.submit(("q",), "sq", tmp_path / "missing.log", 0)
        assert fr.result(("q",)) is None and ("q",) in fr.pending, "both workers busy, not wedged yet: queued"
        assert until(lambda: (fr.collect(), fr.result(("q",)) == "")[1], 5), "the queued one, given up at its bound"
        caplog.clear()
        fr.submit(("c",), "sc", tmp_path / "missing.log", 0)
        fr.submit(("d",), "sd", tmp_path / "missing.log", 0)
        assert fr.result(("c",)) == "" and fr.result(("d",)) == "" and len(fr.pool._workers) == 2 and not fr.pending
        assert [r.getMessage() for r in caplog.records] == [
            "every final-reads worker is held by a read that never returned: stderr reads are given up at once until "
            "one returns",
            "session sc: no reader was free for its process's stderr log; its start mode is decided without it",
            "session sd: no reader was free for its process's stderr log; its start mode is decided without it"], \
            "(the independent review, N2) the node-level line once; each read's own line"
    finally:
        # (the test's cleanup: one writer opens and closes the FIFO, so both wedged reads open, read EOF and return)
        assert until(lambda: len(fr.running) == 2 or not fr.running, 5)
        caplog.clear()
        os.close(os.open(fifo, os.O_WRONLY))
        assert until(lambda: (fr.collect(), not fr.running)[1], 5)
        fr.stop()
    assert [r.getMessage() for r in caplog.records] == [
        "a final-reads worker is free again: stderr reads are made again"], "said once, when one returns"


def test_a_read_waits_for_a_busy_worker_and_is_made_when_one_is_free(tmp_path, monkeypatch):
    """(Sol's review, finding 1) Two reads are slow (for a moment, well within their bound) and hold both workers; a
    third, prompt one is QUEUED, handed to the first worker freed, and its text is read: no correction is lost."""
    slow = threading.Event()

    def slow_open(path, mode="r", *a, **kw):
        if str(path).endswith("slow.log"):
            slow.wait(5)
        return builtins.open(path, mode, *a, **kw)
    monkeypatch.setattr(session_host, "open", slow_open, raising=False)
    for name, text in (("slow.log", "s"), ("prompt.log", "the third's own text")):
        (tmp_path / name).write_text(text)
    fr = session_host.FinalReads(size=2, seconds=5)
    fr.start()
    try:
        fr.submit(("a",), "sa", tmp_path / "slow.log", 0)
        fr.submit(("b",), "sb", tmp_path / "slow.log", 0)
        fr.submit(("c",), "sc", tmp_path / "prompt.log", 0)
        assert ("c",) in fr.pending and fr.result(("c",)) is None, "queued behind the busy workers"
        threading.Timer(0.3, slow.set).start()
        fr.wait()
        assert [fr.result((k,)) for k in "abc"] == ["s", "s", "the third's own text"]
        assert len(fr.pool._workers) == 2
    finally:
        slow.set()
        fr.stop()


def test_a_submission_enqueues_only_and_starts_no_worker(tmp_path):
    """(Sol's review, finding 3) A submission (under the runner lock, in a pass's reaps) never starts a thread: with
    the workers not started yet, the read waits; the loop's start (no lock held) hands it over. Past the pending bound,
    a read is given up at once."""
    (tmp_path / "x.log").write_text("text")
    fr = session_host.FinalReads(size=2, seconds=5, pending_cap=1)
    try:
        fr.submit(("a",), "sa", tmp_path / "x.log", 0)
        assert fr.pool._workers == [] and ("a",) in fr.pending, "enqueued; no thread started"
        fr.submit(("b",), "sb", tmp_path / "x.log", 0)
        assert fr.result(("b",)) == "", "past the pending bound: given up at once"
        fr.start()
        fr.wait()
        assert fr.result(("a",)) == "text" and len(fr.pool._workers) == 2
        fr.stop()
        fr.submit(("c",), "sc", tmp_path / "x.log", 0)
        assert fr.result(("c",)) == "" and not fr.pending, "closed (stop_all): given up at once"
    finally:
        fr.stop()


def test_a_result_completed_after_its_deadline_is_given_up(tmp_path, monkeypatch, caplog):
    """(Sol's review, finding 5) The worker returns the read's text only after its deadline, and no wait has run in
    between: the text is NOT applied; the read is given up (main's unreadable decision), with the bound's line."""
    caplog.set_level(logging.WARNING)
    go = threading.Event()

    def late_open(path, mode="r", *a, **kw):
        go.wait(5)
        return builtins.open(path, mode, *a, **kw)
    monkeypatch.setattr(session_host, "open", late_open, raising=False)
    (tmp_path / "x.log").write_text(f"Error: Session ID {A} is already in use.\n")
    fr = session_host.FinalReads(size=1, seconds=0.3)
    fr.start()
    try:
        fr.submit(("a",), "sa", tmp_path / "x.log", 0)
        time.sleep(0.5)
        go.set()
        assert until(lambda: fr._done.qsize() == 1, 5), "the worker returned, after the deadline"
        fr.collect()
        assert fr.result(("a",)) == "" and not fr.outstanding
        assert [r.getMessage() for r in caplog.records] == [
            "session sa: its process's stderr log could not be read within 0.3 s; its start mode is decided without it"]
    finally:
        go.set()
        fr.stop()


def test_three_processes_that_end_in_one_pass_each_get_their_correction(tmp_path, monkeypatch):
    """(Sol's review, finding 1) Three sessions' processes end in the same pass, before any was ready, each stderr
    saying its session already exists. Two workers: the third read waits for one and is made in that same pass's
    wait. Every correction is applied (`resume`), as main applies them; no thread is ever started under the runner
    lock."""
    from test_hosted_sessions import P2, P3, session_env
    started = []
    real_start = threading.Thread.start

    def spy_start(self):
        if self.name.startswith("hosted-sessions-final-reads-"):
            started.append(runner.lock.locked())
        return real_start(self)
    monkeypatch.setattr(threading.Thread, "start", spy_start)
    env = session_env(tmp_path)
    runner = env.node.sessions
    sids = [start(env, "first", project=p)["session_id"] for p in (PROJECT, P2, P3)]
    tick(env)
    kids = children(env)
    assert len(kids) == 3
    for sid in sids:
        say(env, sid, f"Error: Session ID {sid} is already in use.")
    for child in kids:
        child.code = 1
    tick(env)
    assert [runner.host.sessions[sid].resume for sid in sids] == [True, True, True], "every correction applied"
    assert started == [False, False], "two workers, each started with no lock held"


# ------------------------------------------------------------ a process that ends after the pass's look: it waits


def host_tick(env):
    """The host's tick under the runner lock, WITHOUT the pass's look first (`prefetch_final_reads`): a process that
    ended after that look, as the loop sees it."""
    runner = env.node.sessions
    with runner.lock:
        runner._emit(runner.host.tick())


def read_done(env, sid):
    fr = env.node.sessions.host.final_reads
    return until(lambda: (fr.collect(), not fr.outstanding)[1], 5)


def say(env, sid, line):
    with open(env.node.sessions.host.sessions_dir / f"{sid}.stderr.log", "a") as f:
        f.write(line + "\n")


BUDGET = session_host.FINAL_READ_LOCKED_BUDGET
MARGIN = 0.15       # (scheduling, on a loaded machine)


def looked(env):
    """The pass's look, alone (no lock held): it grants the pass its one budget; the processes are still running, so
    it submits nothing."""
    env.node.sessions.host.prefetch_final_reads()


@pytest.mark.parametrize("members", [False, True], ids=["its group gone", "members of its group left"])
def test_a_process_that_ended_after_the_look_with_a_stalled_read_waits_a_pass_with_its_checkout_fenced(
        tmp_path, monkeypatch, members):
    """The process ends (before it was ever ready, its stderr saying the session already exists) after the pass's
    look, and its stderr read is STALLED: its reap submits the read and waits for its result under the lock for the
    pass's budget (0.25 s), no longer. Then it waits for a later pass, doing nothing it cannot repeat: no turn settled,
    no correction, no signal; its checkout stays fenced meanwhile (its group gone: the release's fence, HELD; members
    left: registered as stopping); and it takes no other step in that pass (its turn's timeout, due then, is not acted
    on: on main the reap comes first, and the exit's failure is the turn's). Once the read completes, the next pass has
    the text: the correction (`resume`) and the turn's failure are main's, the checkout admits again (and, members left,
    the group is stopped then, as main stops it)."""
    from test_hosted_sessions import session_env
    env = session_env(tmp_path)
    runner = env.node.sessions
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    s = runner.host.sessions[sid]
    say(env, sid, f"Error: Session ID {sid} is already in use.")
    stuck = Stuck(sid)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    safety = threading.Timer(3.0, stuck.release.set)
    safety.start()
    try:
        looked(env)
        child.code = 1
        if members:
            env.groups.add(child.pid)
        s.busy_since = runner.clock() - runner.host.timeout_minutes * 60 - 1      # (its turn's timeout due now)
        began = time.monotonic()
        host_tick(env)
        took = time.monotonic() - began
        assert stuck.entered.is_set() and not stuck.release.is_set()
        assert BUDGET - 0.02 <= took <= BUDGET + MARGIN, f"the tick waited {took:.3f} s"
        assert s.final_read_wait and s.child is child and not ends(runner, sid), "it waits: nothing settled"
        assert s.resume is False and runner.host.groups.blocked(s.cwd), "no correction yet; its checkout fenced"
        assert child.terminated == 0 and not [x for x in env.signals if x[0] == child.pid], "no signal"
    finally:
        stuck.release.set()
        safety.cancel()
    assert read_done(env, sid)
    tick(env)
    assert s.resume is True, "the correction, from the text"
    if members:
        assert child.terminated or [x for x in env.signals if x[0] == child.pid], "stopped now, as main stops it"
        env.groups.discard(child.pid)       # (its members gone)
    tick(env, times=2)
    assert msg(env, sid, 1)["state"] == "failed" and "exited (code 1)" in msg(env, sid, 1)["detail"]
    assert s.child is None and not runner.host.groups.blocked(s.cwd)


def test_a_reaped_leaders_survivors_are_never_signalled_on_an_older_probe_while_its_text_is_awaited(tmp_path,
                                                                                                       monkeypatch):
    """(Sol's review of 2901f16) The leader exits before it was ready, leaving a member of its group; its stderr read
    is STUCK. Its reap (under the lock) reaps the leader, finds the member by its probe, and waits for the text: the
    group registered as stopping, nothing signalled. Meanwhile the node's self-stop comes (`stop_turns`, as the
    watchdog makes it): it fails the turn, but sends no signal by number on that older probe and starts no stop clock;
    then the last member goes (its pgid could be a stranger's now) and the kill grace passes: the watchdog's
    `kill_due` sends nothing either. Once the read is done, the next reap probes again, finds the group gone and
    releases it: no signal was ever sent to that group (on main the reap's stop comes in the same hold as its probe)."""
    from test_hosted_sessions import session_env
    env = session_env(tmp_path)
    runner = env.node.sessions
    host = runner.host
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    s = host.sessions[sid]
    say(env, sid, f"Error: Session ID {sid} is already in use.")
    stuck = Stuck(sid)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    safety = threading.Timer(5.0, stuck.release.set)
    safety.start()

    def signalled():
        return (child.terminated, child.killed, [x for x in env.signals if x[0] == child.pid])
    try:
        looked(env)
        child.code = 1
        env.groups.add(child.pid)       # (a member of its group lives on)
        host_tick(env)
        assert s.final_read_wait and s.stopping_since is None and s.child is child, "its reap waits for the text"
        with runner.lock:
            runner._emit(host.stop_turns("the node lost the hub"))      # (the self-stop, during the wait)
        assert s.stopping_since is None and signalled() == (0, 0, []), "no signal on the older probe, no stop clock"
        env.groups.discard(child.pid)   # (the last member goes)
        env.clock.advance(host.kill_grace + 1)
        with runner.lock:
            assert host.kill_due() == []
        assert signalled() == (0, 0, []), "no KILL either"
    finally:
        stuck.release.set()
        safety.cancel()
    assert read_done(env, sid)
    tick(env, times=2)
    assert s.child is None and not host.groups.blocked(s.cwd), "probed again: gone, released"
    assert signalled() == (0, 0, []), "no signal was ever sent to that group"


@pytest.mark.parametrize("entry", ["the node's signal, kill and shutdown", "a direct shutdown"])
def test_a_shutdown_never_signals_a_reaped_leaders_group_whose_text_is_awaited(tmp_path, monkeypatch, entry):
    """(Sol's review of 5fa0b90) The same survivor branch (the leader reaped, a member alive at its reap's probe, the
    stderr read STUCK) when the node shuts down, through either entry: the node's own steps (`signal()`'s TERM to
    every session, `kill()`'s KILL after the grace, then `shutdown()`), or a direct `shutdown()` (the host's
    `stop_all`: its stop of each session, its grace, its bulk KILL). No TERM and no KILL reaches that group by
    number (that probe is all the evidence it is still the node's). Its checkout stays owned: the shutdown's final
    release finds a member, so the group is kept HELD (fenced, never signalled by number again) with the session's
    process handle, as C1 keeps any group not proved gone at shutdown; the turn fails as the shutdown fails it."""
    from test_hosted_sessions import session_env
    from agent_comms import node_groups
    env = session_env(tmp_path)
    runner = env.node.sessions
    host = runner.host
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    s = host.sessions[sid]
    token = s.group_token
    say(env, sid, f"Error: Session ID {sid} is already in use.")
    stuck = Stuck(sid)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    safety = threading.Timer(5.0, stuck.release.set)
    safety.start()

    def signalled():
        return (child.terminated, child.killed, [x for x in env.signals if x[0] == child.pid])
    try:
        looked(env)
        child.code = 1
        env.groups.add(child.pid)       # (a member of its group lives on)
        host_tick(env)
        assert host.awaiting_text(s) and signalled() == (0, 0, []), "its reap waits for the text"
        if entry == "the node's signal, kill and shutdown":
            runner.signal()
            assert signalled() == (0, 0, []), "no TERM from the node's signal"
            env.clock.advance(host.kill_grace + 1)
            runner.kill()
            assert signalled() == (0, 0, []), "no KILL from the node's kill"
        runner.shutdown()
        assert signalled() == (0, 0, []), "no TERM or KILL from the host's stop_all"
        assert s.child is child and host.groups.state(token) == node_groups.Groups.HELD, "its checkout kept, HELD"
        assert not host.groups.may_signal(token)
    finally:
        stuck.release.set()
        safety.cancel()


def test_a_release_held_only_by_the_stderr_wait_never_says_its_group_could_not_be_proved_gone(tmp_path, monkeypatch,
                                                                                               caplog):
    """(After the #141 merge) A process that ended after the pass's look, its stderr read STUCK: its release is held
    by the stderr wait alone (no absence check is made), across more than the kill grace (the fake clock). The
    retention line ("could not be proved gone") is never written for it, and its clock is not armed by it: that line
    would be untrue, as for a retained tail (#141, A4). The read let go, the next pass proves the group gone and
    releases it, still with no such line."""
    from test_hosted_sessions import session_env
    caplog.set_level(logging.WARNING)
    env = session_env(tmp_path)
    runner = env.node.sessions
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    s = runner.host.sessions[sid]
    say(env, sid, f"Error: Session ID {sid} is already in use.")
    stuck = Stuck(sid)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    safety = threading.Timer(5.0, stuck.release.set)
    safety.start()

    def lines():
        return [r.getMessage() for r in caplog.records if "could not be proved gone" in r.getMessage()]
    try:
        looked(env)
        child.code = 1
        host_tick(env)
        assert s.final_read_wait and s.child is child and runner.host.groups.blocked(s.cwd), "HELD, waiting"
        env.clock.advance(runner.host.kill_grace + 1)
        host_tick(env)
        assert s.final_read_wait and not stuck.release.is_set(), "still held by the stderr wait alone"
        assert lines() == [], lines()
    finally:
        stuck.release.set()
        safety.cancel()
    assert read_done(env, sid)
    tick(env)
    assert s.child is None and not runner.host.groups.blocked(s.cwd), "proved gone, released"
    assert lines() == [], lines()


@pytest.mark.parametrize("members", [False, True], ids=["its group gone", "members of its group left"])
def test_a_process_that_ended_after_the_look_with_a_prompt_read_is_reaped_in_main_s_tick(tmp_path, members):
    """(The orchestrator's option 1) The same process, its read PROMPT: the reap waits for the worker's result under
    the lock (within the pass's budget), and acts in that very tick, as main's in-place read does: the correction, and
    (its group gone) the turn's failure with the process's exit and the checkout admitting again, or (members left)
    the group's stop. The read ran on a worker."""
    from test_hosted_sessions import session_env
    env = session_env(tmp_path)
    runner = env.node.sessions
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    s = runner.host.sessions[sid]
    say(env, sid, f"Error: Session ID {sid} is already in use.")
    looked(env)
    child.code = 1
    if members:
        env.groups.add(child.pid)
    host_tick(env)
    assert not s.final_read_wait and s.resume is True, "corrected, in this tick"
    if members:
        assert child.terminated or [x for x in env.signals if x[0] == child.pid], "its group stopped, in this tick"
        return
    assert s.child is None
    [end] = ends(runner, sid)
    assert not end["ok"] and "exited (code 1)" in end["detail"], "the turn's failure, in this tick"
    assert not runner.host.groups.blocked(s.cwd)


def test_the_pass_s_budget_is_shared_and_bounds_the_real_watchdog_s_wait(tmp_path, monkeypatch):
    """(The orchestrator's option 1) Two sessions' processes end in one pass after its look, both reads STALLED. The
    pass waits under the lock 0.25 s for both TOGETHER (measured; not 0.5 s), then both reaps wait for a later pass.
    Meanwhile the deadline watchdog's own pass (`enforce_deadlines`, on another thread, again and again) waits for the
    lock at most the budget plus a margin. Once the reads complete, both settle as main settles them."""
    from test_hosted_sessions import P2, session_env
    assert BUDGET == 0.25, "the orchestrator's number"
    env = session_env(tmp_path)
    runner = env.node.sessions
    sids = [start(env, "first", project=p)["session_id"] for p in (PROJECT, P2)]
    tick(env)
    kids = children(env)
    assert len(kids) == 2
    for sid in sids:
        say(env, sid, f"Error: Session ID {sid} is already in use.")
    stuck = Stuck(*sids)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    safety = threading.Timer(3.0, stuck.release.set)
    safety.start()
    waits, stop = [], threading.Event()

    def watchdog():
        while not stop.is_set():
            began = time.monotonic()
            runner.enforce_deadlines()
            waits.append(time.monotonic() - began)
            time.sleep(0.005)
    try:
        looked(env)
        for child in kids:
            child.code = 1
        watch = threading.Thread(target=watchdog, daemon=True)
        watch.start()
        time.sleep(0.05)
        began = time.monotonic()
        host_tick(env)
        took = time.monotonic() - began
        time.sleep(0.05)
        stop.set()
        watch.join(2)
        assert not stuck.release.is_set()
        assert BUDGET - 0.02 <= took <= BUDGET + MARGIN, f"the pass waited {took:.3f} s for two stalled reads"
        assert max(waits) <= BUDGET + MARGIN, f"the watchdog's pass waited {max(waits):.3f} s"
        hosts = [runner.host.sessions[sid] for sid in sids]
        assert all(h.final_read_wait and h.child is not None for h in hosts), "both wait for a later pass"
    finally:
        stop.set()
        stuck.release.set()
        safety.cancel()
    assert read_done(env, sids[0])
    tick(env, times=2)
    assert [runner.host.sessions[sid].resume for sid in sids] == [True, True]
    assert all(msg(env, sid, 1)["state"] == "failed" for sid in sids)


def test_each_process_s_correction_reads_its_own_text(tmp_path):
    """Two processes of one session end before they were ever ready, each with its own stderr text: the first says the
    session already exists (the next process resumes it), the second that it does not (the next one creates it). Each
    correction applies ITS process's text (the key: incarnation, process handle, offset), never the other's: the third
    process starts with `--session-id`, as on main. The second message is queued behind the first, so the second
    process starts in the very pass that reaps the first (no pass with no process in between)."""
    from test_hosted_sessions import session_env
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    tick(env)
    one = children(env)[-1]
    send(env, sid, "second")
    tick(env)
    say(env, sid, f"Error: Session ID {sid} is already in use.")
    one.code = 1
    tick(env)
    assert len(children(env)) == 2, "the second process started in the pass that reaped the first"
    two = children(env)[-1]
    say(env, sid, f"No conversation found with session ID: {sid}")
    two.code = 1
    tick(env, times=2)
    send(env, sid, "third")
    tick(env)
    flags = ["--resume" if "--resume" in c["argv"] else "--session-id" for c in env.node.session_spawner.calls]
    assert flags == ["--session-id", "--resume", "--session-id"], flags


@pytest.mark.parametrize("member", [False, True], ids=["its group gone", "a member of its group left"])
def test_a_supervised_settlement_reads_its_pipes_once_and_waits_only_for_its_text(sup, tmp_path, monkeypatch, member):
    """(Supervised sessions share the path; their proof, stop and release are untouched) The supervised CLI exits
    before it was ever ready, its stderr saying the session already exists, and its stderr read is STUCK (the test
    lets it go): the pass that observes the exit settles it (in the proof phase, after the pass's look) and waits for
    the text out of the pass's 0.25 s budget, no longer. Deterministically then: its final pipe reads were made ONCE;
    its correction is remembered for its exact process (`start_mode_due`); the settlement WAITS (the turn unsettled, no
    correction, nothing published); and, a member of its group left (its supervisor runs on), nothing after the
    settlement runs before it: no cleanup stop (tests/test_supervised_facts.py's Q1: the natural outcome first). The
    read let go, a later pass applies it: `resume` corrected, the turn failed once with the process's own exit, the
    pipes not read again, and the launch released after the settlement, on its proof. (Sol's request after approval:
    the pin no longer depends on a worker's scheduling)"""
    from test_supervised_facts import SID, World, attached
    w = World(sup, tmp_path)
    reads = []
    real_reads = w.host._final_reads
    w.host._final_reads = lambda s, now, out: (reads.append(1), real_reads(s, now, out))[1]
    go = tmp_path / "member-go"
    w.send(f"crash leave-member {go}" if member else "crash")
    la = attached(w)
    stuck = Stuck(SID)
    safety = threading.Timer(20.0, stuck.release.set)
    try:
        with open(w.host.sessions_dir / f"{SID}.stderr.log", "a") as f:
            f.write(f"Error: Session ID {SID} is already in use.\n")
        monkeypatch.setattr(session_host, "open", stuck, raising=False)
        safety.start()
        assert w.until(lambda: w.s.sup_seen is not None), "the exit observed (and settled, in that same pass)"
        s = w.s
        assert stuck.entered.is_set() and not stuck.release.is_set(), "its stderr read was submitted, and is stuck"
        assert (s.sup_seen, s.sup_read, len(reads)) == ("exit", True, 1), "the final pipe reads, made once"
        assert s.start_mode_due == w.host._stderr_key(s), "the correction remembered, for this process"
        assert not s.sup_settled and s.resume is False, "the settlement waits: no correction yet"
        assert w.reported("turn_ended", 1) == [], "nothing settled or published"
        assert (s.sup_cleanup, s.stopping_since, s.sup_cmd) == (False, None, None), "no cleanup stop before it"
        stuck.release.set()
        assert w.until(lambda: w.s.sup_settled)
        assert len(reads) == 1, "the final pipe reads were made once"
        assert w.s.resume is True, "the correction, from the text, applied by a later pass"
        ends_ = w.reported("turn_ended", 1)
        assert len(ends_) == 1 and ends_[0]["detail"].startswith("the process exited (code 3)"), ends_
    finally:
        stuck.release.set()
        safety.cancel()
        go.write_text("")
    assert w.until(lambda: w.s.launch is not la), "released, on its proof"


# ------------------------------------------------------------ the provider ids' file, from memory


def test_an_ended_session_s_cleanup_never_reads_the_provider_ids_file_under_the_lock(tmp_path, monkeypatch):
    """(Sol's review of f04c435, finding 1) A Codex session, its thread on record, is closed; every read of the
    provider ids' file is STALLED meanwhile (an injected slow read, let go after 3 s at the latest). The passes that
    stop it, reap it and forget it (`_after_tick` -> `forget` -> `_record_provider_id`), and every listing's
    `keep_provider_ids`, never read the file under the runner lock: none of them waits (each pass well under the
    stall), and the session's record is dropped from the file, from the copy in memory, as main drops it."""
    import pathlib as pl
    from test_hosted_sessions import P2, CODEX_GRANT, codex_config, codex_handshake, codex_turn, session_env
    env = session_env(tmp_path, dispatch=CODEX_GRANT, config=codex_config)
    runner = env.node.sessions
    path = env.tmp / "laptop-logs" / session_host.PROVIDER_FILE
    sid = start(env, "first", agent="codex")["session_id"]
    tick(env)
    [one] = children(env)
    codex_handshake(env, one)
    codex_turn(env, one, "one")
    assert sid in json.loads(path.read_text())
    go, stalled = threading.Event(), []
    real_read_text = pl.Path.read_text

    def slow_read_text(self, *a, **kw):
        if self.name == session_host.PROVIDER_FILE:
            stalled.append(runner.lock.locked())
            go.wait(3)
        return real_read_text(self, *a, **kw)
    monkeypatch.setattr(pl.Path, "read_text", slow_read_text)
    safety = threading.Timer(3.0, go.set)
    safety.start()
    try:
        assert env.human.post(f"/api/hosted-sessions/{sid}/close").status_code == 200
        other = start(env, "another", agent="codex", project=P2)["session_id"]     # (opened meanwhile: `_open`)
        took = []
        for _ in range(4):
            began = time.monotonic()
            tick(env)
            took.append(time.monotonic() - began)
        assert sid not in runner.host.sessions, "ended, reaped and forgotten"
        assert other in runner.host.sessions, "the other session opened"
        assert max(took) < 1.0 and not go.is_set(), f"a pass waited on the stalled read: {took}"
        assert stalled == [], "the file was never read meanwhile"
    finally:
        go.set()
        safety.cancel()
    assert sid not in json.loads(path.read_text()), "its record dropped, as main drops it"


def test_with_no_copy_a_stalled_provider_ids_read_never_keeps_a_pass_from_its_reaps(tmp_path, monkeypatch, caplog):
    """(Sol's review of 6115ce9, finding 1) No copy of the provider ids' file, and every read of it STALLED (the
    worker's open, and any read on the loop's own thread, until the test lets them go). A Claude process ends before
    it was ready. The pass's look reads the file on a worker, waited for within the reader's bound (cut to 1 s here):
    the pass goes on to its reaps and the process is reaped and corrected in it; the loop's thread never reads the
    file; one content-free line. Let go, the file is read by a later look and the copy is known."""
    import pathlib as pl
    from test_hosted_sessions import session_env
    caplog.set_level(logging.WARNING)
    env = session_env(tmp_path)
    runner = env.node.sessions
    host = runner.host
    host.final_reads.seconds = 1.0
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    s = host.sessions[sid]
    say(env, sid, f"Error: Session ID {sid} is already in use.")
    go, on_loop = threading.Event(), []
    real_read_text = pl.Path.read_text

    def slow_open(path, mode="r", *a, **kw):
        if str(path).endswith(session_host.PROVIDER_FILE):
            go.wait(3)
        return builtins.open(path, mode, *a, **kw)

    def slow_read_text(self, *a, **kw):
        if self.name == session_host.PROVIDER_FILE:
            on_loop.append(threading.current_thread().name)
            go.wait(3)
        return real_read_text(self, *a, **kw)
    monkeypatch.setattr(session_host, "open", slow_open, raising=False)
    monkeypatch.setattr(pl.Path, "read_text", slow_read_text)
    safety = threading.Timer(3.0, go.set)
    safety.start()
    try:
        host._ids_mem = None
        child.code = 1
        began = time.monotonic()
        tick(env)
        took = time.monotonic() - began
        assert not go.is_set() and took < 2.0, f"the pass took {took:.2f} s"
        assert s.child is None and s.resume is True, "reaped and corrected in that pass"
        assert on_loop == [], "the file was never read on the loop's thread"
        assert host._ids_mem is None
        lines = [r.getMessage() for r in caplog.records if session_host.PROVIDER_FILE in r.getMessage()]
        assert lines == [f"{session_host.PROVIDER_FILE} could not be read within 1 s; its records wait for a later "
                         "read"], lines
        began = time.monotonic()
        tick(env)       # (still stalled: the read on its worker is not made again)
        assert time.monotonic() - began < 0.5 and len(host.final_reads.running) == 1, "one worker held, no more"
    finally:
        go.set()
        safety.cancel()
    assert until(lambda: (tick(env), host._ids_mem is not None)[1], 10), "read by a later look once it can be"


def test_a_provider_ids_file_of_invalid_utf8_is_mains_invalid_record(tmp_path):
    """(Sol's review of 6115ce9, finding 2) The provider ids' file holds bytes that are not UTF-8 (beside a record
    that would be valid). The runner starts (no exception: main took the decoding error as a ValueError) and its
    copy is `{}`, main's answer for a file that is not a record; the worker's whole-file read answers the same (a
    strict decoding: a lenient one would keep the valid-looking record)."""
    import test_providers_codex as cx
    logs = tmp_path / "logs"
    logs.mkdir()
    path = logs / session_host.PROVIDER_FILE
    path.write_bytes(b'{"' + A.encode() + b'": "' + cx.CHILD.encode() + b'", "x": "\xff\xfe"}')
    runner = real_runner(tmp_path)
    try:
        assert runner.host._ids_mem == {}, "main's invalid record"
        fr = session_host.FinalReads()
        fr.start()
        try:
            fr.submit(("provider-ids", 1), None, path, 0, whole=True)
            fr.wait()
            got = fr.result(("provider-ids", 1))
            assert got.startswith(session_host.WHOLE_READ)
            assert runner.host._parse_ids(got[len(session_host.WHOLE_READ):]) == {}
        finally:
            fr.stop()
    finally:
        runner.shutdown()


@pytest.mark.parametrize("copy, fail_first_write", [
    ("a good copy", False), ("no copy, readable at the correction", False), ("no copy, unreadable through it", False),
    ("no copy, unreadable through it", True), ("no copy, unreadable through it", "then a newer thread")],
    ids=["a good copy", "no copy, readable at the correction", "no copy, unreadable through it",
         "no copy, unreadable through it, its first write failing",
         "no copy, unreadable through it, its first write failing, then a newer thread recorded"])
def test_a_failed_provider_ids_read_never_costs_a_siblings_record(tmp_path, caplog, monkeypatch, copy,
                                                                  fail_first_write):
    """(Sol's reviews: of 692331a, finding 2; of f04c435, finding 2) A Codex session and a sibling's record are in
    the provider ids' file. A read of the file then FAILS for a moment (EACCES): main's reader answers `{}`, and the
    copy in memory is left as it was. The file is readable again when Codex refuses the session's resume: the fresh
    start is put on record beside the sibling's record, BEFORE the failure is published, as main (which rereads the
    file there) puts it. With no copy at all (every read failed so far, the pass's look's too) and the file readable
    again by the correction: it is read on a worker within the pass's budget, and the same. Unreadable through the
    refusal: nothing is written over records it does not know (one content-free line); the mark waits, and the pass's
    look writes it, beside the sibling's record, once it can read the file."""
    import test_providers_codex as cx
    from test_hosted_sessions import P2, CODEX_GRANT, codex_config, codex_handshake, codex_turn, session_env
    caplog.set_level(logging.WARNING)
    env = session_env(tmp_path, dispatch=CODEX_GRANT, config=codex_config)
    runner = env.node.sessions
    host = runner.host
    path = env.tmp / "laptop-logs" / session_host.PROVIDER_FILE
    sid = start(env, "first", agent="codex")["session_id"]
    tick(env)
    [one] = children(env)
    codex_handshake(env, one)
    codex_turn(env, one, "one")
    one.code = 0
    tick(env)
    sib = start(env, "first", agent="codex", project=P2)["session_id"]
    tick(env)
    codex_handshake(env, children(env)[-1], thread=cx.CHILD)      # (the sibling's own thread, on record)
    before = json.loads(path.read_text())
    assert before[sib] == cx.CHILD and sid in before
    failed, order = [], []
    real_keep, real_write, real_fail = host.keep_provider_ids, host._write_provider_ids, host._fail_start
    host._write_provider_ids = lambda ids: (order.append("written"), real_write(ids))[1]
    host._fail_start = lambda s, detail, out: (order.append("failure published"), real_fail(s, detail, out))[1]

    def keep_failing(session_ids):
        # (between the pass's look and its tick: a read of the file fails, EACCES, and leaves the copy as it was; the
        # file is readable again by the time the same pass's tick makes the correction)
        path.chmod(0)
        try:
            failed.append(host._provider_ids() == {})
            return real_keep(session_ids)
        finally:
            path.chmod(0o600)

    def readable_again(session_ids):
        # (the pass's look failed to read the file; it is readable again before the same pass's correction)
        path.chmod(0o600)
        return real_keep(session_ids)
    try:
        send(env, sid, "second")
        tick(env)
        gone = children(env)[-1]
        gone.emit(cx.reply(1, cx.INIT_RESULT))
        tick(env)
        gone.emit(cx.reply(2, error=cx.NO_ROLLOUT))
        if copy == "a good copy":
            host.keep_provider_ids = keep_failing
        else:
            path.chmod(0)       # (no good copy: every read so far failed; the look's read fails too)
            assert host._provider_ids() == {}, "the failed read: main's answer"
            host._ids_mem = None
            if copy == "no copy, readable at the correction":
                host.keep_provider_ids = readable_again
        order.clear()
        tick(env)
        host.keep_provider_ids = real_keep
    finally:
        host.keep_provider_ids = real_keep
        if copy != "no copy, unreadable through it":
            path.chmod(0o600)
    assert failed in ([], [True]), failed
    lines = [r.getMessage() for r in caplog.records if session_host.PROVIDER_FILE in r.getMessage()]
    if copy != "no copy, unreadable through it":
        assert json.loads(path.read_text()) == {**before, sid: None}, "the fresh start, beside the sibling's record"
        assert order == ["written", "failure published"], "put on record before the failure is published, as main"
        assert lines == []
        return
    path.chmod(0o600)
    assert json.loads(path.read_text()) == before, "nothing written over records it does not know"
    assert order == ["failure published"]
    assert lines == [f"session {sid}: its provider id's record waits until {session_host.PROVIDER_FILE} can be "
                     "read"], lines
    assert host._ids_mem is None
    if fail_first_write:
        # (Sol's review of 6115ce9, finding 3) the file is readable again, but the first write after it fails
        real_replace, failures = session_host.os.replace, []

        def replace_failing_once(src, dst, *a, **kw):
            if str(dst).endswith(session_host.PROVIDER_FILE) and not failures:
                failures.append(1)
                raise OSError(5, "injected")
            return real_replace(src, dst, *a, **kw)
        monkeypatch.setattr(session_host.os, "replace", replace_failing_once)
        host.prefetch_final_reads()
        assert failures and json.loads(path.read_text()) == before, "the first write failed"
        assert host._ids_pending == {sid: None}, "the mark still waits"
    if fail_first_write == "then a newer thread":
        # (Sol's review of 8c21561) every write that holds the old mark keeps failing, while the session's next
        # process starts a NEW thread, recorded by a write that succeeds; then writes succeed again: the older mark
        # must never be written over the newer thread's id
        marker_writes = []

        def replace_failing_marks(src, dst, *a, **kw):
            if str(dst).endswith(session_host.PROVIDER_FILE) and json.loads(pathlib.Path(src).read_text()).get(
                    sid, "absent") is None and sid in json.loads(pathlib.Path(src).read_text()):
                marker_writes.append(1)
                raise OSError(5, "injected")
            return real_replace(src, dst, *a, **kw)
        monkeypatch.setattr(session_host.os, "replace", replace_failing_marks)
        send(env, sid, "third")
        tick(env)
        fresh = children(env)[-1]
        fresh.emit(cx.reply(1, cx.INIT_RESULT))
        tick(env)
        codex_handshake(env, fresh, thread=cx.CHILD)
        assert marker_writes, "the old mark's retries failed meanwhile"
        assert json.loads(path.read_text())[sid] == cx.CHILD, "the newer thread's id, written"
        monkeypatch.setattr(session_host.os, "replace", real_replace)
        tick(env, times=2)
        assert json.loads(path.read_text()) == {**before, sid: cx.CHILD}, "never the older mark over it"
        assert host._ids_pending == {}
        return
    host.prefetch_final_reads()     # (the pass's look alone, no lock held)
    assert json.loads(path.read_text()) == {**before, sid: None}, "the waiting mark written once a copy is known"
    assert host._ids_pending == {}


# ------------------------------------------------------------ the live start_failed path: no stderr correction there


OPTION_A = ("the live start_failed path (session_host._on_event) cannot wait for a stderr text: build it first "
            "(DESIGN_NOTES_FINAL_READS.md, Option A): when _correct_start_mode returns False there, stop the process "
            "but hold the state's save and the failure's publication (its own detail) until a later pass applies the "
            "correction, and let no process start for the session meanwhile")


def start_failed_violations(modules) -> list[str]:
    """Every provider session class (one with `session_exists`) in a module whose code can raise `start_failed` (the
    kind, as a string in its code: comments do not count), that would read the stderr log for its start mode
    (`start_mode_reads_stderr` not False; missing is True, as `SessionHost._stderr_due` takes it)."""
    import ast
    out = []
    for module in modules:
        tree = ast.parse(inspect.getsource(module))
        raises = any(isinstance(n, ast.Constant) and n.value == "start_failed" for n in ast.walk(tree))
        if not raises:
            continue
        for name, cls in vars(module).items():
            if (inspect.isclass(cls) and cls.__module__ == module.__name__ and hasattr(cls, "session_exists")
                    and getattr(cls, "start_mode_reads_stderr", True) is not False):
                out.append(f"{module.__name__}.{name} can raise start_failed and reads stderr for its start mode: "
                           + OPTION_A)
    return out


def test_a_live_start_failed_whose_correction_is_not_done_says_it_once(tmp_path, monkeypatch, caplog):
    """(The independent review, S1) Runtime guard beside the static pin: a session whose provider decides from its
    stderr (here Claude, which raises no `start_failed` itself: the event is injected) meets the live `start_failed`
    path with its stderr text not in memory (its read stuck, the pass's budget spent): the correction is skipped and
    said once, content-free (the session id only); the failure goes on as main's. Codex's real `start_failed` (its
    refused thread/resume, which needs no text) says nothing of the kind."""
    from agent_comms.providers import Event
    from test_hosted_sessions import session_env
    caplog.set_level(logging.WARNING)
    env = session_env(tmp_path)
    runner = env.node.sessions
    host = runner.host
    sid = start(env, "first")["session_id"]
    tick(env)
    s = host.sessions[sid]
    assert s.child is not None and not s.ready
    stuck = Stuck(sid)
    monkeypatch.setattr(session_host, "open", stuck, raising=False)
    safety = threading.Timer(5.0, stuck.release.set)
    safety.start()
    try:
        host._locked_wait_left = 0.0        # (the pass's budget spent)
        out = []
        with runner.lock:
            host._on_event(s, Event("start_failed", detail="refused"), runner.clock(), out)
        lines = [r.getMessage() for r in caplog.records if "start-mode correction was skipped" in r.getMessage()]
        assert lines == [f"session {sid}: its start-mode correction was skipped: its stderr text was not in memory"]
        assert any(e.kind == "turn_ended" and not e.ok for e in out), "the failure, as main's"
    finally:
        stuck.release.set()
        safety.cancel()
    caplog.clear()
    golden.run_codex(tmp_path / "codex")
    assert not [r for r in caplog.records if "start-mode correction was skipped" in r.getMessage()]


def provider_modules():
    import importlib
    import pkgutil
    from agent_comms import providers
    return [importlib.import_module(f"agent_comms.providers.{m.name}") for m in pkgutil.iter_modules(providers.__path__)]


def test_no_provider_that_raises_start_failed_reads_stderr_for_its_start_mode():
    """(The orchestrator's decision on Sol's review of f04c435, finding 3: option B) A stderr-dependent start-mode
    correction is not supported on the live `start_failed` path: `_on_event` applies the correction and publishes the
    failure in the same step, with no deferral. So no provider may both raise `start_failed` and decide its start
    mode from stderr. On main: Codex raises it and decides from its protocol (False); Claude decides from stderr and
    never raises it."""
    from agent_comms.providers import claude, codex
    mods = provider_modules()
    assert claude in mods and codex in mods
    assert start_failed_violations(mods) == [], start_failed_violations(mods)


def test_the_start_failed_pin_fails_for_a_provider_that_has_both(tmp_path, monkeypatch):
    """The pin's own check: a provider module whose session class raises `start_failed` and reads stderr (a synthetic
    one, written to a file and imported) is reported, with what to build; with `start_mode_reads_stderr = False`, or
    raising no `start_failed`, it is not."""
    import importlib
    import sys

    def provider(name, flag, raises):
        (tmp_path / f"{name}.py").write_text(
            "from agent_comms.providers import Event\n\n\n"
            "class BothSession:\n"
            + (f"    start_mode_reads_stderr = {flag}\n" if flag is not None else "")
            + "    def session_exists(self, stderr):\n        return None\n\n"
            "    def refused(self):\n"
            + (f"        return [Event({'start_failed'!r}, detail='x')]\n" if raises else "        return []\n"))
        return importlib.import_module(name)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        both = provider("fr_both_provider", True, True)
        missing = provider("fr_missing_flag_provider", None, True)
        fine = provider("fr_protocol_provider", False, True)
        quiet = provider("fr_quiet_provider", True, False)
        [line] = start_failed_violations([both])
        assert line.startswith("fr_both_provider.BothSession can raise start_failed") and "Option A" in line
        assert len(start_failed_violations([missing])) == 1, "a missing flag reads stderr"
        assert start_failed_violations([fine, quiet]) == []
    finally:
        for name in ("fr_both_provider", "fr_missing_flag_provider", "fr_protocol_provider", "fr_quiet_provider"):
            sys.modules.pop(name, None)


# ------------------------------------------------------------ unchanged: a last frame wins over the exit failure


def test_a_result_read_with_the_exit_still_settles_the_turn_through_the_node(tmp_path):
    """(Unchanged by this PR; passes on main too) A process writes its turn's result and exits (code 1) before the
    node's next pass: the reap's final read takes the result first, so the turn is done with its reply, not failed by
    the exit."""
    from test_hosted_sessions import session_env
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    child.emit(init(sid), result(sid, text="made it"))
    child.code = 1
    tick(env, times=2)
    v = show(env, sid)
    assert (msg(env, sid, 1)["state"], v["reply"]) == ("done", "made it")
