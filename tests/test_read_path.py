"""PS1: the shared read path keeps a batch's unprocessed frames (all sessions). DESIGN_NOTES "The shared read path
keeps a batch's unprocessed frames (all sessions)": a raise after a frame's commit point is RECOVERABLE (the rest of
the read retained with its child and handled once, in order, before anything newer); a raise before or inside it is
TERMINAL at main's boundary, with the read's later frames accounted (teed and counted, never fed). Every frame here is
parsed by the real provider adapters (Claude's stream-json, Codex's app-server JSON-RPC); the claims about a real
process are made with the stand-in CLIs through real pipes. The supervised path is pinned in
tests/test_supervised_facts.py (`test_r4_a_save_that_fails_after_a_frame_batch_…`, pass-read: a real child under its
supervisor)."""

import dataclasses
import errno
import json
import logging
import os
import re
import time
from pathlib import Path

import pytest

from agent_comms import session_host
from agent_comms.session_host import STATE_FILE, SessionHost

import test_providers_codex as cx
from conftest import PROJECT, golden_compare
from test_claude_transcripts import tool_use
from test_session_host import (ROOT, SID, FakeSessionChild, codex_host, codex_ready, henv, init, kinds,  # noqa: F401
                               make_host, open_session, real_codex_host, real_host, result, turn_end, written)

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "read_path_multiframe_main.json"
INJECTED = "injected: no space left on the device"


def failing_saves(host, times, when=lambda: True):
    """The host's state save fails (ENOSPC) while it handles a read (`_take_lines`, `_take_unread`) when `when()` holds,
    `times` times at most; every other save is real. Returns the counters."""
    seen = {"failed": 0, "reading": 0}
    real_save, real_take, real_unread = host._save_state, host._take_lines, host._take_unread

    def reading(fn):
        def wrapped(*a, **k):
            seen["reading"] += 1
            try:
                return fn(*a, **k)
            finally:
                seen["reading"] -= 1
        return wrapped

    def save():
        if seen["reading"] and seen["failed"] < times and when():
            seen["failed"] += 1
            raise OSError(errno.ENOSPC, INJECTED)
        return real_save()
    host._save_state, host._take_lines, host._take_unread = save, reading(real_take), reading(real_unread)
    return seen


def no_content_logged(caplog, *secrets):
    """No log line carries frame content, message text or the exception's text."""
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (INJECTED,) + secrets:
        assert secret not in text, secret


def started(henv, *texts):
    s = open_session(henv)
    mids = [henv.host.send(SID, t) for t in texts]
    henv.host.tick()
    [child] = henv.spawner.children
    return s, child, mids


# ------------------------------------------------------------ recoverable: Claude


def test_three_frames_whose_first_raises_after_its_commit_the_second_and_third_are_handled_once_in_order(
        henv, caplog):
    """A batch of three frames: the turn's `init` (ONE line, TWO events: `ready` and `turn_started`), a tool use, the
    result. The `ready` event's state save fails AFTER its commit point. The `turn_started` of the same line, the tool
    use and the result are still handled, once each, in order (retained, then handled by the pass's own read); the
    session is not ended; each line is in the transcript once; the log says which kind and the exception type only."""
    caplog.set_level(logging.WARNING)
    s, child, [mid] = started(henv, "first")
    fault = failing_saves(henv.host, 1, lambda: s.ready)
    child.emit(init(), tool_use("toolu_01", name="Read"), result(text="SECRET-REPLY"))
    events = henv.host.tick()
    assert fault["failed"] == 1
    assert kinds(events) == [("turn_started", mid), ("turn_ended", mid)], kinds(events)
    assert events[1].ok and events[1].text == "SECRET-REPLY" and not s.ended and s.unread is None
    assert s.ready and s.provider_id == SID and s.frame_faults == 1
    assert len(henv.host.transcript_path(SID).read_text().splitlines()) == 3, "each line teed once"
    assert any("a ready frame was handled but a step after it failed (OSError)" in r.getMessage()
               for r in caplog.records)
    no_content_logged(caplog, "SECRET-REPLY", "toolu_01")


def test_a_raise_after_the_last_frames_publication_keeps_nothing_and_the_next_turn_is_written(henv):
    """The raise in the LAST frame: the result's turn end is PUBLISHED, then its save fails. Its idempotent step
    (`_forget_restart`) is completed; nothing is retained (nothing came after it); the turn ends once, ok; the next
    message is written on the same pass."""
    s, child, [first, second] = started(henv, "first", "second")
    s.restart_by = "someone"      # (a restart's mark: forgotten once the turn settles, even after the fault)
    fault = failing_saves(henv.host, 1, lambda: s.in_flight is None)
    child.emit(init(), result())
    events = henv.host.tick()
    assert fault["failed"] == 1
    assert kinds(events) == [("turn_started", first), ("turn_ended", first), ("delivered", second)], kinds(events)
    assert events[1].ok and s.unread is None and s.restart_by is None and not s.ended
    assert child.turns() == ["first", "second"]


def test_an_idempotent_step_after_the_publication_that_raises_is_completed_by_the_recovery(henv):
    """The turn end is published, then its idempotent step (`_forget_restart`, the restart's mark) raises once: the
    recovery completes it (the mark is forgotten), the turn ends once, and the session goes on."""
    s, child, [first, second] = started(henv, "first", "second")
    s.restart_by = "someone"
    real_forget, raised = henv.host._forget_restart, []

    def forget(s_):
        if not raised:
            raised.append(1)
            raise RuntimeError("once")
        return real_forget(s_)
    henv.host._forget_restart = forget
    after_read, real_take = [], henv.host._take_lines
    henv.host._take_lines = lambda *a: (real_take(*a), after_read.append(s.restart_by))[0]
    child.emit(init(), result())
    events = henv.host.tick()
    assert raised and after_read[0] is None, "completed by the recovery itself, in the read that faulted"
    assert s.restart_by is None and s.frame_faults == 1 and not s.ended
    assert kinds(events) == [("turn_started", first), ("turn_ended", first), ("delivered", second)]


def test_the_fault_bound_counts_per_process_incarnation(henv):
    """FRAME_FAULTS_MAX recoverable faults in one process; that process exits and the next message starts a new one;
    one more fault there is recoverable again (the count is the incarnation's, not the session's)."""
    s, child, mids = started(henv, "one", "two")
    fault = failing_saves(henv.host, session_host.FRAME_FAULTS_MAX + 1)
    child.emit(init(), result())                 # two faults: `ready`'s save and the turn end's
    henv.host.tick()
    child.emit(init(), result())                 # a third: the second turn's end
    henv.host.tick()
    assert fault["failed"] == session_host.FRAME_FAULTS_MAX and not s.ended
    child.code = 0                               # the process exits; the next message starts another
    henv.host.tick()
    third = henv.host.send(SID, "three")
    henv.host.tick()
    new = henv.spawner.children[-1]
    assert new is not child and s.child is new
    new.emit(init(), result())                   # a fourth fault, the new process's first
    events = henv.host.tick()
    assert fault["failed"] == session_host.FRAME_FAULTS_MAX + 1 and not s.ended and s.frame_faults == 1
    assert ("turn_ended", third) in kinds(events)


