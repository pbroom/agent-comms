"""Delivery D3: with every parent healthy, result delivery is main's (DESIGN_NOTES_DELIVERY.md, "Delivery D3").
tests/fixtures/results_healthy_main.json was recorded by THIS module's `record` against main's delivery code
(hosted_results.py, hosted_wake.py, hosted_tree.py and hosted_steer.py are byte-identical at 33cc09a, where it was
recorded, and at c994053), and tests/test_delivery_d3.py checks this checkout's run equals it: every listing the node
is given and every `host.*` row (value, writer, time).

The run: two parents on one node, each with a child; results made, delivered as turns in listings, confirmed by the
parent's provider, more results while a parent is busy, then delivered once it is free. Reports carry no report id.
Ids and tokens are made deterministic, the clock is the fake one, the temporary directory a placeholder."""
from __future__ import annotations

import itertools
import json
import secrets
import uuid
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "results_healthy_main.json"


def record(tmp_path: Path) -> dict:
    import conftest, test_hosted_sessions, test_hosted_tree  # noqa: F401,E401 (imported before the counter)
    counter = itertools.count(0xD3_0000)
    real_hex, real_uuid4 = secrets.token_hex, uuid.uuid4
    secrets.token_hex = lambda n=32: format(next(counter), "x").rjust(2 * n, "0")[-2 * n:]
    uuid.uuid4 = lambda: uuid.UUID(int=next(counter))
    try:
        return json.loads(json.dumps(_run(tmp_path)).replace(str(tmp_path), "<tmp>"))
    finally:
        secrets.token_hex, uuid.uuid4 = real_hex, real_uuid4


def _run(tmp_path: Path) -> dict:
    from conftest import PROJECT
    from test_hosted_sessions import P2, session_env
    from test_hosted_tree import TREE, tree_config

    env = session_env(tmp_path, dispatch=TREE, config=tree_config)
    listings = []

    def post(sid, **body):
        env.clock.advance(1.0)
        r = env.laptop.post(f"/api/nodes/sessions/{sid}", json=body)
        assert r.status_code == 200, r.text

    def listing():
        env.clock.advance(1.0)
        r = env.laptop.get("/api/nodes/sessions", params={"tree": 1})
        assert r.status_code == 200, r.text
        listings.append(r.json())

    def parent(project):
        env.clock.advance(1.0)
        r = env.human.post("/api/hosted-sessions", json={"project": project, "message": "first"})
        assert r.status_code == 200, r.text
        sid = r.json()["session"]["session_id"]
        post(sid, events=[{"kind": "delivered", "message": 1}, {"kind": "turn_started", "message": 1},
                          {"kind": "turn_ended", "message": 1, "ok": True, "text": "r", "answered": True}],
             state="idle", pid=100, resume=False, access="workspace", ceiling="workspace", checkout=str(env.work))
        return sid

    def child(pid, text):
        env.clock.advance(1.0)
        r = env.human.post(f"/api/hosted-sessions/{pid}/children", json={"message": "go"})
        assert r.status_code == 200, r.text
        kid = r.json()["session"]["session_id"]
        post(kid, events=[{"kind": "delivered", "message": 1}, {"kind": "turn_started", "message": 1},
                          {"kind": "turn_ended", "message": 1, "ok": True, "text": text, "answered": True}],
             state="idle", pid=200)
        return kid

    a, b = parent(PROJECT), parent(P2)
    child(a, "a1")
    child(b, "b1")
    listing()                                       # one turn for each parent
    post(a, events=[{"kind": "delivered", "message": 2}, {"kind": "turn_started", "message": 2}], state="running")
    child(a, "a2")                                  # while a is busy: waits
    listing()
    post(b, events=[{"kind": "delivered", "message": 2}, {"kind": "turn_started", "message": 2},
                    {"kind": "turn_ended", "message": 2, "ok": True, "text": "noted", "answered": True}],
         state="idle")
    post(a, events=[{"kind": "turn_ended", "message": 2, "ok": True, "text": "noted", "answered": True}],
         state="idle")
    listing()                                       # a, free again, gets a2
    post(a, events=[{"kind": "delivered", "message": 3}, {"kind": "turn_started", "message": 3}], state="running")
    listing()
    rows = {k: {"value": json.loads(v), "updated_by": by, "updated_at": at} for k, v, by, at in env.board.conn.execute(
        "SELECT key, value, updated_by, updated_at FROM board_state WHERE key >= 'host.' AND key < 'host/' "
        "ORDER BY key")}
    return {"listings": listings, "rows": rows}
