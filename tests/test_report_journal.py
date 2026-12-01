"""Delivery D2a: the node's report journal and its sender decisions (agent_comms/report_journal.py), a module nothing
uses yet. Real files in a fresh temporary directory; the clock and the random source are the test's."""
from __future__ import annotations

import json
import os
import random
import stat
import threading
import time
import uuid

import pytest

from agent_comms import report_journal as rj

A, B, C = "sess-a", "sess-b", "sess-c"
SECRET = "the-private-reply-text"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += d


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def gates():
    """Events that hold a test's own threads in a stalled sync: all set at teardown, so a failing assertion never
    leaves a thread waiting past its test."""
    made = []

    def gate() -> threading.Event:
        made.append(threading.Event())
        return made[-1]
    yield gate
    for g in made:
        g.set()


@pytest.fixture
def root(tmp_path):
    return tmp_path / "data" / rj.JOURNAL_DIR


def opened(root, clock, seed=1, retry=rj.RETRY_STOP) -> rj.Journal:
    """(D2b, the owner's decision of 2026-11-30) These pins were written for the 24-hour cutoff: they open the journal
    under RETRY_STOP; the default, RETRY_KEEP, is pinned in tests/test_report_retry.py."""
    return rj.Journal(root, clock, random.Random(seed), retry=retry)


def ev(n: int, text: str = "r") -> dict:
    return {"kind": "turn_ended", "message": n, "ok": True, "text": text, "detail": f"d{n}"}


def body(claim: rj.Claim, seq: int = 7) -> dict:
    return {"events": [dict(e) for e in claim.events], "seq": seq, "state": "idle", "pid": 100}


def applied(a: rj.Attempt, ignored=(), outcome="applied") -> dict:
    return {"session_id": a.session_id, "state": "idle", "report_id": a.report_id, "outcome": outcome,
            "ignored": list(ignored)}


def replayed(a: rj.Attempt, ignored=()) -> dict:
    return {"report_id": a.report_id, "outcome": "replayed",
            "receipt": {"outcome": "applied", "committed_at": 5.0, "ignored": list(ignored)}}


def take(j: rj.Journal, sid: str, seq: int = 7) -> rj.Attempt:
    """The session's report: its outstanding one, or a new one begun from its claim (other claims released)."""
    mine = None
    for c in j.claim(rj.SESSIONS_MAX):
        if c.session_id == sid:
            mine = c
        else:
            j.release(c)
    assert mine is not None, f"{sid} is not ready"
    return j.resend(mine) if mine.attempt is not None else j.begin(mine, body(mine, seq))


def file_of(root, sid) -> str:
    return os.path.join(root, f"{rj._name(sid)}.json")


# ------------------------------------------------------------ J1: the durable, idempotent publication commit


