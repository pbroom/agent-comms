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


def person(watch, launch_id, checkout) -> bool:
    """A person's release as `board node-release` makes it: against the launch's current final entry, with its release
    token (none while it is not final: refused)."""
    return watch.release_by_person(launch_id, checkout, watch.token_of(launch_id))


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
    KILL. The launch is WATCHED (held, waiting), then released on its proof once the group is really gone. (The CLI is
    the shim tests' TERM-ignoring stand-in, and the node dies only once it is up: a shell's `trap` could still be
    starting when the TERM came, and the CLI die at once, so the grace was never shown.)"""
    up = env.kit.path("grace-up")
    launch = env.launch(env.kit.argv(ignore_term=True, started=up, wait_abort=True), grace=2.0)
    cli = launch.handle
    assert wait_for(lambda: Path(up).exists(), WAIT)
    launch.handle.close_commands()
    groups, watch = restart(env)
    watch.step()
    [held] = watch.held()
    assert held["reason"] == shimrestore.WAITING and not held["final"] and fenced(groups, env.cwd)
    time.sleep(0.5)
    assert cli.shim_poll() is None and not watch.released, "still in its grace: the supervisor runs, nothing released"
    assert step_until(watch, lambda: launch.launch_id in watch.released), watch.held()
    assert shim_exit(cli) == groupshim.EXIT_EMPTY and not fenced(groups, env.cwd)
    assert cli.cli_pid is None or not _alive(cli.cli_pid), "the member is really gone"


def test_review_s1_a_release_asked_while_the_launch_is_still_being_proved_is_refused(env):
    """(Independent review, S1; its reproduction) A CLI that ignores TERM, with a grace of 8 s; its node dies; the new
    node is still PROVING it (its supervisor is in its grace). A person's release asked now is REFUSED, by
    `board node-release` (with a message to wait, and why) and by the watch itself (`release_by_person`): the checkout
    stays fenced, the record stays, and the supervisor and its CLI run on untouched."""
    from types import SimpleNamespace
    from agent_comms import cli, node_release
    # (the shim tests' stand-in that ignores TERM and waits until the test's cleanup: a CLI that outlives the TERM;
    # its node dies only once it is up, its TERM ignored, as the shim's own tests wait for it)
    up = env.kit.path("s1-up")
    launch = env.launch(env.kit.argv(ignore_term=True, started=up, wait_abort=True), grace=8.0)
    assert wait_for(lambda: Path(up).exists(), WAIT)
    launch.handle.close_commands()
    groups, watch = restart(env)
    logs = env.kit.tmp / "logs"
    assert step_until(watch, lambda: node_release.held(logs) and not node_release.held(logs)[0]["final"])
    ask = SimpleNamespace(cmd="node-release", launch=launch.launch_id, checkout=env.cwd, confirm_gone=True)
    with pytest.raises(SystemExit, match="still being proved"):
        cli._node_held(ask, None, data_dir=logs)
    assert not (logs / node_release.REQUESTS).exists() or os.listdir(logs / node_release.REQUESTS) == []
    assert watch.token_of(launch.launch_id) is None, "no release token while it is being proved"
    assert watch.release_by_person(launch.launch_id, env.cwd, "0" * 32) is False, "the watch refuses it too"
    for _ in range(10):
        watch.step()
        time.sleep(0.1)
    assert fenced(groups, env.cwd) and env.ids() == [launch.launch_id] and watch.released == []
    assert launch.handle.shim_poll() is None, "the supervisor (and so its group) runs on, untouched"


def test_review_s1_once_final_a_cli_still_running_in_the_checkout_refuses_the_persons_release(env, monkeypatch):
    """(Independent review, S1, its second case) The watch expired while the old supervisor was still in its grace: the
    launch is final (handed to a person), but its CLI still runs in the checkout. `board node-release` REFUSES, naming
    the pids it found there (a read-only lsof listing, never a signal); nothing is asked, the fence kept."""
    from types import SimpleNamespace
    from agent_comms import cli, node_release
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.3)
    up = env.kit.path("final-up")
    launch = env.launch(env.kit.argv(ignore_term=True, started=up, wait_abort=True), grace=8.0)
    assert wait_for(lambda: Path(up).exists(), WAIT)
    launch.handle.close_commands()
    groups, watch = restart(env)
    logs = env.kit.tmp / "logs"
    assert step_until(watch, lambda: (node_release.held(logs) or [{}])[0].get("final") is True)
    assert launch.handle.shim_poll() is None, "the supervisor is still in its grace: the CLI lives"
    ask = SimpleNamespace(cmd="node-release", launch=launch.launch_id, checkout=env.cwd, confirm_gone=True)
    with pytest.raises(SystemExit, match="processes still run in this checkout"):
        cli._node_held(ask, None, data_dir=logs)
    assert not (logs / node_release.REQUESTS).exists() or os.listdir(logs / node_release.REQUESTS) == []
    assert fenced(groups, env.cwd) and env.ids() == [launch.launch_id]


def test_review_s3_known_limit_a_same_user_writer_can_forge_a_release_without_the_key(env):
    """KNOWN LIMIT, NOT A GUARANTEE (independent review, S3). The restart attestation protects against accidents and
    against another launch's or another boot's marker, NOT against a hostile process of the same user that can write the
    node's data directory: such a process rewrites the record's verifiers to a value of its choosing and writes a
    version-3-shaped marker with the matching `restart` (and a junk MAC, which a restarted node cannot check without the
    key), and the restarted node RELEASES the launch while its CLI still lives. This pins what happens today, so nobody
    mistakes the attestation for more than it is (DESIGN_NOTES, the same-user limit)."""
    import dataclasses
    import json
    up = env.kit.path("forge-up")
    launch = env.launch(env.kit.argv(ignore_term=True, started=up, wait_abort=True), grace=8.0)
    assert wait_for(lambda: Path(up).exists(), WAIT)
    launch.handle._kill_shim()          # (no proof can ever come; the CLI lives on, until the test's cleanup)
    [r] = env.journal.load()
    x = "ab" * 32                       # (the forger's own "attestation": no key involved)
    forged = dataclasses.replace(r, verifiers={o: shimjournal.verifier_of(r.launch_id, r.boot, o, x)
                                               for o in shimjournal.RELEASING_OUTCOMES})
    os.unlink(Path(env.journal.directory) / f"{r.launch_id}.json")
    env.journal.commit(forged)
    Path(r.marker).write_text(json.dumps({"v": groupshim.MARKER_VERSION, "outcome": "empty", "cli_pid": 4242,
                                          "leader_exit": 0, "boot": r.boot, "restart": x, "mac": "0" * 64}) + "\n")
    groups, watch = restart(env)
    assert step_until(watch, lambda: launch.launch_id in watch.released), watch.held()
    assert not fenced(groups, env.cwd), "released, though the CLI still runs: the same-user limit"


def test_codex_reads_are_fair_a_fifth_launch_with_a_proof_is_released_before_the_deadline(env, tmp_path, monkeypatch):
    """(The Codex review's finding) Five restored launches, JOBS_MAX (4) read workers: the first four have no marker and
    their reads come back between polls; the fifth (last in the scheduling order) has a valid proof. Every launch is
    read before the deadline: the fifth is released, the four others are handed to a person at the deadline."""
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 2.5)
    records = crafted(env, tmp_path, shimrestore.JOBS_MAX + 1)
    groups, watch = restart(env)
    target = list(watch.pending)[-1]
    reads: dict[str, int] = {}

    def proof(rec):
        reads[rec.launch_id] = reads.get(rec.launch_id, 0) + 1
        return ("empty", "") if rec.launch_id == target else (None, shimlaunch.RESTART_NO_PROOF)
    monkeypatch.setattr(shimlaunch, "restart_proof", proof)
    assert step_until(watch, lambda: target in watch.released)
    assert time.monotonic() < watch.deadline, "released before the deadline"
    assert step_until(watch, lambda: len(watch.held()) == len(records) - 1 and all(h["final"] for h in watch.held()))
    assert all(reads.get(r.launch_id) for r in records), "every launch read"


def test_review_nit_the_deadline_starts_at_the_first_step_not_at_the_watchs_construction(env, tmp_path, monkeypatch):
    """(Independent review, nit) The node's start-up work (its recover, its first hello) takes longer than the watch's
    window before its loop's first step: nothing is expired unread; the window starts at that first step."""
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.3)
    monkeypatch.setattr(shimrestore, "KILL_ROUNDS", 0)
    monkeypatch.setattr(shimlaunch, "restart_proof", lambda rec: (None, shimlaunch.RESTART_NO_PROOF))
    crafted(env, tmp_path, 1)
    groups, watch = restart(env)
    time.sleep(0.6)                     # (start-up work, longer than the window)
    watch.step()
    [held] = watch.held()
    assert held["reason"] == shimrestore.WAITING and not held["final"], "not expired before its first step"
    assert step_until(watch, lambda: watch.held()[0]["final"])
    assert watch.held()[0]["reason"] == shimrestore.EXPIRED.format(seconds=watch.watch_seconds)


