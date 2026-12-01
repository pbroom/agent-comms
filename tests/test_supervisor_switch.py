"""Ownership C3-2b-5, the switch: `[dispatch.sessions] supervisor` (DESIGN_NOTES "Ownership C3-2b-5: the switch").

K1: off (omitted, or explicitly false) the node is main's: no `Supervision` is built (nothing of it is read or created:
not even the readiness check runs), its session host gets main's default (`supervision=None`), no launch record is
written and no marker directory made; a journal left by an earlier run with it on is still restored, held and watched
(K2). On: the runner's host supervises every session, through the one production construction point, at the node's
own journal location and with the node's shared registry. K2: a node whose machine-wide readiness fails says so ONCE at
its start and refuses every hosted start with that reason; it never starts one unsupervised.

The real `Node` with the hosted-session tests' fake processes (no supervisor is started here: the supervised starts
themselves are tests/test_supervised_launch.py's, with real shims)."""
from __future__ import annotations

import logging
import os
import sys

import pytest

from agent_comms import session_host, shimchild, shimjournal, shimlaunch, shimtrust
from agent_comms.dispatch import SessionsConfig

from conftest import PROJECT
from test_hosted_sessions import P2, P3, make_node, node_config, session_env, start, tick
from test_shim_restore import journal_of, record_for


def config_with(env, **sessions):
    return node_config(env, sessions={"enabled": True, **sessions})


@pytest.mark.parametrize("sessions", [{}, {"supervisor": False}], ids=["omitted", "explicit-false"])
def test_k1_off_builds_nothing_and_the_host_is_mains(tmp_path, monkeypatch, sessions):
    """Off (omitted or false): `node_supervision` builds nothing and reads nothing (its parts are never asked for), the
    runner hands the host main's default (`supervision=None`), and a session starts by main's spawn: no launch record,
    no marker directory."""
    monkeypatch.setattr(shimlaunch, "node_supervision_parts",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("built with the key off")))
    env = session_env(tmp_path)
    log_dir = env.tmp / "off-logs"
    env.node = node = make_node(env, config=config_with(env, **sessions), log_dir=log_dir)
    assert node.sessions.host.supervision is None
    node.hello()
    start(env, "first")
    tick(env)
    assert len(node.session_spawner.calls) == 1, "started by main's spawn"
    assert journal_of(log_dir).load() == [] and not (log_dir / shimlaunch.MARKER_DIR).exists()


def test_k2_off_over_a_journal_with_records_still_restores_holds_and_watches(tmp_path):
    """(K2) Supervision was on before; the node now starts with it explicitly OFF over a journal that holds a record:
    the record is restored HELD before any admission, the restore watch runs and hands it to a person, its checkout
    admits nothing; and nothing new is supervised or recorded (another checkout starts by main's spawn)."""
    env = session_env(tmp_path)
    log_dir = env.tmp / "laptop-logs"
    other = tmp_path / "other"
    other.mkdir()
    r = record_for(env.work)
    journal_of(log_dir).commit(r)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": False},
                      worktrees={PROJECT: str(env.work), P2: str(other), P3: str(env.work)})
    env.node = node = make_node(env, config=cfg, log_dir=log_dir)
    assert node.sessions.host.supervision is None
    assert node.groups.state(r.token) == node.groups.HELD and node.restored is not None, "restored and watched"
    node.hello()
    start(env, "first")                     # (its checkout is the held one: nothing starts there)
    tick(env, times=2)
    assert node.session_spawner.calls == [] and node.groups.blocked(str(env.work))
    start(env, "second", project=P2)
    tick(env, times=2)
    assert len(node.session_spawner.calls) == 1, "another checkout: main's spawn"
    assert [x.launch_id for x in journal_of(log_dir).load()] == [r.launch_id], "nothing new recorded"


