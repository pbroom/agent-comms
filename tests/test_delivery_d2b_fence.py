"""Delivery D2b, the independent review of 1bc377a, blocker 1: the fence holds only the START of a session's next
turn, and only for an end the host published (a turn it ran here), never a turn being written or the steer into the
turn in flight, and never for an end the runner made itself (a cancelled queued message's, a LOST). A real hub app
and node with child sessions (tests/test_hosted_tree.py's and test_hosted_spawn.py's harness); with the switch on,
each pass is followed by one send pass of the report workers (driven here, no threads)."""
from __future__ import annotations

import pytest

from agent_comms import hosted_spawn as hs

from test_hosted_sessions import msg, send, session_env, show, tick
from test_delivery_d2b import jenv  # noqa: F401
from test_hosted_spawn import _no_codex_home_of_the_users, bound, grant, spawn  # noqa: F401
from test_hosted_tree import TREE, answer, proc_of, root, tree_config

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


def tree_env(tmp_path, journal: bool):
    """A hub with child sessions on and its node, the report journal on or off."""
    env = session_env(tmp_path, dispatch=TREE,
                      config=lambda e: tree_config(e, sessions={"report_journal": journal}))
    runner = env.node.sessions
    assert (runner.delivery is not None) == journal
    if journal:
        real = runner.pass_once

        def pass_once(*a, **kw):
            ok = real(*a, **kw)
            runner.delivery.send_once()
            return ok
        runner.pass_once = pass_once
    return env


@pytest.mark.parametrize("journal", [False, True], ids=["switch off", "switch on"])
def test_a_turn_written_in_pieces_is_not_withdrawn_by_a_cancel_of_a_task_behind_it(tmp_path, journal):
    """(The reviewer's reproduction) Child K's task 1 is answered. The human sends K a 5,000-byte message (2), the
    parent a task behind it (3); K's pipe takes 1,000 bytes a write, so message 2 is half-written when the parent
    cancels its own queued task (3). The next passes stage message 3's CANCELLED (an end the runner makes: 3 was
    never handed over). Message 2 is written whole, the process runs on, and message 2 is not failed: the same with
    the switch on as off."""
    env = tree_env(tmp_path, journal)
    sid = root(env)
    answer(env, sid)
    grant(env)
    ident = bound(env, sid)
    kid = spawn(env, ident)["child"]["id"]
    tick(env)
    answer(env, kid)
    _, kid_proc = proc_of(env, kid)
    first = len(kid_proc.stdin)
    kid_proc.accept = 1000
    send(env, kid, "x" * 5000)
    hs.send(env.board, env.p["claude"], ident, kid, message="a task behind it")
    tick(env)
    s = env.node.sessions.host.sessions[kid]
    assert s.writing is not None and len(kid_proc.stdin) == first + 1000, "message 2 half-written"
    assert hs.cancel(env.board, env.p["claude"], ident, kid)["cancelled"] == [3]
    tick(env, times=8)
    assert kid_proc.terminated == 0 and s.child is kid_proc, "the process runs on"
    assert len(kid_proc.stdin) > first + 5000 and s.writing is None, "message 2 written whole"
    assert msg(env, kid, 2)["state"] != "failed", msg(env, kid, 2)
    assert msg(env, kid, 3)["state"] != "queued"


def test_a_turn_being_written_is_never_fenced_even_by_an_end_the_host_published(tmp_path, monkeypatch):
    """(Blocker 1: the fence holds only the START) Message 2 is half-written when an end the HOST published for the
    session sits in its outbox, not durable (the disk fails every commit): the rest of message 2 is still written,
    the process runs on. (Such an end is fenced only at the start of the next turn.)"""
    from agent_comms import report_journal as rj
    from agent_comms.session_host import HostEvent
    env = tree_env(tmp_path, True)
    sid = root(env)
    answer(env, sid)
    grant(env)
    ident = bound(env, sid)
    kid = spawn(env, ident)["child"]["id"]
    tick(env)
    answer(env, kid)
    _, kid_proc = proc_of(env, kid)
    first = len(kid_proc.stdin)
    kid_proc.accept = 1000
    send(env, kid, "x" * 5000)
    tick(env)
    host = env.node.sessions.host
    s = host.sessions[kid]
    assert s.writing is not None
    monkeypatch.setattr(rj, "_fullsync", lambda fd: (_ for _ in ()).throw(OSError(5, "I/O error")))
    host._outbox.append(HostEvent(kid, "turn_ended", "1", ok=True, detail="an end not yet durable"))
    tick(env, times=8)
    assert kid_proc.terminated == 0 and s.child is kid_proc, "the process runs on"
    assert len(kid_proc.stdin) > first + 5000 and s.writing is None, "message 2 written whole"


