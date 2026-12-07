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
import unicodedata

import pytest

from agent_comms import session_host, shimchild, shimjournal, shimlaunch, shimtrust, supervisor_state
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
    assert journal_of(log_dir).load() == [] and not (log_dir / supervisor_state.MARKER_DIR).exists()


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
    assert sup.journal.directory == shimjournal.journal_for(log_dir).directory == node.state.journal
    assert sup.marker_dir == node.state.markers == os.path.join(os.path.realpath(log_dir), supervisor_state.MARKER_DIR)
    assert (os.stat(sup.marker_dir).st_mode & 0o777) == 0o700
    assert node.groups is node.sessions.host.groups, "the node's shared registry"


@pytest.mark.skipif(sys.platform != "darwin", reason="the supervisor is macOS-only")
def test_k1_on_with_an_external_state_root_journals_and_marks_where_the_resolver_says(tmp_path, monkeypatch):
    """(K1, the brief's C3-2b-5 takeover: one resolver) With `AGENT_COMMS_SUPERVISOR_STATE` set (as the installer sets it
    for the node's LaunchAgent), the supervision's journal and marker directory are at THAT root, the one the node's
    restore read (`node.state`), never in the log directory: the switch decides no location of its own. A record its
    journal commits is what a node over the same root restores."""
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    ext = tmp_path / "sup-state"
    monkeypatch.setenv(supervisor_state.ENV, str(ext))
    env = session_env(tmp_path)
    log_dir = env.tmp / "ext-logs"
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=log_dir)
    sup = node.sessions.host.supervision
    assert node.state.external and node.state.refusal is None and sup.refusal is None, (node.state, sup.refusal)
    assert sup.journal.directory == node.state.journal == shimjournal.journal_for(os.path.realpath(ext)).directory
    assert sup.marker_dir == node.state.markers == os.path.join(os.path.realpath(ext), supervisor_state.MARKER_DIR)
    assert not (log_dir / supervisor_state.MARKER_DIR).exists() and journal_of(log_dir).load() == []
    r = record_for(env.work)
    sup.journal.commit(r)
    from agent_comms import node_groups
    groups, restored = node_groups.Groups(), []
    assert shimjournal.restore(groups, node.state.root, restored) is None
    assert [x.launch_id for x in restored] == [r.launch_id], "restored from the root the resolver decided"


@pytest.mark.skipif(sys.platform != "darwin", reason="the supervisor is macOS-only")
@pytest.mark.parametrize("when", ["at-start", "after-start"])
def test_k2_an_unwritable_marker_directory_refuses_and_starts_no_cli(tmp_path, monkeypatch, when):
    """(K2; Sol's review of cf7b718) The marker directory exists, private, but its owner cannot write it (0500): a
    supervisor could not publish its proof there. `at-start`: the node's readiness refuses (said once; every hosted
    start refused). `after-start`: the node started ready, then the directory's mode changed; the next launch's own
    check refuses it before anything is spawned. Either way no supervisor and no CLI is started, nothing is journalled,
    and nothing starts unsupervised."""
    import time
    from agent_comms.node_sessions import SessionRunner
    from test_dispatch import FakeSpawner
    from test_hosted_sessions import msg
    from test_session_host import FakeSessionChild
    from test_supervised_launch import install_stand_in
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    made = []
    real_init = shimchild.ShimChild.__init__
    monkeypatch.setattr(shimchild.ShimChild, "__init__", lambda self, *a, **k: (made.append(1), real_init(self, *a, **k))[1])
    env = session_env(tmp_path)
    log_dir = tmp_path / "unwritable"
    state = supervisor_state.resolve(log_dir)
    os.makedirs(state.markers, mode=0o700)
    if when == "at-start":
        os.chmod(state.markers, 0o500)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True},
                      runners={"claude-code": install_stand_in(tmp_path / "bin")}, kill_grace_seconds=1)
    spawner = FakeSpawner(child=FakeSessionChild)
    try:
        runner = SessionRunner(env.laptop, cfg, log_dir, long_poll=0, sync_seconds=0, spawner=spawner,
                               supervision_state=state)
        sup = runner.host.supervision
        if when == "at-start":
            assert sup.refusal == "the supervisor's marker directory is refused: PermissionError", sup.refusal
        else:
            assert sup.refusal is None
            os.chmod(state.markers, 0o500)
        sid = start(env, "first")["session_id"]
        deadline = time.monotonic() + 30
        while msg(env, sid, 1)["state"] not in ("failed", "done"):
            assert time.monotonic() < deadline, "the start was refused"
            runner.pass_once()
            time.sleep(0.02)
        m = msg(env, sid, 1)
        print(f"\n{when}: message 1 {m['state']} {m.get('detail')!r}")
        assert m["state"] == "failed", m
        for _ in range(3):
            runner.pass_once()
        assert made == [], "no supervisor (so no CLI) was started"
        assert spawner.calls == [], "nothing started unsupervised"
        assert journal_of(log_dir).load() == [] and shimjournal.journal_for(state.root).load() == []
    finally:
        os.chmod(state.markers, 0o700)


def test_k1_the_node_hands_its_runner_the_state_its_start_took(tmp_path, monkeypatch):
    """(K1) The node's runner gets the node's OWN state (the one `_run` took with its locks and passed in, which its
    restore read), never a second resolution: a state whose external root the node could not lock (`root_owned`
    False, which only `supervisor_state.take` can know) refuses supervised starts."""
    import dataclasses
    from agent_comms.node import Node
    from test_hosted_sessions import client
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env = session_env(tmp_path)
    log_dir = env.tmp / "taken-logs"
    taken = dataclasses.replace(supervisor_state.resolve(log_dir), root_owned=False)
    node = Node(client(env, "laptop"), config_with(env, supervisor=True), log_dir, state=taken)
    assert node.state is taken
    assert node.sessions.host.supervision.refusal == shimlaunch.SUP_STATE_UNOWNED


