"""Delivery D3: a parent's result delivery is isolated from the other parents (DESIGN_NOTES_DELIVERY.md, "Delivery D3").
A real hub app on its real database in a fresh temporary directory; reports and listings posted as a node sends them."""
from __future__ import annotations

import json

import pytest

from agent_comms import hosted, hosted_results
from agent_comms.core import Board

from conftest import PROJECT
from test_delivery_d1 import ok, post  # noqa: F401
from test_hosted_sessions import P2, session_env
from test_hosted_tree import TREE, tree_config


@pytest.fixture
def env(tmp_path):
    return session_env(tmp_path, dispatch=TREE, config=tree_config)


def parent(env, project) -> str:
    """A root session its node has opened and whose first turn is over: free for results."""
    env.clock.advance(1.0)
    sid = ok(env.human.post("/api/hosted-sessions", json={"project": project, "message": "first"}))["session"][
        "session_id"]
    ok(post(env, sid, events=[{"kind": "delivered", "message": 1}, {"kind": "turn_started", "message": 1},
                              {"kind": "turn_ended", "message": 1, "ok": True, "text": "r", "answered": True}],
            state="idle", pid=100, resume=False, access="workspace", ceiling="workspace", checkout=str(env.work)))
    return sid


def result(env, pid, text="done") -> str:
    """A child of `pid` whose turn completed: one result waits for `pid`."""
    env.clock.advance(1.0)
    kid = ok(env.human.post(f"/api/hosted-sessions/{pid}/children", json={"message": "go"}))["session"]["session_id"]
    ok(post(env, kid, events=[{"kind": "delivered", "message": 1}, {"kind": "turn_started", "message": 1},
                              {"kind": "turn_ended", "message": 1, "ok": True, "text": text, "answered": True}],
            state="idle", pid=200))
    return kid


def listing(env) -> dict:
    env.clock.advance(1.0)
    return ok(env.laptop.get("/api/nodes/sessions", params={"tree": 1}))


def listed(out: dict, sid: str) -> list[dict]:
    return next((s["messages"] for s in out["sessions"] if s["session_id"] == sid), [])


def results(env, pid) -> list[dict]:
    return hosted_results._results(env.board.conn, pid)


def session(env, sid) -> dict:
    return hosted._session(env.board.conn, sid)


def message(env, sid, n):
    return hosted._get(env.board.conn, hosted._msg_key(sid, n))


def failures(env, pid):
    return hosted_results._failures(env.board.conn, pid)


def two_parents(env) -> tuple[str, str]:
    """Two parents with one result each, in the order delivery looks at them (by id)."""
    a, b = sorted([parent(env, PROJECT), parent(env, P2)])
    result(env, a, "for a")
    result(env, b, "for b")
    return a, b


def fail_reservation_of(monkeypatch, victim: str) -> None:
    """The victim's turn fails AFTER its carrier message and session were written, at its first result row's
    write (its reservation has started)."""
    real = hosted_results._put

    def put(c, key, value, by, now):
        if key.startswith(f"{hosted_results.RESULT_PREFIX}{victim}.") and value.get("state") == "queued":
            raise RuntimeError("disk on fire")
        return real(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)


def fail_eligibility_of(monkeypatch, victim: str) -> None:
    real = hosted_results._free

    def free(r, node, board=None):
        if isinstance(r, dict) and r.get("session_id") == victim:
            raise ValueError("corrupt record")
        return real(r, node, board)
    monkeypatch.setattr(hosted_results, "_free", free)


def assert_delivered(env, pid, out, texts) -> None:
    """`pid` got one carrier, shown in this listing, its results queued in it; its provider then confirms the turn
    and they are delivered."""
    [m] = [m for m in listed(out, pid) if m["kind"] == hosted_results.KIND]
    assert all(t in m["text"] for t in texts)
    assert [(x["state"], x["carrier"]) for x in results(env, pid)] == [("queued", m["n"])] * len(texts)
    ok(post(env, pid, events=[{"kind": "delivered", "message": m["n"]}, {"kind": "turn_started", "message": m["n"]}],
            state="running"))
    assert [x["state"] for x in results(env, pid)] == ["delivered"] * len(texts)


def assert_untouched(env, pid, before_session, texts) -> None:
    """No partial reservation: the record as it was, no carrier message, its results still pending with no carrier
    and no attempt."""
    assert session(env, pid) == before_session
    assert message(env, pid, int(before_session["next_n"])) is None
    assert [(x["state"], x["carrier"], x["attempts"]) for x in results(env, pid)] == [("pending", None, [])] * len(texts)


# ------------------------------------------------------------ one parent's failure never touches another's turn


@pytest.mark.parametrize("victim", ["first", "second"])
def test_a_reservation_that_fails_midway_leaves_no_trace_and_the_other_parent_is_delivered(env, monkeypatch, victim):
    """Parent A's turn fails after its carrier and session writes have started (at its first result row), A looked at
    before B, then after B. A: nothing of the attempt is left; its failure is counted. B: its turn is made in the same
    listing, shown in it, and confirmed by its provider."""
    first, second = two_parents(env)
    text = {first: "for a", second: "for b"}        # (two_parents' texts, by the order delivery looks at them)
    a, b = (first, second) if victim == "first" else (second, first)
    before = session(env, a)
    fail_reservation_of(monkeypatch, a)
    out = listing(env)
    assert_untouched(env, a, before, [text[a]])
    assert listed(out, a) == []
    assert failures(env, a)["count"] == 1 and failures(env, a)["kind"] == "RuntimeError"
    assert failures(env, b) is None
    assert_delivered(env, b, out, [text[b]])


