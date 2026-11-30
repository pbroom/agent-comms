"""Delivery D2b: how long a report is sent automatically, `[dispatch.sessions] report_retry` (the owner's decision of
2026-11-30: "Keep retrying. Same behaviour as today."). The journal's own pins on real files in a fresh temporary
directory, then a real hub and node (tests/test_delivery_d2b.py's harness) for an outage of more than 24 hours."""
from __future__ import annotations

import json

import pytest

from agent_comms import report_journal as rj
from agent_comms.dispatch import SessionsConfig

from test_delivery_d2b import jenv  # noqa: F401
from test_report_journal import A, B, C, applied, clock, ev, file_of, opened, root, take  # noqa: F401

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")

DAY = 24 * 3600.0


def row_of(j, sid):
    return {r["session_id"]: r for r in j.view()["sessions"]}[sid]


# ------------------------------------------------------------ the setting


def test_the_setting_is_keep_by_default_and_takes_one_other_value():
    assert SessionsConfig().report_retry == "keep" == rj.RETRY_KEEP
    assert SessionsConfig.from_dict({"report_retry": "stop_after_24h"}).report_retry == rj.RETRY_STOP
    for bad in ("forever", True, 24):
        with pytest.raises(ValueError):
            SessionsConfig.from_dict({"report_retry": bad})
    assert rj.Journal.__init__.__defaults__[-1] == rj.RETRY_KEEP


# ------------------------------------------------------------ keep: never set aside for age or tries


def test_keep_sends_past_24_hours_and_past_the_tries_cap_with_the_same_id_and_bytes(root, clock, monkeypatch):
    """RETRY_KEEP: a report that is never answered is handed out again and again, past 24 hours from its first send
    and past RETRY_TRIES_MAX tries, always the same id and the same bytes, at the capped backoff; it is never
    quarantined or expired, nor blocked, and its send handle has no deadline. `view` says how long it has waited.
    Once the hub answers it is cleared."""
    monkeypatch.setattr(rj, "RETRY_TRIES_MAX", 3)
    j = opened(root, clock, retry=rj.RETRY_KEEP)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    rid, data = a.report_id, a.data
    assert a.send_by == float("inf")
    for i in range(6):
        d = j.record(a, None if i % 2 else 503)
        assert d.kind == rj.RETRY and d.next_at - clock.t <= rj.RETRY_MAX_SECONDS, (i, d)
        clock.advance(DAY / 4 + 1)
        a = take(j, A)
        assert (a.report_id, a.data) == (rid, data), i
    row = row_of(j, A)
    assert row["report"]["tries"] == 7 > rj.RETRY_TRIES_MAX
    assert row["report"]["quarantined"] is None and row["report"]["expired"] is None and not j.blocked(A)
    assert row["report"]["waiting_seconds"] >= DAY and j.view()["retry"] == rj.RETRY_KEEP
    assert j.record(a, 200, applied(a)).kind == rj.CLEARED


@pytest.mark.parametrize("retry", [rj.RETRY_KEEP, rj.RETRY_STOP])
@pytest.mark.parametrize("status", [409, 400, 404, 422])
def test_a_refusal_is_quarantined_under_both_values(root, clock, retry, status):
    """A definitive refusal (409; 400, 404, 422 with no rung left) is quarantined at once under either value, and
    a journal restored under the other value keeps it quarantined: the setting is about age and tries only."""
    j = opened(root, clock, retry=retry)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    d = j.record(a, status)
    assert d.kind == rj.QUARANTINED and j.blocked(A)
    other = rj.RETRY_STOP if retry == rj.RETRY_KEEP else rj.RETRY_KEEP
    again = opened(root, clock, retry=other)
    assert again.blocked(A) and again.claim(10) == [] and row_of(again, A)["report"]["quarantined"]


