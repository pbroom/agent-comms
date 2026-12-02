"""Delivery D2b: the node's session reports through the report journal (report_delivery.py), behind
`[dispatch.sessions] report_journal`. A real hub app on its real database and a real node (its session runner and
host, children with a scripted stdout) in fresh temporary directories; faults are injected at the journal's commit
boundary or at the node's transport. Never a real agent CLI."""
from __future__ import annotations

import json
import os

import httpx
import pytest

from agent_comms import hosted, report_delivery, report_journal as rj

from test_hosted_sessions import (children, init, make_node, msg, node_config, result, send, session_env, show,
                                  start, tick)


pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


def later(node, seconds: float) -> None:
    """The node's journal clock (wall seconds) moved on by `seconds`, from now on."""
    d = node.sessions.delivery
    before = d.wall
    d.wall = lambda: before() + seconds


def jconfig(env, **sessions):
    return node_config(env, sessions={"enabled": True, "report_journal": True} | sessions)


@pytest.fixture
def jenv(tmp_path):
    return session_env(tmp_path, config=jconfig)


def sends(env, node=None) -> int:
    """The report workers' work, driven here (no threads in a node driven pass by pass)."""
    return (node or env.node).sessions.delivery.send_once()


def jtick(env, node=None, times=1) -> None:
    for _ in range(times):
        tick(env, node)
        sends(env, node)


def result_rows(env, sid) -> list:
    """The hub's result rows for a session's messages: one per settled turn, never two."""
    rows = env.board.conn.execute("SELECT key FROM board_state WHERE key LIKE ?", (f"host.msg.{sid}.%",)).fetchall()
    return sorted(k for (k,) in rows)


class Wire:
    """The node's transport to the hub, with faults: `plan(method, path, json_body)` returns None (forward), "down"
    (connection refused, nothing reaches the hub), "lose" (the hub takes and commits it; the answer is lost on the
    way back) or a status code (answered by a hub that refuses it, nothing applied). Every POST body is recorded."""

    def __init__(self, hub, plan=None):
        self.hub, self.plan, self.posts = hub, plan or (lambda *a: None), []

    def request(self, method, path, **kw):
        body = None
        if method == "POST" and kw.get("content") is not None:
            body = json.loads(kw["content"])
        elif method == "POST":
            body = kw.get("json")
        if method == "POST":
            self.posts.append((path, body, kw.get("content")))
        p = self.plan(method, path, body) if method == "POST" else None
        if p is None:
            return self.hub.request(method, path, **kw)
        if p == "down":
            raise httpx.ConnectError("connection refused")
        if p == "lose":
            self.hub.request(method, path, **kw)
            raise httpx.ReadTimeout("timed out")
        status, answer = p if isinstance(p, tuple) else (p, {"error": "refused"})
        if answer is None:      # (a bare page, as a proxy answers)
            return httpx.Response(status, text="Not Found", request=httpx.Request(method, "http://hub" + path))
        return httpx.Response(status, json=answer, request=httpx.Request(method, "http://hub" + path))


def wire(env, plan=None, node=None) -> Wire:
    runner = (node or env.node).sessions
    w = Wire(runner.client, plan)
    runner.client = w
    return w


def turn_ends(env, sid, text="done it", node=None) -> None:
    """The session's process answers its turn (the node is not ticked here)."""
    [child] = [c for c in children(env, node)][-1:]
    child.emit(init(sid), result(sid, text=text))


def restarted(env, node=None):
    """A new node process over the same log directory (the old one died: nothing of it runs on)."""
    old = node or env.node
    fresh = make_node(env, config=jconfig(env), log_dir=env.tmp / "laptop-logs")
    for c in children(env, old):
        fresh.procs.external[c.pid] = f"start-{c.pid}"
    fresh.sessions.recover()
    return fresh


