"""Ownership C3-2c-b-3: the HUB side of the hub owning a supervised run's attempt (dark). DESIGN_NOTES "Ownership
C3-2c-b-3". The fake hub's contract (tests/test_supervised_runs.py `Hub`) replayed against the real `nodes.report`,
`nodes.assignments`, `nodes.request_stop` and `nodes.hello`, through the real API where validation matters. A
supervised record is written here as the dispatcher's seam writes it (`supervised: true` and the minted attempt)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent_comms import nodes, run_attempts
from agent_comms.api import create_app
from agent_comms.config import create_agent
from agent_comms.core import Conflict, Invalid, NotFound

from conftest import PROJECT, make_env
from test_dispatch import allow, human_post, new_dispatcher, runs
from test_nodes import nenv  # noqa: F401

A = "a" * 32
B = "b" * 32


@pytest.fixture
def hub(tmp_path):
    env = make_env(tmp_path)
    for name in ("laptop", "other"):
        token = create_agent(env.settings.agents_path, name, "node")
        env.p[name] = env.board.authenticate(token)
        env.tokens[name] = token
    env.http = TestClient(create_app(env.board), base_url="http://127.0.0.1:8787",
                          headers={"Authorization": "Bearer " + env.tokens["laptop"]})
    return env


def make_ready(env, node: str = "laptop") -> None:
    """(C3-2c-c part 2) What a node whose `[dispatch.runs] supervisor` is on, and ready, says in its hello: its stored
    run-attempt capability, ready, as of now (kept beside what its last hello said, or a hello of its own)."""
    from agent_comms import db
    now = env.board.now()
    info = nodes._get(env.board.conn, nodes.NODE_PREFIX + node)
    if not isinstance(info, dict):
        nodes.hello(env.board, env.p[node], [], [], 1, run_attempts={"version": nodes.RUN_ATTEMPTS_VERSION,
                                                                     "ready": True})
        return
    with db.write_tx(env.board.conn) as c:
        nodes._put(c, nodes.NODE_PREFIX + node, info | {"last_seen": now, "run_attempts": {
            "version": nodes.RUN_ATTEMPTS_VERSION, "ready": True, "at": now}}, node, now)


def assign(env, rid: str, attempt: str | None = A, **over) -> None:
    run = {"run_id": rid, "agent": "grok", "runtime": None, "thread_id": 1, "project": PROJECT, "prompt": "p",
           "timeout_seconds": 60, "kill_grace_seconds": 1, "headless_browser": None} | over
    if attempt is not None:
        run |= {"supervised": True, "attempt": attempt}
        make_ready(env)     # (C3-2c-c part 2: a marked assignment is published only to a ready node)
    nodes.assign(env.board, "laptop", run)


def listed(env, node: str = "laptop") -> list[dict]:
    # (C3-2c-c part 2) as a node with run supervision fetches: stating the protocol (else no marked run is listed)
    return nodes.assignments(env.board, env.p[node], protocol=nodes.RUN_ATTEMPTS_VERSION)["runs"]


def post(env, rid: str, body: dict):
    return env.http.post(f"/api/nodes/runs/{rid}", json=body)


# ---------------------------------------------------------------- (a) the wire contract


def test_c3_2c_b_3_only_a_marked_run_is_listed_supervised_and_an_ordinary_entry_is_mains(hub):
    """The listing carries `supervised: {"attempt": ...}` only for a marked run (its attempt as kept, a malformed one
    too: the node fails closed on it); an ordinary run's entry has main's keys exactly."""
    assign(hub, "r0", attempt=None)
    assign(hub, "r1")
    assign(hub, "r2", attempt="NOT-AN-ATTEMPT")
    by = {r["run_id"]: r for r in listed(hub)}
    assert set(by["r0"]) == {"run_id", "agent", "runtime", "thread_id", "project", "prompt", "timeout_seconds",
                             "kill_grace_seconds", "headless_browser", "state", "stop"}
    assert by["r1"]["supervised"] == {"attempt": A} and by["r2"]["supervised"] == {"attempt": "NOT-AN-ATTEMPT"}
    assert set(by["r1"]) - set(by["r0"]) == {"supervised"}


def test_c3_2c_b_3_a_running_report_names_its_attempt_and_its_answer_is_the_record_with_its_stop(hub):
    """`running` with the exact attempt moves the run to running; the answer is the record (`apply`'s), its flat
    `attempt` and the stop intent kept on it, so a stop committed after the node's GO read reaches the node here."""
    assign(hub, "r1")
    nodes.request_stop(hub.board, "r1", "terminate", attempt=A)
    got = post(hub, "r1", {"state": "running", "pid": None, "attempt": A})
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["state"] == "running" and body["attempt"] == A and body["stop"] == "terminate"


def test_c3_2c_b_3_a_stop_of_a_marked_assigned_run_is_intent_never_stopped_before_start(hub):
    """(B2) A stop of a marked run still `assigned` keeps it assigned with the stop as intent (listed with it): never
    "stopped before start" on the hub; an ordinary assigned run still ends there, as main."""
    assign(hub, "r1")
    assign(hub, "r0", attempt=None)
    nodes.request_stop(hub.board, "r1", "terminate", attempt=A)
    nodes.request_stop(hub.board, "r0", "terminate")
    r1, r0 = nodes.run(hub.board, "r1"), nodes.run(hub.board, "r0")
    assert (r1["state"], r1["stop"], r1["error"]) == ("assigned", "terminate", None)
    assert (r0["state"], r0["error"]) == ("ended", "stopped before start")
    assert [(r["run_id"], r["stop"]) for r in listed(hub)] == [("r1", "terminate")]
    nodes.request_stop(hub.board, "r1", "terminate", attempt=B)     # (bound to another attempt: nothing)
    nodes.request_stop(hub.board, "r1", "kill", attempt=B)
    assert nodes.run(hub.board, "r1")["stop"] == "terminate"


@pytest.mark.parametrize("case", ["attempt-on-ordinary", "attempt-on-unmarked-with-a-stray-attempt",
                                  "none-on-marked", "another-on-marked"])
def test_c3_2c_b_3_a_stop_whose_identity_does_not_match_changes_nothing(hub, case):
    """(Sol's review of ee36dc1, finding 4) Checked both ways inside the transaction: a stop naming an attempt
    changes no ordinary run (an assigned one is NOT "stopped before start"), even one whose record carries a stray
    `attempt` field without the marker (the marker, not the field, decides ownership); a marked run takes no stop
    that names no attempt or another; and the record carried with it (`also`) is not written either."""
    if case == "attempt-on-unmarked-with-a-stray-attempt":
        nodes.assign(hub.board, "laptop", {"run_id": "r1", "agent": "grok", "project": PROJECT, "prompt": "p",
                                           "supervised": False, "attempt": A})
    else:
        assign(hub, "r1", attempt=None if case == "attempt-on-ordinary" else A)
    before = nodes.run(hub.board, "r1")
    attempt = {"attempt-on-ordinary": A, "attempt-on-unmarked-with-a-stray-attempt": A, "none-on-marked": None,
               "another-on-marked": B}[case]
    nodes.request_stop(hub.board, "r1", "terminate", attempt=attempt, also=("dispatch.run.r1", {"x": 1}))
    assert nodes.run(hub.board, "r1") == before
    assert nodes._get(hub.board.conn, "dispatch.run.r1") is None


def test_c3_2c_b_3_a_release_is_answered_with_the_committed_disposition_and_a_duplicate_unchanged(hub):
    """A release ends the run with its disposition; the answer names the attempt and the release; a duplicate (an
    answer lost after the commit, sent again) is answered with that SAME committed record, unchanged."""
    assign(hub, "r1")
    post(hub, "r1", {"state": "running", "pid": None, "attempt": A})
    release = {"state": "ended", "attempt": A, "disposition": "released", "exit_code": 3, "go": True,
               "released_by": "proof", "checkout": {"clean": True, "detail": "", "path": "/x"}}
    first = post(hub, "r1", release)
    assert first.status_code == 200, first.text
    rec = nodes.run(hub.board, "r1")
    assert first.json() == rec and rec["state"] == "ended" and rec["attempt"] == A
    assert rec["disposition"] == {"state": "released", "reason": None, "exit_code": 3, "go": True, "by": "proof"}
    hub.clock.advance(60)
    again = post(hub, "r1", release | {"exit_code": 9})
    assert again.status_code == 200 and again.json() == rec and nodes.run(hub.board, "r1") == rec


def test_c3_2c_b_3_a_confirmed_no_go_release_carries_released_by_null(hub):
    assign(hub, "r1")
    got = post(hub, "r1", {"state": "ended", "attempt": A, "disposition": "released", "exit_code": None, "go": False,
                           "released_by": None, "error": "stopped before start"})
    assert got.status_code == 200, got.text
    d = nodes.run(hub.board, "r1")["disposition"]
    assert (d["go"], d["by"], nodes.run(hub.board, "r1")["error"]) == (False, None, "stopped before start")


@pytest.mark.parametrize("case", ["wrong-attempt", "unscoped-terminal", "unscoped-running", "attempt-on-ordinary",
                                  "stale-after-release"])
def test_c3_2c_b_3_a_report_that_does_not_fit_the_attempt_is_refused_409_and_changes_nothing(hub, case):
    """(B2: identity FIRST, inside the transaction, before terminal idempotency) Another attempt; no attempt for a
    marked run (an unscoped terminal or running report); an attempt for an unmarked run; another attempt AFTER the
    release (never swallowed as a duplicate): each 409, the record unchanged."""
    assign(hub, "r1", attempt=None if case == "attempt-on-ordinary" else A)
    if case == "stale-after-release":
        post(hub, "r1", {"state": "ended", "attempt": A, "disposition": "released", "go": True,
                         "released_by": "proof"})
    before = nodes.run(hub.board, "r1")
    body = {"wrong-attempt": {"state": "ended", "attempt": B, "disposition": "released", "go": True},
            "unscoped-terminal": {"state": "ended", "exit_code": 0},
            "unscoped-running": {"state": "running", "pid": 7},
            "attempt-on-ordinary": {"state": "running", "attempt": A},
            "stale-after-release": {"state": "ended", "attempt": B, "disposition": "released", "go": True}}[case]
    got = post(hub, "r1", body)
    assert got.status_code == 409, got.text
    assert nodes.run(hub.board, "r1") == before


def test_c3_2c_b_3_a_wrong_node_is_refused_404(hub):
    assign(hub, "r1")
    with pytest.raises(NotFound):
        nodes.report(hub.board, hub.p["other"], "r1", "running", attempt=A)
    assert nodes.run(hub.board, "r1")["state"] == "assigned"


@pytest.mark.parametrize("attempt", [123, "A" * 32, "a" * 31, ["a" * 32], {"x": 1}, True],
                         ids=["int", "uppercase", "short", "list", "object", "bool"])
def test_c3_2c_b_3_a_malformed_attempt_is_refused_never_coerced(hub, attempt):
    """No coercion by API validation: a malformed attempt reaches `nodes.report` as sent and is refused (400), the
    record unchanged."""
    assign(hub, "r1")
    got = post(hub, "r1", {"state": "running", "attempt": attempt})
    assert got.status_code == 400, got.text
    assert nodes.run(hub.board, "r1")["state"] == "assigned"
    with pytest.raises(Invalid):
        nodes.report(hub.board, hub.p["laptop"], "r1", "ended", disposition="released")   # (scoped, no attempt)


def test_c3_2c_b_3_held_and_stopping_are_kept_and_never_regress_a_release(hub):
    assign(hub, "r1")
    post(hub, "r1", {"state": "running", "attempt": A, "disposition": "stopping", "reason": "being proved"})
    assert nodes.run(hub.board, "r1")["disposition"]["state"] == "stopping"
    post(hub, "r1", {"state": "ended", "attempt": A, "disposition": "released", "go": True, "released_by": "proof"})
    rec = nodes.run(hub.board, "r1")
    late = post(hub, "r1", {"state": "running", "attempt": A, "disposition": "held", "reason": "late"})
    assert late.status_code == 200 and nodes.run(hub.board, "r1") == rec


@pytest.mark.parametrize("held", ["absent", "valid", "malformed"])
def test_c3_2c_b_3_held_runs_in_a_hello_is_a_diagnostic_that_never_touches_ownership(hub, held):
    """`held_runs`: kept when well-formed, dropped when not (never a refusal of the hello), absent from the node's
    record when none; whatever it says, no run's record changes."""
    assign(hub, "r1")
    before = nodes.run(hub.board, "r1")
    value = {"absent": None, "valid": [{"launch": "c" * 32, "run": "r1", "attempt": A}],
             "malformed": [{"launch": "c" * 32, "run": "r1", "attempt": "x"}, "junk", {"launch": 1}]}[held]
    body = {"projects": [PROJECT], "runners": ["grok"], "max_concurrent": 1}
    got = hub.http.post("/api/nodes/hello", json=body | ({} if value is None else {"held_runs": value}))
    assert got.status_code == 200, got.text
    info = nodes._get(hub.board.conn, nodes.NODE_PREFIX + "laptop")
    assert info.get("held_runs") == (value if held == "valid" else None)
    assert nodes.run(hub.board, "r1") == before


def test_c3_2c_b_3_an_ordinary_report_and_record_are_mains(hub):
    """With nothing marked, a report without attempt fields takes main's path: the record main writes, exactly."""
    assign(hub, "r0", attempt=None)
    hub.clock.advance(1)
    post(hub, "r0", {"state": "running", "pid": 42})
    hub.clock.advance(1)
    got = post(hub, "r0", {"state": "ended", "exit_code": 0, "checkout": {"clean": True, "detail": "", "path": "/x"}})
    rec = nodes.run(hub.board, "r0")
    assert got.json() == rec
    assert {k: rec[k] for k in ("state", "pid", "exit_code", "error", "stop", "checkout")} == {
        "state": "ended", "pid": 42, "exit_code": 0, "error": None, "stop": None,
        "checkout": {"clean": True, "detail": "", "path": "/x"}}
    assert not {"attempt", "supervised", "disposition"} & set(rec) and not run_attempts.supervised(rec)


# ---------------------------------------------------------------- (b), (c), (d): the dispatcher, retention, publication


def published(nenv, supervised: bool = True) -> tuple[str, str | None, dict]:
    """One run published to the node `laptop` by the hub's real dispatcher (its seam set, or not): (run id, its
    attempt, the post). The node is not ticked: its reports are made here, as its node would make them."""
    nenv.node.hello()
    allow(nenv, agents=["grok"])
    post_ = human_post(nenv, ["grok"])
    nenv.d.supervised_runs = supervised     # (C3-2c-c part 2: what `[dispatch.runs] supervisor` sets, at its start)
    if supervised:
        make_ready(nenv)    # (... and its node's key on, ready)
    nenv.d.tick()
    rid = f"s{post_['seq']}-grok"
    return rid, (nodes.run(nenv.board, rid) or {}).get("attempt"), post_


def drec(nenv, rid: str) -> dict:
    return nenv.d._get(nenv.d.RUN_PREFIX + rid)


def release(nenv, rid: str, attempt: str, code: int = 0) -> dict:
    return nodes.report(nenv.board, nenv.p["laptop"], rid, "ended", exit_code=code, attempt=attempt,
                        disposition="released", go=True, released_by="proof")


def request_state(nenv, post_) -> str:
    [req] = nenv.board.get_post(nenv.p["human"], post_["id"])["requests"]
    return req["state"]


def test_c3_2c_b_3_no_production_construction_point_sets_the_hub_seam():
    """(d) (Restated by C3-2c-c part 2) The ONE way in is `[dispatch.runs] supervisor`, which the dispatcher reads at
    its start: `Dispatcher` takes no such keyword, no code under agent_comms/ builds a dispatcher from `**` keywords or
    sets the attribute outside dispatch.py, and dispatch.py sets it from the key alone (tests set the attribute as the
    key would)."""
    import inspect
    from agent_comms import dispatch
    assert "supervised_runs" not in inspect.signature(dispatch.Dispatcher.__init__).parameters
    assert inspect.getsource(dispatch).count("self.supervised_runs = ") == 1
    assert "self.supervised_runs = config.runs.supervisor is True\n" in inspect.getsource(dispatch)
    import ast
    from pathlib import Path
    found = []
    for path in (Path(__file__).resolve().parent.parent / "agent_comms").rglob("*.py"):
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] == "Dispatcher" and any(
                    k.arg in ("supervised_runs", None) for k in n.keywords):
                found.append((path.name, n.lineno))
            if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Attribute) and t.attr == "supervised_runs"
                                                  for t in n.targets) and path.name != "dispatch.py"):
                found.append((path.name, n.lineno, "set"))
    assert found == [], found