def test_a_parent_whose_eligibility_check_fails_never_keeps_another_due_parent_waiting(env, monkeypatch):
    """A's eligibility check raises (in `due` and in `deliver`) while B is due: B's turn is made and shown in this very
    listing; A's failure is recorded for A alone."""
    a, b = two_parents(env)
    before = session(env, a)
    fail_eligibility_of(monkeypatch, a)
    assert hosted_results.due(env.board, env.board.conn, "laptop")
    out = listing(env)
    assert_untouched(env, a, before, ["for a"])
    assert failures(env, a)["count"] == 1 and failures(env, a)["kind"] == "ValueError"
    assert_delivered(env, b, out, ["for b"])


def test_a_parent_alone_whose_check_raises_is_still_recorded_and_backed_off(env, monkeypatch):
    """Only A waits and its check raises: `due` says due (so the failure is recorded), then A backs off: `due` is
    False until its next try (no hot polling)."""
    a = parent(env, PROJECT)
    result(env, a)
    fail_eligibility_of(monkeypatch, a)
    assert hosted_results.due(env.board, env.board.conn, "laptop")
    listing(env)
    assert failures(env, a)["count"] == 1
    assert not hosted_results.due(env.board, env.board.conn, "laptop")


def test_each_failing_parent_is_said_once_with_the_exception_type_and_never_its_text(env, monkeypatch, caplog):
    """Two parents fail in one listing: each is said (the throttle is per parent, so one failing parent never
    silences another), with the exception's type; never its text."""
    a, b = two_parents(env)
    real = hosted_results._put

    def put(c, key, value, by, now):
        if key.startswith(hosted_results.RESULT_PREFIX) and value.get("state") == "queued":
            raise RuntimeError("secret words from a child")
        return real(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)
    monkeypatch.setattr(hosted_results, "_complained", {})
    with caplog.at_level("WARNING", logger="agent_comms.hosted_results"):
        listing(env)
    lines = [r.getMessage() for r in caplog.records if r.name == "agent_comms.hosted_results"]
    assert sorted(x for x in lines if "could not deliver" in x) == sorted(
        f"hosted sessions: could not deliver a child session's results (parent session {p}): RuntimeError"
        for p in (a, b))
    assert not any("secret words" in x for x in lines) and not any(r.exc_info for r in caplog.records)


# ------------------------------------------------------------ the backoff: bounded, durable, and A's alone


def test_the_backoff_doubles_to_its_cap_survives_a_restart_and_ends_in_results_kept_for_the_human(env, monkeypatch):
    """A keeps failing. Each failure is counted on its outbox; the next try waits 5 s doubled per failure, at most
    600 s; listings in between do not try A (the count does not move); a restart (a new Board on the same database)
    keeps the count and the wait. At the tenth failure A's waiting results are kept `undelivered`, with the reason, and
    shown to the human with the child's reply; nothing waits for A any more, so nothing is tried. Meanwhile B, made
    during A's cooldown, is delivered at once."""
    a = parent(env, PROJECT)
    result(env, a, "for a")
    fail_reservation_of(monkeypatch, a)
    b = None
    waits = []
    for k in range(1, hosted_results.FAILURES_MAX):
        listing(env)
        f = failures(env, a)
        assert f["count"] == k, k
        waits.append(f["next_at"] - f["at"])
        assert waits[-1] == min(hosted_results.RETRY_BASE_SECONDS * 2 ** (k - 1), hosted_results.RETRY_MAX_SECONDS)
        listing(env)
        assert failures(env, a)["count"] == k, "not tried again before its time"
        assert "tries again in about" in hosted_results.waiting_because(env.board, env.board.conn, results(env, a)[0])
        if k == 3:
            env.board = Board(env.settings, clock=env.clock)      # the hub restarts
            env.app = __import__("agent_comms.api", fromlist=["create_app"]).create_app(env.board)
            from test_hosted_sessions import client
            env.laptop, env.human = client(env, "laptop"), client(env, "human")
            assert failures(env, a)["count"] == 3 and hosted_results._cooling(env.board.conn, a, env.clock.t)
        if k == 4:
            b = parent(env, P2)
            result(env, b, "for b")
            out = listing(env)
            assert failures(env, b) is None
            assert_delivered(env, b, out, ["for b"])
            assert failures(env, a)["count"] == 4
        env.clock.t = f["next_at"]
    assert waits[-1] == hosted_results.RETRY_MAX_SECONDS and len(waits) == hosted_results.FAILURES_MAX - 1
    listing(env)                                    # the tenth
    [x] = results(env, a)
    assert x["state"] == "undelivered" and x["text"] == "for a"
    assert x["why"] == hosted_results.EXHAUSTED.format(count=hosted_results.FAILURES_MAX, kind="RuntimeError")
    # (round 4) the terminal state is the boundary, stopping that result only; the retry count starts afresh
    s = hosted._get(env.board.conn, hosted_results.OUTBOX_PREFIX + a)["stopped"]
    assert (s["results"], s["count"], s["kind"], s["at"]) == ([1], hosted_results.FAILURES_MAX, "RuntimeError",
                                                             env.clock.t)
    assert failures(env, a) is None and not hosted_results.due(env.board, env.board.conn, "laptop")
    shown = ok(env.human.get(f"/api/hosted-sessions/{a}"))["results"]
    assert shown[0]["state"] == "undelivered" and shown[0]["why"] == x["why"] and shown[0]["text"] == "for a"
    assert sum(waits) < 3600, "about 37 minutes from the first failure to the last"


