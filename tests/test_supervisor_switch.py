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


@pytest.mark.skipif(sys.platform != "darwin", reason="the supervisor is macOS-only")
def test_k1_a_launch_from_the_production_parts_is_restored_and_proved_by_a_node_over_the_same_directories(tmp_path):
    """(An independent reviewer of the restart code) The journal the production supervision writes is the SAME directory
    a restarted node's restore reads (`shimjournal.journal_for(log_dir)`), and its marker directory survives the
    restart: a REAL supervised launch made with the parts of the one construction point; its node dies (the command
    pipe ends) and the supervisor leaves its proof; a second construction over the same log directory gets the same
    marker directory; the restore finds the record (restored HELD), and its marker proves it (`restart_proof`)."""
    from agent_comms import node_groups, shimrestore
    from test_groupshim import ENV, Kit, shim_exit
    kit = Kit(tmp_path)
    try:
        log_dir = tmp_path / "node-logs"
        cfg = SessionsConfig.from_dict({"enabled": True, "supervisor": True})
        sup = session_host.node_supervision(type("C", (), {"sessions": cfg})(), log_dir)
        assert sup is not None and sup.refusal is None, sup and sup.refusal
        launch = shimlaunch.launch(groups=node_groups.Groups(), journal=sup.journal, owners=sup.owners,
                                   marker_dir=sup.marker_dir, cwd=str(kit.work), argv=["/bin/sh", "-c", "sleep 30"],
                                   env=ENV, kill_grace=1.0, log=str(tmp_path / "shim.log"),
                                   stderr_log=str(tmp_path / "stderr.log"))
        launch.handle.gate_dir = None           # (the kit's cleanup reaps it through its handle)
        kit.children.append(launch.handle)
        assert launch.outcome == shimlaunch.STARTED
        assert os.path.dirname(launch.record.marker) == sup.marker_dir
        launch.handle.close_commands()          # (the node dies)
        assert shim_exit(launch.handle) == 0, "its supervisor stopped the group and left its proof"
        again = session_host.node_supervision(type("C", (), {"sessions": cfg})(), log_dir)
        assert again.marker_dir == sup.marker_dir and os.path.isdir(again.marker_dir), "the marker directory survives"
        groups, restored = node_groups.Groups(), []
        assert shimjournal.restore(groups, log_dir, restored) is None
        assert [r.launch_id for r in restored] == [launch.launch_id], "restored from the same journal directory"
        assert groups.state(restored[0].token) == groups.HELD
        assert shimlaunch.restart_proof(restored[0]) == ("empty", ""), "its marker is read and proves it"
        watch = shimrestore.watch_from_start(groups, log_dir, restored, lambda: 0.0, 1.0)
        assert watch is not None
    finally:
        kit.cleanup()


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
    from test_hosted_sessions import msg
    detail = msg(env, sid, 1).get("detail") or ""
    assert f"supervised starts are refused on this node: {reason}" in detail, detail
    assert journal_of(log_dir).load() == []
    assert len([r for r in caplog.records if "cannot supervise" in r.getMessage()]) == 1, "said once"


def test_k2_a_known_checkout_that_overlaps_the_runtime_is_said_once_at_the_start(tmp_path, monkeypatch, caplog):
    """(K2; Sol's plan check 2) The runtime-overlap check is per checkout, so each launch keeps making it; at the start
    the node also checks its KNOWN checkouts (configured projects, checkout roots) for diagnostics, and says once each
    one that overlaps the supervisor's runtime (here: a project that is this very repository, which holds the package
    root the tests import from), with the fixed reason. The others say nothing."""
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    caplog.set_level(logging.WARNING, logger="agent_comms.node_sessions")
    env = session_env(tmp_path)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True},
                      worktrees={PROJECT: str(env.work), P2: str(repo), P3: str(env.work)})
    env.node = node = make_node(env, config=cfg, log_dir=env.tmp / "diag-logs")
    said = [r.getMessage() for r in caplog.records if "overlaps the supervisor's runtime" in r.getMessage()]
    assert said == [f"[dispatch.sessions] supervisor = true: a known checkout overlaps the supervisor's runtime, so a "
                    f"session there is refused: project {P2}: {shimtrust.HOLDS_PACKAGE_ROOT} ({shimtrust.PACKAGE_ROOT})"], said
    assert node.sessions.host.supervision.refusal is None, "a diagnostic, not a refusal of the node"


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