def test_c3_2c_b_3_the_seam_publishes_both_records_marked_with_one_attempt_and_unset_is_mains(nenv):
    """(d) With the seam, the attempt is minted and BOTH ownership records carry `supervised: true` and it; unset,
    neither carries anything new (main's records)."""
    rid, a, _ = published(nenv)
    assert run_attempts.is_attempt(a) and drec(nenv, rid)["attempt"] == a and drec(nenv, rid)["supervised"] is True
    assert nodes.run(nenv.board, rid)["supervised"] is True
    assert [r["supervised"] for r in listed(nenv)] == [{"attempt": a}]


def test_c3_2c_b_3_without_the_seam_neither_record_carries_an_attempt(nenv):
    rid, a, _ = published(nenv, supervised=False)
    assert a is None and not {"supervised", "attempt"} & set(drec(nenv, rid))
    assert not {"supervised", "attempt"} & set(nodes.run(nenv.board, rid))


def test_c3_2c_b_3_both_records_commit_together_or_neither(nenv, monkeypatch):
    """(d) The dispatch record and the assignment are ONE transaction: a failure writing the second leaves neither
    (never a published assignment the dispatcher has no record of, nor a marked record never published), and the
    launch is then an ordinary spawn failure, refunded and settled as main's, its record unmarked."""
    real = nodes._put

    def put(c, key, value, by, now):
        if key.startswith("dispatch.run."):
            raise RuntimeError("the second write failed")
        return real(c, key, value, by, now)
    monkeypatch.setattr(nodes, "_put", put)
    rid, a, post_ = published(nenv)
    monkeypatch.setattr(nodes, "_put", real)
    assert nodes.run(nenv.board, rid) is None and a is None
    rec = drec(nenv, rid)
    assert rec["status"] == "spawn_failed" and not {"supervised", "attempt"} & set(rec)


