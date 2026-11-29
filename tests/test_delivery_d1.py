"""Delivery D1: the hub's receipts for node reports (DESIGN_NOTES_DELIVERY.md, "Delivery D1: hub receipts").

A report may carry a report id (a UUID the node chose). The hub checks (node, session, id) inside the report's write
transaction, before anything is applied; it commits the receipt (the payload's digest, the outcome and the answer) with
the report's effects; an exact repeat is `replayed` and changes nothing; the same id with a changed payload is a 409
`report_conflict`. Without an id the hub is main's (the golden recording). Every test runs a real hub app on its real
database in a fresh temporary directory; the lost-response pins run it behind a real uvicorn server.
"""
from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
import uuid

import httpx
import pytest

from agent_comms import db, hosted, hosted_results
from agent_comms.api import create_app
from agent_comms.core import Board

from conftest import PROJECT
from test_hosted_sessions import client, session_env
from test_hosted_tree import TREE, tree_config
from test_remote import Served, free_port

RID = "0b6e2f9a-3c1d-4e5f-8a7b-9c0d1e2f3a4b"
RID2 = "1c7f3a0b-4d2e-4f60-9b8c-0d1e2f3a4b5c"


@pytest.fixture
def denv(tmp_path):
    """A hub with child sessions on (a child's settled turn is a result for its parent) and its node `laptop`."""
    return session_env(tmp_path, dispatch=TREE, config=tree_config)


def post(env, sid, who=None, **body):
    env.clock.advance(1.0)
    return (who or env.laptop).post(f"/api/nodes/sessions/{sid}", json=body)


def ok(r) -> dict:
    assert r.status_code == 200, r.text
    return r.json()


def opened(env) -> str:
    """A root session its node has opened (the report a node sends first), with the access a child is placed under."""
    env.clock.advance(1.0)
    sid = ok(env.human.post("/api/hosted-sessions", json={"project": PROJECT, "message": "first"}))["session"][
        "session_id"]
    ok(post(env, sid, events=[], state="idle", pid=100, resume=False, seq=10, access="workspace", ceiling="workspace",
            checkout=str(env.work), modes=["restart"]))
    return sid


def a_child(env) -> tuple[str, str]:
    root = opened(env)
    env.clock.advance(1.0)
    kid = ok(env.human.post(f"/api/hosted-sessions/{root}/children", json={"message": "go"}))["session"]["session_id"]
    ok(post(env, kid, events=[{"kind": "delivered", "message": 1}, {"kind": "turn_started", "message": 1}],
            state="running", pid=200, resume=True, seq=20))
    return root, kid


def rows(env, prefix="host.") -> dict:
    """Every stored row under `prefix`: value, updated_by, updated_at."""
    hi = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    return {k: {"value": json.loads(v), "updated_by": by, "updated_at": at} for k, v, by, at in env.board.conn.execute(
        "SELECT key, value, updated_by, updated_at FROM board_state WHERE key >= ? AND key < ? ORDER BY key",
        (prefix, hi))}


def state_rows(env) -> dict:
    """Every hosted row but the node loop's contact time, which every successful call records, a replay included
    (D3, P2; `only_contact_moved` pins what a replay may change there)."""
    return {k: v for k, v in rows(env).items() if not k.startswith(hosted.LOOP_PREFIX)}


def receipts(env) -> dict:
    return rows(env, hosted.REPORT_PREFIX)


APPROVAL = {"events": [{"kind": "approval_requested", "denials": ["Bash"]}], "state": "waiting", "pid": 100}
END_1 = {"events": [{"kind": "turn_started", "message": 1},
                    {"kind": "turn_ended", "message": 1, "ok": True, "text": "r1", "denials": [], "answered": True}],
         "state": "idle", "pid": 100}


# ------------------------------------------------------------ R6: without a report id, main's


def test_without_a_report_id_every_answer_and_stored_row_is_mains(tmp_path):
    """tests/fixtures/report_legacy_main.json is golden_report_legacy's run recorded against main's code (33cc09a):
    the same reports with no report id give the same answers (status and body) and the same rows (value, writer and
    time) here, byte for byte. No receipt is written."""
    import golden_report_legacy as g
    ours = json.loads(json.dumps(g.record(tmp_path), sort_keys=True))
    main = json.loads(g.FIXTURE.read_text())
    assert ours["answers"] == main["answers"]
    assert ours["rows"] == main["rows"]
    assert not any(k.startswith(hosted.REPORT_PREFIX) for k in ours["rows"])


