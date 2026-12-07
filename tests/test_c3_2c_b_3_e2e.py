"""Ownership C3-2c-b-3, end to end: BOTH seams set (the hub's dispatcher publishes supervised runs; the node runs
them supervised), the real hub (its API over a test client, its database), a real supervisor and the stand-in CLI.
DESIGN_NOTES "Ownership C3-2c-b-3". The node's runner gives the stand-in its words as its LAST argument, after the
hub's prompt (which it never reads)."""
from __future__ import annotations

import os
import signal
import sys
import time

import pytest
from fastapi.testclient import TestClient

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import dispatch, node_runs, nodes, supervisor_state  # noqa: E402
from agent_comms.api import create_app  # noqa: E402
from agent_comms.config import create_agent  # noqa: E402
from agent_comms.dispatch import DispatchConfig  # noqa: E402
from agent_comms.node import Node  # noqa: E402

from conftest import PROJECT, make_env  # noqa: E402
from test_dispatch import FakeProcs, FakeSpawner, Recorder, allow, human_post, new_dispatcher  # noqa: E402
from test_supervised_runs import STAND_IN, WAIT, wait_for  # noqa: E402


class E2E:
    """One hub (board, API, dispatcher with its seam) and one node `laptop` (its seam set, a real supervisor)."""

    def __init__(self, tmp, words: str, supervised: bool = True):
        self.tmp, self.words, self.supervised = tmp, words, supervised
        env = make_env(tmp)
        env.config = DispatchConfig.from_dict({
            "runners": {"codex": ["codex-cli-fake", "exec", "{prompt}"]},
            "nodes": {"laptop": {"projects": [PROJECT], "agents": ["grok"]}},
            "live_minutes": 2, "timeout_minutes": 30, "kill_grace_seconds": 1, "max_concurrent": 2,
            # (C3-2c-c part 2) through the KEY on both sides now (the seams are gone)
            "runs": {"supervisor": supervised}})
        env.spawner, env.rec = FakeSpawner(), Recorder()
        env.board.notifier = env.rec
        env.log_dir = tmp / "dispatch-logs"
        env.procs = FakeProcs(env.spawner)
        env.d = new_dispatcher(env)
        env.tid = env.thread("t")
        env.d.tick()
        env.clock.advance(5 * 60)
        self.env = env
        token = create_agent(env.settings.agents_path, "laptop", "node")
        env.p["laptop"] = env.board.authenticate(token)
        self.client = TestClient(create_app(env.board), base_url="http://127.0.0.1:8787",
                                 headers={"Authorization": "Bearer " + token})
        self.work = tmp / "laptop-checkout"
        self.work.mkdir(exist_ok=True)
        self.seen: list = []
        self.at: dict = {}
        self.node = self.make_node()

    def make_node(self) -> Node:
        """A node process on the laptop (the same directories each time: a restart)."""
        config = DispatchConfig.from_dict({"runners": {"grok": [sys.executable, STAND_IN, "{prompt}", self.words]},
                                           "worktrees": {PROJECT: str(self.work)}, "max_concurrent": 1,
                                           "kill_grace_seconds": 1, "runs": {"supervisor": self.supervised}})
        seam = node_runs.RunSupervision(go_timeout=WAIT, pause=self._pause)     # (its parts: test timings only)
        return Node(self.client, config, self.tmp / "laptop" / "node-logs", supervised_runs=seam,
                    signal_group=lambda pid, sig: None)

    def _pause(self, step, la):
        if la not in self.seen:
            self.seen.append(la)
        hook = self.at.get(step)
        if hook is not None:
            hook(la)

    def publish(self) -> tuple[str, str | None, dict]:
        self.node.hello()
        allow(self.env, agents=["grok"])
        post = human_post(self.env, ["grok"])
        assert self.env.d.supervised_runs is self.supervised     # (from the hub's key)
        self.env.d.tick()
        rid = f"s{post['seq']}-grok"
        return rid, (nodes.run(self.env.board, rid) or {}).get("attempt"), post

    def hub_run(self, rid: str) -> dict | None:
        return nodes.run(self.env.board, rid)

    def drec(self, rid: str) -> dict:
        return self.env.d._get(self.env.d.RUN_PREFIX + rid)

    def tick_until(self, pred, timeout: float = WAIT) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.node.tick()
            if pred():
                return True
            time.sleep(0.02)
        return bool(pred())

    def released(self, rid: str) -> bool:
        d = (self.hub_run(rid) or {}).get("disposition") or {}
        return d.get("state") == "released"

    def cleanup(self) -> None:
        if self.node.run_owner is not None:
            self.node.run_owner.end(5)
        for la in self.seen:
            h = la.handle
            if h is None:
                continue
            try:
                h._kill_shim(signal.SIGCONT)
            except OSError:
                pass
            if h.shim_poll() is None:
                h.close_commands()
                if not wait_for(lambda: h.shim_poll() is not None, 15):
                    h._kill_shim()
            wait_for(lambda: h.shim_poll() is not None, 10)
            h.close()