def test_review_nit_a_publish_stalled_on_disk_never_stops_the_persons_requests(env, tmp_path, monkeypatch):
    """(Independent review, nit) The held view's write HANGS (a stalled disk); a person's request is still read and
    applied (the inbox's take is its own job): released."""
    from agent_comms import node_release
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"] and not watch._publish_busy)
    gate, real = threading.Event(), node_release.publish

    def publish(data_dir, view, **kw):      # (review fixes, R2: the live checkouts and a closed admission ride along)
        assert gate.wait(WAIT * 2)
        return real(data_dir, view, **kw)
    monkeypatch.setattr(node_release, "publish", publish)
    try:
        watch._published = None         # (the view to be written again: that write hangs)
        assert step_until(watch, lambda: watch._publish_busy)
        node_release.ask(env.kit.tmp / "logs", r.launch_id, r.cwd, watch.token_of(r.launch_id))
        assert step_until(watch, lambda: r.launch_id in watch.released), "the request read while the publish hangs"
    finally:
        gate.set()


def test_sol_r5_a_request_queued_before_expiry_and_consumed_after_it_is_refused(env, tmp_path, monkeypatch):
    """(Sol's fifth review) A request is written while the launch is still being proved (by a writer that bypassed the
    CLI's guard, or left behind), and the inbox's take stalls until after the deadline. When the take returns, the
    launch is final, but the request was not made against that final entry: REFUSED, nothing released."""
    from agent_comms import node_release
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.5)
    monkeypatch.setattr(shimlaunch, "restart_proof", lambda rec: (None, shimlaunch.RESTART_NO_PROOF))
    [r] = crafted(env, tmp_path, 1)
    logs = env.kit.tmp / "logs"
    gate, real_take, entered = threading.Event(), node_release.take, threading.Event()

    def take(data_dir):
        entered.set()
        assert gate.wait(WAIT * 2)
        return real_take(data_dir)
    monkeypatch.setattr(node_release, "take", take)
    groups, watch = restart(env)
    try:
        assert step_until(watch, entered.is_set)
        assert not watch.held()[0]["final"]
        _queue_request_as_of_now(logs, watch, r)            # (while it is still being proved)
        assert step_until(watch, lambda: watch.held()[0]["final"]), "expired"
    finally:
        gate.set()
    assert step_until(watch, lambda: not watch._take_busy)
    for _ in range(5):
        watch.step()
        time.sleep(0.05)
    assert watch.released == [] and fenced(groups, r.cwd) and env.ids() == [r.launch_id]
    assert r.launch_id in watch.ignored, "refused: not made against the final entry"