def test_the_listing_names_report_id_and_that_is_the_one_change_in_the_schema_free_recording(tmp_path):
    """(R6) The capability is advertised through the existing negotiation: the listing's `features`, right after
    `restart`. golden_schema_free's comparison with main takes exactly that out of each of its three listings and
    nothing else (`d1_named`); a node that does not know the name ignores it (node_sessions reads named members only)."""
    import golden_schema_free as g
    g.record(tmp_path, verified=frozenset())
    assert g.D1_NAMED == [("features_report_id", k) for k in ("listing", "seq_listing", "listing_p5")]
    assert hosted.NODE_REPORT_FEATURES == ("answered", "restart", "report_id", "held", "steer")


def test_without_a_report_id_the_route_makes_mains_call_exactly(denv, monkeypatch):
    """The route passes `report_id` only when the node sent one: without it, hosted.report is called with main's
    arguments and nothing else (a wrapper with main's exact signature, as tests of a rolled-back hub install, still
    takes the call)."""
    calls = []
    real = hosted.report

    def mains(board, p, session_id, events=None, state=None, pid=None, resume=None, seq=None, provider_id=None,
              access=None, worktree=None, ceiling=None, checkout=None, modes=None, held=None):
        calls.append(session_id)
        return real(board, p, session_id, events, state, pid, resume, seq, provider_id=provider_id, access=access,
                    worktree=worktree, ceiling=ceiling, checkout=checkout, modes=modes, held=held)

    sid = opened(denv)
    monkeypatch.setattr(hosted, "report", mains)
    ok(post(denv, sid, **APPROVAL, seq=12))
    assert calls == [sid]


def test_the_node_on_this_branch_never_sends_a_report_id(denv):
    """D1 is hub-side only: the node's loop, under a hub that names `report_id`, sends none in any report."""
    bodies = []
    real = denv.node.sessions.client

    class Recording:
        def request(self, method, path, **kw):
            if method == "POST" and path.startswith("/api/nodes/sessions/"):
                bodies.append(kw.get("json"))
            return real.request(method, path, **kw)

    denv.node.sessions.client = Recording()
    sid = ok(denv.human.post("/api/hosted-sessions", json={"project": PROJECT, "message": "first"}))["session"][
        "session_id"]
    denv.node.sessions.pass_once()
    denv.node.sessions.pass_once()
    assert "report_id" in denv.node.sessions.hub_features
    assert bodies and all("report_id" not in b for b in bodies), bodies
    assert hosted._session(denv.board.conn, sid)["state"] != "ended"


def test_no_schema_change_and_no_migration(denv):
    """(R7) The receipts live in board_state, as every hosted record does: no table, no column, no new version (the
    hub-restart pin below opens a database holding receipts with a new Board: it starts as on any other day)."""
    assert db.SCHEMA_VERSION == 14
    assert denv.board.conn.execute("PRAGMA user_version").fetchone()[0] == 14


# ------------------------------------------------------------ R1 to R4: receipts, replays, conflicts


def test_an_exact_repeat_is_replayed_applies_nothing_and_answers_with_no_session_state(denv):
    """(R3, R4) The approval report commits; its answer is lost; the turn's end follows (its denials clear the
    record's); then the approval report comes again, exactly. Main writes its denials again and moves the record's
    times (the golden recording shows it). With its id: `replayed`, the stored rows unchanged (no denials written,
    no time moved), and an answer with nothing of the session in it."""
    sid = opened(denv)
    first = ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    assert first["outcome"] == "applied" and first["report_id"] == RID and first["session_id"] == sid
    assert hosted._session(denv.board.conn, sid)["denials"] == ["Bash"]
    ok(post(denv, sid, **END_1, seq=13, report_id=RID2))
    assert hosted._session(denv.board.conn, sid)["denials"] == []
    before = state_rows(denv)
    again = ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    assert again == {"report_id": RID, "outcome": "replayed",
                     "receipt": {"outcome": "applied", "committed_at": first_commit(denv, sid, RID), "ignored": []}}
    assert state_rows(denv) == before, "a replay writes nothing"
    r = hosted._session(denv.board.conn, sid)
    assert r["denials"] == [] and r["node_reported_at"] == before[f"host.session.{sid}"]["value"]["node_reported_at"]