def test_c3_2c_b_3_a_failure_after_publication_keeps_the_reservation(nenv, monkeypatch):
    """(d) A step after the publication fails: no refund, no spawn failure, no cleanup and no retry; the run is
    tracked by a child bound to its attempt and settled ONCE, on its release."""
    real = nodes.RemoteChild
    calls = []

    def flaky(board, run_id, attempt=None):
        calls.append(attempt)
        if len(calls) == 1:
            raise RuntimeError("after the publication")
        return real(board, run_id, attempt)
    monkeypatch.setattr(nodes, "RemoteChild", flaky)
    refunds = []
    monkeypatch.setattr(nenv.board, "refund_dispatch_launch", lambda *a, **k: refunds.append(a))
    rid, a, post_ = published(nenv)
    assert refunds == [] and drec(nenv, rid)["status"] == "starting" and rid in nenv.d.running
    assert nenv.d.running[rid].child.attempt == a
    nenv.d.tick()
    assert rid in nenv.d.running, "not settled before its release"
    release(nenv, rid, a, code=4)
    nenv.d.tick()
    assert rid not in nenv.d.running and drec(nenv, rid)["status"] == "exited" and drec(nenv, rid)["exit_code"] == 4


def test_c3_2c_b_3_node_silence_never_ends_a_supervised_run_and_the_status_says_it(nenv):
    """(b) Its node silent past NODE_LOST_SECONDS: the run is NOT ended (no `node_lost`), the reservation is kept,
    and the dispatch status shows the attempt and the silence; its release then settles it once."""
    rid, a, post_ = published(nenv)
    nenv.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    for _ in range(3):
        nenv.d.tick()
    assert nodes.run(nenv.board, rid)["state"] == "assigned" and rid in nenv.d.running
    nodes.end_lost(nenv.board, rid)                         # (asked directly: silence never ends it)
    assert nodes.run(nenv.board, rid)["state"] == "assigned"
    [view] = [r for r in runs(nenv) if r["run_id"] == rid]
    assert view["supervised_attempt"] == {"attempt": a, "stop": None, "disposition": None, "node_silent": True,
                                          "record_missing": False,
                                          "node_readiness": nodes.STALE}     # (C3-2c-c part 2: said too)
    release(nenv, rid, a)
    nenv.d.tick()
    assert drec(nenv, rid)["status"] == "exited" and request_state(nenv, post_) in ("blocked", "queued")