def test_sol_r5_each_final_entry_gets_a_fresh_token_and_an_earlier_ones_request_is_refused(env, tmp_path):
    """(Sol's fifth review) A person's request for the wrong checkout is refused, which makes the launch final again,
    for that reason: a NEW release token. A request carrying the earlier final entry's token is refused, even for the
    right checkout; one with the current token is accepted and releases."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    first = watch.token_of(r.launch_id)
    assert watch.release_by_person(r.launch_id, str(tmp_path), first)
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.ANOTHER_CHECKOUT)
    second = watch.token_of(r.launch_id)
    assert second and second != first and watch.held()[0]["release_token"] == second
    assert watch.release_by_person(r.launch_id, r.cwd, first) is False, "the earlier entry's token: refused"
    assert watch.release_by_person(r.launch_id, r.cwd, second)
    assert step_until(watch, lambda: r.launch_id in watch.released) and not fenced(groups, r.cwd)


def _queue_request_as_of_now(logs, watch, r):
    """A request for `r` as a writer would make it now, while the launch is still being proved: well-formed, but with
    no token of a final entry to give (the view shows none yet), so whatever token it carries is not the one the
    launch's final entry will get."""
    import json
    from agent_comms import node_release
    assert watch.token_of(r.launch_id) is None
    d = logs / node_release.REQUESTS
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    (d / f"{r.launch_id}.json").write_text(json.dumps(
        {"v": node_release.REQUEST_VERSION, "launch": r.launch_id, "checkout": r.cwd, "group_gone": True,
         "token": "0" * 32}) + "\n")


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
    assert person(watch, launch.launch_id, str(env.kit.tmp))
    assert step_until(watch, lambda: "another checkout" in watch.held()[0]["reason"])
    assert fenced(groups, env.cwd) and env.ids() == [launch.launch_id], "nothing released for another checkout"
    assert person(watch, launch.launch_id, env.cwd)
    assert step_until(watch, lambda: launch.launch_id in watch.released)
    assert not fenced(groups, env.cwd) and env.ids() == []
    assert not person(watch, launch.launch_id, env.cwd), "nothing is held for it any more"


@pytest.mark.parametrize("how", ["forged", "damaged", "legacy"])
def test_a_proof_that_does_not_verify_or_a_record_without_one_stays_held(env, how, monkeypatch):
    """A forged proof (an attestation under another key), a damaged one, or a record written before restart evidence
    existed: HELD, with the reason; never released by the watch. (Supervisor review fixes, R5 S2: restated
    deliberately) A record without a verifier is a person's AT ONCE (no marker can ever prove it); a marker that does
    not verify is NO PROOF YET (it may be half-written): watched, read again, its diagnostic shown, and a person's only
    at the deadline, with that diagnostic."""
    import json
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.5)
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
    if how != "legacy":
        assert step_until(watch, lambda: "its last read" in watch.held()[0]["reason"]), watch.held()
        assert not watch.held()[0]["final"] and shimlaunch.RESTART_BAD_PROOF in watch.held()[0]["reason"]
    assert step_until(watch, lambda: watch.held() and watch.held()[0]["final"],
                      timeout=watch.watch_seconds + WAIT), watch.held()
    if how == "legacy":
        assert watch.clock() < watch.deadline, "a record without a verifier is a person's at once, not at the deadline"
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