def first_commit(env, sid, rid) -> float:
    return json.loads(env.board.conn.execute("SELECT value FROM board_state WHERE key = ?",
                                             (hosted._report_key("laptop", sid, rid),)).fetchone()[0])["at"]


def test_the_receipt_holds_the_digest_and_the_answer_given_and_nothing_of_the_messages(denv):
    """(R2) One receipt per (node, session, id): the payload's digest, the outcome, the answer the hub gave and when.
    No message or reply text is stored in it (only its digest)."""
    sid = opened(denv)
    answer = ok(post(denv, sid, **END_1, seq=13, report_id=RID))
    [(key, row)] = receipts(denv).items()
    assert key == hosted._report_key("laptop", sid, RID) and key.startswith(f"{hosted.REPORT_PREFIX}{sid}.")
    v = row["value"]
    assert (v["node"], v["session_id"], v["report_id"], v["outcome"], v["answer"]) == ("laptop", sid, RID, "applied",
                                                                                         answer)
    # (D3, P1) the digest is of the request as sent, without its id: no default the hub's model fills in
    assert v["digest"] == "v2:" + hosted._report_digest(json.loads(json.dumps(END_1 | {"seq": 13})))
    assert "r1" not in json.dumps(v), "no reply text in a receipt"
    assert row["updated_at"] == v["at"] == denv.clock.t


def test_a_changed_payload_under_the_same_id_is_a_409_report_conflict_and_changes_nothing(denv):
    """(R3) The same id with anything changed (a new seq, as main's node restamps a report it sends again; other
    events; another status) is refused with 409 and its own code: never 400 or 422, which a node takes for a report
    the hub cannot read. Nothing is applied and the receipt stays the first one."""
    sid = opened(denv)
    ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    before = state_rows(denv)
    for changed in (APPROVAL | {"seq": 14}, APPROVAL | {"seq": 12, "pid": 101},
                    {**APPROVAL, "seq": 12, "events": [{"kind": "approval_requested", "denials": ["Edit"]}]},
                    END_1 | {"seq": 12}):
        r = post(denv, sid, **changed, report_id=RID)
        assert r.status_code == 409, r.text
        assert r.json()["error"] == "report_conflict" and RID in r.json()["message"]
        assert state_rows(denv) == before


def test_another_node_presenting_a_known_id_learns_nothing_and_changes_nothing(denv):
    """(R1) The node is checked first: another node gets main's 404 for the session, with a known id as with an
    unknown one, and nothing is read for it or written."""
    sid = opened(denv)
    ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    before = state_rows(denv)
    desktop = client(denv, "desktop")
    for rid in (RID, RID2):
        r = post(denv, sid, who=desktop, **APPROVAL, seq=12, report_id=rid)
        assert r.status_code == 404 and r.json()["message"] == f"session {sid} is not hosted on this node"
    assert state_rows(denv) == before


def test_a_node_no_longer_assigned_the_session_gets_no_replay_and_the_new_node_has_its_own_receipts(denv):
    """(R1) The session now on another node (its record names `desktop`): the old node's known id is refused with 404
    and replays nothing; the new node presenting the same id and payload is a new report to it (receipts are per
    node: it never gets the old node's receipt), applied once and replayed after."""
    sid = opened(denv)
    ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    with db.write_tx(denv.board.conn) as c:
        r = hosted._session(c, sid)
        hosted._put(c, hosted.SESSION_PREFIX + sid, r | {"node": "desktop"}, "test", denv.clock.t)
    before = state_rows(denv)
    r = post(denv, sid, **APPROVAL, seq=12, report_id=RID)
    assert r.status_code == 404 and state_rows(denv) == before
    desktop = client(denv, "desktop")
    assert ok(post(denv, sid, who=desktop, **APPROVAL, seq=15, report_id=RID))["outcome"] == "applied"
    assert ok(post(denv, sid, who=desktop, **APPROVAL, seq=15, report_id=RID))["outcome"] == "replayed"
    assert {v["value"]["node"] for v in receipts(denv).values()} == {"laptop", "desktop"}


