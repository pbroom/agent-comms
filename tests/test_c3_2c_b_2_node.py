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


def test_c3_2c_b_2_a_supervised_assignment_on_a_node_without_the_seam_fails_closed(worlds):
    """(Ruling 1.2) A node that cannot supervise (no seam: every production node) given a VALID supervised assignment:
    refused, nothing started; never main's spawn (the hub would hold an attempt that ran unsupervised)."""
    spawned = []
    u = worlds(sup=False, name="plain", spawner=lambda *a, **k: spawned.append(a))
    u.hub.assign("r1", "out x", supervised=True)
    for _ in range(3):
        u.node.tick()
    assert spawned == [] and u.hub.reports == [] and u.node.running == {}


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
    sent once, never again; the run stays owned here (no other attempt starts)."""
    started(w, "r1", "out x")
    w.hub.attempts["r1"] = "b" * 32
    assert w.tick_until(lambda: any(d.phase == run_outbox.REFUSED for d in outbox_of(w).load()[0]))
    sent = len(w.hub.tried)
    for _ in range(5):
        w.node.tick()
    assert len(w.hub.tried) == sent and w.node._sup_owns("r1")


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


def test_c3_2c_b_2_an_operator_release_of_a_restored_attempt_is_the_same_disposition_by_a_person(tmp_path):
    """(B12) `board node-release`'s path (an authorized person's removal of a restored record): the same disposition,
    prepared before the removal and sendable after, said released by a PERSON; a removal voided (the record replaced)
    leaves it prepared, never sendable."""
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
    assert {x.hub_attempt: x.phase for x in watch.outbox.load()[0]}["e" * 32] == run_outbox.PREPARED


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
    w2 = worlds(name="node")
    w2.hub.runs, w2.hub.attempts = w.hub.runs, w.hub.attempts
    assert w2.tick_until(lambda: w2.hub.ended("r1"))
    assert w2.tick_until(lambda: outbox_of(w2).load() == ([], []))
    body = released_body(w2, "r1")
    assert body["exit_code"] == 5 and body["attempt"] == w.hub.attempts["r1"]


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
            if "held_runs" in json:
                return Resp({"detail": "extra"}, 422)
        return real(method, path, json=json, **kw)
    w2.hub.request = request
    w2.node.hello()
    w2.node.hello()
    assert [set(h) for h in sent[0]["held_launches"]] == [{"launch", "checkout", "session", "reason", "final"}]
    assert sent[0]["held_runs"] == [{"launch": sr.attempt, "run": "r1", "attempt": w.hub.attempts["r1"]}]
    assert "held_runs" not in sent[1] and "held_runs" not in sent[2] and sent[2]["held_launches"]
    sr.launch.handle.close_commands()
