"""Delivery D3, Part 0: the follow-ups from Delivery D1's independent review (DESIGN_NOTES_DELIVERY.md, the D1
section's "Part 0 (D3)" notes). A real hub app on its real database in a fresh temporary directory."""
from __future__ import annotations

import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from agent_comms import api, db, hosted
from agent_comms.api import create_app

from test_delivery_d1 import (APPROVAL, END_1, RID, RID2, denv, ok, opened, post, receipts,  # noqa: F401
                              rows, state_rows)

FIXTURE = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures" / "d1_receipt.json").read_text())


class _Later:
    """The hub's report model as a later release might have it: every event gains a field with a default."""

    @staticmethod
    def models():
        from pydantic import Field  # noqa: F401

        class LaterEventIn(api.HostedEventIn):
            priority: int = 0       # a field D1's model did not have, with a default the model fills in

        class LaterReportIn(api.NodeSessionReportIn):
            events: list[LaterEventIn] = []
        return LaterEventIn, LaterReportIn


def later_hub(env, monkeypatch, who="laptop") -> TestClient:
    """The same database served by an app built with the later model (the hub restarted on the new release)."""
    _, later = _Later.models()
    monkeypatch.setattr(api, "NodeSessionReportIn", later)
    app = create_app(env.board)
    return TestClient(app, base_url="http://127.0.0.1:8787", headers={"Authorization": "Bearer " + env.tokens[who]})


def d1_receipt(env, sid) -> None:
    """The receipt D1's code wrote for FIXTURE's request (its digest as recorded), stored for this session."""
    now = env.board.now()
    with db.write_tx(env.board.conn) as c:
        hosted._put(c, hosted._report_key("laptop", sid, FIXTURE["body"]["report_id"]),
                    {"node": "laptop", "session_id": sid, "report_id": FIXTURE["body"]["report_id"],
                     "digest": FIXTURE["digest"], "outcome": "applied", "answer": FIXTURE["answer"] | {"session_id": sid},
                     "at": now}, "laptop", now)


# ------------------------------------------------------------ P2: a replay records the node loop's contact


def test_a_replay_records_contact_so_an_ended_sessions_checkout_stays_held_through_the_shutdown_bound(denv):
    """(P2, Sol's ruling) A node of the spawn protocol (its session loop states a 30 s shutdown bound) commits a report
    with an id; it is then cut off; the human closes the session, which the hub ends at once (its node not connected)
    and whose checkout it frees once the last contact plus the bound has passed. The node, back, sends the report
    again: the node renews its own self-stop clock on the 2xx, so the replay records the loop's contact (only that
    row moves) and the checkout is held again, until that contact plus the bound. The answer carries no session or
    turn evidence."""
    from agent_comms import hosted_tree, nodes
    from test_delivery_d1 import only_contact_moved
    sid = opened(denv)
    body = dict(events=[], state="running", pid=100, seq=21, report_id=RID)
    ok(post(denv, sid, **body))
    assert hosted_tree.node_spawns(denv.board.conn, "laptop"), "the node speaks the spawn protocol"
    bound = 30.0
    ok(denv.laptop.get("/api/nodes/sessions", params={"tree": 2, "bound": bound}))
    earlier = hosted.last_able(denv.board.conn, "laptop")
    denv.clock.advance(nodes.NODE_STALE_SECONDS + 1)        # cut off
    hosted.close_session(denv.board, "human", sid)
    r = hosted._session(denv.board.conn, sid)
    assert r["state"] == "ended" and r.get("ended_by") != "node"
    assert not hosted.holds_slot(denv.board.conn, r, denv.clock.t), "freed: past the earlier contact plus the bound"
    before = rows(denv)
    answer = ok(post(denv, sid, **body))
    assert set(answer) == {"report_id", "outcome", "receipt"} and answer["outcome"] == "replayed"
    assert set(answer["receipt"]) == {"outcome", "committed_at", "ignored"}
    only_contact_moved(before, rows(denv), denv.clock.t)
    heard = hosted.last_able(denv.board.conn, "laptop")
    assert heard == denv.clock.t + hosted.LOOP_CONTACT_EVERY > earlier
    r = hosted._session(denv.board.conn, sid)
    for t in (denv.clock.t, heard + bound - 0.5):
        assert hosted.holds_slot(denv.board.conn, r, t), f"held at {t}: the replay's contact counts"
    assert not hosted.holds_slot(denv.board.conn, r, heard + bound + 0.5), "and bounded by it"


# ------------------------------------------------------------ P4: the quota check


