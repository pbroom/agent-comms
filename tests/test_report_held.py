"""(Delivery end to end, F1) A person's view of, and discard for, a report the node's journal holds for a person:
`board report-held` / `board report-discard`, report_held.py, and the delivery's `persons` step
(DESIGN_NOTES_DELIVERY.md "Held reports: a person's view and discard"). A real hub app on its real database and a
real node driven pass by pass (test_delivery_d2b's harness); the hub's 409 is answered by the test's wire."""
from __future__ import annotations

import argparse
import json
import logging
import os
import stat
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from agent_comms import cli, report_held

from conftest import PROJECT
from test_delivery_d2b import jconfig, jtick, restarted, two_sessions, wire  # noqa: F401  (jenv below)
from test_delivery_d2b import jenv  # noqa: F401  (the fixture)
from test_hosted_sessions import children, init, msg, result, show
from test_hosted_tree import senv  # noqa: F401  (the fixture: test_session_restart_hub's world)

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")
ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "agent_comms"
SECRET = "SECRET-REPLY-TEXT"
DISCARDED_409 = "its result was discarded on the node by a person (the report was held: 409)"


def logs(env) -> Path:
    return env.tmp / "laptop-logs"


def held_a(jenv):
    """A's turn ends and its report is answered 409 (the hub holds that id for other bytes); B goes on. Returns
    (a, b, by, refuse): `refuse[0] = False` ends the refusals."""
    a, b, by = two_sessions(jenv)
    refuse = [True]
    wire(jenv, lambda m, path, body: 409 if refuse[0] and path.endswith(a) else None)
    by[a].emit(init(a), result(a, text=SECRET))
    by[b].emit(init(b), result(b, text="for b"))
    jtick(jenv, times=2)
    return a, b, by, refuse


def discard(env, session, report, confirm=True):
    ns = argparse.Namespace(cmd="report-discard", session=session, report=report, confirm_loss=confirm)
    cli._report_held(ns, data_dir=logs(env))


def listing(env, capsys) -> str:
    cli._report_held(argparse.Namespace(cmd="report-held"), data_dir=logs(env))
    return capsys.readouterr().out


def test_a_held_report_is_seen_its_close_waits_and_a_persons_discard_lets_the_session_end(jenv, capsys, caplog):
    a, b, by, refuse = held_a(jenv)
    assert msg(jenv, b, 1)["state"] == "done", "the other session is not held"
    # SEEN: the view the running node publishes, private, no payload
    [h] = report_held.held(logs(jenv))
    assert (h["session_id"], h["reason"], h["expiry"]) == (a, "409", False)
    assert {"kind": "turn_ended", "message": 1} in h["events"] and h["tries"] >= 1 and h["first_at"] > 0
    path = logs(jenv) / report_held.STATUS
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and SECRET not in path.read_text()
    out = listing(jenv, capsys)
    assert a in out and h["report_id"] in out and "held: 409 (refused by the hub)" in out
    assert "turn_ended #1" in out and SECRET not in out
    # A CLOSE MEANWHILE waits behind it (the order within a session is strict), and the agent's root is still taken
    assert jenv.human.post(f"/api/hosted-sessions/{a}/close").status_code == 200
    jtick(jenv, times=3)
    assert show(jenv, a)["state"] != "ended", "the close never gets past the held report by itself"
    [h] = report_held.held(logs(jenv))
    assert {"kind": "ended", "message": None} in h["behind"]
    r = jenv.human.post("/api/hosted-sessions", json={"project": PROJECT, "message": "again"})
    assert r.status_code == 409 and a in r.text
    # DISCARD: refused without --confirm-loss, and for a report that is not that session's held one
    with pytest.raises(SystemExit, match="--confirm-loss"):
        discard(jenv, a, h["report_id"], confirm=False)
    with pytest.raises(SystemExit, match="holds no such report"):
        discard(jenv, a, str(uuid.uuid4()))
    with pytest.raises(SystemExit, match="holds no such report"):
        discard(jenv, b, h["report_id"])
    assert not (logs(jenv) / report_held.REQUESTS).exists() or not os.listdir(logs(jenv) / report_held.REQUESTS)
    refuse[0] = False       # (the hub would take a NEW id; the held one stays refused)
    caplog.set_level(logging.INFO)
    discard(jenv, a, h["report_id"])
    assert "asked:" in capsys.readouterr().out
    jtick(jenv, times=3)
    # the close went through: the hub ended the session; the turn whose result was given up is FAILED, for its true
    # reason (its result discarded on the node by a person, and why it was held), never "session ended"
    assert show(jenv, a)["state"] == "ended"
    m1 = msg(jenv, a, 1)
    assert m1["state"] == "failed" and m1["detail"] == DISCARDED_409, m1
    assert not any(x == a for x, _ in jenv.node.sessions.pending), "the runner's queue lost what was given up"
    assert report_held.held(logs(jenv)) == [] and "no session report is held" in listing(jenv, capsys)
    # visible afterwards: the journal's diagnostic names what was given up and why it was held
    [row] = [r for r in jenv.node.sessions.delivery.view()["sessions"] if r["session_id"] == a]
    d = row["ignored"][-1] if row.get("ignored") else None
    if d is None:   # (the session's file may hold diagnostics only: the status file keeps them as well)
        status = json.loads((logs(jenv) / "report-journal-status.json").read_text())
        [row] = [r for r in status["sessions"] if r["session_id"] == a]
        d = row["ignored"][-1]
    assert d["outcome"] == "discarded" and d["report_id"] == h["report_id"]
    assert {"kind": "turn_ended", "message": 1, "why": "discarded by a person (held: 409)"} in d["items"]
    # logged as a person's discard: the session, the report id, the reason, nothing else
    said = [rec.getMessage() for rec in caplog.records if "discarded at a person's request" in rec.getMessage()]
    assert len(said) == 1 and a in said[0] and h["report_id"] in said[0] and "(409)" in said[0]
    assert all(SECRET not in rec.getMessage() for rec in caplog.records)
    # and the agent starts a new session in that checkout
    r = jenv.human.post("/api/hosted-sessions", json={"project": PROJECT, "message": "again"})
    assert r.status_code == 200, r.text