@pytest.fixture
def e2e(tmp_path, monkeypatch):
    monkeypatch.setattr(dispatch.shutil, "which", lambda executable, **kw: "/fake/" + executable)
    monkeypatch.setattr(dispatch, "git_run_directory_blocker", lambda cwd, env: None)
    monkeypatch.delenv(supervisor_state.ENV, raising=False)
    made: list = []

    def make(words: str, supervised: bool = True, name: str = "one") -> E2E:
        (tmp_path / name).mkdir()
        w = E2E(tmp_path / name, words, supervised)
        made.append(w)
        return w
    try:
        yield make
    finally:
        for w in made:
            w.cleanup()


def test_c3_2c_b_3_e2e_a_published_run_is_started_released_and_settled_once(e2e):
    """Published marked, started supervised (the GO read names its attempt), its `running` report names it, its CLI
    exits 3, its release goes through the node's outbox, and the dispatcher settles it ONCE with that exit code."""
    w = e2e("out hi exit 3")
    rid, a, post = w.publish()
    assert a is not None and w.drec(rid)["attempt"] == a
    assert w.tick_until(lambda: w.released(rid))
    r = w.hub_run(rid)
    assert (r["state"], r["attempt"], r["exit_code"]) == ("ended", a, 3)
    assert r["disposition"] | {"reason": None} == {"state": "released", "reason": None, "exit_code": 3, "go": True,
                                                  "by": "proof"}
    w.env.d.tick()
    assert w.drec(rid)["status"] == "exited" and w.drec(rid)["exit_code"] == 3 and rid not in w.env.d.running
    assert w.tick_until(lambda: w.node.outbox.load() == ([], []))


def test_c3_2c_b_3_e2e_node_death_before_its_first_running_report(e2e, monkeypatch):
    """The node passes GO (its CLI runs) and dies before the hub took its `running` report: the hub still has it
    assigned. Its silence never ends it (the dispatcher keeps it). The restarted node restores the attempt's record
    (never starts it again), says it stopping, and once the group is proved gone releases it through the outbox
    (no exit code after a restart); the dispatcher then settles it ONCE."""
    w = e2e("placeholder")
    w_hold = w.tmp / "go-on"
    w.words = f"out up hold {w_hold}"
    w.node = w.make_node()
    real = w.node._call

    def call(method, path, **kw):
        if method == "POST" and path.startswith("/api/nodes/runs/") and kw.get("json", {}).get("state") == "running":
            raise ConnectionError("the hub never took it")
        return real(method, path, **kw)
    w.node._call = call
    rid, a, post = w.publish()
    assert w.tick_until(lambda: rid in w.node.running)
    sr = w.node.running[rid].sup
    assert wait_for(lambda: sr.launch.handle.cli_pid is not None)
    w.node.run_owner.end(5)                                 # (the node dies; its supervisor and CLI go on)
    assert w.hub_run(rid)["state"] == "assigned"
    w.env.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    w.env.d.tick()
    assert w.hub_run(rid)["state"] == "assigned" and rid in w.env.d.running, "silence never ends it"
    w.node = w.make_node()                                  # (the restart: the same directories)
    for _ in range(3):
        w.node.tick()
    r = w.hub_run(rid)
    assert r["state"] == "running" and r["disposition"]["state"] == "stopping"
    assert [la.launch_id for la in w.seen].count(sr.attempt) == 1 and len(w.seen) == 1, "never started again"
    w_hold.write_text("")                                   # (its CLI ends: the supervisor proves its group gone)
    sr.launch.handle.close_commands()
    assert w.tick_until(lambda: w.released(rid))
    assert w.hub_run(rid)["disposition"]["exit_code"] is None
    w.env.d.tick()
    assert w.drec(rid)["status"] == "exited" and w.drec(rid)["exit_code"] == -1


