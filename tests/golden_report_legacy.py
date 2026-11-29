"""Delivery D1: a node report WITHOUT a report id is handled exactly as on main (DESIGN_NOTES_DELIVERY.md, "Delivery
D1: hub receipts", R6). tests/fixtures/report_legacy_main.json was recorded by THIS module's `record` run against main's
code (33cc09a, before D1 touched agent_comms), and tests/test_delivery_d1.py checks that this checkout's run equals it:
every answer (status and body) and every `host.*` row of board_state (value, updated_by, updated_at).

The run: one root session and one child session (child sessions on, so a child's settled turn is a result for its
parent), and a sequence of reports posted straight to the hub as a node sends them, each a clock second apart. It
covers what D1's receipts change when an id IS sent: a status, a repeated `approval_requested` after a later turn end
(main writes its denials again), a report sent again with a new `seq` after it was committed, a stale `seq`, a report
without `seq`, a child's turn end (one result) and its repeat, an end, a report into an ended session, and the refusals
(another node; a malformed report). Session ids are made deterministic (uuid4 from a counter), the clock is the fake one.
"""
from __future__ import annotations

import itertools
import json
import secrets
import uuid
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "report_legacy_main.json"


def _rows(env) -> dict:
    out = {}
    for key, value, by, at in env.board.conn.execute(
            "SELECT key, value, updated_by, updated_at FROM board_state WHERE key >= 'host.' AND key < 'host/' "
            "ORDER BY key"):
        out[key] = {"value": json.loads(value), "updated_by": by, "updated_at": at}
    return out


def record(tmp_path: Path) -> dict:
    # Imported before the ids are made deterministic, so that what their import makes never takes from the counter:
    # the run's ids are the same whatever was imported before it.
    import conftest, test_hosted_sessions, test_hosted_tree  # noqa: F401,E401
    counter = itertools.count(0xD1_0000)
    real_hex, real_uuid4 = secrets.token_hex, uuid.uuid4
    secrets.token_hex = lambda n=32: format(next(counter), "x").rjust(2 * n, "0")[-2 * n:]
    uuid.uuid4 = lambda: uuid.UUID(int=next(counter))
    try:
        # the temporary directory (the checkout a report names) made a placeholder
        return json.loads(json.dumps(_run(tmp_path)).replace(str(tmp_path), "<tmp>"))
    finally:
        secrets.token_hex, uuid.uuid4 = real_hex, real_uuid4


def _run(tmp_path: Path) -> dict:
    from conftest import PROJECT
    from test_hosted_sessions import client, session_env
    from test_hosted_tree import TREE, tree_config

    env = session_env(tmp_path, dispatch=TREE, config=tree_config)
    desktop = client(env, "desktop")
    answers = []

    def post(who, sid, **body):
        env.clock.advance(1.0)
        r = who.post(f"/api/nodes/sessions/{sid}", json=body)
        answers.append({"session": sid, "status": r.status_code, "body": r.json()})

    env.clock.advance(1.0)
    r = env.human.post("/api/hosted-sessions", json={"project": PROJECT, "message": "first"})
    assert r.status_code == 200, r.text
    root = r.json()["session"]["session_id"]
    # The node opened it (what its first report says), with the access a child is placed under.
    post(env.laptop, root, events=[], state="idle", pid=100, resume=False, seq=10, access="workspace",
         ceiling="workspace", checkout=str(env.work), modes=["restart"])
    post(env.laptop, root, events=[{"kind": "delivered", "message": 1}], state="running", pid=100, seq=11)
    post(env.laptop, root, events=[{"kind": "approval_requested", "denials": ["Bash"]}], state="waiting", pid=100,
         seq=12)
    post(env.laptop, root, events=[{"kind": "turn_started", "message": 1},
                                   {"kind": "turn_ended", "message": 1, "ok": True, "text": "r1", "denials": [],
                                    "answered": True}], state="idle", pid=100, seq=13)
    # The approval report again, with a new seq (as node_sessions restamps a report it sends again): main writes its
    # denials again and moves the record's times.
    post(env.laptop, root, events=[{"kind": "approval_requested", "denials": ["Bash"]}], state="waiting", pid=100,
         seq=14)
    post(env.laptop, root, events=[], state="running", pid=999, seq=5)          # stale: its status is not taken
    post(env.laptop, root, events=[], state="idle", pid=100)                   # no seq: taken as it comes
    env.clock.advance(1.0)
    r = env.human.post(f"/api/hosted-sessions/{root}/children", json={"message": "go"})
    assert r.status_code == 200, r.text
    kid = r.json()["session"]["session_id"]
    post(env.laptop, kid, events=[{"kind": "delivered", "message": 1}, {"kind": "turn_started", "message": 1}],
         state="running", pid=200, resume=True, seq=20)
    post(env.laptop, kid, events=[{"kind": "turn_ended", "message": 1, "ok": True, "text": "k1", "answered": True}],
         state="idle", pid=200, seq=21)
    post(env.laptop, kid, events=[{"kind": "turn_ended", "message": 1, "ok": True, "text": "k1", "answered": True}],
         state="idle", pid=200, seq=22)                                        # the same end again: no second result
    post(desktop, kid, events=[], state="idle", pid=1)                          # another node: refused
    post(env.laptop, kid, events=[{"kind": "delivered", "message": 0}])       # malformed: refused
    post(env.laptop, kid, events=[{"kind": "ended", "detail": "done"}], seq=23)
    post(env.laptop, kid, events=[{"kind": "delivered", "message": 1}], state="idle", pid=200, seq=24)  # ended
    return {"answers": answers, "rows": _rows(env)}