# ------------------------------------------------------------ (independent review S1) a truthful outcome, in order


def _ends_1(body) -> bool:
    return isinstance(body, dict) and any(e.get("kind") == "turn_ended" and e.get("message") == 1
                                          for e in body.get("events", []) if isinstance(e, dict))


def _open_session_turn2_behind_held_turn1(jenv, plan_kind):
    """A's report carrying turn 1's end is refused 409 (`plan_kind` "refused": by a hub that never applied it;
    "applied": by a hub that applied the first send and then holds that id for other bytes), only that report; turn
    2 then runs and its events wait behind it. Returns (a, by, report id, the wire)."""
    import httpx
    from test_delivery_d2b import Wire
    from test_hosted_sessions import send
    a, b, by = two_sessions(jenv)
    runner = jenv.node.sessions
    state = {"on": True, "rid": None}

    class Hub(Wire):
        def request(self, method, path, **kw):
            body = json.loads(kw["content"]) if method == "POST" and kw.get("content") is not None else None
            if state["on"] and path.endswith(a) and _ends_1(body):
                state["rid"] = state["rid"] or body.get("report_id")
                if plan_kind == "applied" and body.get("report_id") == state["rid"] and not state.get("sent"):
                    state["sent"] = True
                    self.hub.request(method, path, **kw)        # the hub applies the first send...
                return httpx.Response(409, json={"error": "report_conflict", "message": "x"},
                                      request=httpx.Request(method, "http://hub" + path))
            return super().request(method, path, **kw)
    runner.client = Hub(runner.client)
    by[a].emit(init(a), result(a, text="for a"))
    jtick(jenv, times=2)
    send(jenv, a, "second")
    jtick(jenv, times=2)
    by[a].emit(result(a, text="for a, two"))
    jtick(jenv, times=2)
    [h] = report_held.held(logs(jenv))
    assert h["report_id"] == state["rid"] and {"kind": "turn_ended", "message": 2} in h["behind"]
    state["on"] = False
    return a, by, h["report_id"]


def test_a_discard_on_an_open_session_tells_the_hub_the_truth_in_order(jenv, caplog):
    """(Independent review S1) The hub never applied the refused report. After the person's discard the node sends, in
    its place and under a new id, a FAILED end for message 1 with why (its result discarded on the node by a person,
    the report held: 409), then turn 2's events: message 1 `failed` for that reason (never LOST: the node did not
    restart), settled BEFORE message 2, which is `done`; the session's last result and reply are message 2's."""
    a, by, rid = _open_session_turn2_behind_held_turn1(jenv, "refused")
    report_held.ask(logs(jenv), a, rid)
    caplog.set_level(logging.INFO)
    jtick(jenv, times=3)
    m1, m2, s = msg(jenv, a, 1), msg(jenv, a, 2), show(jenv, a)
    assert (m1["state"], m1["detail"]) == ("failed", DISCARDED_409), m1
    assert m2["state"] == "done" and m1["ended_at"] <= m2["ended_at"]
    assert s["reply_for"] == 2 and s["reply"] == "for a, two" and s["last_result"]["message"] == 2
    assert not any("restarted" in r.getMessage() for r in caplog.records)
    receipts = [json.loads(v) for (v,) in jenv.board.conn.execute(
        "SELECT value FROM board_state WHERE key LIKE ?", (f"host.report.{a}.%",))]
    assert rid not in {r["report_id"] for r in receipts}, "the discarded report itself was never sent again"
    assert not [i for r in receipts for i in (r.get("answer") or {}).get("ignored", [])], "nothing ignored"