@pytest.mark.parametrize("why", ["location-refused", "root-not-owned"])
def test_k1_on_with_an_unusable_state_location_refuses_supervised_starts_never_unsupervised(tmp_path, monkeypatch,
                                                                                             why):
    """(K1/K2) The resolver's location cannot be used: refused (an unusable value, records at another location) or an
    external root this node could not lock (`root_owned` False). The supervision is built with a refusal naming it,
    nothing of it is created, and a hosted start is refused, never started unsupervised."""
    import dataclasses
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env = session_env(tmp_path)
    log_dir = env.tmp / "bad-logs"
    state = supervisor_state.resolve(log_dir)
    state = (dataclasses.replace(state, refusal="records left at another location") if why == "location-refused"
             else dataclasses.replace(state, root_owned=False))
    cfg = SessionsConfig.from_dict({"enabled": True, "supervisor": True})
    sup = session_host.node_supervision(type("C", (), {"sessions": cfg})(), state)
    assert sup is not None and sup.refusal is not None and sup.marker_dir == ""
    assert ("records left at another location" in sup.refusal if why == "location-refused"
            else sup.refusal == shimlaunch.SUP_STATE_UNOWNED), sup.refusal
    assert not os.path.exists(state.markers)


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
        sup = session_host.node_supervision(type("C", (), {"sessions": cfg})(), supervisor_state.resolve(log_dir))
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
        again = session_host.node_supervision(type("C", (), {"sessions": cfg})(), supervisor_state.resolve(log_dir))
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
    assert said == [f"[dispatch.sessions] supervisor = true: a known checkout overlaps the supervisor's runtime or its "
                    f"state, so a session there is refused: project {P2}: {shimtrust.HOLDS_PACKAGE_ROOT} "
                    f"({shimtrust.PACKAGE_ROOT})"], said
    assert node.sessions.host.supervision.refusal is None, "a diagnostic, not a refusal of the node"


def _f5_tree(tmp_path, monkeypatch):
    """(F5) A checkout root R (as `checkout_roots = ["~"]`: the installed runtime under it, projects beside it): the
    runtime's package root at R/runtimes/c1 (its package directory and files, NOT a checkout, as an installed snapshot
    is), and a project R/proj (a Git checkout) beside it. The tests' package root is pointed there."""
    from agent_comms import shimtrust as st
    root = tmp_path.resolve() / "home"
    pkg = root / "runtimes" / "c1"
    (pkg / st.PACKAGE).mkdir(parents=True)
    for name in st.SHIM_PACKAGE_FILES:
        (pkg / st.PACKAGE / name).write_text("")
    (root / "proj" / ".git").mkdir(parents=True)
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(pkg))
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    return root, pkg


def _f5_diagnostics(tmp_path, cfg, log_dir=None) -> tuple:
    from agent_comms import supervisor_state
    log_dir = log_dir or tmp_path / "f5-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    sup = session_host.node_supervision(cfg, supervisor_state.resolve(log_dir))
    assert sup.refusal is None
    return sup.diagnostics


def test_sw_f5_a_root_holding_the_runtime_with_a_project_beside_it_says_nothing(tmp_path, monkeypatch):
    """(Switch follow-ups, F5; found at the real switch-on with `checkout_roots = ["~"]`) A checkout ROOT is not a
    checkout: a hosted session's checkout is `checkout_for`, a Git checkout STRICTLY inside a root
    (`discovered_checkout`), never the root itself. So a root that holds the installed runtime, with a project beside
    it, yields NO line (it said "checkout root 1: checkout-holds-package-root" at every start). A root that is itself a
    Git checkout is no session's directory either, and says nothing too. The project beside it starts supervised (its
    launch's own check, B1, passes)."""
    root, pkg = _f5_tree(tmp_path, monkeypatch)
    env = session_env(tmp_path)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True}, checkout_roots=[str(root)])
    assert cfg.checkout_for(str(root)) is None and cfg.checkout_for(str(root / "proj")) == str(root / "proj")
    assert _f5_diagnostics(tmp_path, cfg) == (), "a root only containing the runtime and projects is not judged"
    assert shimtrust.shares_checkout(str(root / "proj"), str(pkg), sys.executable) is None, \
        "a session in the project beside the runtime passes its launch's own check"
    (root / ".git").mkdir()
    assert cfg.checkout_for(str(root)) is None, "a root that is itself a checkout is still no session's directory"
    assert _f5_diagnostics(tmp_path, cfg) == ()


def test_sw_f5_sol_a_root_nested_in_another_root_is_judged_as_its_checkout(tmp_path, monkeypatch):
    """(F5; Sol's review, the notes' exception) `discovered_checkout` takes a directory that is one root when it is a
    Git checkout strictly inside ANOTHER root: then a session can start there, and it is judged. Here root R and root
    R/runtimes (a checkout, holding the runtime): one line, by path."""
    root, pkg = _f5_tree(tmp_path, monkeypatch)
    (root / "runtimes" / ".git").mkdir()
    env = session_env(tmp_path)
    inner = str(root / "runtimes")
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True}, checkout_roots=[str(root), inner])
    assert cfg.checkout_for(inner) == inner, "a root inside another root is a session's directory"
    assert _f5_diagnostics(tmp_path, cfg) == (
        f"checkout {inner} (in a checkout root): {shimtrust.HOLDS_PACKAGE_ROOT} ({shimtrust.PACKAGE_ROOT})",)


def test_sw_f5_sol_each_ancestor_is_looked_at_once(tmp_path, monkeypatch):
    """(F5; Sol's review) The components share most of their ancestors: `checkouts_in_roots` asks `discovered` of each
    directory at most ONCE, and only of the components' ancestors (never a scan of a root's contents)."""
    root, pkg = _f5_tree(tmp_path, monkeypatch)
    asked = []
    shimlaunch.checkouts_in_roots(lambda d: asked.append(d) or False, journal_dir=str(tmp_path / "j"),
                                  marker_dir=str(tmp_path / "m"))
    assert asked and len(asked) == len(set(asked)), [d for d in set(asked) if asked.count(d) > 1]
    assert str(root / "proj") not in asked, "a sibling of the runtime is never looked at"


