"""Ownership C3-2c-c part 1: a PERSON's release, on the hub, of a supervised attempt whose node is gone for good
(`board dispatch release-attempt`; nodes.release_view, nodes.release_attempt, run_attempts.person_release). DESIGN_NOTES
"Ownership C3-2c-c part 1". The state is made through the existing seams: the dispatcher's (`supervised_runs`) and
supervised records written as that seam writes them; the old node's reports are made as its node would make them."""
from __future__ import annotations

import contextlib
import json
import logging

import pytest

from agent_comms import cli, db, dispatch, nodes, run_attempts
from agent_comms.core import Conflict, Forbidden, Invalid, NotFound

from test_c3_2c_b_3_hub import A, B, assign, drec, hub, listed, published  # noqa: F401
from test_nodes import nenv  # noqa: F401

REASON = "the laptop was wiped and will not come back"


def view(env, rid: str, attempt: str = A, who: str = "human") -> dict:
    return nodes.release_view(env.board, env.p[who], rid, attempt)


def let_go(env, rid: str, attempt: str = A, seen: str | None = None, reason: object = REASON, who: str = "human",
           fenced: bool = True, given_up: bool = True, despite: bool = False) -> dict:
    seen = view(env, rid, attempt)["seen"] if seen is None else seen
    return nodes.release_attempt(env.board, env.p[who], rid, attempt, seen=seen, reason=reason, old_node_fenced=fenced,
                                 workload_safe=given_up, despite_recent_contact=despite)


def owned(env, attempt: str = A) -> None:
    """A marked run `r1` assigned on the hub with the dispatcher's active record of that attempt, as the seam publishes
    both (a new release needs the latter: Sol's review of f347dfc, finding 2)."""
    assign(env, "r1", attempt=attempt)
    put_drec(env, DREC | {"attempt": attempt})


def counted(env, monkeypatch) -> list:
    """The dispatcher's settlement of a run's requests, counted (and still done)."""
    calls, real = [], env.d._request_failure

    def failure(*a, **k):
        calls.append(a)
        return real(*a, **k)
    monkeypatch.setattr(env.d, "_request_failure", failure)
    return calls


def gone(env) -> tuple[str, str]:
    """A run published supervised by the real dispatcher, reported running by its node, whose node then went silent
    past NODE_LOST_SECONDS: the hub holds it (silence never ends it)."""
    rid, a, _ = published(env)
    nodes.report(env.board, env.p["laptop"], rid, "running", attempt=a)
    env.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    env.d.tick()
    assert nodes.run(env.board, rid)["state"] == "running" and rid in env.d.running
    return rid, a


# ---------------------------------------------------------------- who may


@pytest.mark.parametrize("who", ["grok", "claude", "laptop"])
def test_c3_2c_c_only_the_human_may_view_or_release_an_attempt(hub, who):
    """An agent identity (a hosted session runs as one: its process holds its agent's token) and a node token are
    refused by the core (`_require_human`: the token's identity in the agents table is not the human's), for the view
    and for the release; nothing changes."""
    owned(hub)
    before = nodes.run(hub.board, "r1")
    code = view(hub, "r1")["seen"]
    with pytest.raises(Forbidden):
        view(hub, "r1", who=who)
    with pytest.raises(Forbidden):
        let_go(hub, "r1", seen=code, who=who)
    assert nodes.run(hub.board, "r1") == before


# ---------------------------------------------------------------- the release and its one settlement