def test_success_after_a_failure_clears_the_count(env, monkeypatch):
    a = parent(env, PROJECT)
    result(env, a, "one")
    fail_reservation_of(monkeypatch, a)
    listing(env)
    assert failures(env, a)["count"] == 1
    monkeypatch.undo()
    env.clock.t = failures(env, a)["next_at"]
    out = listing(env)
    assert_delivered(env, a, out, ["one"])
    assert failures(env, a) is None and "failures" not in hosted._get(env.board.conn, hosted_results.OUTBOX_PREFIX + a)


def exhaust(env, a) -> int:
    """Listings, each at A's next try, until A's tenth failure (its pending results stopped, its count cleared).
    Returns the listings it took."""
    before = hosted_results.stopped(env.board.conn, a)
    for k in range(1, hosted_results.FAILURES_MAX + 1):
        listing(env)
        f = failures(env, a)
        if f is None and hosted_results.stopped(env.board.conn, a) - before:
            return k
        env.clock.t = f["next_at"]
    raise AssertionError("not exhausted")


def test_a_new_result_after_exhaustion_starts_the_count_again_and_is_delivered(env, monkeypatch):
    a = parent(env, PROJECT)
    result(env, a, "one")
    fail_reservation_of(monkeypatch, a)
    exhaust(env, a)
    assert [x["state"] for x in results(env, a)] == ["undelivered"]
    monkeypatch.undo()
    env.node.hello()                                # (37 minutes on: the node says it is there again)
    result(env, a, "two")
    assert failures(env, a) is None, "a fresh cycle"
    out = listing(env)
    assert_delivered_some(env, a, out, ["two"])


def assert_delivered_some(env, pid, out, texts) -> None:
    [m] = [m for m in listed(out, pid) if m["kind"] == hosted_results.KIND]
    assert all(t in m["text"] for t in texts)
    assert sorted(x["n"] for x in results(env, pid) if x["state"] == "queued" and x["carrier"] == m["n"]) == [
        x["n"] for x in results(env, pid) if x.get("text") in texts]


def test_a_new_result_during_the_cooldown_keeps_the_backoff_and_the_first_result_still_reaches_the_cap(
        env, monkeypatch):
    """(Review round 1, finding 1) A new result for A arrives while A backs off: A's count and next try stand (the
    outbox it writes keeps them), and A's results reach the cap after FAILURES_MAX failures in all, not more."""
    a = parent(env, PROJECT)
    result(env, a, "one")
    fail_reservation_of(monkeypatch, a)
    listing(env)
    listing(env)                                    # (A cooling: not tried)
    before = failures(env, a)
    assert before["count"] == 1
    result(env, a, "two")
    assert failures(env, a) == before, "the new result kept the backoff"
    env.clock.t = before["next_at"]
    assert 1 + exhaust(env, a) == hosted_results.FAILURES_MAX
    assert [x["state"] for x in results(env, a)] == ["undelivered", "undelivered"]


@pytest.mark.parametrize("ordered", ["cooldown lookup", "after success"])
def test_a_parent_local_lookup_failure_after_another_parent_reserved_never_undoes_that_reservation(
        env, monkeypatch, ordered):
    """(Review round 1, finding 2) B, looked at first, reserves its carrier; then A's own lookup fails: its cooldown
    check, or the clearing of its earlier failures after its turn was made. B's turn stands, listed and confirmed;
    A's failure is A's alone (its partial turn undone)."""
    first, second = two_parents(env)
    b, a = first, second
    text = {first: "for a", second: "for b"}
    if ordered == "cooldown lookup":
        real = hosted_results._cooling

        def cooling(conn, pid, now):
            if pid == a:
                raise KeyError("broken read")
            return real(conn, pid, now)
        monkeypatch.setattr(hosted_results, "_cooling", cooling)
    else:
        with hosted.db.write_tx(env.board.conn) as c:          # A failed once before; its next try is due now
            box = hosted_results._box(c, a) | {"failures": {"count": 1, "kind": "RuntimeError", "at": 0.0,
                                                            "next_at": 1.0}}
            hosted._put(c, hosted_results.OUTBOX_PREFIX + a, box, "test", env.clock.t)

        def recovered(c, pid, now):
            raise KeyError("broken write")
        monkeypatch.setattr(hosted_results, "_recovered", recovered)
    before = session(env, a)
    out = listing(env)
    assert_delivered(env, b, out, [text[b]])
    assert_untouched(env, a, before, [text[a]])
    assert failures(env, a)["kind"] == "KeyError"


def test_an_outbox_that_is_not_an_object_never_breaks_a_delivery(env):
    """(Finding 2) A's outbox holds a JSON value that is not an object: reading its failures never raises, and both
    parents' turns are made."""
    a, b = two_parents(env)
    with hosted.db.write_tx(env.board.conn) as c:
        c.execute("UPDATE board_state SET value = '[1]' WHERE key = ?", (hosted_results.OUTBOX_PREFIX + a,))
    assert hosted_results._failures(env.board.conn, a) is None
    out = listing(env)
    assert_delivered(env, a, out, ["for a"])
    assert_delivered(env, b, out, ["for b"])


