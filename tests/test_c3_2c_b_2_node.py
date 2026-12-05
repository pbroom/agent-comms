"""Ownership C3-2c-b-2: the NODE side of the hub owning a supervised run's attempt (dark). DESIGN_NOTES "Ownership
C3-2c-b-2". A real node (its seam set), real supervisors, the stand-in CLI, against the attempt-aware fake hub of
tests/test_supervised_runs.py (`Hub`: its protocol is the contract the next PR's real hub must keep)."""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

import httpx
import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import node as node_mod, node_runs, run_outbox, shimchild, shimjournal, shimlaunch  # noqa: E402
from agent_comms import shimrestore  # noqa: E402
from agent_comms.dispatch import child_env, render_argv, spawn_process  # noqa: E402

import test_supervised_runs as T  # noqa: E402
from test_supervised_runs import STAND_IN, Resp, started, w, wait_for, worlds  # noqa: E402,F401

A = "a" * 32


def outbox_of(w):
    return w.node.outbox


def released_body(w, rid: str) -> dict:
    (body,) = [b for r, b in w.hub.reports if r == rid and b["state"] == "ended"]
    return body


# ---------------------------------------------------------------- (a) which assignments run supervised (ruling 1)


def test_c3_2c_b_2_an_ordinary_assignment_with_the_seam_set_is_mains_spawn_exactly(worlds):
    """(Ruling 1.1) The seam SET, an assignment the hub did not mark: main's spawn (its argv, environment, log path),
    main's legacy state and main's reports, byte for byte; no record, no outbox entry, no supervisor."""
    calls = []

    def spawner(argv, *, cwd, env, log_path):
        calls.append((argv, cwd, env, log_path))
        return spawn_process(argv, cwd=cwd, env=env, log_path=log_path)
    w = worlds(spawner=spawner)
    assert w.node.run_sup is not None
    prompt = "out one exit 3"
    w.hub.assign("r1", prompt, supervised=False)
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert calls == [(render_argv([sys.executable, STAND_IN, "{prompt}"], prompt=prompt, project=w.work, thread_id=1),
                      w.work, child_env("runner", w.config, runtime="runner"), w.log_dir / "r1.log")]
    pid = w.hub.reports[0][1]["pid"]
    assert isinstance(pid, int) and w.hub.reports[0] == ("r1", {"state": "running", "pid": pid})
    assert w.hub.reports[1:] == [("r1", {"state": "ended", "exit_code": 3,
                                         "checkout": node_mod.checkout_state(w.work)})]
    assert w.journal_ids() == [] and outbox_of(w).load() == ([], []) and w.node.sup_snapshot == ()


@pytest.mark.parametrize("mark", [{}, {"attempt": None}, {"attempt": "not-hex"}, {"attempt": A.upper()},
                                  {"attempt": A, "extra": 1}, "x", [A], True],
                         ids=["empty", "none", "not-hex", "uppercase", "extra-key", "text", "list", "true"])
def test_c3_2c_b_2_a_supervised_mark_without_one_valid_attempt_fails_closed(worlds, caplog, mark):
    """(Ruling 1.2) Marked supervised, its attempt missing or malformed: NEVER the ordinary spawn. Refused and said once,
    nothing started (no spawn, no supervisor, no record), no report, on every pass."""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    spawned = []
    w = worlds(spawner=lambda *a, **k: spawned.append(a))
    w.hub.assign("r1", "out x", supervised=False, supervised_mark=None)
    w.hub.runs["r1"].pop("supervised_mark")
    w.hub.runs["r1"]["supervised"] = mark
    for _ in range(3):
        w.node.tick()
    assert spawned == [] and w.journal_ids() == [] and w.hub.reports == [] and w.node.sup_snapshot == ()
    said = [r for r in caplog.records if "cannot run supervised" in r.getMessage()]
    assert len(said) == 1 and "r1" in said[0].getMessage()


def test_c3_2c_b_2_a_supervised_assignment_on_a_node_without_the_seam_fails_closed(worlds, caplog):
    """(Ruling 1.2) A node that cannot supervise (no seam: every production node) given a VALID supervised assignment:
    refused and said, nothing started, nothing sent (not even a failed start's report); never main's spawn (the hub
    would hold an attempt that ran unsupervised)."""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    spawned = []
    u = worlds(sup=False, name="plain", spawner=lambda *a, **k: spawned.append(a))
    u.log_dir.mkdir(parents=True, exist_ok=True)        # (its state root exists, as `take` makes it in production)
    u.hub.assign("r1", "out x", supervised=True)
    for _ in range(3):
        u.node.tick()
    assert spawned == [] and u.hub.tried == [] and u.node.running == {}
    said = [r.getMessage() for r in caplog.records if "r1" in r.getMessage()]
    # (Restated by Sol's review of fb13118, finding 2) such a node states no protocol on its fetch (no run state, no
    # `marked_runs` from its hub), so a mark on its listing comes from a hub that did not affirm the protocol: held on
    # that, first; the same outcome (nothing started, nothing sent, said once)
    assert len(said) == 1 and "did not affirm the run-attempt protocol: held, nothing started" in said[0], said
    # (Restated by the structure ruling, N) with the hub's word too, a node with no run supervision claims nothing from
    # the absence of state: held, nothing sent, nothing started
    u.node.hub_speaks = True
    for _ in range(2):
        u.node._start(u.hub.runs["r1"])
    assert spawned == [] and u.hub.tried == [] and u.node.running == {}


def test_c3_2c_b_2_a_supervised_assignment_failing_before_its_launch_is_a_no_go_release(w):
    """(Sol's review of 7dc7ffd, finding 1) `Node._start` itself fails before any launch (here: no runner on this
    machine for the agent): released with no GO, naming the attempt, with main's error text; no unscoped report."""
    a = w.hub.assign("r1", "out x", agent="nosuch", runtime="nosuch")
    w.node.tick()
    assert all(b.get("attempt") == a for _r, b in w.hub.tried), w.hub.tried
    body = released_body(w, "r1")
    assert body["go"] is False and body["exit_code"] is None and body["error"].startswith("LookupError: ")
    assert w.journal_ids() == [] and w.node.sup_snapshot == ()


def test_c3_2c_b_2_a_launch_that_raises_before_its_record_is_released_once_and_owns_nothing_after(w, monkeypatch):
    """(The independent review of 06af4bf, finding 1) The launch raises after its park and before its record, and its
    shim cannot be reaped then (`abandon_before_go` answers None): it is left parked. Its owner carries the
    assignment's attempt from `start` (no record ever named it), so it goes out ONCE as a durable release with no GO,
    and afterwards the run is owned no more (no note that nothing would ever take)."""
    def boom(la):
        raise RuntimeError("the launch raises after its park")
    w.at["started"] = boom
    real = shimchild.ShimChild.abandon_before_go

    def unreaped(self, *a, **kw):
        real(self, *a, **kw)
        return None
    monkeypatch.setattr(shimchild.ShimChild, "abandon_before_go", unreaped)
    a = w.hub.assign("r1", "out x")
    w.node.tick()
    w.at.clear()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.hub_attempt == a and sr.launch.record is None
    assert w.tick_until(lambda: w.hub.ended("r1"))
    body = released_body(w, "r1")
    assert body["attempt"] == a and body["go"] is False and body["disposition"] == "released"
    assert w.tick_until(lambda: not w.node._sup_owns("r1"))
    assert w.node.sup_unreported == {} and len(w.hub.ended("r1")) == 1


def test_c3_2c_b_2_a_marked_run_listed_running_with_no_local_owner_gets_no_unscoped_report(w):
    """(The independent review of 06af4bf, finding 2) A marked run the hub lists `running` while this node holds
    nothing of it (no attempt, no record, no outbox entry: its outbox unreadable, or its record removed by someone
    else): the node sends NOTHING; never main's unscoped "node restarted" for a supervised attempt."""
    w.hub.assign("r1", "out x")
    w.hub.runs["r1"]["state"] = "running"
    for _ in range(3):
        w.node.tick()
    assert w.hub.tried == [] and not w.node._sup_owns("r1")


def test_c3_2c_b_2_no_dispatched_launch_writes_a_version_3_record():
    """(Ruling 1.3) The one launch of a dispatched run (node_runs.start) always gives the hub's attempt: a version-4
    record. (Version 3 records still RESTORE: test_supervised_runs' same-text pin.)"""
    import ast
    tree = ast.parse((T.ROOT / "agent_comms" / "node_runs.py").read_text())
    launches = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "shimlaunch.launch"]
    assert len(launches) == 1 and {k.arg for k in launches[0].keywords} >= {"run", "hub_attempt"}


