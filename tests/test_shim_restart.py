"""Ownership C3-3: restore after restart (agent_comms/shimrestore.py). DESIGN_NOTES "Ownership C3-3: restore after
restart (test-driven only)".

REAL supervisors (test_groupshim's Kit, through test_shim_launch's Env). A node's restart is its registry made anew
and the journal restored into it from the same directories (`shimjournal.restore`, then the restore watch), as
`Node.__init__` does; the old node's death is its command pipe's end (what the shim sees when a node process dies,
`ShimChild.close_commands`). Every wait is bounded; every shim is reaped by its handle in the kit's cleanup."""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import groupshim, node_groups, shimjournal, shimlaunch, shimrestore   # noqa: E402

from test_groupshim import WAIT, shim_exit, wait_for     # noqa: E402
from test_shim_launch import SESSION, Env, kit          # noqa: E402,F401


@pytest.fixture
def env(kit):
    return Env(kit)


def restart(env) -> tuple[node_groups.Groups, shimrestore.Restored | None]:
    """A new node over the same directories: a fresh registry, the journal restored HELD into it before anything else,
    then its restore watch (None for an empty journal)."""
    groups, records = node_groups.Groups(), []
    assert shimjournal.restore(groups, env.kit.tmp / "logs", records) is None
    return groups, shimrestore.watch_from_start(groups, env.kit.tmp / "logs", records, time.monotonic, 1.0)


def fenced(groups, cwd) -> bool:
    spawned = []
    refused = groups.start(cwd, ("run", "probe"), lambda: spawned.append(1)) == (False, None)
    if not refused:
        groups._gone(("run", "probe"))
    return groups.blocked(cwd) and refused and not spawned


def step_until(watch, cond, timeout=WAIT) -> bool:
    return wait_for(lambda: (watch.step(), cond())[1], timeout, 0.05)


def test_the_supervisor_finished_after_the_node_died_the_new_node_releases_on_its_proof(env):
    """The node dies (its command pipe ends) while the CLI runs; the supervisor stops the group and publishes its proof.
    A new node restores the record HELD before anything else (its checkout admits nothing), proves it on a worker,
    removes the record and lifts the fence of that launch only: the checkout admits again."""
    launch = env.launch(["/bin/sh", "-c", "sleep 30"], session=SESSION)
    assert launch.outcome == shimlaunch.STARTED
    launch.handle.close_commands()              # (the old node dies)
    assert shim_exit(launch.handle) == groupshim.EXIT_EMPTY, "the supervisor finished the job and left its proof"
    groups, watch = restart(env)
    assert fenced(groups, env.cwd), "restored HELD before any admission"
    assert step_until(watch, lambda: launch.launch_id in watch.released), watch.held()
    assert not fenced(groups, env.cwd) and env.ids() == [], "released on its proof: the record gone, the fence lifted"