def test_a_persistent_result_row_write_failure_still_ends_in_a_terminal_state_with_no_hot_retries(env, monkeypatch):
    """(Review round 1, finding 3) Every write of A's result rows fails, the reservation's and the exhaustion's alike.
    At the tenth failure the terminal state is recorded all the same (apart from the rows), so A is never tried
    again: later listings at any time attempt nothing. Its result stays visible, pending with its text, and the human
    is told delivery stopped."""
    a = parent(env, PROJECT)
    result(env, a, "for a")
    real = hosted_results._put

    def put(c, key, value, by, now):
        if key == f"{hosted_results.RESULT_PREFIX}{a}.1":       # (the original result's row: every write fails)
            raise RuntimeError("disk on fire")
        return real(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)
    exhaust(env, a)
    assert failures(env, a) is None and hosted_results.stopped(env.board.conn, a) == {1}
    f = None
    attempts = []
    real_deliver = hosted_results._deliver
    monkeypatch.setattr(hosted_results, "_deliver", lambda c, r, now: (attempts.append(r["session_id"]),
                                                                       real_deliver(c, r, now))[1])
    for _ in range(3):
        env.clock.advance(hosted_results.RETRY_MAX_SECONDS * 2)
        listing(env)
    assert attempts == [] and failures(env, a) == f
    assert not hosted_results.due(env.board, env.board.conn, "laptop")
    [x] = results(env, a)
    assert (x["state"], x["text"]) == ("pending", "for a")
    why = hosted_results.waiting_because(env.board, env.board.conn, x)
    assert "stopped" in why and str(hosted_results.FAILURES_MAX) in why
    # (Review round 2, finding 1) a new result clears the terminal marker and starts a fresh cycle, but the exhausted
    # row stays behind its boundary: visible, never in a turn again; the new result goes on its own
    env.node.hello()
    result(env, a, "newer for a")
    assert failures(env, a) is None
    out = listing(env)
    [m] = [m for m in listed(out, a) if m["kind"] == hosted_results.KIND]
    assert "newer for a" in m["text"] and "for a\n" not in m["text"].replace("newer for a", "")
    old, new = results(env, a)
    assert (old["state"], old["text"], old["carrier"]) == ("pending", "for a", None)
    assert (new["state"], new["carrier"]) == ("queued", m["n"])
    assert "stopped" in hosted_results.waiting_because(env.board, env.board.conn, old)
    ok(post(env, a, events=[{"kind": "delivered", "message": m["n"]}, {"kind": "turn_started", "message": m["n"]},
                            {"kind": "turn_ended", "message": m["n"], "ok": True, "text": "x", "answered": True}],
            state="idle"))
    attempts.clear()
    for _ in range(3):
        env.clock.advance(hosted_results.RETRY_MAX_SECONDS * 2)
        out = listing(env)
        assert not [m for m in listed(out, a) if m["kind"] == hosted_results.KIND]
    assert attempts == [] and not hosted_results.due(env.board, env.board.conn, "laptop"), "the old row: never again"
    assert results(env, a)[0]["state"] == "pending"


def test_a_full_exhausted_backlog_holds_no_place_keeps_no_wake_back_and_a_new_result_goes(env, monkeypatch):
    """(Review round 3) MAX_WAITING results (3 here) wait for A; every write of their rows fails, through exhaustion,
    so they stay pending. They are kept with their payloads, but they hold no place: once writes recover, the next
    result is made `pending` (not undelivered for a full backlog) and goes in a turn of its own; and they keep no wake
    back (`waiting`), no subtree open (`outstanding`), and are not offered to A's caller as coming."""
    from agent_comms import hosted_spawn
    monkeypatch.setattr(hosted_results, "MAX_WAITING", 3)
    a = parent(env, PROJECT)
    old_kids = [result(env, a, f"old {i}") for i in range(3)]
    old = {f"{hosted_results.RESULT_PREFIX}{a}.{k}" for k in (1, 2, 3)}
    real = hosted_results._put

    def put(c, key, value, by, now):
        if key in old:
            raise RuntimeError("disk on fire")
        return real(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)
    exhaust(env, a)
    assert [x["state"] for x in results(env, a)] == ["pending"] * 3
    assert hosted_results.stopped(env.board.conn, a) == {1, 2, 3}
    assert not hosted_results.waiting(env.board, env.board.conn, a), "no wake is kept back by them"
    assert not hosted_results.outstanding(env.board.conn, a), "no subtree is kept open by them"
    assert hosted.carried_copy(env.board.conn, hosted._session(env.board.conn, old_kids[0]), 1) == "kept", \
        "their reply is kept here, not going to the parent"
    monkeypatch.setattr(hosted_results, "_put", real)          # writes recover
    env.node.hello()
    kid = result(env, a, "new")
    new = results(env, a)[-1]
    assert (new["state"], new["n"]) == ("pending", 4), "the full backlog of stopped results held no place"
    assert hosted_results.waiting(env.board, env.board.conn, a) and hosted_results.outstanding(env.board.conn, a)
    view = hosted_spawn._child_view(env.board.conn, hosted._session(env.board.conn, kid), a, env.board)
    assert view["results_waiting"] == [4]
    gone = hosted_spawn._child_view(env.board.conn, hosted._session(env.board.conn, old_kids[0]), a, env.board)
    assert gone["results_waiting"] == [], "a stopped result is not offered to the caller as coming"
    assert "stopped" in gone["results_waiting_because"]["1"], "... but stays visible, with why"
    out = listing(env)
    [m] = [m for m in listed(out, a) if m["kind"] == hosted_results.KIND]
    assert "new" in m["text"] and not any(f"old {i}" in m["text"] for i in range(3))
    shown = ok(env.human.get(f"/api/hosted-sessions/{a}"))["results"]
    assert [x["state"] for x in shown[:3]] == ["pending"] * 3
    assert all("stopped" in x["waiting_because"] for x in shown[:3]), "kept, visible, said why"


