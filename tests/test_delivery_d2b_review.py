"""Delivery D2b, Sol's review of 3b47f47: pins for each finding, on the same real hub and node as
tests/test_delivery_d2b.py."""
from __future__ import annotations

import json
import threading

import pytest

from agent_comms import report_delivery
from agent_comms.node_sessions import SEQ_FILE

from test_delivery_d2b import jenv, jtick, later, sends, turn_ends, wire  # noqa: F401
from test_hosted_sessions import msg, show, start

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


# ------------------------------------------------------------ finding 1: the next message is not handed before


def test_a_crash_while_an_end_is_not_durable_with_the_next_message_queued_loses_only_that_turn(jenv, monkeypatch):
    """(Finding 1) Turn 1 ends while message 2 is queued at the hub, and the end cannot be made durable (the disk
    fails); the node process dies. Message 2 was never handed over (nor recorded as handed): the hand-over is fenced
    like the host's write. The next process reports turn 1 LOST (main's recovery, from what was handed) and hands
    message 2 over and writes it: it is never reported LOST for bytes that were never written."""
    from agent_comms import report_journal as rj
    from agent_comms.node_sessions import HANDED_FILE
    from test_delivery_d2b import restarted
    from test_hosted_sessions import children, init, result, send
    sid = start(jenv)["session_id"]
    jtick(jenv)
    send(jenv, sid, "second")
    [child] = children(jenv)

    def failing(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj, "_fullsync", failing)
    child.emit(init(sid), result(sid, text="one"))
    jtick(jenv, times=2)
    assert child.turns() == ["first"]
    assert json.loads((jenv.tmp / "laptop-logs" / HANDED_FILE).read_text()) == {sid: 1}, "message 2 not handed"
    monkeypatch.undo()
    node = restarted(jenv)
    jtick(jenv, node, times=2)
    assert msg(jenv, sid, 1)["state"] == "failed" and msg(jenv, sid, 1)["detail"].startswith("the node restarted")
    [fresh] = children(jenv, node)
    assert fresh.turns() == ["second"], "message 2 is written by the next process"
    assert msg(jenv, sid, 2)["state"] in ("delivered", "running"), msg(jenv, sid, 2)


@pytest.mark.parametrize("durable", [False, True], ids=["before the commit", "after the commit"])
def test_the_hosts_saved_state_on_either_side_of_the_commit(jenv, monkeypatch, durable):
    """(Second review of 612f9dd, finding 1; third review, finding 1) The host settles turn 1 as it ends and saves its
    state BEFORE the end is durable; message 2 is queued. That save keeps `turn` 1 (the end is not durable yet), so
    the evidence is there whichever way the commit then goes. The process dies with the end not durable (the disk
    fails) or durable. Not durable: turn 1 is LOST and message 2 is written by the next process; durable: turn 1 is
    done with its reply and message 2 written; never a LOST for message 2."""
    from agent_comms import report_journal as rj
    from agent_comms.node_sessions import HANDED_FILE
    from agent_comms.session_host import STATE_FILE
    from test_delivery_d2b import restarted
    from test_hosted_sessions import children, init, result, send
    sid = start(jenv)["session_id"]
    jtick(jenv)
    send(jenv, sid, "second")
    [child] = children(jenv)
    if not durable:
        monkeypatch.setattr(rj, "_fullsync", lambda fd: (_ for _ in ()).throw(OSError(5, "I/O error")))
    child.emit(init(sid), result(sid, text="one"))
    tick_only(jenv)                         # (the end published, or not; nothing sent: the process dies here)
    logs = jenv.tmp / "laptop-logs"
    assert json.loads((logs / STATE_FILE).read_text())[sid]["turn"] == "1", "saved before the commit: kept"
    assert json.loads((logs / HANDED_FILE).read_text()) == {sid: 1}, "message 1 handed; message 2 not"
    assert jenv.node.sessions.delivery.journal.blocked(sid) is False
    assert [e.get("kind") for s, evs in jenv.node.sessions.delivery.journal.pending() if s == sid
            for e in evs].count("turn_ended") == (1 if durable else 0)
    monkeypatch.undo()
    node = restarted(jenv)
    jtick(jenv, node, times=3)
    m1 = msg(jenv, sid, 1)
    if durable:
        assert (m1["state"], show(jenv, sid)["reply"]) == ("done", "one"), m1
    else:
        assert m1["state"] == "failed" and m1["detail"].startswith("the node restarted"), m1
    [fresh] = children(jenv, node)
    assert fresh.turns() == ["second"]
    assert msg(jenv, sid, 2)["state"] in ("delivered", "running"), msg(jenv, sid, 2)