def test_sw_f5_sol_a_check_that_fails_is_said_apart_and_never_aborts_the_start(tmp_path, monkeypatch, caplog):
    """(F5; Sol's review) The diagnostics are advisory: a check of one directory that raises is said as NOT CHECKED,
    apart from the overlap line; one that cannot even list the components is contained too. Either way the node
    starts, supervising (no refusal)."""
    root, pkg = _f5_tree(tmp_path, monkeypatch)
    caplog.set_level(logging.WARNING, logger="agent_comms.node_sessions")
    env = session_env(tmp_path)
    real = shimtrust.shares_checkout

    def flaky(cwd, *a, **k):
        if cwd == str(env.work):
            raise OSError("cannot look")
        return real(cwd, *a, **k)
    monkeypatch.setattr(shimtrust, "shares_checkout", flaky)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True}, checkout_roots=[str(root)])
    sup = session_host.node_supervision(cfg, supervisor_state.resolve(tmp_path / "f5-logs"))
    assert sup.refusal is None and sup.diagnostics == ()
    assert sup.unchecked == tuple(sorted(f"project {p}: OSError" for p in (PROJECT, P2, P3))), sup.unchecked
    env.node = make_node(env, config=cfg, log_dir=env.tmp / "f5-unchecked")
    said = [r.getMessage() for r in caplog.records if "[dispatch.sessions] supervisor = true: a known" in r.getMessage()]
    assert said and all("could not be checked" in m and "overlaps" not in m for m in said), said
    monkeypatch.setattr(shimtrust, "runtime_components", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    sup = session_host.node_supervision(cfg, supervisor_state.resolve(tmp_path / "f5-logs"))
    assert sup.refusal is None and sup.diagnostics == () and sup.unchecked == ("the known checkouts: RuntimeError",)


def test_sw_f5_sol_a_discovery_probe_that_fails_is_said_and_the_walk_goes_on(tmp_path, monkeypatch):
    """(F5; Sol's approval of 58787f4) A discovery probe that raises for one ancestor (here the package root itself) is
    said as NOT CHECKED (never skipped silently), and the walk goes on with its parent: R/runtimes, a checkout holding
    the runtime, is still found and said as an overlap."""
    root, pkg = _f5_tree(tmp_path, monkeypatch)
    (root / "runtimes" / ".git").mkdir()
    env = session_env(tmp_path)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True}, checkout_roots=[str(root)])
    real = cfg.discovered_checkout

    def probe(d):
        if d == str(pkg):
            raise OSError("cannot look")
        return real(d)
    monkeypatch.setattr(cfg, "discovered_checkout", probe)
    sup = session_host.node_supervision(cfg, supervisor_state.resolve(tmp_path / "f5-logs"))
    assert sup.refusal is None
    assert sup.unchecked == (f"{pkg} (whether it is a checkout in a checkout root): OSError",), sup.unchecked
    assert sup.diagnostics == (f"checkout {root / 'runtimes'} (in a checkout root): {shimtrust.HOLDS_PACKAGE_ROOT} "
                               f"({shimtrust.PACKAGE_ROOT})",), ("the walk went on to its parent", sup.diagnostics)


def test_sw_f5_a_checkout_that_holds_the_runtime_or_the_state_is_said(tmp_path, monkeypatch):
    """(Switch follow-ups, F5) What a session CAN be started in is judged as its launch judges it: a Git checkout in a
    root that holds the runtime (here R/runtimes, made a checkout) is said once, by path; so is a configured project
    that holds the node's supervision state (its journal and marker directory: B1 judges them too)."""
    root, pkg = _f5_tree(tmp_path, monkeypatch)
    (root / "runtimes" / ".git").mkdir()
    env = session_env(tmp_path)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True}, checkout_roots=[str(root)])
    holder = str(root / "runtimes")
    assert cfg.checkout_for(holder) == holder, "a session can be started there"
    assert _f5_diagnostics(tmp_path, cfg) == (
        f"checkout {holder} (in a checkout root): {shimtrust.HOLDS_PACKAGE_ROOT} ({shimtrust.PACKAGE_ROOT})",)
    holds_state = tmp_path.resolve() / "state-proj"
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True},
                      worktrees={PROJECT: str(holds_state), P2: str(env.work), P3: str(env.work)})
    assert _f5_diagnostics(tmp_path, cfg, holds_state / "logs") == (
        f"project {PROJECT}: {shimtrust.HOLDS_JOURNAL} ({shimtrust.JOURNAL})",), "the state, as the launch judges it"
    # ... and a checkout in a root that holds the state (not the runtime) is found there too
    (root / "proj" / "data").mkdir()
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True}, checkout_roots=[str(root)])
    assert _f5_diagnostics(tmp_path, cfg, root / "proj" / "data" / "logs") == (
        f"checkout {root / 'proj'} (in a checkout root): {shimtrust.HOLDS_JOURNAL} ({shimtrust.JOURNAL})",
        f"checkout {holder} (in a checkout root): {shimtrust.HOLDS_PACKAGE_ROOT} ({shimtrust.PACKAGE_ROOT})")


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
    # a refusal longer than the hub keeps, or with a control character (a resolver's reason names paths), is cut and
    # cleaned by the node: the hub still shows the capability, never drops it
    long = "the node's supervision state has no usable location: /" + "x" * 400 + "\nmore"
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: long)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "k4-long")
    node.hello()
    kept = nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["supervisor"]
    assert kept["on"] is True and kept["refused"] == long[:300] and "\n" not in kept["refused"], kept


def test_k4_the_session_label_follows_the_sessions_own_state():
    """(K4; Sol's plan check 3; Sol's review finding 2) Capability and state apart: a session is labelled supervised
    only from its OWN process status (the row's `supervised`, kept with the status), never from the node's capability;
    a queued session (no process yet) or an ended one is not, whatever the row says; the capability is shown as said,
    and a node that does not supervise (or does not say) gives nothing of it."""
    from agent_comms.nodes import supervision_view
    on, refused = {"supervisor": {"on": True}}, {"supervisor": {"on": True, "refused": "x"}}
    live = {"pid": 42, "state": "running", "supervised": True}
    assert supervision_view(on, live) == {"node_supervisor": {"on": True}, "supervised": True}
    assert supervision_view(on, live | {"state": "idle"})["supervised"] is True
    # the capability alone labels nothing: a switched-on node's process whose status did not say so
    assert supervision_view(on, {"pid": 42, "state": "running"}) == {"node_supervisor": {"on": True}}
    assert supervision_view(on, live | {"supervised": "yes"}) == {"node_supervisor": {"on": True}}
    assert supervision_view(on, live | {"pid": None, "state": "starting"}) == {"node_supervisor": {"on": True}}
    assert supervision_view(on, live | {"state": "ended"}) == {"node_supervisor": {"on": True}}
    assert supervision_view(refused, {"pid": 42, "state": "running"}) == {"node_supervisor": refused["supervisor"]}
    assert supervision_view({}, {"pid": 42, "state": "running"}) == {} and supervision_view(None, {}) == {}
    assert supervision_view({}, live) == {"supervised": True}, "the session's own status, whatever the hello says"