def test_a_result_queued_in_an_unconfirmed_carrier_at_exhaustion_keeps_its_one_marked_repeat(env, monkeypatch):
    """(Rounds 3 and 4) Result 1 is in A's carrier, unconfirmed; result 2 waits; A's eligibility check fails until
    exhaustion (stopped: result 2 only). The carrier then settles without confirmation: result 1 goes back to pending
    and is sent once more, on its own, marked as a possible repeat (exhaustion stopped result 2, not the parent: no
    other result is needed); result 2 never goes again."""
    a = parent(env, PROJECT)
    result(env, a, "one")
    out = listing(env)
    [m1] = [m for m in listed(out, a) if m["kind"] == hosted_results.KIND]
    result(env, a, "two")
    fail_eligibility_of(monkeypatch, a)
    exhaust(env, a)
    assert hosted_results.stopped(env.board.conn, a) == {2}
    monkeypatch.undo()
    env.node.hello()
    ok(post(env, a, events=[{"kind": "turn_ended", "message": m1["n"], "ok": False, "detail": "timed out after 1s",
                             "delivered": False}], state="idle"))
    # (result 2, exhausted, was kept undelivered: its row could be written)
    assert [(x["n"], x["state"], x["attempts"]) for x in results(env, a)] == [(1, "pending", [m1["n"]]),
                                                                              (2, "undelivered", [])]
    assert hosted_results.due(env.board, env.board.conn, "laptop"), "the repeat is due on its own"
    out = listing(env)
    [m2] = [m for m in listed(out, a) if m["kind"] == hosted_results.KIND]
    assert m2["text"].count("This may repeat result 1") == 1 and "\ntwo\n" not in m2["text"]
    assert [x["state"] for x in results(env, a)] == ["queued", "undelivered"]


def test_repeated_exhaustion_keeps_stopped_results_within_the_retention_cap(env, monkeypatch):
    """(Review round 4, finding 2) New results are made (inserts succeed) but every UPDATE of A's result rows fails,
    so each cycle ends in exhaustion with the result left pending, stopped. Over six cycles with MAX_KEPT at 4, the
    stopped rows are retained and dropped as undelivered ones are: never more than MAX_KEPT rows, each drop counted
    on the outbox, the stopped ids only ever those of rows still there, and every stopped row listed with its reply."""
    monkeypatch.setattr(hosted_results, "MAX_KEPT", 4)
    a = parent(env, PROJECT)
    real = hosted_results._put

    def put(c, key, value, by, now):
        if key.startswith(f"{hosted_results.RESULT_PREFIX}{a}.") and value.get("state") != "pending":
            raise RuntimeError("disk on fire")
        return real(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)
    kid = None
    for cycle in range(6):
        env.node.hello()
        if kid is None:
            kid = result(env, a, "cycle 0")             # (one child; each of its turns is a new result)
        else:
            ok(env.human.post(f"/api/hosted-sessions/{kid}/messages", json={"message": "again"}))
            n = cycle + 1
            ok(post(env, kid, events=[{"kind": "delivered", "message": n}, {"kind": "turn_started", "message": n},
                                      {"kind": "turn_ended", "message": n, "ok": True, "text": f"cycle {cycle}",
                                       "answered": True}], state="idle", pid=200))
        assert hosted_results.stopped(env.board.conn, a) <= {x["n"] for x in results(env, a)}, \
            "a dropped stopped row's id left the boundary with it"
        assert exhaust(env, a) == hosted_results.FAILURES_MAX, "each cycle starts afresh: all its attempts"
        rows = results(env, a)
        assert len(rows) <= hosted_results.MAX_KEPT, cycle
        assert all(x["state"] == "pending" for x in rows)
        assert hosted_results.stopped(env.board.conn, a) == {x["n"] for x in rows}, "ids only of rows still there"
    box = hosted._get(env.board.conn, hosted_results.OUTBOX_PREFIX + a)
    assert box["dropped"]["count"] == 6 - hosted_results.MAX_KEPT
    assert [x["text"] for x in results(env, a)] == [f"cycle {k}" for k in range(2, 6)]
    shown = ok(env.human.get(f"/api/hosted-sessions/{a}"))["results"]
    assert sorted(x["text"] for x in shown) == [f"cycle {k}" for k in range(2, 6)], "listed with the reply"


def test_an_old_stopped_result_is_listed_like_an_undelivered_one(env, monkeypatch):
    """(Round 4, the neighbouring path) `show` lists the SHOW_RESULTS most recent results and every undelivered one:
    a stopped result older than those is listed too, with its reply."""
    monkeypatch.setattr(hosted_results, "SHOW_RESULTS", 1)
    a = parent(env, PROJECT)
    result(env, a, "old")
    real = hosted_results._put

    def put(c, key, value, by, now):
        if key == f"{hosted_results.RESULT_PREFIX}{a}.1":
            raise RuntimeError("disk on fire")
        return real(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)
    exhaust(env, a)
    monkeypatch.setattr(hosted_results, "_put", real)
    env.node.hello()
    result(env, a, "new")
    listed, _ = hosted_results.view(env.board.conn, a, env.board)
    assert [(x["n"], x.get("text")) for x in listed] == [(1, "old"), (2, None)]