@pytest.mark.parametrize("evidence", ["missing", "another-attempt", "ended-unreleased"])
def test_c3_2c_b_3_missing_or_mismatched_state_is_no_release_evidence(nenv, evidence):
    """(b) The hub's record of the run missing, naming another attempt, or ended without a release: none is
    release evidence; the run stays owned (not settled, not requeued), its child and the orphan probe say so."""
    rid, a, post_ = published(nenv)
    with nenv.board.conn:
        if evidence == "missing":
            nenv.board.conn.execute("DELETE FROM board_state WHERE key = ?", (nodes.RUN_PREFIX + rid,))
        else:
            r = nodes.run(nenv.board, rid) | {"state": "ended", "exit_code": 0}
            if evidence == "another-attempt":
                r |= {"attempt": B, "disposition": {"state": "released", "exit_code": 0}}
            nenv.board.conn.execute("UPDATE board_state SET value = ? WHERE key = ?",
                                    (__import__("json").dumps(r), nodes.RUN_PREFIX + rid))
    for _ in range(2):
        nenv.d.tick()
    assert rid in nenv.d.running and drec(nenv, rid)["status"] == "running"
    assert nenv.d.running[rid].child.poll() is None, "its child says it runs (each guard pinned on its own)"
    assert nodes.probe(nenv.board, rid, a) == "unknown"
    nenv.d._finish(nenv.d.running[rid], "exited", 0)        # (the settlement boundary re-checks it)
    assert rid in nenv.d.running and drec(nenv, rid)["status"] == "running"