def test_a_turn_goes_through_the_journal_and_its_report_carries_an_id(jenv):
    sid = start(jenv)["session_id"]
    jtick(jenv)
    [child] = children(jenv)
    child.emit(init(sid), result(sid, text="done it"))
    jtick(jenv)
    m = msg(jenv, sid, 1)
    assert m["state"] == "done", m
    assert show(jenv, sid)["reply"] == "done it"
    receipts = jenv.board.conn.execute("SELECT key FROM board_state WHERE key LIKE ?",
                                       (f"{hosted.REPORT_PREFIX}{sid}.%",)).fetchall()
    assert receipts, "the reports carried ids: the hub kept receipts"
    assert jenv.node.sessions.pending == [], "what the hub took leaves the runner's queue (the journal's mirror)"
    assert jenv.node.sessions.delivery.journal.view()["sessions"] == [] or all(
        r["events"] == 0 for r in jenv.node.sessions.delivery.journal.view()["sessions"])


# ------------------------------------------------------------ the fence, and the real watchdog beside a stalled sync


def test_a_stalled_terminal_commit_fences_its_queued_next_turn_and_the_real_watchdog_meets_its_deadline(
        jenv, monkeypatch):
    """(W2, W3; Sol's plan check, item 2) A's turn ends with A's next message already queued, and A's commit stalls in
    its file sync on the loop's own pass. Meanwhile:
    - the host never writes A's next turn (the end is still in its source: the turn gate fences A), not even from
      its own inbox inside `tick`;
    - the REAL deadline watchdog thread meets B's self-stop (B's turn in flight, the node past its deadline): SIGTERM
      to B's process group while the commit is still stuck: the runner lock is never held across the sync.
    Once the sync returns, A's end is durable, its source let go, and A's next turn is written."""
    import threading
    import time
    from test_hosted_sessions import P2, value_after_any
    runner = jenv.node.sessions
    a = start(jenv)["session_id"]
    b = start(jenv, project=P2)["session_id"]
    send(jenv, a, "second")
    jtick(jenv)
    ca = next(c for c in children(jenv) if value_after_any(jenv, c) == a)
    cb = next(c for c in children(jenv) if value_after_any(jenv, c) == b)
    cb.emit(init(b))
    jtick(jenv)
    ca.emit(init(a), result(a, text="one"))
    stuck, go = threading.Event(), threading.Event()
    real = rj._fullsync

    def slow(fd):
        if threading.current_thread().name == "the-pass":
            stuck.set()
            go.wait(10)
        real(fd)
    monkeypatch.setattr(rj, "_fullsync", slow)
    runner.watch_seconds = 0.05
    t = threading.Thread(target=runner.pass_once, name="the-pass")
    w = threading.Thread(target=runner._watch, name="the-watchdog", daemon=True)
    try:
        t.start()
        assert stuck.wait(5), "A's commit is under way and stuck"
        assert ca.turns() == ["first"], "A's next turn waits for its end to be durable"
        jenv.clock.advance(runner.self_stop_seconds + 5)     # (B's node is past its self-stop deadline)
        w.start()
        deadline = time.monotonic() + 3
        while cb.terminated == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert cb.terminated == 1, "the watchdog met B's deadline (its SIGTERM) during A's stalled sync"
        assert t.is_alive() and stuck.is_set(), "... while A's commit was still stuck"
        assert ca.terminated == 0 and ca.turns() == ["first"]
    finally:
        go.set()
        t.join(10)
        runner.stopping.set()
        if w.ident is not None:     # (an assertion before its start leaves no thread to wait for)
            w.join(5)
    assert any(e.get("message") == 1 and e.get("kind") == "turn_ended" for x, e in runner.pending if x == a)
    assert not any(e.session_id == a and e.kind == "turn_ended" for e in runner.host._outbox.current()), "let go"
    runner.stopping.clear()
    jenv.clock.advance(-(runner.self_stop_seconds + 5))
    runner._last_contact = jenv.clock.t
    runner.latched_at = None
    tick(jenv)
    assert ca.turns() == ["first", "second"], "durable now: A's next turn is written"