def test_c3_2c_c_a_person_releases_a_gone_nodes_attempt_and_the_dispatcher_settles_it_once(nenv, monkeypatch):
    """The view names the run, the attempt, its node, the node's last contact (not recent) and the attempt's state;
    the release ends the hub's record RELEASED by a person (`apply`'s own release: no exit code, `by: person`), keeps
    who, when and why on it and on the dispatch record, and the dispatcher settles the run ONCE from it, as after a
    node's release. Its node no longer has it listed."""
    calls = counted(nenv, monkeypatch)
    rid, a = gone(nenv)
    v = view(nenv, rid, a)
    assert (v["node"], v["state"], v["stop"], v["refused"], v["contact_recent"]) == ("laptop", "running", None, None,
                                                                                     False)
    assert v["node_silent_seconds"] > nodes.NODE_LOST_SECONDS and v["dispatch_status"] == "running"
    reported_at = nodes.run(nenv.board, rid)["node_reported_at"]
    got = let_go(nenv, rid, a, seen=v["seen"])
    r = nodes.run(nenv.board, rid)
    assert got == {"outcome": "released", "record": r}
    assert (r["state"], r["exit_code"], r["error"]) == ("ended", None, run_attempts.PERSON_ERROR)
    assert r["disposition"] == {"state": "released", "reason": None, "exit_code": None, "go": None, "by": "person"}
    assert r["node_reported_at"] == reported_at, "the node's last report is the node's, never the person's"
    audit = {"by": "human", "at": nenv.clock.t, "reason": REASON, "node_last_contact": v["node_last_contact"],
             "despite_recent_contact": False, "held_by_node": False, "attempt": a}
    assert r["person_release"] == audit and drec(nenv, rid)["released_by_person"] == audit
    assert listed(nenv) == []
    for _ in range(3):
        nenv.d.tick()
    rec = drec(nenv, rid)
    assert (rec["status"], rec["exit_code"], rec["released_attempt"]) == ("exited", -1, a)
    assert rid not in nenv.d.running and len(calls) == 1


def test_c3_2c_c_a_duplicate_release_is_answered_with_the_committed_record_and_settles_nothing_twice(nenv,
                                                                                                     monkeypatch):
    calls = counted(nenv, monkeypatch)
    rid, a = gone(nenv)
    code = view(nenv, rid, a)["seen"]
    first = let_go(nenv, rid, a, seen=code)["record"]
    nenv.d.tick()
    settled = drec(nenv, rid)
    nenv.clock.advance(60)
    for seen in (code, view(nenv, rid, a)["seen"]):
        again = let_go(nenv, rid, a, seen=seen, reason="another reason")
        assert again == {"outcome": "already_released", "record": first}
    assert view(nenv, rid, a)["released_by_person"]["reason"] == REASON
    for _ in range(2):
        nenv.d.tick()
    assert nodes.run(nenv.board, rid) == first and drec(nenv, rid) == settled and len(calls) == 1


# ---------------------------------------------------------------- a stale confirmation


@pytest.mark.parametrize("meanwhile", ["node-reported-running", "node-reported-held", "node-said-hello", "stop-added",
                                       "released-by-its-node", "another-attempt"])
def test_c3_2c_c_a_stale_confirmation_is_refused(hub, meanwhile):
    """What the person was shown changed before the commit: the node reported (running, held), said hello, a stop was
    added, the node released the attempt, or the run's record now names another attempt. Refused; nothing of the
    person's is written."""
    owned(hub)
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    code = view(hub, "r1")["seen"]
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    if meanwhile == "node-reported-running":
        nodes.report(hub.board, hub.p["laptop"], "r1", "running", attempt=A)
    elif meanwhile == "node-reported-held":
        nodes.report(hub.board, hub.p["laptop"], "r1", "running", attempt=A, disposition="held", reason="a person's")
    elif meanwhile == "node-said-hello":
        nodes.hello(hub.board, hub.p["laptop"], [], ["grok"], 1)
    elif meanwhile == "stop-added":
        nodes.request_stop(hub.board, "r1", "terminate", attempt=A)
    elif meanwhile == "released-by-its-node":
        nodes.report(hub.board, hub.p["laptop"], "r1", "ended", attempt=A, disposition="released", go=True,
                     released_by="proof", exit_code=0)
    else:
        with db.write_tx(hub.board.conn) as c:
            nodes._put(c, nodes.RUN_PREFIX + "r1", nodes.run(hub.board, "r1") | {"attempt": B}, "test", 0)
    before = nodes.run(hub.board, "r1")
    with pytest.raises(Conflict):
        let_go(hub, "r1", seen=code, despite=True)
    assert nodes.run(hub.board, "r1") == before and "person_release" not in before


DREC = {"run_id": "r1", "agent": "grok", "supervised": True, "attempt": A, "status": "running", "request_ids": [7]}


def put_drec(env, value: dict) -> None:
    with db.write_tx(env.board.conn) as c:
        nodes._put(c, "dispatch.run.r1", value, "dispatcher", 0)