def crafted(env, tmp_path, n, **over) -> list:
    """`n` records of THIS boot, each in its own checkout, committed to the journal (no supervisor behind them)."""
    from test_shim_restore import record_for
    out = []
    for i in range(n):
        d = tmp_path / f"c{i}"
        d.mkdir()
        fields = dict(boot=groupshim.boot_id(), verifiers={"empty": "0" * 64, "never_started": "0" * 64})
        fields.update(over)
        r = record_for(d, **fields)
        env.journal.commit(r)
        out.append(r)
    return out


def test_sol_1_a_valid_proof_from_before_a_reboot_does_not_release(env, monkeypatch):
    """(Sol, finding 1) The supervisor finished and left a VALID proof; then the machine restarted. The new node holds
    the launch for a person at once (a restart is not proof in this PR), reads nothing for it and never releases it;
    the person's release still does."""
    launch = env.launch(["/bin/sh", "-c", "exit 0"])
    assert shim_exit(launch.handle) == groupshim.EXIT_EMPTY
    [r] = env.journal.load()
    assert shimlaunch.restart_proof(r) == ("empty", ""), "the proof is valid"
    monkeypatch.setattr(groupshim, "boot_id", lambda: "00000000-0000-4000-8000-000000000000")
    read = []
    real = shimlaunch.restart_proof
    monkeypatch.setattr(shimlaunch, "restart_proof", lambda rec: (read.append(1), real(rec))[1])
    groups, watch = restart(env)
    for _ in range(5):
        watch.step()
        time.sleep(0.05)
    [held] = watch.held()
    assert held["reason"] == shimrestore.REBOOTED and held["final"] and read == []
    assert fenced(groups, env.cwd) and env.ids() == [launch.launch_id] and watch.released == []
    assert person(watch, launch.launch_id, env.cwd)
    assert step_until(watch, lambda: launch.launch_id in watch.released) and not fenced(groups, env.cwd)


def test_sol_2_the_deadline_is_the_loops_own_and_a_late_proof_authorizes_nothing(env, tmp_path, monkeypatch):
    """(Sol, finding 2) Every proof read STALLS (more launches than read workers). At the deadline the loop hands every
    watched launch to a person, read or not. A person's release goes through meanwhile (its own workers). The stalled
    reads then come back with a proof: too late, they authorize nothing."""
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.5)
    records = crafted(env, tmp_path, shimrestore.JOBS_MAX + 2)
    gate = threading.Event()

    def proof(rec):
        assert gate.wait(WAIT * 2)
        return "empty", ""
    monkeypatch.setattr(shimlaunch, "restart_proof", proof)
    groups, watch = restart(env)
    try:
        watch.step()
        assert sum(1 for _, p in watch._jobs if p == "read") == shimrestore.JOBS_MAX
        assert step_until(watch, lambda: all(h["final"] for h in watch.held()))
        reasons = sorted(h["reason"] for h in watch.held())
        expired, unread = (x.format(seconds=watch.watch_seconds) for x in (shimrestore.EXPIRED, shimrestore.UNREAD))
        # (Sol's fifth review) the JOBS_MAX launches whose reads stalled expired; the two never read say so: all HELD
        assert reasons == sorted([expired] * shimrestore.JOBS_MAX + [unread] * 2), reasons
        # The person releases a launch whose OWN read is still stalled (its read job outstanding): its action is not
        # held by that read. (Chosen from the stalled reads, not by position: which launches got the read workers
        # follows the restore's order, so `records[0]` was sometimes one never read, and this was not tested.)
        first = next(r for r in records if (r.launch_id, "read") in watch._jobs)
        assert person(watch, first.launch_id, first.cwd)
        assert step_until(watch, lambda: first.launch_id in watch.released), "a person's release is not starved"
        assert (first.launch_id, "read") in watch._jobs, "released while its own read was still stalled"
    finally:
        gate.set()
    time.sleep(0.3)
    for _ in range(10):
        watch.step()
        time.sleep(0.02)
    rest = [r for r in records if r is not first]
    assert watch.removing == set() and watch.released == [first.launch_id], "late proofs authorize nothing"
    assert sorted(env.ids()) == sorted(r.launch_id for r in rest)
    assert all(fenced(groups, r.cwd) for r in rest)


def test_sol_2_a_proof_taken_after_the_deadline_authorizes_nothing_even_in_the_step_that_expires(env, tmp_path,
                                                                                                  monkeypatch):
    """(Sol, finding 2) A proof answer waiting in the queue when the deadline has passed (the loop takes it in the same
    step that will expire the watch): it authorizes nothing; the launch is handed to a person."""
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.2)
    gate = threading.Event()
    monkeypatch.setattr(shimlaunch, "restart_proof", lambda rec: (gate.wait(WAIT), (None, "x"))[1])
    [r] = crafted(env, tmp_path, 1)
    groups, watch = restart(env)
    try:
        watch.step()
        time.sleep(watch.deadline - time.monotonic() + 0.1)
        watch._done.put((r.launch_id, "read", "proved", "empty"))
        watch.step()
        assert watch.removing == set() and watch.held()[0]["final"] and fenced(groups, r.cwd)
    finally:
        gate.set()