# ------------------------------------------------------------ one session's failures hold no other, nor the listing


def two_sessions(env):
    from test_hosted_sessions import P2, value_after_any
    a = start(env)["session_id"]
    b = start(env, project=P2)["session_id"]
    jtick(env)
    by = {value_after_any(env, c): c for c in children(env)}
    return a, b, by


@pytest.mark.parametrize("fault", [429, 500, 503, "down"])
def test_a_session_whose_reports_fail_for_a_while_is_retried_alone_and_delivered_once(jenv, fault):
    """(W4) A's reports are answered 429 (its receipt quota), 500, 503, or never reach the hub, twice. B's report goes
    in the same passes, B's next message is listed and written (the listing never waits), and once the hub takes
    A's report again A's turn is delivered exactly once."""
    a, b, by = two_sessions(jenv)
    failures = [2]

    def plan(m, path, body):
        if path.endswith(a) and failures[0] > 0:
            failures[0] -= 1
            return fault
        return None
    wire(jenv, plan)
    by[a].emit(init(a), result(a, text="for a"))
    by[b].emit(init(b), result(b, text="for b"))
    jtick(jenv)
    assert msg(jenv, b, 1)["state"] == "done" and msg(jenv, a, 1)["state"] != "done"
    send(jenv, b, "b again")
    jtick(jenv)
    assert by[b].turns() == ["first", "b again"], "the listing went on"
    for _ in range(3):
        later(jenv.node, 70)
        jtick(jenv)
    view = show(jenv, a)
    assert (msg(jenv, a, 1)["state"], view["reply"], view["turns"]) == ("done", "for a", 1)


def test_a_session_whose_report_is_refused_for_good_is_held_for_a_person_and_never_holds_another(jenv):
    """(W4; Sol's plan check, item 5) A's report is answered 409 (the hub holds its id for other bytes): quarantined,
    visible, nothing of it applied at the hub (A's turn not settled by it), and A's later events wait behind it. B's
    reports and the listing go on."""
    a, b, by = two_sessions(jenv)
    wire(jenv, lambda m, path, body: 409 if path.endswith(a) else None)
    by[a].emit(init(a), result(a, text="for a"))
    by[b].emit(init(b), result(b, text="for b"))
    jtick(jenv, times=2)
    assert msg(jenv, b, 1)["state"] == "done"
    assert msg(jenv, a, 1)["state"] != "done", "nothing of the refused report applied"
    [row] = [r for r in jenv.node.sessions.delivery.view()["sessions"] if r["session_id"] == a]
    assert row["report"]["quarantined"]["reason"] == "409"
    status = json.loads((jenv.tmp / "laptop-logs" / report_delivery.STATUS_FILE).read_text())
    assert any(r["session_id"] == a and r["report"]["quarantined"] for r in status["sessions"]), "visible"
    send(jenv, b, "b again")
    jtick(jenv)
    assert by[b].turns() == ["first", "b again"]
    by[b].emit(result(b, text="b two"))
    jtick(jenv, times=2)
    assert not jenv.node.sessions.active(), "a report held for a person keeps no short cadence (the long poll)"