@pytest.mark.parametrize("meanwhile", ["node-report", "dispatch-stop-mode"])
def test_c3_2c_c_the_confirmation_is_checked_inside_the_write_transaction(hub, monkeypatch, meanwhile):
    """The node's report, or (Sol's review of 630d2fc, finding 4) a stop mode on the dispatch record, lands after the
    person's command began and before its transaction: the check reads the records INSIDE the transaction, so the
    release is refused and what landed stands."""
    owned(hub)
    put_drec(hub, DREC)
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    code = view(hub, "r1")["seen"]
    real = db.write_tx
    landed = []

    @contextlib.contextmanager
    def first_the_change(conn):
        if not landed:
            landed.append(True)     # (before the change, whose own transaction comes through here too)
            if meanwhile == "node-report":
                nodes.report(hub.board, hub.p["laptop"], "r1", "running", attempt=A, disposition="held",
                             reason="a person's")
            else:
                put_drec(hub, DREC | {"stop_mode": "halt"})
        with real(conn) as c:
            yield c
    monkeypatch.setattr(nodes.db, "write_tx", first_the_change)
    with pytest.raises(Conflict):
        let_go(hub, "r1", seen=code, despite=True)
    monkeypatch.setattr(nodes.db, "write_tx", real)
    r = nodes.run(hub.board, "r1")
    assert "person_release" not in r and "released_by_person" not in nodes._get(hub.board.conn, "dispatch.run.r1")


@pytest.mark.parametrize("meanwhile", ["stop-mode-set", "status-orphaned", "requests-changed", "attempt-changed"])
def test_c3_2c_c_a_dispatch_only_change_makes_the_confirmation_stale(nenv, meanwhile):
    """(Sol's review of 630d2fc, finding 4) The code binds the dispatch record the view showed (its attempt, status,
    requests and stop mode, which decide how the run settles and whether its requests are retried): a change there
    alone, the hub's record untouched, refuses the release."""
    rid, a = gone(nenv)
    code = view(nenv, rid, a)["seen"]
    change = {"stop-mode-set": {"stop_mode": "requeue"}, "status-orphaned": {"status": "orphaned"},
              "requests-changed": {"request_ids": [1, 2, 3]}, "attempt-changed": {"attempt": B}}[meanwhile]
    nenv.d._record(drec(nenv, rid) | change)
    before = nodes.run(nenv.board, rid)
    with pytest.raises(Conflict):
        let_go(nenv, rid, a, seen=code)
    assert nodes.run(nenv.board, rid) == before


@pytest.mark.parametrize("case", ["missing", "another-attempt", "unmarked", "not-active"])
def test_c3_2c_c_a_new_release_needs_the_active_dispatch_record_of_this_attempt(hub, case):
    """(Sol's review of f347dfc, finding 2) A dispatch record missing, of another attempt, without the mark, or no
    longer active AT THE VIEW (so the code matches): no dispatcher would settle the release and the audit would not
    reach it. The view says so and the release is refused (409) inside its transaction; nothing is written."""
    assign(hub, "r1")
    if case != "missing":
        put_drec(hub, {"another-attempt": DREC | {"attempt": B},
                       "unmarked": {k: v for k, v in DREC.items() if k != "supervised"},
                       "not-active": DREC | {"status": "exited"}}[case])
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    before = nodes.run(hub.board, "r1")
    v = view(hub, "r1")
    assert v["refused"] == nodes._NO_DISPATCH
    with pytest.raises(Conflict) as e:
        let_go(hub, "r1", seen=v["seen"])
    assert str(e.value) == nodes._NO_DISPATCH or nodes._NO_DISPATCH in str(e.value)
    assert nodes.run(hub.board, "r1") == before


def test_c3_2c_c_a_duplicate_stays_idempotent_once_the_dispatch_record_is_settled(nenv):
    """(Sol's review of f347dfc, finding 2) The dispatch-record requirement is for a NEW release only: once the person's
    release is settled (its dispatch record no longer active), the same release is still answered as committed."""
    rid, a = gone(nenv)
    first = let_go(nenv, rid, a)["record"]
    nenv.d.tick()
    assert drec(nenv, rid)["status"] not in dispatch.ACTIVE
    assert let_go(nenv, rid, a) == {"outcome": "already_released", "record": first}
    assert view(nenv, rid, a)["refused"] is None


# ---------------------------------------------------------------- refused outright


@pytest.mark.parametrize("case", ["wrong-attempt", "wrong-attempt-after-a-persons-release", "ordinary-run",
                                  "released-by-its-node", "ended-unreleased", "no-such-run", "malformed-attempt"])