def test_c3_2c_b_3_an_ended_record_is_not_settled_by_reconciliation_before_its_release(nenv, monkeypatch):
    """(b) A supervised dispatch record not active (as a dispatcher dying mid-settlement could leave it) whose
    attempt is not released: `_reconcile_ended_requests` settles nothing for it; once released, it does."""
    rid, a, post_ = published(nenv)
    nenv.d.running.pop(rid)
    nenv.d._record(drec(nenv, rid) | {"status": "exited"})
    failures = []
    monkeypatch.setattr(nenv.d, "_request_failure", lambda *a_, **k: failures.append(a_))
    nenv.d._reconcile_ended_requests()
    assert failures == []
    release(nenv, rid, a)
    nenv.d._reconcile_ended_requests()
    assert len(failures) == 1


def test_c3_2c_b_3_a_dispatcher_restart_keeps_the_reservation_and_the_stop_mode_until_the_release(nenv):
    """(b) The dispatcher stops (requeue mode) while its node has not released the run: the reservation and the stop
    mode survive on the record; the stop reaches the node as intent bound to its attempt (assigned, not "stopped
    before start"). A NEW dispatcher counts it orphaned, never settles it on silence, and settles it once, "stopped"
    in that mode, only after the release."""
    rid, a, post_ = published(nenv)
    nenv.d.stop_children(sleep=lambda s: nenv.clock.advance(s), requeue_requests=True)
    r = nodes.run(nenv.board, rid)
    assert (r["state"], r["stop"]) == ("assigned", "kill"), "intent, escalated by its kill after the grace"
    assert drec(nenv, rid)["stop_mode"] == "requeue" and drec(nenv, rid)["status"] in ("running", "starting")
    nenv.d.release_loop()
    d2 = new_dispatcher(nenv)
    nenv.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    d2.tick()
    assert drec(nenv, rid)["status"] == "orphaned" and nodes.run(nenv.board, rid)["state"] == "assigned"
    release(nenv, rid, a)
    d2.tick()
    d2.tick()
    rec = drec(nenv, rid)
    assert rec["status"] == "stopped" and rec["stop_mode"] == "requeue"


# ---------------------------------------------------------------- (c) retention


def test_c3_2c_b_3_a_release_and_its_acknowledgment_outlive_the_prune_until_settled_and_replayed(nenv):
    """(c) The hello's one-day prune keeps a released supervised record while its dispatch record is unsettled, and
    for RELEASED_RETAIN_SECONDS after: a replayed release (its answer lost) is answered with the committed record
    ACROSS the one-day boundary; once settled and past the window it is pruned (a later replay is 404, which the node
    keeps REFUSED). An ordinary ended record is pruned after a day, as main."""
    rid, a, post_ = published(nenv)
    committed = release(nenv, rid, a, code=2)
    nenv.clock.advance(2 * 86400)
    nenv.node.hello()                                       # (the prune runs in every hello)
    assert nodes.report(nenv.board, nenv.p["laptop"], rid, "ended", exit_code=2, attempt=a, disposition="released",
                        go=True, released_by="proof") == committed
    nenv.clock.advance(nodes.RELEASED_RETAIN_SECONDS)
    nenv.node.hello()
    assert nodes.run(nenv.board, rid) == committed, "unsettled: kept whatever its age"
    nenv.d.tick()
    assert drec(nenv, rid)["status"] == "exited"
    nenv.clock.advance(1)
    nenv.node.hello()
    assert nodes.run(nenv.board, rid) is None, "settled and past the window: pruned"
    with pytest.raises(NotFound):
        release(nenv, rid, a, code=2)


def test_c3_2c_b_3_a_settled_release_is_kept_for_its_replay_window(nenv):
    """(c) Settled the moment it is released, the record is still kept for RELEASED_RETAIN_SECONDS: a replay two days
    later is answered with the committed record."""
    rid, a, post_ = published(nenv)
    committed = release(nenv, rid, a)
    nenv.d.tick()
    assert drec(nenv, rid)["status"] == "exited"
    nenv.clock.advance(2 * 86400)
    nenv.node.hello()
    assert nodes.run(nenv.board, rid) == committed and release(nenv, rid, a) == committed


def test_c3_2c_b_3_every_stop_the_dispatcher_sends_is_bound_to_its_captured_attempt(nenv):
    """(b) The hub's record of the run names ANOTHER attempt than the one the dispatcher captured (still assigned):
    its child's terminate and kill, the orphan timeout's stop and a stopping dispatcher's stop of a run left by an
    earlier one each name the captured attempt, so none of them changes that record."""
    rid, a, post_ = published(nenv)
    with nenv.board.conn:
        nenv.board.conn.execute("UPDATE board_state SET value = ? WHERE key = ?", (__import__("json").dumps(
            nodes.run(nenv.board, rid) | {"attempt": B}), nodes.RUN_PREFIX + rid))
    child = nenv.d.running[rid].child
    child.terminate()
    child.kill()
    assert nodes.run(nenv.board, rid)["stop"] is None
    nenv.d.running.pop(rid)
    nenv.d.release_loop()
    d2 = new_dispatcher(nenv)
    nenv.clock.advance(nenv.config.timeout_minutes * 60 + 1)
    d2.tick()                                               # (the orphan timeout)
    assert nodes.run(nenv.board, rid)["stop"] is None
    d2.stop_children(sleep=lambda s: nenv.clock.advance(s))
    assert nodes.run(nenv.board, rid)["stop"] is None


