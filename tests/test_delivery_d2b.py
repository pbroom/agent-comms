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
        return httpx.Response(p, json={"error": "refused"}, request=httpx.Request(method, "http://hub" + path))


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