@pytest.mark.parametrize("handed", ["missing", "behind"])
def test_with_the_handed_record_missing_or_behind_the_hosts_state_still_makes_the_turn_lost(jenv, monkeypatch,
                                                                                             handed):
    """(Third review of 53fd292, finding 1) Message 1 is handed over and written, and its turn ends, while nothing
    can be made durable (the disk fails): the hub never heard of it (still `queued`). The host's state file keeps
    turn 1 while its end is not durable, so when the process dies and the runner's record of what it handed over is
    lost or behind, the next process's recovery still knows message 1 was written: it is reported LOST, never
    written a second time."""
    from agent_comms import report_journal as rj
    from agent_comms.node_sessions import HANDED_FILE
    from agent_comms.session_host import STATE_FILE
    from test_delivery_d2b import restarted
    from test_hosted_sessions import children, init, result
    sid = start(jenv)["session_id"]
    monkeypatch.setattr(rj, "_fullsync", lambda fd: (_ for _ in ()).throw(OSError(5, "I/O error")))
    tick_only(jenv)
    [child] = children(jenv)
    assert child.turns() == ["first"]
    child.emit(init(sid), result(sid, text="one"))
    tick_only(jenv)
    logs = jenv.tmp / "laptop-logs"
    assert json.loads((logs / STATE_FILE).read_text())[sid]["turn"] == "1", "kept while its end is not durable"
    assert msg(jenv, sid, 1)["state"] == "queued", "the hub never heard of it"
    monkeypatch.undo()
    if handed == "missing":
        (logs / HANDED_FILE).unlink()
    else:
        (logs / HANDED_FILE).write_text(json.dumps({sid: 0}))
    node = restarted(jenv)
    jtick(jenv, node, times=3)
    m1 = msg(jenv, sid, 1)
    assert m1["state"] == "failed" and m1["detail"].startswith("the node restarted"), m1
    assert all(c.turns() == [] for c in children(jenv, node)), "message 1 never written a second time"


def test_once_the_end_is_durable_the_hosts_state_lets_the_turn_go(jenv):
    """(Third review, finding 1) The evidence is kept only until the end is durable: once committed, the host's
    next save has no `turn` for the session."""
    from agent_comms.session_host import STATE_FILE
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    tick_only(jenv)
    jenv.node.sessions.host._save_state()
    assert json.loads((jenv.tmp / "laptop-logs" / STATE_FILE).read_text())[sid]["turn"] is None


def stale_listing(env):
    """A listing fetched now (its fetch time, its data), to be applied later, as a loop whose fetch was out while a
    report worker's POST was answered."""
    runner = env.node.sessions
    fetch_sent = runner.clock()
    return fetch_sent, runner._sync(0)


def apply_listing(env, fetch_sent, data):
    runner = env.node.sessions
    with runner.lock, runner.host.one_drain_budget():
        runner._reconcile(data, fetch_sent)