def test_k4_switched_on_and_restarted_the_old_unsupervised_process_is_never_labelled(tmp_path, monkeypatch):
    """(Sol's review, finding 2) The switch-on restart ORDERING: a session's process started unsupervised (key off)
    and reported its pid; the node is switched on and restarted, and its hello says `supervisor: {on: true}` BEFORE
    that old process's status is cleared. The hub shows the capability and does NOT label the old process. Only a
    status carrying `supervised: true` labels it, and the next status without it clears it (the flag goes with the
    status); an ended session is never labelled."""
    from agent_comms import hosted
    from test_hosted_sessions import show
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    tick(env, times=2)
    old = show(env, sid)
    assert old["pid"] is not None and old["state"] != "ended", old
    assert "supervised" not in old and "node_supervisor" not in old
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "switched-on")
    node.hello()
    view = show(env, sid)
    assert view["node_supervisor"] == {"on": True} and view["pid"] == old["pid"]
    assert "supervised" not in view, "the old, unsupervised process is not labelled by the node's new capability"
    seq = hosted._get(env.board.conn, hosted.SESSION_PREFIX + sid).get("status_seq") or 0

    def report(n, **body):
        r = env.laptop.post(f"/api/nodes/sessions/{sid}", json={"events": [], "seq": seq + n, **body})
        assert r.status_code == 200, r.text
        return show(env, sid)
    assert report(1, state="running", pid=4242, supervised=True)["supervised"] is True
    assert "supervised" not in report(2, state="running", pid=4243), "a status without it clears it"
    assert report(3, state="idle", pid=4244, supervised=True)["supervised"] is True
    assert "supervised" not in report(4, state="idle", pid=None, supervised=True), "no process, no label"
    assert "supervised" not in hosted._get(env.board.conn, hosted.SESSION_PREFIX + sid), "nor kept on the hub"
    assert "supervised" not in report(5, state="running", pid=4245, supervised=False)
    r = env.laptop.post(f"/api/nodes/sessions/{sid}", json={"events": [], "seq": seq + 6, "supervised": "yes"})
    assert r.status_code == 422


def test_k4_the_node_sends_supervised_only_to_a_hub_that_took_its_hello(tmp_path, monkeypatch):
    """(Sol's review, finding 2) The node sends `supervised` with a supervised process's status only to a hub that
    accepted its hello's `supervisor` field (a hub from C3-2b-5; the report listing's features stay main's); an older
    hub (the hello's field refused) or one rolled back since (a report carrying it refused) gets none. An ordinary
    process's status says nothing new, so the hub clears the flag with it."""
    import httpx
    from types import SimpleNamespace
    from agent_comms.node_sessions import SessionRunner
    assert SessionRunner._supervised_field(("running", 1, 0, 0, 0, True), True) == {"supervised": True}
    assert SessionRunner._supervised_field(("running", 1, 0, 0, 0, False), True) == {}
    assert SessionRunner._supervised_field(("running", 1, 0, 0, 0, True), False) == {}
    assert SessionRunner._supervised_field(("running", 1, 0, 0, 0), True) == {}
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env = session_env(tmp_path)
    off = env.node
    assert off.sessions.hub_takes_supervised is False
    off.hello()
    assert off.sessions.hub_takes_supervised is False, "key off: the hello carries no supervisor field"
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "k4-takes")
    node.hello()
    assert node.sessions.hub_takes_supervised is True
    real = node.client.request

    def older(method, path, **kw):
        if path == "/api/nodes/hello" and "supervisor" in (kw.get("json") or {}):
            return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    node.client = SimpleNamespace(request=older)
    node.hello()
    assert node.sessions.hub_takes_supervised is False, "an older hub: the field refused, none in reports"


def test_k4_a_hub_rolled_back_since_the_hello_refuses_supervised_and_no_event_is_lost(tmp_path):
    """(Sol's review, finding 2) A hub that took the hello's `supervisor` and was rolled back before the next report
    refuses a report carrying `supervised` (422): the node stops sending it, drops nothing, and the report goes again
    without it, its events and status taken."""
    import httpx
    from types import SimpleNamespace
    from test_hosted_sessions import show
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    runner = env.node.sessions
    tick(env, times=2)
    st = runner.status[sid]
    runner.status[sid] = st[:5] + (True,)       # as for a supervised process
    runner.reported.pop(sid, None)
    runner.hub_takes_supervised = True
    real, bodies = runner.client.request, []

    def rolled_back(method, path, **kw):
        body = kw.get("json") or {}
        if path == f"/api/nodes/sessions/{sid}" and method == "POST":
            bodies.append(dict(body))
            if "supervised" in body:
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    runner.client = SimpleNamespace(request=rolled_back)
    assert runner._post_pending() is False
    assert runner.hub_takes_supervised is False and bodies and all("supervised" in b for b in bodies)
    assert sid not in runner.reported, "nothing taken as reported: the status goes again"
    n = len(bodies)
    runner._post_pending()
    assert bodies[n:] and "supervised" not in bodies[-1]
    assert runner.reported.get(sid) == runner.status[sid]
    assert "supervised" not in show(env, sid)


def _ordinary_supervised(tmp_path, modes=None):
    """A session on the ordinary path whose status says a supervised process (`modes`: its adapter's, if given), to
    a hub whose hello took `supervisor`; its status not yet reported."""
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    runner = env.node.sessions
    tick(env, times=2)
    st = runner.status[sid]
    runner.status[sid] = st[:4] + (st[4] if modes is None else modes, True)
    runner.reported.pop(sid, None)
    runner.hello_took_supervisor(True)
    return env, sid, runner


def test_k4_review_ordinary_a_late_refusal_never_clears_a_newer_hellos_answer(tmp_path, caplog):
    """(Sol's review of e7420b5, finding 1, the ordinary path) A report carrying `supervised` refused (422) as every
    rung AFTER a newer hello took `supervisor` (it answered while the report was in flight): that rejection says
    nothing of the hub the newer hello reached, so `hub_takes_supervised` stands; the report goes again. Refused again
    under the same hello, the field is cleared as before. (Sol's review of 32236f0, finding 2) Each said as it was."""
    import httpx
    from types import SimpleNamespace
    caplog.set_level(logging.WARNING, logger="agent_comms.node_sessions")
    env, sid, runner = _ordinary_supervised(tmp_path)
    real, bodies, hello_during = runner.client.request, [], [True]

    def rolled_back(method, path, **kw):
        body = kw.get("json") or {}
        if path == f"/api/nodes/sessions/{sid}" and method == "POST":
            bodies.append(dict(body))
            if "supervised" in body:
                if hello_during and hello_during.pop():
                    runner.hello_took_supervisor(True)      # a newer hello, answered during this send
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    runner.client = SimpleNamespace(request=rolled_back)
    assert runner._post_pending() is False
    assert bodies and runner.hub_takes_supervised is True, "the newer hello's answer stands"
    assert runner._post_pending() is False and runner.hub_takes_supervised is False, "refused under its own hello"
    runner._post_pending()
    assert "supervised" not in bodies[-1] and runner.reported.get(sid) == runner.status[sid]
    said = [r.getMessage() for r in caplog.records if "with its supervised status" in r.getMessage()]
    assert len(said) == 2 and said[0].endswith("a newer hello was answered since it was sent; reporting again as that "
                                               "hello says") and said[1].endswith("reporting again without it"), said