@pytest.mark.parametrize("status", [404, 400, 422])
def test_under_stop_a_refusal_answered_past_the_age_keeps_its_own_reason(root, clock, status):
    """(Review of 1abae9d) Under RETRY_STOP a report sent before its 24 hours whose refusal is answered after them
    (no rung to take, no rollback) is quarantined for the refusal itself, never as set aside for its age: a 404
    stays "404", the evidence `forget` takes, and the session's work is forgotten."""
    j = opened(root, clock, retry=rj.RETRY_STOP)
    j.commit(A, [(1, 1, ev(1)), (1, 2, ev(2))])
    a = take(j, A)
    clock.advance(DAY + 1)
    d = j.record(a, status)
    q = json.loads(open(file_of(root, A)).read())["attempt"]["quarantine"]
    assert (d.kind, d.reason, q["reason"], "expiry" in q) == (rj.QUARANTINED, str(status), str(status), False)
    if status == 404:
        assert j.forget(A, rj.UNKNOWN_SESSION) == 2


def test_damage_is_the_same_under_both_values(root, clock):
    j = opened(root, clock, retry=rj.RETRY_KEEP)
    j.commit(A, [(1, 1, ev(1))])
    with open(file_of(root, A), "w") as f:
        f.write("not json\n")
    for retry in (rj.RETRY_KEEP, rj.RETRY_STOP):
        again = opened(root, clock, retry=retry)
        assert again.blocked(A) and again.claim(10) == [] and len(again.view()["damaged"]) == 1


# ------------------------------------------------------------ restored under the other value


def test_work_set_aside_under_stop_sends_again_when_restored_under_keep(root, clock):
    """Written under RETRY_STOP: A's report expired by its age (computed, never written), B's set aside when its
    last answer came past the age (written as a quarantine marked `expiry`), C refused 409. Restored under
    RETRY_KEEP: A and B are sent again, the same ids and bytes; C stays quarantined. B's lifted quarantine is
    durable at its next write."""
    j = opened(root, clock, retry=rj.RETRY_STOP)
    for s in (A, B, C):
        j.commit(s, [(1, 1, ev(1))])
    a, b, c = take(j, A), take(j, B), take(j, C)
    assert j.record(c, 409).kind == rj.QUARANTINED
    j.record(a, None)
    clock.advance(DAY + 1)
    assert j.record(b, None).kind == rj.QUARANTINED
    assert json.loads(open(file_of(root, B)).read())["attempt"]["quarantine"]["expiry"] is True
    assert j.claim(10) == [] and j.blocked(A) and j.blocked(B)
    k = opened(root, clock, retry=rj.RETRY_KEEP)
    assert not k.blocked(A) and not k.blocked(B) and k.blocked(C)
    got = {s: take(k, s) for s in (A, B)}
    assert {s: (x.report_id, x.data) for s, x in got.items()} == {A: (a.report_id, a.data), B: (b.report_id, b.data)}
    assert json.loads(open(file_of(root, B)).read())["attempt"]["quarantine"] is None, "the lift is durable"
    assert all(k.record(x, 200, applied(x)).kind == rj.CLEARED for x in got.values())


def test_under_stop_only_what_was_set_aside_for_age_is_marked_and_sent_again_under_keep(root, clock):
    """Written under RETRY_STOP, three reports set aside as their age passed: A claimed just before 24 hours and
    reserved just after (`resend` writes it aside), B's 422 that the caller judges a rollback answered past the age
    (within its limits it would have paused), C's 400 with no rung answered past the age (a refusal, as within its
    limits). Only A and B are marked `expiry`; restored under RETRY_KEEP they are sent again, C stays quarantined."""
    j = opened(root, clock, retry=rj.RETRY_STOP)
    for s in (A, B, C):
        j.commit(s, [(1, 1, ev(1))])
    a, b, c = take(j, A), take(j, B), take(j, C)
    j.record(a, None)
    clock.advance(DAY - 1)
    [ca] = j.claim(10)
    clock.advance(2)
    assert j.resend(ca) is None
    assert j.record(b, 422, rolled_back=True).kind == rj.QUARANTINED
    assert j.record(c, 400).kind == rj.QUARANTINED
    marks = {s: json.loads(open(file_of(root, s)).read())["attempt"]["quarantine"].get("expiry") for s in (A, B, C)}
    assert marks == {A: True, B: True, C: None}
    k = opened(root, clock, retry=rj.RETRY_KEEP)
    assert (k.blocked(A), k.blocked(B), k.blocked(C)) == (False, False, True)
    assert take(k, A).report_id == a.report_id and take(k, B).report_id == b.report_id