def test_a_listing_fetched_before_the_end_was_taken_makes_no_lost(jenv):
    """(Third review of 53fd292, finding 2) A listing is fetched while turn 1's end is committed but not yet sent
    (it shows message 1 unsettled); a report worker then sends the end, the hub takes it and the runner's queue
    loses it; only then is that listing reconciled. Neither a live turn nor a pending end is left here, but the hub
    took the end after that listing was fetched: no synthetic LOST is made. A listing fetched afterwards lets that
    evidence go."""
    runner = jenv.node.sessions
    d = runner.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    tick_only(jenv)                         # (the end committed, not yet sent)
    fetch_sent, stale = stale_listing(jenv)
    [view] = [v for v in stale["sessions"] if v["session_id"] == sid]
    assert [m["state"] for m in view["messages"] if m["n"] == 1] in (["delivered"], ["running"]), view["messages"]
    jenv.clock.advance(1)
    sends(jenv)
    assert msg(jenv, sid, 1)["state"] == "done" and not any(x == sid for x, _ in runner.pending)
    apply_listing(jenv, fetch_sent, stale)
    assert not any(x == sid for x, _ in runner.pending), "no synthetic LOST of message 1"
    assert not any(x.sid == sid for x in d.staged)
    jenv.clock.advance(1)
    jtick(jenv, times=2)
    v = show(jenv, sid)
    assert (msg(jenv, sid, 1)["state"], v["reply"], v["turns"]) == ("done", "done it", 1)
    assert sid not in d.taken, "a listing fetched after the hub took it lets the evidence go"


def test_a_listing_fetched_before_the_sessions_ended_was_taken_makes_no_second_ended(jenv):
    """(Third review, finding 2: the same fault at the session's end) The human closes the session; its `ended` is
    committed; a listing is fetched (the session still listed), the `ended` is sent and taken, and only then is that
    listing reconciled: no second `ended` is made for it."""
    runner = jenv.node.sessions
    sid = start(jenv)["session_id"]
    jtick(jenv)
    assert jenv.human.post(f"/api/hosted-sessions/{sid}/close").status_code == 200
    tick_only(jenv)                         # (the close applied here: `ended` committed, not yet sent)
    assert any(x == sid and e.get("kind") == "ended" for x, e in runner.pending)
    fetch_sent, stale = stale_listing(jenv)
    assert any(v["session_id"] == sid for v in stale["sessions"]), "still listed"
    jenv.clock.advance(1)
    sends(jenv)
    assert not any(x == sid for x, _ in runner.pending), "the hub took it"
    apply_listing(jenv, fetch_sent, stale)
    assert not any(x == sid and e.get("kind") == "ended" for x, e in runner.pending), "no second ended"


# ------------------------------------------------------------ finding 2: a stalled commit holds no listing, no sibling


def test_a_stalled_commit_holds_neither_the_listing_nor_another_sessions_report(jenv, monkeypatch):
    """(Finding 2) The publisher threads and the report workers run, as in a node. A's commit is stuck in its write:
    every pass of the loop still returns at once (it only wakes the publishers), B's end is committed by another
    publisher and delivered, and B's next message is listed, handed over and written; A stays fenced. Once A's
    write returns, A's end goes too."""
    import time
    from agent_comms import report_journal as rj
    from test_delivery_d2b import two_sessions
    from test_hosted_sessions import init, result, send
    runner = jenv.node.sessions
    d = runner.delivery
    a, b, by = two_sessions(jenv)
    stuck, go = threading.Event(), threading.Event()
    real = rj.Journal._store
    name_a = rj._name(a)

    def store(self, name, s):
        if name == name_a:
            stuck.set()
            go.wait(20)
        return real(self, name, s)
    monkeypatch.setattr(rj.Journal, "_store", store)
    d.start()
    try:
        by[a].emit(init(a), result(a, text="for a"))
        by[b].emit(init(b), result(b, text="for b"))
        send(jenv, b, "b again")
        slowest = 0.0
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (msg(jenv, b, 1)["state"] == "done"
                                                   and by[b].turns() == ["first", "b again"]):
            t0 = time.monotonic()
            runner.pass_once()
            slowest = max(slowest, time.monotonic() - t0)
            time.sleep(0.05)
        assert stuck.is_set(), "A's commit is stuck"
        assert msg(jenv, b, 1)["state"] == "done" and by[b].turns() == ["first", "b again"]
        assert slowest < 1.0, f"a pass waited {slowest:.2f} s on a commit"
        assert by[a].turns() == ["first"] and msg(jenv, a, 1)["state"] != "done", "A fenced, not sent"
    finally:
        go.set()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and msg(jenv, a, 1)["state"] != "done":
        runner.pass_once()
        time.sleep(0.05)
    runner.stopping.set()
    for t in d.publishers + d.workers:
        t.join(5)
    assert msg(jenv, a, 1)["state"] == "done"