def test_the_supervisor_still_in_its_grace_at_the_start_is_watched_then_released_with_its_member_gone(env):
    """The CLI ignores TERM; the node dies; the new node starts while the supervisor waits out its grace before the
    KILL. The launch is WATCHED (held, waiting), then released on its proof once the group is really gone."""
    launch = env.launch(["/bin/sh", "-c", "trap '' TERM; sleep 60"], grace=2.0)
    cli = launch.handle
    launch.handle.close_commands()
    groups, watch = restart(env)
    watch.step()
    [held] = watch.held()
    assert held["reason"] == shimrestore.WAITING and not held["final"] and fenced(groups, env.cwd)
    assert step_until(watch, lambda: launch.launch_id in watch.released), watch.held()
    assert shim_exit(cli) == groupshim.EXIT_EMPTY and not fenced(groups, env.cwd)
    assert cli.cli_pid is None or not _alive(cli.cli_pid), "the member is really gone"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_a_supervisor_killed_with_no_proof_stays_held_until_a_persons_release(env, monkeypatch):
    """The supervisor is killed (no proof can ever come). The new node watches it to the supervisor's bound and then
    HOLDS it for a person, with the reason: no timeout releases it. A release asked for another checkout releases
    nothing; the person's release for its own checkout does (the record's identity rechecked)."""
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.5)
    launch = env.launch(["/bin/sh", "-c", "sleep 60"], grace=0.2)
    launch.handle._kill_shim()
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held() and watch.held()[0]["final"]), watch.held()
    [held] = watch.held()
    assert held["reason"] == shimrestore.EXPIRED.format(seconds=watch.watch_seconds) and fenced(groups, env.cwd)
    time.sleep(0.5)
    for _ in range(5):
        watch.step()
    assert fenced(groups, env.cwd) and env.ids() == [launch.launch_id], "no timeout releases it"
    assert watch.release_by_person(launch.launch_id, str(env.kit.tmp))
    assert step_until(watch, lambda: "another checkout" in watch.held()[0]["reason"])
    assert fenced(groups, env.cwd) and env.ids() == [launch.launch_id], "nothing released for another checkout"
    assert watch.release_by_person(launch.launch_id, env.cwd)
    assert step_until(watch, lambda: launch.launch_id in watch.released)
    assert not fenced(groups, env.cwd) and env.ids() == []
    assert not watch.release_by_person(launch.launch_id, env.cwd), "nothing is held for it any more"


@pytest.mark.parametrize("how", ["forged", "damaged", "legacy"])
def test_a_proof_that_does_not_verify_or_a_record_without_one_stays_held(env, how):
    """A forged proof (an attestation under another key), a damaged one, or a record written before restart evidence
    existed: HELD for a person at once, with the reason; never released by the watch."""
    import json
    launch = env.launch(["/bin/sh", "-c", "exit 0"])
    assert shim_exit(launch.handle) == groupshim.EXIT_EMPTY
    [r] = env.journal.load()
    marker = Path(r.marker)
    if how == "forged":
        rec = json.loads(marker.read_text())
        rec["restart"] = groupshim.restart_value(b"y" * groupshim.KEY_BYTES, "empty")
        marker.write_text(json.dumps(rec) + "\n")
    elif how == "damaged":
        marker.write_bytes(marker.read_bytes()[:-10])
    else:
        path = Path(env.journal.directory) / f"{r.launch_id}.json"
        rec = json.loads(path.read_text())
        rec["v"] = 1
        del rec["verifiers"], rec["session"]
        path.write_text(json.dumps(rec) + "\n")
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held() and watch.held()[0]["final"]), watch.held()
    want = shimlaunch.RESTART_LEGACY if how == "legacy" else shimlaunch.RESTART_BAD_PROOF
    assert watch.held()[0]["reason"] == want and fenced(groups, env.cwd) and env.ids() == [r.launch_id]


def test_an_empty_journal_builds_no_watch_and_reads_nothing(env, monkeypatch):
    """With no record the node builds no restore watch, and does not even read the boot identity: as before C3-3."""
    read = []
    monkeypatch.setattr(groupshim, "boot_id", lambda: read.append(1))
    groups, watch = restart(env)
    assert watch is None and read == [] and not groups.blocked(env.cwd)