def test_a_status_not_newer_than_the_last_applied_is_stale_and_its_replay_says_so(denv):
    """(R4) stale: committed, but its status not taken (a higher seq applied already); its events are applied as
    always. Its replay says `replayed` with the receipt's outcome, `stale`."""
    sid = opened(denv)
    ok(post(denv, sid, events=[{"kind": "delivered", "message": 1}], state="running", pid=100, seq=50))
    late = ok(post(denv, sid, events=[], state="idle", pid=999, seq=40, report_id=RID))
    assert (late["outcome"], late["state"]) == ("stale", "running")
    r = hosted._session(denv.board.conn, sid)
    assert (r["pid"], r["status_seq"]) == (100, 50)
    assert ok(post(denv, sid, events=[], state="idle", pid=999, seq=40, report_id=RID))["receipt"]["outcome"] == "stale"
    newer = ok(post(denv, sid, events=[], state="idle", pid=100, seq=60, report_id=RID2))
    assert (newer["outcome"], newer["state"]) == ("applied", "idle")


def test_a_report_into_an_ended_session_is_stale_and_one_whose_events_end_it_is_applied(denv):
    root, kid = a_child(denv)
    end = ok(post(denv, kid, events=[{"kind": "ended", "detail": "done"}], seq=23, report_id=RID))
    assert (end["outcome"], end["state"]) == ("applied", "ended")
    late = ok(post(denv, kid, events=[{"kind": "delivered", "message": 1}], state="idle", seq=24, report_id=RID2))
    assert (late["outcome"], late["state"]) == ("stale", "ended")
    assert ok(post(denv, kid, events=[{"kind": "delivered", "message": 1}], state="idle", seq=24,
                   report_id=RID2))["outcome"] == "replayed"


def test_exactly_one_child_result_after_a_replay(denv):
    """A child's turn end with an id: one result for its parent; the exact repeat: still one, nothing rewritten."""
    root, kid = a_child(denv)
    body = {"events": [{"kind": "turn_ended", "message": 1, "ok": True, "text": "k1", "answered": True}],
            "state": "idle", "pid": 200, "seq": 21, "report_id": RID}
    assert ok(post(denv, kid, **body))["outcome"] == "applied"
    results = rows(denv, hosted_results.RESULT_PREFIX)
    assert len(results) == 1
    before = state_rows(denv)
    for _ in range(3):
        assert ok(post(denv, kid, **body))["outcome"] == "replayed"
    assert rows(denv, hosted_results.RESULT_PREFIX) == results and state_rows(denv) == before


def test_a_childs_turn_end_after_the_hub_failed_it_as_node_lost_is_said_ignored_and_never_reopens_it(denv):
    """(Review round 1, finding 3) The node goes silent with the child's turn in flight; the hub fails the turn as
    node_lost (its result for the parent says so). The node's late turn end (newer seq, an id) is `applied` (its
    status is taken), and the answer and receipt say the turn end was ignored as settled: the message stays failed,
    no second result, the reply is not taken. A replay says the same."""
    from agent_comms import nodes
    root, kid = a_child(denv)
    denv.clock.advance(nodes.NODE_LOST_SECONDS + 1)
    ok(denv.human.get(f"/api/hosted-sessions/{kid}"))           # a read settles it
    m = hosted._get(denv.board.conn, hosted._msg_key(kid, 1))
    assert m["state"] == "failed" and m["detail"].startswith("node_lost")
    results = rows(denv, hosted_results.RESULT_PREFIX)
    assert len(results) == 1
    body = dict(events=[{"kind": "turn_ended", "message": 1, "ok": True, "text": "late reply", "answered": True}],
                state="idle", pid=200, seq=30, report_id=RID)
    a = ok(post(denv, kid, **body))
    ignored = [{"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}]
    assert (a["outcome"], a["ignored"]) == ("applied", ignored)
    assert hosted._get(denv.board.conn, hosted._msg_key(kid, 1)) == m, "the turn is not reopened"
    assert rows(denv, hosted_results.RESULT_PREFIX) == results
    assert "late reply" not in json.dumps(rows(denv))
    assert receipts(denv)[hosted._report_key("laptop", kid, RID)]["value"]["answer"]["ignored"] == ignored
    assert ok(post(denv, kid, **body))["receipt"]["ignored"] == ignored


def test_in_a_mixed_report_only_the_turn_ends_that_settle_nothing_are_said_ignored(denv):
    """(Finding 3, mixed batches) An already settled end, an unknown message's end, then a real turn: only the first
    two are listed, by their place in the report. After an `ended` in a report, a turn end that follows it is listed
    as `ended` (it is not applied at all); in an ended session, every turn end is."""
    sid = opened(denv)
    ok(post(denv, sid, **END_1, seq=13, report_id=RID))
    ok(denv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "second"}))
    a = ok(post(denv, sid, events=[{"kind": "turn_ended", "message": 1, "ok": False, "detail": "late"},
                                   {"kind": "turn_ended", "message": 99, "ok": True},
                                   {"kind": "delivered", "message": 2}, {"kind": "turn_started", "message": 2},
                                   {"kind": "turn_ended", "message": 2, "ok": True, "text": "r2"}],
                state="idle", pid=100, seq=14, report_id=RID2))
    assert a["ignored"] == [{"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"},
                            {"index": 1, "kind": "turn_ended", "message": 99, "why": "unknown"}]
    assert hosted._get(denv.board.conn, hosted._msg_key(sid, 2))["state"] == "done"
    assert hosted._get(denv.board.conn, hosted._msg_key(sid, 1))["state"] == "done"
    ok(denv.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "third"}))
    b = ok(post(denv, sid, events=[{"kind": "delivered", "message": 3}, {"kind": "ended", "detail": "crashed"},
                                   {"kind": "turn_ended", "message": 3, "ok": True}], seq=15,
                report_id=str(uuid.UUID(int=3))))
    assert (b["outcome"], b["ignored"]) == ("applied", [{"index": 2, "kind": "turn_ended", "message": 3,
                                                         "why": "ended"}])
    c = ok(post(denv, sid, events=[{"kind": "turn_ended", "message": 3, "ok": True}], seq=16,
                report_id=str(uuid.UUID(int=4))))
    assert (c["outcome"], c["ignored"]) == ("stale", [{"index": 0, "kind": "turn_ended", "message": 3,
                                                       "why": "ended"}])
    plain = ok(post(denv, opened(denv), **APPROVAL, seq=12, report_id=str(uuid.UUID(int=5))))
    assert plain["ignored"] == []


