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

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")
ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "agent_comms"
SECRET = "SECRET-REPLY-TEXT"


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
    assert {"kind": "turn_ended", "message": 1} in h["events"] and h["tries"] >= 1 and h["waited_seconds"] >= 0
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
    # the close went through: the hub ended the session; the turn whose end was given up is not done
    assert show(jenv, a)["state"] == "ended"
    assert msg(jenv, a, 1)["state"] != "done"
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
    assert j.give_up(a, h["report_id"]) == {"events": len(h["events"]), "reason": "409"}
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
    assert "this view is from a node that has stopped" in listing(jenv, capsys)
    with pytest.raises(SystemExit, match="no running node"):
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


def test_the_cli_refuses_ids_that_are_not_ids(jenv):
    a, b, by, refuse = held_a(jenv)
    with pytest.raises(SystemExit, match="as board report-held lists them"):
        discard(jenv, a, "not-a-uuid")
    with pytest.raises(ValueError):
        report_held.ask(logs(jenv), "x", str(uuid.uuid4()))