# ---------------------------------------------------------------- (b) the attempt through GO, stops and reports


def test_c3_2c_b_2_every_report_names_the_attempt_and_the_release_says_it_all(w):
    """(Item 2) The running report and the release name the hub's attempt; the release says released, the leader's
    exit code, that GO went, that its proof released it, and the checkout; the hub's acknowledgment of that exact
    attempt takes it out of the outbox."""
    sr = started(w, "r1", "out x exit 3")
    a = w.hub.attempts["r1"]
    assert sr.hub_attempt == a and sr.attempt != a
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.reports[0] == ("r1", {"state": "running", "pid": None, "attempt": a})
    assert released_body(w, "r1") == {"state": "ended", "attempt": a, "disposition": "released", "exit_code": 3,
                                      "go": True, "released_by": "proof",
                                      "checkout": node_mod.checkout_state(w.work)}
    assert w.tick_until(lambda: outbox_of(w).load() == ([], []))


def test_c3_2c_b_2_a_stop_before_the_final_go_read_starts_no_cli_and_is_released_with_no_go(w):
    """(B5) The hub stops the attempt before the GO boundary's read: GO stays closed (no CLI); the attempt is released
    on its never-started proof and reported released with no GO, "stopped before start"."""
    def stop(la):
        w.at.clear()
        w.hub.runs["r1"]["stop"] = "terminate"
    w.at["go"] = stop
    w.hub.assign("r1", "out ran")
    w.node.tick()
    assert w.log("r1") == b""
    assert w.tick_until(lambda: w.hub.ended("r1"))
    body = released_body(w, "r1")
    assert body["go"] is False and body["error"] == node_runs.STOPPED_BEFORE_GO and body["exit_code"] is None
    assert body["attempt"] == w.hub.attempts["r1"]


def test_c3_2c_b_2_a_stop_after_the_final_go_read_is_seen_at_the_running_answer(w, monkeypatch):
    """(B5) The stop is committed right AFTER the GO boundary's read (the read and GO cannot be one atomic step across
    the wire): GO goes, and the `running` report's answer carries the stop, which is asked of the owner at once: the
    CLI is stopped by command, released with GO, reported once."""
    real = w.node._call

    def call(method, path, **kw):
        got = real(method, path, **kw)
        if path == "/api/nodes/assignments" and w.seen and "stop" not in w.hub.runs.get("r1", {"stop": 1}):
            w.hub.runs["r1"]["stop"] = "terminate"      # (committed between the read and GO)
        return got
    monkeypatch.setattr(w.node, "_call", call)
    w.hub.assign("r1", f"hold {w.tmp / 'never'}")
    w.node.tick()
    sr = w.node.running["r1"].sup
    assert sr.wanted() == "term", "asked at the running report's answer, before any later pass"
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert released_body(w, "r1")["go"] is True and len(w.hub.ended("r1")) == 1


def test_c3_2c_b_2_the_go_read_requires_this_very_attempt(w):
    """(B5) At the GO boundary the hub lists the run under ANOTHER attempt: that is the hub's word that this attempt is
    not its own: withdrawn, no CLI, released with no GO, nothing started for it."""
    def other(la):
        w.at.clear()
        w.hub.runs["r1"]["supervised"] = {"attempt": "b" * 32}
    w.at["go"] = other
    w.hub.assign("r1", "out ran")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.launch.outcome == shimlaunch.WITHDRAWN and not sr.retry and w.log("r1") == b""


def test_c3_2c_b_2_a_malformed_mark_at_go_is_no_word_and_the_run_starts_again(w):
    """(B5) At the GO boundary the run's mark is not one well-formed attempt: no word from the hub (as a failed read):
    GO closed, the attempt released unreported, and the run starts again on a well-formed listing and completes."""
    a = w.hub.assign("r1", "out ran")

    def garbled(la):
        w.at.clear()
        w.hub.runs["r1"]["supervised"] = "garbled"
    w.at["go"] = garbled
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.retry and w.log("r1") == b""
    w.hub.runs["r1"]["supervised"] = {"attempt": a}
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert released_body(w, "r1")["go"] is True


def test_c3_2c_b_2_a_stop_listed_before_any_start_is_a_no_go_release_naming_the_attempt(w):
    """(B2) A supervised assignment listed stopped, never started here (nothing committed): released with no GO,
    "stopped before start", naming its attempt; nothing is launched."""
    a = w.hub.assign("r1", "out x", stop="terminate")
    w.node.tick()
    assert released_body(w, "r1") == {"state": "ended", "attempt": a, "disposition": "released", "exit_code": None,
                                      "go": False, "released_by": None, "error": "stopped before start"}
    assert w.journal_ids() == [] and w.node.sup_snapshot == ()


@pytest.mark.parametrize("held", ["before-sendable", "after-sendable"])
def test_c3_2c_b_2_the_loop_never_writes_or_sends_an_attempt_its_owner_still_holds(w, monkeypatch, held):
    """(Ruling 8) The proof worker is held just before (or just after) making the disposition sendable, its record
    already removed: while it holds the attempt, the node's loop neither resumes it (`only` leaves it out) nor sends
    it; once the worker is done, it is sent once."""
    gate = threading.Event()
    box = outbox_of(w)
    real = box._sendable

    def held_sendable(hub_attempt):
        if held == "before-sendable":
            gate.wait(30)
            return real(hub_attempt)
        got = real(hub_attempt)
        gate.wait(30)
        return got
    monkeypatch.setattr(box, "_sendable", held_sendable)
    sr = started(w, "r1", "out x")
    try:
        assert wait_for(lambda: w.journal_ids() == [] and sr.job is not None)
        for _ in range(5):
            w.node.tick()
            time.sleep(0.02)
        assert w.hub.ended("r1") == []
        assert [d.phase for d in box.load()[0]] == [
            run_outbox.PREPARED if held == "before-sendable" else run_outbox.SENDABLE]
    finally:
        gate.set()
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert len(w.hub.ended("r1")) == 1


def test_c3_2c_b_2_an_answer_that_does_not_acknowledge_the_exact_attempt_takes_nothing(w, monkeypatch):
    """(B9) The hub's answer to the release does not name the attempt's committed release (an older shape): the
    disposition is kept and sent again, the same body, until an answer acknowledges it."""
    real = w.hub.request
    bare = [1]

    def request(method, path, json=None, **kw):
        got = real(method, path, json=json, **kw)
        if path.startswith("/api/nodes/runs/") and json.get("state") == "ended" and bare:
            bare.clear()
            return Resp({"state": "ended"})
        return got
    monkeypatch.setattr(w.hub, "request", request)
    started(w, "r1", "out x")
    assert w.tick_until(lambda: len(w.hub.ended("r1")) == 2 and outbox_of(w).load() == ([], []))
    bodies = [b for r, b in w.hub.reports if r == "r1" and b["state"] == "ended"]
    assert bodies[0] == bodies[1]