@pytest.mark.parametrize("poisoned", ["first", "second"])
def test_a_session_refused_at_its_commit_holds_no_other_session(jenv, poisoned):
    """(Sol's plan check, item 5: a poisoned session A while B and the listing progress) A's journal file is
    refused at the commit boundary (SessionBlocked, as for damage): A's end stays in its source and A is fenced; B's
    end is committed, sent and delivered in the same passes, and B's next message is written. Whichever of the two
    sessions is the poisoned one (the first opened or the second).
    The order the pin depends on is ESTABLISHED, by the real route, and asserted: A's end is staged first, in a pass of
    its own, its commit failing, before B's end exists; so in the pass that has B's end, A's uncommitted events are
    staged AHEAD of B's and A's commit is tried (and fails) BEFORE B's (observed by a spy on the commit, which changes
    nothing). A pass that stopped at A's failure would leave B uncommitted: caught every time, never by chance."""
    a, b, by = two_sessions(jenv)
    if poisoned == "second":
        a, b = b, a
    runner = jenv.node.sessions
    delivery = runner.delivery
    delivery.journal._damaged[rj._name(a)] = "ValueError"
    send(jenv, a, "a again")
    send(jenv, b, "b again")
    jtick(jenv)                                         # (both messages queued at the node, nothing of B left staged)
    by[a].emit(init(a), result(a, text="for a"))
    jtick(jenv)                                         # A's end alone: staged, its commit refused
    staged = list(delivery.staged)
    assert staged and {x.sid for x in staged} == {a}, [(x.sid, x.event.get("kind")) for x in staged]
    assert any(x.event.get("kind") == "turn_ended" for x in staged), "A's end staged, uncommitted, and nothing of B's"
    tried: list = []
    real = delivery._commit_one

    def commit_one(sid, items):
        ok = real(sid, items)
        tried.append((sid, ok))
        return ok
    delivery._commit_one = commit_one               # (observes the order; changes nothing)
    by[b].emit(init(b), result(b, text="for b"))
    jtick(jenv)                                         # B's end staged BEHIND A's
    assert tried and tried[0] == (a, False), tried
    assert (b, True) in tried[1:], ("in the same pass, after A's failed commit, B's is made", tried)
    jtick(jenv)
    assert msg(jenv, b, 1)["state"] == "done" and by[b].turns() == ["first", "b again"]
    assert msg(jenv, a, 1)["state"] != "done" and by[a].turns() == ["first"], "A waits, fenced"
    assert any(e.session_id == a and e.kind == "turn_ended" for e in runner.host._outbox.current())