def test_c3_2c_c_what_a_person_may_not_release_is_refused(hub, case):
    """Another attempt than the record's (before or after a person released the record's own: identity comes before
    the duplicate's answer); an ordinary (unmarked) run; an attempt its node released already (its word stands); a
    record ended without its release (damaged); no such run; a marked record whose attempt is unusable. Each refused,
    its view says why, nothing changes."""
    attempt = A
    if case == "ordinary-run":
        assign(hub, "r1", attempt=None)
    elif case == "malformed-attempt":
        owned(hub, attempt="NOT-AN-ATTEMPT")
        attempt = "NOT-AN-ATTEMPT"
    elif case != "no-such-run":
        owned(hub)
    if case == "wrong-attempt":
        attempt = B
    elif case == "wrong-attempt-after-a-persons-release":
        hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
        let_go(hub, "r1")
        attempt = B
    elif case == "released-by-its-node":
        nodes.report(hub.board, hub.p["laptop"], "r1", "ended", attempt=A, disposition="released", go=True,
                     released_by="proof", exit_code=0)
    elif case == "ended-unreleased":
        with db.write_tx(hub.board.conn) as c:
            nodes._put(c, nodes.RUN_PREFIX + "r1", nodes.run(hub.board, "r1") | {"state": "ended"}, "test", 0)
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    before = nodes.run(hub.board, "r1")
    v = view(hub, "r1", attempt)
    said = {"wrong-attempt": "not the one named", "wrong-attempt-after-a-persons-release": "not the one named",
            "ordinary-run": "ordinary run",
            "released-by-its-node": "its node has already released", "ended-unreleased": "unusable",
            "no-such-run": "no such run", "malformed-attempt": "unusable"}[case]
    assert said in v["refused"] and v["released_by_person"] is None
    with pytest.raises(NotFound if case == "no-such-run" else Conflict):
        let_go(hub, "r1", attempt, seen=v["seen"], despite=True)
    assert nodes.run(hub.board, "r1") == before


def test_c3_2c_c_recent_contact_is_refused_unless_the_person_says_they_fenced_it_anyway(hub):
    """The hub heard from the node within NODE_LOST_SECONDS: refused (the node may still be running); with the
    person's recent-contact statement it is released, and the record says the statement was given."""
    owned(hub)
    nodes.hello(hub.board, hub.p["laptop"], [], ["grok"], 1)
    hub.clock.advance(30)
    v = view(hub, "r1")
    assert v["contact_recent"] is True and int(v["node_silent_seconds"]) == 30
    with pytest.raises(Conflict):
        let_go(hub, "r1", seen=v["seen"])
    assert "person_release" not in nodes.run(hub.board, "r1")
    got = let_go(hub, "r1", seen=v["seen"], despite=True)["record"]
    assert got["person_release"]["despite_recent_contact"] is True and run_attempts.by_person(got)


HELD = [{"launch": "c" * 32, "run": "r1", "attempt": A}]


def test_c3_2c_c_a_run_its_nodes_latest_hello_holds_needs_the_recent_contact_statement_whatever_its_age(
        hub, monkeypatch, capsys):
    """(The independent review of 46d9e19, nit 3b) The node's latest hello lists THIS run in `held_runs`: it was alive and
    holding it. However old that hello, the view says so on a line of its own and the release is refused (409) unless the
    person gives the recent-contact statement; given, the stored release says the node held it."""
    owned(hub)
    nodes.hello(hub.board, hub.p["laptop"], [], ["grok"], 1, held_runs=HELD)
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 3600)
    v = view(hub, "r1")
    assert v["held_by_node"] == ["c" * 32] and v["contact_recent"] is False and v["refused"] is None
    with pytest.raises(Conflict) as e:
        let_go(hub, "r1", seen=v["seen"])
    assert "holds this run" in str(e.value) and "person_release" not in nodes.run(hub.board, "r1")
    monkeypatch.setattr(cli, "Settings", type("S", (), {"load": staticmethod(lambda: hub.settings)}))
    monkeypatch.setattr(cli, "Board", lambda settings: hub.board)
    monkeypatch.setenv("BOARD_TOKEN", hub.tokens["human"])
    with pytest.raises(SystemExit):
        cli.main(["dispatch", "release-attempt", "r1", A])
    assert f"its node's latest hello says it HOLDS this run (launch {'c' * 32})" in capsys.readouterr().out
    got = let_go(hub, "r1", seen=v["seen"], despite=True)["record"]["person_release"]
    assert (got["held_by_node"], got["despite_recent_contact"]) == (True, True)


