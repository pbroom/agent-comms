"""The supervisor's trust boundary, stated, and its cheap checks (agent_comms/shimtrust.py, called once by
`shimlaunch.launch`; the bootstrap's origin check in agent_comms/shimchild.py). DESIGN_NOTES "The supervisor's trust
boundary (stated; cheap checks)".

REAL processes where a process is involved (macOS): the shims are this test's own children, through
tests/test_shim_launch.py's `Env` and tests/test_groupshim.py's `Kit`; nothing is signalled but through its own handle,
every wait is bounded, every shim is stopped and reaped through its handle in the fixtures' `finally`. Ownership and
modes are simulated through the checks' injectable `stat` (no real chown)."""
from __future__ import annotations

import ast
import importlib.machinery
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import groupshim, hostlog, shimchild, shimlaunch, shimtrust   # noqa: E402

from test_groupshim import ROOT, read_json, shim_exit, wait_for   # noqa: E402
from test_session_host import SID as HSID, henv, open_session   # noqa: E402,F401 (the fixture)
from test_shim_launch import Env, kit  # noqa: E402,F401 (the fixture)
from test_shim_static import _imports, _modules   # noqa: E402

PACKAGE_ROOT = shimchild._PACKAGE_ROOT
STDLIB_NAMES = ("json", "hmac", "hashlib", "select", "threading", "ctypes", "signal")   # (each imported by the shim)


@pytest.fixture
def env(kit):
    return Env(kit)


class Spawns:
    """Every shim spawn `ShimChild._launch` makes (it still makes them: a mutant that skips the check is seen)."""

    def __init__(self, monkeypatch):
        self.calls = []
        real = shimchild.ShimChild._launch.__func__

        def launch(cls, **kw):
            self.calls.append(kw)
            return real(cls, **kw)
        monkeypatch.setattr(shimchild.ShimChild, "_launch", classmethod(launch))


def nothing_left(env) -> bool:
    return env.ids() == [] and env.groups.entries == {} and env.owners.parked() == [] and \
        os.listdir(env.markers) == []


def fake_runtime(base: Path) -> tuple[Path, Path]:
    """A package root holding the four package files the shim loads (0644, their directory 0755) and an interpreter
    target (0755) beside it, under `base`: what B2 looks at, nothing that runs."""
    root = base / "root"
    (root / "agent_comms").mkdir(parents=True)
    (root / "agent_comms").chmod(0o755)
    for name in shimtrust.SHIM_PACKAGE_FILES:
        src = root / "agent_comms" / name
        src.write_text("")
        src.chmod(0o644)
    target = base / "system" / "python3.12"
    target.parent.mkdir(parents=True)
    target.write_text("")
    target.chmod(0o755)
    return root, target


def with_stat(changes: dict):
    """A `stat` that answers as os.stat does, with (uid, mode) replaced for the RESOLVED paths in `changes`; every
    path it was asked about is in `.asked`."""
    asked = []

    def fake(path):
        asked.append(path)
        st = os.stat(path)
        if path not in changes:
            return st
        uid, mode, *nlink = changes[path]          # (review round 5, V3: an optional link count)
        t = list(st)
        t[stat.ST_MODE], t[stat.ST_UID] = mode, uid
        if nlink:
            t[stat.ST_NLINK] = nlink[0]
        return os.stat_result(t)
    fake.asked = asked
    return fake


# ---------------------------------------------------------------- B1: the runtime outside the checkout


def test_evidence_1_a_launch_from_this_checkouts_runtime_into_a_temporary_checkout_succeeds(env):
    """Evidence 1. The interpreter and the package as this checkout runs them (`sys.executable`, the package root the
    shim imports from): the checkout is a temporary directory, outside both, so the default passes and nothing has to
    be arranged. The launch starts, is accepted, its CLI runs and exits, and it is released on its proof."""
    assert shimtrust.check(env.cwd, PACKAGE_ROOT, sys.executable) is None, (PACKAGE_ROOT, sys.executable)
    la = env.launch(env.kit.argv(exit=0, started=env.kit.path("started")))
    assert la.outcome == shimlaunch.STARTED and la.accept(env.groups) is True, (la.outcome, la.error)
    assert wait_for(lambda: Path(env.kit.path("started")).exists()), "the CLI ran"
    assert shim_exit(la.handle) == groupshim.EXIT_EMPTY, la.handle.events
    assert env.release(la) == shimlaunch.RELEASED
    assert env.ids() == [] and env.groups.entries == {} and env.owners.parked() == []


def test_evidence_1_the_check_runs_once_first_and_with_no_host_lock_held(env, monkeypatch):
    """The one call is made before anything else of the launch (no shim, no record, no entry yet), on a thread inside
    no host-lock boundary (`hostlog.depth()` 0) and not holding the registry lock."""
    seen, real = [], shimtrust.require

    def require(*a, **k):
        seen.append((hostlog.depth(), env.groups.lock._is_owned(), env.ids(), dict(env.groups.entries),
                     env.owners.parked()))
        return real(*a, **k)
    monkeypatch.setattr(shimtrust, "require", require)
    spawns = Spawns(monkeypatch)
    la = env.launch(env.kit.argv(exit=0))
    assert la.outcome == shimlaunch.STARTED
    assert seen == [(0, False, [], {}, [])] and len(spawns.calls) == 1, seen


def test_a_sibling_whose_name_extends_the_package_roots_passes():
    """Path components, never a string prefix: `<root>-sibling` is neither inside the package root nor holds it."""
    assert shimtrust.within("/a/bc", "/a/b") is False and shimtrust.within("/a/b/c", "/a/b") is True
    assert shimtrust.within("/a/b", "/a/b") is True and shimtrust.within("/a", "/a/b") is False
    sibling = PACKAGE_ROOT + "-sibling"
    assert shimtrust.within(sibling, PACKAGE_ROOT) is False and shimtrust.within(PACKAGE_ROOT, sibling) is False
    assert shimtrust.shares_checkout(sibling, PACKAGE_ROOT, sys.executable) is None


def test_another_spelling_of_the_same_directory_is_caught_by_identity(tmp_path):
    """Containment by identity: the Data volume's firmlinked spelling of a directory, and a case variant on a
    case-insensitive volume, are the same directory as the resolved path, although no component matches."""
    real = shimtrust.resolved(str(tmp_path))
    spellings = ["/System/Volumes/Data" + real, real.swapcase()]
    tried = [s for s in spellings if os.path.exists(s) and s != real]
    if not tried:
        pytest.skip("no second spelling of a directory exists on this volume")
    inner = tmp_path / "inner"
    inner.mkdir()
    for s in tried:
        assert shimtrust.within(str(inner), s) is True, s
        assert shimtrust.shares_checkout(s, str(inner), sys.executable) == (shimtrust.HOLDS_PACKAGE_ROOT,
                                                                            shimtrust.PACKAGE_ROOT), s


@pytest.mark.parametrize("case", ["holds-package-root", "is-package-root", "inside-package-root",
                                  "symlink-to-package-root", "holds-interpreter", "holds-interpreter-target"])