def test_a_stopping_processs_ready_whose_save_raises_keeps_the_resume_and_its_read(henv):
    """A process whose turn was given up (cancelled: it is being stopped) writes its first `init` and a result. Main
    keeps that the provider's session now exists (`resume`) and saves it; that save fails AFTER `resume` is set:
    recoverable. The session is not ended, `resume` holds (the next process resumes, never starts anew), the late
    result is dropped as main drops a stopping process's turn events, and both lines are in the transcript once."""
    s, child, [mid] = started(henv, "first")
    child.exits_on_terminate = False
    henv.host.cancel(SID, mid, "cancelled by its sender")
    assert s.stopping_since is not None and not s.resume
    fault = failing_saves(henv.host, 1, lambda: s.resume)
    child.emit(init(), result(text="LATE"))
    events = henv.host.tick()
    assert fault["failed"] == 1 and s.resume and not s.ended
    assert s.unread is not None, "a stopping process is read once a pass (its own step): its result waits for the next"
    events += henv.host.tick()
    assert s.unread is None and not s.ended
    assert [e for e in events if e.kind == "turn_ended"] == [], "its late turn events dropped, as on main"
    assert len(henv.host.transcript_path(SID).read_text().splitlines()) == 2, "each line teed once"


def test_two_raises_in_one_batch_each_frame_is_handled_once(henv):
    """Two raises in one batch: `ready`'s save (in the tick's first read) and the turn end's save (in the pass's own
    read, handling the retained tail). Both are recoverable: every frame is handled once, in order, and the fault
    count is two. The second fault's tail (the last frame) is retained into the next pass, which handles it first."""
    s, child, [mid] = started(henv, "first")
    fault = failing_saves(henv.host, 2)
    child.emit(init(), tool_use("toolu_01", name="Read"), result(), tool_use("toolu_02", name="Read"))
    events = henv.host.tick()
    assert fault["failed"] == 2 and s.frame_faults == 2
    assert kinds(events) == [("turn_started", mid), ("turn_ended", mid)] and events[1].ok
    assert s.unread is not None and len(s.unread[1]) == 1, "the last frame retained into the next pass"
    assert henv.host.tick() == [] and s.unread is None and not s.ended
    assert len(henv.host.transcript_path(SID).read_text().splitlines()) == 4, "each line teed once"


def test_a_raise_in_a_turn_ends_handling_then_the_next_turns_frames_correlate_to_their_own_turn(henv):
    """A raise in a turn end's handling (after its publication), a frame after it in the same read: that frame is
    handled BEFORE the next turn is staged (no turn written over retained work), and the next turn's first frame and
    result correlate to the next turn, never to the first."""
    s, child, [first, second] = started(henv, "first", "second")
    fault = failing_saves(henv.host, 1, lambda: s.in_flight is None)
    staged = []
    real_write = henv.host._write

    def write(s_, now, out):
        staged.append(s_.unread)
        return real_write(s_, now, out)
    henv.host._write = write
    child.emit(init(), result(text="ONE"), tool_use("toolu_09", name="Read"))
    events = henv.host.tick()
    assert fault["failed"] == 1
    assert kinds(events) == [("turn_started", first), ("turn_ended", first), ("delivered", second)]
    assert staged and all(u is None for u in staged), "nothing staged while the read's tail was retained"
    child.emit(init(), result(text="TWO"))
    events = henv.host.tick()
    assert kinds(events) == [("turn_started", second), ("turn_ended", second)]
    assert events[1].text == "TWO" and events[1].ok


def test_no_new_turn_is_staged_while_a_tail_is_still_retained_after_the_passs_own_read(henv):
    """A second fault while the pass's own read handles the retained tail leaves part of it retained at the point
    where the pass would stage the next turn: nothing is staged or written in that pass; the next pass handles the tail
    first, then stages the next turn."""
    s, child, [first, second] = started(henv, "first", "second")
    fault = failing_saves(henv.host, 2)
    child.emit(init(), result(text="ONE"), tool_use("toolu_01", name="Read"), tool_use("toolu_02", name="Read"))
    events = henv.host.tick()
    assert fault["failed"] == 2 and s.unread is not None
    assert kinds(events) == [("turn_started", first), ("turn_ended", first)], "the second turn not staged"
    assert child.turns() == ["first"]
    events = henv.host.tick()
    assert s.unread is None and kinds(events) == [("delivered", second)]
    assert child.turns() == ["first", "second"]


def test_a_batch_split_across_two_reads_the_retained_tail_comes_first_and_no_newer_batch_while_retained(henv):
    """The read's tail is retained across a read boundary: the next `_read` handles it BEFORE reading anything newer.
    While a tail is still retained (a second fault during its handling), no newer batch is read at all (one
    outstanding batch per child)."""
    s, child, [mid] = started(henv, "first")
    host = henv.host
    reads = []
    real_read_lines = child.read_lines
    child.read_lines = lambda: (reads.append(1), real_read_lines())[1]
    fault = failing_saves(host, 2)
    child.emit(init(), result(text="ONE"), tool_use("toolu_01", name="Read"))
    out = []
    host._read(s, host.clock(), out)          # the `ready` save fails: [turn_started] + [result, tool use] retained
    assert fault["failed"] == 1 and s.unread is not None and len(reads) == 1
    child.emit(result(text="LATER"))          # a newer batch waits in the pipe
    host._read(s, host.clock(), out)          # the turn end's save fails: [tool use] retained; nothing newer read
    assert fault["failed"] == 2 and s.unread[0] == [] and len(s.unread[1]) == 1 and len(reads) == 1
    assert [e.kind for e in out] == ["turn_started", "turn_ended"] and out[1].text == "ONE"
    host._read(s, host.clock(), out)          # the tail first, then the newer batch
    assert s.unread is None and len(reads) == 2
    assert [e.kind for e in out] == ["turn_started", "turn_ended"], "the late result belongs to no turn in flight"