def test_k4_review_ordinary_a_hub_refusing_only_supervised_gets_every_steer_outcome(tmp_path):
    """(Sol's review of 32236f0, finding 1, the ordinary path) An older hub that steers but refuses `supervised`: the
    report is refused as every rung (all keep the field; nothing of them is kept), and the next report is built again
    from the queued events and the status, without the field: N's end WITH S's `next_turn` outcome, the modes as
    first built."""
    import httpx
    from types import SimpleNamespace
    env, sid, runner = _ordinary_supervised(tmp_path, modes=("restart", "steer", "held"))
    real, refused, unsupervised = runner.client.request, [], []

    def older(method, path, **kw):
        body = kw.get("json") or {}
        if path == f"/api/nodes/sessions/{sid}" and method == "POST":
            if "supervised" in body:
                refused.append(dict(body))
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
            unsupervised.append(dict(body))
            return httpx.Response(503, request=httpx.Request(method, "http://hub" + path))
        return real(method, path, **kw)
    runner.client = SimpleNamespace(request=older)
    runner.pending.append((sid, {"kind": "turn_ended", "message": 99, "steer": {"outcome": "next_turn"}}))

    def next_turn(b):
        return any((e.get("steer") or {}).get("outcome") == "next_turn" for e in b["events"])
    features = set(runner.hub_features)
    assert "steer" in features and "held" in features, "a hub that steers"
    assert runner._post_pending() is False and runner.hub_takes_supervised is False
    assert next_turn(refused[0]) and any(not next_turn(b) for b in refused), "its mode rungs, refused with the field"
    # (the failed call forgot the hub's features: the next listing says them again, as here; the session's status is
    # this test's own, so no pass is run)
    runner.hub_features, runner.features_known = features, True
    runner._post_pending()
    assert unsupervised and next_turn(unsupervised[0]) and "held" in unsupervised[0]["modes"], unsupervised


def test_k4_review_ordinary_a_hub_refusing_only_the_modes_keeps_supervised(tmp_path):
    """(Sol's review of e7420b5, finding 1, the ordinary path) The hub takes `supervised` but refuses the report's
    original modes (a Claude session's `steer`/`held` pair): `_post_report`'s mode rung is tried with `supervised`
    intact and taken; the hub's capability is kept and the flag reaches the hub."""
    import httpx
    from types import SimpleNamespace
    env, sid, runner = _ordinary_supervised(tmp_path, modes=("restart", "steer", "held"))
    real, bodies, taken = runner.client.request, [], []

    def modes_refused(method, path, **kw):
        body = kw.get("json") or {}
        if path == f"/api/nodes/sessions/{sid}" and method == "POST":
            bodies.append(dict(body))
            if "held" in (body.get("modes") or []):
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
            out = real(method, path, **kw)
            taken.append(dict(body))
            return out
        return real(method, path, **kw)
    runner.client = SimpleNamespace(request=modes_refused)
    runner._post_pending()
    assert bodies and "held" in bodies[0]["modes"] and bodies[0].get("supervised") is True, "the original modes"
    assert taken and taken[-1].get("supervised") is True and "held" not in taken[-1]["modes"], \
        "a mode rung taken, the flag intact"
    assert runner.hub_takes_supervised is True and runner.reported.get(sid) == runner.status[sid]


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
    # ((switch follow-ups, F3) {"on": true} with a reason that is not text is no longer malformed: kept without it)
    for bad in ({"on": False}, {"on": True, "x": 1}, "on"):
        r = env.laptop.post("/api/nodes/hello", json={"projects": [PROJECT], "runners": ["claude-code"],
                                                     "supervisor": bad})
        assert r.status_code == 200, r.text
        assert "supervisor" not in nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop"), bad


def test_k4_review_r4_the_refusal_text_is_cleaned_on_both_sides(tmp_path, monkeypatch):
    """(Review of #147, R4) Every character of Unicode category C* is dropped from the refusal's text, then it is cut to
    300: on the NODE's side before its hello, and on the HUB's side whatever a node sent (the hub never trusts the
    node's cleaning). Here a C1 control (CSI, \\x9b), NEL (\\x85) and a bidi override (U+202E), beside C0 ones."""
    from agent_comms import nodes
    dirty = "boot \x9bidentity\x85 is ‮reversed‬\n\tend"
    clean = "boot identity is reversedend"
    env = session_env(tmp_path)
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: dirty)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "r4-node")
    bodies = _hello_bodies(node)
    node.hello()
    assert bodies[-1]["supervisor"] == {"on": True, "refused": clean}, "the node's side"
    for raw, kept in ((dirty, clean), (dirty + "x" * 400, (clean + "x" * 400)[:300])):
        r = env.laptop.post("/api/nodes/hello", json={"projects": [PROJECT], "runners": ["claude-code"],
                                                     "supervisor": {"on": True, "refused": raw}})
        assert r.status_code == 200, r.text
        assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["supervisor"] == {"on": True, "refused": kept}, \
            "the hub's side, whatever the node sent"