def test_work_older_than_24_hours_under_keep_stops_when_restored_under_stop(root, clock):
    """Written under RETRY_KEEP: A's report still unanswered after more than 24 hours (and still being sent).
    Restored under RETRY_STOP: automatic sending stops at once; the report is shown expired, kept whole (its
    events, its id), and a person may discard it."""
    j = opened(root, clock, retry=rj.RETRY_KEEP)
    j.commit(A, [(1, 1, ev(1)), (1, 2, ev(2))])
    a = take(j, A)
    j.record(a, None)
    clock.advance(DAY + 1)
    a = take(j, A)
    j.record(a, 503)
    clock.advance(rj.RETRY_MAX_SECONDS)
    s = opened(root, clock, retry=rj.RETRY_STOP)
    assert s.claim(10) == [] and s.next_due() is None and s.blocked(A) and s.view()["retry"] == rj.RETRY_STOP
    row = row_of(s, A)
    assert row["report"]["expired"] is not None and row["report"]["quarantined"] is None
    assert row["events"] == 2 and row["report"]["report_id"] == a.report_id
    assert s.discard(A, a.report_id)


# ------------------------------------------------------------ a real hub and node: more than 24 hours down


def outage(env, sid):
    """The hub's report route is unreachable for the session (the node's listing still works): the node's own
    clock moved past 24 hours, a pass after each step."""
    from test_delivery_d2b import jtick, later, wire
    from test_hosted_sessions import children, result, send
    down = [True]
    w = wire(env, lambda m, path, body: "down" if down[0] and path.endswith(sid) else None)
    [child] = children(env)
    from test_hosted_sessions import init
    child.emit(init(sid), result(sid, text="one"))
    jtick(env)                              # (turn 1's end durable; its report fails)
    send(env, sid, "second")
    jtick(env)
    assert child.turns() == ["first", "second"], "the next message goes on: its end was durable"
    child.emit(init(sid), result(sid, text="two"))
    jtick(env)                              # (turn 2's end durable, behind report 1)
    for _ in range(4):
        later(env.node, 8 * 3600)
        jtick(env)
    return w, down


def posts_of(w, sid):
    return [(body.get("report_id"), raw) for path, body, raw in w.posts if path.endswith(sid) and body]


def test_keep_a_report_route_down_for_more_than_24_hours_then_back_delivers_once_in_order(jenv):
    """(The default) More than 24 hours without the hub taking the session's reports: report 1 is sent again at
    every pass, the same id and the same bytes, nothing is quarantined or expired and `view` shows the wait. Once
    the hub is back it is delivered once, then turn 2's events after it, in order: one result per message."""
    from test_delivery_d2b import jtick, later, result_rows
    from test_hosted_sessions import msg, show, start
    sid = start(jenv)["session_id"]
    jtick(jenv)
    d = jenv.node.sessions.delivery
    w, down = outage(jenv, sid)
    [row] = [r for r in d.view()["sessions"] if r["session_id"] == sid]
    rid1 = row["report"]["report_id"]
    assert row["report"]["quarantined"] is None and row["report"]["expired"] is None
    assert row["report"]["waiting_seconds"] >= DAY and row["events"] > row["report"]["events"]
    sent1 = [raw for rid, raw in posts_of(w, sid) if rid == rid1]
    assert len(sent1) >= 5 and len(set(sent1)) == 1, "every try: the same id, the same bytes"
    assert msg(jenv, sid, 1)["state"] != "done"
    down[0] = False
    later(jenv.node, 70)
    jtick(jenv, times=3)
    view = show(jenv, sid)
    assert (msg(jenv, sid, 1)["state"], msg(jenv, sid, 2)["state"], view["turns"], view["reply"]) == \
        ("done", "done", 2, "two")
    assert len(result_rows(jenv, sid)) == 2, "one result per message"
    ids = [rid for rid, _ in posts_of(w, sid)]
    last1 = max(i for i, r in enumerate(ids) if r == rid1)
    assert all(r == rid1 for r in ids[:last1 + 1]) and ids[last1 + 1:], "report 1 first, then what came after it"
    assert set(raw for rid, raw in posts_of(w, sid) if rid == rid1) == set(sent1[:1])
    assert not [r for r in d.view()["sessions"] if r["session_id"] == sid and r.get("report")]