def test_a_stalled_removal_never_holds_the_loop_nor_the_other_launches(env, tmp_path, monkeypatch):
    """Two launches proved after the node died; the first one's record removal HANGS on its worker (a stalled sync).
    The loop's steps return at once; the other launch is released; the stalled one keeps its fence until its removal
    completes, then is released too."""
    other = tmp_path / "other"
    other.mkdir()
    a = env.launch(["/bin/sh", "-c", "exit 0"])
    b = env.launch(["/bin/sh", "-c", "exit 0"], cwd=str(other))
    assert shim_exit(a.handle) == groupshim.EXIT_EMPTY and shim_exit(b.handle) == groupshim.EXIT_EMPTY
    groups, watch = restart(env)
    gate, real = threading.Event(), watch.journal.remove

    def remove(launch_id):
        if launch_id == a.launch_id:
            assert gate.wait(WAIT * 2)
        return real(launch_id)
    monkeypatch.setattr(watch.journal, "remove", remove)
    try:
        t0 = time.monotonic()
        assert step_until(watch, lambda: b.launch_id in watch.released)
        took = []
        for _ in range(10):
            s = time.monotonic()
            watch.step()
            took.append(time.monotonic() - s)
        assert max(took) < 0.1, ("a step never waits", took)
        assert fenced(groups, env.cwd) and not fenced(groups, str(other)), "the stalled one keeps its fence"
    finally:
        gate.set()
    assert step_until(watch, lambda: a.launch_id in watch.released) and not fenced(groups, env.cwd)
    assert time.monotonic() - t0 < WAIT * 2


def test_a_removal_that_fails_keeps_the_fence_and_is_asked_again(env, monkeypatch):
    """The proof verifies but the record's removal FAILS (its directory's sync): the fence stays and the record with
    it; the next poll asks again, and only that removal's success lifts the fence."""
    launch = env.launch(["/bin/sh", "-c", "exit 0"])
    assert shim_exit(launch.handle) == groupshim.EXIT_EMPTY
    groups, watch = restart(env)
    real, calls = watch.journal.remove, []

    def remove(launch_id):
        calls.append(launch_id)
        if len(calls) == 1:
            raise OSError("the journal directory's sync failed")
        return real(launch_id)
    monkeypatch.setattr(watch.journal, "remove", remove)
    assert step_until(watch, lambda: len(calls) == 1 and launch.launch_id not in watch._jobs)
    assert fenced(groups, env.cwd) and env.ids() == [launch.launch_id] and watch.released == []
    assert step_until(watch, lambda: launch.launch_id in watch.released) and len(calls) == 2
    assert not fenced(groups, env.cwd) and env.ids() == []


def test_a_stalled_proof_read_never_holds_the_loop_nor_the_other_launches(env, tmp_path, monkeypatch):
    """The first launch's proof read HANGS on its worker (a marker on a stalled disk). The loop's steps return at once,
    the other launch is released, and the stalled one stays held (WAITING, its fence kept) until its read returns."""
    other = tmp_path / "other"
    other.mkdir()
    a = env.launch(["/bin/sh", "-c", "exit 0"])
    b = env.launch(["/bin/sh", "-c", "exit 0"], cwd=str(other))
    assert shim_exit(a.handle) == groupshim.EXIT_EMPTY and shim_exit(b.handle) == groupshim.EXIT_EMPTY
    groups, watch = restart(env)
    gate, real = threading.Event(), shimlaunch.restart_proof

    def proof(record):
        if record.launch_id == a.launch_id:
            assert gate.wait(WAIT * 2)
        return real(record)
    monkeypatch.setattr(shimlaunch, "restart_proof", proof)
    try:
        assert step_until(watch, lambda: b.launch_id in watch.released)
        took = []
        for _ in range(10):
            s = time.monotonic()
            watch.step()
            took.append(time.monotonic() - s)
        assert max(took) < 0.1, ("a step never waits", took)
        assert [h["reason"] for h in watch.held()] == [shimrestore.WAITING] and fenced(groups, env.cwd)
    finally:
        gate.set()
    assert step_until(watch, lambda: a.launch_id in watch.released) and not fenced(groups, env.cwd)


OLD_NODE = """
import json, sys, time
sys.path.insert(0, {root!r})
from agent_comms import node_groups, shimchild, shimjournal, shimlaunch
spec = json.loads(sys.argv[1])
launch = shimlaunch.launch(groups=node_groups.Groups(), journal=shimjournal.Journal(spec["journal"]),
                           owners=shimlaunch.Owners(), marker_dir=shimchild.make_marker_dir(spec["markers"]),
                           cwd=spec["cwd"], argv=spec["argv"], env=spec["env"], kill_grace=spec["grace"],
                           log=spec["log"], stderr_log=spec["stderr"], session=spec["session"])
print(json.dumps({{"outcome": launch.outcome, "launch": launch.launch_id}}), flush=True)
time.sleep(600)
"""