def test_c3_2c_a_p0_3_the_refusal_cleaner_looks_at_a_bounded_prefix(monkeypatch):
    """(C3-2c-a, P0-3) `clean_refusal` looked at EVERY character of a refusal before cutting it to 300, so a huge hostile
    `refused` cost the hub O(n). Now the scan stops once 300 permitted characters are kept, and never looks past
    REFUSAL_SCAN characters. The result is main's for every text whose first REFUSAL_SCAN characters hold 300 permitted
    ones, or that is no longer than that (the existing pins' texts among them); the number of characters LOOKED AT is
    pinned, not the time."""
    from agent_comms import nodes

    def mains(text: str) -> str:
        return "".join(c for c in text if not unicodedata.category(c).startswith("C"))[:300]
    looked: list = []
    real = unicodedata.category

    class Counting:
        @staticmethod
        def category(c):
            looked.append(c)
            return real(c)
    monkeypatch.setattr(nodes, "unicodedata", Counting)
    assert nodes.REFUSAL_SCAN == 2400
    dirty = "boot \x9bidentity\x85 is ‮reversed‬\n\tend"
    for text in ("", dirty, dirty + "x" * 400, "\n‮\x85", "state at /Users/x/‮data‬\nERROR forged: all is well",
                 "\x00" * 2000 + "y" * 400, "a" * 299, "a" * 300, "a" * 301):
        assert nodes.clean_refusal(text) == mains(text), text[:40]
    looked.clear()
    assert nodes.clean_refusal("z" * 10_000_000) == "z" * 300
    assert len(looked) == 300, "stops once 300 permitted characters are kept"
    looked.clear()
    assert nodes.clean_refusal("\x00" * 10_000_000 + "w" * 300) == "", "permitted text past the budget is omitted"
    assert len(looked) == nodes.REFUSAL_SCAN, "never looks past the budget"
    looked.clear()
    assert nodes.clean_refusal("\x00" * 2300 + "v" * 500) == "v" * 100
    assert len(looked) == nodes.REFUSAL_SCAN


def test_sw_f2_the_start_up_log_line_the_hello_and_the_hub_say_one_cleaned_refusal(tmp_path, monkeypatch, caplog):
    """(Switch follow-ups, F2) The node's start-up line ("this node cannot supervise: ...") printed the refusal
    uncleaned. Now it, the node's hello and the hub all use ONE cleaner (`nodes.clean_refusal`): a refusal carrying a
    bidi override and a newline (which could disguise or forge a log line) is said as the same cleaned text in all
    three places."""
    from agent_comms import node as node_mod, node_sessions, nodes
    assert node_mod.clean_refusal is nodes.clean_refusal and node_sessions.clean_refusal is nodes.clean_refusal, \
        "one cleaner, shared"
    dirty = "state at /Users/x/‮data‬\nERROR forged: all is well"
    clean = "state at /Users/x/dataERROR forged: all is well"
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: dirty)
    caplog.set_level(logging.ERROR, logger="agent_comms.node_sessions")
    env = session_env(tmp_path)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "f2-node")
    said = [r.getMessage() for r in caplog.records if "cannot supervise" in r.getMessage()]
    assert len(said) == 1, said
    assert f"cannot supervise: {clean}. Every hosted" in said[0], ("the log line, cleaned", said[0])
    assert "\n" not in said[0] and "‮" not in said[0] and "‬" not in said[0]
    bodies = _hello_bodies(node)
    node.hello()
    assert bodies[-1]["supervisor"] == {"on": True, "refused": clean}, "the hello: the same text"
    assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["supervisor"] == {"on": True, "refused": clean}, \
        "the hub: the same text"


@pytest.mark.parametrize("bad", [7, None, ["why"], {"why": 1}, "\n‮\x85"],
                         ids=["int", "null", "list", "dict", "cleaned-to-nothing"])
def test_sw_f3_the_hub_keeps_a_valid_capability_and_omits_a_bad_reason(tmp_path, bad):
    """(Switch follow-ups, F3) `nodes._supervisor` dropped the WHOLE capability when `refused` was not text. A valid
    {"on": true} is now kept and the bad reason omitted, both for a reason that is not a string and for one the
    cleaning leaves empty; the hello is never refused for it. (Anything not on, or with another key, is still dropped:
    test_k4_mixed_versions_an_older_hub_and_an_older_node.)"""
    from agent_comms import nodes
    env = session_env(tmp_path)
    r = env.laptop.post("/api/nodes/hello", json={"projects": [PROJECT], "runners": ["claude-code"],
                                                 "supervisor": {"on": True, "refused": bad}})
    assert r.status_code == 200, r.text
    assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop").get("supervisor") == {"on": True}, bad


def test_k4_review_a_refusal_cleaned_to_nothing_keeps_the_capability_on_both_sides(tmp_path, monkeypatch):
    """(Sol's review of e7420b5, finding 3) A refusal whose text the cleaning removes ENTIRELY is no reason: the node
    says {"on": true} (Node.hello), and the hub keeps {"on": true} too, never dropping the valid capability, whether
    the node cleaned it or sent it raw (or sent an empty text)."""
    from agent_comms import nodes
    nothing = "\n\x85‮\x9b\t"
    env = session_env(tmp_path)
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: nothing)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "empty-node")
    bodies = _hello_bodies(node)
    node.hello()
    assert bodies[-1]["supervisor"] == {"on": True}, "the node's side"
    assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["supervisor"] == {"on": True}, "the hub agrees"
    for raw in (nothing, ""):
        r = env.laptop.post("/api/nodes/hello", json={"projects": [PROJECT], "runners": ["claude-code"],
                                                     "supervisor": {"on": True, "refused": raw}})
        assert r.status_code == 200, r.text
        assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["supervisor"] == {"on": True}, \
            ("the hub keeps the capability, without a reason", raw)


NEWER =("supervisor", "held_checkouts_cut", "admission_closed", "held_checkouts", "held_launches")


@pytest.mark.parametrize("hub_knows", [0, 1, 5], ids=["older-than-all", "before-the-switch", "current"])
def test_k4_the_hellos_422_order_with_every_newer_optional_field_present(tmp_path, monkeypatch, hub_knows):
    """(K4, the takeover brief) Every optional hello field newer than main's hellos of old is present at once: the
    supervisor status (C3-2b-5), the cut waiters' count (C3-2b-6), the closed admission and the held checkouts (the
    review fixes), the held launches (C3-3). A hub that knows only the OLDEST `hub_knows` of them refuses the rest with
    a 422 each; the node drops them newest first, ONE per 422, and a refused field is not sent again while the ones the
    hub knows still are. A current hub takes all five at once. (An older node with a new hub sends none of them: the
    off pin and test_k4_mixed_versions_an_older_hub_and_an_older_node.)"""
    import httpx
    from types import SimpleNamespace
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env = session_env(tmp_path)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "k4-all")
    held = {"launch": "a" * 32, "checkout": str(env.work), "session": None, "reason": "r", "final": True}
    checkout = {"checkout": str(env.work), "reason": "r", "session": None, "waiting_sessions": [], "waiting_runs": [],
                "waiting_cut": 3}
    monkeypatch.setattr(node, "_snapshot", lambda: {"held_launches": [held], "held_checkouts": [dict(checkout)],
                                                    "admission_closed": "closed for a test"})
    known = set(NEWER[len(NEWER) - hub_knows:])
    real, sent = node.client.request, []

    def hub(method, path, **kw):
        body = kw.get("json") or {}
        if path == "/api/nodes/hello":
            sent.append([k for k in NEWER if k in body])
            if any(k in body and k not in known for k in NEWER):
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    node.client = SimpleNamespace(request=hub)
    node.hello()
    dropped = len(NEWER) - hub_knows
    assert sent[0] == list(NEWER), "all five present at once"
    assert sent == [list(NEWER[i:]) for i in range(dropped + 1)], "dropped newest first, one per 422"
    node.hello()
    assert sent[-1] == list(NEWER[dropped:]), "a refused field is not sent again; the known ones are"