def test_at_startup_a_stalled_repair_never_holds_the_first_listing(jenv, monkeypatch):
    """(Second review of 612f9dd, finding 2) The runner started as a node starts it (`SessionRunner.start`, its real
    threads), the journal's repair stuck in its sync (restored sync debt on a stalled disk), and the scheduler slow to
    come back to the starting thread: the loop's first pass already finds the publisher threads (never the inline
    publication and repair), fetches the listing and writes the queued message while the repair is still stuck."""
    import time
    from agent_comms import report_journal as rj
    from test_hosted_sessions import children
    runner = jenv.node.sessions
    d = runner.delivery
    start(jenv)
    stuck, go = threading.Event(), threading.Event()

    def repair(self):
        stuck.set()
        go.wait(20)
    monkeypatch.setattr(rj.Journal, "repair", repair)
    real_start = d.start

    def slow_start():
        time.sleep(0.3)         # (the starting thread descheduled: the loop thread, if started, runs first)
        real_start()
    d.start = slow_start
    try:
        runner.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not [c for c in children(jenv) if c.turns() == ["first"]]:
            time.sleep(0.05)
        assert stuck.is_set() and not go.is_set(), "the repair is stuck"
        assert [c.turns() for c in children(jenv)] == [["first"]], "the first listing went on and its message written"
    finally:
        go.set()
        runner.shutdown()


# ------------------------------------------------------------ finding 3: a session's completions, in order


def test_an_older_completion_stalled_after_its_receipt_never_overwrites_a_newer_ones(jenv):
    """(Finding 3) Report 1 of A is answered (its receipt durable, its claim ended) and its worker stalls before the
    runner's updates. A newer report of A is claimed by another worker: it waits for the first to finish, so the
    runner's acknowledgement for A is the NEWER report's, never overwritten by the older one."""
    import time
    runner = jenv.node.sessions
    d = runner.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    tick_only(jenv)
    real_after = d._after
    stalled, go, calls = threading.Event(), threading.Event(), []

    def after(*a):
        calls.append(a[4])                  # (its send time)
        if len(calls) == 1:
            stalled.set()
            go.wait(10)
        real_after(*a)
    d._after = after
    first = threading.Thread(target=lambda: d.send_once(limit=1))
    first.start()
    assert stalled.wait(5), "report 1 answered; its runner updates stalled"
    jenv.clock.advance(5)
    runner.reported.pop(sid, None)          # (a newer status to report: report 2)
    second = threading.Thread(target=lambda: d.send_once(limit=1))
    second.start()
    time.sleep(0.3)
    assert second.is_alive() and len(calls) == 1, "report 2 waits for report 1's completion"
    go.set()
    first.join(10)
    second.join(10)
    assert len(calls) == 2 and calls[1] > calls[0]
    assert runner.report_ack[sid][0] == calls[1], "the newer report's acknowledgement stands"


def tick_only(env):
    from test_hosted_sessions import tick
    tick(env)


# ------------------------------------------------------------ finding 5: a 422 waits for a newer listing