def test_an_end_the_runner_made_never_holds_the_start_of_the_next_turn(tmp_path):
    """Child K is idle after its task. The human sends K message 2 and the parent a task behind it (3), which the
    parent cancels before the node next looks. In one pass message 3's CANCELLED is staged (the runner's own end: 3
    was never handed over) and message 2 is handed over: it starts in that same pass, not held until the CANCELLED is
    durable. (An end the host published still holds it: tests/test_delivery_d2b.py.)"""
    env = tree_env(tmp_path, True)
    sid = root(env)
    answer(env, sid)
    grant(env)
    ident = bound(env, sid)
    kid = spawn(env, ident)["child"]["id"]
    tick(env)
    answer(env, kid)
    _, kid_proc = proc_of(env, kid)
    before = len(kid_proc.stdin)
    send(env, kid, "two")
    hs.send(env.board, env.p["claude"], ident, kid, message="a task behind it")
    assert hs.cancel(env.board, env.p["claude"], ident, kid)["cancelled"] == [3]
    tick(env)                               # (one pass, with its send pass)
    assert len(kid_proc.stdin) > before, "message 2 written in the pass that staged message 3's CANCELLED"
    assert msg(env, kid, 3)["state"] != "queued"


def test_a_report_begun_while_the_features_are_cleared_is_never_stored_stripped(tmp_path):
    """(Independent review of 1bc377a, should 2) The loop's failed call clears what the hub takes just after a
    worker claimed a turn's end (the window, opened inside `journal.claim`). Nothing is stored for it then; once a
    listing says again what the hub takes, the report is built from that and goes with every field the hub names:
    the turn's end carries `answered`, never stripped of it for good."""
    from test_delivery_d2b import turn_ends, wire
    from test_hosted_sessions import start
    env = tree_env(tmp_path, True)
    runner = env.node.sessions
    d = runner.delivery
    sid = start(env)["session_id"]
    tick(env)
    w = wire(env)
    turn_ends(env, sid)
    real = d.journal.claim
    opened = []

    def claim(*a, **kw):
        got = real(*a, **kw)
        if got and not opened:
            opened.append(1)
            runner.hub_features, runner.features_known = set(), False     # (the loop's failed call, now)
        return got
    d.journal.claim = claim
    for _ in range(3):                      # (the end committed; the worker claims it inside the window)
        tick(env)
        if opened:
            break
    assert opened and not [b for _, b, _ in w.posts if b and b.get("events")], "nothing sent in the window"
    assert not [r for r in d.view()["sessions"] if r.get("report")], "nothing stored in the window"
    tick(env, times=2)                      # (a listing restores the features; the report is built from it)
    ends = [e for _, b, _ in w.posts if b for e in b.get("events", []) if e.get("kind") == "turn_ended"]
    assert ends and all("answered" in e for e in ends), ends
    assert msg(env, sid, 1)["state"] == "done"


def test_a_reports_body_is_built_from_the_snapshot_its_checks_were_made_on(tmp_path):
    """(Should 2) The body takes every feature-dependent part from the snapshot it was checked on, never from the
    runner's fields as they are a moment later: built with the hub's features as they were, while the runner's are
    cleared, the end keeps `answered`, `restarted_by` and the status its modes."""
    from agent_comms import report_journal as rj
    env = tree_env(tmp_path, True)
    runner = env.node.sessions
    d = runner.delivery
    features = frozenset({"report_id", "answered", "restart", "steer", "held"})
    runner.hub_features, runner.features_known = set(), False
    runner.status["s1"] = ("idle", None, False, None, ["restart"])
    end = {"kind": "turn_ended", "message": 1, "ok": True, "answered": True, "restarted_by": 2}
    body, _ = d._body(rj.Claim("s1", None, (end,), 1), features)
    assert body["events"][0] == end and body["modes"] == ["restart"]