def test_a_discard_after_a_hub_that_had_applied_the_first_send_settles_nothing_twice(jenv):
    """(Independent review S1) The hub DID apply the report's first send (it then holds that id for other bytes: its
    409). The person discards it; the node's failed end for message 1 reaches a message already settled: the hub
    answers it as ignored (already settled) and the real result stays; turn 2 goes on, done."""
    a, by, rid = _open_session_turn2_behind_held_turn1(jenv, "applied")
    assert msg(jenv, a, 1)["state"] == "done", "the hub applied the first send"
    report_held.ask(logs(jenv), a, rid)
    jtick(jenv, times=3)
    m1, m2 = msg(jenv, a, 1), msg(jenv, a, 2)
    assert m1["state"] == "done" and m1["detail"] != DISCARDED_409, "the real result stays"
    assert m2["state"] == "done"
    receipts = [json.loads(v) for (v,) in jenv.board.conn.execute(
        "SELECT value FROM board_state WHERE key LIKE ?", (f"host.report.{a}.%",))]
    ignored = [i for r in receipts for i in (r.get("answer") or {}).get("ignored", [])]
    assert [(i["kind"], i["message"], i["why"]) for i in ignored] == [("turn_ended", 1, "settled")]


# ------------------------------------------------------------ (Sol's review of 1e1e7ac) a discard and the byte budgets


def _filler(j, sid, start: int, want: int) -> int:
    """Commit events to `sid` (keys from `start`) adding exactly `want` bytes, each at most 700 000. Returns the next
    key."""
    from agent_comms import report_journal as rj
    while want > 0:
        base = len(rj._dumps({"kind": "turn_started", "message": start, "text": ""}))
        size = min(want, 700_000)
        if want - size and want - size < base + 1:
            size -= base + 1        # (leave room for one more whole event)
        ev = {"kind": "turn_started", "message": start, "text": "x" * (size - base)}
        assert len(rj._dumps(ev)) == size
        j.commit(sid, [(1, start, ev)])
        start, want = start + 1, want - size
    return start


def _held_with_small_ends(j, sid, ends: int = 100):
    """`ends` tiny turn ends committed to `sid` (its report, once taken)."""
    j.commit(sid, [(1, n, {"kind": "turn_ended", "message": n}) for n in range(1, ends + 1)])


def _quarantine(j, sid):
    from test_report_journal import take
    a = take(j, sid)
    assert j.record(a, 409, {"error": "report_conflict"}).kind == "quarantined"
    return a


def _bytes_on_disk(root, sid) -> int:
    from agent_comms import report_journal as rj
    rec = json.loads((root / f"{rj._name(sid)}.json").read_text())
    return sum(e["size"] for e in rec["events"])


def test_a_discard_at_the_sessions_byte_limit_succeeds_within_the_stated_allowance(tmp_path):
    """A session at exactly SESSION_EVENT_BYTES_MAX whose held report is 100 tiny turn ends: the discard succeeds (never
    refused for size); the stored record is above the limit by at most 100 x DISCARD_END_MAX_BYTES; the next ordinary
    commit is judged against the real limit (refused)."""
    from agent_comms import report_journal as rj
    from test_report_journal import Clock, opened
    root = tmp_path / "data" / rj.JOURNAL_DIR
    j = opened(root, Clock())
    sid = str(uuid.uuid4())
    _held_with_small_ends(j, sid)
    _filler(j, sid, 1000, rj.SESSION_EVENT_BYTES_MAX - _bytes_on_disk(root, sid))
    assert _bytes_on_disk(root, sid) == rj.SESSION_EVENT_BYTES_MAX
    a = _quarantine(j, sid)
    assert len(json.loads(a.data)["events"]) == 100
    done = j.give_up(sid, a.report_id)
    assert done is not None and done["synced"] and len(done["replacement"]) == 100
    stored = _bytes_on_disk(root, sid)
    assert rj.SESSION_EVENT_BYTES_MAX < stored <= rj.SESSION_EVENT_BYTES_MAX + 100 * rj.DISCARD_END_MAX_BYTES
    with pytest.raises(rj.JournalFull, match="session"):
        j.commit(sid, [(1, 99_999, {"kind": "delivered", "message": 5})])
    again = opened(root, Clock())       # (and the record restores whole: no damage for being over)
    assert not again.view()["damaged"] and again.pending()[0][1][0]["detail"].startswith(rj.DISCARDED_DETAIL)


def test_a_discard_at_the_nodes_byte_limit_succeeds_within_the_stated_allowance(tmp_path):
    """The node at exactly TOTAL_EVENT_BYTES_MAX (other sessions filled), the held session small: the discard succeeds;
    the node's total is above the limit by at most 100 x DISCARD_END_MAX_BYTES; the next ordinary commit, to any
    session, is judged against the real limit (refused)."""
    from agent_comms import report_journal as rj
    from test_report_journal import Clock, opened
    root = tmp_path / "data" / rj.JOURNAL_DIR
    j = opened(root, Clock())
    sid = str(uuid.uuid4())
    _held_with_small_ends(j, sid)
    left = rj.TOTAL_EVENT_BYTES_MAX - j._total_event_bytes()
    while left > 0:
        other = str(uuid.uuid4())
        part = min(left, rj.SESSION_EVENT_BYTES_MAX - 1_000_000)
        _filler(j, other, 1, part)
        left -= part
    assert j._total_event_bytes() == rj.TOTAL_EVENT_BYTES_MAX
    a = _quarantine(j, sid)
    done = j.give_up(sid, a.report_id)
    assert done is not None and len(done["replacement"]) == 100
    total = j._total_event_bytes()
    assert rj.TOTAL_EVENT_BYTES_MAX < total <= rj.TOTAL_EVENT_BYTES_MAX + 100 * rj.DISCARD_END_MAX_BYTES
    with pytest.raises(rj.JournalFull, match="node"):
        j.commit(str(uuid.uuid4()), [(1, 1, {"kind": "delivered", "message": 1})])