@pytest.mark.parametrize("how", ["child-terminate-and-kill", "dispatcher-timeout", "orphan-timeout"])
def test_c3_2c_b_3_every_stop_the_dispatcher_sends_reaches_its_own_attempt(nenv, how):
    """(The mutation rows on b9ee38f) The other half of the binding: a stop that names the CAPTURED attempt reaches
    the run, from the dispatcher's child (terminate, then kill), from its own timeout (`_reap`), and from the orphan
    timeout of a later dispatcher (`_reap_orphans`). (A stop naming none is refused for a marked run: so a stop that
    dropped its attempt would be lost.)"""
    rid, a, post_ = published(nenv)
    if how == "child-terminate-and-kill":
        child = nenv.d.running[rid].child
        child.terminate()
        assert nodes.run(nenv.board, rid)["stop"] == "terminate"
        child.kill()
        assert nodes.run(nenv.board, rid)["stop"] == "kill"
        return
    nenv.clock.advance(nenv.config.timeout_minutes * 60 + 1)
    if how == "dispatcher-timeout":
        nenv.d.tick()
    else:
        nenv.d.running.pop(rid)
        nenv.d.release_loop()
        new_dispatcher(nenv).tick()
    r = nodes.run(nenv.board, rid)
    assert (r["state"], r["stop"]) == ("assigned", "terminate"), "stopped as intent, through its own attempt"
    if how == "dispatcher-timeout":
        # (C3-2c-c part 0) and `_reap`'s kill after the grace, through the same bound child
        nenv.clock.advance(nenv.config.kill_grace_seconds)
        nenv.d.tick()
        r = nodes.run(nenv.board, rid)
        assert (r["state"], r["stop"]) == ("assigned", "kill"), "escalated after the grace, through its own attempt"


def test_c3_2c_b_3_the_orphan_probe_never_ends_a_hub_row_that_is_not_the_scanned_attempts(nenv):
    """(Sol's check of 7bbc7a5) The dispatch record captured supervised attempt A, but the hub's row of that run now
    holds an ORDINARY run (no marker), its node silent past NODE_LOST. The orphan check's probe is bound to A, so it
    only reads: that other row is not ended (`node_lost`) and not written; nothing is settled from it."""
    import json
    from agent_comms import dispatch
    rid, a, post_ = published(nenv)
    nenv.d.running.pop(rid)
    nenv.d.release_loop()
    other = {k: v for k, v in nodes.run(nenv.board, rid).items() if k not in ("supervised", "attempt")}
    with nenv.board.conn:
        nenv.board.conn.execute("UPDATE board_state SET value = ? WHERE key = ?",
                                (json.dumps(other), nodes.RUN_PREFIX + rid))
    nenv.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    dispatch.check_orphans(nenv.board, nenv.procs.probe, respect_owner=False)
    assert nodes.run(nenv.board, rid) == other, "the other row neither ended nor written"
    assert drec(nenv, rid)["status"] == "orphaned" and "released_attempt" not in drec(nenv, rid)


def test_c3_2c_b_3_an_ordinary_ended_record_is_pruned_after_a_day_as_mains(nenv):
    rid, a, post_ = published(nenv, supervised=False)
    nodes.report(nenv.board, nenv.p["laptop"], rid, "ended", exit_code=0)
    nenv.clock.advance(86400 + 1)
    nenv.node.hello()
    assert nodes.run(nenv.board, rid) is None


# ---------------------------------------------------------------- Sol's review of ee36dc1


class Death(BaseException):
    """A dispatcher process dying at that very point."""


def test_c3_2c_b_3_a_crash_between_the_settled_status_and_its_requests_still_settles_after_the_prune(nenv,
                                                                                                    monkeypatch):
    """(Finding 1) The release is already past its retention window when the dispatcher settles it: it writes the
    settled status (and, with it, the release it took) and dies before settling the requests. The hub's record of the
    release is then pruned; the next dispatcher still settles the requests, from the dispatch record's own durable
    `released_attempt`."""
    rid, a, post_ = published(nenv)
    release(nenv, rid, a)
    nenv.clock.advance(nodes.RELEASED_RETAIN_SECONDS + 60)

    def die(*a_, **k):
        raise Death()
    monkeypatch.setattr(nenv.d, "_request_failure", die)
    with pytest.raises(Death):
        nenv.d.tick()
    assert drec(nenv, rid)["status"] == "exited" and drec(nenv, rid)["released_attempt"] == a
    nenv.node.hello()                                       # (the prune)
    assert nodes.run(nenv.board, rid) is None
    nenv.d.release_loop()
    d2 = new_dispatcher(nenv)
    settled = []
    real = d2._request_failure
    monkeypatch.setattr(d2, "_request_failure", lambda *a_, **k: settled.append(a_) or real(*a_, **k))
    d2._reconcile_ended_requests()
    assert [s[3] for s in settled] == [rid], "its request settled, once"