def test_the_report_id_is_checked_in_the_write_transaction_before_any_event_is_applied(denv, monkeypatch):
    """(R1) The receipt is read under the write lock (the connection is inside BEGIN IMMEDIATE), after the session's
    node is checked and before the first event is applied."""
    sid = opened(denv)
    order = []
    real_get, real_apply = hosted._get, hosted._apply

    def get(c, key):
        if key.startswith(hosted.REPORT_PREFIX):
            order.append(("receipt", c.in_transaction))
        elif key.startswith(hosted.SESSION_PREFIX):
            order.append(("session", c.in_transaction))
        return real_get(c, key)

    monkeypatch.setattr(hosted, "_get", get)
    monkeypatch.setattr(hosted, "_apply", lambda *a, **kw: (order.append(("apply", True)), real_apply(*a, **kw))[1])
    ok(post(denv, sid, **END_1, seq=13, report_id=RID))
    firsts = [x for x in order if x[0] in ("session", "receipt", "apply")]
    assert firsts[:3] == [("session", True), ("receipt", True), ("apply", True)], order


def test_two_hub_threads_taking_the_same_report_at_once_apply_it_once(denv, monkeypatch):
    """(R1) Two requests with the same id, each on its own connection: the first holds the write lock while it
    applies; the second, started meanwhile, finds the receipt once it gets the lock: one `applied`, one `replayed`,
    one result."""
    root, kid = a_child(denv)
    body = dict(events=[{"kind": "turn_ended", "message": 1, "ok": True, "text": "k1", "answered": True}],
                state="idle", pid=200, seq=21, report_id=RID)
    inside, go = threading.Event(), threading.Event()
    real_apply = hosted._apply

    def held(*a, **kw):
        if threading.current_thread().name == "first":
            inside.set()
            go.wait(5)
        return real_apply(*a, **kw)

    monkeypatch.setattr(hosted, "_apply", held)
    out = {}

    def call(name):
        out[name] = hosted.report(denv.board, denv.p["laptop"], kid, **body)

    first = threading.Thread(target=call, args=("first",), name="first")
    second = threading.Thread(target=call, args=("second",), name="second")
    first.start()
    assert inside.wait(5)
    second.start()
    time.sleep(0.5)         # the second is waiting for the write lock (or, were the check outside it, past it)
    go.set()
    first.join(10)
    second.join(10)
    assert (out["first"]["outcome"], out["second"]["outcome"]) == ("applied", "replayed")
    assert len(rows(denv, hosted_results.RESULT_PREFIX)) == 1