@pytest.mark.parametrize("refusal", [400, 422])
def test_an_idle_session_whose_report_goes_as_a_rung_sends_one_status_report_and_no_cycle(tmp_path, refusal):
    """(The Codex review bot; independent review nit 4) The hub refuses the session's report as built (400; or 422,
    which first asks the hub again, then is refused again under a newer listing) and takes its next compatibility
    rung under the new id the journal mints. The status that report carried counts as reported: an idle session then
    sends nothing more (no refusal and rung again, and again). Nothing is left behind for the old id."""
    from test_delivery_d2b import later, wire
    env = tree_env(tmp_path, True)
    runner = env.node.sessions
    d = runner.delivery
    sid = root(env)
    answer(env, sid)
    real_modes = runner.host.modes
    runner.host.modes = lambda s: ("restart", "steer", "held") if s == sid else real_modes(s)   # (the Claude pair)
    tick(env, times=2)
    runner.reported.pop(sid, None)          # (its status is due: a status-only report)

    def plan(m, path, body):
        if path.endswith(sid) and body and "held" in (body.get("modes") or []):
            return refusal
        return None
    w = wire(env, plan)
    for _ in range(6):
        later(env.node, 70)
        tick(env)
    mine = [b for p, b, _ in w.posts if p.endswith(sid) and b]
    assert any("held" in (b.get("modes") or []) for b in mine), (
        "the report as built carried the Claude pair", [b.get("modes") for b in mine], sorted(runner.hub_features),
        runner.status.get(sid))
    refused = [b for b in mine if "held" in (b.get("modes") or [])]
    taken = [b for b in mine if "held" not in (b.get("modes") or [])]
    assert (len(refused), len(taken)) == (1 if refusal == 400 else 2, 1), [b.get("modes") for b in mine]
    assert runner.reported.get(sid) == runner.status.get(sid)
    assert not d.status_of and not d.asked, "nothing kept for either id"


def test_the_said_once_memory_is_bounded(tmp_path, monkeypatch):
    """(Nit 4) Past SAID_MAX the oldest entries go (a line may be said again, never kept without bound)."""
    import logging
    from agent_comms import report_delivery
    d = tree_env(tmp_path, True).node.sessions.delivery
    monkeypatch.setattr(report_delivery, "SAID_MAX", 3)
    for i in range(5):
        d._say(f"s{i}", ("x",), logging.DEBUG, "said")
    assert list(d._said) == [(f"s{i}", ("x",)) for i in (2, 3, 4)]


def test_a_cleared_report_ends_what_was_said_of_its_session(tmp_path, monkeypatch):
    """(Nit 4) A session's commit fails once (said once, with its type); then its report is committed, sent and
    cleared: nothing said of that session is kept, so a later failure is said again."""
    from agent_comms import report_journal as rj
    from test_delivery_d2b import turn_ends
    from test_hosted_sessions import start
    env = tree_env(tmp_path, True)
    d = env.node.sessions.delivery
    sid = start(env)["session_id"]
    tick(env)
    real = rj._fullsync
    failing = [True]

    def disk(fd):
        if failing[0]:
            raise OSError(5, "I/O error")
        return real(fd)
    monkeypatch.setattr(rj, "_fullsync", disk)
    turn_ends(env, sid)
    tick(env)
    assert any(k[0] == sid for k in d._said), "the failed commit was said"
    failing[0] = False
    tick(env, times=3)
    assert msg(env, sid, 1)["state"] == "done"
    assert not any(k[0] == sid for k in d._said), "its entries went with its cleared report"


def test_an_event_the_journal_does_not_store_again_leaves_the_mirror(tmp_path):
    """(Nit 5) An event staged a second time under a key the journal holds already (none is reachable today: keys
    carry a per-process epoch; forced here) is not stored twice, and its second copy leaves the runner's queue: the
    mirror holds exactly what the journal holds."""
    env = tree_env(tmp_path, True)
    runner = env.node.sessions
    d = runner.delivery
    sid, ident = "a-repeated-session", ("a-repeated-session", 1, 7)
    end = {"kind": "turn_ended", "message": 1, "ok": True, "delivered": True, "detail": ""}
    for _ in range(2):
        with runner.lock:
            d.add(sid, dict(end), ident)
        d.publish()
    mirror = [e for x, e in runner.pending if x == sid]
    [(_, durable)] = [p for p in d.journal.pending() if p[0] == sid]
    assert mirror == durable == [end]