@pytest.fixture
def stop_env(tmp_path):
    from test_delivery_d2b import jconfig
    from test_hosted_sessions import session_env
    return session_env(tmp_path, config=lambda env: jconfig(env, report_retry="stop_after_24h"))


def test_stop_after_24h_the_hubs_404_answered_after_the_cutoff_still_forgets_the_session(stop_env):
    """(Review of 1abae9d) Under stop_after_24h, a report POSTed before its 24 hours is answered with the hub's own
    404 (`report_session_unknown`) only once they have passed. That is still the hub's authoritative word: the
    session's work is replaced by the bounded `forgotten` diagnostic, and it holds no journal report or event."""
    from test_delivery_d2b import jtick, later, sends, turn_ends, wire
    from test_hosted_sessions import start
    env = stop_env
    sid = start(env)["session_id"]
    jtick(env)
    turn_ends(env, sid)
    node = env.node

    def plan(m, path, body):
        if path.endswith(sid) and body and "report_id" in body:
            later(node, DAY + 60)           # (the answer comes back after the cutoff)
            return (404, {"error": "report_session_unknown", "message": "not hosted"})
        return None
    wire(env, plan)
    from test_hosted_sessions import tick
    tick(env)
    sends(env)
    d = node.sessions.delivery
    [row] = [r for r in d.view()["sessions"] if r["session_id"] == sid]
    assert row["events"] == 0 and "report" not in row, row
    assert row["ignored"][-1]["outcome"] == "forgotten" and row["ignored"][-1]["items"]
    assert not d.journal.blocked(sid)
    assert not any(x == sid for x, _ in node.sessions.pending)


def test_stop_after_24h_a_report_route_down_for_more_than_24_hours_stops_sending_and_keeps_it(stop_env):
    """(The other value: as built before the decision) Past 24 hours from report 1's first send, automatic sending
    stops: nothing more is POSTed, even once the hub is back; the report is shown (expired, or set aside at its last
    answer), its events and turn 2's kept whole behind it."""
    from test_delivery_d2b import jtick, later
    from test_hosted_sessions import msg, start
    env = stop_env
    sid = start(env)["session_id"]
    jtick(env)
    d = env.node.sessions.delivery
    assert d.journal.retry == rj.RETRY_STOP
    w, down = outage(env, sid)
    [row] = [r for r in d.view()["sessions"] if r["session_id"] == sid]
    rep = row["report"]
    assert rep["expired"] is not None or (rep["quarantined"] or {}).get("expiry") is True, rep
    assert row["events"] > rep["events"] >= 1, "kept whole, turn 2's events behind it"
    assert d.journal.blocked(sid)
    before = len(posts_of(w, sid))
    down[0] = False
    later(env.node, 70)
    jtick(env, times=3)
    assert len(posts_of(w, sid)) == before, "nothing more sent"
    assert msg(env, sid, 1)["state"] != "done"
