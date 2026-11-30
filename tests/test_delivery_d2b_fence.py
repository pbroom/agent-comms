"""Delivery D2b, the independent review of 1bc377a, blocker 1: the fence holds only the START of a session's next
turn, and only for an end the host published (a turn it ran here), never a turn being written or the steer into the
turn in flight, and never for an end the runner made itself (a cancelled queued message's, a LOST). A real hub app
and node with child sessions (tests/test_hosted_tree.py's and test_hosted_spawn.py's harness); with the switch on,
each pass is followed by one send pass of the report workers (driven here, no threads)."""
from __future__ import annotations

import pytest

from agent_comms import hosted_spawn as hs

from test_hosted_sessions import msg, send, session_env, show, tick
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
