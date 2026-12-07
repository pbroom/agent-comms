"""Delivery D2b with child sessions: a child's turn end reaches its parent as exactly ONE result row, also when its
report was committed at the hub and its answer lost, so that the journal sends the same bytes again (a replay). A
real hub with child sessions on and a real node with `report_journal` on (test_hosted_tree's harness)."""
from __future__ import annotations

import pytest

from agent_comms import hosted_results

from test_delivery_d2b import later, sends, wire
from test_hosted_sessions import session_env, show, tick
from test_hosted_tree import TREE, _reports_follow_the_command_line, answer, child, root, tree_config  # noqa: F401

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


@pytest.fixture
def senv(tmp_path):
    """(Named as test_hosted_tree's, whose autouse fixture finds the node by it.)"""
    return session_env(tmp_path, dispatch=TREE, config=lambda env: tree_config(env, sessions={"report_journal": True}))


def result_rows(env, parent) -> list:
    return [k for (k,) in env.board.conn.execute("SELECT key FROM board_state WHERE key LIKE ?",
                                                 (f"{hosted_results.RESULT_PREFIX}{parent}.%",))]


def test_a_childs_end_committed_at_the_hub_then_replayed_is_one_result_for_its_parent(senv):
    parent = root(senv)
    sends(senv)
    kid = child(senv, parent, "go")["session_id"]
    tick(senv)
    sends(senv)
    lost = [True]

    def plan(m, path, body):
        if path.endswith(kid) and body and any(e.get("kind") == "turn_ended" for e in body.get("events", [])) \
                and lost[0]:
            lost[0] = False
            return "lose"           # (the hub commits the child's end; its answer never comes back)
        return None
    w = wire(senv, plan)
    answer(senv, kid, "the child's answer")
    sends(senv)
    assert len(result_rows(senv, parent)) == 1, "the hub took the end once"
    later(senv.node, 120)
    tick(senv)
    sends(senv)
    ends = [raw for path, body, raw in w.posts if path.endswith(kid) and body
            and any(e.get("kind") == "turn_ended" for e in body.get("events", []))]
    assert len(ends) == 2 and ends[0] == ends[1], "sent again, byte for byte"
    assert len(result_rows(senv, parent)) == 1, "a replay: no second result for the parent"
    assert show(senv, kid)["turns"] == 1
    assert all(r["events"] == 0 for r in senv.node.sessions.delivery.view()["sessions"])