def test_what_a_discarded_report_becomes_for_each_kind():
    """(Independent review S1) `_in_place_of`, kind by kind: a turn's end becomes a failed end with the fixed wording
    and why; the result-free facts come again, their kind and message (or node-made detail) only; an approval
    request and anything unknown, nothing. No payload in any of it."""
    from agent_comms import report_journal as rj
    full = {"kind": "turn_ended", "message": 3, "ok": True, "delivered": True, "detail": "x", "text": SECRET,
            "denials": [{"tool": "Bash"}], "meta": {"cost": 1}, "answered": True, "steer": {"outcome": "x"},
            "restarted_by": 4}
    assert rj._in_place_of(full, "409") == {
        "kind": "turn_ended", "message": 3, "ok": False, "delivered": True, "denials": [], "meta": {}, "text": "",
        "detail": "its result was discarded on the node by a person (the report was held: 409)",
        "restarted_by": 4}, "restarted_by is carried (a link between messages); steer and answered are not"
    assert "restarted_by" not in rj._in_place_of({k: v for k, v in full.items() if k != "restarted_by"}, "409")
    # (Sol's review of 1e1e7ac) bounded: the reason is cut, so the replacement (its numbers aside) is within
    # DISCARD_END_MAX_BYTES, whatever the reason
    worst = rj._in_place_of({"kind": "turn_ended", "message": 0, "restarted_by": 0}, "\U0001F600" * 5000)
    assert len(rj._dumps(worst)) == rj.DISCARD_END_MAX_BYTES and len(rj._dumps(worst)) < 3000
    assert rj._in_place_of(full | {"delivered": False}, "409")["delivered"] is False
    assert rj._in_place_of({"kind": "delivered", "message": 3, "x": SECRET}, "409") == {"kind": "delivered",
                                                                                         "message": 3}
    assert rj._in_place_of({"kind": "turn_started", "message": 3}, "409") == {"kind": "turn_started", "message": 3}
    assert rj._in_place_of({"kind": "ended", "detail": "closed by the human"}, "409") == {
        "kind": "ended", "detail": "closed by the human"}
    assert rj._in_place_of({"kind": "worktree_removed"}, "409") == {"kind": "worktree_removed"}
    assert rj._in_place_of({"kind": "approval_requested", "message": 3, "denials": [SECRET]}, "409") is None
    assert rj._in_place_of({"kind": "something_new", "message": 3}, "409") is None


def test_while_nothing_changes_the_view_is_never_rewritten_and_the_command_computes_the_age(jenv, monkeypatch,
                                                                                            capsys):
    """(Independent review S2) The view carries when the report was first sent, never an age: five idle passes, the
    clock a second further each time, publish nothing; `board report-held` computes how long it has waited."""
    from test_delivery_d2b import later
    a, b, by, refuse = held_a(jenv)
    d = jenv.node.sessions.delivery
    d.persons()
    published = []
    monkeypatch.setattr(report_held, "publish", lambda *a: published.append(a))
    for _ in range(5):
        later(jenv.node, 1)
        d.persons()
    assert published == [], "nothing changed, nothing written"
    [h] = report_held.held(logs(jenv))
    monkeypatch.setattr(cli.time, "time", lambda: h["first_at"] + 3700)
    assert "waited 1h01m over" in listing(jenv, capsys)


def test_a_request_that_cannot_be_written_is_said_by_its_type_never_its_path(jenv, monkeypatch):
    """(Independent review N2) An OSError writing the request is said by its type and errno: its message, with the
    path, is not printed."""
    a, b, by, refuse = held_a(jenv)
    [h] = report_held.held(logs(jenv))

    def ask(*_):
        raise PermissionError(13, "Permission denied", str(logs(jenv) / "report-discard" / "x.json"))
    monkeypatch.setattr(report_held, "ask", ask)
    with pytest.raises(SystemExit) as e:
        discard(jenv, a, h["report_id"])
    assert str(e.value) == "not asked: the request could not be written (PermissionError, errno 13)"


def test_the_node_rechecks_a_request_when_it_applies_it(jenv, caplog):
    """A request written past the CLI (any process of this user can): for a report that is not held, for another
    session's held report, or malformed. The node's journal refuses each; nothing is given up."""
    a, b, by, refuse = held_a(jenv)
    [h] = report_held.held(logs(jenv))
    report_held.ask(logs(jenv), b, h["report_id"])           # another session's report
    other = str(uuid.uuid4())
    report_held.ask(logs(jenv), a, other)                     # not A's held report
    (logs(jenv) / report_held.REQUESTS / "junk.json").write_text("{}")
    renamed = json.dumps({"v": report_held.REQUEST_VERSION, "session_id": a, "report_id": h["report_id"]})
    (logs(jenv) / report_held.REQUESTS / f"{uuid.uuid4()}.json").write_text(renamed)     # (not named by its report)
    caplog.set_level(logging.INFO)
    jtick(jenv)
    refused = [rec.getMessage() for rec in caplog.records if "was refused" in rec.getMessage()]
    assert len(refused) == 2, refused
    [still] = report_held.held(logs(jenv))
    assert (still["session_id"], still["report_id"], still["events"]) == (a, h["report_id"], h["events"])
    assert os.listdir(logs(jenv) / report_held.REQUESTS) == [], "every request consumed, none applied"
    assert jenv.node.sessions.delivery.journal.blocked(a)