def test_a_commit_returns_only_after_the_file_and_the_directory_are_synced_and_a_restart_restores_it(root, clock,
                                                                                                  monkeypatch):
    """(J1; Sol's item 1, the commit's acknowledging side) The file is synced before its rename and the directory
    after it, both before `commit` returns; a new process over the same root restores exactly that event."""
    steps = []
    real_full, real_dir, real_replace = rj._fullsync, rj._sync_dir, os.replace
    monkeypatch.setattr(rj, "_fullsync", lambda fd: (
        steps.append("dir-fd" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"), real_full(fd))[1])
    monkeypatch.setattr(rj, "_sync_dir", lambda p: (steps.append("dir"), real_dir(p))[1])
    monkeypatch.setattr(rj.os, "replace", lambda a, b: (steps.append("rename"), real_replace(a, b))[1])
    j = opened(root, clock)
    steps.clear()
    assert j.commit(A, [(1, 1, ev(1))]) == [True]
    steps = [s for s in steps if s != "dir-fd"]
    assert steps[-3:] == ["file", "rename", "dir"], steps
    j2 = opened(root, clock, seed=2)
    [row] = j2.view()["sessions"]
    assert row["session_id"] == A and row["events"] == 1 and row["messages"] == [1]
    assert j2.epoch != j.epoch


def test_a_file_sync_failure_acknowledges_nothing_and_leaves_a_torn_write_that_restore_drops(root, clock, monkeypatch):
    """(J1, J6; Sol's items 1 and 5, the other side) The file's sync fails: `commit` raises, nothing is installed or
    offered, and its temporary file is removed (review round 2, finding 4). A process that died in the middle of such
    a write leaves it: a restart finds the uncommitted temporary file (torn), drops it and restores nothing. A retry
    of the same commit once the disk works stores it once."""
    j = opened(root, clock)
    j.commit(B, [(1, 1, ev(1))])
    real = rj._fullsync

    def failing(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj, "_fullsync", failing)
    with pytest.raises(OSError):
        j.commit(A, [(1, 1, ev(1))])
    assert [r["session_id"] for r in j.view()["sessions"]] == [B]
    assert all(c.session_id != A for c in j.claim(10))
    assert not os.path.exists(file_of(root, A) + ".tmp") and not os.path.exists(file_of(root, A))
    with open(file_of(root, A) + ".tmp", "w") as f:     # (as a process that died before its rename leaves it)
        f.write('{"v":1,"sid":"sess-a","ev')
    monkeypatch.setattr(rj, "_fullsync", real)
    j2 = opened(root, clock)
    assert j2.view()["torn_dropped"] == 1 and not os.path.exists(file_of(root, A) + ".tmp")
    assert [r["session_id"] for r in j2.view()["sessions"]] == [B]
    assert j.commit(A, [(1, 1, ev(1))]) == [True]
    assert j.commit(A, [(1, 1, ev(1))]) == [False]


def test_a_directory_sync_failure_after_the_rename_owes_the_sync_and_the_retry_pays_it(root, clock, monkeypatch):
    """(J1) The rename happened but the directory's sync failed: `commit` raises (not acknowledged), the session is
    not offered to the sender while its sync is owed, and the source's retry of the same key returns (stored once)
    only after a directory sync that returned."""
    j = opened(root, clock)
    j.commit(B, [(1, 1, ev(1))])
    real = rj._sync_dir
    calls = []

    def failing(p):
        calls.append(p)
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj, "_sync_dir", failing)
    with pytest.raises(OSError):
        j.commit(A, [(1, 2, ev(2))])
    assert [c.session_id for c in j.claim(10)] == [B]
    with pytest.raises(OSError):
        j.commit(A, [(1, 2, ev(2))])        # (the retry: still owed, still not acknowledged)
    monkeypatch.setattr(rj, "_sync_dir", lambda p: (calls.append(("ok", p)), real(p))[1])
    assert j.commit(A, [(1, 2, ev(2))]) == [False]
    assert calls[-1][0] == "ok"
    [c] = j.claim(10)
    assert c.session_id == A and [e["message"] for e in c.events] == [2]


def test_a_decision_whose_directory_sync_failed_is_offered_once_repair_has_paid_it(root, clock, monkeypatch):
    """A `record` (or `begin`) whose directory sync failed raised, so its decision is not known durable: the session
    is not offered while the sync is owed, and `repair` pays it (no other commit needed). A `begin` that failed
    releases its claim."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    real = rj._sync_dir
    broken = [True]

    def flaky(p):
        if broken[0]:
            raise OSError(5, "I/O error")
        real(p)
    monkeypatch.setattr(rj, "_sync_dir", flaky)
    with pytest.raises(OSError):
        j.record(a, 503)
    clock.advance(rj.RETRY_MAX_SECONDS)
    assert j.claim(10) == [] and j.repair() is False
    broken[0] = False
    assert j.claim(10) == [], "a claim pays nothing"
    assert j.repair() is True
    a2 = take(j, A)
    assert a2 == a
    assert j.record(a2, 200, applied(a2)).kind == rj.CLEARED
    j.commit(B, [(1, 1, ev(1))])
    [c] = j.claim(10)
    broken[0] = True
    with pytest.raises(OSError):
        j.begin(c, body(c))
    assert rj._name(B) not in j._claims
    broken[0] = False
    assert j.repair() is True
    clock.advance(rj.RETRY_MAX_SECONDS)     # (its first send was reserved in that write: its wait is spent)
    b = take(j, B)
    assert json.loads(open(file_of(root, B)).read())["attempt"]["id"] == b.report_id


def test_a_publication_whose_directory_sync_failed_is_never_stored_twice_once_repaired_and_sent(root, clock,
                                                                                                monkeypatch):
    """(Sol's review, finding 5) A's commit renamed its file but the directory sync failed (not acknowledged). Once
    `repair` paid that sync, the event is sent and the hub's receipt clears it; the source's retry of the same commit
    then stores nothing (its key was known as soon as its state was installed), and nothing more is sent."""
    j = opened(root, clock)
    j.commit(B, [(1, 1, ev(1))])        # (the journal's directory exists and its parent is synced)
    b = take(j, B)
    j.record(b, 200, applied(b))
    real = rj._sync_dir
    broken = [True]

    def flaky(p):
        if broken[0]:
            raise OSError(5, "I/O error")
        real(p)
    monkeypatch.setattr(rj, "_sync_dir", flaky)
    with pytest.raises(OSError):
        j.commit(A, [(1, 1, ev(1))])
    broken[0] = False
    assert j.repair() is True
    a = take(j, A)
    assert j.record(a, 200, applied(a)).kind == rj.CLEARED
    assert j.commit(A, [(1, 1, ev(1))]) == [False]
    assert j.claim(10) == [] and j.view()["sessions"] == []


def test_a_stalled_repair_never_holds_a_ready_siblings_claim(root, clock, monkeypatch, gates):
    """(Sol's review, finding 5) `claim` does no I/O: while a repair is stuck in its directory sync on another
    thread, B is claimed at once (A, whose sync is owed, is not)."""
    j = opened(root, clock)
    j.commit(B, [(1, 1, ev(1))])
    real = rj._sync_dir
    mode = ["fail"]
    stuck, go = threading.Event(), gates()

    def sync(p):
        if mode[0] == "fail":
            raise OSError(5, "I/O error")
        if mode[0] == "stall":
            stuck.set()
            go.wait(10)
        real(p)
    monkeypatch.setattr(rj, "_sync_dir", sync)
    with pytest.raises(OSError):
        j.commit(A, [(1, 1, ev(1))])
    mode[0] = "stall"
    t = threading.Thread(target=j.repair)
    t.start()
    assert stuck.wait(5)
    t0 = time.monotonic()
    assert [c.session_id for c in j.claim(10)] == [B]
    assert time.monotonic() - t0 < 1
    mode[0] = "ok"
    go.set()
    t.join(5)
    assert [c.session_id for c in j.claim(10)] == [A]


def test_a_repeated_source_handoff_stores_nothing_twice_even_after_the_event_was_cleared(root, clock):
    """(Sol's item 1) The runner commits, then its acknowledgement of the source fails and the source hands the same
    event over again: stored once. Also once the hub has taken and the journal cleared it."""
    j = opened(root, clock)
    assert j.commit(A, [(3, 10, ev(1)), (3, 11, ev(2))]) == [True, True]
    assert j.commit(A, [(3, 11, ev(2)), (3, 12, ev(3))]) == [False, True]
    a = take(j, A)
    assert j.record(a, 200, applied(a)).kind == rj.CLEARED
    assert j.commit(A, [(3, 10, ev(1))]) == [False]
    assert j.view()["sessions"] == []


def test_the_epoch_is_new_at_every_open_so_a_restarted_hosts_numbers_never_collide(root, clock):
    """(Sol's item 1) The host's incarnations and publication sequence start again at every boot: (1, 1) of the
    process before is not (1, 1) of this one. Both are kept, in the order they were committed."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j2 = opened(root, clock)
    assert j2.commit(A, [(1, 1, ev(2))]) == [True]
    a = take(j2, A)
    assert [e["message"] for e in json.loads(a.data)["events"]] == [1, 2]


# ------------------------------------------------------------ J2: the report's id, exact bytes and retry state


def test_a_report_is_persisted_before_it_is_sent_and_every_resend_is_byte_identical(root, clock):
    """(J2; Sol's item 3) `begin` gives the report its id and bytes on disk before returning them; after a timeout,
    after a 429, after a restart, and after an abandoned claim the report goes again with the same bytes, `seq`,
    report id and events, even when newer events have been committed behind it."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1)), (1, 2, ev(2))])
    a = take(j, A, seq=41)
    on_disk = json.loads(open(file_of(root, A)).read())["attempt"]
    assert on_disk["data"].encode() == a.data and on_disk["id"] == a.report_id
    sent = json.loads(a.data)
    assert sent["report_id"] == a.report_id and sent["seq"] == 41 and len(sent["events"]) == 2
    assert j.record(a, None).kind == rj.RETRY
    j.commit(A, [(1, 3, ev(3))])
    clock.advance(rj.RETRY_MAX_SECONDS)
    again = take(j, A)
    assert again == a
    assert j.record(again, 429).kind == rj.RETRY
    clock.advance(rj.RETRY_MAX_SECONDS)
    j2 = opened(root, clock)
    after = take(j2, A)
    assert after == a
    j2.release(rj.Claim(A, after, (), 0))       # (a token that is not the claim's: nothing released)
    assert j2.claim(10) == []
    j2.release(after)                           # (its send ended without an answer: offered again, unchanged,
    clock.advance(rj.RETRY_MAX_SECONDS)         #  once the wait its reservation set has passed)
    assert take(j2, A) == a


def test_a_fallback_needs_a_definitive_refusal_and_gets_a_new_persisted_id(root, clock):
    """(Sol's item 3) A 400/404/422 to an id none of whose sends can have committed (here: a 429 before it, which
    refuses before applying anything) lets the caller's next compatibility rung go under a NEW report id, persisted
    before it is returned, with the same events, `seq` and retry age. Without a rung it is quarantined."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    first = json.loads(a.data)
    assert j.record(a, 429).kind == rj.RETRY
    clock.advance(rj.RETRY_MAX_SECONDS)
    again = take(j, A)
    assert again == a
    a = again
    rung = {k: v for k, v in first.items() if k not in ("report_id", "pid")}
    d = j.record(a, 422, fallback=rung)
    assert d.kind == rj.FALLBACK
    b = take(j, A)
    assert b.report_id != a.report_id and json.loads(b.data) == rung | {"report_id": b.report_id}
    assert json.loads(open(file_of(root, A)).read())["attempt"]["id"] == b.report_id
    assert json.loads(open(file_of(root, A)).read())["attempt"]["first_at"] == pytest.approx(clock.t - rj.RETRY_MAX_SECONDS)
    assert j.record(b, 422).kind == rj.QUARANTINED


@pytest.mark.parametrize("before", ["no answer", "503", "a 2xx without its receipt", "an abandoned send",
                                    "a restart"])
def test_no_new_id_once_a_send_of_the_report_may_have_committed(root, clock, before):
    """(Sol's review, finding 1) The report went out and its outcome is unknown (no answer, a 5xx, a 2xx that is not
    its receipt, a claim released after the send, or a restart, since a send is not written down first): it may have
    committed. A later 400/404/422 says only that ITS request was not applied, so no new id is minted for a
    fallback (that would apply the events twice): quarantined, with the same id, and the doubt persisted."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    rung = {k: v for k, v in json.loads(a.data).items() if k not in ("report_id", "pid")}
    if before == "no answer":
        j.record(a, None)
    elif before == "503":
        j.record(a, 503)
    elif before == "a 2xx without its receipt":
        j.record(a, 200, {"session_id": A, "state": "idle"})
    elif before == "an abandoned send":
        j.release(a)
    else:
        j = opened(root, clock)
    clock.advance(rj.RETRY_MAX_SECONDS)
    a2 = take(j, A)
    assert a2 == a
    d = j.record(a2, 422, fallback=rung)
    assert d.kind == rj.QUARANTINED
    stored = json.loads(open(file_of(root, A)).read())["attempt"]
    assert stored["id"] == a.report_id and stored["doubt"] is True


def test_a_timeout_whose_outcome_write_failed_still_mints_no_new_id_without_a_restart(root, clock, monkeypatch):
    """(Review round 2, finding 1) The first POST times out and recording that timeout fails before its rename
    (nothing of the outcome on disk, the claim ended). The send was reserved before it went, so the journal still
    knows it is unresolved: the next send writes that down as doubt, and its 422 quarantines the report under its
    one id. No restart in between."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    assert json.loads(open(file_of(root, A)).read())["attempt"]["pending"] is True, "reserved before it went"
    real = rj._fullsync

    def failing(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj, "_fullsync", failing)
    with pytest.raises(OSError):
        j.record(a, None)
    monkeypatch.setattr(rj, "_fullsync", real)
    assert rj._name(A) not in j._claims
    clock.advance(rj.RETRY_MAX_SECONDS)
    a2 = take(j, A)
    rung = {k: v for k, v in json.loads(a2.data).items() if k not in ("report_id", "pid")}
    assert j.record(a2, 422, fallback=rung).kind == rj.QUARANTINED
    stored = json.loads(open(file_of(root, A)).read())["attempt"]
    assert stored["id"] == a.report_id and stored["doubt"] is True


def test_a_release_waits_for_a_decision_being_made_durable(root, clock, monkeypatch, gates):
    """(Review round 2, finding 2) A's `record` is stuck in its file sync when its caller (or another thread)
    releases the claim: the release waits behind the write, a sibling's claim meanwhile never offers A's old state,
    and once the decision is durable the release finds the claim ended and changes nothing."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j.commit(B, [(1, 1, ev(1))])
    a = take(j, A)
    stuck, go = threading.Event(), gates()
    real = rj._fullsync

    def slow(fd):
        if threading.current_thread().name == "record-a":
            stuck.set()
            go.wait(10)
        real(fd)
    monkeypatch.setattr(rj, "_fullsync", slow)
    t = threading.Thread(target=lambda: j.record(a, 503), name="record-a")
    t.start()
    assert stuck.wait(5)
    released = threading.Event()
    r = threading.Thread(target=lambda: (j.release(a), released.set()))
    r.start()
    assert not released.wait(0.5), "the release waits for the write"
    clock.advance(3600)
    assert [c.session_id for c in j.claim(10)] == [B]
    go.set()
    t.join(5)
    r.join(5)
    assert released.is_set()
    assert json.loads(open(file_of(root, A)).read())["attempt"]["history"][-1]["what"] == "503"


def test_releasing_possibly_sent_reports_spends_tries_and_waits_and_reaches_the_cap(root, clock, monkeypatch):
    """(Review round 2, finding 2) A sender that keeps releasing its claims after sending (never recording an
    outcome) cannot send without bound: each send was reserved (a try and a wait), so the report is offered only
    after each wait and stops at RETRY_TRIES_MAX, past which it is never handed out again."""
    monkeypatch.setattr(rj, "RETRY_TRIES_MAX", 4)
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    sends = 0
    for _ in range(20):
        clock.advance(rj.RETRY_MAX_SECONDS)
        mine = [c for c in j.claim(10) if c.session_id == A]
        if not mine:
            continue
        a = j.resend(mine[0]) if mine[0].attempt is not None else j.begin(mine[0], body(mine[0]))
        if a is None:
            continue
        sends += 1
        assert j.claim(10) == [], "claimed until released"
        j.release(a)
        assert j.claim(10) == [], "then its wait"
    assert sends == 4
    [row] = j.view()["sessions"]
    assert row["report"]["tries"] == 4 and row["report"]["expired"] is not None


def test_a_report_whose_age_passes_between_its_claim_and_its_send_is_not_sent(root, clock):
    """(Review round 2, findings 1 and 2) `resend` checks the limits again when it reserves the send: a report
    claimed just before its 24 hours and reserved just after is quarantined (written), not sent, and its claim
    ends."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    j.record(a, None)
    clock.advance(rj.RETRY_FOR_SECONDS - 1)
    [c] = j.claim(10)
    clock.advance(2)
    assert j.resend(c) is None
    assert rj._name(A) not in j._claims
    assert json.loads(open(file_of(root, A)).read())["attempt"]["quarantine"] is not None


def test_a_claim_reserves_one_send_and_only_its_handle_completes_or_refunds_it(root, clock):
    """(Review round 3, finding 1) A claim authorises ONE send: a second `resend` (or a `begin` after it) is refused.
    The attempt a Claim shows is no send handle: `record` of it is NOT_CURRENT (no outcome without a reservation),
    and neither it nor the Claim can give a reservation back."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    j.record(a, 503)
    clock.advance(rj.RETRY_MAX_SECONDS)
    [c] = j.claim(10)
    assert j.record(c.attempt, 200, applied(c.attempt)).kind == rj.NOT_CURRENT, "no reservation: no outcome"
    sent = j.resend(c)
    with pytest.raises(ValueError):
        j.resend(c)
    with pytest.raises(ValueError):
        j.begin(c, body(c))
    before = open(file_of(root, A)).read()
    assert j.record(c.attempt, None).kind == rj.NOT_CURRENT
    j.release(c.attempt, maybe_sent=False)
    assert open(file_of(root, A)).read() == before and rj._name(A) in j._claims, "not its handle: nothing"
    assert j.record(sent, 200, applied(sent)).kind == rj.CLEARED


def test_an_unresolved_send_of_an_earlier_claim_is_never_refunded_by_a_later_one(root, clock):
    """(Review round 3, finding 1) Claim 1 reserves a send and is released (its send unresolved: pending). Claim 2
    reserves nothing and is released with `maybe_sent=False`, by its Claim or by the attempt it shows: nothing is
    given back. The unresolved send stays, so the next reservation writes it down as doubt and a 422 quarantines the
    report under its one id."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    j.release(a)                                    # (claim 1: sent, unresolved)
    pending = json.loads(open(file_of(root, A)).read())["attempt"]
    assert pending["pending"] is True and pending["tries"] == 1
    for handle in ("claim", "shown attempt"):
        clock.advance(rj.RETRY_MAX_SECONDS)
        [c] = j.claim(10)                           # (claim 2: reserves nothing)
        j.release(c if handle == "claim" else c.attempt, maybe_sent=False)
        if handle == "shown attempt":
            j.release(c)
        assert json.loads(open(file_of(root, A)).read())["attempt"] == pending, handle
    clock.advance(rj.RETRY_MAX_SECONDS)
    a3 = take(j, A)
    rung = {k: v for k, v in json.loads(a3.data).items() if k not in ("report_id", "pid")}
    assert j.record(a3, 422, fallback=rung).kind == rj.QUARANTINED


def test_a_send_handle_carries_its_deadline_and_a_sync_that_crosses_it_hands_out_nothing(root, clock, monkeypatch):
    """(Review round 3, finding 2) Every send handle carries `send_by` (the report's first send plus
    RETRY_FOR_SECONDS), for the caller to check immediately before its POST. A reservation whose write stalls past
    that deadline hands out nothing: `resend` returns None and the claim ends (the reservation stands, unsent), and
    the report is never offered again."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    first_at = json.loads(open(file_of(root, A)).read())["attempt"]["first_at"]
    assert a.send_by == first_at + rj.RETRY_FOR_SECONDS
    j.record(a, None)
    clock.t = first_at + rj.RETRY_FOR_SECONDS - 1
    [c] = j.claim(10)
    real = rj._fullsync

    def slow(fd):               # (a sync that takes ten seconds of the wall clock)
        clock.advance(10)
        real(fd)
    monkeypatch.setattr(rj, "_fullsync", slow)
    assert j.resend(c) is None
    monkeypatch.setattr(rj, "_fullsync", real)
    assert rj._name(A) not in j._claims and j.claim(10) == [] and j.next_due() is None
    assert json.loads(open(file_of(root, A)).read())["attempt"]["pending"] is True


def test_a_send_released_unsent_keeps_the_fallback_open(root, clock):
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    j.release(a, maybe_sent=False)
    a = take(j, A)
    rung = {k: v for k, v in json.loads(a.data).items() if k not in ("report_id", "pid")}
    assert j.record(a, 422, fallback=rung).kind == rj.FALLBACK


# ------------------------------------------------------------ J3: outcomes


def test_applied_and_stale_clear_with_the_answer_and_a_replay_clears_without_it(root, clock):
    """(J3; Sol's item 3) applied / stale: cleared, the answer passed on. replayed: cleared, contact counted, but no
    answer at all (no state, no steer authority)."""
    j = opened(root, clock)
    for sid in (A, B, C):
        j.commit(sid, [(1, 1, ev(1))])
    a, b, c = take(j, A), take(j, B), take(j, C)
    da = j.record(a, 200, applied(a))
    db = j.record(b, 200, applied(b, outcome="stale"))
    dc = j.record(c, 200, replayed(c))
    assert (da.kind, da.outcome, da.contact, da.answer["state"]) == (rj.CLEARED, "applied", True, "idle")
    assert (db.kind, db.outcome, db.answer["report_id"]) == (rj.CLEARED, "stale", b.report_id)
    assert (dc.kind, dc.outcome, dc.contact, dc.answer) == (rj.CLEARED, "replayed", True, None)
    assert j.view()["sessions"] == []
    assert not os.path.exists(file_of(root, A))


def test_ignored_items_are_kept_with_the_clearing_in_one_write_and_a_replays_too(root, clock, monkeypatch):
    """(J3; Sol's item 3) The items the hub dropped are made durable in the same write that clears the report (no
    write in between, a restart shows them), from `ignored` and from a replay's `receipt.ignored`."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j.commit(B, [(1, 1, ev(1))])
    a, b = take(j, A), take(j, B)
    item = {"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}
    writes = []
    real = rj.Journal._store
    monkeypatch.setattr(rj.Journal, "_store", lambda self, n, s: (writes.append(n), real(self, n, s))[1])
    assert j.record(a, 200, applied(a, [item])).ignored == (item,)
    assert j.record(b, 200, replayed(b, [item])).ignored == (item,)
    assert writes == [rj._name(A), rj._name(B)]
    rows = {r["session_id"]: r for r in opened(root, clock).view()["sessions"]}
    for sid, att, outcome in ((A, a, "applied"), (B, b, "replayed")):
        assert rows[sid]["events"] == 0 and "report" not in rows[sid]
        assert rows[sid]["ignored"][0]["items"] == [item] and rows[sid]["ignored"][0]["report_id"] == att.report_id
        assert rows[sid]["ignored"][0]["outcome"] == outcome


def test_an_answer_without_a_valid_matching_receipt_never_clears(root, clock):
    """(Sol's item 3) Clear only on a valid matching receipt: another id, no outcome, a replay without its receipt,
    a legacy answer: retried, the same bytes."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    for answer in ({"session_id": A, "state": "idle"}, applied(a) | {"report_id": str(uuid.UUID(int=1))},
                   applied(a) | {"outcome": "made-up"}, {"report_id": a.report_id, "outcome": "replayed"},
                   applied(a) | {"ignored": None}, None, "applied"):
        assert j.record(a, 200, answer).kind == rj.RETRY, answer
        clock.advance(rj.RETRY_MAX_SECONDS)
        again = take(j, A)
        assert again == a
        a = again


def test_a_receipt_clears_only_when_its_shape_session_and_ignored_items_match_the_report(root, clock):
    """(Sol's review, finding 8) A matching id is not enough: an `applied` answer naming another session (or none),
    and ignored items that are not the hub's ({}, an index outside the report or twice, another kind or message,
    true for 1, a reason the hub never gives, an extra field) never clear the journal's only copy: retried, the
    same bytes. Items that name the report's own events do clear it, in replays too."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1)), (1, 2, {"kind": "turn_started", "message": 2})])
    a = take(j, A)
    good = {"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}
    bad_answers = [applied(a) | {"session_id": B}, {k: v for k, v in applied(a).items() if k != "session_id"},
                   applied(a, [{}]), applied(a, [good | {"index": 2}]), applied(a, [good, good]),
                   applied(a, [good | {"index": 1, "message": 2}]), applied(a, [good | {"message": 2}]),
                   applied(a, [good | {"message": True}]), applied(a, [good | {"why": "made-up"}]),
                   applied(a, [good | {"extra": 1}]), applied(a, [good | {"index": True}]),
                   replayed(a, [{}]), replayed(a, [good | {"index": -1}])]
    for answer in bad_answers:
        d = j.record(a, 200, answer)
        assert d.kind == rj.RETRY and d.answer is None, answer
        clock.advance(rj.RETRY_MAX_SECONDS)
        a = take(j, A)
    d = j.record(a, 200, replayed(a, [good]))
    assert d.kind == rj.CLEARED and d.ignored == (good,)


def test_a_malformed_receipt_of_any_json_shape_is_retried_keeping_the_events_and_ending_the_claim(root, clock):
    """(Review round 2, finding 3) Wrong types where the hub puts strings, numbers or objects (a list or object as
    `why`, `kind`, `message` or `index`; a list as `outcome`, `report_id` or `receipt`) never raise: each is a
    RETRY, the events stay, and the claim ends (the next claim offers the report again)."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    good = {"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}
    shapes = [applied(a, [good | {"why": []}]), applied(a, [good | {"why": {}}]), applied(a, [good | {"kind": []}]),
              applied(a, [good | {"kind": {"a": 1}}]), applied(a, [good | {"message": [1]}]),
              applied(a, [good | {"index": [0]}]), applied(a) | {"outcome": []}, applied(a) | {"report_id": []},
              applied(a) | {"session_id": []}, {"report_id": a.report_id, "outcome": "replayed", "receipt": []},
              replayed(a) | {"receipt": {"outcome": [], "ignored": []}}, replayed(a, [good | {"why": [1]}]),
              applied(a) | {"ignored": {}}, [], 3, None]
    for answer in shapes:
        d = j.record(a, 200, answer)
        assert d.kind == rj.RETRY, answer
        assert j.view()["sessions"][0]["events"] == 1 and rj._name(A) not in j._claims
        clock.advance(rj.RETRY_MAX_SECONDS)
        a = take(j, A)


def test_the_backoff_is_jittered_doubles_from_2_to_60_seconds_and_ends_in_quarantine_after_24_hours(root, clock):
    """(J3) Each wait in [0.75, 1] of 2, 4, 8 ... capped at 60 s (and never under 2 s); no try before its time; the
    retry age persists across a restart; 24 hours after the first send the report is quarantined, never retried
    again, its history kept."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    start = clock.t
    waits = []
    for i in range(1, 9):
        d = j.record(a, None)
        assert d.kind == rj.RETRY
        wait = d.next_at - clock.t
        base = min(60.0, 2.0 * 2 ** (i - 1))
        assert max(2.0, 0.75 * base) <= wait <= base, (i, wait)
        waits.append(wait)
        clock.advance(wait - 0.01)
        assert all(c.session_id != A for c in j.claim(10)), "no try before its time"
        clock.advance(0.01)
        a = take(j, A)
    j = opened(root, clock)                 # (a restart keeps the count and the age; the send in flight then is
    assert j.claim(10) == []                #  reserved: its try counted and its wait set)
    clock.advance(rj.RETRY_MAX_SECONDS)
    a = take(j, A)
    clock.t = start + rj.RETRY_FOR_SECONDS - 1
    assert j.record(a, 503).kind == rj.RETRY
    clock.advance(rj.RETRY_MAX_SECONDS)
    assert j.claim(10) == [] and j.next_due() is None, "past 24 hours: never handed out again"
    [row] = opened(root, clock).view()["sessions"]
    assert "24 hours" in row["report"]["expired"]["reason"] and row["report"]["tries"] == 10
    assert row["report"]["quarantined"] is None and row["events"] == 1, "expired: kept whole, not refused"
    assert [h["what"] for h in row["report"]["history"]][-2:] == ["no answer", "503"]


@pytest.mark.parametrize("how", ["offline for days", "paused by a rollback", "a fallback past its age"])
def test_a_report_past_its_age_is_never_sent_again_and_an_answer_already_under_way_is_still_taken(root, clock, how):
    """(Sol's review, finding 2) The limits hold BEFORE a send: a report restored after days offline, or paused
    by a rolled-back hub that comes back after its 24 hours, is never handed out (the hub keeps its receipt for 48
    hours only: a resend after that could apply it twice), and a 422 past the age mints no rung. A valid receipt for
    a send that was already under way when the age passed still clears it."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j.commit(B, [(1, 1, ev(1))])
    a, b = take(j, A), take(j, B)
    if how == "offline for days":
        j.record(a, None)
        clock.advance(3 * 24 * 3600)
        j = opened(root, clock)
        assert all(c.session_id != A for c in j.claim(10))
    elif how == "paused by a rollback":
        assert j.record(a, 422, rolled_back=True).kind == rj.PAUSED
        assert j.claim(10, takes_ids=False) == []
        clock.advance(rj.RETRY_FOR_SECONDS)
        assert all(c.session_id != A for c in j.claim(10, takes_ids=True))
    else:
        clock.advance(rj.RETRY_FOR_SECONDS)
        rung = {k: v for k, v in json.loads(a.data).items() if k != "report_id"}
        assert j.record(a, 422, fallback=rung).kind == rj.QUARANTINED
    row = {r["session_id"]: r for r in j.view()["sessions"]}[A]
    assert (row["report"]["quarantined"] or row["report"]["expired"]) is not None
    assert row["report"]["report_id"] == a.report_id
    assert j.next_due() is None or all(c.session_id != A for c in j.claim(10))
    # B was sent before the age passed; its receipt arrives after it: taken
    if how != "offline for days":
        assert j.record(b, 200, applied(b)).kind == rj.CLEARED


def test_the_retry_count_bounds_a_clock_that_was_set_back(root, clock, monkeypatch):
    monkeypatch.setattr(rj, "RETRY_TRIES_MAX", 3)
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    for _ in range(2):
        assert j.record(a, None).kind == rj.RETRY
        clock.t -= 3600         # (set back: the age never grows)
        clock.advance(0)
        j._sessions[rj._name(A)].attempt["next_at"] = clock.t
        a = take(j, A)
    assert j.record(a, None).kind == rj.QUARANTINED


def test_a_409_is_quarantined_and_a_422_from_a_rolled_back_hub_pauses_without_a_legacy_resend(root, clock):
    """(J3; Sol's item 3) 409: quarantined at once. A 422 the caller judges a rollback (the hub no longer names
    report ids): paused, nothing changes and no try is spent, and nothing is claimed while the hub takes no ids;
    once it does, the SAME bytes go."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j.commit(B, [(1, 1, ev(1))])
    a, b = take(j, A), take(j, B)
    assert j.record(a, 409).kind == rj.QUARANTINED
    d = j.record(b, 422, rolled_back=True)
    assert d.kind == rj.PAUSED
    assert not j.discard(B, b.report_id), "only a quarantined report can be discarded"
    assert not j.discard(A, b.report_id), "and only by its own id"
    assert j.claim(10, takes_ids=False) == []
    assert json.loads(open(file_of(root, B)).read())["attempt"]["tries"] == 0, "the paused send's try given back"
    assert take(j, B) == b
    assert json.loads(open(file_of(root, B)).read())["attempt"]["tries"] == 1, "the next send's, reserved"


# ------------------------------------------------------------ J4: fairness and isolation


def test_ready_sessions_take_turns_with_a_bounded_number_of_claims_and_one_report_each(root, clock):
    """(J4; Sol's item 4) Claims are bounded per pass and rotate (the session served last goes to the back); a
    claimed session is never claimed again until its claim ends: one report in flight per session."""
    j = opened(root, clock)
    for sid in (A, B, C):
        j.commit(sid, [(1, 1, ev(1))])
    first = j.claim(2)
    assert len(first) == 2 and len({c.session_id for c in first}) == 2
    second = j.claim(2)
    assert len(second) == 1 and second[0].session_id not in {c.session_id for c in first}
    assert j.claim(5) == []
    for c in first + second:
        j.release(c)
    served = [c.session_id for c in j.claim(1)]
    j.release(rj.Claim(served[0], None, (), j._claims[rj._name(served[0])][0]))
    assert rj._name(served[0]) not in j._claims
    nxt = [c.session_id for c in j.claim(1)]
    assert nxt != served, "the one served last goes to the back"


def test_one_sessions_failures_never_delay_a_sibling_and_its_order_holds_behind_them(root, clock):
    """(J4, J5; Sol's items 4 and 5) A keeps failing (a 429, then a 409: quarantined); B's reports go in every pass,
    and so does the listing's caller (next_due says when). A's later events wait behind its quarantined report, in
    order, until a person discards it; then they go, oldest first."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    assert j.record(a, 429).kind == rj.RETRY
    for n in (1, 2, 3):
        j.commit(B, [(1, n, ev(n))])
        b = take(j, B)
        assert j.record(b, 200, applied(b)).kind == rj.CLEARED
    clock.advance(rj.RETRY_MAX_SECONDS)
    a = take(j, A)
    assert j.record(a, 409).kind == rj.QUARANTINED
    j.commit(A, [(1, 2, ev(2)), (1, 3, ev(3))])
    j.commit(B, [(1, 9, ev(9))])
    assert [c.session_id for c in j.claim(10)] == [B], "A's later events stay behind its quarantined report"
    assert j.discard(A, a.report_id)
    a2 = take(j, A)
    # (Delivery end to end, independent review S1) the discarded end's place is taken by a truthful FAILED end for
    # message 1 (its result is never sent), then the later events, in order
    sent = json.loads(a2.data)["events"]
    assert [e["message"] for e in sent] == [1, 2, 3] and a2.report_id != a.report_id
    assert sent[0]["ok"] is False and sent[0]["text"] == "" and sent[0]["detail"].startswith(rj.DISCARDED_DETAIL)
    assert SECRET not in a2.data.decode() and "d1" not in sent[0]["detail"]
    row = {r["session_id"]: r for r in j.view()["sessions"]}[A]
    assert row["ignored"][-1]["outcome"] == "discarded" and row["ignored"][-1]["report_id"] == a.report_id


def test_next_due_says_when_and_a_report_in_backoff_never_holds_another(root, clock):
    j = opened(root, clock)
    assert j.next_due() is None
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    assert j.next_due() is None, "claimed: not due until its claim ends"
    d = j.record(a, 500)
    assert j.next_due() == d.next_at
    j.commit(B, [(1, 1, ev(1))])
    assert j.next_due() == clock.t
    assert j.next_due(status_due=[C]) == clock.t


def test_next_due_and_claim_agree_for_a_status_only_report_of_a_session_holding_diagnostics(root, clock):
    """(Review round 2, finding 5) A session whose file holds diagnostics only (its last report cleared with an
    ignored item): asked for a status-only report, `next_due` says now, exactly when `claim` offers it."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    j.record(a, 200, applied(a, [{"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}]))
    assert j.view()["sessions"][0]["events"] == 0 and j.next_due() is None and j.claim(10) == []
    assert j.next_due(status_due=[A]) == clock.t
    [c] = j.claim(10, status_due=[A])
    assert c.session_id == A and c.events == () and j.next_due(status_due=[A]) is None


def test_a_status_only_report_is_claimed_only_when_asked_and_goes_like_any_other(root, clock):
    j = opened(root, clock)
    assert j.claim(10) == []
    [c] = j.claim(10, status_due=[A])
    assert c.events == () and c.attempt is None
    a = j.begin(c, body(c))
    assert json.loads(a.data)["events"] == []
    assert j.record(a, 200, applied(a)).kind == rj.CLEARED
    assert j.view()["sessions"] == []


def test_begin_refuses_a_checkpoint_an_id_or_other_events(root, clock):
    """(Sol's item 3: `held` checkpoints keep their own path) and the events must be the claim's, in order."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1)), (1, 2, ev(2))])
    [c] = j.claim(10)
    for bad in (body(c) | {"held": None}, body(c) | {"report_id": str(uuid.UUID(int=3))},
                body(c) | {"events": [ev(1)]}, body(c) | {"seq": None}):
        with pytest.raises(ValueError):
            j.begin(c, bad)
    assert j.begin(c, body(c)).events == 2


def test_a_report_carries_exactly_its_events_in_order_with_only_compatibility_fields_left_out(root, clock):
    """(Sol's review, finding 4) `begin` and a fallback rung take the journal's events only, in their order: a
    same-length substitution (another event, a changed field, true for 1) or a reordering is refused (ValueError,
    nothing recorded, the claim still held), so a receipt can never clear an event the report did not carry. Leaving
    out `answered`, `restarted_by` or `steer` (node_sessions' projections for an older hub) is allowed."""
    j = opened(root, clock)
    e1 = ev(1) | {"answered": True, "restarted_by": 3, "steer": {"outcome": "next_turn"}}
    e2 = ev(2)
    j.commit(A, [(1, 1, e1), (1, 2, e2)])
    [c] = j.claim(10)
    for events in ([e2, e1], [e1, ev(3)], [e1, e2 | {"text": "other"}], [e1, e2 | {"ok": 1}],
                   [e1, {k: v for k, v in e2.items() if k != "detail"}], [e1, e2 | {"extra": 1}]):
        with pytest.raises(ValueError):
            j.begin(c, body(c) | {"events": events})
    projected = [{k: v for k, v in e1.items() if k not in ("answered", "restarted_by", "steer")}, e2]
    a = j.begin(c, body(c) | {"events": projected})
    assert json.loads(a.data)["events"] == projected
    sent = json.loads(a.data)
    rung = {k: v for k, v in sent.items() if k != "report_id"}
    for events in ([e2, projected[0]], [projected[0], ev(3)]):
        with pytest.raises(ValueError):
            j.record(a, 422, fallback=rung | {"events": events})
    assert j.claim(10) == [], "nothing recorded: the claim is still held"
    assert j.record(a, 422, fallback=rung | {"events": [{"kind": "turn_ended", "message": 1, "ok": True,
                                                         "text": "r", "detail": "d1"}, e2]}).kind == rj.FALLBACK


def test_a_claim_offers_no_more_events_than_one_report_may_carry(root, clock, monkeypatch):
    monkeypatch.setattr(rj, "BATCH_EVENTS_MAX", 3)
    j = opened(root, clock)
    j.commit(A, [(1, n, ev(n)) for n in range(1, 6)])
    [c] = j.claim(10)
    assert [e["message"] for e in c.events] == [1, 2, 3]
    monkeypatch.setattr(rj, "BATCH_EVENTS_MAX", 100)
    monkeypatch.setattr(rj, "REPORT_MAX_BYTES", rj.REPORT_SLACK_BYTES + 2 * len(rj._dumps(ev(1))) + 1)
    j.release(c)
    [c] = j.claim(10)
    assert [e["message"] for e in c.events] == [1, 2]


# ------------------------------------------------------------ J5, J6: bounds, pressure, damage, privacy


def test_at_capacity_admission_is_refused_explicitly_and_accepted_work_is_kept_across_a_restart(root, clock,
                                                                                               monkeypatch):
    """(Sol's item 5) The session's event bound: JournalFull, nothing of the refused commit stored, everything
    accepted kept; the node's bound likewise; after a restart at capacity, still refused, and the work still goes.
    Once the hub takes it there is room again."""
    monkeypatch.setattr(rj, "SESSION_EVENTS_MAX", 3)
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1)), (1, 2, ev(2))])
    with pytest.raises(rj.JournalFull):
        j.commit(A, [(1, 3, ev(3)), (1, 4, ev(4))])
    assert j.view()["sessions"][0]["events"] == 2
    j.commit(A, [(1, 3, ev(3))])
    j2 = opened(root, clock)
    with pytest.raises(rj.JournalFull):
        j2.commit(A, [(1, 4, ev(4))])
    a = take(j2, A)
    assert len(json.loads(a.data)["events"]) == 3
    j2.record(a, 200, applied(a))
    assert j2.commit(A, [(1, 4, ev(4))]) == [True]
    monkeypatch.setattr(rj, "TOTAL_EVENT_BYTES_MAX", j2.view()["event_bytes"] + 10)
    with pytest.raises(rj.JournalFull):
        j2.commit(B, [(1, 1, ev(1))])
    assert [r["session_id"] for r in j2.view()["sessions"]] == [A]


@pytest.mark.parametrize("text", ["\U0001f600" * (60 * 1024 // 4), "\x01" * (64 * 1024),
                                  "é" * (32 * 1024)], ids=["60 KiB of emoji", "64 KiB of control", "accents"])
def test_every_reply_the_hub_takes_is_admitted_whole_and_sent(root, clock, text):
    """(Sol's review, finding 7) A terminal reply within the hub's limit (hosted.REPLY_LIMIT, 64 KiB of UTF-8)
    grows up to six times as ASCII JSON; with a full meta, detail and denials it is admitted whole, carried in one
    report under REPORT_MAX_BYTES, and cleared."""
    assert len(text.encode()) <= rj.HUB_REPLY_BYTES
    big = ev(1, text=text) | {"detail": "\U0001f600" * 300, "denials": [f"Tool{n}" for n in range(50)],
                              "meta": {f"k{n}".ljust(40, "x"): "\u0001" * 200 for n in range(20)}}
    j = opened(root, clock)
    assert j.commit(A, [(1, 1, big)]) == [True]
    a = take(j, A)
    assert json.loads(a.data)["events"] == [big] and len(a.data) <= rj.REPORT_MAX_BYTES
    assert j.record(a, 200, applied(a)).kind == rj.CLEARED
    assert j.view()["sessions"] == []


def test_an_event_larger_than_any_the_hub_takes_keeps_its_outcome_and_says_so(root, clock):
    """(Sol's review, finding 7) Never refused for its size (that would leave the session fenced): an event over
    EVENT_MAX_BYTES (outside what the hub takes) is stored with its outcome, its detail and tool names, and its reply
    cut with a note; meta and steer left out; a diagnostic shows it; and it is sent like any other."""
    huge = ev(1, text="x" * (2 * 1024 * 1024)) | {"answered": True, "restarted_by": 4, "denials": ["Bash"],
                                                  "steer": {"result": {"text": "y" * 1024 * 1024}},
                                                  "meta": {"a": 1}}
    j = opened(root, clock)
    assert j.commit(A, [(1, 1, huge), (1, 2, ev(2))]) == [True, True]
    a = take(j, A)
    sent = json.loads(a.data)["events"]
    kept = sent[0]
    assert {k: kept[k] for k in ("kind", "message", "ok", "answered", "restarted_by", "denials", "detail")} == {
        "kind": "turn_ended", "message": 1, "ok": True, "answered": True, "restarted_by": 4, "denials": ["Bash"],
        "detail": "d1"}
    assert "steer" not in kept and "meta" not in kept and kept["text"].endswith(rj.CUT_NOTE)
    assert len(kept["text"].encode()) <= rj.HUB_REPLY_BYTES and sent[1] == ev(2)
    [row] = opened(root, clock).view()["sessions"]
    assert row["ignored"][0]["outcome"] == "cut" and row["ignored"][0]["items"][0]["message"] == 1


def test_the_session_bound_evicts_only_diagnostics_never_work(root, clock, monkeypatch):
    """(Sol's item 5) At SESSIONS_MAX a new session takes the place of one holding diagnostics only (its file
    removed); with every session holding work, the new one is refused and nothing is lost."""
    monkeypatch.setattr(rj, "SESSIONS_MAX", 2)
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    j.record(a, 200, applied(a, [{"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}]))
    j.commit(B, [(1, 1, ev(1))])
    assert j.commit(C, [(1, 1, ev(1))]) == [True]
    assert sorted(r["session_id"] for r in j.view()["sessions"]) == [B, C]
    assert not os.path.exists(file_of(root, A))
    with pytest.raises(rj.JournalFull):
        j.commit(A, [(1, 2, ev(2))])
    assert sorted(r["session_id"] for r in opened(root, clock).view()["sessions"]) == [B, C]


def test_concurrent_first_writes_at_the_cap_take_one_slot_and_the_lock_registry_stays_bounded(root, clock,
                                                                                               monkeypatch):
    """(Sol's review, finding 6) One slot left: a first commit of A and a status-only `begin` of C race, both held
    in their file sync until both arrive (or a second passes). Exactly one takes the slot, the other is refused
    (JournalFull), and the journal never holds more than SESSIONS_MAX. Refused ids leave nothing in the lock
    registry, and neither does a finished write."""
    monkeypatch.setattr(rj, "SESSIONS_MAX", 2)
    j = opened(root, clock)
    j.commit(B, [(1, 1, ev(1))])
    barrier = threading.Barrier(2, timeout=1.0)
    real = rj._fullsync

    def meeting(fd):
        if threading.current_thread().name.startswith("first-"):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
        real(fd)
    monkeypatch.setattr(rj, "_fullsync", meeting)
    [c] = [x for x in j.claim(10, status_due=[C]) if x.session_id == C]
    got = {}

    def run(key, fn):
        try:
            got[key] = fn()
        except rj.JournalFull:
            got[key] = "full"
    ta = threading.Thread(target=run, args=("A", lambda: j.commit(A, [(1, 1, ev(1))])), name="first-a")
    tc = threading.Thread(target=run, args=("C", lambda: j.begin(c, body(c))), name="first-c")
    ta.start()
    tc.start()
    ta.join(5)
    tc.join(5)
    assert sorted(v == "full" for v in got.values()) == [False, True], got
    assert len(j.view()["sessions"]) == 2 and len(opened(root, clock).view()["sessions"]) == 2
    monkeypatch.setattr(rj, "_fullsync", real)
    for n in range(50):
        with pytest.raises(rj.JournalFull):
            j.commit(f"refused-{n}", [(1, 1, ev(1))])
    assert j._session_locks == {} and j._admitting == set()


@pytest.mark.parametrize("unlink", ["works", "fails"])
def test_repeated_failed_first_writes_never_fill_the_directory_past_the_cap(root, clock, monkeypatch, unlink):
    """(Review round 2, finding 4) Writes fail in their file sync, before the rename, for one new session after
    another, more than SESSIONS_MAX of them, in one process. Each failed write's temporary file is removed; where it
    cannot be, its name holds a slot until `repair` removes it: admission is refused at the cap meanwhile, and the
    directory never holds more than SESSIONS_MAX session files and temporaries together."""
    monkeypatch.setattr(rj, "SESSIONS_MAX", 3)
    j = opened(root, clock)
    j.commit(B, [(1, 1, ev(1))])
    real_sync, real_unlink = rj._fullsync, os.unlink

    def failing(fd):
        raise OSError(5, "I/O error")

    def no_tmp_unlink(path, *a, **kw):
        if str(path).endswith(".tmp"):
            raise OSError(1, "not permitted")
        return real_unlink(path, *a, **kw)
    monkeypatch.setattr(rj, "_fullsync", failing)
    if unlink == "fails":
        monkeypatch.setattr(rj.os, "unlink", no_tmp_unlink)
    refused = 0
    for n in range(10):
        try:
            j.commit(f"new-{n}", [(1, 1, ev(1))])
        except rj.JournalFull:
            refused += 1
        except OSError:
            pass
        assert len([f for f in os.listdir(root) if f != ".DS_Store"]) <= rj.SESSIONS_MAX
    leftover = [f for f in os.listdir(root) if f.endswith(".tmp")]
    if unlink == "works":
        assert leftover == [] and refused == 0
    else:
        assert len(leftover) == rj.SESSIONS_MAX - 1 and refused == 10 - len(leftover)
        monkeypatch.setattr(rj.os, "unlink", real_unlink)
        monkeypatch.setattr(rj, "_fullsync", real_sync)
        assert j.repair() is True
        assert [f for f in os.listdir(root) if f.endswith(".tmp")] == []
        assert j.commit(C, [(1, 1, ev(1))]) == [True]


def test_damage_to_committed_state_blocks_only_that_session_and_a_healthy_sibling_goes_on(root, clock):
    """(J6; Sol's item 5) A committed file that cannot be read is damage, not a torn write: its session is blocked
    (refused, shown with its file and the kind of failure, its file left in place), and the sibling is restored and
    reported as before."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j.commit(B, [(1, 1, ev(1))])
    with open(file_of(root, A), "r+b") as f:
        f.seek(10)
        f.write(b"#####")
    j2 = opened(root, clock)
    v = j2.view()
    assert [r["session_id"] for r in v["sessions"]] == [B]
    assert v["damaged"] == [{"file": f"{rj._name(A)}.json", "why": "JSONDecodeError"}]
    with pytest.raises(rj.SessionBlocked):
        j2.commit(A, [(1, 2, ev(2))])
    b = take(j2, B)
    assert j2.record(b, 200, applied(b)).kind == rj.CLEARED
    assert os.path.exists(file_of(root, A))


def test_a_file_whose_attempt_is_not_its_own_bytes_is_damage(root, clock):
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    take(j, A)
    rec = json.loads(open(file_of(root, A)).read())
    rec["attempt"]["seq"] = 999
    with open(file_of(root, A), "w") as f:
        f.write(json.dumps(rec) + "\n")
    assert opened(root, clock).view()["damaged"][0]["why"] == "ValueError"


def test_files_are_private_and_no_payload_or_exception_text_reaches_the_view(root, clock, monkeypatch):
    """(J5) The directory is 0700 and every file 0600; the view a status can show carries no event text, detail or
    body bytes (only counts, ids, times, message numbers and outcome codes), and no exception text."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1, text=SECRET) | {"detail": SECRET})])
    a = take(j, A)
    j.record(a, None)
    clock.advance(rj.RETRY_MAX_SECONDS)
    a = take(j, A)
    j.record(a, 409)
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(file_of(root, A)).st_mode) == 0o600
    with open(file_of(root, B), "w") as f:      # (a damaged file whose parse error would quote its text)
        f.write(SECRET + "\n")
    v = opened(root, clock).view()
    assert v["damaged"] and v["sessions"][0]["report"]["quarantined"]["reason"] == "409"
    text = json.dumps(v)
    assert SECRET not in text and "Expecting value" not in text and "I/O" not in text


def test_an_unsafe_directory_is_refused_whole(root, clock):
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    os.chmod(root, 0o755)
    with pytest.raises(rj.JournalUnreadable) as e:
        opened(root, clock)
    assert "errno" in e.value.reason
    os.chmod(root, 0o700)


def test_a_restart_rebuilds_exactly_the_pending_and_quarantined_state(root, clock):
    """(J6) Pending events, a report out with its retry state, a quarantined one with its history, diagnostics:
    a new process shows the same view (claims are not state: none survives)."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1)), (1, 2, ev(2))])
    j.commit(B, [(1, 1, ev(1))])
    j.commit(C, [(1, 1, ev(1))])
    a, b = take(j, A), take(j, B)
    j.record(a, 503)
    j.record(b, 409)
    take(j, C)      # (claimed and begun, never recorded)
    j.commit(B, [(1, 2, ev(2))])
    before = j.view()
    after = opened(root, clock).view()
    assert before["sessions"] == after["sessions"]
    j2 = opened(root, clock)
    assert j2.claim(10) == [], "A and C wait for their time (C's send was reserved), B is quarantined"
    clock.advance(rj.RETRY_MAX_SECONDS)
    assert {c.session_id for c in j2.claim(10)} == {A, C}
    assert json.loads(open(file_of(root, C)).read())["attempt"]["pending"] is True


# ------------------------------------------------------------ Sol's review, finding 3: completion is the claim's


def test_a_stalled_decision_keeps_its_session_claimed_until_it_is_durable(root, clock, monkeypatch, gates):
    """(Finding 3) A's `record` is stuck in its file sync: another sender's `claim` meanwhile never offers A's old
    state (a second send of it), however long it waits, while B is claimed; once the decision is durable, A is
    offered as decided."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j.commit(B, [(1, 1, ev(1))])
    a = take(j, A)
    stuck, go = threading.Event(), gates()
    real = rj._fullsync

    def slow(fd):
        if threading.current_thread().name == "record-a":
            stuck.set()
            go.wait(10)
        real(fd)
    monkeypatch.setattr(rj, "_fullsync", slow)
    t = threading.Thread(target=lambda: j.record(a, 503), name="record-a")
    t.start()
    assert stuck.wait(5)
    clock.advance(3600)
    assert [c.session_id for c in j.claim(10)] == [B]
    go.set()
    t.join(5)
    assert [c.session_id for c in j.claim(10)] == [A]


def test_a_late_completion_from_an_earlier_claim_changes_nothing(root, clock):
    """(Finding 3) A's report is handed out, its claim released (the caller says that send ended), then handed out
    again under a new claim. The first claim's answer arriving late is NOT_CURRENT: it neither clears nor ends the
    new claim; the new claim's own answer does."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    first = take(j, A)
    j.release(first)
    clock.advance(rj.RETRY_MAX_SECONDS)
    second = take(j, A)
    assert second == first and second.token != first.token
    before = open(file_of(root, A)).read()
    assert j.record(first, 200, applied(first)).kind == rj.NOT_CURRENT
    assert j.record(first, None).kind == rj.NOT_CURRENT
    assert open(file_of(root, A)).read() == before and j.claim(10) == []
    assert j.record(second, 200, applied(second)).kind == rj.CLEARED


# ------------------------------------------------------------ locks: a slow sync never holds anything else


def test_a_slow_sync_holds_only_its_own_session_and_the_view_and_claims_stay_live(root, clock, monkeypatch, gates):
    """(Sol's items 2 and 5) A's commit is stuck in its file sync. Meanwhile another thread (a watchdog's stand-in,
    holding a lock of its own) reads the view and the next due time, B's commit completes and B is claimed: the
    module's state lock is never held across a sync, and it takes no lock of its caller's."""
    j = opened(root, clock)
    j.commit(B, [(1, 1, ev(1))])
    stuck, go = threading.Event(), gates()
    real = rj._fullsync

    def slow(fd):
        if threading.current_thread().name == "commit-a":
            stuck.set()
            go.wait(10)
        real(fd)
    monkeypatch.setattr(rj, "_fullsync", slow)
    t = threading.Thread(target=lambda: j.commit(A, [(1, 1, ev(1))]), name="commit-a")
    t.start()
    assert stuck.wait(5)
    watchdog_lock = threading.Lock()
    done = []

    def watchdog():
        with watchdog_lock:
            done.append((j.view()["sessions"][0]["session_id"], j.next_due()))
    w = threading.Thread(target=watchdog)
    t0 = time.monotonic()
    w.start()
    w.join(2)
    assert done == [(B, clock.t)] and time.monotonic() - t0 < 2
    assert j.commit(B, [(1, 2, ev(2))]) == [True]
    assert [c.session_id for c in j.claim(10)] == [B]
    go.set()
    t.join(5)
    assert [c.session_id for c in j.claim(10)] == [A]