def test_an_ended_session_is_not_forgotten_before_its_end_is_durable(jenv, monkeypatch):
    """(W2; Sol's plan check, item 2: no outbox purge before the commit) The human closes a session while the disk
    fails: the node stops its process and the session ends here, but it is not forgotten (its events would be purged
    from their source) until they are durable; then it is."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    run = jenv.node.sessions
    [child] = children(jenv)
    child.emit(init(sid), result(sid, text="one"))
    jtick(jenv)

    def failing(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj, "_fullsync", failing)
    jenv.human.post(f"/api/hosted-sessions/{sid}/close")
    jtick(jenv, times=3)
    s = run.host.sessions.get(sid)
    assert s is not None and s.ended and s.child is None, "ended here, and kept"
    assert run.delivery.holds(sid)
    monkeypatch.undo()
    jtick(jenv, times=3)
    assert sid not in run.host.sessions, "durable now: forgotten"


def test_a_session_the_hub_stops_listing_keeps_its_durable_work_in_the_queue(jenv):
    """(Sol's plan check, item 3) The session's end is durable but not yet taken (the hub cannot be reached for
    reports); the human closes it while the node is away, so the hub stops listing it and the node drops it. Its
    durable end stays in the runner's queue (the journal's mirror: main would purge it), is sent once the hub takes
    reports again, and leaves the queue then."""
    from agent_comms import nodes
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    down = [True]
    wire(jenv, lambda m, path, body: "down" if down[0] else None)
    jtick(jenv)
    jenv.clock.advance(nodes.NODE_STALE_SECONDS + 1)
    jenv.human.post(f"/api/hosted-sessions/{sid}/close")
    jtick(jenv)
    run = jenv.node.sessions
    assert sid not in run.host.sessions, "dropped, closed and forgotten here"
    assert any(x == sid and e.get("kind") == "turn_ended" for x, e in run.pending), "kept: it is durable"
    down[0] = False
    later(jenv.node, 120)
    jtick(jenv, times=2)
    assert not any(x == sid and e.get("kind") == "turn_ended" for x, e in run.pending)


# ------------------------------------------------------------ a rolled-back hub, a late end, a replay, a 404


class Rolled(Wire):
    """A hub rolled back to one that takes no report ids, while `rolled[0]`: its listing names no `report_id`, and a
    report that carries one is refused whole (422, its model forbids the field). Then upgraded again."""

    def __init__(self, hub):
        super().__init__(hub, self._refuse)
        self.rolled, self.refused = [True], [False]

    def _refuse(self, m, path, body):
        if self.rolled[0] and body and "report_id" in body:
            self.refused[0] = True
            return 422
        return None

    def request(self, method, path, **kw):
        resp = super().request(method, path, **kw)
        # (rolled back between a listing and a send: the listings after its first refusal name no report id)
        if (method == "GET" and path == "/api/nodes/sessions" and self.rolled[0] and self.refused[0]
                and resp.status_code == 200):
            data = resp.json()
            data["features"] = [f for f in data.get("features", []) if f != "report_id"]
            return httpx.Response(200, json=data, request=httpx.Request(method, "http://hub" + path))
        return resp


def test_a_hub_rolled_back_to_one_without_report_ids_pauses_keyed_reports_and_nothing_goes_without_its_id(jenv):
    """(W4) The hub is rolled back: its next listing names no `report_id`, and a keyed report is refused (422).
    Nothing of the session is sent meanwhile, never stripped of its id (no legacy resend); the report waits, no try
    spent. Upgraded again, the SAME bytes go and the turn is delivered once."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    runner = jenv.node.sessions
    w = Rolled(runner.client)
    runner.client = w
    turn_ends(jenv, sid)
    jtick(jenv, times=3)
    assert msg(jenv, sid, 1)["state"] != "done"
    keyed = [body for path, body, raw in w.posts if path.endswith(sid)]
    assert keyed and all("report_id" in b for b in keyed), "never sent without its id"
    assert not runner.delivery._takes_ids() and runner.delivery.send_once() == 0, "paused"
    [row] = runner.delivery.view()["sessions"]
    assert row["report"]["quarantined"] is None and row["report"]["tries"] == 0, "waiting, no try spent"
    w.rolled[0] = False
    jtick(jenv, times=2)
    view = show(jenv, sid)
    assert (msg(jenv, sid, 1)["state"], view["turns"], view["reply"]) == ("done", 1, "done it")
    sent = [raw for path, body, raw in w.posts if path.endswith(sid) and body.get("events")]
    assert len(set(sent)) == 1, "the same bytes every time"


def test_an_end_that_arrives_after_the_hub_settled_the_turn_lost_is_ignored_and_no_second_result(jenv):
    """(Sol's plan check, item 5) The node is silent long enough for the hub to settle the turn as node_lost; then
    the turn's real end arrives through the journal. The hub takes the report and says it ignored that end (its
    receipt), the journal keeps that disposition for a person, and the message keeps its one settlement."""
    from agent_comms import nodes
    sid = start(jenv)["session_id"]
    jtick(jenv)
    jenv.clock.advance(nodes.NODE_LOST_SECONDS + 1)
    assert msg(jenv, sid, 1)["detail"].startswith("node_lost")
    turn_ends(jenv, sid, text="too late")
    jtick(jenv, times=2)
    m = msg(jenv, sid, 1)
    assert m["state"] == "failed" and m["detail"].startswith("node_lost") and show(jenv, sid)["reply"] is None
    [row] = jenv.node.sessions.delivery.view()["sessions"]
    assert row["events"] == 0 and row["ignored"][-1]["items"][0]["why"] == "settled"