def test_a_commit_retried_after_its_directory_sync_failed_keeps_its_end_in_the_queue(jenv, monkeypatch):
    """(Sol's review of 0876d81) Turn 1's end is committed: its file renamed into place, its directory sync fails
    (the commit raises; the journal holds the end, its sync owed). The retry pays the sync and stores nothing again
    (False): that False is the journal's copy of THIS event, so it stays in the runner's queue. A reconciliation
    before any send makes no LOST of turn 1; once sent, the turn is done with its reply, once."""
    from agent_comms import report_journal as rj
    from test_delivery_d2b import jtick, sends, turn_ends
    from test_hosted_sessions import start
    runner = jenv.node.sessions
    d = runner.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)
    real = rj._sync_dir
    failing = [True]

    def sync_dir(path):
        if failing[0]:
            failing[0] = False
            raise OSError(5, "I/O error")
        return real(path)
    turn_ends(jenv, sid)
    monkeypatch.setattr(rj, "_sync_dir", sync_dir)
    for _ in range(3):                      # (the failed sync, the retry, and reconciliations: no send)
        tick(jenv)
    assert not failing[0], "the directory sync failed once"
    ends = [e for x, e in runner.pending if x == sid and e.get("kind") == "turn_ended"]
    assert [e.get("message") for e in ends] == [1] and not ends[0]["detail"].startswith("the node restarted"), ends
    [(_, durable)] = [p for p in d.journal.pending() if p[0] == sid]
    assert [e.get("message") for e in durable if e.get("kind") == "turn_ended"] == [1]
    sends(jenv)
    jtick(jenv, times=2)
    v = show(jenv, sid)
    assert (msg(jenv, sid, 1)["state"], v["reply"], v["turns"]) == ("done", "done it", 1)


def test_a_staged_end_the_runner_made_never_refuses_a_steer_into_the_turn_in_flight(tmp_path):
    """(The reviewer's case not reproduced) A Codex child: the human's turn N (message 2) is in flight, proved; the
    human's steer into it is accepted at the hub; in the same pass the parent's cancel of its queued task behind N
    (message 3) is reconciled and its CANCELLED staged. The steer is written into N all the same (the gate the steer
    asks is not the fence), and settles in turn."""
    import test_providers_codex as cx
    from test_codex_steering import (answer_steer, codex_child, end_turn, last_start, post_steer, steer_rec,
                                     steers_of, user_item)
    env = tree_env(tmp_path, True)
    sid, kid, child = codex_child(env)
    end_turn(env, child, "the task's answer")
    env.human.post(f"/api/hosted-sessions/{kid}/messages", json={"message": "the human's"})
    tick(env)
    st = last_start(child)
    child.emit(cx.reply(st["id"], cx.TURN_REPLY), cx.TURN_STARTED, user_item(st["params"]["clientUserMessageId"]))
    tick(env)
    assert show(env, kid)["in_flight"] == 2
    post_steer(env, kid)                    # (accepted while nothing is queued behind N)
    hs.send(env.board, env.p["claude"], bound(env, sid), kid, message="a task behind it")
    assert hs.cancel(env.board, env.p["claude"], bound(env, sid), kid)["cancelled"] == [3]
    tick(env)                               # (one listing: the steer offered, message 3's cancel staged)
    runner = env.node.sessions
    [req] = steers_of(child)
    answer_steer(child, req, {"turnId": cx.TURN})
    child.emit(cx.message("the human's answer"), cx.completed())
    tick(env, times=2)
    assert msg(env, kid, 2)["state"] == "done" and show(env, kid)["reply"] == "the human's answer"
    assert (steer_rec(env, kid, 2)["outcome"], steer_rec(env, kid, 2)["why"]) == ("in_turn", "answered")
    assert runner.delivery is not None