@pytest.mark.parametrize("where", ["tracked", "orphan"])
@pytest.mark.parametrize("requeue_", [False, True], ids=["halt", "requeue"])
def test_c3_2c_b_3_a_dispatcher_dying_right_after_its_stop_commit_keeps_the_stop_mode(nenv, monkeypatch, where,
                                                                                     requeue_):
    """(Finding 2) The dispatcher stops (halt or requeue) and dies the moment the node's stop is committed: the stop
    mode was committed WITH it, so the next dispatcher settles the run "stopped" in that mode after its release, for a
    child it tracked and for a run an earlier dispatcher left."""
    from agent_comms import requeue
    rid, a, post_ = published(nenv)
    d = nenv.d
    if where == "orphan":
        d.running.pop(rid)
        d.release_loop()
        d = new_dispatcher(nenv)
    real = nodes.request_stop

    def dying(*a_, **k):
        real(*a_, **k)
        raise Death()
    monkeypatch.setattr(nodes, "request_stop", dying)
    with pytest.raises(Death):
        d.stop_children(sleep=lambda s: nenv.clock.advance(s), requeue_requests=requeue_)
    monkeypatch.setattr(nodes, "request_stop", real)
    mode = requeue.REQUEUE if requeue_ else requeue.HALT
    assert nodes.run(nenv.board, rid)["stop"] == "terminate" and drec(nenv, rid)["stop_mode"] == mode
    release(nenv, rid, a)
    nenv.clock.advance(120)
    d2 = new_dispatcher(nenv)
    d2.tick()
    assert (drec(nenv, rid)["status"], drec(nenv, rid)["stop_mode"]) == ("stopped", mode)


@pytest.mark.parametrize("requeue_", [False, True], ids=["halt", "requeue"])
def test_c3_2c_b_3_board_dispatch_stop_with_no_loop_stops_a_supervised_run_and_keeps_it_until_release(nenv,
                                                                                                     requeue_):
    """(Finding 3) `board dispatch stop` with no dispatcher running: a supervised node run needs no local process to
    be stopped: its bound stop and its stop mode are committed together, it is reported as stopping (not
    unverified), it stays reserved (active) until its release, and is then settled "stopped" in that mode."""
    from agent_comms import dispatch, requeue
    rid, a, post_ = published(nenv)
    nenv.d.running.pop(rid)
    nenv.d.release_loop()
    out = dispatch.request_stop(nenv.board, nenv.p["human"], nenv.config, probe=nenv.procs.probe,
                                requeue_requests=requeue_)
    mode = requeue.REQUEUE if requeue_ else requeue.HALT
    assert out["stop_requested_runs"] == [rid] and rid not in [d["run_id"] for d in out["unverified_runs"]]
    r = nodes.run(nenv.board, rid)
    assert (r["state"], r["stop"]) == ("assigned", "terminate")
    assert drec(nenv, rid)["status"] == "orphaned" and drec(nenv, rid)["stop_mode"] == mode
    release(nenv, rid, a)
    d2 = new_dispatcher(nenv)
    d2.tick()
    assert (drec(nenv, rid)["status"], drec(nenv, rid)["stop_mode"]) == ("stopped", mode)


def test_c3_2c_b_3_a_takeover_keeps_the_released_exit_code_and_takes_the_release_durably(nenv):
    """(Finding 5, and 1) A release made while no dispatcher watched: the next one settles it with the exit code its
    node reported (not "unknown") and takes the release durably (`released_attempt`), after which the hub's record of
    it may be pruned once past its window."""
    rid, a, post_ = published(nenv)
    nenv.d.running.pop(rid)
    nenv.d.release_loop()
    release(nenv, rid, a, code=4)
    new_dispatcher(nenv)
    rec = drec(nenv, rid)
    assert (rec["status"], rec["exit_code"], rec["released_attempt"]) == ("gone", 4, a)
    nenv.clock.advance(nodes.RELEASED_RETAIN_SECONDS + 60)
    nenv.node.hello()
    assert nodes.run(nenv.board, rid) is None


# ---------------------------------------------------------------- Sol's review of 1bfbb6d


@pytest.mark.parametrize("meanwhile", ["released-and-settled", "record-names-another-attempt"])
def test_c3_2c_b_3_a_stop_from_a_stale_scan_never_overwrites_the_current_dispatch_record(nenv, meanwhile):
    """(Finding 1) A stop is decided from a scan (`board dispatch stop` with no loop, a stopping dispatcher), and
    between that scan and the stop's transaction the run is released and settled by another dispatcher (or its record
    comes to capture another attempt): the transaction reads the dispatch record as it is THEN and merges only the
    stop fields, only into an active record of this very attempt, so the settled record (its `released_attempt`, its
    requeue decision) is never overwritten by the stale snapshot."""
    from agent_comms import dispatch, requeue
    rid, a, post_ = published(nenv)
    stale = drec(nenv, rid)                                 # (the scan)
    if meanwhile == "released-and-settled":
        release(nenv, rid, a)
        nenv.d.tick()
        assert drec(nenv, rid)["status"] == "exited" and drec(nenv, rid)["released_attempt"] == a
    else:
        nenv.d._record(drec(nenv, rid) | {"attempt": B})
    current = drec(nenv, rid)
    dispatch.stop_supervised(nenv.board, stale, requeue.REQUEUE)
    assert drec(nenv, rid) == current