def _hello_bodies(node):
    bodies, real = [], node.client.request

    def request(method, path, **kw):
        if path == "/api/nodes/hello":
            bodies.append(dict(kw.get("json") or {}))
        return real(method, path, **kw)
    from types import SimpleNamespace
    node.client = SimpleNamespace(request=request)
    return bodies


def test_k4_off_the_hello_and_the_session_view_are_mains(tmp_path):
    """(K4) Off: the hello carries no `supervisor`, the hub keeps none, a session's view has neither label."""
    from agent_comms import nodes
    from test_hosted_sessions import show
    env = session_env(tmp_path)
    bodies = _hello_bodies(env.node)
    env.node.hello()
    assert bodies and "supervisor" not in bodies[-1]
    assert "supervisor" not in nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")
    sid = start(env, "first")["session_id"]
    tick(env)
    view = show(env, sid)
    assert "node_supervisor" not in view and "supervised" not in view


def test_k4_on_and_refused_the_hub_shows_the_nodes_capability(tmp_path, monkeypatch):
    """(K4) On: the hello says so and the hub keeps it; refused: it says why, and no session there is labelled
    supervised (its start is refused, its session ended with the reason)."""
    from agent_comms import nodes
    from test_hosted_sessions import show
    env = session_env(tmp_path)
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "k4-on")
    bodies = _hello_bodies(node)
    node.hello()
    assert bodies[-1]["supervisor"] == {"on": True}
    assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["supervisor"] == {"on": True}
    reason = "this boot's identity cannot be read (kern.bootsessionuuid)"
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: reason)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "k4-refused")
    node.hello()
    assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["supervisor"] == {"on": True, "refused": reason}
    sid = start(env, "first")["session_id"]
    tick(env, times=2)
    view = show(env, sid)
    assert view["node_supervisor"] == {"on": True, "refused": reason} and "supervised" not in view


def test_k4_the_session_label_follows_the_sessions_own_state():
    """(K4; Sol's plan check 3) Capability and state apart: on a supervising node a LIVE process is labelled supervised
    (exact: no per-session choice, no fallback); a queued session (no process yet), an ended one, or any session on a
    refused node is not; a node that does not supervise (or does not say) gives nothing."""
    from agent_comms.nodes import supervision_view
    on, refused = {"supervisor": {"on": True}}, {"supervisor": {"on": True, "refused": "x"}}
    assert supervision_view(on, {"pid": 42, "state": "running"}) == {"node_supervisor": {"on": True}, "supervised": True}
    assert supervision_view(on, {"pid": 42, "state": "idle"})["supervised"] is True
    assert supervision_view(on, {"pid": None, "state": "starting"}) == {"node_supervisor": {"on": True}}
    assert supervision_view(on, {"pid": 42, "state": "ended"}) == {"node_supervisor": {"on": True}}
    assert supervision_view(refused, {"pid": 42, "state": "running"}) == {"node_supervisor": refused["supervisor"]}
    assert supervision_view({}, {"pid": 42, "state": "running"}) == {} and supervision_view(None, {}) == {}


def test_k4_mixed_versions_an_older_hub_and_an_older_node(tmp_path, monkeypatch, caplog):
    """(K4) A NEW node and an OLD hub: the hub refuses the unknown field (422); the hello goes again without it, the
    node says so once and sends it no more (its sessions stay supervised). A NEW hub and an OLD node: no field, nothing
    kept, nothing shown (the off pin). A malformed value is dropped by the hub, never a refusal of the hello."""
    import httpx
    from types import SimpleNamespace
    from agent_comms import nodes
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env = session_env(tmp_path)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "k4-mixed")
    real, seen = node.client.request, []

    def older(method, path, **kw):
        body = kw.get("json") or {}
        if path == "/api/nodes/hello":
            seen.append("supervisor" in body)
            if "supervisor" in body:
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    node.client = SimpleNamespace(request=older)
    caplog.set_level(logging.WARNING, logger="agent_comms.node")
    node.hello()
    node.hello()
    assert seen == [True, False, False]
    assert len([r for r in caplog.records if "refused this node's supervisor status" in r.getMessage()]) == 1
    assert node.sessions.host.supervision is not None, "still supervising"
    for bad in ({"on": False}, {"on": True, "x": 1}, {"on": True, "refused": "a\nb"}, "on"):
        r = env.laptop.post("/api/nodes/hello", json={"projects": [PROJECT], "runners": ["claude-code"],
                                                     "supervisor": bad})
        assert r.status_code == 200, r.text
        assert "supervisor" not in nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop"), bad