def test_a_replay_renews_contact_and_gives_no_steer_authority(jenv):
    """(W4; Sol's plan check, item 4) A replayed answer is no new acknowledgement: the node loop's contact is renewed
    from the request's send time, and the session gets no report acknowledgement (no steer authority, no status)."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    wire(jenv, lambda m, path, body: "lose" if body and body.get("events") else None)
    jtick(jenv)
    node = restarted(jenv)
    later(node, 120)
    tick(jenv, node)                        # (the listing: the loop's contact is its send time)
    jenv.clock.advance(30)
    runner = node.sessions
    listed = runner.last_contact
    sends(jenv, node)                       # (the resend: replayed)
    assert sid not in runner.report_ack, "no acknowledgement from a replay"
    assert runner.last_contact == jenv.clock.t > listed, "contact renewed from the replay's own send time"
    assert runner.delivery.view()["sessions"] == [] or all(r["events"] == 0 for r in runner.delivery.view()["sessions"])


def test_a_session_the_hub_answers_404_is_forgotten_with_what_it_held_kept_for_a_person(jenv):
    """(Part 0, F1, wired) The hub does not know the session (404): its report is quarantined, the session's work is
    forgotten on that evidence alone, a diagnostic names what was dropped, and nothing of it is sent again."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    unknown = (404, {"error": "report_session_unknown", "message": "session is not hosted on this node"})
    w = wire(jenv, lambda m, path, body: unknown if path.endswith(sid) else None)
    turn_ends(jenv, sid)
    jtick(jenv, times=2)
    runner = jenv.node.sessions
    [row] = runner.delivery.view()["sessions"]
    assert row["events"] == 0 and row["ignored"][-1]["outcome"] == "forgotten"
    assert not any(x == sid for x, _ in runner.pending)
    assert runner.reported.get(sid) == runner.status.get(sid), "as main: its status is not sent again"
    n = len(w.posts)
    jtick(jenv, times=2)
    # (this hub still lists the session, so its reconciliation may report the turn LOST, as main would after
    # dropping a 404'd report: new work. What was forgotten is never sent again.)
    assert not any(body and any(e.get("text") == "done it" for e in body.get("events", []))
                   for path, body, _ in w.posts[n:]), "the forgotten end is never sent again"


def test_a_session_the_listing_omits_keeps_its_durable_end_and_the_restart_replays_it(jenv):
    """(Sol's plan check, item 3) The turn's end is committed at the hub but the answer is lost; the node dies; the
    human closes the session while the node is away (the hub ends it at once). The next node process's listing omits
    the session: that is no reason to forget durable work. The journal sends the same bytes; the hub (which keeps the
    session's record while its receipt lives) answers `replayed`, and the report clears: one turn, its reply."""
    from agent_comms import nodes
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    wire(jenv, lambda m, path, body: "lose" if body and body.get("events") else None)
    jtick(jenv)
    assert msg(jenv, sid, 1)["state"] == "done"
    jenv.clock.advance(nodes.NODE_STALE_SECONDS + 1)
    assert jenv.human.post(f"/api/hosted-sessions/{sid}/close").json()["state"] == "ended"
    node = restarted(jenv)
    later(node, 120)
    w = wire(jenv, node=node)
    jtick(jenv, node, times=2)
    listing = node.sessions.client.hub.get("/api/nodes/sessions").json()
    assert sid not in [v.get("session_id") for v in listing["sessions"]], "the listing omits it"
    assert any(path.endswith(sid) for path, _, _ in w.posts), "its durable end was sent again"
    rows = node.sessions.delivery.view()["sessions"]
    assert all(r["events"] == 0 for r in rows if r["session_id"] == sid), "replayed and cleared"
    assert show(jenv, sid)["turns"] == 1 and show(jenv, sid)["reply"] == "done it"


# ------------------------------------------------------------ shutdown