def test_a_report_refused_422_waits_for_a_newer_listing_while_its_siblings_go_on(jenv):
    """(Finding 5) A's keyed report is refused 422 and the listing stalls (no pass runs). However often the workers
    look, A's report is not sent again (no try is spent, so it is due at once: it is held back until a NEWER listing
    is applied); B's report goes. Once a newer listing is applied, A's report goes once more."""
    from test_delivery_d2b import two_sessions
    from test_hosted_sessions import init, result
    a, b, by = two_sessions(jenv)
    w = wire(jenv, lambda m, path, body: 422 if path.endswith(a) and body and "report_id" in body else None)
    by[a].emit(init(a), result(a, text="for a"))
    by[b].emit(init(b), result(b, text="for b"))
    tick_only(jenv)                         # (one listing applied, the ends committed; then the listing stalls)
    for _ in range(5):
        later(jenv.node, 70)
        sends(jenv)
    posts_a = [1 for path, _, _ in w.posts if path.endswith(a)]
    assert len(posts_a) == 1, "sent once, then held back while no newer listing came"
    assert msg(jenv, b, 1)["state"] == "done", "B was not held back"
    tick_only(jenv)                         # (a newer listing: A may go once more)
    sends(jenv)
    assert len([1 for path, _, _ in w.posts if path.endswith(a)]) == 2


# ------------------------------------------------------------ finding 6: only the hub's own 404 forgets


@pytest.mark.parametrize("bare", [(404, None), (404, {"error": "not_found", "message": "no such route"}),
                                  (404, {"detail": "Not Found"})], ids=["a proxy's page", "another 404", "a route's"])
def test_a_404_that_is_not_the_hubs_word_forgets_nothing_and_the_report_goes_once_the_hub_is_back(jenv, bare):
    """(Finding 6) A's report is answered 404 twice by something that is not the hub's report route saying it does
    not know the session (a proxy's page, a generic not_found, a framework's route 404): no evidence. The report is
    retried, never quarantined or forgotten; once the hub answers again it is delivered, once."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    left = [2]

    def plan(m, path, body):
        if path.endswith(sid) and left[0] > 0:
            left[0] -= 1
            return bare
        return None
    wire(jenv, plan)
    jtick(jenv)
    runner = jenv.node.sessions
    rows = [r for r in runner.delivery.view()["sessions"] if r["session_id"] == sid]
    assert rows and rows[0]["events"] >= 1 and rows[0]["report"]["quarantined"] is None, "kept, not forgotten"
    for _ in range(3):
        later(jenv.node, 70)
        jtick(jenv)
    view = show(jenv, sid)
    assert (msg(jenv, sid, 1)["state"], view["turns"], view["reply"]) == ("done", 1, "done it")


def test_a_forget_on_the_hubs_404_drops_from_the_queue_only_what_it_forgot(jenv):
    """(Second review of 612f9dd, finding 3) A's report is answered with the hub's own 404 while a later event of A
    is staged and not yet committed. The forget drops the committed batch only; the staged event stays in the
    runner's queue (the journal's mirror, what the reconciliation looks at) and, once a publisher commits it, it is
    durable AND in view: never durable work the runner cannot see."""
    runner = jenv.node.sessions
    d = runner.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    tick_only(jenv)                         # (the end committed, not yet sent)
    later_event = {"kind": "turn_ended", "message": 7, "ok": False, "delivered": False, "detail": "staged"}
    staged = []

    def plan(m, path, body):
        if not path.endswith(sid):
            return None
        if not staged:
            with runner.lock:               # (staged while the report is on its way, never committed before the forget)
                runner._add(sid, dict(later_event))
            staged.append(1)
        return (404, {"error": "report_session_unknown", "message": "not hosted"})
    wire(jenv, plan)
    sends(jenv)
    rows = [r for r in d.view()["sessions"] if r["session_id"] == sid]
    assert rows and rows[0]["ignored"][-1]["outcome"] == "forgotten", "the committed batch was forgotten"
    mine = [e for x, e in runner.pending if x == sid]
    assert [e.get("message") for e in mine] == [7], "the staged event is still in the runner's queue, alone"
    d.publish()
    [(_, durable)] = [p for p in d.journal.pending() if p[0] == sid]
    assert [e.get("message") for e in durable] == [7], "durable"
    assert [e.get("message") for x, e in runner.pending if x == sid] == [7], "and in view"


def test_the_hub_says_its_own_code_for_a_keyed_report_of_a_session_it_does_not_host(jenv):
    """(Finding 6) The hub's report route: a keyed report for a session it does not host for this node is refused
    404 `report_session_unknown`; an unkeyed one keeps main's `not_found`."""
    import uuid
    unknown = str(uuid.uuid4())
    r = jenv.laptop.post(f"/api/nodes/sessions/{unknown}", json={"events": [], "seq": 5,
                                                                "report_id": str(uuid.uuid4())})
    assert (r.status_code, r.json()["error"]) == (404, "report_session_unknown")
    r = jenv.laptop.post(f"/api/nodes/sessions/{unknown}", json={"events": [], "seq": 5})
    assert (r.status_code, r.json()["error"]) == (404, "not_found")