def test_sol_2_a_removal_authorized_in_time_completes_after_the_deadline(env, monkeypatch):
    """(Sol, finding 2) The proof verified in time, so the removal is authorized; its sync stalls past the deadline. It
    is not expired: held as being removed (not for a person), and released once the removal is durable."""
    monkeypatch.setattr(shimrestore, "WATCH_MARGIN", 0.3)
    launch = env.launch(["/bin/sh", "-c", "exit 0"], grace=0.1)
    assert shim_exit(launch.handle) == groupshim.EXIT_EMPTY
    groups, watch = restart(env)
    gate, real = threading.Event(), watch.journal.remove

    def remove(launch_id):
        assert gate.wait(WAIT * 2)
        return real(launch_id)
    monkeypatch.setattr(watch.journal, "remove", remove)
    try:
        assert step_until(watch, lambda: launch.launch_id in watch.removing)
        time.sleep(watch.deadline - time.monotonic() + 0.1)
        watch.step()
        [held] = watch.held()
        assert held["reason"] == shimrestore.REMOVING and not held["final"] and fenced(groups, env.cwd)
    finally:
        gate.set()
    assert step_until(watch, lambda: launch.launch_id in watch.released) and not fenced(groups, env.cwd)


def test_sol_3_a_replaced_record_refuses_the_persons_release(env, tmp_path, monkeypatch):
    """(Sol, finding 3) The journal's record for the launch was REPLACED after the restore (same launch id and
    checkout, another identity field): the person's release is refused, nothing removed, the fence kept. And refused
    by the person's CHECK itself: no removal is ever authorized or attempted for it (the removal's own exact-record
    check, Sol's second review, would void it too, with the same reason; this pins that the check before it holds)."""
    import dataclasses
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    removals, real = [], watch._remove
    monkeypatch.setattr(watch, "_remove", lambda rec, unlinked: (removals.append(rec.launch_id), real(rec, unlinked))[1])
    os.unlink(Path(env.journal.directory) / f"{r.launch_id}.json")     # (the file replaced: a same-user writer)
    env.journal.commit(dataclasses.replace(r, shim_pid=4242))
    assert person(watch, r.launch_id, r.cwd)
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.REPLACED)
    for _ in range(3):
        watch._next_poll = float("-inf")
        watch.step()
        time.sleep(0.05)
    assert removals == [] and r.launch_id not in watch._person_ok, "no removal was authorized for a replaced record"
    assert fenced(groups, r.cwd) and env.ids() == [r.launch_id] and watch.released == []


def test_sol_3_a_persons_release_whose_sync_fails_once_after_the_unlink_completes_on_the_retry(env, tmp_path,
                                                                                             monkeypatch):
    """(Sol, finding 3) The person's release passes its check; the record is unlinked but the directory's sync FAILS
    once. The retry completes the removal (the authorization is kept, the journal not checked again) and only then is
    the fence lifted."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    calls = _sync_fails_once(watch, monkeypatch)
    assert person(watch, r.launch_id, r.cwd)
    assert step_until(watch, lambda: r.launch_id in watch._unlinked and (r.launch_id, "act") not in watch._jobs)
    assert fenced(groups, r.cwd) and watch.held()[0]["reason"] == shimrestore.REMOVING, "the fence stays meanwhile"
    assert env.ids() == [], "the real removal unlinked it"
    assert step_until(watch, lambda: r.launch_id in watch.released)
    assert calls == [(r.launch_id, True), (r.launch_id, False)], "the retry only synced"
    assert not fenced(groups, r.cwd) and env.ids() == []


def _sync_fails_once(watch, monkeypatch) -> list:
    """The REAL `Journal.remove`, whose directory sync fails on its first call (after its unlink); its calls."""
    from agent_comms import shimjournal
    real_sync, real_remove, calls, failed = shimjournal._sync_dir, watch.journal.remove, [], []

    def sync(path):
        if not failed:
            failed.append(1)
            raise OSError(5, "Input/output error")
        return real_sync(path)

    def remove(launch_id, unlink=True):
        calls.append((launch_id, unlink))
        return real_remove(launch_id, unlink=unlink)
    monkeypatch.setattr(shimjournal, "_sync_dir", sync)
    monkeypatch.setattr(watch.journal, "remove", remove)
    return calls


def test_sol_r3_a_record_that_reappears_before_the_sync_only_retry_is_refused_and_never_unlinked(env, tmp_path,
                                                                                                monkeypatch):
    """(Sol's third review) The removal's own unlink succeeded and its sync failed; before the sync-only retry an
    offline repair puts the SAME record back. The retry refuses it (REAPPEARED) and unlinks nothing: the record stays,
    the fence kept, a person's."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    calls = _sync_fails_once(watch, monkeypatch)
    assert person(watch, r.launch_id, r.cwd)
    assert step_until(watch, lambda: r.launch_id in watch._unlinked and (r.launch_id, "act") not in watch._jobs)
    assert env.ids() == []
    env.journal.commit(r)                       # (the offline repair: the same record, back)
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.REAPPEARED)
    assert calls == [(r.launch_id, True)], "the retry never called remove: nothing unlinked"
    assert env.ids() == [r.launch_id] and fenced(groups, r.cwd) and watch.released == []
    assert watch.held()[0]["final"] and r.launch_id not in watch._unlinked