def test_a_discard_of_a_report_no_longer_held_is_refused_by_the_node(jenv):
    """The view said held; by the time the node reads the request the report is gone (here: discarded already). The
    second request is refused: never a second loss."""
    a, b, by, refuse = held_a(jenv)
    [h] = report_held.held(logs(jenv))
    j = jenv.node.sessions.delivery.journal
    done = j.give_up(a, h["report_id"])
    assert (done["events"], done["reason"], done["synced"]) == (len(h["events"]), "409", True)
    assert j.give_up(a, h["report_id"]) is None and not j.discard(a, h["report_id"])


def test_a_restarted_node_removes_the_old_view_and_requests_and_reads_again(jenv):
    a, b, by, refuse = held_a(jenv)
    [h] = report_held.held(logs(jenv))
    report_held.ask(logs(jenv), a, h["report_id"])
    fresh = restarted(jenv)
    assert not (logs(jenv) / report_held.STATUS).exists(), "the old view is gone"
    assert os.listdir(logs(jenv) / report_held.REQUESTS) == [], "requests made against it are gone, unapplied"
    assert report_held.consuming(logs(jenv)), "the new process reads requests"
    jtick(jenv, node=fresh)
    [again] = report_held.held(logs(jenv))
    assert again["report_id"] == h["report_id"], "still held after the restart, listed again"


def test_with_no_running_node_reading_the_cli_asks_nothing_and_a_request_is_never_read(jenv, capsys):
    a, b, by, refuse = held_a(jenv)
    [h] = report_held.held(logs(jenv))
    jenv.node.sessions.delivery._stop_reading()
    assert not report_held.consuming(logs(jenv))
    assert "discard requests have no reader here now: this view is from a node that has stopped" in listing(jenv,
                                                                                                       capsys)
    with pytest.raises(SystemExit, match="discard requests have no reader"):
        discard(jenv, a, h["report_id"])
    report_held.ask(logs(jenv), a, h["report_id"])     # (written past the CLI)
    jtick(jenv, times=2)
    assert jenv.node.sessions.delivery.journal.blocked(a), "a node that stopped reading applies nothing"
    assert os.listdir(logs(jenv) / report_held.REQUESTS) == [f"{h['report_id']}.json"]


def test_a_report_that_is_only_being_retried_is_not_held(jenv):
    """A 500 is retried by the node itself: nothing for a person, so not listed."""
    a, b, by = two_sessions(jenv)
    wire(jenv, lambda m, path, body: 500 if path.endswith(a) else None)
    by[a].emit(init(a), result(a, text="for a"))
    jtick(jenv, times=2)
    [row] = [r for r in jenv.node.sessions.delivery.journal.view()["sessions"] if r["session_id"] == a]
    assert row["report"]["tries"] >= 1 and not row["report"]["quarantined"], "A's report is out and being retried"
    assert report_held.held(logs(jenv)) == []


def test_with_the_switch_off_nothing_of_it_runs_publishes_or_creates_a_file(tmp_path):
    """A fresh interpreter: a session runner with the switch off runs passes; report_held is never imported and no
    file of it (view, requests, consumer lock) exists in the node's log directory."""
    code = textwrap.dedent(f"""
        import sys, httpx
        from agent_comms.dispatch import DispatchConfig
        from agent_comms.node_sessions import SessionRunner

        class Down:
            def request(self, *a, **kw):
                raise httpx.ConnectError("connection refused")

        config = DispatchConfig.from_dict({{"sessions": {{"enabled": True}}}})
        runner = SessionRunner(Down(), config, {str(tmp_path / 'logs')!r})
        runner.pass_once()
        runner.pass_once()
        print(sorted(m for m in sys.modules if m.split(".")[-1] == "report_held"))
    """)
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "[]"
    for name in (report_held.STATUS, report_held.REQUESTS, report_held.CONSUMER):
        assert not (tmp_path / "logs" / name).exists()


def test_only_the_delivery_and_the_cli_import_it():
    """report_held is imported by report_delivery (inside Delivery.__init__, which exists only with the switch on)
    and by the CLI's own commands; by nothing else."""
    from test_delivery_d2b_off import _imports
    users = []
    for path in sorted(PKG.rglob("*.py")):
        for name, node, chain in _imports(path):
            if "report_held" in name.split("."):
                users.append((path.name, tuple(getattr(c, "name", None) for c in chain)))
    assert set(users) == {("report_delivery.py", ("Delivery", "__init__")), ("cli.py", ("_report_held",))}