def test_c3_2c_b_3_e2e_a_stop_before_the_final_go_read_starts_no_cli_and_is_released_no_go(e2e):
    """The dispatcher stops the run (bound to its attempt) after the launch's commit and before its GO read: the read
    sees the stop, no CLI runs, the attempt is released with no GO, and the run is settled once."""
    w = e2e("out ran")
    rid = None

    def stop(la):
        w.env.d.running[rid].child.terminate()
    rid, a, post = w.publish()
    w.at["go"] = stop
    assert w.tick_until(lambda: w.released(rid))
    d = w.hub_run(rid)["disposition"]
    assert d["go"] is False and w.hub_run(rid)["stop"] == "terminate"
    log = w.tmp / "laptop" / "node-logs" / f"{rid}.log"
    assert not log.exists() or b"ran" not in log.read_bytes(), "no CLI ran"
    w.env.d.tick()
    assert w.drec(rid)["status"] == "exited" and rid not in w.env.d.running


def test_c3_2c_b_3_e2e_a_stop_after_the_final_go_read_reaches_the_node_in_its_running_answer(e2e):
    """The stop is committed right AFTER the node's GO read (the read listed no stop): GO goes, the CLI runs, and the
    stop comes back in the answer to the node's `running` report; the node stops its own attempt, proves it and
    releases it; the run is settled once."""
    w = e2e("placeholder")
    hold = w.tmp / "never"
    w.words = f"out up hold {hold}"
    w.node = w.make_node()
    rid = None
    armed = []
    real = w.node._call

    def call(method, path, **kw):
        got = real(method, path, **kw)
        if armed and method == "GET" and path == "/api/nodes/assignments":
            armed.clear()
            w.env.d.running[rid].child.terminate()       # (committed after this read's answer)
        return got
    w.node._call = call
    rid, a, post = w.publish()
    w.at["go"] = lambda la: armed.append(True)
    assert w.tick_until(lambda: w.released(rid))
    r = w.hub_run(rid)
    assert r["disposition"]["go"] is True and r["stop"] == "terminate"
    assert isinstance(r["exit_code"], int) and r["exit_code"] != 0, "its CLI was stopped, not left to end"
    w.env.d.tick()
    assert w.drec(rid)["status"] == "exited" and rid not in w.env.d.running


def _dispatcher_dies_before_settlement(w: E2E) -> tuple:
    rid, a, post = w.publish()
    assert w.tick_until(lambda: (w.hub_run(rid) or {}).get("state") == "ended")
    assert w.drec(rid)["status"] in ("starting", "running"), "not settled yet"
    w.env.clock.advance(120)        # (the dispatcher died: no stop, its loop left; its heartbeat goes stale)
    d2 = new_dispatcher(w.env)
    for _ in range(3):
        d2.tick()
    [req] = w.env.board.get_post(w.env.p["human"], post["id"])["requests"]
    launched = [r for r in dispatch.list_runs(w.env.board, w.env.p["human"], limit=100) if r["agent"] == "grok"]
    return w.drec(rid)["status"], w.drec(rid)["exit_code"], req["state"], len(launched)


def test_c3_2c_b_3_e2e_dispatcher_death_before_settlement_settles_once_as_an_ordinary_run_would(e2e):
    """The node released the run (and its hub record ended), then the dispatcher died before settling it. The next
    dispatcher settles it ONCE from the release, and its request then fares exactly as an ORDINARY run's in the same
    case: the same status, the same request state, the same number of launches (a retry only where the request
    policy calls for one, never one more)."""
    w = e2e("out hi exit 4")
    sup = _dispatcher_dies_before_settlement(w)
    ordinary = _dispatcher_dies_before_settlement(e2e("out hi exit 4", supervised=False, name="two"))
    # (Sol's review of ee36dc1, finding 5) the release's exit code, durably reported, is kept (main's ordinary orphan
    # settles with its code unknown)
    assert (sup[1], ordinary[1]) == (4, None)
    # Both settled "gone", and both requests requeued ONCE by the request policy. (Restated by Sol's review of fb13118,
    # finding 4) Then, its node silent past NODE_STALE_SECONDS: the ordinary retry takes main's path (no live node: its
    # preflight fails, blocked, a second record); the supervised one, the key on, WAITS for its node (queued, no
    # second record, said `readiness_stale`), and is published once its node says ready again
    assert sup == ("gone", 4, "queued", 1) and ordinary == ("gone", None, "blocked", 2), (sup, ordinary)
    [waiting] = dispatch.waiting_runs(w.env.board, w.env.p["human"])
    assert waiting["nodes"] == {"laptop": nodes.STALE}
    w.env.clock.advance(120)            # (that dispatcher left too; the next one takes over)
    w.node.last_hello = float("-inf")
    w.node.tick()                       # (its hello: ready again)
    new_dispatcher(w.env).tick()
    runs = [r for r in dispatch.list_runs(w.env.board, w.env.p["human"], limit=100) if r["agent"] == "grok"]
    assert len(runs) == 2 and all(r.get("supervised") is True for r in runs), runs