def test_a_report_whose_transaction_fails_commits_no_receipt_and_its_repeat_is_applied(denv, monkeypatch):
    """No false acknowledgement: when applying raises, nothing commits, the receipt neither; the same request
    again is taken as new (applied), not replayed."""
    root, kid = a_child(denv)
    body = dict(events=[{"kind": "turn_ended", "message": 1, "ok": True, "text": "k1", "answered": True}],
                state="idle", pid=200, seq=21, report_id=RID)
    before = state_rows(denv)

    def broken(*a, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(hosted_results, "turn", broken)
    with pytest.raises(RuntimeError):
        hosted.report(denv.board, denv.p["laptop"], kid, **body)
    assert state_rows(denv) == before and receipts(denv) == {}
    monkeypatch.undo()
    assert ok(post(denv, kid, **body))["outcome"] == "applied"
    assert len(rows(denv, hosted_results.RESULT_PREFIX)) == 1


def test_a_receipt_that_cannot_be_written_takes_the_reports_effects_back_with_it(denv, monkeypatch):
    """(R2) The receipt and the effects are one transaction: when writing the receipt fails, nothing of the report is
    committed (no result, no settled message, no status), and the same request later is applied once."""
    root, kid = a_child(denv)
    body = dict(events=[{"kind": "turn_ended", "message": 1, "ok": True, "text": "k1", "answered": True}],
                state="idle", pid=200, seq=21, report_id=RID)
    before = state_rows(denv)

    def broken(*a, **kw):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(hosted, "_commit_receipt", broken)
    with pytest.raises(sqlite3.OperationalError):
        hosted.report(denv.board, denv.p["laptop"], kid, **body)
    assert state_rows(denv) == before
    monkeypatch.undo()
    assert ok(post(denv, kid, **body))["outcome"] == "applied"
    assert len(rows(denv, hosted_results.RESULT_PREFIX)) == 1


@pytest.mark.parametrize("bad",["not-a-uuid", RID.upper(), RID.replace("-", ""), "{" + RID + "}", 7])
def test_a_report_id_must_be_a_canonical_uuid(denv, bad):
    sid = opened(denv)
    before = state_rows(denv)
    r = post(denv, sid, **APPROVAL, seq=12, report_id=bad)
    assert r.status_code in (400, 422) and state_rows(denv) == before


def test_a_checkpoint_carries_no_report_id(denv):
    sid = opened(denv)
    r = post(denv, sid, held={"message": 1}, report_id=RID)
    assert r.status_code == 400 and "carries no report_id" in r.json()["message"]


# ------------------------------------------------------------ R5: retention and bounds


def test_receipts_older_than_the_retention_go_at_the_sessions_next_report_and_a_repeat_after_is_taken_anew(denv):
    """(R5) A receipt is kept REPORT_RECEIPT_SECONDS (48 hours: the node retries for 24 hours). At the session's
    next report with an id, older ones are deleted. A repeat after that is a new report to the hub: applied again as
    main would apply it (here a stale status: the record keeps the newer one)."""
    sid = opened(denv)
    ok(post(denv, sid, events=[], state="idle", pid=100, seq=30, report_id=RID))
    denv.clock.advance(hosted.REPORT_RECEIPT_SECONDS - 10)
    ok(post(denv, sid, events=[], state="idle", pid=100, seq=31, report_id=RID2))
    assert len(receipts(denv)) == 2, "within the retention: kept"
    denv.clock.advance(20)
    ok(post(denv, sid, events=[], state="idle", pid=100, seq=32, report_id=str(uuid.UUID(int=3))))
    assert hosted._report_key("laptop", sid, RID) not in receipts(denv) and len(receipts(denv)) == 2
    again = ok(post(denv, sid, events=[], state="idle", pid=100, seq=30, report_id=RID))
    assert again["outcome"] == "stale", "after pruning the id is unknown: taken anew"


def test_a_full_quota_refuses_a_new_id_before_its_effects_and_every_accepted_id_stays_replayable(denv, monkeypatch):
    """(Review round 1, finding 2) With the session's quota full of live receipts, a report with a new id is refused
    (429 `report_receipts_full`) and nothing of it is applied; no receipt is evicted, so the approval report sent
    again later (its id, its older seq) is still replayed and its denials are not written again. Once the oldest
    receipts expire, a new id is taken."""
    monkeypatch.setattr(hosted, "REPORT_RECEIPTS_MAX", 2)
    sid = opened(denv)
    ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    ok(post(denv, sid, **END_1, seq=13, report_id=RID2))
    before = state_rows(denv)
    third = str(uuid.UUID(int=3))
    r = post(denv, sid, events=[{"kind": "approval_requested", "denials": ["Edit"]}], state="waiting", pid=100,
             seq=14, report_id=third)
    assert r.status_code == 429 and r.json()["error"] == "report_receipts_full", r.text
    assert state_rows(denv) == before, "refused before anything of it was applied"
    assert ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))["outcome"] == "replayed"
    assert hosted._session(denv.board.conn, sid)["denials"] == [] and state_rows(denv) == before
    denv.clock.advance(hosted.REPORT_RECEIPT_SECONDS + 10)
    assert ok(post(denv, sid, events=[], state="idle", pid=100, seq=15, report_id=third))["outcome"] == "applied"
    assert set(receipts(denv)) == {hosted._report_key("laptop", sid, third)}


