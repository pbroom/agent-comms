"""Supervisor review fixes, storage and ownership (R3, R5 S3; Sol's plan check, point 2). DESIGN_NOTES "Supervisor
review fixes (before the switch)".

- ONE resolver (`supervisor_state.resolve`) places the node's supervision state: the variable's root, else today's
  location under the data directory (unchanged layouts); the restore reads there.
- A change of location never silently abandons records: admission closes, naming both places.
- A supervised start whose checkout holds, or is inside, the journal or the marker directory is refused (B1).
- One node process per data directory, and one data directory per external root (`own`), taken before the restore;
  the locks are close-on-exec and a crash releases them.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agent_comms import node as node_mod, shimjournal, shimtrust, supervisor_state
from agent_comms.supervisor_state import ENV, NodeLocked, resolve, take

from test_nodes import nenv  # noqa: F401 (the node with its fake processes)
from test_shim_restore import fresh_node, journal_of, record_for

ROOT = Path(__file__).resolve().parents[1]


def test_r3_unset_is_todays_location_and_a_set_root_holds_journal_and_markers(tmp_path):
    data = tmp_path / "data"
    s = resolve(data, environ={})
    assert (s.root, s.external, s.refusal) == (os.path.realpath(data), False, None)
    assert s.journal == shimjournal.journal_for(os.path.realpath(data)).directory
    assert s.markers == os.path.join(os.path.realpath(data), supervisor_state.MARKER_DIR)
    ext = tmp_path / "state"
    s = resolve(data, environ={ENV: str(ext)})
    assert (s.root, s.external, s.refusal) == (os.path.realpath(ext), True, None)
    assert s.journal == os.path.join(os.path.realpath(ext), shimjournal.JOURNAL_DIR)
    assert s.markers == os.path.join(os.path.realpath(ext), supervisor_state.MARKER_DIR)
    assert resolve(data, environ={ENV: str(data)}).external is False, "the data directory itself: today's location"


def test_sol_87a_another_spelling_of_the_data_directory_is_todays_location(tmp_path):
    """(Sol's third review, on 87a5b96; a neighbouring path) On a case-insensitive volume the variable may name the data
    directory with other casing: it is the same directory (today's location), never an "external" root that refuses
    admission or locks the directory twice; nor is a pointer naming the root with other casing a move."""
    data = tmp_path / "data"
    data.mkdir()
    if not (tmp_path / "DATA").exists():
        pytest.skip("this volume is case-sensitive: the case cannot arise")
    s = resolve(data, environ={ENV: str(tmp_path / "DATA")})
    assert (s.external, s.refusal, s.root) == (False, None, os.path.realpath(data))
    state, own = take(data, environ={ENV: str(tmp_path / "DATA")})
    for fd in own.fds:
        os.close(fd)
    ext = tmp_path / "state"
    ext.mkdir()
    for fd in take(data, environ={ENV: str(ext)})[1].fds:      # (the pointer names `state`)
        os.close(fd)
    journal_of(ext).commit(record_for(tmp_path))
    assert resolve(data, environ={ENV: str(tmp_path / "STATE")}).refusal is None, "the same root, spelled otherwise"


def test_sol_89c_differently_spelled_roots_are_one_only_by_identity(tmp_path, monkeypatch):
    """(Sol's review of 89c17db) When a directory's identity cannot be read (a case-sensitive volume's distinct root,
    or an old root that cannot be looked at: simulated here by `samefile` failing), names folding to the same string
    are NOT the same root: the old journal is checked, records there keep admission closed, and the variable's root is
    external (never silently the data directory)."""
    data, old = tmp_path / "data", tmp_path / "OLD-ROOT"
    data.mkdir()
    for fd in take(data, environ={ENV: str(old)})[1].fds:      # (the pointer names OLD-ROOT)
        os.close(fd)
    journal_of(old).commit(record_for(tmp_path))
    spelled = str(tmp_path / "old-root")                        # (folds to the same string)

    def unreadable(a, b):
        raise PermissionError(13, "identity cannot be read", a)
    monkeypatch.setattr(supervisor_state.os.path, "samefile", unreadable)
    r = resolve(data, environ={ENV: spelled})
    assert r.refusal is not None and str(old) in r.refusal, "the old location's records keep admission closed"
    s = resolve(tmp_path / "data", environ={ENV: str(tmp_path / "DATA")})
    assert s.external is True, "an identity that cannot be read is not the data directory"


def test_sol_89c_an_old_root_that_cannot_be_read_keeps_admission_closed(tmp_path, monkeypatch):
    """(Sol's review of 89c17db) The pointer names an old root whose journal cannot be listed: refused, whatever the
    new root's spelling."""
    data, old = tmp_path / "data", tmp_path / "old"
    data.mkdir()
    for fd in take(data, environ={ENV: str(old)})[1].fds:
        os.close(fd)
    real_listdir = os.listdir

    def denied(p):
        if str(p).startswith(str(old)):
            raise PermissionError(13, "denied", p)
        return real_listdir(p)
    monkeypatch.setattr(supervisor_state.os, "listdir", denied)
    monkeypatch.setattr(supervisor_state.os.path, "samefile", lambda a, b: (_ for _ in ()).throw(OSError(13, "x")))
    r = resolve(data, environ={ENV: str(tmp_path / "OLD")})
    assert r.refusal is not None and str(old) in r.refusal


def test_r3_a_hosted_launch_never_carries_the_nodes_supervisor_state_setting(tmp_path, monkeypatch):
    """(The orchestrator's ruling) AGENT_COMMS_SUPERVISOR_STATE is the node's own setting: with it in the node's
    environment (as its LaunchAgent sets it) and even named in a runner's `env` list, a hosted session's CLI is started
    without it; the Codex hooks classify it REFUSED."""
    from agent_comms import codex_hooks, dispatch
    from agent_comms.dispatch import DispatchConfig
    from conftest import PROJECT
    from test_hosted_sessions import P2, P3, SHIPPED, make_node, session_env, start, tick
    monkeypatch.setenv(ENV, str(tmp_path / "state"))
    assert ENV in codex_hooks.REFUSED
    env = session_env(tmp_path)
    base = {"runners": {"claude-code": SHIPPED}, "worktrees": {p: str(env.work) for p in (PROJECT, P2, P3)},
            "timeout_minutes": 30, "kill_grace_seconds": 10, "sessions": {"enabled": True}}
    with pytest.raises(ValueError, match="AGENT_COMMS_"):
        DispatchConfig.from_dict(base | {"env": {"claude-code": [ENV, "LANG"]}})   # (refused at load)
    config = DispatchConfig.from_dict(base | {"env": {"claude-code": ["LANG"]}})
    assert ENV not in dispatch.child_env("claude", config, runtime="claude-code")
    env.node = node = make_node(env, config=config, log_dir=env.tmp / "laptop-logs")
    node.hello()
    start(env, "first")
    tick(env)
    [call] = node.session_spawner.calls
    assert ENV not in call["env"] and not any(k == ENV or str(tmp_path / "state") == v for k, v in call["env"].items())


def _unusable(tmp_path, how):
    if how == "a file in the way":
        target = tmp_path / "a-file"
        target.write_text("not a directory")
        return target
    parent = tmp_path / "read-only"
    parent.mkdir()
    parent.chmod(0o500)                         # (no write: the directory cannot be made in it)
    return parent / "state"


@pytest.mark.parametrize("how", ["a file in the way", "an unwritable parent"])
def test_s2_an_external_root_that_cannot_be_used_closes_admission_and_the_node_starts(tmp_path, how):
    """(The independent reviewer's should 2; ruling S2 (i)) An absolute AGENT_COMMS_SUPERVISOR_STATE that cannot be
    created or locked: the node starts, admission is closed for the whole node with a reason of fixed wording, the
    error's type and errno name (never its message), and the default location is never substituted."""
    data = tmp_path / "data"
    bad = _unusable(tmp_path, how)
    try:
        state, own = take(data, environ={ENV: str(bad)})
        try:
            assert state.external and state.root == os.path.realpath(bad), "never the default location"
            assert state.refusal is not None and state.refusal.startswith(f"{ENV} names a directory this node cannot use")
            want = ("FileExistsError EEXIST", "NotADirectoryError ENOTDIR") if how == "a file in the way" else (
                "PermissionError EACCES",)
            assert any(w in state.refusal for w in want), state.refusal
            assert len(own.fds) == 1, "the data directory's lock alone"
            assert not (data / supervisor_state.POINTER_FILE).exists()
            assert "not a directory" not in state.refusal and "denied" not in state.refusal, "never the message"
        finally:
            for fd in own.fds:
                os.close(fd)
    finally:
        if how != "a file in the way":
            (tmp_path / "read-only").chmod(0o700)


def test_s2_a_node_over_an_unusable_external_root_starts_with_admission_closed_and_says_why(nenv, tmp_path):
    """(Ruling S2 (i)) The node itself starts; its closed admission carries the fixed reason, published like every
    other closed-admission reason (the hello's `admission_closed`)."""
    bad = tmp_path / "a-file"
    bad.write_text("x")
    state, own = take(nenv.node.log_dir, environ={ENV: str(bad)})
    try:
        node = fresh_node(nenv, state=state)
        assert node.groups.closed == state.refusal and "cannot use" in node.groups.closed
        node.hello()
        from agent_comms import nodes
        assert nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["admission_closed"] == state.refusal
    finally:
        for fd in own.fds:
            os.close(fd)


def test_sol_07f_a_readable_journal_at_a_root_the_node_does_not_own_is_held_and_never_released(nenv, tmp_path,
                                                                                                 monkeypatch):
    """(Sol's review of 07fb81c, finding 1) The external root's journal is READABLE but its lock cannot be taken (the
    root is read-only): the node starts with admission closed and its records reserved and published, but it applies
    no proof and takes no person's release, since it does not own the root: no proof is read, the record stays, a
    person's request is refused and no node is said to read requests."""
    import time
    from agent_comms import node_release, shimlaunch
    ext = tmp_path / "state"
    r = record_for(nenv.node_dir)
    journal_of(ext).commit(r)
    reads = []
    monkeypatch.setattr(shimlaunch, "restart_proof", lambda rec: (reads.append(rec.launch_id), ("empty", ""))[1])
    ext.chmod(0o500)                                    # (the journal stays readable; the lock file cannot be made)
    try:
        state, own = take(nenv.node.log_dir, environ={ENV: str(ext)})
        try:
            assert state.refusal is not None and not state.root_owned
            node = fresh_node(nenv, state=state)
            assert node.groups.state(r.token) == node.groups.HELD and node.groups.closed == state.refusal
            assert node.restored is not None
            for _ in range(5):
                node.status_step()
                node.restored._next_poll = float("-inf")
                time.sleep(0.05)        # (any worker the step started has finished)
            assert reads == [], "no proof is read or applied at a root this node does not own"
            assert [x.launch_id for x in journal_of(ext).load()] == [r.launch_id], "the record stays"
            assert node.groups.state(r.token) == node.groups.HELD
            [h] = node.restored.held()
            assert h["release_token"] is None, "no release token is offered"
            assert not node_release.consuming(nenv.node.log_dir), "no node is said to read a person's requests"
            minted = node.restored._tokens.get(r.launch_id)
            assert not node.restored.release_by_person(r.launch_id, r.cwd, minted), "a person's release is refused"
            assert "does not own" in h["reason"], h["reason"]
            published = node_release.status(nenv.node.log_dir)
            assert published is not None and published["closed"] == state.refusal, "the refusal is published"
            assert [x["launch"] for x in published["held"]] == [r.launch_id]
            assert all(x.get("release_token") is None for x in published["held"])
        finally:
            for fd in own.fds:
                os.close(fd)
    finally:
        ext.chmod(0o700)


@pytest.mark.parametrize("how", ["a file in the way", "an unwritable parent"])
def test_s2_a_data_directory_that_cannot_be_locked_ends_the_start_with_one_line(tmp_path, monkeypatch, capsys, how):
    """(Ruling S2 (ii)) The DATA DIRECTORY's own lock failing for a reason other than contention ends the start with
    one line (type and errno name) and exit 2, like the second-node refusal; never a traceback."""
    from agent_comms import config as config_mod
    bad = _unusable(tmp_path, how)
    try:
        with pytest.raises(supervisor_state.NodeLocked) as e:
            take(bad, environ={})
        assert "cannot be used" in str(e.value) and str(bad) not in str(e.value).split("(")[-1]
        monkeypatch.setattr(config_mod, "home", lambda: tmp_path)
        monkeypatch.setattr(config_mod.Settings, "load", classmethod(lambda cls: type("S", (), {"dispatch": {}})()))
        monkeypatch.setattr(node_mod.DispatchConfig, "from_dict", staticmethod(lambda d, settings=None: object()))
        monkeypatch.setattr(node_mod, "log_to_stderr", lambda: None)
        real_take = supervisor_state.take
        monkeypatch.setattr(supervisor_state, "take", lambda d, environ=None: real_take(bad, environ={}))
        with pytest.raises(SystemExit) as ex:
            node_mod._run("http://hub", "t", latch=node_mod.ShutdownLatch())
        err = capsys.readouterr().err
        assert ex.value.code == 2 and err.count("\n") == 1 and err.startswith("board node: "), err
        assert "Traceback" not in err
    finally:
        if how != "a file in the way":
            (tmp_path / "read-only").chmod(0o700)


@pytest.mark.parametrize("value", ["", "relative/state"])
def test_r3_an_unusable_value_closes_admission_and_is_never_replaced_by_the_default(tmp_path, value):
    s = resolve(tmp_path / "data", environ={ENV: value})
    assert s.refusal is not None and ENV in s.refusal


def test_r3_records_at_the_data_directory_are_not_abandoned_by_setting_the_variable(tmp_path):
    data, ext = tmp_path / "data", tmp_path / "state"
    journal_of(data).commit(record_for(tmp_path))
    s = resolve(data, environ={ENV: str(ext)})
    assert s.refusal is not None and str(data / shimjournal.JOURNAL_DIR) in s.refusal and str(ext) in s.refusal


def test_r3_records_at_an_external_root_are_not_abandoned_by_unsetting_or_changing_it(tmp_path):
    data, ext, other = tmp_path / "data", tmp_path / "state", tmp_path / "other"
    for fd in take(data, environ={ENV: str(ext)})[1].fds:     # (records the root in the data directory's pointer file)
        os.close(fd)
    assert resolve(data, environ={}).refusal is None, "nothing journalled there: nothing to abandon"
    journal_of(ext).commit(record_for(tmp_path))
    for env in ({}, {ENV: str(other)}):
        r = resolve(data, environ=env)
        assert r.refusal is not None and str(ext) in r.refusal, env
    assert resolve(data, environ={ENV: str(ext)}).refusal is None


def test_r3_the_node_restores_from_the_resolved_root_and_closes_admission_on_a_refusal(nenv, tmp_path):
    ext = tmp_path / "state"
    r = record_for(nenv.node_dir)
    journal_of(ext).commit(r)
    state = resolve(nenv.node.log_dir, environ={ENV: str(ext)})
    node = fresh_node(nenv, state=state)
    assert node.state is state and node.groups.state(r.token) == node.groups.HELD
    assert node.restored is not None and node.restored.journal.directory == state.journal, "the watch reads it too"
    assert node.groups.closed is None
    journal_of(nenv.node.log_dir).commit(record_for(nenv.node_dir))     # records left at the old location too
    node = fresh_node(nenv, state=resolve(nenv.node.log_dir, environ={ENV: str(ext)}))
    assert node.groups.closed is not None and "move the records" in node.groups.closed
    assert node.groups.state(r.token) == node.groups.HELD, "what is at the new location is held all the same"


@pytest.mark.parametrize("which", ["journal", "markers"])
def test_r3_a_checkout_holding_or_inside_the_state_directories_is_refused(tmp_path, which):
    py = sys.executable
    pkg = str(ROOT)
    state = tmp_path / "board-home" / "data" / "node-logs"
    d = str(state / (shimjournal.JOURNAL_DIR if which == "journal" else supervisor_state.MARKER_DIR))
    kw = {"journal_dir": d} if which == "journal" else {"marker_dir": d}
    holds = shimtrust.check(str(tmp_path / "board-home"), pkg, py, **kw)
    assert isinstance(holds, shimtrust.SharesCheckout)
    assert holds.reason == (shimtrust.HOLDS_JOURNAL if which == "journal" else shimtrust.HOLDS_MARKERS)
    os.makedirs(os.path.join(d, "inner"))
    inside = shimtrust.check(os.path.join(d, "inner"), pkg, py, **kw)
    assert inside.reason == (shimtrust.INSIDE_JOURNAL if which == "journal" else shimtrust.INSIDE_MARKERS)
    other = tmp_path / "elsewhere"
    other.mkdir()
    assert shimtrust.shares_checkout(str(other), pkg, py, **kw) is None


def test_r3_the_launch_judges_its_own_journal_and_marker_directory(tmp_path):
    from agent_comms import node_groups, shimlaunch
    from agent_comms.shimjournal import Journal
    home = tmp_path / "home"
    home.mkdir()
    groups = node_groups.Groups()
    with pytest.raises(shimtrust.SharesCheckout) as e:
        shimlaunch.launch(groups=groups, journal=Journal(home / "data" / "shim-journal"), owners=shimlaunch.Owners(),
                          marker_dir=str(tmp_path / "markers"), cwd=str(home), argv=["true"], env={}, kill_grace=1,
                          log=str(tmp_path / "log"), stderr_log=str(tmp_path / "err"))
    assert e.value.reason == shimtrust.HOLDS_JOURNAL and groups.entries == {}, "nothing done"


_HOLDER = textwrap.dedent("""
    import sys, time
    from agent_comms import supervisor_state
    supervisor_state.take(sys.argv[1], environ={} if len(sys.argv) < 3 else {supervisor_state.ENV: sys.argv[2]})
    print("owned", flush=True)
    time.sleep(120)
""")


def _holder(*args):
    p = subprocess.Popen([sys.executable, "-c", _HOLDER, *map(str, args)], stdout=subprocess.PIPE, text=True,
                         cwd=str(ROOT))
    assert p.stdout.readline().strip() == "owned"
    return p


def test_r5_s3_a_second_node_process_on_one_data_directory_is_refused_and_a_crash_releases_it(tmp_path):
    data = tmp_path / "data"
    p = _holder(data)
    try:
        with pytest.raises(NodeLocked) as e:
            take(data, environ={})
        assert "another node process already runs on this data directory" in str(e.value)
        assert f"pid {p.pid}" in str(e.value)
    finally:
        p.send_signal(signal.SIGKILL)       # (a crash: the test's own child, through its handle)
        p.wait(10)
    for fd in take(data, environ={})[1].fds:
        os.close(fd)


def test_p3_a_node_starting_while_a_reader_looks_at_its_lock_starts(tmp_path):
    """(Supervised steering, Part 0, P3) `node_release.node_running` (and `consuming`) can only look at an flock by
    taking it shared for an instant. A node that starts in that instant is not refused naming the previous, dead node's
    pid: its lock is asked for again for a moment, and it starts. A node that really runs is still refused."""
    import fcntl
    import threading
    from agent_comms import node_release
    data = tmp_path / "data"
    data.mkdir()
    lock = data / supervisor_state.LOCK_FILE
    lock.write_text("99999\n")                          # (the previous node's pid, left in the file: it is dead)
    reader = os.open(lock, os.O_RDONLY)
    fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)  # (a reader's look, caught at its instant)
    threading.Timer(0.1, lambda: os.close(reader)).start()
    state, own = take(data, environ={})
    try:
        assert node_release.node_running(data), "it started: its lock is held"
    finally:
        for fd in own.fds:
            os.close(fd)
    p = _holder(data)
    try:
        with pytest.raises(NodeLocked) as e:
            take(data, environ={})
        assert f"pid {p.pid}" in str(e.value), "a running node is still refused"
    finally:
        p.send_signal(signal.SIGKILL)       # (the test's own child, through its handle)
        p.wait(10)


def test_r5_s3_two_data_directories_never_share_one_external_root(tmp_path):
    ext = tmp_path / "state"
    p = _holder(tmp_path / "a", ext)
    try:
        with pytest.raises(NodeLocked) as e:
            take(tmp_path / "b", environ={ENV: str(ext)})
        assert "supervisor state directory" in str(e.value)
        assert not (tmp_path / "b" / supervisor_state.POINTER_FILE).exists()
        held = take(tmp_path / "b", environ={})[1]     # its own data directory alone is free (the lock let go)
        for fd in held.fds:
            os.close(fd)
    finally:
        p.send_signal(signal.SIGKILL)
        p.wait(10)


def test_r5_s3_the_locks_are_never_inherited_by_a_child(tmp_path):
    data = tmp_path / "data"
    held = take(data, environ={})[1]
    child = subprocess.Popen(["sleep", "30"], close_fds=False)
    try:
        for fd in held.fds:
            os.close(fd)
        again = take(data, environ={})[1]      # the child kept nothing of it
        for fd in again.fds:
            os.close(fd)
    finally:
        child.kill()
        child.wait(10)


def test_r5_s3_run_takes_ownership_before_it_builds_the_node_and_refuses_with_one_line(tmp_path, monkeypatch, capsys):
    from agent_comms import config as config_mod
    order = []
    monkeypatch.setattr(config_mod, "home", lambda: tmp_path)
    monkeypatch.setattr(config_mod.Settings, "load", classmethod(lambda cls: type("S", (), {"dispatch": {}})()))
    monkeypatch.setattr(node_mod.DispatchConfig, "from_dict", staticmethod(lambda d, settings=None: object()))
    monkeypatch.setattr(node_mod, "log_to_stderr", lambda: None)

    def locked(data_dir, environ=None):
        order.append("own")
        raise NodeLocked("another node process already runs on this data directory (x): this one does not start")
    monkeypatch.setattr(supervisor_state, "take", locked)
    monkeypatch.setattr(node_mod, "Node", lambda *a, **k: order.append("node"))
    with pytest.raises(SystemExit) as e:
        node_mod._run("http://hub", "t", latch=node_mod.ShutdownLatch())
    assert e.value.code == 2 and order == ["own"], "refused before anything is built"
    assert "board node: another node process already runs" in capsys.readouterr().err


def test_sol_f2_the_data_directory_is_locked_before_any_migration_state_is_read(tmp_path, monkeypatch):
    """(Sol's review of 3ef583c, finding 2) `take` reads the pointer and the old location's records only while it holds
    the data directory's lock (another descriptor is refused the lock at that very moment), and syncs the pointer's
    directory before it returns (before any launch can be admitted at the new root)."""
    import errno
    import fcntl
    data, ext = tmp_path / "data", tmp_path / "state"
    seen, synced = [], []
    real_pointer, real_records, real_sync = (supervisor_state._pointer, supervisor_state._has_records,
                                             supervisor_state._sync_dir)

    def held() -> bool:
        fd = os.open(data / supervisor_state.LOCK_FILE, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError as e:
            return e.errno in (errno.EWOULDBLOCK, errno.EAGAIN)
        finally:
            os.close(fd)
    monkeypatch.setattr(supervisor_state, "_pointer", lambda d: (seen.append(("pointer", held())), real_pointer(d))[1])
    monkeypatch.setattr(supervisor_state, "_has_records",
                        lambda d: (seen.append(("records", held())), real_records(d))[1])
    monkeypatch.setattr(supervisor_state, "_sync_dir", lambda d: (synced.append(d), real_sync(d))[1])
    state, own = take(data, environ={ENV: str(ext)})
    try:
        assert seen and all(locked for _, locked in seen), seen
        assert ("pointer", True) in seen and ("records", True) in seen
        # (restated, C3-2c-c part 2, Sol's reviews of 80d67ae and 20e2b57: at the root's first use its storage id is
        # written and its directory synced, then the data directory's binding, then the pointer's)
        assert synced == [os.path.realpath(ext), os.path.realpath(data), os.path.realpath(data)], \
            "the pointer's directory synced before take returned"
        assert (data / supervisor_state.POINTER_FILE).exists() and state.external
    finally:
        for fd in own.fds:
            os.close(fd)