def test_evidence_2_a_checkout_sharing_the_runtime_is_refused_before_anything(env, monkeypatch, tmp_path, case):
    """Evidence 2. A supervised launch whose checkout holds the package root the shim imports from (its parent; the
    root itself), is inside it, reaches it through a symlink, or holds the interpreter the shim will run (the path it is
    started by; that path's resolved target) is REFUSED before anything of it exists: no shim spawned, no CLI started,
    no journal record, no registry entry, no owner parked, no marker; the refusal's reason is a fact (codes, no path)."""
    python = None
    reason, what = shimtrust.HOLDS_PACKAGE_ROOT, shimtrust.PACKAGE_ROOT
    if case == "holds-package-root":
        cwd = str(Path(PACKAGE_ROOT).parent)
    elif case == "is-package-root":
        cwd = PACKAGE_ROOT
    elif case == "inside-package-root":
        cwd, reason = str(Path(PACKAGE_ROOT) / "tests"), shimtrust.INSIDE_PACKAGE_ROOT
    elif case == "symlink-to-package-root":
        cwd = str(tmp_path / "link")
        os.symlink(Path(PACKAGE_ROOT) / "tests", cwd)
        reason = shimtrust.INSIDE_PACKAGE_ROOT
    elif case == "holds-interpreter":
        work = tmp_path / "work"
        (work / "bin").mkdir(parents=True)
        os.symlink(shimtrust.resolved(sys.executable), work / "bin" / "python")
        cwd, python = str(work), str(work / "bin" / "python")
        reason, what = shimtrust.HOLDS_INTERPRETER, shimtrust.INTERPRETER
    else:
        work = tmp_path / "work"
        work.mkdir()
        (work / "python3").write_text("")       # (never run: refused before anything)
        (work / "python3").chmod(0o755)
        outside = tmp_path / "venv" / "bin"
        outside.mkdir(parents=True)
        os.symlink(work / "python3", outside / "python")
        cwd, python = str(work), str(outside / "python")
        reason, what = shimtrust.HOLDS_INTERPRETER, shimtrust.INTERPRETER_TARGET
    spawns = Spawns(monkeypatch)
    started = env.kit.path("started")
    with pytest.raises(shimtrust.SharesCheckout) as e:
        env.launch(env.kit.argv(exit=0, started=started), cwd=cwd, python=python)
    assert (e.value.reason, e.value.what) == (reason, what)
    assert e.value.errno == 1 and "/" not in str(e.value), str(e.value)
    assert spawns.calls == [] and not Path(started).exists(), "no shim spawned, no CLI started"
    assert nothing_left(env), (env.ids(), env.groups.entries, env.owners.parked(), os.listdir(env.markers))


def test_evidence_2_through_the_session_host_the_refusal_ends_the_start_and_is_logged_as_facts(tmp_path,
                                                                                            monkeypatch, caplog):
    """The session host's supervised start (its test-only seam) into a checkout that holds the package root: the
    launch raises before anything exists, the session ends as main ends one whose spawn failed, and the host logs
    the refusal as facts (the type's name and the errno; no path). No record, no entry, nothing parked."""
    from conftest import PROJECT
    from agent_comms.dispatch import DispatchConfig
    from agent_comms.session_host import SessionHost
    from test_supervised_launch import SID, Sup, install_stand_in
    work = tmp_path / "checkout"
    root, _ = fake_runtime(work / "runtime")
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    sup = Sup(tmp_path)
    try:
        config = DispatchConfig.from_dict({"runners": {"claude-code": install_stand_in(tmp_path / "bin")},
                                           "worktrees": {PROJECT: str(work)}, "timeout_minutes": 30,
                                           "kill_grace_seconds": 1})
        host = SessionHost(config, sup.log_dir, supervision=sup.supervision, kill_grace_seconds=1)
        host.open(SID, agent="claude", runtime="claude-code", project=PROJECT)
        host.send(SID, "hello", message_id="1")
        caplog.set_level(logging.WARNING, logger="agent_comms")
        host.tick()
        [a] = host.reserved_attempts()
        host.run_attempt(a)
        assert a.launch is None and isinstance(a.error, shimtrust.SharesCheckout), (a.launch, a.error)
        assert a.error.reason == shimtrust.HOLDS_PACKAGE_ROOT
        host.attach_attempts()
        host.tick()
        hostlog.flush(5)
        assert host.sessions[SID].ended and sup.seen == []
        assert sup.ids() == [] and host.groups.entries == {} and sup.owners.parked() == []
        lines = [r.getMessage() for r in caplog.records if "could not start session" in r.getMessage()]
        assert lines == [f"could not start session {SID}: SharesCheckout errno=1"], lines
    finally:
        sup.cleanup()


R1_CASES = {
    "package-dir-symlink": ("checkout-holds-package-dir", "package directory"),
    "inside-resolved-package-dir": ("checkout-inside-package-dir", "package directory"),
    "shim-file-symlink": ("checkout-holds-shim-source", "shim source"),
    "init-symlink": ("checkout-holds-package-file", "package file __init__.py"),
    "node_groups-symlink": ("checkout-holds-package-file", "package file node_groups.py"),
    "hostlog-symlink": ("checkout-holds-package-file", "package file hostlog.py"),
    "unchanged": None,
}


@pytest.mark.parametrize("case", list(R1_CASES))
def test_r1_every_resolved_runtime_component_is_checked_with_real_symlinks(env, monkeypatch, tmp_path, case):
    """(Review round 1, R1) An installed runtime whose package root and interpreter are OUTSIDE the supervised checkout,
    but whose package directory is a symlink into it (or the checkout is inside that directory's resolved target), or
    whose `groupshim.py`, `__init__.py`, `node_groups.py` or `hostlog.py` (every package file the shim loads) is a
    symlink to a file inside it: REFUSED before anything exists, naming the component. Real symlinks in a temporary
    tree, a real copy of the package. The same runtime with no symlink launches, runs and is released."""
    work = tmp_path / "work"            # the supervised checkout
    work.mkdir()
    root = tmp_path / "runtime" / "root"
    root.mkdir(parents=True)
    pkg, cwd = root / "agent_comms", str(work)
    copy = lambda dst: shutil.copytree(Path(ROOT) / "agent_comms", dst,      # noqa: E731
                                       ignore=shutil.ignore_patterns("__pycache__"))
    if case == "package-dir-symlink":
        copy(work / "agent_comms")
        os.symlink(work / "agent_comms", pkg)
    elif case == "inside-resolved-package-dir":
        copy(tmp_path / "elsewhere" / "agent_comms")
        os.symlink(tmp_path / "elsewhere" / "agent_comms", pkg)
        cwd = str(tmp_path / "elsewhere" / "agent_comms" / "sub")
        os.mkdir(cwd)
    else:
        copy(pkg)
        if case != "unchanged":
            name = {"shim-file-symlink": "groupshim.py", "init-symlink": "__init__.py",
                    "node_groups-symlink": "node_groups.py", "hostlog-symlink": "hostlog.py"}[case]
            shutil.copy2(pkg / name, work / name)
            (pkg / name).unlink()
            os.symlink(work / name, pkg / name)
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    spawns = Spawns(monkeypatch)
    started = env.kit.path("started")
    if R1_CASES[case] is None:
        la = env.launch(env.kit.argv(exit=0, started=started), cwd=cwd)
        assert la.outcome == shimlaunch.STARTED and la.accept(env.groups) is True, (la.outcome, la.error)
        assert wait_for(lambda: Path(started).exists()), "the CLI ran"
        assert shim_exit(la.handle) == groupshim.EXIT_EMPTY and env.release(la) == shimlaunch.RELEASED
        return
    with pytest.raises(shimtrust.SharesCheckout) as e:
        env.launch(env.kit.argv(exit=0, started=started), cwd=cwd)
    assert (e.value.reason, e.value.what) == R1_CASES[case]
    assert spawns.calls == [] and not Path(started).exists(), "no shim spawned, no CLI started"
    assert nothing_left(env), (env.ids(), env.groups.entries, env.owners.parked(), os.listdir(env.markers))