# ------------------------------------------------------------ finding 4: stamps and the status file, one at a time


def test_concurrent_workers_take_distinct_stamps_and_the_saved_stamp_is_the_highest(jenv):
    """(Finding 4) Eight workers take report stamps at once: every stamp is distinct, and the stamp saved on disk is
    the highest one taken (never an older one written last, never a temporary file lost to another writer)."""
    d = jenv.node.sessions.delivery
    got, errors = [], []

    def take():
        try:
            for _ in range(100):
                got.append(d.stamp())
        except Exception as e:      # (a race on the fixed temporary path shows as FileNotFoundError)
            errors.append(type(e).__name__)
    threads = [threading.Thread(target=take) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == [] and len(got) == 800 and len(set(got)) == 800
    saved = json.loads((jenv.tmp / "laptop-logs" / SEQ_FILE).read_text())["seq"]
    assert saved == max(got)


def test_a_stalled_status_write_parks_no_sender_nor_the_shutdown(jenv, monkeypatch):
    """(Second review of 612f9dd, finding 4) The node's threads running, the status file's write stuck on its disk:
    every sender keeps going (a healthy report completes while the write is still stuck), and the shutdown's last
    pass does not wait on that write."""
    import time
    runner = jenv.node.sessions
    d = runner.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)
    stuck, go = threading.Event(), threading.Event()
    real = runner._write_private

    def write_private(path, data):
        if path.name == report_delivery.STATUS_FILE:
            stuck.set()
            go.wait(30)
        return real(path, data)
    monkeypatch.setattr(runner, "_write_private", write_private)
    d._last_view = None                     # (the next status write writes)
    d.start()
    try:
        assert stuck.wait(5), "a status write is stuck"
        time.sleep(0.3)                     # (every sender has been round its idle loop since)
        turn_ends(jenv, sid)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and msg(jenv, sid, 1)["state"] != "done":
            runner.pass_once()
            time.sleep(0.05)
        assert msg(jenv, sid, 1)["state"] == "done" and not go.is_set(), "delivered while the status write is stuck"
        t0 = time.monotonic()
        runner.shutdown()
        assert time.monotonic() - t0 < report_delivery.FINAL_SECONDS - 2, "the shutdown did not wait on it"
    finally:
        go.set()
        runner.stopping.set()
        for t in [*d.publishers, *d.workers, d.status_thread]:
            if t is not None:
                t.join(5)


def test_concurrent_status_writes_never_collide(jenv):
    """(Finding 4) The status file written by several workers at once: never a failed write, always whole JSON."""
    d = jenv.node.sessions.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)

    def write():
        for _ in range(50):
            d._last_view = None         # (each call writes)
            d._write_status()
    threads = [threading.Thread(target=write) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(w[0] == "status" for _, w in d._said), "no status write failed"
    json.loads((jenv.tmp / "laptop-logs" / report_delivery.STATUS_FILE).read_text())
    assert show(jenv, sid)