def test_c3_2c_c_the_code_binds_the_nodes_held_runs_even_at_the_same_hello_time(hub):
    """(Nit 3b) A hello that adds THIS run to `held_runs` after the view is a stale confirmation, even should it carry
    the very `last_seen` the view showed: the held launches are in the code themselves."""
    owned(hub)
    t0 = hub.clock.t
    nodes.hello(hub.board, hub.p["laptop"], [], ["grok"], 1)
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    code = view(hub, "r1")["seen"]
    now, hub.clock.t = hub.clock.t, t0
    nodes.hello(hub.board, hub.p["laptop"], [], ["grok"], 1, held_runs=HELD)    # (the same last_seen as before)
    hub.clock.t = now
    with pytest.raises(Conflict) as e:
        let_go(hub, "r1", seen=code, despite=True)
    assert "has changed since" in str(e.value) and "person_release" not in nodes.run(hub.board, "r1")


@pytest.mark.parametrize("missing", ["fence-statement", "workload-statement", "reason", "reason-with-a-newline",
                                     "reason-too-long", "seen-code", "reason-empty", "reason-only-whitespace"])
def test_c3_2c_c_both_statements_a_reason_and_the_code_are_required(hub, missing):
    owned(hub)
    hub.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    before = nodes.run(hub.board, "r1")
    kw = {"fence-statement": {"fenced": False}, "workload-statement": {"given_up": False}, "reason": {"reason": None},
          "reason-with-a-newline": {"reason": "two\nlines"}, "reason-too-long": {"reason": "x" * 301},
          "seen-code": {"seen": ""}, "reason-empty": {"reason": ""},
          "reason-only-whitespace": {"reason": " \t  "}}[missing]
    with pytest.raises(Invalid):
        let_go(hub, "r1", **kw)
    assert nodes.run(hub.board, "r1") == before


# ---------------------------------------------------------------- the old node, late


@pytest.mark.parametrize("kind", ["running", "running-held", "running-stopping", "ended-released-by-proof",
                                  "ended-released-by-a-person-there", "ended-unscoped"])
def test_c3_2c_c_a_late_report_of_the_old_node_never_unreleases_or_settles_again(nenv, monkeypatch, kind):
    """After the person's release (and the dispatcher's one settlement), the old node comes back and reports that
    attempt, through the API with its own token: every attempt-scoped kind is answered 200 with the COMMITTED record
    (state ended, released by a person), so a `running` answer makes the node ask its attempt to stop (node_runs: an
    `ended` answer is a terminate) and a release is acknowledged (taken from its outbox, never sent again); an unscoped
    one is refused for good (409). Nothing changes: the record, the dispatch record, the one settlement; and the run is
    not listed for that node."""
    calls = counted(nenv, monkeypatch)
    rid, a = gone(nenv)
    committed = let_go(nenv, rid, a)["record"]
    nenv.d.tick()
    settled = drec(nenv, rid)
    body = {"running": {"state": "running", "pid": None, "attempt": a},
            "running-held": {"state": "running", "attempt": a, "disposition": "held", "reason": "a person's"},
            "running-stopping": {"state": "running", "attempt": a, "disposition": "stopping", "reason": "proving"},
            "ended-released-by-proof": {"state": "ended", "attempt": a, "disposition": "released", "exit_code": 7,
                                        "go": True, "released_by": "proof"},
            "ended-released-by-a-person-there": {"state": "ended", "attempt": a, "disposition": "released",
                                                 "exit_code": None, "go": True, "released_by": "person"},
            "ended-unscoped": {"state": "ended", "exit_code": 0}}[kind]
    if kind == "ended-unscoped":
        with pytest.raises(Exception) as e:
            nenv.node._call("POST", f"/api/nodes/runs/{rid}", json=body)
        assert e.value.response.status_code == 409
    else:
        answer = nenv.node._call("POST", f"/api/nodes/runs/{rid}", json=body)
        # (The independent review of 46d9e19, nit 4) the committed disposition, never who released it or why
        assert answer == {k: v for k, v in committed.items() if k != "person_release"}
        assert answer["state"] == "ended" and answer["disposition"]["state"] == "released"
        assert answer["disposition"]["by"] == "person" and REASON not in json.dumps(answer)
        assert '"human"' not in json.dumps(answer)
    assert REASON not in json.dumps(nodes.assignments(nenv.board, nenv.p["laptop"]))
    for _ in range(2):
        nenv.d.tick()
    assert nodes.run(nenv.board, rid) == committed and drec(nenv, rid) == settled and len(calls) == 1
    assert listed(nenv) == []