def test_sol_r3_the_sync_only_retry_never_unlinks_even_a_record_back_after_its_read(env, tmp_path, monkeypatch):
    """(Sol's third review) The record comes back AFTER the sync-only retry has read the journal (its read saw nothing):
    the retry only syncs, so the record put back is left in place. (Sol's fourth review) And the post-sync check finds
    it back: no removal reported, the fence kept (this pin first expected a release here, the window Sol named)."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    _sync_fails_once(watch, monkeypatch)
    assert person(watch, r.launch_id, r.cwd)
    assert step_until(watch, lambda: r.launch_id in watch._unlinked and (r.launch_id, "act") not in watch._jobs)
    real_get = watch.journal.get        # (review fixes, R8: the removal reads this launch's record alone)

    def get(launch_id):
        out = real_get(launch_id)
        env.journal.commit(r)           # (put back just after this read)
        return out
    monkeypatch.setattr(watch.journal, "get", get)
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.REAPPEARED)
    assert env.ids() == [r.launch_id], "the sync-only retry unlinked nothing"
    assert fenced(groups, r.cwd) and watch.released == []


def test_sol_r3_a_record_gone_just_before_this_calls_unlink_is_not_this_removal(env, tmp_path, monkeypatch):
    """(Sol's third review) The record vanishes (someone else) just before this removal's unlink, and the sync
    succeeds: this call unlinked nothing, so nothing is lifted (GONE)."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    real_remove = watch.journal.remove

    def remove(launch_id, unlink=True):
        os.unlink(Path(env.journal.directory) / f"{launch_id}.json")      # (someone else, just before)
        return real_remove(launch_id, unlink=unlink)
    monkeypatch.setattr(watch.journal, "remove", remove)
    assert person(watch, r.launch_id, r.cwd)
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.GONE)
    assert fenced(groups, r.cwd) and watch.released == []


def _scripted_sync(monkeypatch, script: list):
    """shimjournal._sync_dir doing, call by call, what `script` says: "fail" (an I/O error), an Event (block until it
    is set, signalling `reached` first), or "ok"; real afterwards."""
    from agent_comms import shimjournal
    real, reached = shimjournal._sync_dir, threading.Event()

    def sync(path):
        step = script.pop(0) if script else "ok"
        if step == "fail":
            raise OSError(5, "Input/output error")
        if isinstance(step, threading.Event):
            reached.set()
            assert step.wait(WAIT * 2)
        return real(path)
    monkeypatch.setattr(shimjournal, "_sync_dir", sync)
    return reached