def test_starting_a_session_prunes_old_receipts_of_every_session_and_those_of_a_pruned_session(denv):
    """(R5) The periodic pass (hosted._prune, at every start): every receipt past the retention, whatever its session,
    and the receipts of an ended session whose record is pruned. A repeat after the session's record is gone: 404."""
    root, kid = a_child(denv)
    ok(post(denv, root, events=[], state="idle", pid=100, seq=11, report_id=RID))
    ok(post(denv, kid, events=[{"kind": "ended", "detail": "done"}], seq=23, report_id=RID2))
    assert len(receipts(denv)) == 2
    denv.clock.advance(hosted.KEEP_ENDED_SECONDS + 10)
    with db.write_tx(denv.board.conn) as c:
        hosted._prune(c, denv.board.now())
    assert receipts(denv) == {}
    assert hosted._get(denv.board.conn, hosted.SESSION_PREFIX + kid) is None
    r = post(denv, kid, events=[{"kind": "ended", "detail": "done"}], seq=23, report_id=RID2)
    assert r.status_code == 404


def test_an_ended_session_due_for_pruning_is_kept_while_a_fresh_receipt_of_it_is_replayable(denv):
    """(Review round 1, finding 2) A child ended long ago (its record due for pruning); shortly before the periodic
    pass, its node reports into it with an id (stale: the record is not touched). The pass keeps the session and the
    receipt, and the repeat is replayed. Once the receipt expires, the next pass prunes both."""
    root, kid = a_child(denv)
    ok(post(denv, kid, events=[{"kind": "ended", "detail": "done"}], seq=23))
    denv.clock.advance(hosted.KEEP_ENDED_SECONDS + 10)
    late = dict(events=[{"kind": "worktree_removed"}], seq=24, report_id=RID)
    record = rows(denv)[hosted.SESSION_PREFIX + kid]
    assert ok(post(denv, kid, **late))["outcome"] == "stale"
    assert rows(denv)[hosted.SESSION_PREFIX + kid] == record, "the record itself was not touched"
    denv.clock.advance(60)
    with db.write_tx(denv.board.conn) as c:
        hosted._prune(c, denv.board.now())
    assert hosted._get(denv.board.conn, hosted.SESSION_PREFIX + kid) is not None
    assert hosted._report_key("laptop", kid, RID) in receipts(denv)
    before = state_rows(denv)
    assert ok(post(denv, kid, **late))["outcome"] == "replayed" and state_rows(denv) == before
    denv.clock.advance(hosted.REPORT_RECEIPT_SECONDS)
    with db.write_tx(denv.board.conn) as c:
        hosted._prune(c, denv.board.now())
    assert hosted._get(denv.board.conn, hosted.SESSION_PREFIX + kid) is None and receipts(denv) == {}


# ------------------------------------------------------------ the lost response and the crash, on a real server


def _raw_post(port, path, token, body: dict) -> None:
    """Send the request and hang up without reading a byte of the answer: the response is lost."""
    data = json.dumps(body).encode()
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\n"
              f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
              + data)
    s.close()


def _until(cond, seconds=10.0):
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    assert cond()


def _read_rows(path, prefix="host.") -> dict:
    hi = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    c = sqlite3.connect(path)
    try:
        return {k: (json.loads(v), by, at) for k, v, by, at in c.execute(
            "SELECT key, value, updated_by, updated_at FROM board_state WHERE key >= ? AND key < ?", (prefix, hi))}
    finally:
        c.close()