def test_a_parent_with_only_stopped_results_is_never_checked_while_a_sibling_is_delivered(env, monkeypatch):
    """(Review round 5) A's result is stopped (its row could not be rewritten) and A's eligibility check would still
    raise. B, due, takes the listing's write transaction: B is delivered; A's eligibility check is never called and
    A's retry state stays clear, listing after listing."""
    first, second = sorted([parent(env, PROJECT), parent(env, P2)])
    a, b = first, second                            # (A looked at first)
    result(env, a, "for a")
    real_put = hosted_results._put

    def put(c, key, value, by, now):
        if key == f"{hosted_results.RESULT_PREFIX}{a}.1":
            raise RuntimeError("disk on fire")
        return real_put(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)
    exhaust(env, a)
    assert hosted_results.stopped(env.board.conn, a) == {1} and results(env, a)[0]["state"] == "pending"
    checked = []
    real_free = hosted_results._free

    def free(r, node, board=None):
        if isinstance(r, dict) and r.get("session_id") == a:
            checked.append(a)
            raise ValueError("corrupt record")
        return real_free(r, node, board)
    monkeypatch.setattr(hosted_results, "_free", free)
    for k in range(3):
        env.clock.advance(hosted_results.RETRY_MAX_SECONDS * 2)
        env.node.hello()
        result(env, b, f"for b {k}")
        out = listing(env)                          # (B due: the write transaction, and `deliver`, run)
        [m] = [m for m in listed(out, b) if m["kind"] == hosted_results.KIND]
        assert f"for b {k}" in m["text"]
        ok(post(env, b, events=[{"kind": "delivered", "message": m["n"]}, {"kind": "turn_started", "message": m["n"]},
                                {"kind": "turn_ended", "message": m["n"], "ok": True, "text": "x", "answered": True}],
                state="idle"))
        assert checked == [] and failures(env, a) is None, "A is never checked, and no retry cycle starts for it"
    assert [x["state"] for x in results(env, b)] == ["delivered"] * 3


def bad_run_record(env, present: bool) -> None:
    """A dispatcher run record every parent's check reads (dispatch.occupied_run_dirs): its directory makes realpath
    raise (an embedded NUL)."""
    with hosted.db.write_tx(env.board.conn) as c:
        if present:
            hosted._put(c, "dispatch.run.zz", {"run_id": "zz", "status": "running", "cwd": "/x\u0000y"}, "test",
                        env.clock.t)
        else:
            c.execute("DELETE FROM board_state WHERE key = 'dispatch.run.zz'")


def test_a_shared_dispatcher_read_failure_costs_no_parent_an_attempt_and_the_results_go_once_it_clears(env):
    """(Pre-merge review, S1; the reviewer's reproduction) The dispatcher's run records, which every parent's
    eligibility check reads, cannot be read. Over ten listings 600 s apart no parent is counted a failure: both stay
    pending (busy, as `_checkout_busy` treats an unreadable record), nothing is stopped, and a person sees them wait
    for the checkout. Once the record is gone, both are delivered."""
    a, b = two_parents(env)
    bad_run_record(env, True)
    for _ in range(10):
        env.clock.advance(hosted_results.RETRY_MAX_SECONDS)
        out = listing(env)
        assert not [m for p in (a, b) for m in listed(out, p) if m["kind"] == hosted_results.KIND]
    for p in (a, b):
        assert failures(env, p) is None and hosted_results.stopped(env.board.conn, p) == set()
        [x] = results(env, p)
        assert x["state"] == "pending"
        assert "dispatched run" in hosted_results.waiting_because(env.board, env.board.conn, x)
    bad_run_record(env, False)
    out = listing(env)
    assert_delivered(env, a, out, ["for a"])
    assert_delivered(env, b, out, ["for b"])


def test_a_store_error_while_a_turn_is_made_costs_no_parent_an_attempt(env, monkeypatch):
    """(S1, the inventory) A failure of the database itself (an sqlite3 error, here on every result row's write) is
    shared, not a parent's: each parent's partial turn is undone, none is counted a failure, nothing is stopped, and
    once the store works again both are delivered."""
    import sqlite3
    a, b = two_parents(env)
    real = hosted_results._put

    def put(c, key, value, by, now):
        if key.startswith(hosted_results.RESULT_PREFIX) and value.get("state") == "queued":
            e = sqlite3.OperationalError("disk I/O error")
            e.sqlite_errorcode, e.sqlite_errorname = 10, "SQLITE_IOERR"    # (as SQLite reports an I/O error)
            raise e
        return real(c, key, value, by, now)
    monkeypatch.setattr(hosted_results, "_put", put)
    for _ in range(hosted_results.FAILURES_MAX + 1):
        env.clock.advance(hosted_results.RETRY_MAX_SECONDS)
        listing(env)
    for p in (a, b):
        assert failures(env, p) is None and hosted_results.stopped(env.board.conn, p) == set()
        assert [x["state"] for x in results(env, p)] == ["pending"]
    monkeypatch.setattr(hosted_results, "_put", real)
    out = listing(env)
    assert_delivered(env, a, out, ["for a"])
    assert_delivered(env, b, out, ["for b"])


