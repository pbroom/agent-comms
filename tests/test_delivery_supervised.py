"""Delivery end to end, the switch on, for a SUPERVISED session (DESIGN_NOTES_DELIVERY.md "Delivery end to end: the
switch on", the supervised gap). A real hub app on its real database; a real SessionRunner with
`[dispatch.sessions] report_journal = true` and the session host's test-only supervision seam
(`SessionRunner(supervision=...)`, tests/test_supervised_launch.py's `Sup`): the session's CLI, the stand-in installed
as `claude`, runs under a REAL shim (`shimlaunch.launch`), the test's own child. The report workers are driven here
(`send_once`), pass by pass. Nothing is signalled but through its own handle; every shim is reaped by `Sup.cleanup`."""
from __future__ import annotations

import hashlib
import json
import sys

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import report_delivery, shimlaunch     # noqa: E402
from agent_comms.node_sessions import SessionRunner     # noqa: E402

from test_dispatch import FakeSpawner       # noqa: E402
from test_hosted_sessions import msg, node_config, session_env, show, start     # noqa: E402
from test_session_host import FakeSessionChild      # noqa: E402
from test_supervised_launch import Sup, install_stand_in, wait_for      # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


@pytest.fixture
def jsup(tmp_path, monkeypatch):
    """`rsup` (tests/test_supervised_launch.py) with the report journal on: sessions named in `chosen` are
    supervised; the runner's own log directory holds the journal."""
    senv = session_env(tmp_path)
    chosen: set = set()
    (tmp_path / "sup").mkdir(exist_ok=True)
    sup = Sup(tmp_path / "sup", select=lambda s: s.session_id in chosen)
    sup.record_hosts(monkeypatch)
    sup.chosen, sup.senv = chosen, senv
    config = node_config(senv, runners={"claude-code": install_stand_in(tmp_path / "bin")}, kill_grace_seconds=1,
                         sessions={"enabled": True, "report_journal": True})
    sup.log_dir_real = tmp_path / "real-logs"
    sup.runner = SessionRunner(senv.laptop, config, sup.log_dir_real, long_poll=0, sync_seconds=0,
                               spawner=FakeSpawner(child=FakeSessionChild), supervision=sup.supervision,
                               group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                               probe=lambda pid, start: "gone", start_of=lambda pid: None)
    try:
        yield sup
    finally:
        sup.cleanup()


def _file(jsup, sid) -> dict:
    """The session's journal file as on disk (`<log_dir>/report-journal/<sha256(sid)[:32]>.json`)."""
    path = jsup.log_dir_real / "report-journal" / (hashlib.sha256(sid.encode()).hexdigest()[:32] + ".json")
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _ends(jsup, sid) -> list:
    return [e["event"].get("message") for e in _file(jsup, sid).get("events", [])
            if e["event"].get("kind") == "turn_ended"]


def _settled(jsup, sid) -> bool:
    """Nothing pending, in flight or quarantined (a file left with nothing in it is removed: then there is none)."""
    f = _file(jsup, sid)
    return not f or (not f["events"] and f["attempt"] is None)


def test_a_supervised_sessions_turn_end_is_journaled_delivered_once_and_its_checkout_released(jsup):
    """A supervised session (a real shim, the stand-in CLI) with the journal on: its turn's end is committed to the
    journal before any send of it; the workers deliver it once (one receipt per report id, the result done, its
    reply stored); the journal is then empty. Closed by the human, it ends at the hub through the journal too, its
    launch is released on the shim's proof and its checkout is no longer held."""
    runner, host, senv = jsup.runner, jsup.runner.host, jsup.senv
    delivery = runner.delivery
    assert isinstance(delivery, report_delivery.Delivery), "the switch is on: the runner's reports go through it"
    sid = start(senv, "hello")["session_id"]
    jsup.chosen.add(sid)
    staged_before_sent = []

    def step():
        runner.pass_once()
        if 1 in _ends(jsup, sid) and msg(senv, sid, 1)["state"] != "done":
            staged_before_sent.append(True)     # committed on disk, not yet at the hub
        delivery.send_once()
        return msg(senv, sid, 1)["state"] == "done"

    assert wait_for(step, 30, 0.05), msg(senv, sid, 1)
    s = host.sessions[sid]
    assert s.supervised and s.launch is not None, "the session ran supervised, through its shim"
    assert staged_before_sent, "its turn's end was in the journal before the hub had it"
    shown = show(senv, sid)
    assert shown["reply_for"] == 1 and shown["reply"] == "turn 1: HELLO"
    receipts = [json.loads(v) for (v,) in senv.board.conn.execute(
        "SELECT value FROM board_state WHERE key LIKE ?", (f"host.report.{sid}.%",))]
    assert receipts and len({r["report_id"] for r in receipts}) == len(receipts), \
        "the hub stored one receipt per report id: the reports were keyed"
    assert not [i for r in receipts for i in (r.get("answer") or {}).get("ignored", []) if i.get("why") == "settled"], \
        "the hub ignored nothing as already settled: the end was taken once"
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), _settled(jsup, sid))[2], 20), \
        ("the journal holds nothing pending for it", {k: v for k, v in _file(jsup, sid).items() if k != "diag"},
         delivery.journal.view())

    la = s.launch
    assert senv.human.post(f"/api/hosted-sessions/{sid}/close").status_code == 200
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), show(senv, sid)["state"] == "ended")[2], 30), \
        "its close reached the hub through the journal"
    assert wait_for(lambda: (runner.pass_once(), la.lifecycle == shimlaunch.Launch.RELEASED)[1], 30), \
        "its launch was released on the shim's proof"
    assert la.handle.shim_poll() is not None and la.launch_id not in jsup.ids()
    assert not host.groups.blocked(s.cwd) and s.cwd not in host.groups.stopping_dirs(), "its checkout is free"
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), _settled(jsup, sid))[2], 20), \
        "nothing left in the journal"
