"""Delivery D2a, Part 0: the follow-ups from Delivery D3's independent review (DESIGN_NOTES_DELIVERY.md, "Delivery
D2a", Part 0). A real hub app on its real database in a fresh temporary directory."""
from __future__ import annotations

import json
import pathlib

from agent_comms import hosted

from test_delivery_d1 import END_1, RID, denv, ok, opened, post, receipts  # noqa: F401

FIXTURE = json.loads((pathlib.Path(__file__).parent / "fixtures" / "d1_receipt.json").read_text())

# A v2 digest computed by main's code (8a677ac) before P1, for a body with non-ASCII text in it: P1 must not move it.
V2_BODY = {"events": [{"kind": "turn_started", "message": 1},
                      {"kind": "turn_ended", "message": 1, "ok": True, "text": "résumé ✓ \U0001f600",
                       "detail": "über", "denials": [], "answered": True}],
           "state": "idle", "pid": 100, "seq": 12, "report_id": RID}
V2_DIGEST = "v2:8d8d91bc32a8f088c0aa8b493256071aac5a39503c88500de6217bd721eee6ff"


def sent(env, sid, body):
    """The body as a node's JSON encoder sends it (ASCII, a lone surrogate as its `\\udXXX` escape: valid JSON)."""
    env.clock.advance(1.0)
    return env.laptop.post(f"/api/nodes/sessions/{sid}", content=json.dumps(body),
                           headers={"Content-Type": "application/json"})


def test_the_historical_digests_are_unchanged():
    """(P1) Every request that worked before P1 has the digest it had: D1's recorded one (frozen rule) and a v2 digest
    main computed for a body with non-ASCII text (valid Unicode encodes to the same bytes under `surrogatepass`)."""
    assert hosted._digest_d1(FIXTURE["body"]) == FIXTURE["digest"]
    assert hosted._digest_v2(V2_BODY) == V2_DIGEST


def test_a_keyed_report_with_a_lone_surrogate_answers_as_an_ordinary_report(denv):
    """(P1, D3's independent review) A report with an id whose event text holds a lone surrogate (valid JSON, taken
    by the model) used to raise UnicodeEncodeError in the digest: a 500 the node retried forever. It is now applied
    like any report, and its exact repeat is `replayed`; a different lone surrogate is a changed payload (409)."""
    sid = opened(denv)
    body = END_1 | {"seq": 12, "report_id": RID}
    body["events"] = [END_1["events"][0], dict(END_1["events"][1], ok=False, detail="bad \ud800 end", text="t\udfff")]
    r = sent(denv, sid, body)
    assert r.status_code == 200 and r.json()["outcome"] == "applied", r.text
    [row] = receipts(denv).values()
    assert row["value"]["digest"].startswith("v2:")
    assert ok(sent(denv, sid, body))["outcome"] == "replayed"
    other = dict(body, events=[body["events"][0], dict(body["events"][1], detail="bad \udbff end")])
    assert sent(denv, sid, other).status_code == 409