# ------------------------------------------------------------ (Sol's review of dcffa87) one request's failure


def both_held(jenv):
    """A and B each hold a report refused 409; the refusals then end (the hub would take a NEW id)."""
    a, b, by = two_sessions(jenv)
    refuse = [True]
    wire(jenv, lambda m, path, body: 409 if refuse[0] and (path.endswith(a) or path.endswith(b)) else None)
    by[a].emit(init(a), result(a, text="for a"))
    by[b].emit(init(b), result(b, text="for b"))
    jtick(jenv, times=2)
    held = {h["session_id"]: h["report_id"] for h in report_held.held(logs(jenv))}
    assert set(held) == {a, b}
    refuse[0] = False
    return a, b, held


def test_a_request_for_a_session_holding_nothing_never_waits_behind_its_send(jenv, caplog):
    """(Independent review N1) A request file written by hand names a session that holds no such report while that
    session's send is under way (its completion guard taken). The node refuses it from memory at once, without
    waiting for that guard: the status thread is never held up by it."""
    import threading
    import time as _time
    a, b, by, refuse = held_a(jenv)
    d = jenv.node.sessions.delivery
    taken, let_go = threading.Event(), threading.Event()

    def sending():
        with d._guard(b):
            taken.set()
            let_go.wait(10)
    t = threading.Thread(target=sending, daemon=True)
    t.start()
    try:
        assert taken.wait(5)
        report_held.ask(logs(jenv), b, str(uuid.uuid4()))
        caplog.set_level(logging.INFO)
        t0 = _time.monotonic()
        d.persons()
        assert _time.monotonic() - t0 < 2, "refused without waiting for the session's guard"
        assert any("was refused" in r.getMessage() for r in caplog.records)
    finally:
        let_go.set()
        t.join(5)


def test_give_up_rechecks_the_report_id_itself_when_the_first_look_is_out_of_date(jenv, monkeypatch, caplog):
    """(Round 2, the missed row) The node's first look (`Journal.holds`, from memory, without the session's guard) and
    `give_up` are not one step: what the look saw can change before `give_up` runs (here: the look stands for one
    that said yes). A request naming a report that is NOT the session's held one is then refused by give_up's own
    check, under the session's write lock: the held report is never given up in its place."""
    a, b, by, refuse = held_a(jenv)
    [h] = report_held.held(logs(jenv))
    j = jenv.node.sessions.delivery.journal
    monkeypatch.setattr(j, "holds", lambda sid, rid: True)      # (the look said yes; it no longer holds)
    report_held.ask(logs(jenv), a, str(uuid.uuid4()))
    caplog.set_level(logging.INFO)
    jenv.node.sessions.delivery.persons()
    assert j.blocked(a) and [x["report_id"] for x in j.held()] == [h["report_id"]], "the held report stays"
    assert any("was refused" in r.getMessage() for r in caplog.records)
    assert not any("was discarded" in r.getMessage() for r in caplog.records)


def test_the_hub_takes_restarted_by_on_a_discards_failed_end_as_on_the_original(senv):
    """(Round 2, nit a) A replacement end carries `restarted_by`: the hub links the two messages on a FAILED end
    exactly as on the original (hosted._apply reads it before `ok`): message 1 `restarted_by` 2, message 2
    `replaced` 1, message 1 failed for the discard's reason. Sent through the hub's own report route (the hub's
    behaviour does not depend on the node's switch: test_session_restart_hub's world)."""
    from agent_comms import report_journal as rj
    from test_session_restart_hub import a_turn, post_send
    sid, proc = a_turn(senv)
    post_send(senv, sid, "start over", mode="restart")
    original = {"kind": "turn_ended", "message": 1, "ok": False, "delivered": True, "detail": "interrupted",
                "denials": [], "meta": {}, "text": SECRET, "answered": True, "restarted_by": 2}
    end = rj._in_place_of(original, "409")
    r = senv.laptop.post(f"/api/nodes/sessions/{sid}", json={"events": [end]})
    assert r.status_code == 200, r.text
    m1, m2 = msg(senv, sid, 1), msg(senv, sid, 2)
    assert (m1["state"], m1["detail"], m1["restarted_by"]) == ("failed", DISCARDED_409, 2)
    assert m2["replaced"] == 1


def test_a_discard_that_raises_leaves_its_report_held_and_never_keeps_another_request_from_being_applied(
        jenv, monkeypatch, caplog):
    """Two requests taken in one pass; the first one's journal write raises before anything is stored. That report
    stays held and the failure is said (by its type); the second request, already taken with it, is applied."""
    a, b, held = both_held(jenv)
    j = jenv.node.sessions.delivery.journal
    real, calls = j.give_up, []

    def give_up(sid, rid):
        calls.append(sid)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        return real(sid, rid)
    monkeypatch.setattr(j, "give_up", give_up)
    for sid, rid in held.items():
        report_held.ask(logs(jenv), sid, rid)
    caplog.set_level(logging.INFO)
    jtick(jenv)
    failed, applied = calls
    assert os.listdir(logs(jenv) / report_held.REQUESTS) == []
    assert j.blocked(failed) and not j.blocked(applied), "the second request was applied, the first left held"
    said = [r.getMessage() for r in caplog.records if "could not be applied" in r.getMessage()]
    assert len(said) == 1 and held[failed] in said[0] and "(OSError)" in said[0] and "No space" not in said[0]
    assert [x for x, _ in jenv.node.sessions.pending if x == failed], "the held one's events stay in the mirror"