def test_c3_2c_b_3_a_stop_merges_only_its_fields_into_the_active_record(nenv):
    """(Finding 1) An active record gets the stop mode and note merged in; every other field is the record's own as
    it is at that transaction (one written after the scan included)."""
    from agent_comms import dispatch, requeue
    rid, a, post_ = published(nenv)
    stale = drec(nenv, rid)
    nenv.d._record(drec(nenv, rid) | {"later": True})       # (written after the scan)
    dispatch.stop_supervised(nenv.board, stale, requeue.HALT)
    rec = drec(nenv, rid)
    assert rec["later"] is True and rec["stop_mode"] == requeue.HALT and rec["status"] == stale["status"]


@pytest.mark.parametrize("meanwhile", ["halt-after-a-release", "halt-not-released", "settled", "another-attempt"])
def test_c3_2c_b_3_what_is_committed_between_the_orphan_scan_and_its_write_is_kept(nenv, monkeypatch, meanwhile):
    """(Sol's review of 6df4900) `check_orphans` scans, and right after its scan of the run (its probe answered)
    something is committed. Its write is derived in its own transaction from the record and the release as they are
    then:
    - a halt committed with the run's stop (`stop_supervised`): kept; a run released before the scan is settled
      "stopped" in that halt (never "gone", which would requeue work the operator halted); one not released stays
      orphaned, its stop mode kept;
    - the record settled meanwhile, or come to capture another attempt: left exactly as it is."""
    from agent_comms import dispatch, requeue
    rid, a, post_ = published(nenv)
    nenv.d.running.pop(rid)
    nenv.d.release_loop()
    if meanwhile in ("halt-after-a-release", "settled", "another-attempt"):
        release(nenv, rid, a, code=3)
    real = dispatch.nodes.probe

    def probe(board, run_id, attempt=None):
        got = real(board, run_id, attempt)
        if run_id == rid:                                   # (committed after the scan)
            if meanwhile.startswith("halt"):
                dispatch.stop_supervised(board, drec(nenv, rid), requeue.HALT)
            elif meanwhile == "settled":
                nenv.d._record(drec(nenv, rid) | {"status": "exited", "exit_code": 3, "released_attempt": a})
            else:
                nenv.d._record(drec(nenv, rid) | {"attempt": B})
        return got
    monkeypatch.setattr(dispatch.nodes, "probe", probe)
    dispatch.check_orphans(nenv.board, nenv.procs.probe, respect_owner=False)
    monkeypatch.setattr(dispatch.nodes, "probe", real)
    rec = drec(nenv, rid)
    if meanwhile == "halt-after-a-release":
        assert (rec["status"], rec["exit_code"], rec["released_attempt"], rec["stop_mode"]) == (
            "stopped", 3, a, requeue.HALT)
    elif meanwhile == "halt-not-released":
        assert (rec["status"], rec["stop_mode"]) == ("orphaned", requeue.HALT)
        assert nodes.run(nenv.board, rid)["stop"] == "terminate"
    elif meanwhile == "settled":
        assert (rec["status"], rec["released_attempt"]) == ("exited", a) and "note" not in rec
    else:
        assert (rec["attempt"], rec["status"]) == (B, "running")


@pytest.mark.parametrize("caller", ["check_orphans", "board-dispatch-stop"])
def test_c3_2c_b_3_a_release_between_the_orphan_probe_and_its_write_is_not_returned_alive(nenv, monkeypatch, caller):
    """(Sol's approval of f5512cf) The node releases right after the orphan scan's probe answered "unknown": the
    write settles the run, and the caller is NOT handed it as a live orphan (its `alive` is decided in the same
    transaction), so `board dispatch stop` with no loop does not list it as stopping, and records no stop for it."""
    from agent_comms import dispatch
    rid, a, post_ = published(nenv)
    nenv.d.running.pop(rid)
    nenv.d.release_loop()
    real = dispatch.nodes.probe

    def probe(board, run_id, attempt=None):
        got = real(board, run_id, attempt)
        if run_id == rid and nodes.run(board, rid)["state"] != "ended":
            release(nenv, rid, a, code=5)                   # (after its probe, before the write)
        return got
    monkeypatch.setattr(dispatch.nodes, "probe", probe)
    if caller == "check_orphans":
        alive = dispatch.check_orphans(nenv.board, nenv.procs.probe, respect_owner=False)
        assert rid not in [d["run_id"] for d in alive]
    else:
        out = dispatch.request_stop(nenv.board, nenv.p["human"], nenv.config, probe=nenv.procs.probe)
        assert "stop_requested_runs" not in out and rid not in [d["run_id"] for d in out["unverified_runs"]]
    rec = drec(nenv, rid)
    assert (rec["status"], rec["exit_code"], rec["released_attempt"]) == ("gone", 5, a) and "stop_mode" not in rec


def test_c3_2c_b_3_an_unmarked_ended_row_with_a_stray_attempt_is_no_release_evidence(hub):
    """(Finding 3) An UNMARKED row that carries a stray `attempt` and ended as an ordinary run: never release evidence
    for that attempt (no KeyError on a missing disposition either): `released_code` None, the orphan probe 'unknown',
    a child bound to that attempt still running."""
    nodes.assign(hub.board, "laptop", {"run_id": "r1", "agent": "grok", "project": PROJECT, "prompt": "p",
                                       "supervised": False, "attempt": A})
    nodes.report(hub.board, hub.p["laptop"], "r1", "ended", exit_code=0)
    assert nodes.run(hub.board, "r1")["state"] == "ended"
    assert nodes.released_code(nodes.run(hub.board, "r1"), A) is None
    assert nodes.probe(hub.board, "r1", A) == "unknown"
    assert nodes.RemoteChild(hub.board, "r1", A).poll() is None