def test_at_capacity_a_replay_is_replayed_and_a_changed_payload_is_409_not_429(denv, monkeypatch):
    """(P4, Sol's item 5) The cheaper quota check comes after the receipt lookup: with the session's quota full, an
    exact repeat is still `replayed` and a changed payload under a known id is still 409; only a new id gets 429."""
    monkeypatch.setattr(hosted, "REPORT_RECEIPTS_MAX", 2)
    sid = opened(denv)
    ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    ok(post(denv, sid, **END_1, seq=13, report_id=RID2))
    assert ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))["outcome"] == "replayed"
    assert post(denv, sid, **APPROVAL, seq=14, report_id=RID).status_code == 409
    assert post(denv, sid, **APPROVAL, seq=15, report_id=str(uuid.UUID(int=9))).status_code == 429


def test_the_quota_counts_live_receipts_only_and_a_report_deletes_a_bounded_batch_of_expired_ones(denv, monkeypatch):
    """(P4) Five receipts expire; with a quota of 3 and a batch of 1, the next report with a new id deletes one
    expired receipt (four expired remain, more than the quota) and is taken: expired receipts never count. Once three
    live ones exist, a new id is refused."""
    sid = opened(denv)
    for i in range(5):
        ok(post(denv, sid, events=[], state="idle", pid=100, seq=30 + i, report_id=str(uuid.UUID(int=100 + i))))
    denv.clock.advance(hosted.REPORT_RECEIPT_SECONDS + 10)
    monkeypatch.setattr(hosted, "REPORT_RECEIPTS_MAX", 3)
    monkeypatch.setattr(hosted, "REPORT_PRUNE_BATCH", 1)
    assert ok(post(denv, sid, events=[], state="idle", pid=100, seq=40,
                   report_id=str(uuid.UUID(int=200))))["outcome"] == "applied"
    assert len(receipts(denv)) == 5 - 1 + 1, "one deleted (the batch), one added"
    ok(post(denv, sid, events=[], state="idle", pid=100, seq=41, report_id=str(uuid.UUID(int=201))))
    ok(post(denv, sid, events=[], state="idle", pid=100, seq=42, report_id=str(uuid.UUID(int=202))))
    assert post(denv, sid, events=[], state="idle", pid=100, seq=43, report_id=str(uuid.UUID(int=203))).status_code == 429


# ------------------------------------------------------------ P1: the digest is of what the node sent


def test_a_malformed_report_without_an_id_gets_the_legacy_validation_answer(denv):
    """(D3 review round 1, finding 4) A body that is not JSON, sent without a report id, is answered by the body's
    validation (422 with its `detail`), as before: the route reads the body's bytes and parses them only for a report
    with an id."""
    sid = opened(denv)
    for content, ctype in (("{not json", "application/json"), ("{not json", "text/plain"), ("[]", "text/plain")):
        r = denv.laptop.post(f"/api/nodes/sessions/{sid}", content=content, headers={"Content-Type": ctype})
        assert r.status_code == 422 and "detail" in r.json(), (content, ctype, r.status_code)


def test_the_frozen_d1_rule_gives_the_digest_d1s_code_stored():
    assert hosted._digest_d1(FIXTURE["body"]) == FIXTURE["digest"]
    assert len(FIXTURE["digest"]) == 64 and ":" not in FIXTURE["digest"], "D1's digests carry no version"


def test_a_d1_receipt_is_replayed_after_the_model_gains_a_default_and_a_changed_payload_is_still_409(denv, monkeypatch):
    """(P1) D1's code committed the report and stored its digest (tests/fixtures/d1_receipt.json, recorded on main
    c994053); the answer was lost; the hub restarts on a release whose report model has one more defaulted field; the
    node sends the same request again. D1's rule applied to the new model's dump would differ (that was the defect);
    the frozen D1 rule matches: `replayed`. A valid changed payload under the id is still 409."""
    sid = opened(denv)
    d1_receipt(denv, sid)
    before = state_rows(denv)
    event_in, _ = _Later.models()
    dumped = {"events": [event_in(**e).model_dump() for e in FIXTURE["body"]["events"]],
              **{k: FIXTURE["body"].get(k) for k in hosted.D1_TOP_FIELDS}}
    assert hosted._report_digest(dumped) != FIXTURE["digest"], "the old rule under the new model: a false 409"
    hub = later_hub(denv, monkeypatch)
    r = hub.post(f"/api/nodes/sessions/{sid}", json=FIXTURE["body"])
    assert r.status_code == 200 and r.json()["outcome"] == "replayed", r.text
    assert {k: v for k, v in state_rows(denv).items() if not k.startswith(hosted.LOOP_PREFIX)} == {
        k: v for k, v in before.items() if not k.startswith(hosted.LOOP_PREFIX)}
    # (D1's own rule hashed the model's dump, where an omitted field and an explicit null are one value: a D1 receipt
    # cannot tell them apart. The v2 rule does: test_key_order_..._an_explicit_value_differs_from_an_omitted_one.)
    for changed in (FIXTURE["body"] | {"seq": 13}, FIXTURE["body"] | {"pid": 101},
                    FIXTURE["body"] | {"events": [dict(FIXTURE["body"]["events"][0], priority=0)]
                                                  + FIXTURE["body"]["events"][1:]}):
        r = hub.post(f"/api/nodes/sessions/{sid}", json=changed)
        assert r.status_code == 409 and r.json()["error"] == "report_conflict", (changed, r.text)