def test_a_discard_whose_directory_sync_fails_after_its_rename_is_given_up_and_the_mirror_follows(jenv, monkeypatch,
                                                                                                    caplog):
    """The journal's write renamed the new state into place and then its directory sync failed: the state is
    installed (its sync owed, repair pays it), so the report IS given up although give_up raised. The runner's
    mirror loses those events too, and the discard is logged as done."""
    from agent_comms import report_journal as rj
    a, b, held = both_held(jenv)
    j = jenv.node.sessions.delivery.journal
    real_give_up, real_sync, inside, returned = j.give_up, rj._sync_dir, [], []

    def give_up(sid, rid):
        inside.append(sid)
        try:
            returned.append(real_give_up(sid, rid))
            return returned[-1]
        finally:
            inside.clear()

    def sync_dir(path):
        if inside:
            raise OSError(5, "Input/output error")
        return real_sync(path)
    monkeypatch.setattr(j, "give_up", give_up)
    monkeypatch.setattr(rj, "_sync_dir", sync_dir)
    report_held.ask(logs(jenv), a, held[a])
    caplog.set_level(logging.INFO)
    jtick(jenv)
    assert [r["synced"] for r in returned] == [False], "the journal says: given up, its directory sync owed"
    assert not j.blocked(a), "given up"
    assert not [e for x, e in jenv.node.sessions.pending if x == a and e.get("message") == 1], "the mirror followed"
    assert any("was discarded at a person's request" in r.getMessage() for r in caplog.records)
    monkeypatch.setattr(rj, "_sync_dir", real_sync)
    jtick(jenv, times=2)
    assert not j.view()["sync_owed"], "repair paid it"


def test_a_discard_that_fails_before_its_rename_changes_nothing_even_when_the_clock_steps_back(tmp_path, monkeypatch,
                                                                                                caplog):
    """(Sol's review of e41a2a6) Under stop_after_24h a report past its 24 hours is held by the clock alone (not marked
    in its file). A person's discard of it fails before its rename, and meanwhile the wall clock steps back below the
    cutoff: the held view no longer lists it, yet nothing was given up. The node must not take the view's word: the
    report and its events stay in the journal, the runner's mirror keeps them, no discard is logged; once the clock
    is past the cutoff again it is listed held again."""
    from test_delivery_d2b import later
    from test_hosted_sessions import session_env, start, tick
    env = session_env(tmp_path, config=lambda env: jconfig(env, report_retry="stop_after_24h"))
    sid = start(env)["session_id"]
    jtick(env)
    wire(env, lambda m, path, body: 500 if path.endswith(sid) else None)
    [child] = children(env)
    child.emit(init(sid), result(sid, text=SECRET))
    jtick(env)
    d = env.node.sessions.delivery
    j = d.journal
    wall0 = d.wall
    later(env.node, 25 * 3600)
    [row] = [r for r in j.view()["sessions"] if r["session_id"] == sid]
    assert row["report"]["expired"] is not None and row["report"]["quarantined"] is None, "held by the clock alone"
    [h] = j.held()
    rid, mirror = h["report_id"], [e for x, e in env.node.sessions.pending if x == sid]
    assert mirror

    def store(name, s):
        d.wall = wall0          # (the wall clock steps back, below the cutoff)
        raise OSError(28, "No space left on device")      # (before the rename: nothing written)
    monkeypatch.setattr(j, "_store", store)
    report_held.ask(logs(env), sid, rid)
    caplog.set_level(logging.INFO)
    d.persons()
    assert j.held() == [], "the trap: the view no longer lists it"
    [row] = [r for r in j.view()["sessions"] if r["session_id"] == sid]
    assert row["report"]["report_id"] == rid and row["events"] == len(mirror), "nothing given up in the journal"
    assert [e for x, e in env.node.sessions.pending if x == sid] == mirror, "the mirror keeps them"
    said = [r.getMessage() for r in caplog.records]
    assert not any("was discarded" in m for m in said)
    assert any("could not be applied (OSError)" in m and rid in m for m in said)
    monkeypatch.undo()
    later(env.node, 25 * 3600)
    assert [x["report_id"] for x in j.held()] == [rid], "held again once past the cutoff"


# ------------------------------------------------------------ (Sol's review of dcffa87) the view's size bound


def _quarantined(j, sid, events):
    from test_report_journal import take
    j.commit(sid, [(1, n + 1, e) for n, e in enumerate(events)])
    a = take(j, sid)
    j.record(a, 409, {"error": "report_conflict"})
    return a