def test_a_retained_tail_whose_process_was_replaced_is_dropped_and_never_fed_to_the_new_one(henv, caplog):
    """An exit and a replacement child before the retry: the retained tail is bound to the child it came from. It is
    dropped (counted in the log), never fed to the new process's adapter or stream, and the new child's own frames
    are handled. (No path of main detaches a child without its last reads, which handle a retained tail first: this is
    the defence, built by replacing the child after a real fault.)"""
    caplog.set_level(logging.WARNING)
    s, child, [mid] = started(henv, "first")
    fault = failing_saves(henv.host, 1, lambda: s.ready)
    out = []
    child.emit(init(), result(text="OLD-PROCESS"))
    henv.host._read(s, henv.host.clock(), out)
    assert fault["failed"] == 1 and s.unread is not None and s.unread_of is child
    fed = []
    new = FakeSessionChild(4242)
    s.child = new
    real_feed = s.provider.feed
    s.provider.feed = lambda line: (fed.append(line), real_feed(line))[1]
    henv.host._read(s, henv.host.clock(), out)
    assert s.unread is None and fed == [], "nothing of the old process fed"
    assert [e.kind for e in out] == [], "neither its turn start nor its result handled"
    assert any("kept from an earlier process were dropped" in r.getMessage() for r in caplog.records)
    no_content_logged(caplog, "OLD-PROCESS")


def test_a_handler_that_raises_every_time_is_bounded_visible_and_the_other_frames_are_handled(henv, caplog):
    """Every save made while handling a read fails. Each fault is recoverable, logged by type, and the session's other
    frames go on being handled (three turns end, each once, ok), up to FRAME_FAULTS_MAX faults in the incarnation; the
    next one is TERMINAL: main's boundary ends the session with "host error: OSError". Bounded, never wedged."""
    caplog.set_level(logging.WARNING)
    s, child, mids = started(henv, "one", "two", "three")
    fault = failing_saves(henv.host, 100)
    ends = []
    for n in range(3):
        child.emit(init(), result(text=f"R{n}"))
        ends += [e for e in henv.host.tick() if e.kind in ("turn_ended", "ended")]
    assert [(e.kind, e.message_id, e.ok) for e in ends[:3]] == [("turn_ended", m, True) for m in mids]
    assert fault["failed"] == session_host.FRAME_FAULTS_MAX + 1
    assert s.ended and ends[-1].kind == "ended" and ends[-1].detail == "host error: OSError", ends
    warnings = [r.getMessage() for r in caplog.records if "a step after it failed" in r.getMessage()]
    assert len(warnings) == session_host.FRAME_FAULTS_MAX
    no_content_logged(caplog, "R0", "R1", "R2")


class SliceCountingBatch(list):
    """A read's batch that counts every slice taken of it (the tail a recoverable fault would retain)."""

    def __init__(self, items):
        super().__init__(items)
        self.slices = 0

    def __getitem__(self, key):
        if isinstance(key, slice):
            self.slices += 1
        return super().__getitem__(key)


def _final_read_tail(henv):
    """A process whose final read (the reap's last reads) retains its native result: the session, its child."""
    s, child, [mid] = started(henv, "first")
    batch = [json.dumps(init()).encode(), json.dumps(result(text="NATIVE")).encode()]
    script = [[], batch]
    child.read_lines = lambda: script.pop(0) if script else []
    failing_saves(henv.host, 1, lambda: s.ready)
    child.code = 0
    return s, child


UNPROVED = "could not be proved gone"


def test_a_release_kept_back_only_by_a_retained_tail_never_says_the_group_was_unproved(henv, caplog):
    """(PS1b, A4) The group IS proved gone; only the retained tail keeps its release back. The checkout stays fenced
    (admission blocked) and the child attached, but the one-shot retention line is not armed: asked again past the
    kill grace with the tail still there, nothing says "could not be proved gone". The next pass handles the tail and
    the release succeeds; admission opens."""
    caplog.set_level(logging.WARNING)
    s, child = _final_read_tail(henv)
    token = s.group_token
    henv.host.tick()
    assert s.child is child and s.unread is not None and henv.host.groups.blocked(henv.work)
    assert token not in henv.host.groups.refused, "the retention line's clock was not started"
    henv.clock.advance(henv.host.kill_grace + 1)
    assert henv.host._release(s, child) is False and henv.host.groups.blocked(henv.work)
    assert not any(UNPROVED in r.getMessage() for r in caplog.records)
    henv.host.tick()
    assert s.child is None and not henv.host.groups.blocked(henv.work), "released once the tail was handled"
    assert not any(UNPROVED in r.getMessage() for r in caplog.records)


def test_a_release_whose_absence_check_fails_still_arms_the_retention_line(henv, caplog):
    """(PS1b, A4) The other outcome: the group is NOT proved gone (its absence check fails), a tail retained too. The
    token is HELD and fenced as before, and the retention line is armed: past the kill grace it says the group could
    not be proved gone, once."""
    caplog.set_level(logging.WARNING)
    s, child = _final_read_tail(henv)
    token = s.group_token
    henv.host._proved_gone = lambda c: False
    henv.host.tick()
    assert s.child is child and henv.host.groups.blocked(henv.work) and token in henv.host.groups.refused
    henv.clock.advance(henv.host.kill_grace + 1)
    assert henv.host._release(s, child) is False
    assert sum(UNPROVED in r.getMessage() for r in caplog.records) == 1


def test_a_fault_first_met_in_the_final_reads_hands_over_the_result_before_the_turn_is_settled(henv):
    """(Review F2; second review F2; third review) The process writes its turn's `init` and its native result and
    exits; the pass's first read finds nothing, so the batch is first read by the reap's LAST reads. The `ready` save
    fails there (recoverable): the result is retained. In THAT host pass nothing more is read or handled for it (no
    second pipe batch, the retained handler not run), the exit is not settled and the child is not let go: it stays
    attached and HELD (its checkout fenced). The NEXT pass's read handles the tail first; only then is the exit
    settled and the child released. The turn ends once with its native result, never failed as "exited"."""
    s, child, [mid] = started(henv, "first")
    batch = [json.dumps(init()).encode(), json.dumps(result(text="NATIVE")).encode()]
    later = [json.dumps(tool_use("toolu_09", name="Read")).encode()]     # (a member still writing, say)
    script, reads = [[], batch, later], []
    child.read_lines = lambda: (reads.append(1), script.pop(0) if script else [])[1]
    fault = failing_saves(henv.host, 1, lambda: s.ready)
    child.code = 0
    events = henv.host.tick()
    assert fault["failed"] == 1 and script == [later], "the batch read by the last reads; the later one not yet"
    assert len(reads) == 2, ("the pass's read and main's ONE final read; nothing more in this pass", len(reads))
    assert [e for e in events if e.kind == "turn_ended"] == [], "the retained result not handled in this pass"
    assert s.child is child and s.unread is not None and henv.host.groups.blocked(henv.work), "attached, fenced"
    events = henv.host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert [(e.message_id, e.ok, e.text) for e in ends] == [(mid, True, "NATIVE")], ends
    assert s.child is None and s.unread is None and not s.ended