def test_a_committed_report_whose_answer_is_lost_is_replayed_after_a_hub_restart(denv):
    """The hub (a real uvicorn server on the real database file) commits a child's turn end and its answer is lost
    (the node hung up); the hub then restarts (a new process's Board on the same file); the same request arrives
    again: `replayed`, nothing written again, one result. Then a changed payload under the id: 409."""
    root, kid = a_child(denv)
    body = {"events": [{"kind": "turn_ended", "message": 1, "ok": True, "text": "k1", "answered": True}],
            "state": "idle", "pid": 200, "seq": 21, "report_id": RID}
    path, token = f"/api/nodes/sessions/{kid}", denv.tokens["laptop"]
    port = free_port()
    server = Served(lambda: create_app(denv.board), port).start()
    try:
        _raw_post(port, path, token, body)
        _until(lambda: _read_rows(denv.settings.db_path, hosted.REPORT_PREFIX))
    finally:
        server.stop()
    committed = _read_rows(denv.settings.db_path)      # every row, the node loop's contact included
    assert len([k for k in committed if k.startswith(hosted_results.RESULT_PREFIX)]) == 1
    assert hosted._session(denv.board.conn, kid)["state"] == "idle"
    restarted = Board(denv.settings, clock=denv.clock)
    port = free_port()
    server = Served(lambda: create_app(restarted), port).start()
    try:
        hub = httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"Authorization": "Bearer " + token})
        denv.clock.advance(60.0)
        again = hub.post(path, json=body)
        assert again.status_code == 200 and again.json()["outcome"] == "replayed", again.text
        assert again.json()["receipt"]["outcome"] == "applied"
        changed = hub.post(path, json=body | {"seq": 22})
        assert changed.status_code == 409 and changed.json()["error"] == "report_conflict"
    finally:
        server.stop()
    only_contact_moved(committed, _read_rows(denv.settings.db_path), denv.clock.t)


def test_a_lost_answer_then_the_same_report_on_the_running_hub(denv):
    """The same without a restart: the repeat over a fresh connection to the running server is replayed."""
    sid = opened(denv)
    body = APPROVAL | {"seq": 12, "report_id": RID}
    path, token = f"/api/nodes/sessions/{sid}", denv.tokens["laptop"]
    port = free_port()
    server = Served(lambda: create_app(denv.board), port).start()
    try:
        _raw_post(port, path, token, body)
        _until(lambda: _read_rows(denv.settings.db_path, hosted.REPORT_PREFIX))
        before = _read_rows(denv.settings.db_path)
        denv.clock.advance(60.0)            # past the contact interval: a replay records the contact only (D3, P2)
        again = httpx.post(f"http://127.0.0.1:{port}{path}", json=body, headers={"Authorization": "Bearer " + token})
        assert again.json()["outcome"] == "replayed", again.text
    finally:
        server.stop()
    only_contact_moved(before, _read_rows(denv.settings.db_path), denv.clock.t)


def only_contact_moved(before: dict, after: dict, at: float) -> None:
    """(D3, P2) Every row as it was but the node loop's, whose only change is its contact time, now `at`."""
    loop = hosted.LOOP_PREFIX + "laptop"
    assert {k for k in set(before) | set(after) if before.get(k) != after.get(k)} == {loop}
    b, a = before[loop], after[loop]
    b, a = (b["value"], a["value"]) if "value" in b else (b[0], a[0])
    assert {k for k in set(a) | set(b) if a.get(k) != b.get(k)} == {"contact"} and a["contact"] == at


def test_a_replay_moves_only_the_node_loops_contact(denv):
    """(D3, P2, superseding D1's round 1) Past the contact interval, a replayed call records the session loop's
    contact as any successful call does (throttled); every other row stays as it was."""
    sid = opened(denv)
    ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    before = rows(denv)
    denv.clock.advance(hosted.LOOP_CONTACT_EVERY + 1)
    assert ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))["outcome"] == "replayed"
    only_contact_moved(before, rows(denv), denv.clock.t)


def test_a_newly_applied_report_with_an_id_still_records_the_contact(denv):
    """An accepted report with an id records the session loop's contact as main's does."""
    sid = opened(denv)
    ok(post(denv, sid, **APPROVAL, seq=12, report_id=RID))
    denv.clock.advance(hosted.LOOP_CONTACT_EVERY + 1)
    ok(post(denv, sid, **END_1, seq=13, report_id=RID2))
    assert rows(denv)[hosted.LOOP_PREFIX + "laptop"]["value"]["contact"] == denv.clock.t