def test_a_held_report_with_a_full_session_behind_it_shows_a_bounded_sample_and_the_totals(tmp_path, capsys):
    from agent_comms import report_journal as rj
    from test_report_journal import Clock, opened
    j = opened(tmp_path / "data" / rj.JOURNAL_DIR, Clock())
    sid = str(uuid.uuid4())
    a = _quarantined(j, sid, [{"kind": "turn_ended", "message": n} for n in range(1, rj.SESSION_EVENTS_MAX + 1)])
    [h] = j.held()
    assert (h["report_id"], h["events_total"], h["behind_total"]) == (a.report_id, rj.BATCH_EVENTS_MAX,
                                                                     rj.SESSION_EVENTS_MAX - rj.BATCH_EVENTS_MAX)
    assert len(h["events"]) == rj.BATCH_EVENTS_MAX and len(h["behind"]) == rj.HELD_BEHIND_SHOWN
    report_held.publish(tmp_path / "logs", j.held())
    cli._report_held(argparse.Namespace(cmd="report-held"), data_dir=tmp_path / "logs")
    out = capsys.readouterr().out
    assert f"turn_ended #{rj.BATCH_EVENTS_MAX + rj.HELD_BEHIND_SHOWN}, and " \
           f"{rj.SESSION_EVENTS_MAX - rj.BATCH_EVENTS_MAX - rj.HELD_BEHIND_SHOWN} more" in out


def test_the_journals_worst_case_of_held_reports_fits_the_view_every_report_listed(tmp_path):
    """SESSIONS_MAX sessions, each at SESSION_EVENTS_MAX events with kinds longer than the cap, every one held: the
    view the node publishes is within MAX_STATUS_BYTES untrimmed, and `board report-held` reads every report."""
    from agent_comms import report_journal as rj
    from test_report_journal import Clock, opened
    j = opened(tmp_path / "data" / rj.JOURNAL_DIR, Clock())
    long_kind = "k" * 80        # (longer than the cap; any longer and 256 x 1000 of them pass TOTAL_EVENT_BYTES_MAX)
    sids = [str(uuid.uuid4()) for _ in range(rj.SESSIONS_MAX)]
    for sid in sids:
        _quarantined(j, sid, [{"kind": long_kind, "message": 10 ** 9 + n} for n in range(rj.SESSION_EVENTS_MAX)])
    held = j.held()
    assert len(held) == rj.SESSIONS_MAX
    assert {len(e["kind"]) for h in held for e in h["events"] + h["behind"]} == {rj.HELD_TEXT_MAX}, "kinds are cut"
    data = report_held.encode(held)
    assert len(data) <= report_held.MAX_STATUS_BYTES and b'"trimmed"' not in data
    print(f"the journal's worst case of held reports: {len(data)} bytes of {report_held.MAX_STATUS_BYTES}")
    report_held.publish(tmp_path / "logs", held)
    assert {h["session_id"] for h in report_held.held(tmp_path / "logs")} == set(sids)


def test_a_view_past_the_size_bound_is_trimmed_and_every_held_report_stays_listed_and_discardable(tmp_path, capsys):
    """Past MAX_STATUS_BYTES (rows larger than any the journal makes, standing for whatever might make them so):
    the node's view keeps every row with its ids, reason, tries and totals and leaves the event lists out; the CLI
    still lists each report (saying how many events are not listed) and still asks a discard for any of them."""
    rows = [{"session_id": str(uuid.uuid4()), "report_id": str(uuid.uuid4()), "reason": "409", "expiry": False,
             "since": 1.0, "first_at": 1.0, "tries": 1,
             "events": [{"kind": "turn_ended", "message": n} for n in range(5000)], "events_total": 5000,
             "behind": [], "behind_total": 0} for _ in range(256)]
    assert len(json.dumps(rows)) > report_held.MAX_STATUS_BYTES
    logs_dir = tmp_path / "logs"
    report_held.publish(logs_dir, rows)
    assert os.path.getsize(logs_dir / report_held.STATUS) <= report_held.MAX_STATUS_BYTES
    got = report_held.held(logs_dir)
    assert [(h["session_id"], h["report_id"], h["events_total"]) for h in got] == \
           [(r["session_id"], r["report_id"], 5000) for r in rows]
    fd = report_held.hold(logs_dir)        # (a running node reads requests here)
    try:
        cli._report_held(argparse.Namespace(cmd="report-held"), data_dir=logs_dir)
        out = capsys.readouterr().out
        assert all(r["report_id"] in out for r in rows) and "5000 event(s), not listed here" in out
        last = rows[-1]
        cli._report_held(argparse.Namespace(cmd="report-discard", session=last["session_id"],
                                            report=last["report_id"], confirm_loss=True), data_dir=logs_dir)
        assert "asked:" in capsys.readouterr().out
        assert report_held.take(logs_dir) == [(last["session_id"], last["report_id"])]
    finally:
        report_held.let_go(fd)


def test_the_cli_refuses_ids_that_are_not_ids(jenv):
    a, b, by, refuse = held_a(jenv)
    with pytest.raises(SystemExit, match="as board report-held lists them"):
        discard(jenv, a, "not-a-uuid")
    with pytest.raises(ValueError):
        report_held.ask(logs(jenv), "x", str(uuid.uuid4()))