@pytest.mark.parametrize("argv,grace", [(["/bin/sh", "-c", "sleep 60"], 0.5),
                                        (["/bin/sh", "-c", "trap '' TERM; sleep 60"], 2.0)],
                         ids=["finished-after-the-node-died", "still-in-its-grace-at-the-start"])
def test_a_real_node_process_killed_mid_launch_and_a_new_one_over_the_same_directories(env, argv, grace):
    """A REAL node restart: a node process (this test's child) launches a supervised CLI and is SIGKILLed (through its
    own handle) while the CLI runs. Its supervisor sees its command pipe end, stops the group and leaves its proof
    (the CLI that ignores TERM is KILLed a grace later). A new node (this process) over the same directories restores
    the launch HELD before anything else and releases it on that proof alone."""
    import json
    import select
    import subprocess
    script = env.kit.tmp / "old_node.py"
    script.write_text(OLD_NODE.format(root=str(Path(__file__).resolve().parents[1])))
    spec = {"journal": str(env.journal.directory), "markers": str(env.kit.tmp / "old-markers"), "cwd": env.cwd,
            "argv": argv, "env": {"PATH": "/usr/bin:/bin"}, "grace": grace, "log": str(env.kit.tmp / "old.log"),
            "stderr": str(env.kit.tmp / "old-stderr.log"), "session": SESSION}
    old = subprocess.Popen([sys.executable, str(script), json.dumps(spec)], stdout=subprocess.PIPE,
                           cwd=str(env.kit.tmp))
    env.kit.procs.append(old)
    ready, _, _ = select.select([old.stdout], [], [], WAIT)
    assert ready, "the old node launched"
    said = json.loads(old.stdout.readline())
    assert said["outcome"] == shimlaunch.STARTED and env.ids() == [said["launch"]]
    old.kill()                                  # (the node process dies; its own child, through its handle)
    old.wait(timeout=WAIT)
    groups, watch = restart(env)
    assert fenced(groups, env.cwd), "restored HELD before any admission"
    watch.step()
    assert [h["session"] for h in watch.held()] == [SESSION] or said["launch"] in watch.released
    assert step_until(watch, lambda: said["launch"] in watch.released, WAIT * 2), watch.held()
    assert not fenced(groups, env.cwd) and env.ids() == []


def test_a_stale_completion_acts_on_nothing_and_two_restarts_in_a_row_hold_what_they_must(env, tmp_path):
    """A completion for a launch not pending here (already released, or another node's) lifts nothing. A crash between
    the record's durable removal and its fence's lift: the next start finds no record and fences nothing (the removal
    was the release). A launch still unproved stays HELD across a second restart."""
    second = tmp_path / "second"        # (its own checkout: the first launch's entry still fences env.cwd here)
    second.mkdir()
    proved = env.launch(["/bin/sh", "-c", "exit 0"])
    assert shim_exit(proved.handle) == groupshim.EXIT_EMPTY
    groups, watch = restart(env)
    watch._done.put(("f" * 32, "removed", ""))
    watch.step()
    assert watch.released == [] and fenced(groups, env.cwd), "a stale completion lifts nothing"
    env.journal.remove(proved.launch_id)            # (the removal done; the node "crashes" before its lift)
    groups2, watch2 = restart(env)
    assert watch2 is None and not fenced(groups2, env.cwd), "the next start fences nothing: no record"
    unproved = env.launch(["/bin/sh", "-c", "sleep 60"], cwd=str(second))
    unproved.handle._kill_shim()
    for _ in range(2):
        groups3, watch3 = restart(env)
        assert fenced(groups3, str(second)) and env.ids() == [unproved.launch_id], "held across restarts"