def test_the_shutdowns_last_read_finishes_a_retained_tail_with_no_new_pipe_batch(henv):
    """(Third review) The node's shutdown (`stop_all`, after the loop: no later pass to defer to) finishes a retained
    tail in its last read, so its frames reach the transcript before the child is closed. The recovery itself
    (`_finish_retained`) handles only what was already read: with a newer batch waiting in the pipe, it makes no read."""
    s, child, [mid] = started(henv, "first")
    host = henv.host
    fault = failing_saves(host, 1, lambda: s.ready)
    out = []
    child.emit(init(), tool_use("toolu_01", name="Read"))
    host._read(s, host.clock(), out)
    assert fault["failed"] == 1 and s.unread is not None
    child.emit(tool_use("toolu_02", name="Read"))
    reads, real_read_lines = [], child.read_lines
    child.read_lines = lambda: (reads.append(1), real_read_lines())[1]
    host._finish_retained(s, host.clock(), out)
    assert s.unread is None and reads == [], "only what was already read; no pipe read"
    assert len(host.transcript_path(SID).read_text().splitlines()) == 2
    fault2 = failing_saves(host, 1, lambda: s.in_flight is None)
    child.emit(result(text="LAST"), tool_use("toolu_03", name="Read"))
    host._read(s, host.clock(), out)           # the turn end's save fails: [tool use 03] retained
    assert fault2["failed"] == 1 and s.unread is not None
    host.stop_all()
    lines = host.transcript_path(SID).read_text().splitlines()
    assert len(lines) == 5 and "toolu_03" in lines[-1], "the retained frame kept before the shutdown closed it"


def test_a_leader_that_went_leaving_members_waits_a_pass_for_its_retained_result_before_its_stop(henv):
    """(Third review, the neighbouring path) The leader exits by itself and a member of its group lives; its final
    read retains the native result (the `ready` save fails). In that pass its exit is not settled and its members are
    not signalled: the group is registered as stopping (its checkout admits nothing), the child stays attached. The
    next pass handles the tail first (the turn ends once, natively), then settles the exit and stops the members."""
    s, child, [mid] = started(henv, "first")
    batch = [json.dumps(init()).encode(), json.dumps(result(text="NATIVE")).encode()]
    script = [[], batch]
    child.read_lines = lambda: script.pop(0) if script else []
    henv.groups.add(child.pid)      # (a member of its group lives on)
    fault = failing_saves(henv.host, 1, lambda: s.ready)
    child.code = 0
    events = henv.host.tick()
    assert fault["failed"] == 1 and not script
    assert [e for e in events if e.kind == "turn_ended"] == [] and child.terminated == 0, "not settled, not stopped"
    assert s.child is child and henv.host.groups.blocked(henv.work), "attached; its checkout fenced"
    events = henv.host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert [(e.message_id, e.ok, e.text) for e in ends] == [(mid, True, "NATIVE")], ends
    assert child.terminated == 1, "its group stopped once the tail was handled"


def test_an_expired_interrupt_grace_never_fails_a_turn_whose_native_end_is_retained(henv):
    """(Fourth review) The turn's interrupt was written and its grace has EXPIRED (main would now fail the turn and stop
    the group); the leader exits leaving a member, and its final read retains the native result (the `ready` save
    fails). In that pass no timeout, interrupt-grace or stop decision is made for it: the turn is not failed and the
    group not stopped. The next pass publishes the native end exactly once (the provider's own: `answered`), then
    settles the exit and stops the members."""
    s, child, [mid] = started(henv, "first")
    batch = [json.dumps(init()).encode(), json.dumps(result(text="NATIVE")).encode()]
    script = [[], batch]
    child.read_lines = lambda: script.pop(0) if script else []
    henv.groups.add(child.pid)
    s.interrupted_at = henv.host.clock() - henv.host.kill_grace - 1      # (its interrupt's grace is over)
    fault = failing_saves(henv.host, 1, lambda: s.ready)
    child.code = 0
    events = henv.host.tick()
    assert fault["failed"] == 1 and not script
    assert [e for e in events if e.kind == "turn_ended"] == [] and child.terminated == 0, \
        "no grace decision before the retained native end"
    events = henv.host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert len(ends) == 1 and ends[0].message_id == mid and ends[0].answered, ends
    assert child.terminated == 1, "the members stopped once the tail was handled"


def test_a_result_retained_by_a_fault_on_the_last_drain_read_is_handled_before_the_release(henv, monkeypatch):
    """(Second review F1; third review) The final reads' steering drain makes its LAST permitted read
    (STEER_DRAIN_READS at one) and a recoverable fault there retains the native result. The retained handler does NOT
    run in that host pass (outside the drain's budget): no further pipe read, the shared deadline taken once (by the
    drain), the exit not settled, the child attached and fenced. The next pass handles the tail first, then settles
    and releases: the turn ends once, with its native result. (The drain is the real `_drain_reads`;
    `_drain_before_stop` is given this session's turn as its live attempt, as a steering session's would be.)"""
    s, child, [mid] = started(henv, "first")
    host = henv.host
    batch = [json.dumps(init()).encode(), json.dumps(result(text="NATIVE")).encode()]
    script, reads = [[], [], batch], []
    child.read_lines = lambda: (reads.append(1), script.pop(0) if script else [])[1]
    monkeypatch.setattr(session_host, "STEER_DRAIN_READS", 1)
    deadlines, real_deadline = [], host._drain_deadline_now
    host._drain_deadline_now = lambda: (lambda d: (deadlines.append(d), d)[1])(real_deadline())

    def drain_before_stop(s_, now, out):
        if s_.in_flight is None:
            return now      # (as the real one: no live attempt, nothing read)
        host._drain_reads(s_, s_.in_flight.id, now, out, host._drain_deadline_now())
        return host.clock()
    host._drain_before_stop = drain_before_stop
    fault = failing_saves(host, 1, lambda: s.ready)
    handled, real_on_event = [], host._on_event
    host._on_event = lambda s_, ev, now, out: (handled.append(ev.kind), real_on_event(s_, ev, now, out))[1]
    child.code = 0
    events = host.tick()
    assert fault["failed"] == 1 and not script, "the batch was the drain's last read"
    assert len(reads) == 3 and len(set(deadlines)) == 1, ("no more reads; one shared deadline, never moved",
                                                          len(reads), deadlines)
    assert handled == ["ready"], ("the retained handlers (turn start, turn end) not run in this pass", handled)
    assert [e for e in events if e.kind == "turn_ended"] == [] and s.child is child and host.groups.blocked(henv.work)
    events = host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert handled == ["ready", "turn_started", "turn_ended"], handled
    assert [(e.message_id, e.ok, e.text) for e in ends] == [(mid, True, "NATIVE")], ends
    assert s.child is None and s.unread is None and not s.ended