def test_shutdown_with_unsent_work_leaves_it_in_the_journal_and_the_next_start_sends_it_once(jenv):
    """(W6) The hub cannot be reached when the node shuts down: the shutdown completes (its last pass is bounded),
    what is durable stays in the journal in order, and the next node process sends it: one turn, its reply."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    wire(jenv, lambda m, path, body: "down")
    jtick(jenv)
    jenv.node.sessions.shutdown()
    assert msg(jenv, sid, 1)["state"] != "done"
    node = restarted(jenv)
    later(node, 120)
    jtick(jenv, node, times=2)
    view = show(jenv, sid)
    assert (msg(jenv, sid, 1)["state"], view["turns"], view["reply"]) == ("done", 1, "done it")


def test_shutdown_completes_with_a_wedged_sender_and_a_wedged_sync(jenv, monkeypatch):
    """(W6; Sol's plan check, item 4) The hub hangs every report and the disk's sync hangs: the shutdown still
    completes within its bound (the stop never waits on journal I/O or a send); committed work survives for the
    next start."""
    import threading
    import time
    monkeypatch.setattr(report_delivery, "FINAL_SECONDS", 0.5)
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    tick(jenv)                              # (committed)
    hang = threading.Event()
    wire(jenv, lambda m, path, body: hang.wait(30) and None)
    real = rj._fullsync
    monkeypatch.setattr(rj, "_fullsync", lambda fd: (hang.wait(30), real(fd))[1])
    t0 = time.monotonic()
    try:
        jenv.node.sessions.shutdown()
        assert time.monotonic() - t0 < 5, "the shutdown did not wait on the wedged send or sync"
    finally:
        hang.set()
    monkeypatch.setattr(rj, "_fullsync", real)
    node = restarted(jenv)
    later(node, 120)
    jtick(jenv, node, times=2)
    assert msg(jenv, sid, 1)["state"] == "done" and show(jenv, sid)["turns"] == 1


def test_a_disk_failure_at_the_commit_keeps_the_end_in_its_source_the_session_fenced_and_says_so(jenv, monkeypatch,
                                                                                                caplog):
    """(W2) The disk fails at the terminal commit: the end stays in the host's outbox (not acknowledged), the session's
    queued next message is not written, and the failure is said once with its type, never its text. The disk comes
    back: the end is durable, its source let go, the next turn written, and the turn delivered once."""
    import logging
    sid = start(jenv)["session_id"]
    send(jenv, sid, "second")
    jtick(jenv)
    [child] = children(jenv)
    runner = jenv.node.sessions

    def failing(fd):
        raise OSError(5, "the secret disk message")
    monkeypatch.setattr(rj, "_fullsync", failing)
    child.emit(init(sid), result(sid, text="done it"))
    with caplog.at_level(logging.WARNING, logger="agent_comms.report_delivery"):
        jtick(jenv, times=2)
    assert child.turns() == ["first"], "fenced: the next turn waits for the end to be durable"
    assert any(e.session_id == sid and e.kind == "turn_ended" for e in runner.host._outbox.current()), "in its source"
    assert runner.fresh and runner.retry_at == float("-inf"), "the listing goes on: a disk is not the hub"
    said = [r.getMessage() for r in caplog.records if r.name == "agent_comms.report_delivery"]
    assert said and all("OSError" in s and "secret" not in s for s in said)
    assert len(said) == len(set(said)), "each said once, over two passes"
    assert any("could not be made durable" in s for s in said)
    monkeypatch.undo()
    jtick(jenv, times=2)
    assert child.turns() == ["first", "second"]
    assert not any(e.session_id == sid and e.kind == "turn_ended" for e in runner.host._outbox.current())
    assert msg(jenv, sid, 1)["state"] == "done" and show(jenv, sid)["turns"] >= 1


def test_the_host_never_writes_from_its_own_inbox_in_the_tick_that_published_the_end(jenv, monkeypatch):
    """(Sol's plan check, item 2: `SessionHost.tick()` can write from its existing inbox, so gating the runner's
    hand-over alone is not enough) A message is already in the host's own inbox while the turn runs. The tick that
    reads the turn's end publishes it and would write that message in the same call: the turn gate sees the end in
    the host's outbox (nothing staged yet) and holds it. The disk fails, so the end stays there and the message is
    never written; the disk comes back and it is."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    [child] = children(jenv)
    child.emit(init(sid))
    jtick(jenv)
    runner = jenv.node.sessions
    runner.host.send(sid, "already here", message_id="2")       # (the host's own inbox, while the turn runs)

    def failing(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj, "_fullsync", failing)
    child.emit(result(sid, text="one"))
    with runner.lock:
        runner.host.tick()                  # (the host alone: the end is published, nothing of the runner ran yet)
    assert child.turns() == ["first"], "held in the very tick that published the end"
    jtick(jenv, times=2)
    assert child.turns() == ["first"]
    monkeypatch.undo()
    jtick(jenv, times=2)
    assert child.turns() == ["first", "already here"]


# ------------------------------------------------------------ crashes at the commit and transport boundaries


def test_killed_after_the_terminal_commit_and_before_the_send_the_restart_sends_it_and_makes_no_lost(jenv):
    """The turn's end is committed to the journal (the pass published it) and the node process dies before any
    send. The next process restores it before `recover()` and before its first listing: the reconciliation sees
    the end as pending and makes no LOST; the end is sent and the turn is done with its reply, once."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    tick(jenv)                                  # (published to the journal; never sent: the node dies here)
    assert msg(jenv, sid, 1)["state"] != "done"
    node = restarted(jenv)
    assert any(x == sid and e.get("kind") == "turn_ended" for x, e in node.sessions.pending), "restored first"
    jtick(jenv, node, times=2)
    m = msg(jenv, sid, 1)
    assert (m["state"], show(jenv, sid)["reply"], show(jenv, sid)["turns"]) == ("done", "done it", 1), m


def test_killed_after_the_hub_committed_and_before_the_local_acknowledgement_the_resend_is_a_replay(jenv):
    """The hub commits the report and the answer is lost on the way back; the node process dies. The next process
    sends the SAME bytes under the same id: the hub answers `replayed` from its receipt, nothing is applied twice
    (one turn, the reply as it was), and the journal clears the report."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    w = wire(jenv, lambda m, path, body: "lose" if body and body.get("events") and any(
        e.get("kind") == "turn_ended" for e in body["events"]) else None)
    jtick(jenv)
    assert msg(jenv, sid, 1)["state"] == "done", "the hub took it"
    first = [raw for path, body, raw in w.posts if body and any(e.get("kind") == "turn_ended"
                                                                for e in body.get("events", []))]
    node = restarted(jenv)
    later(node, 120)        # (the send in flight at the crash was reserved: its wait passes first)
    w2 = wire(jenv, node=node)
    jtick(jenv, node, times=2)
    again = [raw for path, body, raw in w2.posts if body and any(e.get("kind") == "turn_ended"
                                                                 for e in body.get("events", []))]
    assert again and again[0] == first[0], "byte for byte, the same id and seq"
    view = show(jenv, sid)
    assert (view["turns"], view["reply"], msg(jenv, sid, 1)["state"]) == (1, "done it", "done")
    assert node.sessions.delivery.journal.view()["sessions"] == [] or all(
        r["events"] == 0 for r in node.sessions.delivery.journal.view()["sessions"])


def test_an_end_that_never_became_durable_keeps_mains_lost_recovery(jenv, monkeypatch):
    """The disk fails at the commit: the turn's end is not durable and stays in its source; the node process dies.
    The next process has nothing of it, so the reconciliation reports the turn LOST, as on main: never silently
    gone."""
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)

    def failing(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj, "_fullsync", failing)
    tick(jenv)
    monkeypatch.undo()
    node = restarted(jenv)
    jtick(jenv, node, times=2)
    m = msg(jenv, sid, 1)
    assert m["state"] == "failed" and m["detail"].startswith("the node restarted"), m