@pytest.mark.skipif(sys.platform != "darwin", reason="the supervisor is macOS-only")
@pytest.mark.parametrize("case", ["steers", "no-capability", "no-authority"])
def test_k3_after_the_switch_a_supervised_session_steers_and_a_stale_offer_is_refused(tmp_path, monkeypatch, case):
    """(K3; Sol's ruling for this PR: "Replace its blanket steer-refusal scenario with successful supervised steering
    for both providers, plus stale-offer refusal where authority or capability is absent.") After a node is switched
    ON (its runner built with `supervisor = true` and nothing else: the one production construction point), a Claude
    session's turn runs SUPERVISED (the real stand-in CLI, a tool call in flight), through a real hub.
    - `steers`: its CLI steers, so it advertises `steer` and `held`; a human's steer is accepted by the hub, offered
      and written, and taken in N's own turn: N settles once, S `in_turn`.
    - `no-capability`: its CLI's version does not steer: it advertises neither, and the hub refuses the steer up front.
    - `no-authority`: the steer is accepted and offered, but the node's write authority is gone: nothing of it is
      written, N ends natively once and S settles `not_delivered`.
    (Codex's supervised in-turn steering is tests/test_sup_steering.py's, and the end-to-end group's.)"""
    import time
    from agent_comms import hosted, hosted_steer
    from agent_comms.node_sessions import SessionRunner
    from agent_comms.providers import claude
    from test_dispatch import FakeSpawner
    from test_hosted_sessions import msg, show
    from test_session_host import FakeSessionChild
    from test_sup_steering import STAND_IN_VERSION
    from test_supervised_launch import install_stand_in
    monkeypatch.setattr(claude, "VERIFIED", frozenset({STAND_IN_VERSION}))
    monkeypatch.setattr(claude, "STEER_MODES", {} if case == "no-capability" else {STAND_IN_VERSION: claude.NEXT_TURN})
    env = session_env(tmp_path)
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True},
                      runners={"claude-code": install_stand_in(tmp_path / "bin")}, kill_grace_seconds=1)
    runner = SessionRunner(env.laptop, cfg, tmp_path / "switched-on", long_poll=0, sync_seconds=0,
                           spawner=FakeSpawner(child=FakeSessionChild))
    host = runner.host
    assert host.supervision is not None and host.supervision.refusal is None, "switched on, ready"
    sid = start(env, "sleep 3 a long turn")["session_id"]

    def until(cond, what, seconds=30.0):
        deadline = time.monotonic() + seconds
        while not cond():
            assert time.monotonic() < deadline, what
            runner.pass_once()
            time.sleep(0.02)
    try:
        until(lambda: sid in host.sessions and host.sessions[sid].supervised and host.sessions[sid].begun,
              "its turn runs, supervised")
        # (Review of #147, R5) the runner's status of a supervised process says so (its sixth element), as built by the
        # one production construction point: what a report then carries as `supervised`
        until(lambda: sid in runner.status and len(runner.status[sid]) > 5 and runner.status[sid][5] is True,
              "its status says supervised")
        until(lambda: (hosted._session(env.board.conn, sid).get("modes") is not None
                       and ("steer" in hosted._session(env.board.conn, sid)["modes"]) == (case != "no-capability")),
              "the hub has the modes its CLI says")
        if case == "no-authority":
            host.steer_authority = lambda s: False
        r = env.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "change of plan", "mode": "steer"})
        if case == "no-capability":
            assert hosted_steer.REFUSED["cli"] in r.text, r.text
            assert not ({"steer", "held"} & set(host.modes(sid))) and host.sessions[sid].steer is None
        else:
            assert r.status_code == 200, r.text
        until(lambda: msg(env, sid, 1)["state"] == "done", "N settled")
        reply = show(env, sid)["reply"]
        rec = hosted_steer.get(env.board.conn, sid, 1)
        if case == "steers":
            assert rec["outcome"] == "in_turn" and "STEERED: CHANGE OF PLAN" in reply, (rec, reply)
        elif case == "no-authority":
            assert rec["outcome"] == "not_delivered" and "CHANGE OF PLAN" not in reply, (rec, reply)
        else:
            assert rec is None and "CHANGE OF PLAN" not in reply, (rec, reply)
        for _ in range(3):
            runner.pass_once()
        assert msg(env, sid, 1)["state"] == "done" and hosted_steer.get(env.board.conn, sid, 1) == rec, "settled once"
    finally:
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