@pytest.mark.skipif(sys.platform != "darwin", reason="the supervisor is macOS-only")
def test_k1_on_the_runners_host_supervises_at_the_nodes_journal_and_registry(tmp_path, monkeypatch):
    """On, with a ready machine: the runner's host has a `Supervision` from the one construction point: every session
    selected (no per-session choice), the node's own journal location (the one restored at its start), a private
    marker directory in the node's log directory, and the node's shared registry."""
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env = session_env(tmp_path)
    log_dir = env.tmp / "on-logs"
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=log_dir)
    sup = node.sessions.host.supervision
    assert isinstance(sup, session_host.Supervision) and sup.refusal is None and sup.select is None
    assert sup.journal.directory == shimjournal.journal_for(log_dir).directory
    assert sup.marker_dir == str(log_dir / shimlaunch.MARKER_DIR)
    assert (os.stat(sup.marker_dir).st_mode & 0o777) == 0o700
    assert node.groups is node.sessions.host.groups, "the node's shared registry"


def test_k2_on_with_a_refusing_machine_says_so_once_and_never_starts_unsupervised(tmp_path, monkeypatch, caplog):
    """(K2) On, but the machine-wide readiness fails (here: the runtime's trust checks): the node says so ONCE, at its
    start; each hosted start is then refused with that reason (the session ends, "could not start"), and nothing is
    ever started unsupervised; no launch record is written."""
    reason = "the supervisor's runtime is refused by its trust checks: group-or-world-writable (shim source)"
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: reason)
    caplog.set_level(logging.ERROR, logger="agent_comms.node_sessions")
    env = session_env(tmp_path)
    log_dir = env.tmp / "refused-logs"
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=log_dir)
    said = [r.getMessage() for r in caplog.records if "cannot supervise" in r.getMessage()]
    assert len(said) == 1 and reason in said[0]
    node.hello()
    sid = start(env, "first")["session_id"]
    tick(env, times=3)
    assert node.session_spawner.calls == [], "never started unsupervised"
    s = node.sessions.host.sessions.get(sid)
    assert s is None or s.ended, "the start is refused"
    assert journal_of(log_dir).load() == []
    assert len([r for r in caplog.records if "cannot supervise" in r.getMessage()]) == 1, "said once"


def test_k2_the_preflight_judges_the_machine_wide_readiness(monkeypatch):
    """The readiness check: the platform, this boot's identity, and B2 on the runtime (the trust boundary's
    `writable_runtime`); each refusal says which, in fixed words (never a path); a check that raises refuses."""
    monkeypatch.setattr(shimchild.sys, "platform", "linux")
    assert shimchild.preflight() == shimchild.PREFLIGHT_PLATFORM
    monkeypatch.setattr(shimchild.sys, "platform", "darwin")
    monkeypatch.setattr(shimchild.groupshim, "boot_id", lambda: None)
    assert shimchild.preflight() == shimchild.PREFLIGHT_BOOT
    monkeypatch.setattr(shimchild.groupshim, "boot_id", lambda: "154793AE-2D88-4E53-AB60-D82BAD21E683")
    monkeypatch.setattr(shimtrust, "writable_runtime", lambda root, py: (shimtrust.LINKED, shimtrust.SHIM_FILE))
    assert shimchild.preflight() == "the supervisor's runtime is refused by its trust checks: linked-elsewhere (shim source)"
    monkeypatch.setattr(shimtrust, "writable_runtime", lambda root, py: (_ for _ in ()).throw(OSError("x")))
    assert shimchild.preflight() == "the supervisor's readiness could not be checked: OSError"
    monkeypatch.setattr(shimtrust, "writable_runtime", lambda root, py: None)
    assert shimchild.preflight() is None


def test_k1_the_key_is_a_boolean_off_by_default():
    assert SessionsConfig().supervisor is False and SessionsConfig.from_dict({}).supervisor is False
    with pytest.raises(ValueError, match="supervisor must be true or false"):
        SessionsConfig.from_dict({"supervisor": "yes"})