@pytest.mark.parametrize("path", ["unlink-and-sync", "sync-only-retry"])
def test_sol_r4_a_record_restored_during_a_blocked_sync_keeps_its_entry_and_fence(env, tmp_path, monkeypatch, path):
    """(Sol's fourth review) The removal's sync BLOCKS (on its first unlink-and-sync, or on the sync-only retry after a
    failed sync); an operator restores the record meanwhile. Once the sync returns, the worker finds the record back
    (REAPPEARED) and reports no removal: the entry and the fence both survive, and the launch is a person's."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    gate = threading.Event()
    reached = _scripted_sync(monkeypatch, [gate] if path == "unlink-and-sync" else ["fail", gate])
    assert person(watch, r.launch_id, r.cwd)
    try:
        assert step_until(watch, reached.is_set)
        assert env.ids() == [], "this removal unlinked it"
        env.journal.commit(r)                   # (the operator's restore, during the blocked sync)
    finally:
        gate.set()
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.REAPPEARED)
    for _ in range(5):
        watch.step()
        time.sleep(0.05)
    assert env.ids() == [r.launch_id] and fenced(groups, r.cwd) and watch.released == []
    assert watch.held()[0]["final"]


def test_sol_r3_unlinked_is_recorded_only_from_this_workers_own_unlink(env, tmp_path, monkeypatch):
    """(Sol's third review) The record vanishes (someone else) before this removal's unlink, and then the sync fails:
    this call unlinked nothing, so no sync-only retry is armed; the retry finds the record gone (GONE): nothing lifted."""
    from agent_comms import shimjournal
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    real_remove, real_sync, failed = watch.journal.remove, shimjournal._sync_dir, []

    def remove(launch_id, unlink=True):
        os.unlink(Path(env.journal.directory) / f"{launch_id}.json")      # (someone else, just before)
        return real_remove(launch_id, unlink=unlink)

    def sync(path):
        if not failed:
            failed.append(1)
            raise OSError(5, "Input/output error")
        return real_sync(path)
    monkeypatch.setattr(watch.journal, "remove", remove)
    monkeypatch.setattr(shimjournal, "_sync_dir", sync)
    assert person(watch, r.launch_id, r.cwd)
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.GONE)
    assert watch._unlinked == set() and fenced(groups, r.cwd) and watch.released == []


def _replace_between_authorization_and_removal(env, watch, r, monkeypatch, steps_until_authorized):
    """Hold the removal job at its own journal read; replace the record meanwhile (a same-user writer); let it go."""
    import dataclasses
    gate, reached, real = threading.Event(), threading.Event(), watch._remove

    def remove(rec, unlinked):
        reached.set()
        assert gate.wait(WAIT * 2)
        return real(rec, unlinked)
    monkeypatch.setattr(watch, "_remove", remove)
    try:
        assert step_until(watch, steps_until_authorized)
        assert step_until(watch, reached.is_set)
        os.unlink(Path(env.journal.directory) / f"{r.launch_id}.json")
        env.journal.commit(dataclasses.replace(r, shim_pid=4242))
    finally:
        gate.set()
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.REPLACED)
    assert [x.shim_pid for x in env.journal.load()] == [4242], "the replacement is not removed"


def test_sol_r2_1_a_record_replaced_after_a_persons_authorization_is_not_removed(env, tmp_path, monkeypatch):
    """(Sol's second review, finding 1) The person's request passes its check; before the removal job runs, the
    record is REPLACED. The removal checks the exact record at its own boundary: nothing removed, the fence kept, the
    launch a person's again."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    assert person(watch, r.launch_id, r.cwd)
    _replace_between_authorization_and_removal(env, watch, r, monkeypatch, lambda: r.launch_id in watch.removing)
    for _ in range(5):
        watch.step()
        time.sleep(0.05)
    assert fenced(groups, r.cwd) and watch.released == [] and watch.held()[0]["final"]


def test_sol_r2_1_a_record_replaced_after_its_proof_authorized_the_removal_is_not_removed(env, monkeypatch):
    """(Sol's second review, finding 1) The same for an automatic removal: the proof verified (removal authorized),
    then the record is replaced before the removal runs: nothing removed, the fence kept."""
    import dataclasses
    launch = env.launch(["/bin/sh", "-c", "exit 0"])
    assert shim_exit(launch.handle) == groupshim.EXIT_EMPTY
    [r] = env.journal.load()
    groups, watch = restart(env)
    _replace_between_authorization_and_removal(env, watch, r, monkeypatch,
                                               lambda: launch.launch_id in watch.removing)
    assert fenced(groups, env.cwd) and watch.released == [] and watch.held()[0]["final"]
    assert dataclasses.replace(r, shim_pid=4242) in env.journal.load()


def test_sol_r2_1_a_record_gone_before_a_removal_that_never_unlinked_it_lifts_nothing(env, tmp_path, monkeypatch):
    """(Sol's second review, finding 1) A missing record is a sync-only retry ONLY for the removal that unlinked it:
    here someone else removed it before this removal ran: nothing is lifted (GONE, a person's)."""
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    gate, real = threading.Event(), watch._remove
    monkeypatch.setattr(watch, "_remove", lambda rec, unlinked: (gate.wait(WAIT * 2), real(rec, unlinked))[1])
    assert person(watch, r.launch_id, r.cwd)
    try:
        assert step_until(watch, lambda: (r.launch_id, "act") in watch._jobs and r.launch_id in watch.removing)
        os.unlink(Path(env.journal.directory) / f"{r.launch_id}.json")
    finally:
        gate.set()
    assert step_until(watch, lambda: watch.held()[0]["reason"] == shimrestore.GONE)
    assert fenced(groups, r.cwd) and watch.released == []


class _NoThreads:
    """threading.Thread as shimrestore sees it, whose start() raises while `failing` is set (no thread can be made)."""

    failing = False

    def __init__(self, real):
        self.real = real

    def __call__(self, *a, **kw):
        t = self.real(*a, **kw)
        if self.failing:
            def start():
                raise RuntimeError("can't start new thread")
            t.start = start
        return t


def test_sol_r2_2_an_action_whose_thread_cannot_start_is_asked_again(env, tmp_path, monkeypatch):
    """(Sol's second review, finding 2) The person's removal cannot start its thread: the slot it reserved is freed
    (nothing waits on a completion that cannot come), the fence kept, and the next poll starts it: released."""
    import types
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"])
    fake = _NoThreads(shimrestore.threading.Thread)
    monkeypatch.setattr(shimrestore, "threading", types.SimpleNamespace(Thread=fake))
    fake.failing = True
    assert person(watch, r.launch_id, r.cwd)
    for _ in range(3):
        watch._next_poll = float("-inf")
        watch.step()
    assert watch._jobs == set() and not watch._take_busy and not watch._publish_busy and fenced(groups, r.cwd), \
        "nothing left reserved"
    fake.failing = False
    assert step_until(watch, lambda: r.launch_id in watch.released) and not fenced(groups, r.cwd)


def test_sol_r2_2_an_inbox_whose_thread_cannot_start_reads_the_persons_requests_later(env, tmp_path, monkeypatch):
    """(Sol's second review, finding 2) The inbox cannot start its thread: it is not left busy, so the person's request
    written meanwhile is read on a later poll and applied: released."""
    import types
    from agent_comms import node_release
    [r] = crafted(env, tmp_path, 1, verifiers=None)
    groups, watch = restart(env)
    assert step_until(watch, lambda: watch.held()[0]["final"] and not watch._take_busy and not watch._publish_busy)
    fake = _NoThreads(shimrestore.threading.Thread)
    monkeypatch.setattr(shimrestore, "threading", types.SimpleNamespace(Thread=fake))
    fake.failing = True
    node_release.ask(env.kit.tmp / "logs", r.launch_id, r.cwd, watch.token_of(r.launch_id))
    watch._published = None             # (a view to publish too: its thread cannot start either)
    for _ in range(3):
        watch._next_poll = float("-inf")
        watch.step()
    assert not watch._take_busy and not watch._publish_busy and fenced(groups, r.cwd), "the inbox is not left busy"
    fake.failing = False
    assert step_until(watch, lambda: r.launch_id in watch.released) and not fenced(groups, r.cwd)
    assert step_until(watch, lambda: node_release.held(env.kit.tmp / "logs") == []), "the view is published again"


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
    assert step_until(watch, lambda: len(calls) == 1 and (launch.launch_id, "act") not in watch._jobs)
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


@pytest.fixture(params=["low-fds", "high-fds"])
def fds(request):
    """As tests/test_supervised_facts.py's `fds`: "high-fds" holds about 1100 descriptors for the whole test, so every
    descriptor it opens is numbered above FD_SETSIZE (1024), as in a single-process run of the whole suite whose earlier
    tests left that many open. Nothing the test waits on may depend on a descriptor's number (`select.select` refuses
    one past FD_SETSIZE; `poll` does not). Skipped where the soft descriptor limit is too low to hold that many; every
    descriptor is opened inside the `try`, so one that fails to open leaks none of those already opened."""
    import resource
    held = []
    if request.param == "high-fds" and resource.getrlimit(resource.RLIMIT_NOFILE)[0] < 1200:
        pytest.skip("the soft RLIMIT_NOFILE is below 1200: descriptors past FD_SETSIZE cannot be held")
    try:
        if request.param == "high-fds":
            r, w = os.pipe()
            held += [r, w]
            while held[-1] < 1100:
                held.append(os.dup(w))
        yield request.param
    finally:
        for fd in held:
            os.close(fd)


@pytest.mark.parametrize("ignores_term,grace", [(False, 0.5), (True, 2.0)],
                         ids=["finished-after-the-node-died", "still-in-its-grace-at-the-start"])
def test_a_launching_process_killed_mid_launch_and_a_restore_over_the_same_directories(env, ignores_term, grace, fds):
    """A real PROCESS restart of the launching side: a process (this test's child) launches a supervised CLI through
    `shimlaunch.launch` and is SIGKILLed (through its own handle) while the CLI runs. That process is a bare script
    around `shimlaunch.launch`, NOT `Node` or `board node` (independent review, nit: no test drives the real `Node`
    with a real supervisor across a restart; tests/test_shim_held.py drives the real `Node` with records it writes).
    The supervisor sees its command pipe end, stops the group and leaves its proof (the CLI that ignores TERM, the shim
    tests' stand-in, is KILLed a grace later; the old process dies only once it is up). A restore in this process over
    the same directories holds the launch before anything else and releases it on that proof alone. Run with this
    process's descriptors numbered low and above FD_SETSIZE (`fds`): the wait for the child's first line is a `poll`
    (a `select.select` here failed a whole-suite run with "filedescriptor out of range in select()")."""
    import json
    import select
    import subprocess
    up = env.kit.path("old-up")
    argv = env.kit.argv(ignore_term=True, started=up, wait_abort=True) if ignores_term else ["/bin/sh", "-c", "sleep 60"]
    script = env.kit.tmp / "old_node.py"
    script.write_text(OLD_NODE.format(root=str(Path(__file__).resolve().parents[1])))
    spec = {"journal": str(env.journal.directory), "markers": str(env.kit.tmp / "old-markers"), "cwd": env.cwd,
            "argv": argv, "env": {"PATH": "/usr/bin:/bin"}, "grace": grace, "log": str(env.kit.tmp / "old.log"),
            "stderr": str(env.kit.tmp / "old-stderr.log"), "session": SESSION}
    old = subprocess.Popen([sys.executable, str(script), json.dumps(spec)], stdout=subprocess.PIPE,
                           cwd=str(env.kit.tmp))
    env.kit.procs.append(old)
    waiter = select.poll()
    waiter.register(old.stdout.fileno(), select.POLLIN)
    assert waiter.poll(int(WAIT * 1000)), "the old node launched"
    said = json.loads(old.stdout.readline())
    assert said["outcome"] == shimlaunch.STARTED and env.ids() == [said["launch"]]
    if ignores_term:
        assert wait_for(lambda: Path(up).exists(), WAIT), "the CLI is up, its TERM ignored"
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
    watch._done.put(("f" * 32, "act", "removed", None))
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