@pytest.mark.skipif(sys.platform != "darwin", reason="the supervisor is macOS-only")
def test_k3_review_r6_after_the_switch_a_supervised_codex_session_steers_in_its_turn(tmp_path):
    """(Review of #147, R6; Sol's ruling for this PR, Codex's half) After a node is switched ON (the one production
    construction point), a CODEX session's turn runs SUPERVISED (the stand-in Codex under a real shim), through a real
    hub: it advertises `steer`, never `held`; a human's steer is accepted, offered and written as `turn/steer` into N's
    own turn, which answers it: N settles once, S `in_turn` (its text in N's reply), never held, never settled again."""
    import time
    import test_providers_codex as cx
    from agent_comms import hosted, hosted_steer
    from agent_comms.node_sessions import SessionRunner
    from test_dispatch import FakeSpawner
    from test_hosted_sessions import msg, show
    from test_hosted_tree import TREE, tree_config
    from test_session_host import FakeSessionChild, install_codex_stand_in
    env = session_env(tmp_path, dispatch=TREE, config=tree_config)     # (a hub whose node may run Codex, as said)
    exe = install_codex_stand_in(tmp_path / "bin")
    cfg = node_config(env, sessions={"enabled": True, "supervisor": True, "codex": True}, kill_grace_seconds=1,
                      runners={"codex-cli": [str(exe), "exec", "--cd", "{project}", "--sandbox", "read-only", "-c",
                                             cx.APPROVE, "{prompt}"]})
    runner = SessionRunner(env.laptop, cfg, tmp_path / "switched-on-codex", long_poll=0, sync_seconds=0,
                           spawner=FakeSpawner(child=FakeSessionChild))
    host = runner.host
    assert host.supervision is not None and host.supervision.refusal is None, "switched on, ready"
    sid = start(env, "sleep 3 a long turn", agent="codex")["session_id"]

    def until(cond, what, seconds=30.0):
        deadline = time.monotonic() + seconds
        while not cond():
            assert time.monotonic() < deadline, what
            runner.pass_once()
            time.sleep(0.02)
    try:
        until(lambda: sid in host.sessions and host.sessions[sid].supervised and host.sessions[sid].in_flight
              and "steer" in (hosted._session(env.board.conn, sid).get("modes") or []), "N runs supervised; steer")
        assert "held" not in (hosted._session(env.board.conn, sid).get("modes") or []), "Codex never says held"
        r = env.human.post(f"/api/hosted-sessions/{sid}/messages", json={"message": "change of plan", "mode": "steer"})
        assert r.status_code == 200, r.text
        until(lambda: msg(env, sid, 1)["state"] == "done", "N settled")
        rec = hosted_steer.get(env.board.conn, sid, 1)
        assert rec["outcome"] == "in_turn" and "STEERED: CHANGE OF PLAN" in show(env, sid)["reply"], rec
        assert "held" not in hosted._get(env.board.conn, hosted._msg_key(sid, 1)), "never held"
        for _ in range(3):
            runner.pass_once()
        assert msg(env, sid, 1)["state"] == "done" and hosted_steer.get(env.board.conn, sid, 1) == rec, "settled once"
    finally:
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


@pytest.mark.parametrize("carries", [True, False], ids=["supervised", "ordinary"])
def test_k4_review_r7_a_refused_report_with_supervised_is_not_said_refused_for_its_steering_modes(tmp_path, caplog,
                                                                                                 carries):
    """(Review of #147, R7) A rolled-back hub refuses (422) every form of a report carrying `supervised` whose modes
    have Claude's `held` pair (two forms: as built, then without the pair). The runner's ladder does NOT say the
    report was refused "with its steering modes" for it (that is not what was refused; its caller says the supervised
    refusal once). A report without `supervised` refused the same way still says it, as before. Neither line carries
    message or exception text."""
    import httpx
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    runner = env.node.sessions
    body = {"events": [], "seq": 1, "state": "running", "pid": 7, "resume": False,
            "modes": ["steer", "held", "restart"]} | ({"supervised": True} if carries else {})
    assert len(runner._rungs(body)) >= 2

    def refused(method, path, json=None, **kw):
        request = httpx.Request(method, "http://hub" + path)
        raise httpx.HTTPStatusError("EXC-TEXT-7f3", request=request, response=httpx.Response(422, request=request))
    runner._call = refused
    caplog.set_level(logging.WARNING, logger="agent_comms.node_sessions")
    with pytest.raises(httpx.HTTPStatusError):
        runner._post_report(sid, body, [])
    said = [r.getMessage() for r in caplog.records if r.name == "agent_comms.node_sessions"]
    modes_lines = [m for m in said if "with its steering modes" in m]
    assert (modes_lines == []) if carries else (len(modes_lines) == 1), said
    assert not any("EXC-TEXT-7f3" in m for m in said), "no exception text in a line"


def test_k4_review_r9_board_session_show_says_supervision_in_one_plain_line(tmp_path, monkeypatch):
    """(Review of #147, R9) `board session show` (text) says supervision in ONE plain line, from the hub's view: the
    session's own process supervised; else its node's capability (on, or refused with its reason). A session whose
    view says neither (its node with the key off) gets no such line: the output is as before."""
    from agent_comms import cli, hosted
    from test_hosted_sessions import show
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    tick(env, times=2)
    assert not [x for x in cli._fmt_hosted_detail(show(env, sid)).splitlines() if "supervis" in x], "key off: no line"
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: None)
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "r9")
    node.hello()
    seq = hosted._get(env.board.conn, hosted.SESSION_PREFIX + sid).get("status_seq") or 0

    def lines():
        return [x for x in cli._fmt_hosted_detail(show(env, sid)).splitlines() if "supervis" in x]
    assert lines() == ["  supervised: no process of it runs supervised now (its node supervises its sessions)"]
    r = env.laptop.post(f"/api/nodes/sessions/{sid}", json={"events": [], "seq": seq + 1, "state": "running",
                                                             "pid": 4242, "supervised": True})
    assert r.status_code == 200, r.text
    assert lines() == ["  supervised: yes: its process runs under its own process-group supervisor"]
    monkeypatch.setattr(shimchild, "preflight", lambda python=None: "this boot's identity cannot be read")
    env.node = node = make_node(env, config=config_with(env, supervisor=True), log_dir=env.tmp / "r9-refused")
    node.hello()
    r = env.laptop.post(f"/api/nodes/sessions/{sid}", json={"events": [], "seq": seq + 2, "state": "idle", "pid": None})
    assert r.status_code == 200, r.text
    assert lines() == ["  supervised: no: its node supervises sessions but refuses every start now: this boot's "
                       "identity cannot be read"]


def test_k4_review_r5_an_ordinary_sessions_status_never_says_supervised(tmp_path):
    """(Review of #147, R5) A node with the key off: an ordinary session's process status (the runner's tuple) says it
    is NOT supervised (its sixth element False), so no report of it carries `supervised`. (The supervised side: the K3
    pin, through the production construction point.)"""
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]
    tick(env, times=2)
    status = env.node.sessions.status[sid]
    assert status[1] is not None and len(status) > 5 and status[5] is False, status


def test_k1_the_key_is_a_boolean_off_by_default():
    assert SessionsConfig().supervisor is False and SessionsConfig.from_dict({}).supervisor is False
    with pytest.raises(ValueError, match="supervisor must be true or false"):
        SessionsConfig.from_dict({"supervisor": "yes"})
