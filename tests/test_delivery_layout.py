"""Delivery end to end, the switch on: the report journal on the PRODUCTION layout, in a temporary replica
(DESIGN_NOTES_DELIVERY.md "Delivery end to end: the switch on", "The production layout"). The node's launchd job is
built by scripts/install-launchagents.py's own `job()` (no file is installed, nothing under ~/Library is touched); its
environment is applied to this process; the journal is then found where the node's code puts it (`board node`:
`config.home() / "data" / "node-logs"`), made under launchd's default umask beside an older, wider `node-logs`, and
opened again by a second journal as a restarted node would."""
from __future__ import annotations

import importlib.util
import os
import stat
import time
from pathlib import Path

import pytest

from agent_comms import config, report_journal as rj

ROOT = Path(__file__).resolve().parents[1]
SID = "5b0c1f2e-7a6d-4e3b-9c8a-1d2e3f4a5b6c"


def installer():
    spec = importlib.util.spec_from_file_location("install_launchagents", ROOT / "scripts" / "install-launchagents.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def umask_022():
    old = os.umask(0o022)       # launchd's default for a user agent: the installer's plist sets no Umask
    try:
        yield
    finally:
        os.umask(old)


def node_job(tmp_path: Path) -> dict:
    board_home = tmp_path / "board-home"
    board_home.mkdir()
    logs = tmp_path / "Library-Logs-Agent-Comms"     # stands in for ~/Library/Logs/Agent Comms (never the real one)
    return installer().job("dev.agentcomms.node", ["node", "--hub", "http://hub:8787", "--name", "n"], board_home,
                           tmp_path / "runtime", "/usr/bin:/bin", logs / "node.log")


def test_on_the_installed_layout_the_journal_is_under_the_board_home_not_launchds_log_path(tmp_path, monkeypatch,
                                                                                          umask_022):
    spec = node_job(tmp_path)
    env = spec["EnvironmentVariables"]
    monkeypatch.setenv("AGENT_COMMS_HOME", env["AGENT_COMMS_HOME"])
    board_home = Path(env["AGENT_COMMS_HOME"])
    assert spec["WorkingDirectory"] == str(board_home)
    log_dir = config.home() / "data" / "node-logs"      # agent_comms/node.py `_run`: the runner's log_dir
    assert log_dir == board_home / "data" / "node-logs"
    stdout_dir = Path(spec["StandardOutPath"]).parent
    assert stdout_dir not in log_dir.parents and log_dir != stdout_dir, \
        "launchd's stdout/stderr file is elsewhere: the journal is not under ~/Library/Logs"
    # An older node made node-logs under the default umask (0755): the journal accepts it as its parent.
    log_dir.mkdir(parents=True, mode=0o755)
    assert stat.S_IMODE(os.stat(log_dir).st_mode) == 0o755
    j = rj.journal_for(log_dir, clock=time.time)
    assert j.commit(SID, [(1, 1, {"kind": "turn_ended", "message": 1, "ok": True})]) == [True]
    jdir = log_dir / "report-journal"
    st = os.stat(jdir)
    assert stat.S_IMODE(st.st_mode) == 0o700 and st.st_uid == os.geteuid(), "owner-only under umask 022"
    files = list(jdir.iterdir())
    assert files and all(stat.S_IMODE(os.stat(f).st_mode) == 0o600 and os.stat(f).st_uid == os.geteuid()
                         for f in files)
    # A restarted node (a new journal over the same directory, the same user) reads and writes it.
    j2 = rj.journal_for(log_dir, clock=time.time)
    assert j2.pending() == j.pending() == [(SID, [{"kind": "turn_ended", "message": 1, "ok": True}])]
    assert j2.commit(SID, [(1, 2, {"kind": "turn_started", "message": 2})]) == [True]


def test_a_journal_directory_open_to_others_stops_the_node_at_start_until_its_owner_makes_it_private(
        tmp_path, monkeypatch, umask_022):
    """What a person might find on a real board home: a `report-journal` made by hand, or copied, with group or other
    bits. The journal refuses it at open (`JournalUnreadable`, its reason only), and a node with the switch on is not
    built over it (agent_comms/node.py does not catch it: `board node` exits, and launchd's KeepAlive restarts it every
    ThrottleInterval, 30 s, failing the same way). Nothing is written into it. `chmod 700` by its owner mends it."""
    from test_hosted_sessions import make_node, node_config, session_env
    spec = node_job(tmp_path)
    monkeypatch.setenv("AGENT_COMMS_HOME", spec["EnvironmentVariables"]["AGENT_COMMS_HOME"])
    log_dir = config.home() / "data" / "node-logs"
    (log_dir / "report-journal").mkdir(parents=True, mode=0o755)
    with pytest.raises(rj.JournalUnreadable):
        rj.journal_for(log_dir, clock=time.time)
    senv = session_env(tmp_path / "hub")
    with pytest.raises(rj.JournalUnreadable):
        make_node(senv, config=node_config(senv, sessions={"enabled": True, "report_journal": True}), log_dir=log_dir)
    assert list((log_dir / "report-journal").iterdir()) == []
    os.chmod(log_dir / "report-journal", 0o700)
    node = make_node(senv, config=node_config(senv, sessions={"enabled": True, "report_journal": True}),
                     log_dir=log_dir)
    assert node.sessions.delivery is not None and node.sessions.delivery.journal.directory == str(
        log_dir / "report-journal")