def test_a_real_constraint_failure_scoped_to_one_parent_is_that_parents_and_reaches_the_cap(env):
    """(Pre-merge review round 2, finding 1) A real SQLite constraint failure that only A's rows meet (a trigger
    refusing A's new messages, RAISE(ABORT): SQLITE_CONSTRAINT) is A's failure, not the store's: A is counted and
    reaches the cap (its result stopped), while B is delivered in the first listing."""
    a, b = two_parents(env)
    env.board.conn.execute(f"""CREATE TRIGGER d3_refuse_a BEFORE INSERT ON board_state
                               WHEN NEW.key LIKE 'host.msg.{a}.%'
                               BEGIN SELECT RAISE(ABORT, 'refused for this parent'); END""")
    out = listing(env)
    assert failures(env, a)["count"] == 1 and failures(env, a)["kind"] == "IntegrityError"
    assert_delivered(env, b, out, ["for b"])
    env.clock.t = failures(env, a)["next_at"]
    assert 1 + exhaust(env, a) == hosted_results.FAILURES_MAX
    assert hosted_results.stopped(env.board.conn, a) == {1}


def test_a_parent_local_path_failure_in_the_checkout_check_is_that_parents_and_reaches_the_cap(env, monkeypatch):
    """(Pre-merge review round 2, finding 2) Resolving A's OWN run directory fails (its project's path), while the
    dispatcher's shared records read fine: that is A's failure, not a busy checkout. A is counted and reaches the
    cap; B is delivered; and `show` does not fail on A meanwhile."""
    from agent_comms import hosted_wake
    a, b = two_parents(env)
    broken = session(env, a)["project"]
    real = hosted_wake._run_dir

    def run_dir(board, project):
        if project == broken:
            raise ValueError("embedded null byte")
        return real(board, project)
    monkeypatch.setattr(hosted_wake, "_run_dir", run_dir)
    [x] = results(env, a)
    assert hosted_results.waiting_because(env.board, env.board.conn, x)          # (no exception)
    out = listing(env)
    assert failures(env, a)["count"] == 1 and failures(env, a)["kind"] == "ValueError"
    assert_delivered(env, b, out, ["for b"])
    env.clock.t = failures(env, a)["next_at"]
    assert 1 + exhaust(env, a) == hosted_results.FAILURES_MAX
    assert hosted_results.stopped(env.board.conn, a) == {1}


def test_a_claimed_result_leaves_no_failure_count_for_the_next_result(env, monkeypatch):
    """(Pre-merge review, S2; the reviewer's reproduction) A fails nine times; its result is then claimed. A new
    result for A starts a fresh cycle: while A is merely busy no failure count is shown for it, and once A is free
    one more failure is the first of a new count, not the tenth (its result stays pending)."""
    a = parent(env, PROJECT)
    result(env, a, "one")
    fail_reservation_of(monkeypatch, a)
    for _ in range(hosted_results.FAILURES_MAX - 1):
        listing(env)
        env.clock.t = failures(env, a)["next_at"]
    assert failures(env, a)["count"] == hosted_results.FAILURES_MAX - 1
    assert hosted_results.claim(env.board, a, "test")["state"] == "claimed"
    env.node.hello()
    ok(env.human.post(f"/api/hosted-sessions/{a}/messages", json={"message": "busy"}))
    listing(env)                                    # (A's message is shown: A is busy)
    ok(post(env, a, events=[{"kind": "delivered", "message": 2}, {"kind": "turn_started", "message": 2}],
            state="running"))
    result(env, a, "two")
    two = results(env, a)[-1]
    assert failures(env, a) is None, "a new result: a fresh cycle"
    assert "failed" not in hosted_results.waiting_because(env.board, env.board.conn, two), "no stale count shown"
    ok(post(env, a, events=[{"kind": "turn_ended", "message": 2, "ok": True, "text": "x", "answered": True}],
            state="idle"))
    listing(env)                                    # (A free: the reservation fails once)
    assert failures(env, a)["count"] == 1 and results(env, a)[-1]["state"] == "pending"
    assert hosted_results.stopped(env.board.conn, a) == set()


def test_no_line_says_a_turn_was_made_when_its_savepoint_undid_it(env, monkeypatch, caplog):
    """(Pre-merge review N3) A's turn is made, then clearing its earlier failures raises: the turn is undone, and no
    log line says it carries results. B's turn stands and its line is there."""
    a, b = two_parents(env)
    with hosted.db.write_tx(env.board.conn) as c:
        box = hosted_results._box(c, a) | {"failures": {"count": 1, "kind": "RuntimeError", "at": 0.0, "next_at": 1.0}}
        hosted._put(c, hosted_results.OUTBOX_PREFIX + a, box, "test", env.clock.t)

    def recovered(c, pid, now):
        raise KeyError("broken write")
    monkeypatch.setattr(hosted_results, "_recovered", recovered)
    with caplog.at_level("INFO", logger="agent_comms.hosted_results"):
        out = listing(env)
    lines = [r.getMessage() for r in caplog.records if "carries" in r.getMessage()]
    assert lines == [f"session {b}: message 2 carries 1 result(s) of its child sessions"], lines
    assert listed(out, a) == []