def test_a_large_batch_of_short_frames_copies_no_tail_when_nothing_raises(henv):
    """(Review F1) Twenty thousand short frames in one read (the CLI's stream-json lines that end no turn): when
    nothing raises, the read path takes NO slice of the batch (the unread tail is materialized only on a raise), so a
    batch costs linear work under the runner lock, as on main. A fault in the same kind of batch takes one."""
    s, child, [mid] = started(henv, "first")
    child.emit(init())
    henv.host.tick()
    frame = json.dumps({"type": "assistant", "session_id": SID, "message": {"content": []}}).encode()
    batch = SliceCountingBatch([frame] * 20_000)
    out = []
    henv.host._take_lines(s, henv.host.clock(), out, batch)
    assert batch.slices == 0 and s.unread is None and not s.ended
    faulty = SliceCountingBatch([json.dumps(result()).encode()] + [frame] * 3)
    fault = failing_saves(henv.host, 1, lambda: s.in_flight is None)
    henv.host._take_lines(s, henv.host.clock(), out, faulty)
    assert fault["failed"] == 1 and faulty.slices == 1 and len(s.unread[1]) == 3


# ------------------------------------------------------------ terminal: a raise before or inside a commit


def test_a_feed_that_raises_after_changing_its_state_ends_the_session_and_accounts_for_the_rest(henv, caplog):
    """A partial commit inside the adapter: `feed` changes its correlation state on the result line, then raises.
    Correlation is uncertain: TERMINAL. Main's boundary ends the session ("host error: RuntimeError"), its turn fails
    ONCE; the frame is never replayed; the frame after it is teed (the transcript keeps it) and counted, never fed;
    no turn end ok is published; no log line carries the frames or the exception's text."""
    caplog.set_level(logging.WARNING)
    s, child, [mid] = started(henv, "first")
    real_feed = s.provider.feed
    fed = []

    def feed(line):
        fed.append(line)
        got = real_feed(line)
        if b'"result"' in line:
            raise RuntimeError("SECRET-EXCEPTION-TEXT")
        return got
    s.provider.feed = feed
    child.emit(init(), result(text="SECRET-REPLY"), tool_use("toolu_01", name="Read"))
    events = henv.host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert len(ends) == 1 and not ends[0].ok and ends[0].detail == "session ended: host error: RuntimeError", ends
    assert s.ended and len(fed) == 2, "the frame after it never fed; the faulting one fed once"
    assert len(henv.host.transcript_path(SID).read_text().splitlines()) == 3, "every line teed once"
    assert any("1 later frame(s) of its read" in r.getMessage() and "(RuntimeError)" in r.getMessage()
               for r in caplog.records)
    no_content_logged(caplog, "SECRET-EXCEPTION-TEXT", "SECRET-REPLY")


def test_a_turn_end_whose_handling_raises_before_its_publication_fails_that_turn_once(henv):
    """A raise in the turn end's handling BEFORE its publication (the turn is out of flight, nothing published): it is
    put back in flight, so main's end fails it ONCE, visibly; never lost, never published twice."""
    s, child, [mid] = started(henv, "first")
    child.emit(init())
    henv.host.tick()
    real_unwritten, raised = henv.host._unwritten, []

    def unwritten(s_):          # (reached only from the turn end's handling, after `in_flight` was taken)
        if not raised:
            raised.append(1)
            raise KeyError("boom")
        return real_unwritten(s_)
    henv.host._unwritten = unwritten
    child.emit(result())
    events = henv.host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert [(e.message_id, e.ok, e.detail) for e in ends] == [(mid, False, "session ended: host error: KeyError")]
    assert s.ended


def test_a_turn_end_whose_publication_commits_then_raises_is_never_failed_again(henv):
    """(Review F3) The turn end's publication COMMITS (the event is in the outbox), then the publication step itself
    raises (not the wrapped save after it). Its end was published: it is not put back in flight, so main's end (the
    raise is terminal: an unwrapped step) never fails that turn a second time. Exactly one turn end, the native one."""
    s, child, [mid] = started(henv, "first")
    child.emit(init())
    henv.host.tick()
    box, raised = henv.host._outbox, []
    real_append = box.append

    def append(ev):
        real_append(ev)             # committed: in the outbox
        if ev.kind == "turn_ended" and not raised:
            raised.append(1)
            raise RuntimeError("after the publication")
    box.append = append
    child.emit(result(text="NATIVE"))
    events = henv.host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert raised and [(e.message_id, e.ok, e.text) for e in ends] == [(mid, True, "NATIVE")], ends
    assert s.ended and [e.kind for e in events if e.kind == "ended"] == ["ended"]


def test_a_host_error_writes_its_type_and_frames_to_the_nodes_log_never_its_message(henv):
    """(Owner's rule for host-side log lines) A frame's handler raises an exception whose message is a recognisable
    secret (it could quote a message or a steer); main's boundary logs it (`log.exception("session %s failed")`) and
    ends the session. What reaches the node's log, through the enqueue-only path (hostlog) and the node's own format:
    the session id, the fixed diagnostic, the exception's TYPE and its frames; never the message text."""
    import io
    from agent_comms import hostlog, node
    secret = "SECRET-STEER-TEXT-7f3a"
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(node.LOG_FORMAT))
    package = logging.getLogger("agent_comms")
    package.addHandler(handler)
    try:
        hostlog.start_writer()
        s, child, [mid] = started(henv, "first")
        child.emit(init())
        henv.host.tick()

        def boom(*a, **k):
            raise RuntimeError(f"a frame said: {secret}")
        henv.host._unwritten = boom         # (reached from the turn end's handling)
        child.emit(result())
        henv.host.tick()
        assert hostlog.flush(5)
        text = stream.getvalue()
    finally:
        package.removeHandler(handler)
    assert s.ended and f"session {SID} failed" in text and "RuntimeError" in text, text
    assert secret not in text and "a frame said" not in text, text


# ------------------------------------------------------------ the steering drain


def test_the_drain_handles_a_retained_tail_first_without_a_read_and_keeps_its_shared_deadline(henv):
    """The steering drain owns a retained tail as `_read` does: handled first (no read made, no lock taken for it),
    then the drain reads on; at its deadline it handles nothing more (the tail stays for the next consumer); the
    pass's shared deadline is not moved by a fault in it."""
    s, child, [mid] = started(henv, "first")
    host = henv.host
    fault = failing_saves(host, 1, lambda: s.ready)
    out = []
    child.emit(init(), tool_use("toolu_01", name="Read"))
    host._read(s, host.clock(), out)
    assert fault["failed"] == 1 and s.unread is not None
    host._drain_reads(s, mid, host.clock(), out, deadline=host.clock())      # the deadline already passed
    assert s.unread is not None, "nothing handled past the deadline"
    reads = []
    real_read_lines = child.read_lines
    child.read_lines = lambda: (reads.append(1), real_read_lines())[1]
    with host.one_drain_budget():
        shared = host._drain_deadline_now()
        host._drain_reads(s, mid, host.clock(), out, deadline=shared)
        assert host._drain_deadline_now() == shared, "the sibling's deadline is the same, not moved"
    assert s.unread is None and [e.kind for e in out] == ["turn_started"]
    assert reads, "after the tail, the drain read on"