def test_c3_2c_b_3_e2e_a_lost_acknowledgment_is_replayed_across_the_prune_boundary(e2e):
    """The hub commits the release and its answer is lost: the node keeps it SENDABLE. Two days later (past the
    one-day prune, which runs in the node's hello) the node replays it and is answered with the SAME committed
    record, so it takes it; the hub's record is unchanged."""
    w = e2e("out hi exit 0")
    rid, a, post = w.publish()
    real = w.node._call
    lose = [True]

    def call(method, path, **kw):
        got = real(method, path, **kw)
        if lose and method == "POST" and kw.get("json", {}).get("state") == "ended":
            lose.clear()
            raise ConnectionError("the answer was lost after the commit")
        return got
    w.node._call = call
    assert w.tick_until(lambda: w.released(rid))
    committed = w.hub_run(rid)
    assert [d.phase for d in w.node.outbox.load()[0]] == ["sendable"]
    w.env.clock.advance(2 * 86400)
    w.node.hello()
    assert w.hub_run(rid) == committed, "kept across the prune"
    assert w.tick_until(lambda: w.node.outbox.load() == ([], []))
    assert w.hub_run(rid) == committed


@pytest.mark.parametrize("hub", ["takes-held-runs", "refuses-held-runs"])
def test_c3_2c_b_3_e2e_held_runs_absent_or_refused_never_clears_ownership(e2e, hub):
    """A restarted node holding a restored run: its hello's `held_runs` is taken (kept on the hub's view) or refused
    (422, as an older hub would: the node sends it no more). Either way the run stays owned on both sides, is never
    started again, and is released and settled once only on its proof. Before the restart nothing is held: the hello
    carries no `held_runs` (absent)."""
    import httpx
    w = e2e("placeholder")
    hold = w.tmp / "go-on"
    w.words = f"out up hold {hold}"
    w.node = w.make_node()
    rid, a, post = w.publish()
    assert w.tick_until(lambda: rid in w.node.running)
    info = nodes._get(w.env.board.conn, nodes.NODE_PREFIX + "laptop")
    assert "held_runs" not in info, "absent while nothing is held"
    sr = w.node.running[rid].sup
    w.node.run_owner.end(5)
    w.node = w.make_node()
    if hub == "refuses-held-runs":
        real = w.node._call

        def call(method, path, **kw):
            if path == "/api/nodes/hello" and "held_runs" in kw.get("json", {}):
                req = httpx.Request("POST", "http://hub" + path)
                raise httpx.HTTPStatusError("refused", request=req, response=httpx.Response(422, request=req))
            return real(method, path, **kw)
        w.node._call = call
    before = w.hub_run(rid)
    w.node.last_hello = float("-inf")
    w.node.status_snapshot = w.node._snapshot()
    w.node.hello()
    info = nodes._get(w.env.board.conn, nodes.NODE_PREFIX + "laptop")
    assert ("held_runs" in info) == (hub == "takes-held-runs")
    assert {k: v for k, v in w.hub_run(rid).items() if k not in ("updated_at",)} == {
        k: v for k, v in before.items() if k not in ("updated_at",)}, "a hello never touches the run"
    w.env.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    w.env.d.tick()
    assert rid in w.env.d.running and len(w.seen) == 1
    hold.write_text("")
    sr.launch.handle.close_commands()
    assert w.tick_until(lambda: w.released(rid))
    w.env.d.tick()
    assert w.drec(rid)["status"] == "exited" and len(w.seen) == 1