def test_r1_the_components_are_every_package_file_the_shim_loads_and_every_origin_the_bootstrap_accepts():
    """B1's package files are exactly the `agent_comms` modules the shim's own command loads (asked of a child run with
    `-I -S` and the package root appended, as the bootstrap runs), and every origin the bootstrap verifies is one of
    them, compared the same way (resolved)."""
    probe = ("import sys, os; sys.path.append(sys.argv[1]); import agent_comms.groupshim; "
             "print('\\n'.join(sorted(os.path.basename(m.__file__) for n, m in list(sys.modules.items()) "
             "if n.split('.')[0] == 'agent_comms')))")
    out = subprocess.run([sys.executable, "-I", "-S", "-c", probe, PACKAGE_ROOT], capture_output=True, text=True,
                         timeout=30, cwd="/", env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    assert sorted(out.stdout.split()) == sorted(shimtrust.SHIM_PACKAGE_FILES), out.stdout
    # (Review round 3, R5) the ONE list: the bootstrap checks exactly these files, as B1 and B2 examine them
    assert repr(shimtrust.SHIM_PACKAGE_FILES) in shimchild._BOOT
    assert "os.path.realpath(s.origin)" in shimchild._BOOT


# ---------------------------------------------------------------- B2: the fixed runtime paths


def test_evidence_3_a_system_owned_interpreter_target_and_an_interpreter_symlink_pass(tmp_path):
    """Evidence 3. Ownership is not judged: a root-owned (uid 0), not group- or world-writable interpreter target,
    reached through a venv's `python` symlink, passes; so do a root-owned package and shim file. The interpreter is
    judged at its RESOLVED target (that is the path asked about, never the symlink). The symlink's own directory is
    not judged (here 0775, group-writable): DESIGN_NOTES says why."""
    root, target = fake_runtime(tmp_path)
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_bin.chmod(0o775)
    os.symlink(target, venv_bin / "python")
    r = shimtrust.resolved
    fake = with_stat({r(str(target)): (0, stat.S_IFREG | 0o755),
                      r(str(root / "agent_comms")): (0, stat.S_IFDIR | 0o755),
                      r(str(root / "agent_comms" / "groupshim.py")): (0, stat.S_IFREG | 0o644)})
    work = tmp_path / "work"
    work.mkdir()
    assert shimtrust.check(str(work), str(root), str(venv_bin / "python"), stat=fake) is None
    fake.asked.clear()
    assert shimtrust.writable_runtime(str(root), str(venv_bin / "python"), stat=fake) is None
    assert fake.asked == [r(str(root / "agent_comms" / "groupshim.py")), r(str(root / "agent_comms")),
                          r(str(target))] + [r(str(root / "agent_comms" / n)) for n in shimtrust.SHIM_PACKAGE_FILES
                                             if n != "groupshim.py"], fake.asked
    assert shimtrust.check(str(work), PACKAGE_ROOT, sys.executable) is None, "this checkout's own runtime passes"


SIX = [shimtrust.SHIM_FILE, shimtrust.PACKAGE_DIR, shimtrust.INTERPRETER_TARGET, "package file __init__.py",
       "package file node_groups.py", "package file hostlog.py"]


@pytest.mark.parametrize("bits", [0o020, 0o002], ids=["group-writable", "world-writable"])
@pytest.mark.parametrize("which", SIX)
def test_evidence_4_each_fixed_path_group_or_world_writable_is_refused(tmp_path, which, bits):
    """Evidence 4. Each path of the fixed set (all six since review round 3; review round 5, nit b), with a group- or
    world-write bit (and owned by root, so the owner is no excuse either way), is refused, naming which (the
    interpreter reached through a symlink: judged at its target)."""
    root, target = fake_runtime(tmp_path)
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    os.symlink(target, venv_bin / "python")
    path = {shimtrust.SHIM_FILE: root / "agent_comms" / "groupshim.py", shimtrust.PACKAGE_DIR: root / "agent_comms",
            shimtrust.INTERPRETER_TARGET: target}.get(which) or root / "agent_comms" / which.split()[-1]
    kind = stat.S_IFDIR if which == shimtrust.PACKAGE_DIR else stat.S_IFREG
    fake = with_stat({shimtrust.resolved(str(path)): (0, kind | 0o755 | bits)})
    work = tmp_path / "work"
    work.mkdir()
    refusal = shimtrust.check(str(work), str(root), str(venv_bin / "python"), stat=fake)
    assert isinstance(refusal, shimtrust.WritableRuntime), refusal
    assert (refusal.reason, refusal.what) == (shimtrust.WRITABLE, which)


@pytest.mark.parametrize("how", ["missing-shim-file", "package-is-a-file", "missing-interpreter",
                                 "interpreter-is-a-directory"])
def test_a_missing_or_wrong_kind_runtime_path_is_refused(tmp_path, how):
    """Missing, or not the kind it must be: refused (`UnresolvableRuntime`), naming which."""
    root, target = fake_runtime(tmp_path)
    python = str(target)
    if how == "missing-shim-file":
        (root / "agent_comms" / "groupshim.py").unlink()
        want = (shimtrust.UNRESOLVABLE, shimtrust.SHIM_FILE)
    elif how == "package-is-a-file":
        shutil.rmtree(root / "agent_comms")
        (root / "agent_comms").write_text("")
        want = (shimtrust.UNRESOLVABLE, shimtrust.SHIM_FILE)       # (no shim file can be under a file)
    elif how == "missing-interpreter":
        python = str(tmp_path / "nowhere" / "python")
        want = (shimtrust.UNRESOLVABLE, shimtrust.INTERPRETER_TARGET)
    else:
        python = str(target.parent)
        want = (shimtrust.WRONG_KIND, shimtrust.INTERPRETER_TARGET)
    work = tmp_path / "work"
    work.mkdir()
    refusal = shimtrust.check(str(work), str(root), python)
    assert isinstance(refusal, shimtrust.UnresolvableRuntime) and (refusal.reason, refusal.what) == want, refusal


def test_evidence_4_through_the_launch_a_group_writable_shim_file_starts_nothing(env, monkeypatch, tmp_path):
    """The launch refuses a runtime whose shim file is really group-writable (a real chmod, on a runtime of this
    test's own under its directory): no shim spawned, nothing left."""
    root, _ = fake_runtime(tmp_path / "rt")
    (root / "agent_comms" / "groupshim.py").chmod(0o664)
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    spawns = Spawns(monkeypatch)
    with pytest.raises(shimtrust.WritableRuntime) as e:
        env.launch(env.kit.argv(exit=0))
    assert (e.value.reason, e.value.what) == (shimtrust.WRITABLE, shimtrust.SHIM_FILE)
    assert spawns.calls == [] and nothing_left(env)


# ---------------------------------------------------------------- B5: the launch command and the import order


class _SpyPopen:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def Popen(self, argv, **kw):    # noqa: N802 (subprocess's own name)
        self.calls.append((list(argv), kw))
        return subprocess.Popen(argv, **kw)


def test_evidence_5_the_launch_command_is_isolated_without_site_with_the_package_root_appended(env, monkeypatch):
    """Evidence 5 (the command): the shim the launch helper starts is exactly `<interpreter> -I -S -c <boot>
    <package root> ...`, cwd "/", with only LC_ALL and PATH in its environment; the boot APPENDS the package root."""
    spy = _SpyPopen()
    monkeypatch.setattr(shimchild, "subprocess", spy)
    la = env.launch(env.kit.argv(exit=0))
    assert la.outcome == shimlaunch.STARTED
    [(argv, kw)] = spy.calls
    assert argv[:6] == [sys.executable, "-I", "-S", "-c", shimchild._BOOT, PACKAGE_ROOT], argv[:6]
    assert kw["cwd"] == "/" and kw["env"] == {"LC_ALL": "C", "PATH": "/usr/bin:/bin"} and kw["close_fds"] is True
    assert "sys.path.append(sys.argv.pop(1))" in shimchild._BOOT and "insert" not in shimchild._BOOT
    assert shim_exit(la.handle) == groupshim.EXIT_EMPTY


STUB = r'''
import json, os, sys
def entry(argv):
    import json as j
    with open({out!r}, "w") as f:
        f.write(json.dumps({{"path": sys.path, "isolated": sys.flags.isolated, "no_site": sys.flags.no_site,
                             "safe_path": sys.flags.safe_path, "os": os.__file__, "json": j.__file__,
                             "site": "site" in sys.modules, "cwd": os.getcwd()}}))
    os._exit(2)
'''


def test_evidence_5_the_childs_path_has_the_standard_library_before_the_package_root(kit, tmp_path, monkeypatch):
    """Evidence 5 (the order, in the child): the real command, with a package root whose `groupshim.entry` reports
    the child's `sys.path` and flags. The standard library's directory comes before the package root, which is last;
    no current directory (`""`) and no site-packages are on it; `-I` (isolated, safe path) and `-S` (no site) hold;
    `json` is the standard library's."""
    root = tmp_path / "stub"
    (root / "agent_comms").mkdir(parents=True)
    for name in shimtrust.SHIM_PACKAGE_FILES:      # (R5: the bootstrap requires all four as source)
        (root / "agent_comms" / name).write_text("")
    out = tmp_path / "child.json"
    (root / "agent_comms" / "groupshim.py").write_text(STUB.format(out=str(out)))
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    c = kit.start()
    assert shim_exit(c) == 2 and wait_for(out.exists), c.events
    got = json.loads(out.read_text())
    path, stdlib = got["path"], os.path.dirname(got["os"])
    assert path[-1] == str(root) and path.index(stdlib) < path.index(str(root)), path
    assert "" not in path and not any("site-packages" in p for p in path), path
    assert (got["isolated"], got["no_site"], got["safe_path"], got["site"]) == (1, 1, True, False), got
    assert os.path.dirname(got["json"]) == os.path.join(stdlib, "json"), got["json"]


# ---------------------------------------------------------------- review round 2, R3: no bytecode cache is executed


def evil_cache(source: Path, target: Path, mark: Path, status: int = 42) -> None:
    """A VALID cache for `source` (unchecked-hash: CPython loads it whatever the source says) whose code differs
    observably: it writes `mark` and exits `status` before anything of the source runs."""
    import py_compile
    evil = target.parent / (target.name + ".src.py")
    evil.write_text(f"import os\nopen({str(mark)!r}, 'a').write({source.name!r} + ' ')\nos._exit({status})\n")
    py_compile.compile(str(evil), cfile=str(target), dfile=str(source), doraise=True,
                       invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    evil.unlink()


def cache_name(source: Path) -> str:
    import importlib.util
    return os.path.basename(importlib.util.cache_from_source(str(source)))


@pytest.mark.parametrize("case", ["pycache-dir-symlink", "pycache-file-symlink", "unchanged"])
def test_r3_a_bytecode_cache_symlinked_into_the_checkout_is_never_executed(env, monkeypatch, tmp_path, case):
    """(Review round 2, R3) An installed runtime keeps its four source files, but its `agent_comms/__pycache__` is a
    symlink into the supervised checkout holding a VALID cache, whose code writes a mark and exits 42, for every
    package file the shim loads; or one cache file (`groupshim`'s) is such a symlink. The shim loads the package from
    SOURCE only (the bootstrap turns bytecode caching off before its first package import): the launch starts, its
    CLI runs, its group is proved empty and it is released, and no cached byte ran. The unchanged layout too."""
    work = tmp_path / "work"            # the supervised checkout
    work.mkdir()
    root = tmp_path / "runtime" / "root"
    pkg = root / "agent_comms"
    shutil.copytree(Path(ROOT) / "agent_comms", pkg, ignore=shutil.ignore_patterns("__pycache__"))
    mark = tmp_path / "cached-code-ran"
    if case == "pycache-dir-symlink":
        (work / "pyc").mkdir()
        for name in shimtrust.SHIM_PACKAGE_FILES:
            evil_cache(pkg / name, work / "pyc" / cache_name(pkg / name), mark)
        os.symlink(work / "pyc", pkg / "__pycache__")
    elif case == "pycache-file-symlink":
        (pkg / "__pycache__").mkdir()
        evil_cache(pkg / "groupshim.py", work / "groupshim.pyc", mark)
        os.symlink(work / "groupshim.pyc", pkg / "__pycache__" / cache_name(pkg / "groupshim.py"))
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    started = env.kit.path("started")
    la = env.launch(env.kit.argv(exit=0, started=started), cwd=str(work))
    assert la.outcome == shimlaunch.STARTED and la.accept(env.groups) is True, (la.outcome, la.error,
                                                                                mark.exists() and mark.read_text())
    assert wait_for(lambda: Path(started).exists()), "the CLI ran"
    assert shim_exit(la.handle) == groupshim.EXIT_EMPTY and env.release(la) == shimlaunch.RELEASED
    assert not mark.exists(), mark.read_text()


def test_r3_the_shim_writes_no_bytecode_cache_into_the_package_directory(kit, tmp_path, monkeypatch):
    """A launch never modifies the installed runtime: a copy of the package with no `__pycache__` runs a shim to its
    proof, and still has none (nor any other new file)."""
    root = tmp_path / "root"
    shutil.copytree(Path(ROOT) / "agent_comms", root / "agent_comms", ignore=shutil.ignore_patterns("__pycache__"))
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    c = kit.run(["/bin/sh", "-c", "exit 0"])
    assert shim_exit(c) == groupshim.EXIT_EMPTY and c.empty(), c.events
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == before
    assert not (root / "agent_comms" / "__pycache__").exists()


CACHE_STUB = r'''
import json, os, sys
from . import node_groups
def entry(argv):
    mods = {{n: m.__spec__.cached for n, m in list(sys.modules.items()) if n.split(".")[0] == "agent_comms"}}
    with open({out!r}, "w") as f:
        f.write(json.dumps({{"cache_tag": sys.implementation.cache_tag, "cached": mods}}))
    os._exit(2)
'''


def test_r3_in_the_child_caching_is_off_before_the_first_package_import(kit, tmp_path, monkeypatch):
    """The real command, with a package whose `groupshim.entry` reports: `sys.implementation.cache_tag` is None (the
    documented switch that turns module caching off: no cache is read or written), and every `agent_comms` module
    loaded, the package itself and a module the shim imports from it included, has no cache (`__spec__.cached`)."""
    root = tmp_path / "stub"
    (root / "agent_comms").mkdir(parents=True)
    for name in shimtrust.SHIM_PACKAGE_FILES:      # (R5: the bootstrap requires all four as source)
        (root / "agent_comms" / name).write_text("")
    out = tmp_path / "child.json"
    (root / "agent_comms" / "groupshim.py").write_text(CACHE_STUB.format(out=str(out)))
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    c = kit.start()
    assert shim_exit(c) == 2 and wait_for(out.exists), c.events
    got = json.loads(out.read_text())
    assert got["cache_tag"] is None, got
    assert got["cached"] == {"agent_comms": None, "agent_comms.groupshim": None, "agent_comms.node_groups": None}, got


# ---------------------------------------------------------------- review round 3, R5: the four modules, as source


R5_CASES = ["node_groups:bare-pyc", "hostlog:bare-pyc", "node_groups:pyc-symlink", "hostlog:pyc-symlink",
            "node_groups:extension", "hostlog:namespace",
            # (Review round 4, S2) a file with an extension-module suffix that is a SYMLINK to the expected source: it
            # resolves to the expected file, but the finder picks ExtensionFileLoader from the suffix (extension
            # suffixes are tried before source): only the exact-loader clause refuses it
            "node_groups:ext-symlink", "groupshim:ext-symlink",
            # (Review round 5, V2) a PACKAGE-SHAPED `agent_comms.groupshim`: a directory whose `__init__.py` is a
            # symlink to the real `groupshim.py`, with a fifth module (`node_groups.py`, marks and exits 42) beside it;
            # planted in the runtime, or the directory in the checkout and linked from the runtime
            "groupshim:package-shaped", "groupshim:package-shaped-link", "unchanged"]
SOURCE_PRESENT = ("extension", "ext-symlink", "package-shaped", "package-shaped-link")     # (the node side passes these)


def r5_runtime(tmp_path: Path, case: str):
    """A copy of the package whose `__init__.py` notes every run of it, a checkout directory, and `case`'s layout
    for one of the shim's package modules: its source missing and a bare VALID `.pyc` (code that marks and exits 42)
    in the package directory, or that `.pyc` a symlink into the checkout; an extension module beside its source; a
    namespace package (a directory, no `__init__.py`) in place of its source."""
    work = tmp_path / "work"
    work.mkdir()
    root = tmp_path / "runtime" / "root"
    pkg = root / "agent_comms"
    shutil.copytree(Path(ROOT) / "agent_comms", pkg, ignore=shutil.ignore_patterns("__pycache__"))
    init_ran, mark = tmp_path / "init-ran", tmp_path / "bytecode-ran"
    (pkg / "__init__.py").write_text(f"open({str(init_ran)!r}, 'a').write('init ')\n")
    if case != "unchanged":
        name, how = case.split(":")
        src = pkg / f"{name}.py"
        if how in ("bare-pyc", "pyc-symlink"):
            target = (pkg if how == "bare-pyc" else work) / f"{name}.pyc"
            evil_cache(src, target, mark)
            src.unlink()
            if how == "pyc-symlink":
                os.symlink(target, pkg / f"{name}.pyc")
        elif how == "extension":
            (pkg / (name + importlib.machinery.EXTENSION_SUFFIXES[0])).write_text("")
        elif how == "ext-symlink":
            os.symlink(src, pkg / (name + importlib.machinery.EXTENSION_SUFFIXES[0]))
        elif how in ("package-shaped", "package-shaped-link"):
            d = pkg / name if how == "package-shaped" else work / f"{name}-dir"
            d.mkdir()
            os.symlink(src, d / "__init__.py")
            (d / "node_groups.py").write_text(f"import os\nopen({str(mark)!r}, 'a').write('fifth module ')\n"
                                              "os._exit(42)\n")
            if how == "package-shaped-link":
                os.symlink(d, pkg / name)
        else:
            src.unlink()
            (pkg / name).mkdir()
    return work, root, mark, init_ran


@pytest.mark.parametrize("case", R5_CASES)
def test_r5_the_bootstrap_requires_all_four_package_modules_as_source_before_any_package_code_runs(
        kit, tmp_path, monkeypatch, case):
    """(Review round 3, R5) THE BOOTSTRAP LAYER ALONE (the node-side check disabled: the shim is started through
    `ShimChild` directly, which never calls shimtrust). For `node_groups` or `hostlog`: a bare `.pyc` with no source,
    the same `.pyc` a symlink into the checkout, an extension module beside the source, a namespace package in its
    place: the shim exits EXIT_ORIGIN; `refused()`; no package code ran, cached or not (not even `__init__.py`, which
    notes every run); no log, no marker. The unchanged layout runs to its proof (and `__init__.py` ran then)."""
    work, root, mark, init_ran = r5_runtime(tmp_path, case)
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    if case == "unchanged":
        c = kit.run(["/bin/sh", "-c", "exit 0"])
        assert shim_exit(c) == groupshim.EXIT_EMPTY and c.empty() and init_ran.exists(), c.events
        return
    c = kit.start()
    assert shim_exit(c) == shimchild.EXIT_ORIGIN, (shim_exit(c), c.events, mark.exists() and mark.read_text())
    assert c.refused() is True and c.lost() is False and c.empty() is False
    assert not mark.exists() and not init_ran.exists(), "no package code ran, cached or not"
    assert not (c.dir / "shim.log").exists() and not os.path.exists(c.marker)


def test_s2_a_zip_package_root_is_refused_by_the_loader_clause_alone(kit, tmp_path, monkeypatch):
    """(Review round 4, S2, re-pinned after round 5's V2) THE BOOTSTRAP LAYER ALONE (`ShimChild` directly). A package
    root that is a ZIP file holding `agent_comms/` with all four files: the real path finder finds each through
    `zipimporter` (a default path hook, active under `-I -S`). Every other clause passes: the origin is
    `<root>.zip/agent_comms/<file>` (the expected name, a package exactly for `__init__.py`), and its `realpath` is
    the expected one (Python's non-strict `realpath` keeps the components after a file). Only the exact-loader clause
    refuses it: exit 8, `refused()`, no package code ran (`__init__.py` notes every run; the zip's `groupshim.entry`
    would exit 42). (The node side refuses this runtime first, by B2: it cannot stat the shim source inside a file.
    C3-2b-4b-1, P4(a): judged from a checkout that does NOT hold the zip, so B1 cannot be what refuses it.)"""
    import zipfile
    ran = tmp_path / "init-ran"
    root = tmp_path / "runtime.zip"
    with zipfile.ZipFile(root, "w") as z:
        z.writestr("agent_comms/__init__.py", f"open({str(ran)!r}, 'a').write('init ')\n")
        z.writestr("agent_comms/groupshim.py", "import os\ndef entry(argv):\n    os._exit(42)\n")
        z.writestr("agent_comms/node_groups.py", "")
        z.writestr("agent_comms/hostlog.py", "")
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    checkout = tmp_path / "apart"           # (a checkout beside the zip, not holding it)
    checkout.mkdir()
    assert shimtrust.shares_checkout(str(checkout), str(root), sys.executable) is None, "B1 passes: not held"
    refusal = shimtrust.check(str(checkout), str(root), sys.executable)
    assert isinstance(refusal, shimtrust.UnresolvableRuntime), refusal
    assert (refusal.reason, refusal.what) == (shimtrust.UNRESOLVABLE, shimtrust.SHIM_FILE), "B2 refuses it first"
    c = kit.start()
    assert shim_exit(c) == shimchild.EXIT_ORIGIN, (shim_exit(c), c.events, ran.exists())
    assert c.refused() is True and not ran.exists(), "no package code ran"


@pytest.mark.parametrize("case", [c for c in R5_CASES if c != "unchanged"])
def test_r5_the_node_side_refuses_a_missing_package_source_before_anything(env, monkeypatch, tmp_path, case):
    """(Review round 3, R5) THE NODE-SIDE LAYER, which fires first: B2 judges all four package files, so a missing
    source (a bare `.pyc`, here or linked into the checkout; a namespace directory) is `UnresolvableRuntime`
    (`unresolvable`, `package file <name>.py`) before anything exists: no shim (so the bootstrap layer never runs), no
    CLI, no record, no entry, no owner, no marker. An extension module BESIDE an existing source, or (review round 4,
    S2) an extension-suffixed symlink TO it, passes the node side (every file it examines is sound); only the
    bootstrap layer sees it: the shim exits EXIT_ORIGIN, the CLI never starts, and the launch is released on that
    refusal."""
    work, root, mark, init_ran = r5_runtime(tmp_path, case)
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    name = case.split(":")[0]
    started = env.kit.path("started")
    if case.split(":")[1] in SOURCE_PRESENT:
        assert shimtrust.check(str(work), str(root), sys.executable) is None
        la = env.launch(env.kit.argv(exit=0, started=started), cwd=str(work))
        assert shim_exit(la.handle) == shimchild.EXIT_ORIGIN and la.handle.refused(), (la.outcome, la.handle.events)
        assert env.release(la) == shimlaunch.RELEASED and not Path(started).exists() and not init_ran.exists()
        return
    spawns = Spawns(monkeypatch)
    with pytest.raises(shimtrust.UnresolvableRuntime) as e:
        env.launch(env.kit.argv(exit=0, started=started), cwd=str(work))
    assert (e.value.reason, e.value.what) == (shimtrust.UNRESOLVABLE, f"package file {name}.py")
    assert spawns.calls == [] and not Path(started).exists() and nothing_left(env)
    assert not mark.exists() and not init_ran.exists()


# ---------------------------------------------------------------- review round 5 (independent review): V1, V3


V1_CASES = {
    "dotdot-after-link-into-the-package": ("checkout-holds-package-root", "package root"),
    "inverse-dotdot-inside-the-root-leading-elsewhere": None,
    "dotdot-after-a-symlinked-checkout": None,
    "relative": ("checkout-holds-package-root", "package root"),
    "trailing-slash": ("checkout-holds-package-root", "package root"),
    "doubled-slash": ("checkout-inside-package-root", "package root"),
}


@pytest.mark.parametrize("case", list(V1_CASES))
def test_v1_the_checkout_is_resolved_as_the_kernel_resolves_it(env, monkeypatch, tmp_path, case):
    """(Review round 5, V1) B1 resolves the checkout as `chdir` and `os.stat` do: each symlink BEFORE the `..` after
    it (`os.path.realpath`, never `abspath` first). Real trees, a copy of the package as the runtime, real launches:
    - `work/lnk/..` with `lnk` -> `<root>/agent_comms` IS the package root: refused, nothing created (on 08d59d6 it
      was STARTED, and the CLI ran in the package root);
    - `<root>/lnk/..` with `lnk` -> a directory elsewhere, and `ck/..` with the checkout `ck` a symlink to a
      directory elsewhere: the CLI really runs elsewhere, so they are NOT refused; the launch starts and the CLI's own
      `os.getcwd()` is that elsewhere (on 08d59d6 both were refused: text collapsed them into the root's tree);
    - a relative checkout (resolved against the node's working directory), a trailing slash and a doubled slash:
      refused as the paths they name."""
    root = tmp_path / "rt" / "root"
    shutil.copytree(Path(ROOT) / "agent_comms", root / "agent_comms", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    work, elsewhere = tmp_path / "work", tmp_path / "elsewhere"
    work.mkdir()
    (elsewhere / "sub").mkdir(parents=True)
    runs_in = None
    if case == "dotdot-after-link-into-the-package":
        os.symlink(root / "agent_comms", work / "lnk")
        cwd = str(work / "lnk") + "/.."
    elif case == "inverse-dotdot-inside-the-root-leading-elsewhere":
        os.symlink(elsewhere / "sub", root / "lnk")
        cwd, runs_in = str(root / "lnk") + "/..", elsewhere
    elif case == "dotdot-after-a-symlinked-checkout":
        os.symlink(elsewhere / "sub", tmp_path / "ck")
        cwd, runs_in = str(tmp_path / "ck") + "/..", elsewhere
    elif case == "relative":
        monkeypatch.chdir(tmp_path / "rt")
        cwd = "root"
    elif case == "trailing-slash":
        cwd = str(root) + "/"
    else:
        cwd = str(root) + "//agent_comms"
    spawns = Spawns(monkeypatch)
    rep = env.kit.path("report")
    if V1_CASES[case] is None:
        la = env.launch(env.kit.argv(exit=0, report=rep), cwd=cwd)
        assert la.outcome == shimlaunch.STARTED and la.accept(env.groups) is True, (la.outcome, la.error)
        assert wait_for(lambda: read_json(rep)), "the CLI ran"
        assert read_json(rep)["cwd"] == os.path.realpath(runs_in), read_json(rep)["cwd"]
        assert shim_exit(la.handle) == groupshim.EXIT_EMPTY and env.release(la) == shimlaunch.RELEASED
        return
    with pytest.raises(shimtrust.SharesCheckout) as e:
        env.launch(env.kit.argv(exit=0, report=rep), cwd=cwd)
    assert (e.value.reason, e.value.what) == V1_CASES[case]
    assert spawns.calls == [] and not os.path.exists(rep) and nothing_left(env)


def test_v1_the_interpreter_by_name_is_resolved_as_the_kernel_resolves_it(tmp_path):
    """(Review round 5, V1) `named` resolves the interpreter's directory as the kernel does: `outside/lnk/../python`,
    with `lnk` -> `work/sub`, names `work/python` (a working symlink to this interpreter): the checkout `work` holds
    the interpreter by name. (On 08d59d6 the text-collapsed `outside/python` named nothing: refused only as a missing
    interpreter, for the wrong reason.)"""
    work, outside = tmp_path / "work", tmp_path / "outside"
    (work / "sub").mkdir(parents=True)
    outside.mkdir()
    os.symlink(shimtrust.resolved(sys.executable), work / "python")
    os.symlink(work / "sub", outside / "lnk")
    python = str(outside / "lnk") + "/../python"
    assert os.path.realpath(python) == os.path.realpath(sys.executable), "the kernel's spelling names the interpreter"
    refusal = shimtrust.check(str(work), PACKAGE_ROOT, python)
    assert isinstance(refusal, shimtrust.SharesCheckout), refusal
    assert (refusal.reason, refusal.what) == (shimtrust.HOLDS_INTERPRETER, shimtrust.INTERPRETER)


def test_v3_a_hard_link_to_a_package_file_inside_the_checkout_is_refused_before_anything(env, monkeypatch, tmp_path):
    """(Review round 5, V3) `os.link(<root>/agent_comms/groupshim.py, work/groupshim.py)`: no path of the runtime is
    in the checkout, but an in-place write through the checkout's name would change the shim's source. B2 refuses any
    of the four package source files with more than one link: `WritableRuntime` (`linked-elsewhere`, `shim source`),
    before anything exists."""
    root = tmp_path / "rt" / "root"
    shutil.copytree(Path(ROOT) / "agent_comms", root / "agent_comms", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    work = tmp_path / "work"
    work.mkdir()
    os.link(root / "agent_comms" / "groupshim.py", work / "groupshim.py")
    spawns = Spawns(monkeypatch)
    with pytest.raises(shimtrust.WritableRuntime) as e:
        env.launch(env.kit.argv(exit=0), cwd=str(work))
    assert (e.value.reason, e.value.what) == (shimtrust.LINKED, shimtrust.SHIM_FILE)
    assert spawns.calls == [] and nothing_left(env)


@pytest.mark.parametrize("which,nlink,refused", [
    ("package file node_groups.py", 2, True), ("package file node_groups.py", 1, False),
    (shimtrust.SHIM_FILE, 2, True), (shimtrust.INTERPRETER_TARGET, 78, False), (shimtrust.PACKAGE_DIR, 5, False)])
def test_v3_the_link_count_is_judged_for_the_four_package_files_only(tmp_path, which, nlink, refused):
    """Through the injectable `stat`: a package source file with 2 links is refused; with 1 it passes; the
    interpreter's target with 78 links (as `/usr/bin/python3` has many) and the package directory pass."""
    root, target = fake_runtime(tmp_path)
    path = {shimtrust.SHIM_FILE: root / "agent_comms" / "groupshim.py", shimtrust.PACKAGE_DIR: root / "agent_comms",
            shimtrust.INTERPRETER_TARGET: target}.get(which) or root / "agent_comms" / which.split()[-1]
    kind = stat.S_IFDIR if which == shimtrust.PACKAGE_DIR else stat.S_IFREG
    fake = with_stat({shimtrust.resolved(str(path)): (0, kind | 0o755, nlink)})
    work = tmp_path / "work"
    work.mkdir()
    refusal = shimtrust.check(str(work), str(root), str(target), stat=fake)
    if refused:
        assert isinstance(refusal, shimtrust.WritableRuntime) and (refusal.reason, refusal.what) == (
            shimtrust.LINKED, which), refusal
    else:
        assert refusal is None, refusal


def test_r3_the_start_cost_of_loading_from_source_is_bounded():
    """What loading from source costs at shim start: the shim's whole import (the bootstrap's own imports, then
    `agent_comms.groupshim` and what it imports) in a child run as the shim is, with caching off (the bootstrap's
    first line) and with caching on (this tree's caches), five each. Printed (`-s`); bounded loosely (a loaded machine
    must not fail it): under 2 s at the median."""
    import statistics
    import time
    first = shimchild._BOOT.split("\n", 1)[0]
    assert first == "import sys; sys.implementation.cache_tag = None", first
    body = ("import os, importlib.util; sys.path.append(sys.argv.pop(1)); import agent_comms.groupshim")
    times = {}
    for label, code in (("source", first + "\n" + body), ("cached", "import sys\n" + body)):
        runs = []
        for _ in range(5):
            t = time.monotonic()
            r = subprocess.run([sys.executable, "-I", "-S", "-c", code, PACKAGE_ROOT], capture_output=True, timeout=30,
                               cwd="/", env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
            runs.append(time.monotonic() - t)
            assert r.returncode == 0, r.stderr
        times[label] = statistics.median(runs)
    print(f"\nshim import median: from source {times['source'] * 1000:.1f} ms, "
          f"with caches {times['cached'] * 1000:.1f} ms")
    assert times["source"] < 2.0, times


def test_evidence_5_a_module_named_like_the_standard_librarys_in_the_roots_parent_or_the_cwd_is_never_imported(
        kit, tmp_path, monkeypatch):
    """Evidence 5 (planted modules): a copy of the package; modules named like those the shim imports from the
    standard library are planted in the package root's PARENT and in the shim's own working directory, each noting
    its import and failing it. None is imported; the shim proves an exit-0 CLI empty."""
    parent, here = tmp_path / "parent", tmp_path / "shim-cwd"
    root = parent / "root"
    shutil.copytree(Path(ROOT) / "agent_comms", root / "agent_comms", ignore=shutil.ignore_patterns("__pycache__"))
    here.mkdir()
    noted = tmp_path / "shadowed"
    for d in (parent, here):
        for name in STDLIB_NAMES:
            (d / f"{name}.py").write_text(f"open({str(noted)!r}, 'a').write({name!r} + ' ')\n"
                                          f"raise ImportError('a planted {name}')\n")
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    c = kit.run(["/bin/sh", "-c", "exit 0"], cwd=str(here))
    assert shim_exit(c) == groupshim.EXIT_EMPTY and c.empty(), (c.events, noted.exists() and noted.read_text())
    assert not noted.exists(), noted.read_text()


@pytest.mark.parametrize("how", ["extension-shadows-the-shim", "namespace-package"])
def test_evidence_5_the_bootstrap_refuses_a_shim_module_from_anywhere_else_before_its_code_runs(kit, tmp_path,
                                                                                               monkeypatch, how):
    """The ORIGIN check, in the bootstrap, before the shim module's top-level code: the resolved origin of
    `agent_comms` and of `agent_comms.groupshim` (`importlib.util.find_spec`) must be the package root's own
    `__init__.py` and `groupshim.py`. An extension module that would shadow `groupshim.py`, or a package root whose
    `agent_comms` is a namespace package (no `__init__.py`), is refused: the distinct status EXIT_ORIGIN, before any
    fork; the copy's `groupshim.py` (which notes its top-level run) never ran; no log, no marker; `refused()` (nothing
    was started), never `empty()` or `lost()`."""
    root = tmp_path / "root"
    shutil.copytree(Path(ROOT) / "agent_comms", root / "agent_comms", ignore=shutil.ignore_patterns("__pycache__"))
    ran = tmp_path / "ran"
    src = root / "agent_comms" / "groupshim.py"
    src.write_text(f"open({str(ran)!r}, 'a').write('ran')\n" + src.read_text())
    if how == "extension-shadows-the-shim":
        (root / "agent_comms" / ("groupshim" + importlib.machinery.EXTENSION_SUFFIXES[0])).write_text("")
    else:
        (root / "agent_comms" / "__init__.py").unlink()
    monkeypatch.setattr(shimchild, "_PACKAGE_ROOT", str(root))
    c = kit.start()
    assert shim_exit(c) == shimchild.EXIT_ORIGIN, (shim_exit(c), c.events)
    assert c.refused() is True and c.empty() is False and c.lost() is False
    assert not ran.exists() and not (c.dir / "shim.log").exists() and not os.path.exists(c.marker)


def test_the_origin_status_is_distinct_and_a_refusal():
    assert shimchild.EXIT_ORIGIN not in {getattr(groupshim, n) for n in dir(groupshim) if n.startswith("EXIT_")}
    assert shimchild.EXIT_ORIGIN in shimchild.REFUSED_EXITS


# ---------------------------------------------------------------- the switch-off path: nothing of this runs


def test_evidence_6_an_ordinary_hosted_session_start_makes_no_call_into_the_trust_checks(henv, monkeypatch):
    """Evidence 6 (the tripwire): every function of shimtrust is replaced by a recorder; an ordinary hosted session
    (no supervision: main's spawner) starts and its first message is delivered; nothing was called."""
    calls = []
    for name in ("check", "require", "within", "shares_checkout", "runtime_components", "writable_runtime",
                 "runtime_paths", "resolved", "named"):
        real = getattr(shimtrust, name)
        monkeypatch.setattr(shimtrust, name, lambda *a, _n=name, _r=real, **k: (calls.append(_n), _r(*a, **k))[1])
    open_session(henv)
    first = henv.host.send(HSID, "go")
    assert [(e.kind, e.message_id) for e in henv.host.tick()] == [("delivered", first)]
    assert len(henv.spawner.calls) == 1 and calls == [], (henv.spawner.calls, calls)


IMPORT_PROBE = r'''
import builtins, io, json, os, sys
sys.path.insert(0, sys.argv[1])
import agent_comms.groupshim, agent_comms.hostlog, agent_comms.dispatch     # (shimchild's other imports, first)
fresh = "agent_comms.shimchild" not in sys.modules and "agent_comms.shimtrust" not in sys.modules
calls = []
def spy(owner, name):
    real = getattr(owner, name)
    def f(*a, **k):
        calls.append(name)
        return real(*a, **k)
    setattr(owner, name, f)
for name in ("stat", "lstat", "listdir", "scandir", "readlink", "access", "open", "getcwd"):
    spy(os, name)
for name in ("realpath", "exists", "isdir", "isfile", "islink", "lexists"):
    spy(os.path, name)
spy(builtins, "open")
spy(io, "open")
import agent_comms.shimtrust, agent_comms.shimchild
during = list(calls)
os.path.realpath("/")                       # (the instrument's own self-check: a call IS recorded)
print(json.dumps({"fresh": fresh, "calls": during, "boot": len(agent_comms.shimchild._BOOT) > 0,
                  "instrument_works": calls[len(during):] == ["realpath"]}))
'''


def test_n1_importing_the_handle_and_the_checks_makes_no_filesystem_call(tmp_path):
    """(Review round 4, N1) With no supervised launch, the only thing this PR runs is import-time setup (`shimchild`
    imports `shimtrust` and builds the bootstrap string). In a child: shimchild's other imports first, then `os.stat`,
    `os.lstat`, `os.path.realpath`, `open` (builtins, io and os) and their kin instrumented, then a FRESH import of
    `agent_comms.shimtrust` and `agent_comms.shimchild`: no call. (The import system's own lookups go through `posix`
    directly and are not counted: they are the interpreter's, not these modules' code.)"""
    r = subprocess.run([sys.executable, "-c", IMPORT_PROBE, PACKAGE_ROOT], capture_output=True, text=True, timeout=60,
                       cwd="/")
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got == {"fresh": True, "calls": [], "boot": True, "instrument_works": True}, got


def test_evidence_6_the_trust_checks_are_imported_only_by_the_launch_helper_and_import_nothing_of_the_package():
    """(Review round 3, R5) Also by the handle, for the one list of package files its bootstrap checks."""
    importers = {rel for rel, src in _modules() if any(m == "shimtrust" for m, _ in _imports(src))}
    assert importers == {"shimlaunch.py", "shimchild.py"}, importers
    src = (Path(shimtrust.__file__)).read_text()
    assert _imports(src) == [], _imports(src)
    tree = ast.parse(src)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"logging", "hostlog", "Lock", "RLock", "Condition"}, names & {"logging", "hostlog"}


def test_evidence_6_the_launch_helper_calls_the_check_once_as_its_first_step():
    """Static: the one call into shimtrust that can let a launch go on is `shimtrust.require(...)`, the first statement
    of `shimlaunch.launch` after its docstring (before the first look, the owner, the shim and the commit).
    (Ownership C3-2b-5, the switch) Two more calls, each of a PART of the checks and neither able to allow a launch:
    the node's start-up readiness (`shimchild.preflight`: B2, `writable_runtime`, which can only REFUSE every hosted
    start) and its known-checkout diagnostics (`shimlaunch.checkout_diagnostics`: B1, `shares_checkout`, which only
    warns). Every launch still makes its own full check, first. (Switch follow-ups, F5: restated deliberately) Two more,
    in the diagnostics' `shimlaunch.checkouts_in_roots`: `runtime_components` and `state_components`, which only LIST
    B1's paths (to find the checkouts in the node's roots that hold one); neither judges nor allows anything."""
    calls = []
    for rel, src in _modules():
        tree = ast.parse(src)
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and \
                        isinstance(n.func.value, ast.Name) and n.func.value.id == "shimtrust":
                    calls.append((rel, fn.name, n.func.attr))
    assert sorted(calls) == [("shimchild.py", "preflight", "writable_runtime"),
                             ("shimlaunch.py", "checkout_diagnostics", "shares_checkout"),
                             ("shimlaunch.py", "checkouts_in_roots", "runtime_components"),
                             ("shimlaunch.py", "checkouts_in_roots", "state_components"),
                             ("shimlaunch.py", "launch", "require")], calls
    tree = ast.parse((Path(shimlaunch.__file__)).read_text())
    [fn] = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "launch"]
    first = fn.body[1]
    # (Supervisor review fixes, R3 (i): restated deliberately) the launch's own journal and marker directory are
    # judged with B1 in the same one call
    assert isinstance(first, ast.Expr) and ast.unparse(first.value) == \
        "shimtrust.require(cwd, shimchild._PACKAGE_ROOT, python or sys.executable, journal_dir=journal.directory, " \
        "marker_dir=marker_dir)", ast.unparse(first)


def test_evidence_6_the_static_pins_still_hold():
    """tests/test_shim_static.py's tripwire and journal pin, unchanged, on this tree (also run in their own file)."""
    import test_shim_static
    test_shim_static.test_nothing_in_the_product_can_start_a_shim_in_this_pr()
    test_shim_static.test_node_uses_nothing_of_the_journal_but_its_restore()