def test_c3_2c_b_2_a_stop_naming_another_attempt_is_ignored(w):
    """(B6, B10's node side) The listing shows a stop for the run but under ANOTHER attempt: the node owns no such
    attempt and does nothing; the stop of its own attempt stops it."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    mine = w.hub.attempts["r1"]
    w.hub.runs["r1"] |= {"stop": "kill", "supervised": {"attempt": "b" * 32}}
    for _ in range(5):
        w.node.tick()
    assert sr.wanted() is None and sr.state == node_runs.RUNNING
    w.hub.runs["r1"]["supervised"] = {"attempt": mine}
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert sr.wanted() == "kill"


def test_c3_2c_b_2_a_release_the_hub_refuses_for_good_stays_visible_and_is_never_sent_again(w):
    """(B9) The hub refuses the release (another attempt is its own now: 409): kept, REFUSED, visible in the outbox,
    sent once, never again. (Restated by the ruling on the independent review of 06af4bf, finding 5: a refused entry
    no longer owns its run.)"""
    started(w, "r1", "out x")
    w.hub.attempts["r1"] = "b" * 32
    assert w.tick_until(lambda: any(d.phase == run_outbox.REFUSED for d in outbox_of(w).load()[0]))
    sent = len(w.hub.tried)
    for _ in range(5):
        w.node.tick()
    assert len(w.hub.tried) == sent and not w.node._sup_owns("r1")


# ---------------------------------------------------------------- (c) prepare, durable removal, sendable


def test_c3_2c_b_2_a_live_release_prepares_before_the_removal_and_sends_only_after_it(w, monkeypatch):
    """(B8) At the record's removal the disposition is already PREPARED (durable) and nothing is sent; it becomes
    sendable only after the removal; only then is it reported."""
    seen = []
    real = shimlaunch.remove_record

    def remove(*a, **kw):
        seen.append(([d.phase for d in outbox_of(w).load()[0]], len(w.hub.ended("r1"))))
        got = real(*a, **kw)
        seen.append(([d.phase for d in outbox_of(w).load()[0]], len(w.hub.ended("r1"))))
        return got
    monkeypatch.setattr(node_runs.shimlaunch, "remove_record", remove)
    started(w, "r1", "out x")
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert seen == [([run_outbox.PREPARED], 0), ([run_outbox.PREPARED], 0)]


def test_c3_2c_b_2_a_removal_that_is_kept_is_never_an_acknowledgment(w, monkeypatch):
    """(Ruling 8) The record's removal answers KEPT (no evidence yet, or it failed): never RECORD_REMOVED; the
    disposition stays PREPARED, nothing is sent, the fence holds; the next try that removes it sends it once."""
    real = shimlaunch.remove_record
    kept: list = []

    def remove(*a, **kw):
        if not kept:
            kept.append(1)
            return shimlaunch.KEPT
        return real(*a, **kw)
    monkeypatch.setattr(node_runs.shimlaunch, "remove_record", remove)
    sr = started(w, "r1", "out x")
    assert wait_for(lambda: kept and sr.retry_at > float("-inf"))
    assert [d.phase for d in outbox_of(w).load()[0]] == [run_outbox.PREPARED] and w.hub.ended("r1") == []
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert len(w.hub.ended("r1")) == 1


def test_c3_2c_b_2_a_parked_release_goes_through_the_outbox_too(w):
    """(B8) A launch withdrawn at the GO boundary (the hub's word): released on its never-started proof through
    `release_if_abandoned`, its RELEASED mapped to the acknowledgment, reported once with no GO."""
    T.withdraw_once(w, "r1")
    a = w.hub.assign("r1", "out ran")
    w.node.tick()
    assert "r1" in w.node.sup_parked
    w.hub.runs["r1"] = {"run_id": "r1", "state": "assigned", "supervised": {"attempt": a}, "stop": "terminate"}
    assert w.tick_until(lambda: w.hub.ended("r1"))
    body = released_body(w, "r1")
    assert body["attempt"] == a and body["go"] is False and body["released_by"] == "proof"


def _restored_world(worlds, tmp_path):
    """A node with a restored version-4 run record (its supervisor left running, the node 'crashed')."""
    w = worlds()
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    w.node.run_owner.end(5)
    w2 = worlds(name="node")
    w2.hub.runs, w2.hub.attempts = w.hub.runs, w.hub.attempts
    return w, w2, sr


def test_c3_2c_b_2_a_restored_attempt_says_stopping_then_is_released_through_the_outbox(worlds, tmp_path):
    """(Item 5) A restored run's record (version 4) holds its checkout; the hub is told the attempt is STOPPING with
    why (watched for its proof), once; on its proof the disposition is prepared, the record removed, then released to
    the hub through the outbox with no exit code (B9: unknown after a restart); nothing retries meanwhile."""
    w, w2, sr = _restored_world(worlds, tmp_path)
    a = w.hub.attempts["r1"]
    for _ in range(3):
        w2.node.tick()
    held = [b for r, b in w2.hub.reports if r == "r1" and b.get("disposition") == "stopping"]
    assert len(held) == 1 and held[0]["attempt"] == a and held[0]["state"] == "running" and held[0]["reason"]
    assert w2.node.running == {} and w2.hub.ended("r1") == []
    sr.launch.handle.close_commands()       # (its supervisor let go: it stops its group and proves it)
    assert w2.tick_until(lambda: w2.hub.ended("r1"))
    body = released_body(w2, "r1")
    assert body["attempt"] == a and body["exit_code"] is None and body["released_by"] == "proof"


def test_c3_2c_b_2_a_version_4_record_restored_by_a_node_without_the_seam_is_kept_and_held(worlds, tmp_path):
    """(Sol's review of 7dc7ffd, finding 2) A version-4 run record is never removed without an outbox to record its
    release (it is the only durable link to the hub's attempt). (Restated by C3-2c-c part 2) A node whose
    `[dispatch.runs] supervisor` is OFF now and that restores such a record builds its run supervision all the same
    (it owns run state): the attempt it admitted earlier is finished under supervision, its release prepared, the
    record removed, then sent, and the node admits nothing new. tests/test_c3_2c_c_2.py pins the rest."""
    w = worlds()
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    a = w.hub.attempts["r1"]
    w.node.run_owner.end(5)
    u = worlds(sup=False, name="node")
    u.hub.runs, u.hub.attempts = w.hub.runs, w.hub.attempts
    assert u.node.run_admit is False and u.node.run_sup is not None and u.node.outbox is not None
    sr.launch.handle.close_commands()
    assert u.tick_until(lambda: u.hub.ended("r1"))
    assert shimjournal.journal_for(u.node.state.root).load() == [] and not u.node.groups.blocked(u.work)
    body = [b for r, b in u.hub.reports if r == "r1" and b["state"] == "ended"][0]
    assert body["attempt"] == a and body["released_by"] == "proof" and body["exit_code"] is None   # (B9: restored)


def test_c3_2c_b_2_a_version_4_record_is_never_removed_where_its_release_cannot_be_recorded(tmp_path):
    """(Sol's review of 7dc7ffd, finding 2; restored after C3-2c-c part 2's a8b94e6 restated the pin above, whose node
    now has an outbox) A restore watch with NO outbox (a node whose state root it does not own builds no run
    supervision, so no outbox: 874c511, finding 4): a proved version-4 record is NOT removed, it is the only durable
    link to the hub's attempt; it stays, void, a person's (`NO_OUTBOX`)."""
    from agent_comms.node_groups import Groups
    j = shimjournal.Journal(tmp_path / "shim-journal")
    rec = shimjournal.Record(launch_id="d" * 32, checkout_key=(1, 2), cwd=str(tmp_path / "checkout"),
                             boot="b" * 8 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 12,
                             marker=str(tmp_path / "m"), shim_pid=None, shim_start=None, session=None, run="r1",
                             hub_attempt=A, version=shimjournal.HUB_RECORD_VERSION)
    j.commit(rec)
    watch = shimrestore.Restored(Groups(), j, [rec], None, time.monotonic, 1.0)
    assert watch.outbox is None
    assert watch._remove(rec, False) == (shimrestore._VOID, shimrestore.NO_OUTBOX)
    assert [r.launch_id for r in j.load()] == [rec.launch_id], "kept"


def test_c3_2c_b_2_a_restored_record_whose_cwd_no_entry_can_hold_is_still_released(tmp_path):
    """(The PR bot's finding on 06af4bf) A restored version-4 record whose checkout path is past the outbox's bound:
    its disposition names no checkout and is prepared, the record removed, then sendable; never held for good because
    its outcome could not be written."""
    from agent_comms.node_groups import Groups
    j = shimjournal.Journal(tmp_path / "shim-journal")
    rec = shimjournal.Record(launch_id="c" * 32, checkout_key=(1, 2), cwd="/" + "a" * (run_outbox.PATH_LIMIT + 10),
                             boot="b" * 8 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 12,
                             marker=str(tmp_path / "m"), shim_pid=None, shim_start=None, session=None, run="r1",
                             hub_attempt=A, version=shimjournal.HUB_RECORD_VERSION)
    j.commit(rec)
    watch = shimrestore.Restored(Groups(), j, [rec], None, time.monotonic, 1.0)
    watch.outbox = run_outbox.Outbox(tmp_path / "run-outbox")
    assert watch._remove(rec, False)[0] == shimrestore._REMOVED
    (d,) = watch.outbox.load()[0]
    assert d.phase == run_outbox.SENDABLE and d.cwd is None and j.load() == []


def test_c3_2c_b_2_a_restored_attempt_handed_to_a_person_is_reported_held_once_after_stopping_once(worlds, tmp_path):
    """(The independent review of 06af4bf, finding 3) Watched for its proof: STOPPING, once; its watch then ends
    without a proof (handed to a person): HELD, once; nothing more while nothing changes."""
    w, w2, sr = _restored_world(worlds, tmp_path)
    for _ in range(3):
        w2.node.tick()
    w2.node.restored.deadline = w2.node.clock() - 1     # (its watch is over: a person's)

    def said():
        return [b["disposition"] for r, b in w2.hub.reports if r == "r1" and b.get("disposition")]
    assert w2.tick_until(lambda: said() == ["stopping", "held"])
    for _ in range(3):
        w2.node.tick()
    assert said() == ["stopping", "held"]
    held = [b for r, b in w2.hub.reports if r == "r1" and b.get("disposition") == "held"][0]
    assert held["attempt"] == w.hub.attempts["r1"] and held["reason"]
    sr.launch.handle.close_commands()


def test_c3_2c_b_2_a_parked_attempt_that_got_go_is_released_saying_so(w, monkeypatch):
    """(The independent review of 06af4bf, finding 4) GO went and the acceptance was refused: parked, released on its
    proof, and its release says it DID get GO (its CLI ran); never "no GO"."""
    monkeypatch.setattr(shimlaunch.Launch, "accept", lambda self, groups, pause=None: False)
    w.hub.assign("r1", f"hold {w.tmp / 'never'}")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.launch.outcome == shimlaunch.STARTED and not sr.attached
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert released_body(w, "r1")["go"] is True


def test_c3_2c_b_2_a_refused_release_does_not_own_its_run_before_or_after_a_restart(worlds, caplog):
    """(The independent review of 06af4bf, finding 5; RULED) The hub refuses a release for good: the entry is kept as
    evidence and never sent again, but it does NOT own its run: a new attempt of the same run is taken up here (its
    own launch made, its own release reported), and again on the FIRST pass after a restart, where the refused entry
    is said once (run, attempt, status). (That launch meets the earlier attempt's run log, created exclusively at
    main's path, and is released with no GO: a reassignment of the SAME run id, which the hub's contract avoids, is a
    stated limit; what is pinned is that ownership no longer refuses it.)"""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    w = worlds()
    started(w, "r1", "out x")
    old = w.hub.attempts["r1"]
    w.hub.attempts["r1"] = "b" * 32         # (the hub answers 409: not this attempt)
    assert w.tick_until(lambda: [d.phase for d in outbox_of(w).load()[0]] == [run_outbox.REFUSED])
    sent_old = [b for _r, b in w.hub.tried if b.get("attempt") == old and b["state"] == "ended"]
    assert len(sent_old) == 1
    second = w.hub.assign("r1", "out again")    # (a new attempt of the same run)
    w.node.tick()
    assert [b for _r, b in w.hub.reports if b.get("attempt") == second], "taken up on the next pass"
    w.node.run_owner.end(5)
    w2 = worlds(name="node")
    said = [r.getMessage() for r in caplog.records if "refused the release" in r.getMessage()]
    assert len(said) == 2 and all(old in m and "409" in m for m in said), said
    w2.hub = w.hub
    w2.node.client = w.hub
    third = w2.hub.assign("r1", "out third")
    w2.node.tick()      # (the FIRST pass after the start: not owned from the start's own reconciliation)
    assert [b for _r, b in w.hub.reports if b.get("attempt") == third], "taken up on the first pass"
    assert [d.phase for d in outbox_of(w2).load()[0] if d.hub_attempt == old] == [run_outbox.REFUSED]
    assert [b for _r, b in w.hub.tried if b.get("attempt") == old and b["state"] == "ended"] == sent_old


@pytest.mark.parametrize("stop", [None, "terminate"], ids=["listed-assigned", "listed-stopped"])
def test_c3_2c_b_2_an_attempt_released_here_is_never_started_or_no_go_reported_again(worlds, stop):
    """(Sol's check of 17814fa) Its release refused for good, the hub still lists that SAME attempt assigned (or
    assigned and stopped): the refused entry fences that exact attempt: never launched again, never a no-GO release
    for it, here or after a restart (while a NEW attempt of the run would start: the refused-release pin)."""
    w = worlds()
    started(w, "r1", "out x")
    old = w.hub.attempts["r1"]
    w.hub.attempts["r1"] = "b" * 32         # (refused: 409)
    assert w.tick_until(lambda: [d.phase for d in outbox_of(w).load()[0]] == [run_outbox.REFUSED])
    w.hub.attempts["r1"] = old              # (the hub lists the SAME attempt again)
    w.hub.runs["r1"] = {"run_id": "r1", "state": "assigned", "agent": "runner", "runtime": "runner",
                        "project": T.PROJECT, "prompt": "out again", "thread_id": 1, "timeout_seconds": 60,
                        "kill_grace_seconds": 1, "supervised": {"attempt": old}} | ({"stop": stop} if stop else {})
    before = list(w.hub.tried)
    for _ in range(3):
        w.node.tick()
    w.node.run_owner.end(5)
    w2 = worlds(name="node")
    w2.hub = w.hub
    w2.node.client = w.hub
    for _ in range(3):
        w2.node.tick()
    assert w.hub.tried == before, "nothing started or reported for that attempt"
    assert w.journal_ids() == [] and w2.node.sup_snapshot == () and w2.node.running == {}


def _one_record(tmp_path):
    from agent_comms.node_groups import Groups
    j = shimjournal.Journal(tmp_path / "shim-journal")
    rec = shimjournal.Record(launch_id="c" * 32, checkout_key=(1, 2), cwd=str(tmp_path),
                             boot="b" * 8 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 12,
                             marker=str(tmp_path / "m"), shim_pid=None, shim_start=None, session=None, run="r1",
                             hub_attempt=A, version=shimjournal.HUB_RECORD_VERSION)
    j.commit(rec)
    watch = shimrestore.Restored(Groups(), j, [rec], None, time.monotonic, 1.0)
    watch.outbox = run_outbox.Outbox(tmp_path / "run-outbox")
    return j, rec, watch


def test_c3_2c_b_2_a_restored_record_gone_by_another_hand_is_never_turned_into_a_release(tmp_path, monkeypatch):
    """(Sol's check of 17814fa) The restore worker's refusal is kept: a record gone BEFORE its read gets no disposition
    at all; one gone BETWEEN its read and its unlink (another hand) has its prepared disposition VOIDED. Neither is
    ever made sendable, a later `resume` included."""
    j, rec, watch = _one_record(tmp_path)
    os.unlink(os.path.join(j.directory, f"{rec.launch_id}.json"))      # (another hand, before the read)
    assert watch._remove(rec, False) == (shimrestore._VOID, shimrestore.GONE)
    assert watch.outbox.load() == ([], []) and watch.outbox.resume(j)[0] == []
    j2, rec2, watch2 = _one_record(tmp_path / "two")
    real = j2.remove

    def raced(lid, unlink=True):
        os.unlink(os.path.join(j2.directory, f"{lid}.json"))       # (another hand, between the read and the unlink)
        return real(lid, unlink)
    monkeypatch.setattr(j2, "remove", raced)
    assert watch2._remove(rec2, False) == (shimrestore._VOID, shimrestore.GONE)
    monkeypatch.setattr(j2, "remove", real)
    (d,), _ = watch2.outbox.resume(j2)
    assert d.phase == run_outbox.VOIDED


def test_c3_2c_b_2_a_valid_release_after_a_reappeared_record_is_sent_not_left_voided(tmp_path, monkeypatch):
    """(Sol's check of 164459f) A removal refused as REAPPEARED (the record back after the unlink) voids its
    disposition; the exact record, restored again and proved later, is removed by a worker that has just read it: that
    fresh authorization re-arms the disposition, so the release is made SENDABLE, never left VOIDED while the record is
    gone and the checkout free."""
    from agent_comms.node_groups import Groups
    j, rec, watch = _one_record(tmp_path)
    real = j.remove

    def back(lid, unlink=True):
        did = real(lid, unlink)
        j.commit(rec)           # (an operator's repair put the exact record back)
        return did
    monkeypatch.setattr(j, "remove", back)
    assert watch._remove(rec, False) == (shimrestore._VOID, shimrestore.REAPPEARED)
    assert [d.phase for d in watch.outbox.load()[0]] == [run_outbox.VOIDED]
    monkeypatch.setattr(j, "remove", real)
    later = shimrestore.Restored(Groups(), j, [rec], None, time.monotonic, 1.0)     # (restored again, then proved)
    later.outbox = watch.outbox
    assert later._remove(rec, False) == (shimrestore._REMOVED, None)
    (d,) = watch.outbox.load()[0]
    assert d.phase == run_outbox.SENDABLE and j.load() == []


def test_c3_2c_b_2_a_record_replaced_while_its_disposition_is_written_is_never_unlinked(tmp_path, monkeypatch):
    """(Sol's check of 164459f) The record is replaced while the worker writes its disposition (between its identity
    check and its unlink): the record is read again after that write, the replacement is REFUSED and never unlinked,
    and the disposition is VOIDED."""
    j, rec, watch = _one_record(tmp_path)
    other = shimjournal.Record(**(rec.__dict__ | {"shim_pid": 4242}))
    real = watch.outbox.prepare

    def replaced(d, rearm=False):
        got = real(d, rearm=rearm)
        j.remove(rec.launch_id)
        j.commit(other)         # (a replacement, during the write)
        return got
    monkeypatch.setattr(watch.outbox, "prepare", replaced)
    assert watch._remove(rec, False) == (shimrestore._VOID, shimrestore.REPLACED)
    assert j.get(rec.launch_id) == other, "the replacement is not unlinked"
    assert [d.phase for d in watch.outbox.load()[0]] == [run_outbox.VOIDED]


def test_c3_2c_b_2_a_restored_records_own_unlink_whose_sync_failed_is_still_released(tmp_path, monkeypatch):
    """(Sol's check of 17814fa, apart from the refusals) The worker's OWN unlink succeeded and the directory's sync
    failed: its disposition stays prepared, and is made sendable once a sync works (here by `resume`), never voided."""
    j, rec, watch = _one_record(tmp_path)
    real = shimjournal._sync_dir
    monkeypatch.setattr(shimjournal, "_sync_dir", lambda p: (_ for _ in ()).throw(OSError(5, "sync")))
    assert watch._remove(rec, False) == (shimrestore._UNLINKED, None)
    assert [d.phase for d in watch.outbox.load()[0]] == [run_outbox.PREPARED]
    monkeypatch.setattr(shimjournal, "_sync_dir", real)
    (d,), _ = watch.outbox.resume(j)
    assert d.phase == run_outbox.SENDABLE


def test_c3_2c_b_2_an_operator_release_of_a_restored_attempt_is_the_same_disposition_by_a_person(tmp_path):
    """(B12) `board node-release`'s path (an authorized person's removal of a restored record): the same disposition,
    prepared before the removal and sendable after, said released by a PERSON; a removal voided (the record replaced)
    writes no disposition at all (Sol's check of 17814fa: prepared only right before the worker's own unlink)."""
    from agent_comms.node_groups import Groups
    j = shimjournal.Journal(tmp_path / "shim-journal")
    rec = shimjournal.Record(launch_id="c" * 32, checkout_key=(1, 2), cwd=str(tmp_path), boot="b" * 8 + "-" + "1" * 4
                             + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 12, marker=str(tmp_path / "m"),
                             shim_pid=None, shim_start=None, session=None, run="r1", hub_attempt=A,
                             version=shimjournal.HUB_RECORD_VERSION)
    j.commit(rec)
    watch = shimrestore.Restored(Groups(), j, [rec], None, time.monotonic, 1.0)
    watch.outbox = run_outbox.Outbox(tmp_path / "run-outbox")
    watch._person_ok.add(rec.launch_id)
    seen = []
    real = j.remove

    def remove(lid, unlink=True):
        seen.append([d.phase for d in watch.outbox.load()[0]])
        return real(lid, unlink)
    j.remove = remove
    assert watch._remove(rec, False)[0] == shimrestore._REMOVED
    (d,) = watch.outbox.load()[0]
    assert seen[0] == [run_outbox.PREPARED] and d.phase == run_outbox.SENDABLE and d.by == run_outbox.BY_PERSON
    rec2 = shimjournal.Record(**(rec.__dict__ | {"launch_id": "d" * 32, "hub_attempt": "e" * 32}))
    j.commit(rec2)
    other = shimjournal.Record(**(rec2.__dict__ | {"shim_pid": 4242}))     # (what was restored differs: replaced)
    assert watch._remove(other, False)[0] == shimrestore._VOID
    assert "e" * 32 not in {x.hub_attempt for x in watch.outbox.load()[0]}


# ---------------------------------------------------------------- (d) restart reconciliation, resume, replay


def test_c3_2c_b_2_a_node_dead_between_the_removal_and_its_report_delivers_the_release_after_restart(worlds, monkeypatch):
    """(Item 4, A7) The record is removed and the disposition sendable, but the node dies before reporting it (the hub
    is down): a new node process reconciles the outbox at its start, sends it, and the hub takes it ONCE."""
    w = worlds()
    w.hub.down = True
    sr = started(w, "r1", "out x exit 5")
    assert wait_for(lambda: sr.state == node_runs.RELEASED)
    assert [d.phase for d in outbox_of(w).load()[0]] == [run_outbox.SENDABLE] and w.journal_ids() == []
    w.node.run_owner.end(5)
    left = os.path.join(outbox_of(w).directory, f"{'f' * 32}.json.{'0' * 16}.tmp")
    with open(left, "w") as f:
        f.write("a write the dead process left")
    w2 = worlds(name="node")
    assert not os.path.exists(left), "reconciled at the start, before any worker: its temporaries swept"
    w2.hub.runs, w2.hub.attempts = w.hub.runs, w.hub.attempts
    assert w2.tick_until(lambda: w2.hub.ended("r1"))
    assert w2.tick_until(lambda: outbox_of(w2).load() == ([], []))
    body = released_body(w2, "r1")
    assert body["exit_code"] == 5 and body["attempt"] == w.hub.attempts["r1"]


def test_c3_2c_b_2_a_live_release_takes_its_exit_code_from_the_verified_marker_when_the_event_was_dropped(w, monkeypatch):
    """(Sol's review of 7dc7ffd, finding 3) The LEADER_EXIT event is dropped: the release still carries the leader's
    exit code, from the verified marker, in the disposition made durable before the record's removal."""
    real = shimchild.ShimChild._take

    def take(self, final=False):
        self._evt_buf = b"\n".join(x for x in self._evt_buf.split(b"\n") if not x.startswith(b"LEADER_EXIT"))
        return real(self, final)
    monkeypatch.setattr(shimchild.ShimChild, "_take", take)
    sr = started(w, "r1", "out x exit 7")
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert not any(e[0] == "LEADER_EXIT" for e in sr.launch.handle.events)
    assert released_body(w, "r1")["exit_code"] == 7


def test_c3_2c_b_2_a_replay_after_a_restart_sends_the_same_body_the_shutdown_sealed(worlds):
    """(Sol's review of 7dc7ffd, finding 5) The node shuts down while the hub cannot take reports: the release's last
    fields (its "node shut down" error, its checkout as inspected) are made durable before the first send; the hub
    then commits a send whose answer is lost; a new node process replays the SAME body, and it is taken."""
    w = worlds()
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    w.hub.down = True
    from agent_comms.node import shut_down
    shut_down(w.node)
    (d,) = outbox_of(w).load()[0]
    assert d.sealed and d.error == "node shut down" and d.checkout == node_mod.checkout_state(w.work)
    w.hub.down, w.hub.lose_ack = False, 1
    w2 = worlds(name="node")
    w2.hub = w.hub
    w2.node.client = w.hub
    w2.node.tick()
    w3 = worlds(name="node")
    w3.hub = w.hub
    w3.node.client = w.hub
    assert w3.tick_until(lambda: outbox_of(w3).load() == ([], []))
    bodies = [b for r, b in w.hub.reports if r == "r1" and b["state"] == "ended"]
    assert len(bodies) == 2 and bodies[0] == bodies[1] and bodies[0]["error"] == "node shut down"
    assert bodies[0]["attempt"] == w.hub.attempts["r1"] and sr.state == node_runs.RELEASED


def test_c3_2c_b_2_nothing_is_sent_until_the_seal_is_durable(w, monkeypatch):
    """(Sol's review of 5c52fcf) The seal's rename returns and the outbox directory's sync fails, on this pass and the
    next ones: the entry reads sealed, but no release is POSTed until a sync succeeds (a crash could roll it back to
    its unsealed form); then it is sent once."""
    go = w.tmp / "go"
    sr = started(w, "r1", f"hold {go}")
    go.write_text("")
    box = outbox_of(w)
    assert wait_for(lambda: sr.state == node_runs.RELEASED)     # (its owner done: the loop's to send)
    assert [d.phase for d in box.load()[0]] == [run_outbox.SENDABLE]
    failing = [True]
    real = run_outbox._sync_dir

    def sync(path):
        if failing and os.path.abspath(path) == box.directory:
            raise OSError(5, "sync")
        return real(path)
    monkeypatch.setattr(run_outbox, "_sync_dir", sync)
    for _ in range(4):
        w.node.tick()
    assert [b for _r, b in w.hub.tried if b["state"] == "ended"] == [], "nothing sent before the seal is durable"
    (d,) = box.load()[0]
    assert d.sealed, "renamed: it reads sealed"
    failing.clear()
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert len(w.hub.ended("r1")) == 1


def test_c3_2c_b_2_an_acknowledgment_lost_after_the_commit_is_replayed_the_same_and_taken_once(w):
    """(B9) The hub commits the release and its answer is lost: the disposition stays SENDABLE and is sent again, the
    same body; the hub answers the committed record unchanged; then it is taken. One release at the hub."""
    started(w, "r1", "out x exit 4")
    w.hub.lose_ack = 1          # (the release's answer: the running report's is already in)
    assert w.tick_until(lambda: len(w.hub.ended("r1")) == 2 and outbox_of(w).load() == ([], []))
    bodies = [b for r, b in w.hub.reports if r == "r1" and b["state"] == "ended"]
    assert len(bodies) == 2 and bodies[0] == bodies[1] and w.hub.done["r1"]["disposition"]["exit_code"] == 4


def test_c3_2c_b_2_a_failed_start_up_sync_is_resumed_on_a_later_pass_without_a_restart(worlds, monkeypatch):
    """(Ruling 8) At the node's start the outbox holds a PREPARED disposition whose record is gone, and the journal
    directory's sync fails: it stays prepared; a later pass (`resume(only=...)`) completes it, sends it, takes it."""
    w = worlds()
    box = run_outbox.outbox_for(os.path.dirname(w.node.run_sup.journal.directory))
    w.hub.assign("r1", "out x")
    a = w.hub.attempts["r1"]
    w.hub.runs["r1"]["state"] = "running"
    box.prepare(run_outbox.Disposition(run_id="r1", hub_attempt=a, launch_id="c" * 32, exit_code=0, go=True))
    real = shimjournal._sync_dir
    monkeypatch.setattr(shimjournal, "_sync_dir", lambda p: (_ for _ in ()).throw(OSError(5, "sync")))
    w.node.run_owner.end(1)
    w2 = worlds(name="node")
    w2.hub.runs, w2.hub.attempts = w.hub.runs, w.hub.attempts
    assert [d.phase for d in outbox_of(w2).load()[0]] == [run_outbox.PREPARED]
    monkeypatch.setattr(shimjournal, "_sync_dir", real)
    assert w2.tick_until(lambda: w2.hub.ended("r1"))
    assert released_body(w2, "r1")["attempt"] == a


def test_c3_2c_b_2_one_attempts_outbox_writes_happen_one_at_a_time(w, monkeypatch):
    """(Ruling 8) Every outbox write for an attempt is made either by its live owner (its proof worker) or, once no
    live owner holds it, by the node's loop; never by the loop while the owner holds it."""
    writes = []
    box = outbox_of(w)
    for name in ("prepare", "_sendable", "taken", "refused"):
        real = getattr(box, name)

        def wrap(*a, _real=real, _name=name, **kw):
            hub_attempt = a[0].hub_attempt if _name == "prepare" else a[0]
            writes.append((_name, threading.current_thread().name, hub_attempt in node_runs._live_attempts(w.node)))
            return _real(*a, **kw)
        monkeypatch.setattr(box, name, wrap)
    started(w, "r1", "out x")
    assert w.tick_until(lambda: w.hub.ended("r1") and box.load() == ([], []))
    by_loop = [x for x in writes if x[1] != "node-run-proof"]
    by_owner = [x for x in writes if x[1] == "node-run-proof"]
    assert {x[0] for x in by_owner} >= {"prepare", "_sendable"} and all(x[2] for x in by_owner)
    assert {x[0] for x in by_loop} == {"taken"} and not any(x[2] for x in by_loop)


def test_c3_2c_b_2_the_hello_names_a_held_run_apart_and_a_refusing_hub_is_not_sent_it_again(worlds, tmp_path):
    """(B12) A restored run's record: the hello's held launches keep their exact keys, and the run is named apart
    (`held_runs`: launch, run, hub attempt), diagnostic only; a hub that refuses the field (422) gets the hello again
    without it, and not again."""
    w, w2, sr = _restored_world(worlds, tmp_path)
    w2.node.last_hello = float("-inf")
    w2.node.status_snapshot = w2.node._snapshot()
    sent = []
    real = w2.hub.request

    def request(method, path, json=None, **kw):
        if path == "/api/nodes/hello":
            sent.append(dict(json))
            # (an older hub: it refuses C3-2c-c part 2's `run_attempts` too, newer still, dropped first)
            if "held_runs" in json or "run_attempts" in json:
                return Resp({"detail": "extra"}, 422)
        return real(method, path, json=json, **kw)
    w2.hub.request = request
    w2.node.hello()
    w2.node.hello()
    assert [set(h) for h in sent[0]["held_launches"]] == [{"launch", "checkout", "session", "reason", "final"}]
    assert sent[0]["held_runs"] == [{"launch": sr.attempt, "run": "r1", "attempt": w.hub.attempts["r1"]}]
    assert "run_attempts" not in sent[1] and sent[1]["held_runs"]
    assert "held_runs" not in sent[2] and "held_runs" not in sent[3] and sent[3]["held_launches"]
    assert len(sent) == 4
    sr.launch.handle.close_commands()


# ---------------------------------------------------------------- (h) the independent review of 6ba07fa


def _restart(worlds, w):
    """A new node process on the same machine (the same data, log and journal), against the same hub."""
    w.node.run_owner.end(5)
    w2 = worlds(name="node")
    w2.hub = w.hub
    w2.node.client = w.hub
    return w2


def _tried_since(w, n: int, attempt: str) -> list:
    return [b for _r, b in w.hub.tried[n:] if b.get("attempt") == attempt]


def _fails(monkeypatch, name: str, times: list):
    """`Outbox.<name>` raising OSError(5) while `times[0]` > 0 (each call takes one)."""
    real = getattr(run_outbox.Outbox, name)

    def failing(self, *a, **kw):
        if times[0] > 0:
            times[0] -= 1
            raise OSError(5, "EIO")
        return real(self, *a, **kw)
    monkeypatch.setattr(run_outbox.Outbox, name, failing)


def test_c3_2c_b_2_a_sendable_release_is_never_launched_again_when_the_start_up_read_fails(worlds, monkeypatch):
    """(The independent review of 6ba07fa, finding 1, its repro 1; ruling 1a, 1c) A SENDABLE release of attempt A is
    left (the node died after the record's removal, before the hub took it); the hub still lists A assigned. The new
    node's start-up reconcile RAISES: its first pass reads the outbox BEFORE anything consults the fence, so A is never
    launched again (no `running`, no CLI, no record) and its kept release is delivered, once."""
    w = worlds()
    w.hub.down = True
    sr = started(w, "r1", "out x exit 4")
    assert wait_for(lambda: sr.state == node_runs.RELEASED)
    a = w.hub.attempts["r1"]
    assert [d.phase for d in outbox_of(w).load()[0]] == [run_outbox.SENDABLE] and w.journal_ids() == []
    w.hub.runs["r1"]["state"] = "assigned"      # (the hub still lists A, assigned)
    w.hub.down = False
    _fails(monkeypatch, "reconcile", [1])
    n = len(w.hub.tried)
    w2 = _restart(worlds, w)
    w2.node.tick()
    assert [b["state"] for b in _tried_since(w, n, a)] == ["ended"], w.hub.tried[n:]
    assert w2.journal_ids() == [] and w2.node.sup_snapshot == () and w2.node.running == {}
    assert w2.tick_until(lambda: outbox_of(w2).load() == ([], []))
    assert released_body(w2, "r1")["exit_code"] == 4


@pytest.mark.parametrize("how", ["reconcile-raises", "every-read-raises-then-recovers", "entry-unreadable"])
def test_c3_2c_b_2_the_attempt_fence_holds_after_a_restart_when_the_outbox_cannot_be_read(worlds, monkeypatch, how):
    """(The independent review of 6ba07fa, finding 1, its repro 2; ruling 1a, 1b) A REFUSED release of attempt A is
    kept; the hub lists that SAME attempt assigned again. After a restart whose outbox cannot be read (the start-up
    reconcile raises; or every read raises for a while; or A's entry itself is unreadable), A is NEVER started and never
    no-GO reported: while no read has succeeded no marked assignment starts or is no-GO reported, and an unreadable
    entry fences the attempt its file name names."""
    w = worlds()
    started(w, "r1", "out x")
    a = w.hub.attempts["r1"]
    w.hub.attempts["r1"] = "b" * 32         # (refused: 409)
    assert w.tick_until(lambda: [d.phase for d in outbox_of(w).load()[0]] == [run_outbox.REFUSED])
    w.hub.attempts["r1"] = a
    w.hub.runs["r1"] = {"run_id": "r1", "state": "assigned", "agent": "runner", "runtime": "runner",
                        "project": T.PROJECT, "prompt": "out again", "thread_id": 1, "timeout_seconds": 60,
                        "kill_grace_seconds": 1, "supervised": {"attempt": a}}
    if how == "reconcile-raises":
        _fails(monkeypatch, "reconcile", [1])
    elif how == "every-read-raises-then-recovers":
        _fails(monkeypatch, "load", [6])
    else:
        with open(os.path.join(outbox_of(w).directory, f"{a}.json"), "w") as f:
            f.write("not an entry\n")
    n = len(w.hub.tried)
    w2 = _restart(worlds, w)
    for _ in range(6):
        w2.node.tick()
    assert _tried_since(w, n, a) == [], w.hub.tried[n:]
    assert w2.journal_ids() == [] and w2.node.sup_snapshot == () and w2.node.running == {}
    if how == "entry-unreadable":
        # (ruling 1b) fenced by its file name for as long as the file is there; it owns no run (its run is unknown)
        assert w2.node.sup_unreadable_attempts == {a} and a not in w2.node.sup_done_attempts
        assert "r1" not in w2.node.sup_outbox_runs
        os.unlink(os.path.join(outbox_of(w).directory, f"{a}.json"))     # (a person deletes it)
        node_runs.read_outbox(w2.node)
        assert w2.node.sup_unreadable_attempts == set() and not node_runs.fenced(w2.node, a)


def test_c3_2c_b_2_while_the_outbox_cannot_be_read_no_marked_assignment_starts_or_is_no_go_reported(worlds, monkeypatch,
                                                                                                   caplog):
    """(The independent review of 6ba07fa, ruling 1a, 1e: a read that raises MID-PROCESS) Every read of the outbox
    raises: no marked assignment is started (r1) and none is no-GO reported (r2, stopped before its start), said once
    over every pass; an unmarked one runs as main's (u1). Once a read succeeds, on that same pass, r1 starts and r2's
    no-GO release is sent."""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    w = worlds()
    failing = [10 ** 6]
    _fails(monkeypatch, "load", failing)
    w.hub.assign("u1", "out one exit 3", supervised=False)
    w.hub.assign("r1", "out x")
    w.hub.assign("r2", "out y", stop="terminate")
    assert w.tick_until(lambda: w.hub.ended("u1"))
    for _ in range(3):
        w.node.tick()
    assert [r for r, _b in w.hub.tried if r != "u1"] == [], w.hub.tried
    assert w.node.running == {} and w.node.sup_snapshot == () and w.journal_ids() == []
    said = [r.getMessage() for r in caplog.records if "could not be read" in r.getMessage()]
    assert len(said) == 1 and "no supervised assignment is started or reported" in said[0], said
    failing[0] = 0
    w.node.tick()
    assert "r1" in w.node.running and w.hub.ended("r2") and released_body(w, "r2")["go"] is False
    failing[0] = 10 ** 6        # (the reads fail AGAIN, after one succeeded: the earlier view is not trusted)
    w.hub.assign("r3", "out z")
    for _ in range(3):
        w.node.tick()
    assert "r3" not in w.node.running and [b for r, b in w.hub.tried if r == "r3"] == []
    said = [r.getMessage() for r in caplog.records if "could not be read" in r.getMessage()]
    assert len(said) == 2, said


@pytest.mark.parametrize("when", ["after-the-read", "during-the-read"])
def test_c3_2c_b_2_a_restored_run_released_between_the_read_and_a_start_is_still_owned_on_that_pass(worlds, tmp_path,
                                                                                                   monkeypatch, when):
    """(The independent review of 6ba07fa, ruling 1c) The restore watch releases a restored attempt on the status
    owner's thread while this pass reads the outbox, or right after (its entry written after the read began, its
    record dropped from `pending` and its fence lifted before the loop looks at the run). The read took the restored
    runs BEFORE it read the entries: the run is still owned on that pass, so nothing is started for it."""
    w, w2, sr = _restored_world(worlds, tmp_path)
    a = w.hub.attempts["r1"]
    w2.hub.runs["r1"]["state"] = "assigned"

    def release(node):
        for rec in list(node.restored.pending.values()):
            node.groups.try_lift(rec.token)
        node.restored.pending.clear()
    if when == "after-the-read":
        real = node_runs.read_outbox

        def raced(node):
            real(node)
            release(node)
        monkeypatch.setattr(node_runs, "read_outbox", raced)
    else:
        real_load = run_outbox.Outbox.load

        def load(self):
            release(w2.node)
            return real_load(self)
        monkeypatch.setattr(run_outbox.Outbox, "load", load)
    n = len(w2.hub.tried)
    w2.node.tick()
    # (only the restored attempt's own hold may be said: no `running` of a new launch, no no-GO release)
    assert [b for b in _tried_since(w2, n, a) if b.get("disposition") not in ("stopping", "held")] == [], \
        w2.hub.tried[n:]
    assert w2.node.running == {} and w2.node.sup_snapshot == ()
    sr.launch.handle.close_commands()


def test_c3_2c_b_2_a_voided_entry_is_said_once_per_node_start_and_fences_its_attempt(worlds, caplog):
    """(The independent review of 6ba07fa, ruling 2) A VOIDED entry left in the outbox is said once per node start (its
    run, attempt and phase; nothing else), never sent, and fences its attempt."""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    w = worlds()
    box = outbox_of(w)
    box.prepare(run_outbox.Disposition(run_id="r9", hub_attempt=A, launch_id="c" * 32))
    box.void(A)
    w2 = _restart(worlds, w)
    for _ in range(3):
        w2.node.tick()
    w3 = _restart(worlds, w2)
    w3.node.tick()
    said = [r.getMessage() for r in caplog.records if "was voided" in r.getMessage()]
    assert len(said) == 2 and all("r9" in m and A in m for m in said), said
    assert w3.hub is w.hub and w3.hub.tried == [] and node_runs.fenced(w3.node, A)     # (one hub for all three)
    assert [d.phase for d in box.load()[0]] == [run_outbox.VOIDED]


def test_c3_2c_b_2_a_live_release_meeting_another_launchs_entry_is_held_for_a_person_and_said_once(w, caplog,
                                                                                                  monkeypatch):
    """(The independent review of 6ba07fa, ruling 1d) Its proof taken, a live attempt's `prepare` meets ANOTHER
    launch's disposition kept for the same hub attempt: nothing is written or removed, neither entry is sent as the
    other's, and the attempt is HELD for a person (final: no retry), said once with both launches and the attempt; its
    record stays for the next start."""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    a = sr.hub_attempt
    other = run_outbox.Disposition(run_id="r1", hub_attempt=a, launch_id="c" * 32)
    outbox_of(w).prepare(other)
    asked = []
    real = run_outbox.Outbox.prepare

    def prepare(self, d, rearm=False):
        asked.append(d.launch_id)
        return real(self, d, rearm)
    monkeypatch.setattr(run_outbox.Outbox, "prepare", prepare)
    sr.ask("terminate", "a test's stop")
    assert w.tick_until(lambda: sr.final)
    t = time.monotonic() + 2 * node_runs.RETRY_SECONDS
    while time.monotonic() < t:
        w.node.tick()
        time.sleep(0.05)
    assert sr.state == node_runs.HELD and sr.reason == node_runs.COLLISION and asked == [sr.attempt]
    said = [r.getMessage() for r in caplog.records if "another launch's release" in r.getMessage()]
    assert len(said) == 1 and all(x in said[0] for x in ("r1", "c" * 32, a, sr.attempt)), said
    assert outbox_of(w).load()[0] == [other] and w.journal_ids() == [sr.attempt]
    assert [b for _r, b in w.hub.tried if b["state"] == "ended"] == []


@pytest.mark.parametrize("how", ["journal-unreadable", "records-at-another-location"])
def test_c3_2c_b_2_without_the_whole_journal_restored_no_marked_assignment_starts_or_is_no_go_reported(worlds, caplog,
                                                                                                    monkeypatch, how):
    """(Sol's check of 72ec6de) The launch journal was NOT restored whole at the start (unreadable; or the state names
    another location than the records'), while the outbox reads fine: an attempt started earlier may have a record this
    process never saw, so absence proves nothing. A marked assignment listed stopped gets NO no-GO release, and an
    unstopped one is not started; said once. An unmarked one is main's, as before (here: refused by the closed
    admission, as main's is)."""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    w = worlds()
    if how == "journal-unreadable":
        os.makedirs(w.node.run_sup.journal.directory, mode=0o700, exist_ok=True)
        with open(os.path.join(w.node.run_sup.journal.directory, "junk"), "w") as f:
            f.write("not a record\n")
    else:
        from agent_comms import supervisor_state
        monkeypatch.setenv(supervisor_state.ENV, "not/absolute")
    w2 = _restart(worlds, w)
    w2.hub.assign("r1", "out x", stop="terminate")
    w2.hub.assign("r2", "out y")
    for _ in range(3):
        w2.node.tick()
    assert w2.node.outbox is not None and w2.node.outbox_read, "the outbox reads fine"
    assert w2.hub.tried == [] and w2.node.running == {} and w2.node.sup_snapshot == ()
    said = [r.getMessage() for r in caplog.records if "neither started nor reported" in r.getMessage()]
    assert len(said) == 1, said


def test_c3_2c_b_2_a_prepared_release_is_never_promoted_by_absence_from_a_journal_not_restored_whole(worlds, tmp_path,
                                                                                                    monkeypatch):
    """(Sol's check of 0aa3bdf) A launch's record is journalled at the data directory (its supervisor still running);
    the node restarts with the supervision state moved elsewhere (`ENV`), so the state reports records at the old
    location and the journal it selects is EMPTY. A PREPARED release of that launch's attempt in the selected outbox
    is NOT made sendable by its record's absence there (at the start, nor on any later pass), and no release is sent."""
    from agent_comms import supervisor_state
    w = worlds()
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    a = sr.hub_attempt
    w.node.run_owner.end(5)
    ext = tmp_path / "moved-state"
    box = run_outbox.outbox_for(str(ext))
    box.prepare(run_outbox.Disposition(run_id="r1", hub_attempt=a, launch_id=sr.attempt))
    monkeypatch.setenv(supervisor_state.ENV, str(ext))
    w2 = worlds(name="node")
    w2.hub.runs, w2.hub.attempts = w.hub.runs, w.hub.attempts
    assert w2.node.state.refusal and "journalled at" in w2.node.state.refusal, w2.node.state.refusal
    assert w2.node.run_sup.journal.load() == [] and w2.journal_ids() == []     # (the selected journal: empty)
    assert [d.phase for d in outbox_of(w2).load()[0]] == [run_outbox.PREPARED], "not promoted at the start"
    for _ in range(3):
        w2.node.tick()
    # (Sol's approval of 8aaf4f6) what the RESTARTED node sent: its own hub (`worlds` gives it one; only the runs and
    # attempts are shared), checked before the phase so a promotion that was sent fails here
    assert [b for _r, b in w2.hub.tried if b.get("attempt") == a and b["state"] == "ended"] == [], w2.hub.tried
    assert [d.phase for d in outbox_of(w2).load()[0]] == [run_outbox.PREPARED], "nor on a later pass"
    assert shimjournal.journal_for(w.node.state.root).get(sr.attempt) is not None, "its record: still at the old place"
    sr.launch.handle.close_commands()


def test_c3_2c_b_2_a_conflicting_prepared_entry_stays_prepared_through_the_start(worlds, tmp_path):
    """(Sol's check of 72ec6de) A PREPARED entry for hub attempt A from another launch (its own record absent) while
    THIS launch of A is restored and held: the start's reconcile leaves it PREPARED (as every later pass does), so it is
    neither made sendable nor sent nor voided, before and after the restored launch is proved (its own release then
    collides: a person's)."""
    w = worlds()
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    a = sr.hub_attempt
    other = run_outbox.Disposition(run_id="r1", hub_attempt=a, launch_id="c" * 32)
    outbox_of(w).prepare(other)
    w.node.run_owner.end(5)
    w2 = worlds(name="node")
    w2.hub.runs, w2.hub.attempts = w.hub.runs, w.hub.attempts
    assert outbox_of(w2).load()[0] == [other], "left prepared by the start's reconcile"
    for _ in range(3):
        w2.node.tick()
    assert outbox_of(w2).load()[0] == [other]
    sr.launch.handle.close_commands()       # (its supervisor proves its group gone: its release meets the other entry)
    assert w2.tick_until(lambda: any(h["final"] for h in w2.node.restored.held()))
    assert outbox_of(w2).load()[0] == [other] and w2.hub.ended("r1") == []
    assert [b for _r, b in w2.hub.tried if b["state"] == "ended"] == []


def test_c3_2c_b_2_a_restored_release_meeting_another_launchs_entry_is_held_for_a_person_not_retried(tmp_path):
    """(The independent review of 6ba07fa, ruling 1d) The restore worker's `prepare` meets ANOTHER launch's
    disposition for the same hub attempt: nothing removed, the other entry neither voided nor made sendable, and the
    launch is a person's (final: its removal is not asked again), with both launches and the attempt in its reason."""
    j, rec, watch = _one_record(tmp_path)
    other = run_outbox.Disposition(run_id="r1", hub_attempt=A, launch_id="d" * 32)
    watch.outbox.prepare(other)
    kind, why = watch._remove(rec, False)
    assert kind == shimrestore._VOID and "d" * 32 in why and A in why
    assert watch.outbox.load()[0] == [other] and j.get(rec.launch_id) == rec
    watch.removing.add(rec.launch_id)
    watch._apply(rec.launch_id, kind, why)
    assert watch.final[rec.launch_id] == why and rec.launch_id not in watch.removing


# ---------------------------------------------------------------- (i) C3-2c-b-3, Part 0 (the independent review of #151)


@pytest.mark.parametrize("stop", [None, "terminate"], ids=["listed-assigned", "listed-stopped"])
def test_c3_2c_b_3_p0_1_an_attempt_whose_release_the_hub_took_is_never_started_or_no_go_reported_again(w, stop):
    """(P0-1) The attempt fence is never forgotten in a process: its release sent and TAKEN (the hub acknowledged it,
    so its outbox entry is deleted and no later read lists it), then that SAME attempt listed again (assigned, or
    assigned and stopped): nothing is launched and no no-GO release is sent for it."""
    started(w, "r1", "out x")
    a = w.hub.attempts["r1"]
    assert w.tick_until(lambda: w.hub.ended("r1") and outbox_of(w).load() == ([], []))
    w.hub.runs["r1"] = {"run_id": "r1", "state": "assigned", "agent": "runner", "runtime": "runner",
                        "project": T.PROJECT, "prompt": "out again", "thread_id": 1, "timeout_seconds": 60,
                        "kill_grace_seconds": 1, "supervised": {"attempt": a}} | ({"stop": stop} if stop else {})
    before = list(w.hub.tried)
    for _ in range(3):
        w.node.tick()
    assert w.hub.tried == before, "nothing started or reported for that attempt"
    assert w.journal_ids() == [] and w.node.running == {} and w.node.sup_snapshot == ()


def test_c3_2c_b_3_p0_2_a_stopped_marked_assignment_without_the_whole_journal_is_said_once(worlds, caplog):
    """(P0-2) The launch journal was not restored whole; the only marked assignment is listed STOPPED before its start:
    it is not no-GO reported, and that is said once (the same fixed text `_start` says), over every pass."""
    caplog.set_level(logging.WARNING, logger="agent_comms")
    w = worlds()
    os.makedirs(w.node.run_sup.journal.directory, mode=0o700, exist_ok=True)
    with open(os.path.join(w.node.run_sup.journal.directory, "junk"), "w") as f:
        f.write("not a record\n")
    w2 = _restart(worlds, w)
    w2.hub.assign("r1", "out x", stop="terminate")
    for _ in range(3):
        w2.node.tick()
    assert w2.hub.tried == [] and w2.node.sup_snapshot == ()
    said = [r.getMessage() for r in caplog.records if "neither started nor reported" in r.getMessage()]
    assert len(said) == 1, said