@pytest.mark.skipif(sys.platform != "darwin", reason="the supervisor is macOS-only")
def test_k4_a_stale_steer_offered_after_the_node_is_switched_on_installs_nothing(tmp_path, monkeypatch):
    """(K4; Sol's plan check 3) After a node is switched ON (its runner built with `supervisor = true` and nothing
    else: the one production construction point), a session's turn runs SUPERVISED (the real stand-in CLI, its turn
    held). A steer offered into it, authorized, as a hub with a stale view (from before the switch, when the session's
    process steered) would offer it, installs NO slot and writes nothing: refused as for a CLI that cannot steer. The
    session reports no steering, so a fresh hub refuses a steer up front."""
    import time
    from agent_comms import hosted, providers
    from agent_comms.node_sessions import SessionRunner
    from test_dispatch import FakeSpawner
    from test_session_host import FakeSessionChild
    from test_supervised_launch import install_stand_in
    env = session_env(tmp_path)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True},
                      runners={"claude-code": install_stand_in(tmp_path / "bin")}, kill_grace_seconds=1)
    runner = SessionRunner(env.laptop, cfg, tmp_path / "switched-on", long_poll=0, sync_seconds=0,
                           spawner=FakeSpawner(child=FakeSessionChild))
    host = runner.host
    assert host.supervision is not None and host.supervision.refusal is None, "switched on, ready"
    hold = tmp_path / "hold"
    sid = start(env, f"hold {hold}")["session_id"]
    real = providers.modes
    monkeypatch.setattr(providers, "modes",
                        lambda p: ("steer", "held") if (s := host.sessions.get(sid)) and p is s.provider else real(p))
    try:
        deadline = time.monotonic() + 30
        while not (sid in host.sessions and host.sessions[sid].supervised and host.sessions[sid].in_flight):
            assert time.monotonic() < deadline, "its turn runs, supervised"
            runner.pass_once()
            time.sleep(0.02)
        s = host.sessions[sid]
        turn = s.in_flight.id
        steer = "5e7e7e7e-0000-4000-8000-0000000000c5"
        assert host.steer_offer(sid, turn, steer, "change of plan", authorized=True) is None
        runner.pass_once()
        assert s.steer is None and steer not in s.steered and s.held is None, "no slot, nothing written"
        assert not ({"steer", "held"} & set(host.modes(sid))), "it reports no steering"
        runner.pass_once()
        assert "steer" not in (hosted._session(env.board.conn, sid).get("modes") or [])
    finally:
        hold.write_text("")
        for s in list(host.sessions.values()):
            la = getattr(s, "launch", None)
            if la is not None and la.handle is not None:
                la.handle.close_commands()
                deadline = time.monotonic() + 15
                while la.handle.shim_poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                la.handle.close()
            if s.transcript_fd is not None:
                os.close(s.transcript_fd)
                s.transcript_fd = None


def test_k4_a_supervised_process_reports_its_clis_pid_while_its_view_carries_none():
    """(K4; found by the end-to-end group) A supervised process's view carries NO pid (no numeric signal or probe can
    reach its group on the node); the pid the hub is told, for the human's view only, is the CLI's as its supervisor
    reported it (`cli_pid`). An ordinary process reports its own, as on main."""
    from types import SimpleNamespace
    from agent_comms.node_sessions import SessionRunner
    view = SimpleNamespace()                        # (SupervisedView: no `pid` attribute)
    s = SimpleNamespace(child=view, supervised=True, launch=SimpleNamespace(handle=SimpleNamespace(cli_pid=4242)))
    assert getattr(s.child, "pid", None) is None and SessionRunner._reported_pid(s) == 4242
    assert SessionRunner._reported_pid(SimpleNamespace(child=SimpleNamespace(pid=7), supervised=False)) == 7
    assert SessionRunner._reported_pid(SimpleNamespace(child=None, supervised=False)) is None


def test_k1_the_key_is_a_boolean_off_by_default():
    assert SessionsConfig().supervisor is False and SessionsConfig.from_dict({}).supervisor is False
    with pytest.raises(ValueError, match="supervisor must be true or false"):
        SessionsConfig.from_dict({"supervisor": "yes"})