def test_a_persistent_failure_of_the_retry_lookup_is_still_recorded_and_backed_off(env, monkeypatch):
    """(Review round 2, finding 2) `_failures` raises every time for A (here, where A's turn is made and its earlier
    failures would be cleared). The failure is recorded from the outbox already read, and the cooldown honoured from
    it: A is not tried again before its next try, at every listing; B goes on."""
    a, b = two_parents(env)
    real = hosted_results._failures

    def failures_raising(conn, pid):
        if pid == a:
            raise LookupError("broken lookup")
        return real(conn, pid)
    monkeypatch.setattr(hosted_results, "_failures", failures_raising)
    tried = []
    real_deliver = hosted_results._deliver
    monkeypatch.setattr(hosted_results, "_deliver", lambda c, r, now: (tried.append(r["session_id"]),
                                                                       real_deliver(c, r, now))[1])
    out = listing(env)
    assert_delivered(env, b, out, ["for b"])
    f = real(env.board.conn, a)
    assert (f["count"], f["kind"]) == (1, "LookupError") and tried.count(a) == 1
    for _ in range(3):
        listing(env)
    assert tried.count(a) == 1 and real(env.board.conn, a)["count"] == 1, "not tried at every listing"
    env.clock.t = f["next_at"]
    listing(env)
    assert tried.count(a) == 2 and real(env.board.conn, a)["count"] == 2


# ------------------------------------------------------------ busy, closed, ambiguous


def test_results_for_a_busy_parent_wait_without_cost_and_go_in_order_once_it_is_free(env):
    """B is busy (a turn in flight) while two results are made for it: listings make no turn for it, count no
    failure and no attempt. Once its turn ends, one turn carries both, oldest first."""
    a, b = two_parents(env)
    ok(env.human.post(f"/api/hosted-sessions/{b}/messages", json={"message": "busy"}))
    listing(env)                                    # a's turn is made; b's human message is shown first
    ok(post(env, b, events=[{"kind": "delivered", "message": 2}, {"kind": "turn_started", "message": 2}],
            state="running"))
    result(env, b, "second for b")
    for _ in range(3):
        listing(env)
    assert [(x["state"], x["attempts"]) for x in results(env, b)] == [("pending", []), ("pending", [])]
    assert failures(env, b) is None and session(env, b)["next_n"] == 3
    ok(post(env, b, events=[{"kind": "turn_ended", "message": 2, "ok": True, "text": "x", "answered": True}],
            state="idle"))
    out = listing(env)
    [m] = [m for m in listed(out, b) if m["kind"] == hosted_results.KIND]
    assert m["text"].index("for b") < m["text"].index("second for b")
    assert [x["carrier"] for x in results(env, b)] == [m["n"], m["n"]]


def test_a_parent_that_closes_before_confirmation_keeps_its_results_and_the_other_parent_is_untouched(env):
    a, b = two_parents(env)
    out = listing(env)
    [mb] = [m for m in listed(out, b) if m["kind"] == hosted_results.KIND]
    ok(env.human.post(f"/api/hosted-sessions/{b}/close"))
    ok(post(env, b, events=[{"kind": "ended", "detail": "closed"}]))
    [x] = results(env, b)
    assert x["state"] == "undelivered" and "before the start of the turn that carried it was confirmed" in x["why"]
    assert x["text"] == "for b"
    assert_delivered(env, a, out, ["for a"])
    assert mb["n"] == 2


def test_an_ambiguous_consumption_gives_exactly_one_marked_repeat_while_another_parent_fails(env, monkeypatch):
    """B's turn settles without its provider's confirmation (no start, not answered): its result goes back ONCE and
    is sent again marked as a possible repeat; that second turn unconfirmed too, it is kept undelivered and never
    sent a third time. A fails throughout, and changes none of it."""
    a, b = two_parents(env)
    fail_reservation_of(monkeypatch, a)
    out = listing(env)
    [m1] = [m for m in listed(out, b) if m["kind"] == hosted_results.KIND]
    assert "may repeat" not in m1["text"]
    ok(post(env, b, events=[{"kind": "turn_ended", "message": m1["n"], "ok": False, "detail": "timed out after 1s",
                             "delivered": False}], state="idle"))
    assert [(x["state"], x["attempts"]) for x in results(env, b)] == [("pending", [m1["n"]])]
    env.clock.advance(hosted_results.RETRY_MAX_SECONDS)      # (A's backoff over: it fails again)
    out = listing(env)
    [m2] = [m for m in listed(out, b) if m["kind"] == hosted_results.KIND]
    assert m2["text"].count("This may repeat result") == 1 and f"sent earlier in message {m1['n']}" in m2["text"]
    ok(post(env, b, events=[{"kind": "turn_ended", "message": m2["n"], "ok": False, "detail": "timed out after 1s",
                             "delivered": False}], state="idle"))
    [x] = results(env, b)
    assert x["state"] == "undelivered" and x["attempts"] == [m1["n"], m2["n"]]
    env.clock.advance(hosted_results.RETRY_MAX_SECONDS)
    out = listing(env)
    assert not [m for m in listed(out, b) if m["kind"] == hosted_results.KIND], "never a third time"
    assert failures(env, a)["count"] == 3
    assert [x["state"] for x in results(env, a)] == ["pending"]


# ------------------------------------------------------------ healthy parents: main's


def test_with_healthy_parents_every_listing_and_row_is_mains(tmp_path):
    """tests/fixtures/results_healthy_main.json, recorded on main's delivery code: this checkout's listings and rows
    are the same, byte for byte (D1's `report_id` feature name, D1's one named change to a listing, aside). No
    outbox carries a `failures` record."""
    import golden_results_healthy as g
    ours = json.loads(json.dumps(g.record(tmp_path), sort_keys=True))
    for out in ours["listings"]:
        out["features"] = [f for f in out["features"] if f != "report_id"]
    main = json.loads(g.FIXTURE.read_text())
    assert ours["listings"] == main["listings"]
    assert ours["rows"] == main["rows"]
    assert not any("failures" in v["value"] for k, v in ours["rows"].items()
                   if k.startswith(hosted_results.OUTBOX_PREFIX))