def test_a_new_receipt_is_versioned_and_replayed_under_the_later_model(denv, monkeypatch):
    sid = opened(denv)
    body = APPROVAL | {"seq": 12, "report_id": RID}
    ok(post(denv, sid, **body))
    [row] = receipts(denv).values()
    assert row["value"]["digest"].startswith("v2:")
    hub = later_hub(denv, monkeypatch)
    r = hub.post(f"/api/nodes/sessions/{sid}", json=body)
    assert r.status_code == 200 and r.json()["outcome"] == "replayed", r.text


def test_key_order_and_whitespace_do_not_matter_and_an_explicit_value_differs_from_an_omitted_one(denv):
    """(P1) The digest is of the parsed object, canonicalized: the same request with its keys in another order and
    other whitespace is `replayed`; one that says `"provider_id": null` where the first said nothing is a changed
    payload (409), as is one that sends a field's default explicitly."""
    sid = opened(denv)
    body = {"events": [{"kind": "approval_requested", "denials": ["Bash"]}], "state": "waiting", "pid": 100,
            "seq": 12, "report_id": RID}
    ok(post(denv, sid, **body))
    shuffled = '{ "report_id" : "%s",\n  "seq": 12, "pid":100, "state":"waiting",' \
               ' "events":[ {"denials":["Bash"], "kind":"approval_requested"} ] }' % RID
    r = denv.laptop.post(f"/api/nodes/sessions/{sid}", content=shuffled, headers={"Content-Type": "application/json"})
    assert r.status_code == 200 and r.json()["outcome"] == "replayed", r.text
    for changed in (body | {"provider_id": None},
                    body | {"events": [{"kind": "approval_requested", "denials": ["Bash"], "delivered": True}]}):
        r = post(denv, sid, **changed)
        assert r.status_code == 409, (changed, r.text)


HELD_NULL = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures" / "d1_receipt_held_null.json")
                       .read_text())


def test_a_d1_receipt_for_a_report_with_an_explicit_null_held_is_replayed(denv):
    """(Pre-merge review, the review bot) D1's model took `held` and its code took `"held": null` beside a report id,
    leaving it out of the digest. A receipt D1's code wrote for such a report (tests/fixtures/
    d1_receipt_held_null.json, recorded on c994053) is replayed by the same request; a non-null `held` (which D1
    refused beside an id) never matches it, and the frozen rule gives the digest D1 stored."""
    assert hosted._digest_d1(HELD_NULL["body"]) == HELD_NULL["digest"]
    assert hosted._digest_d1(HELD_NULL["body"] | {"held": {"message": 1}}) is None
    sid = opened(denv)
    rid = HELD_NULL["body"]["report_id"]
    now = denv.board.now()
    with db.write_tx(denv.board.conn) as c:
        hosted._put(c, hosted._report_key("laptop", sid, rid),
                    {"node": "laptop", "session_id": sid, "report_id": rid, "digest": HELD_NULL["digest"],
                     "outcome": "applied", "answer": HELD_NULL["answer"] | {"session_id": sid}, "at": now},
                    "laptop", now)
    r = denv.laptop.post(f"/api/nodes/sessions/{sid}", json=HELD_NULL["body"])
    assert r.status_code == 200 and r.json()["outcome"] == "replayed", r.text


def test_the_d1_rule_never_matches_a_request_d1_could_not_have_taken(denv, monkeypatch):
    """A field D1's model did not know: D1 refused such a request, so a D1 receipt is never for it (409)."""
    sid = opened(denv)
    d1_receipt(denv, sid)
    hub = later_hub(denv, monkeypatch)
    extra = FIXTURE["body"] | {"events": [dict(e, priority=1) for e in FIXTURE["body"]["events"]]}
    r = hub.post(f"/api/nodes/sessions/{sid}", json=extra)
    assert r.status_code == 409, r.text
    assert hosted._digest_d1(extra) is None