# ------------------------------------------------------------ PS1b, A1: an owed save is retried


def _state(henv):
    return json.loads((henv.log_dir / STATE_FILE).read_text())[SID]


def test_an_owed_save_is_retried_while_idle_and_a_restart_then_resumes_and_loses_nothing(henv, caplog):
    """(PS1b, A1) `ready`'s save and the turn end's save both fail (recoverable): the file still says what it held at
    the delivery (not resumable, the turn in flight). The session goes idle: nothing else would save. The guarded
    retry writes the CURRENT state on a later pass (resumable, no turn), and says so once; a node restart then
    recovers a resumable session with nothing lost. Each line logged carries the exception type only."""
    caplog.set_level(logging.INFO)
    s, child, [mid] = started(henv, "first")
    fault = failing_saves(henv.host, 2)
    child.emit(init(), result())
    henv.host.tick()
    assert fault["failed"] == 2 and s.state == "idle" and henv.host._save_owed
    assert _state(henv) == {**_state(henv), "resume": False, "turn": mid}, "stale: what it held at the delivery"
    henv.host.tick()
    assert _state(henv)["turn"] == mid, "not before its wait is over"
    henv.clock.advance(session_host.SAVE_RETRY_FIRST)
    henv.host.tick()
    assert not henv.host._save_owed and _state(henv)["resume"] is True and _state(henv)["turn"] is None
    left = make_host(henv).recover()
    assert left[SID]["resume"] is True and left[SID]["turn"] is None, left
    said = [r.getMessage() for r in caplog.records if "state" in r.getMessage() and "sessions'" in r.getMessage()]
    assert said == ["the sessions' state could not be saved (OSError); it is retried",
                    "the sessions' state is saved again"], said
    no_content_logged(caplog)


def test_an_ordinary_save_pays_an_owed_save(henv):
    """(PS1b, A1) A save is owed after the turn end's failed save; the next message's delivery makes its own
    (mandatory) save, which replaces the file with the current state: the debt is paid there and the guarded retry
    makes no attempt of its own."""
    s, child, [first, second] = started(henv, "first", "second")
    fault = failing_saves(henv.host, 1, lambda: s.in_flight is None)
    retries, real_retry = [], henv.host._retry_owed_save
    henv.host._retry_owed_save = lambda: (retries.append(henv.host._save_owed), real_retry())[1]
    child.emit(init(), result())
    events = henv.host.tick()
    assert fault["failed"] == 1 and ("delivered", second) in kinds(events)
    assert not henv.host._save_owed and _state(henv)["turn"] == second, "paid by the delivery's own save"
    henv.clock.advance(session_host.SAVE_RETRY_MAX)
    henv.host.tick()
    assert True not in retries[1:], "nothing owed: no retry attempt"