# ---------------------------------------------------------------- the audit: stored, shown, never logged


def test_c3_2c_c_the_reason_is_stored_and_shown_and_never_written_to_a_log_line(nenv, monkeypatch, caplog):
    secret = "SECRET-REASON-TEXT the old mac mini is in a skip"
    caplog.set_level(logging.DEBUG)
    rid, a = gone(nenv)
    let_go(nenv, rid, a, reason=secret)
    for _ in range(2):
        nenv.d.tick()
    assert nodes.run(nenv.board, rid)["person_release"]["reason"] == secret
    [shown] = [r for r in dispatch.list_runs(nenv.board, nenv.p["human"]) if r["run_id"] == rid]
    assert shown["released_by_person"]["reason"] == secret and shown["released_by_person"]["by"] == "human"
    assert secret in cli._fmt_run(shown)
    logged = [r for r in caplog.records if secret in r.getMessage() or secret in repr(r.args)]
    assert logged == []


# ---------------------------------------------------------------- the command


def _cli(nenv, monkeypatch, token: str) -> None:
    monkeypatch.setattr(cli, "Settings", type("S", (), {"load": staticmethod(lambda: nenv.settings)}))
    monkeypatch.setattr(cli, "Board", lambda settings: nenv.board)
    monkeypatch.setenv("BOARD_TOKEN", token)


def test_c3_2c_c_the_command_shows_first_and_releases_only_with_everything_given(nenv, monkeypatch, capsys):
    rid, a = gone(nenv)
    _cli(nenv, monkeypatch, nenv.tokens["human"])
    with pytest.raises(SystemExit) as e:
        cli.main(["dispatch", "release-attempt", rid, a])
    text = capsys.readouterr().out
    assert "not released" in str(e.value.code) and "--i-fenced-the-old-node" in str(e.value.code)
    assert f"attempt {a}" in text and "node laptop" in text and "attempt: running" in text
    code = text.split("code: ")[1].split()[0]
    assert "person_release" not in nodes.run(nenv.board, rid)
    assert "stop mode None" in text
    with pytest.raises(SystemExit) as e:
        cli.main(["dispatch", "release-attempt", rid, a, "--seen", code, "--reason", REASON,
                  "--i-fenced-the-old-node"])
    # (Sol's review of 630d2fc, finding 3) the workload statement is that it is SAFE to release, named as such
    assert str(e.value.code).endswith("--i-confirm-its-workload-is-safe-to-release")
    assert "person_release" not in nodes.run(nenv.board, rid)
    cli.main(["dispatch", "release-attempt", rid, a, "--seen", code, "--reason", REASON, "--i-fenced-the-old-node",
              "--i-confirm-its-workload-is-safe-to-release"])
    assert "released: the dispatcher settles the run once" in capsys.readouterr().out
    assert run_attempts.by_person(nodes.run(nenv.board, rid))
    cli.main(["--json", "dispatch", "release-attempt", rid, a])
    assert json.loads(capsys.readouterr().out)["released_by_person"]["reason"] == REASON
    nenv.d.tick()
    cli.main(["dispatch", "list"])
    assert f"released by a person (human, " in capsys.readouterr().out


@pytest.mark.parametrize("who", ["grok", "laptop"])
def test_c3_2c_c_the_command_refuses_any_token_but_the_humans(nenv, monkeypatch, capsys, who):
    rid, a = gone(nenv)
    token = nenv.node.client.headers["Authorization"].split()[1] if who == "laptop" else nenv.tokens[who]
    _cli(nenv, monkeypatch, token)
    with pytest.raises(SystemExit) as e:
        cli.main(["dispatch", "release-attempt", rid, a, "--seen", "x", "--reason", REASON,
                  "--i-fenced-the-old-node", "--i-confirm-its-workload-is-safe-to-release"])
    assert "not the human" in str(e.value.code)
    assert "person_release" not in nodes.run(nenv.board, rid)