def test_a_short_write_never_replaces_the_state_file_nor_pays_the_owed_save(henv, monkeypatch, caplog):
    """(PS1b, review) The owed save's retry meets a filesystem that takes only half of the state's JSON, then refuses
    the rest (ENOSPC). The save fails: the previous state file stays whole (still valid JSON, byte for byte), the
    save stays owed and nothing says it was saved. The next retry, the disk free again, writes the current state."""
    caplog.set_level(logging.INFO)
    s, child, [mid] = started(henv, "first")
    failing_saves(henv.host, 1, lambda: s.in_flight is None)
    child.emit(init(), result())
    henv.host.tick()
    assert henv.host._save_owed
    before = (henv.log_dir / STATE_FILE).read_bytes()
    real_write, short = os.write, {"fd": None, "taken": 0}

    def write(fd, data):
        if short["fd"] == fd:
            short["fd"] = None          # (once: a closed descriptor's number is reused)
            raise OSError(errno.ENOSPC, "no space left")
        if bytes(data[:2 + len(SID)]) == b'{"' + SID.encode():     # (the state's JSON: its keys are session ids)
            short["fd"], short["taken"] = fd, len(data) // 2
            return real_write(fd, bytes(data[:len(data) // 2]))
        return real_write(fd, data)
    monkeypatch.setattr(os, "write", write)
    henv.clock.advance(session_host.SAVE_RETRY_FIRST)
    henv.host.tick()
    monkeypatch.setattr(os, "write", real_write)
    assert short["taken"] > 0, "the retry met the short write"
    assert (henv.log_dir / STATE_FILE).read_bytes() == before and json.loads(before)[SID]["turn"] == mid
    assert henv.host._save_owed
    assert not any("saved again" in r.getMessage() for r in caplog.records)
    henv.clock.advance(session_host.SAVE_RETRY_MAX)
    henv.host.tick()
    assert not henv.host._save_owed and _state(henv)["turn"] is None


def test_a_disk_that_stays_full_costs_a_bounded_number_of_attempts_and_never_breaks_the_pass(henv, caplog):
    """(PS1b, A1) After the owed save, every save fails for ten minutes (a disk that stays full). The retry backs off
    to SAVE_RETRY_MAX: at most a few attempts a minute; no pass raises; the session goes on handling its frames; the
    failure is said once. When the disk recovers, one attempt writes the current state and that is said once."""
    caplog.set_level(logging.INFO)
    s, child, [mid] = started(henv, "first")
    failing_saves(henv.host, 1, lambda: s.in_flight is None)
    child.emit(init(), result())
    henv.host.tick()
    assert henv.host._save_owed
    attempts, real_save = [], henv.host._save_state
    full = {"on": True}

    def save():
        attempts.append(henv.clock())
        if full["on"]:
            raise OSError(errno.ENOSPC, INJECTED)
        return real_save()
    henv.host._save_state = save
    start = henv.clock()
    for second in range(600):
        henv.clock.advance(1)
        if second == 300:
            child.emit(tool_use("toolu_05", name="Read"))       # (its frames are still handled)
        henv.host.tick()                                        # (never raises)
    assert not s.ended and henv.host._save_owed
    assert "toolu_05" in henv.host.transcript_path(SID).read_text(), "(review) the frame was handled meanwhile"
    last_minutes = [t for t in attempts if t - start > 300]
    assert len(attempts) <= 16 and len(last_minutes) <= 6, (len(attempts), len(last_minutes))
    full["on"] = False
    henv.clock.advance(session_host.SAVE_RETRY_MAX)
    henv.host.tick()
    assert not henv.host._save_owed and _state(henv)["turn"] is None
    said = [r.getMessage() for r in caplog.records if "sessions' state" in r.getMessage()]
    assert said == ["the sessions' state could not be saved (OSError); it is retried",
                    "the sessions' state is saved again"], said
    no_content_logged(caplog)


# ------------------------------------------------------------ recoverable: Codex


def test_a_codex_session_keeps_the_frames_after_a_raise_and_ends_its_turn_once(henv, caplog):
    """Codex: the handshake's `ready` save fails with the thread's `thread/started` in the same read; then the turn's
    end (`turn/completed`) save fails with a frame after it. Every frame is handled once, in order; the turn is written
    once, ends once with its answer; the session goes on."""
    caplog.set_level(logging.WARNING)
    host, s = codex_host(henv)
    mid = host.send(SID, "the message")
    host.tick()
    [child] = henv.spawner.children
    fault = failing_saves(host, 2)
    codex_ready(host, child)
    assert kinds(host.tick()) == [("delivered", mid)]
    assert [m["method"] for m in written(child)].count("turn/start") == 1
    child.emit(cx.reply(3, cx.TURN_REPLY), cx.TURN_STARTED, cx.message("SECRET-ANSWER"), cx.completed(),
               cx.message("after", phase="commentary"))
    events = host.tick()
    assert fault["failed"] == 2
    assert kinds(events) == [("turn_started", mid), ("turn_ended", mid)]
    assert events[1].ok and events[1].text == "SECRET-ANSWER" and not s.ended and s.unread is None
    no_content_logged(caplog, "SECRET-ANSWER")


# ------------------------------------------------------------ real processes


def test_real_claude_process_a_raise_after_ready_still_delivers_its_result(tmp_path, monkeypatch):
    """A real Claude stand-in through real pipes: its `init`'s state save fails; its result is still delivered, once,
    ok, and the next turn runs on the same process."""
    host, s = real_host(tmp_path, monkeypatch, (ROOT / "tests" / "stand_in_claude.py").read_text(),
                        timeout_seconds=30, grace=2)
    try:
        fault = failing_saves(host, 1, lambda: s.ready)
        first = host.send(SID, "hello")
        ev = turn_end(host, first, seconds=30)
        assert fault["failed"] == 1 and ev.ok and not s.ended
        pid = s.child.pid
        ev = turn_end(host, host.send(SID, "hello again"), seconds=30)
        assert ev.ok and s.child.pid == pid
    finally:
        host.stop_all()


def test_real_codex_process_a_raise_after_ready_still_runs_its_turn(tmp_path):
    """A real Codex stand-in through real pipes: its thread's `ready` save fails; the turn is still written once and
    ends once, ok."""
    host = real_codex_host(tmp_path)
    s = host.open(SID, agent="codex", runtime="codex-cli", project=PROJECT)
    try:
        fault = failing_saves(host, 1, lambda: s.ready)
        ev = turn_end(host, host.send(SID, "hello"), seconds=30)
        assert fault["failed"] == 1 and ev.ok and not s.ended
    finally:
        host.stop_all()


# ------------------------------------------------------------ nothing raises: identical to main


UUID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _canonical(host, work, child, events) -> dict:
    """What a pass wrote to the process, reported and saved, comparable across runs (a fresh UUID4, Codex's
    `clientUserMessageId`, is not; nor is the test's own temporary checkout path)."""
    return {"stdin": UUID.sub(b"<uuid4>", child.stdin).decode(),
            "events": [{k: v for k, v in dataclasses.asdict(e).items() if k != "ident"} for e in events],
            "transcript": host.transcript_path(SID).read_text(),
            "state": json.loads((host.log_dir / STATE_FILE).read_text().replace(work, "<work>"))}


def _claude_run(henv, monkeypatch) -> dict:
    from agent_comms.providers import claude
    monkeypatch.setattr(claude, "VERIFIED", frozenset())   # (main's bytes: no correlation uuid)
    s = open_session(henv)
    first, second = henv.host.send(SID, "first"), henv.host.send(SID, "second")
    events = henv.host.tick()
    [child] = henv.spawner.children
    child.emit(init(), tool_use("toolu_01", name="Read"), result(text="ONE"), init(), result(text="TWO"))
    events += henv.host.tick()
    child.emit(init(), tool_use("toolu_02", name="Read"), result(text="THREE", denials=("Bash",)))
    events += henv.host.tick()
    return _canonical(henv.host, henv.work, child, events)


def _codex_run(henv) -> dict:
    """(C3-3 Part 0, T2) A Codex session whose turn ENDS: the handshake's answer, the thread's start (the turn
    written on that pass), then the whole turn in ONE read (its start, a commentary, the answer and its completion),
    then the next message written. The native end is asserted before anything is compared."""
    host, s = codex_host(henv)
    mid = host.send(SID, "the message")
    events = host.tick()
    [child] = henv.spawner.children
    child.emit(cx.reply(1, cx.INIT_RESULT))
    events += host.tick()
    child.emit(cx.reply(2, cx.THREAD_RESULT), cx.THREAD_STARTED)
    events += host.tick()
    assert ("delivered", mid) in [(e.kind, e.message_id) for e in events], "the turn written"
    second = host.send(SID, "second")
    child.emit(cx.reply(3, cx.TURN_REPLY), cx.TURN_STARTED, cx.message("a note", phase="commentary"),
               cx.message("the answer"), cx.completed())
    events += host.tick()
    ends = [e for e in events if e.kind == "turn_ended"]
    assert [(e.message_id, e.ok, e.text, e.answered) for e in ends] == [(mid, True, "the answer", True)], \
        "the turn ended natively, with its answer"
    assert ("delivered", second) in [(e.kind, e.message_id) for e in events], "the next message written"
    return _canonical(host, henv.work, child, events)


MAIN_E1 = "e1edde39fb805406d438e49477e5a6cb049ec270"    # (PS1b, A3) main, with PS1: the verified cases' baseline
MAIN_0E = "0e84952874f6c993eab601e1aed02e8263a8a5ee"    # (C3-3 T1) the Claude and supervised goldens' baseline
MAIN_58 = "58e8081f587a0451c6ddeeddf8e10f50466f5fb6"    # (C3-3 T2) the Codex golden's, re-recorded
ANY_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _canonical_ids(host, work, child, events) -> dict:
    """(PS1b, A3) As `_canonical`, but every uuid (the session's own excepted) is replaced by ONE consistent name per
    distinct uuid, across stdin, the events, the transcript and the saved state together: a reference that points at
    another id than main's still differs."""
    names: dict = {SID: SID}
    blob = json.dumps({"stdin": child.stdin.decode(),
                       "events": [{k: v for k, v in dataclasses.asdict(e).items() if k != "ident"} for e in events],
                       "transcript": host.transcript_path(SID).read_text(),
                       "state": json.loads((host.log_dir / STATE_FILE).read_text().replace(work, "<work>"))},
                      sort_keys=True, default=list)
    return json.loads(ANY_UUID.sub(lambda m: names.setdefault(m.group(0), f"<id{len(names)}>"), blob))


def _verified_run(henv, monkeypatch, case) -> dict:
    """(PS1b, A3) The verified path (turn correlation on: claude.VERIFIED holds the stand-in's version) with
    multi-frame batches; for the three steer shapes, a verified, steering session with N in flight and S written
    whole (test_claude_steering's `steered`). Each case asserts its path is the one taken before anything is
    compared."""
    from agent_comms.providers import claude
    from agent_comms.providers.claude import ClaudeSession
    from test_claude_correlation import V, idle_host, owned, uuid_of, vinit
    monkeypatch.setattr(SessionHost, "claude_steer", lambda self: True, raising=False)
    monkeypatch.setattr(ClaudeSession, "steering_on", True, raising=False)
    events = []
    if case == "claude_verified":
        monkeypatch.setattr(claude, "VERIFIED", frozenset({V}))
        henv.host = make_host(henv)
        s, child = idle_host(henv)
        henv.host.send(SID, "first", message_id="1")
        henv.host.send(SID, "second", message_id="2")
        events += henv.host.tick()
        n1 = uuid_of(child)
        assert n1 and s.provider.verified, "turn correlation engaged: the turn line carries its uuid"
        child.emit(vinit(n1), tool_use("toolu_01", name="Read"), owned(n1, text="ONE"))
        events += henv.host.tick()
        n2 = uuid_of(child)
        child.emit(vinit(n2), owned(n2, text="TWO"))
        events += henv.host.tick()
        assert [(e.kind, e.message_id) for e in events if e.kind == "turn_ended"] == [("turn_ended", "1"),
                                                                                      ("turn_ended", "2")]
        assert s.provider.verified, "still verified: every result correlated to its own turn"
        return _canonical_ids(henv.host, henv.work, child, events)
    from test_claude_steering import S, steered
    s, child, n = steered(henv, monkeypatch)
    if case == "claude_steer_n_with_s":
        child.emit(tool_use("toolu_01", name="Read"), owned(n, S, text="DONE PINEAPPLE"))
        events += henv.host.tick()
        [end] = [e for e in events if e.kind == "turn_ended"]
        assert end.steer == {"outcome": "in_turn", "why": "answered"}, "n_with_s reached"
    elif case == "claude_steer_n_without_s":
        child.emit(owned(n, text="the story. DONE"), vinit(S), owned(S, text="PINEAPPLE"))
        events += henv.host.tick()
        assert [e.kind for e in events][:1] == ["held"], "n_without_s reached: N's end held"
        events += henv.host.tick()
        [end] = [e for e in events if e.kind == "turn_ended"]
        assert end.steer["outcome"] == "next_turn" and end.steer["result"]["text"] == "PINEAPPLE"
    else:
        child.emit(owned(S, text="S only"), tool_use("toolu_02", name="Read"))
        events += henv.host.tick()
        [end] = [e for e in events if e.kind == "turn_ended"]
        assert end.steer == {"outcome": "unconfirmed", "why": "s_only"}, "s_only reached"
    return _canonical_ids(henv.host, henv.work, child, events)


@pytest.mark.parametrize("case", ["claude_verified", "claude_steer_n_with_s", "claude_steer_n_without_s",
                                  "claude_steer_s_only"])
def test_golden_the_verified_claude_path_and_the_three_steer_shapes_are_mains(henv, monkeypatch, case, request):
    """(PS1b, A3) When nothing raises, the verified Claude path (turn correlation on) and the three steer shapes
    (N's result with S, N's result without S then S's own turn, the S-only result), each in multi-frame batches,
    write, report and save exactly what main (e1edde3) did. Recorded with `--record-goldens` by this test against
    main's package, the recording run checked to import it from main's own checkout at that commit."""
    got = _verified_run(henv, monkeypatch, case)
    golden_compare(request, GOLDEN, case, got, base=MAIN_E1)


def test_a_missing_golden_fails_unless_recording_is_asked_for_explicitly(tmp_path):
    """(PS1b, A2) Without `--record-goldens` a missing fixture, or a missing key in one, FAILS and the file is not
    touched (a golden never turns into a skip by recording the code under test). With the opt-in, it is written and
    the test is skipped as a recording run. A present recording is compared."""
    from types import SimpleNamespace
    asked = {"on": False}
    request = SimpleNamespace(config=SimpleNamespace(getoption=lambda name: asked["on"]))
    path = tmp_path / "golden.json"
    with pytest.raises(pytest.fail.Exception, match="no golden recording 'claude'"):
        golden_compare(request, path, "claude", {"x": 1})
    assert not path.exists(), "no file written"
    path.write_text(json.dumps({"codex": {"y": 2}}))
    before = path.read_text()
    with pytest.raises(pytest.fail.Exception):
        golden_compare(request, path, "claude", {"x": 1})
    assert path.read_text() == before, "the file untouched"
    golden_compare(request, path, "codex", {"y": 2})
    with pytest.raises(AssertionError):
        golden_compare(request, path, "codex", {"y": 3})
    asked["on"] = True
    with pytest.raises(pytest.skip.Exception, match="recorded the claude golden"):
        golden_compare(request, path, "claude", {"x": 1})
    assert json.loads(path.read_text()) == {"codex": {"y": 2}, "claude": {"x": 1}}


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_golden_a_multi_frame_batch_with_nothing_raising_is_byte_for_byte_mains(henv, monkeypatch, provider, request):
    """When nothing raises, a multi-frame batch writes, reports and saves exactly what main did. Claude: two turns'
    frames in one read. Codex (since C3-3 Part 0 T2): the thread's start in its own read, then the whole turn in one
    read (its start, a commentary, the answer and its completion). The recording (tests/fixtures/
    read_path_multiframe_main.json) was made by THIS test run against origin/main's package (Claude: 0e84952; Codex,
    re-recorded with a turn that ends by C3-3 Part 0 T2: 58e8081). (PS1b, A2) A missing recording FAILS; one is
    written only with the explicit opt-in `--record-goldens` (conftest), and (C3-3 Part 0, T1) only from main's own
    package at the recording's commit (`base`)."""
    got = _claude_run(henv, monkeypatch) if provider == "claude" else _codex_run(henv)
    golden_compare(request, GOLDEN, provider, json.loads(json.dumps(got, default=list)),
                   base=MAIN_0E if provider == "claude" else MAIN_58)
