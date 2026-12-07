"""Ownership C3-2c-a: a supervised DISPATCHED run on the node, behind a test seam (dark). DESIGN_NOTES "Ownership
C3-2c-a: a supervised dispatched run on the node (dark)". The node is real (node.py `Node`, through its seam
`supervised_runs`), its supervisors REAL shims, its CLI the run stand-in (tests/stand_in_run.py); only the hub is a
small fake client (`Hub`), so a blocked or lost hub can be made exactly. Every supervisor is stopped through its own
handle at the test's end (`World.cleanup`)."""
from __future__ import annotations

import ast
import json
import os
import signal
import stat
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import node as node_mod, node_runs, shimchild, shimjournal, shimlaunch, shimrestore  # noqa: E402
from agent_comms import node_release, supervisor_state  # noqa: E402
from agent_comms.dispatch import DispatchConfig, child_env, render_argv, spawn_process  # noqa: E402
from agent_comms.node import Node, shut_down  # noqa: E402

from conftest import PROJECT  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STAND_IN = str(Path(__file__).with_name("stand_in_run.py"))
WAIT = 20.0


def wait_for(pred, timeout: float = WAIT, step: float = 0.02) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class Resp:
    def __init__(self, body: dict, status: int = 200):
        self.body, self.status_code = body, status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("refused", request=None, response=self)

    def json(self) -> dict:
        return self.body


SCOPED = ("attempt", "disposition", "go", "released_by")     # (C3-2c-b-2) the attempt-scoped report fields


class Hub:
    """The node's client: assignments it is given (`assign`), every report it took (`reports`), a gate that BLOCKS the
    assignments call (`block`), and a hub that is down for reports (`down`).

    (C3-2c-b-2) Attempt-aware, the CONTRACT the real hub must keep (the next PR): an assignment marked supervised
    carries the attempt minted and KEPT (`attempts`) before it is listed; a report about it must name exactly that
    attempt (else 409, nothing changed); a stop is an INTENT kept on the record (`stop`, listed, returned with a
    `running` answer), never an end; only a release ends it, and the answer names the attempt and its committed
    disposition (a duplicate release is answered the same, unchanged); `lose_ack` commits a report and then fails its
    answer."""

    def __init__(self, supervised: bool = True):
        self.supervised = supervised
        self.runs: dict[str, dict] = {}
        self.attempts: dict[str, str] = {}          # run id -> its minted attempt (kept before it is offered)
        self.done: dict[str, dict] = {}             # run id -> its record once released (answers duplicates)
        self.reports: list[tuple[str, dict]] = []
        self.tried: list[tuple[str, dict]] = []     # every report sent, taken or not
        self.gate: threading.Event | None = None
        self.in_call = threading.Event()
        self.down = False
        self.fail_running = False   # a `running` report fails with a distinctive text
        self.lose_ack = 0           # this many reports are committed, then their answer is lost

    def assign(self, rid: str, prompt: str, supervised: bool | None = None, **over) -> str | None:
        import secrets
        sup = self.supervised if supervised is None else supervised
        attempt = secrets.token_hex(16) if sup else None
        if attempt is not None:
            self.attempts[rid] = attempt        # (kept BEFORE it is offered)
        self.runs[rid] = ({"run_id": rid, "state": "assigned", "agent": "runner", "runtime": "runner",
                           "project": PROJECT, "prompt": prompt, "thread_id": 1, "timeout_seconds": 60,
                           "kill_grace_seconds": 1} | ({"supervised": {"attempt": attempt}} if attempt else {}) | over)
        return attempt

    def request(self, method, path, json=None, **kw):
        if path == "/api/nodes/assignments":
            if self.gate is not None:
                self.in_call.set()
                self.gate.wait(60)
            # (C3-2c-c part 2; Sol's review of fb13118, finding 2) the real hub's affirmative word, to a stating fetch
            stated = (kw.get("params") or {}).get("run_attempts") == node_runs.RUN_ATTEMPTS_VERSION
            return Resp({"runs": [dict(r) for r in self.runs.values()]}
                        | ({"run_attempts": node_runs.RUN_ATTEMPTS_VERSION} if stated else {}))
        if path == "/api/nodes/hello":
            return Resp({"node": "laptop", "projects": [PROJECT], "runners": ["runner"]})
        if path.startswith("/api/nodes/runs/"):
            self.tried.append((path.rsplit("/", 1)[1], dict(json)))
            if self.down or (self.fail_running and json.get("state") == "running"):
                raise httpx.ConnectError("down: SECRET-RUNNING-TEXT")
            rid = path.rsplit("/", 1)[1]
            if rid in self.attempts:
                return self._supervised(rid, dict(json))
            self.reports.append((rid, dict(json)))
            r = self.runs.get(rid)
            if r is not None and r["state"] != "ended":
                r["state"] = json["state"]
                if json["state"] == "ended":
                    del self.runs[rid]
            return Resp({"state": json["state"]})
        raise AssertionError(path)

    def _supervised(self, rid: str, body: dict) -> Resp:
        if body.get("attempt") != self.attempts[rid]:
            return Resp({"detail": "not this attempt"}, 409)        # (stale or missing: nothing changed)
        self.reports.append((rid, body))
        r = self.runs.get(rid)
        if r is None:       # (released already: a duplicate is answered as committed, unchanged)
            out = self.done.get(rid, {"state": "ended", "attempt": body["attempt"]})
        elif body["state"] == "ended":
            out = dict(r) | {"state": "ended", "attempt": body["attempt"],
                             "disposition": {"state": "released", "exit_code": body.get("exit_code")}}
            self.done[rid] = out
            del self.runs[rid]
        else:
            if r["state"] == "assigned":
                r["state"] = "running"
            if body.get("disposition") in ("held", "stopping"):
                r["disposition"] = {"state": body["disposition"], "reason": body.get("reason")}
            out = dict(r) | {"attempt": body["attempt"]}
        if self.lose_ack:
            self.lose_ack -= 1
            raise httpx.ConnectError("the answer was lost after the commit")
        return Resp(out)

    def ended_uncoded(self, rid: str) -> list[dict]:
        """(C3-2c-b-2) `ended`, its exit code left out too: a parked attempt that got GO reports its leader's observed
        code, which a test whose CLI may or may not have run before its stop cannot fix."""
        return [{k: v for k, v in b.items() if k != "exit_code"} for b in self.ended(rid)]

    def ended(self, rid: str) -> list[dict]:
        """The ended reports, as main's would read: the attempt-scoped fields left out (checked by their own pins), and
        a released attempt's exit code left out when there is none."""
        return [{k: v for k, v in b.items() if k not in SCOPED and not (k == "exit_code" and v is None)}
                for r, b in self.reports if r == rid and b["state"] == "ended"]


def run_config(tmp: Path, grace: float = 1) -> DispatchConfig:
    work = tmp / "checkout"
    work.mkdir(exist_ok=True)
    return DispatchConfig.from_dict({"runners": {"runner": [sys.executable, STAND_IN, "{prompt}"]},
                                     "worktrees": {PROJECT: str(work)}, "timeout_minutes": 30,
                                     "kill_grace_seconds": grace})


class World:
    """One node, supervised (`sup`) or not, with its hub and the launches its seam saw."""

    def __init__(self, tmp: Path, sup: bool = True, name: str = "node", seam_kw: dict | None = None, **node_kw):
        self.tmp, self.hub = tmp, Hub(supervised=sup)
        self.config = run_config(tmp)
        self.work = str(tmp / "checkout")
        self.log_dir = tmp / name / "node-logs"
        self.seen: list = []
        self.at: dict = {}
        self.signals: list = []
        seam = node_runs.RunSupervision(go_timeout=WAIT, pause=self._pause, **(seam_kw or {})) if sup else None
        # (C3-2c-c part 2) a supervised node is one whose `[dispatch.runs] supervisor` is on (the seam gives its parts)
        self.config.runs.supervisor = sup
        node_kw.setdefault("signal_group", lambda pid, sig: self.signals.append((pid, sig)))
        self.node = Node(self.hub, self.config, self.log_dir, supervised_runs=seam, **node_kw)
        self.node.last_hello = float("inf")      # (no hello: this hub's answer is fixed)

    def _pause(self, step, la):
        if la not in self.seen:
            self.seen.append(la)
        hook = self.at.get(step)
        if hook is not None:
            hook(la)

    def tick_until(self, pred, timeout: float = WAIT) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.node.tick()
            if pred():
                return True
            time.sleep(0.02)
        return bool(pred())

    def sr(self, rid: str):
        local = self.node.running.get(rid)
        return local.sup if local is not None else self.node.sup_parked.get(rid)

    def journal_ids(self) -> list:
        return [r.launch_id for r in self.node.run_sup.journal.load()]

    def log(self, rid: str) -> bytes:
        return (self.log_dir / f"{rid}.log").read_bytes()

    def cleanup(self) -> None:
        if self.node.run_owner is not None:
            self.node.run_owner.end(5)
        for la in self.seen:
            h = la.handle
            if h is None:
                continue
            try:
                h._kill_shim(signal.SIGCONT)        # (a supervisor a test paused: through its own handle)
            except OSError:
                pass
            if h.shim_poll() is None:
                h.close_commands()
                if not wait_for(lambda: h.shim_poll() is not None, 15):
                    h._kill_shim()
            wait_for(lambda: h.shim_poll() is not None, 10)
            h.close()


@pytest.fixture
def worlds(tmp_path, monkeypatch):
    monkeypatch.delenv(supervisor_state.ENV, raising=False)
    made: list = []

    def make(sup: bool = True, name: str = "node", **kw) -> World:
        w = World(tmp_path, sup=sup, name=name, **kw)
        made.append(w)
        return w
    try:
        yield make
    finally:
        for w in made:
            w.cleanup()


@pytest.fixture
def w(worlds):
    return worlds()


def numeric(monkeypatch, pids: set) -> list:
    """Every os.kill / os.killpg this process makes at a pid (or group) in `pids` (filled in by the test): recorded,
    then made as asked."""
    seen: list = []
    real_kill, real_killpg = os.kill, os.killpg

    def kill(pid, sig):
        if pid in pids:
            seen.append(("kill", pid, sig))
        return real_kill(pid, sig)

    def killpg(pg, sig):
        if pg in pids:
            seen.append(("killpg", pg, sig))
        return real_killpg(pg, sig)
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "killpg", killpg)
    return seen


def started(w: World, rid: str, prompt: str, **over) -> object:
    w.hub.assign(rid, prompt, **over)
    assert w.tick_until(lambda: rid in w.node.running), w.hub.reports
    return w.node.running[rid].sup


# ---------------------------------------------------------------- the seam: dark


def test_c3_2c_a_no_production_construction_point_sets_the_seam():
    """(Restated by C3-2c-c part 2: one construction point, one key) The ONE way in is `[dispatch.runs] supervisor`,
    read by `Node.__init__` from its config: no code under agent_comms/ passes `supervised_runs=` (the test-only hook
    for the parts), and `RunSupervision` is built only in node_runs.py and at the ONE place in node.py that builds the
    node's own (`Node.__init__`'s default parts); `_run` builds its node from its config alone, as before."""
    found = []
    for path in (ROOT / "agent_comms").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                if any(k.arg == "supervised_runs" for k in n.keywords):
                    found.append((path.name, n.lineno, "supervised_runs="))
                if ast.unparse(n.func).endswith("RunSupervision") and path.name != "node_runs.py":
                    found.append((path.name, "RunSupervision"))
    assert found == [("node.py", "RunSupervision")], found
    text = (ROOT / "agent_comms" / "node.py").read_text()
    assert "node = Node(client, config, log_dir, state=state)\n" in text
    assert text.count("self.run_admit = config.runs.supervisor is True\n") == 1
    assert "supervised_runs or node_runs.RunSupervision()" in text


def test_c3_2c_a_with_the_seam_unset_a_run_is_mains_spawn_exactly(worlds):
    """(A9) The seam unset: main's spawn, its argv, environment and log path; the log's bytes and mode; the legacy state
    with its pid; the reports' shape. Nothing of supervision is built, started or written."""
    calls = []

    def spawner(argv, *, cwd, env, log_path):
        calls.append((argv, cwd, env, log_path))
        return spawn_process(argv, cwd=cwd, env=env, log_path=log_path)
    u = worlds(sup=False, name="plain", spawner=spawner)
    assert u.node.run_sup is None and u.node.run_owner is None
    prompt = "out one err two stdin out three exit 3"
    # (C3-2c-b-2, P0-9 a) the legacy state is read AT its save, not by a later look: the run can start and be reaped
    # within one pass under load (a test race; the product saves it as main does)
    saves: list = []
    real_save = u.node._save_state

    def save():
        real_save()
        local = u.node.running.get("r1")
        if local is not None and not saves:
            saves.append((json.loads((u.log_dir / node_mod.STATE_FILE).read_text()), local.child.pid,
                          local.proc_start))
    u.node._save_state = save
    u.hub.assign("r1", prompt)
    assert u.tick_until(lambda: u.hub.ended("r1"))
    (saved, pid, proc_start), = saves
    assert saved == {"r1": {"pid": pid, "proc_start": proc_start, "cwd": u.work}}
    assert calls == [(render_argv([sys.executable, STAND_IN, "{prompt}"], prompt=prompt, project=u.work, thread_id=1),
                      u.work, child_env("runner", u.config, runtime="runner"), u.log_dir / "r1.log")]
    assert u.log("r1") == b"one\ntwo\nstdin:0\nthree\n"
    assert stat.S_IMODE(os.stat(u.log_dir / "r1.log").st_mode) == 0o600
    assert u.hub.reports[0] == ("r1", {"state": "running", "pid": pid})
    c = node_mod.checkout_state(u.work)
    assert u.hub.reports[1:] == [("r1", {"state": "ended", "exit_code": 3, "checkout": c})]
    assert not os.path.exists(u.node.state.journal) and not any(t.name.startswith("node-run")
                                                                for t in threading.enumerate())


def test_c3_2c_a_a_supervised_run_writes_the_same_log_and_reports_the_same_end(w, worlds):
    """(Items 1 and 5, A1, A9) The same stand-in, supervised and not: the run log's bytes (stdout and stderr merged,
    stdin closed), its path and mode, the exit code and the checkout reported are the same; the supervised one's end is
    reported only once its supervisor proved its group gone and its record is removed."""
    prompt = "out one err two stdin out three exit 3"
    u = worlds(sup=False, name="plain")
    u.hub.assign("r1", prompt)
    assert u.tick_until(lambda: u.hub.ended("r1"))
    started(w, "r1", prompt)
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.log("r1") == u.log("r1") == b"one\ntwo\nstdin:0\nthree\n"
    assert stat.S_IMODE(os.stat(w.log_dir / "r1.log").st_mode) == 0o600
    assert w.hub.ended("r1") == u.hub.ended("r1") == [{"state": "ended", "exit_code": 3,
                                                        "checkout": node_mod.checkout_state(w.work)}]
    assert w.journal_ids() == [] and "r1" not in w.node.running and not w.node.groups.blocked(w.work)


# ---------------------------------------------------------------- identity


def test_c3_2c_a_the_record_is_the_runs_attempt_and_durable_before_go(w):
    """(Items 1 and 2) At GO's boundary the attempt's record is already durable: (C3-2c-b-2, ruling 1.3) version 4,
    the run's id, this launch's id as its attempt and the HUB's attempt apart, no session; no CLI has run yet."""
    at_go = []
    w.at["go"] = lambda la: at_go.append((w.node.run_sup.journal.get(la.launch_id), w.log("r1")))
    started(w, "r1", "out hello")
    (rec, log_then), = at_go
    la = w.node.running["r1"].sup.launch
    assert rec is not None and rec.version == shimjournal.HUB_RECORD_VERSION and rec.run == "r1"
    assert rec.session is None and rec.to_json()["run"] == {"run_id": "r1", "attempt": la.launch_id,
                                                            "hub_attempt": w.hub.attempts["r1"]}
    assert log_then == b"", "nothing ran before GO"
    assert w.tick_until(lambda: w.hub.ended("r1"))


def test_c3_2c_a_a_session_and_a_run_with_the_same_text_never_share_ownership(tmp_path):
    """(A5) A hosted session's record and a run's with the SAME textual id: each restored as its own (the session's
    names its session and no run; the run's names its run and no session); only the run's owns the run at the node; a
    record naming both, or a session's (version 2) carrying a run, is refused whole."""
    from agent_comms.node_groups import Groups
    same = "12345678-1234-1234-1234-123456789abc"
    base = dict(checkout_key=("path", str(tmp_path)), cwd=str(tmp_path), boot="12345678-1234-1234-1234-123456789abc",
                marker=str(tmp_path / "m"), shim_pid=None, shim_start=None)
    j = shimjournal.journal_for(tmp_path / "d")
    a, b = shimjournal.new_launch_id(), shimjournal.new_launch_id()
    j.commit(shimjournal.Record(launch_id=a, session=same, **base))
    j.commit(shimjournal.Record(launch_id=b, run=same, version=shimjournal.RUN_RECORD_VERSION, **base))
    got = {r.launch_id: r for r in j.load()}
    assert (got[a].session, got[a].run, got[a].version) == (same, None, 2)
    assert (got[b].session, got[b].run, got[b].version) == (None, same, 3)
    records: list = []
    shimjournal.restore(Groups(), tmp_path / "d", records)
    watch = shimrestore.Restored(Groups(), j, records, None, time.monotonic, 1)
    held = {h["launch"]: h for h in watch.held()}
    assert "run" not in held[a] and held[a]["session"] == same
    assert held[b]["run"] == same and held[b]["session"] is None
    assert watch.held_runs() == {same}
    both = got[b].to_json() | {"session": same}
    with pytest.raises(ValueError, match="both a session and a run"):
        shimjournal._from_json(both, f"{b}.json")
    v2 = got[a].to_json() | {"run": {"run_id": same, "attempt": a}}
    with pytest.raises(ValueError, match="its fields"):
        shimjournal._from_json(v2, f"{a}.json")
    other = got[b].to_json() | {"run": {"run_id": same, "attempt": a}}
    with pytest.raises(ValueError, match="its run is malformed"):
        shimjournal._from_json(other, f"{b}.json")


# ---------------------------------------------------------------- no number


@pytest.mark.parametrize("how", ["hub-terminate", "hub-kill", "timeout", "lost-hub", "missing-assignment",
                                 "shutdown"])
def test_c3_2c_a_every_stop_of_a_supervised_run_is_a_command_never_a_number(w, monkeypatch, how):
    """(Item 3) Stopped by the hub (terminate, kill), its timeout, lost hub contact, a missing assignment, or the node's
    shutdown: no signal by number reaches the CLI or its group from this process (the node's own signaller is never
    called, and no os.kill/os.killpg names the CLI's pid); it is stopped by its supervisor, proved gone, released, and
    reported ended."""
    hold = w.tmp / "never"
    sr = started(w, "r1", f"out up hold {hold}", **({"timeout_seconds": 1} if how == "timeout" else {}))
    assert wait_for(lambda: sr.launch.handle.cli_pid is not None)
    pids = {sr.launch.handle.cli_pid}
    seen = numeric(monkeypatch, pids)
    if how == "hub-terminate":
        w.hub.runs["r1"]["stop"] = "terminate"
    elif how == "hub-kill":
        w.hub.runs["r1"]["stop"] = "kill"
    elif how == "lost-hub":
        w.node.last_contact = w.node.clock() - 10 * node_mod.SELF_STOP_SECONDS
    elif how == "missing-assignment":
        del w.hub.runs["r1"]
    if how == "shutdown":
        shut_down(w.node)
    elif how == "lost-hub":
        assert wait_for(lambda: sr.state == node_runs.RELEASED), "the owner alone (no tick)"
        w.hub.down = False
        # (C3-2c-b) the report is the loop's (`reap`, on a pass), not the owner's: awaited over passes, never assumed
        # to take exactly one (the owner queues the attempt before it is RELEASED, then closes its pipes)
        assert w.tick_until(lambda: w.hub.ended("r1"))
    else:
        assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") and sr.state == node_runs.RELEASED and w.journal_ids() == []
    assert seen == [] and w.signals == []


def test_c3_2c_a_a_supervised_runs_pid_never_enters_the_legacy_state_and_recover_signals_nothing(worlds, monkeypatch):
    """(Item 3, A4) The legacy state never holds a supervised attempt (no pid, no checkout, no browser output), and a
    node started after it reads nothing of it: its `recover` signals nothing and reports nothing; the attempt's record
    is restored HELD instead (C3-3), with its run named, and tick's "running with no local child" says nothing of it
    while it is held."""
    w = worlds()
    hold = w.tmp / "never"
    sr = started(w, "r1", f"hold {hold}")
    w.node._save_state()
    assert json.loads((w.log_dir / node_mod.STATE_FILE).read_text()) == {}
    w.node.run_owner.end(5)     # (the node "crashes": its owner gone, its supervisor left running)
    w2 = worlds(name="node")    # the same directories
    w2.hub.runs, w2.hub.attempts = w.hub.runs, w.hub.attempts      # (the same hub)
    calls = []
    w2.node.probe = lambda *a: calls.append(a) or "gone"
    assert w2.node.recover() == [] and calls == [] and w2.signals == []
    assert w2.node.restored is not None and w2.node.restored.held_runs() == {"r1"}
    held, = w2.node.restored.held()
    assert held["run"] == "r1" and held["session"] is None
    w2.node.tick()
    assert wait_for(lambda: (w2.node.status_step(), (node_release.held(w2.log_dir) or [{}])[0].get("run"))[1] == "r1"), \
        "board node-held's view names the run"
    assert w2.hub.ended("r1") == [], "held: not said ended"
    hello = w2.node._snapshot()["held_launches"]
    assert [set(h) for h in hello] == [{"launch", "checkout", "session", "reason", "final"}], "the hello as before"
    sr.launch.handle.close_commands()       # its supervisor let go: it stops its group and proves it
    assert wait_for(lambda: (w2.node.status_step(), w2.node.restored.held_runs() == set())[1])
    assert w2.tick_until(lambda: w2.hub.ended("r1"))
    # (C3-2c-b-2, item 5) the restored attempt's release comes through the outbox: released, named, with its checkout
    # (no exit code after a restart: B9), never "node restarted" (the node vouches only for what it proved)
    assert w2.hub.ended("r1") == [{"state": "ended", "checkout": node_mod.checkout_state(w2.work)}]
    (_r, body), = [x for x in w2.hub.reports if x[1]["state"] == "ended"]
    assert body["attempt"] == w.hub.attempts["r1"] and body["disposition"] == "released"
    assert body["exit_code"] is None and body["released_by"] == "proof"


def test_c3_2c_a_a_released_run_whose_report_is_owed_is_never_said_restarted(w):
    """(A4) Released on its proof while the hub takes no report: it has no `_Local` any more, and the hub still lists it
    running; tick's "running with no local child" branch says nothing of it, and its own ended report (its exit code)
    is sent again until the hub takes it."""
    started(w, "r1", "out x exit 4")
    w.hub.down = True
    assert w.tick_until(lambda: "r1" in w.node.sup_unreported and "r1" not in w.node.running)
    for _ in range(3):
        w.node.tick()
    assert [b for _r, b in w.hub.tried if b.get("error") == "node restarted while the run was going"] == []
    w.hub.down = False
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") == [{"state": "ended", "exit_code": 4, "checkout": node_mod.checkout_state(w.work)}]
    assert w.node.sup_unreported == {}


# ---------------------------------------------------------------- clocks


def test_c3_2c_a_term_then_kill_by_the_supervisors_clock(w):
    """(Item 4) The hub's kill: TERM, then KILL queued at once; the supervisor holds the KILL to its own grace after
    its first TERM, so a member that ignores TERM lives a full grace (1 s) after the TERM it got. A stop without a kill:
    the node asks KILL once its grace has passed since its TERM was queued (the supervisor's clock still decides)."""
    for rid, stop in (("r1", "kill"), ("r2", "terminate")):
        m = w.tmp / f"member-{rid}"
        sr = started(w, rid, f"member {m} hold {w.tmp / 'never'}")
        assert wait_for(lambda: (m.parent / (m.name + ".pid")).exists())
        w.hub.runs[rid]["stop"] = stop
        assert w.tick_until(lambda: sr.state == node_runs.RELEASED), rid
        released = time.time()
        term = float((m.parent / (m.name + ".term")).read_text().split()[0])
        assert sr.term_queued and sr.kill_queued
        assert released - term >= 0.9, "the member lived its grace after its TERM"
        assert w.tick_until(lambda: w.hub.ended(rid))


def test_c3_2c_a_deadlines_progress_while_a_hub_call_blocks(w):
    """(Item 4, A3) The node's loop blocked in a hub call: the run's timeout still stops it, by command, and it is
    proved gone and released by its owner meanwhile; only its report waits for the loop."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}", timeout_seconds=1)
    w.hub.gate = threading.Event()
    t = threading.Thread(target=w.node.tick, daemon=True)
    t.start()
    try:
        assert w.hub.in_call.wait(5)
        assert wait_for(lambda: sr.state == node_runs.RELEASED), (sr.state, sr.want)
        assert sr.term_queued and w.hub.ended("r1") == []
    finally:
        w.hub.gate.set()
        t.join(10)
    w.hub.gate = None
    assert w.tick_until(lambda: w.hub.ended("r1"))


class _Recording:
    """An attempt's command capability, every write and its answer recorded."""

    def __init__(self, real):
        self.real, self.calls = real, []

    def term(self):
        got = self.real.term()
        self.calls.append(("term", got))
        return got

    def kill(self):
        got = self.real.kill()
        self.calls.append(("kill", got))
        return got


def test_c3_2c_a_backpressure_and_a_closed_channel(w, monkeypatch):
    """(A3) A full command pipe (PENDING) is asked again on the next step, never waited on; a channel found CLOSED is not
    written again, and the supervisor's own end (it takes the closed channel as the node letting go) is proved.
    (C3-2c-b, the flaky pin) The closed channel's two legitimate orders are each made deterministic: (r2) the stop is
    asked while the supervisor cannot end (paused): ONE write, answered CLOSED, never repeated; (r3) the supervisor is
    already over (its end observed, its proof under way) when the stop is asked: no command is written at all."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    answers = [shimchild.PENDING, shimchild.PENDING]
    real = sr.commands

    class Full:
        def term(self):
            return answers.pop(0) if answers else real.term()

        def kill(self):
            return real.kill()
    sr.commands = Full()
    w.hub.runs["r1"]["stop"] = "terminate"
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert answers == [] and sr.term_queued
    # (r2) a write that finds the channel closed: the supervisor paused, so it cannot end before the owner writes
    sr2 = started(w, "r2", f"ignore-term {w.tmp / 'terms'} hold {w.tmp / 'never'}")
    h2 = sr2.launch.handle
    assert wait_for(lambda: h2.cli_pid is not None)
    rec2 = sr2.commands = _Recording(sr2.commands)
    h2._kill_shim(signal.SIGSTOP)
    try:
        h2.close_commands()
        w.hub.runs["r2"]["stop"] = "terminate"
        w.node.tick()
        assert wait_for(lambda: sr2.closed)
        time.sleep(10 * node_runs.STEP_SECONDS)
        assert rec2.calls == [("term", shimchild.CLOSED)] and not sr2.term_queued
    finally:
        h2._kill_shim(signal.SIGCONT)
    assert w.tick_until(lambda: w.hub.ended("r2"))
    assert rec2.calls == [("term", shimchild.CLOSED)], "never written again"
    # (r3) the supervisor already over (its proof held under way) when the stop is asked: no command at all
    sr3 = started(w, "r3", f"hold {w.tmp / 'never'}")
    h3 = sr3.launch.handle
    assert wait_for(lambda: h3.cli_pid is not None)
    rec3 = sr3.commands = _Recording(sr3.commands)
    gate = threading.Event()
    real_read = shimchild.read_proof
    monkeypatch.setattr(node_runs.shimchild, "read_proof", lambda snap: gate.wait(30) and real_read(snap))
    # (the owner kept from looking until the supervisor is over: a leader seen gone while its supervisor still runs is
    # cleaned up BY COMMAND, legitimately, which is not the order this half pins)
    # (Sol's approval of f3cb883) a pass that captured the attempts before they were hidden may still step r3: the
    # channel is closed only once the owner has STARTED a pass that saw none (its earlier pass is then over)
    hidden = [True]
    skipped = threading.Event()
    real_attempts = w.node.sup_attempts

    def attempts():
        if not hidden:
            return real_attempts()
        if threading.current_thread().name == "node-runs":
            skipped.set()
        return []
    monkeypatch.setattr(w.node, "sup_attempts", attempts)
    try:
        assert skipped.wait(5), "the owner took a pass without r3"
        h3.close_commands()     # (it takes the closed channel as the node letting go, and ends)
        assert wait_for(lambda: h3.shim_poll() is not None), "its supervisor is over"
        hidden.clear()
        assert wait_for(lambda: sr3.job is not None), "the owner observed its end"
        w.hub.runs["r3"]["stop"] = "terminate"
        w.node.tick()
        assert sr3.wanted() == "term"
        time.sleep(10 * node_runs.STEP_SECONDS)
        assert rec3.calls == [] and not sr3.closed and not sr3.term_queued
    finally:
        gate.set()
    assert w.tick_until(lambda: w.hub.ended("r3"))
    assert rec3.calls == []


# ---------------------------------------------------------------- proof before release


def test_c3_2c_a_a_natural_leader_exit_with_a_survivor_is_held_until_the_proof(w):
    """(Item 5, A6) The CLI exits (code 5) leaving a member that ignores TERM: no end yet. Its checkout admits nothing,
    cleanup starts by command (the member gets a TERM), and only after the KILL its supervisor holds to its grace is it
    proved, released and reported, with the exit code observed at the leader's exit. A second run in the same checkout
    waits for that, then starts."""
    m = w.tmp / "member"
    sr = started(w, "r1", f"member {m} out bye exit 5")
    assert wait_for(lambda: sr.exit_code == 5)
    w.hub.assign("r2", "out second")
    assert wait_for(lambda: (m.parent / "member.term").exists()), "cleanup by command started"
    w.node.tick()
    assert w.hub.ended("r1") == [] and w.node.groups.blocked(w.work) and "r2" not in w.node.running
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1")[0]["exit_code"] == 5
    assert w.tick_until(lambda: w.hub.ended("r2")), "admitted after the proof"


def test_c3_2c_a_proof_comes_before_the_release_the_browser_outputs_removal_and_the_report(w, monkeypatch):
    """(Item 5) When the browser output is removed and when the end is reported, the record is gone from the journal
    and the checkout's fence lifted."""
    seen = []
    real_remove, real_call = w.node._remove_browser_output, w.node._call

    def remove(rid, out):
        seen.append(("remove", w.journal_ids(), w.node.groups.blocked(w.work), out))
        return real_remove(rid, out)

    def call(method, path, **kw):
        if kw.get("json", {}).get("state") == "ended":
            seen.append(("report", w.journal_ids(), w.node.groups.blocked(w.work)))
        return real_call(method, path, **kw)
    monkeypatch.setattr(w.node, "_remove_browser_output", remove)
    monkeypatch.setattr(w.node, "_call", call)
    started(w, "r1", "out x")
    w.node.running["r1"].sup.browser_out = "marker"
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert seen == [("remove", [], False, "marker"), ("report", [], False)]


def test_c3_2c_a_a_proof_whose_record_removal_fails_keeps_everything_until_it_succeeds(w, monkeypatch):
    """(A6) The proof taken, the journal's removal fails: nothing is released (the record stays, the checkout fenced,
    no report); asked again, it succeeds, and only then is the run released and reported."""
    journal = w.node.run_sup.journal
    real = journal.remove
    fails = [1]

    def remove(launch_id, unlink=True):
        if fails:
            fails.pop()
            raise OSError(5, "a removal that failed")
        return real(launch_id, unlink)
    monkeypatch.setattr(journal, "remove", remove)
    sr = started(w, "r1", "out x")
    assert wait_for(lambda: fails == [] and sr.retry_at > float("-inf"))
    w.node.tick()
    assert w.hub.ended("r1") == [] and sr.state != node_runs.RELEASED and w.journal_ids() == [sr.attempt]
    assert w.node.groups.blocked(w.work)
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.journal_ids() == []


def lose_contact_once(w):
    """At the next launch's admission (after its commit): contact lost, once."""
    def hook(la):
        w.at.clear()
        w.node.last_contact = w.node.clock() - 10 * node_mod.SELF_STOP_SECONDS
    w.at["admitted"] = hook


def withdraw_once(w, rid):
    """At the next launch's admission (after its commit): the hub withdraws the assignment, once."""
    def hook(la):
        w.at.clear()
        w.hub.runs.pop(rid)
    w.at["admitted"] = hook


def test_c3_2c_a_a_launch_withdrawn_after_its_commit_starts_nothing_and_stays_owned(w):
    """(A6) Contact lost while the launch is under way, after its record is committed: the GO boundary keeps GO closed,
    no CLI runs; the record stays, owned (parked) and fenced, until its supervisor's never-started proof releases it.
    (Sol's review of 6120165, finding 1) Without the hub's word that is no withdrawal: nothing is reported, the empty
    run log goes, and once contact is back the run starts again and completes."""
    lose_contact_once(w)
    w.hub.assign("r1", "out ran")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.launch.outcome == shimlaunch.WITHDRAWN and sr.retry and "r1" not in w.node.running
    assert sr.launch.handle.cli_pid is None
    w.node.last_contact = w.node.clock()
    assert w.tick_until(lambda: "r1" not in w.node.sup_parked)
    assert [b for _r, b in w.hub.tried if b["state"] == "ended"] == [], "not reported"
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1")[0]["exit_code"] == 0 and w.log("r1") == b"ran\n" and w.journal_ids() == []


def test_sol_6120165_1_a_failed_read_at_go_keeps_go_closed_and_the_run_starts_again(w, monkeypatch):
    """(Sol's review of 6120165, finding 1) The GO boundary's read of the assignment fails once: GO stays closed (no
    CLI), but that is no withdrawal. Released on its proof, unreported; the hub's next listing still assigns the run,
    which starts again and completes."""
    real = w.node._call
    failed = []

    def call(method, path, **kw):
        if path == "/api/nodes/assignments" and w.node.sup_parked == {} and "r1" not in w.node.running \
                and w.seen and not failed:
            failed.append(path)
            raise httpx.ConnectError("hub unreachable for a moment")
        return real(method, path, **kw)
    monkeypatch.setattr(w.node, "_call", call)
    w.hub.assign("r1", "out ran")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert failed and sr is not None and sr.launch.outcome == shimlaunch.WITHDRAWN and sr.retry
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") == [{"state": "ended", "exit_code": 0, "checkout": node_mod.checkout_state(w.work)}]
    assert w.log("r1") == b"ran\n"


def test_c3_2c_a_shutdown_waits_for_parked_and_running_attempts_within_its_bounds(w):
    """(Item 6, A3) Shutdown with a running attempt and a parked one: both stopped by command and proved within the
    shutdown's budgets, both reported; then a supervisor that never proves: the shutdown still returns within its
    bounds, reports nothing for it, and its record stays in the journal for the next start."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    withdraw_once(w, "r2")
    w.hub.assign("r2", "out ran")
    w.node.tick()
    parked = w.node.sup_parked["r2"]
    shut_down(w.node)
    assert sr.state == parked.state == node_runs.RELEASED
    assert w.hub.ended("r1") and w.hub.ended("r2") and w.journal_ids() == []


def test_c3_2c_a_shutdown_watches_a_parked_attempt_past_its_grace(w, monkeypatch):
    """(A3, A9: parked ownership) A parked attempt whose proof lands after the shutdown's grace but inside its post-KILL
    window is still released and reported by that shutdown: the window watches parked attempts as it watches runs."""
    withdraw_once(w, "r2")
    w.hub.assign("r2", "out ran")
    w.node.tick()
    parked = w.node.sup_parked["r2"]
    # (C3-2c-b-2, P0-7) deterministic, not timed: the proof is held until the grace is over (its KILL pass begins),
    # and the window is made long enough that only its own end, never the clock, decides; that the WINDOW released it
    # (not the shutdown's last steps, P0-6) is read where `report_stopped` begins
    after_grace = threading.Event()
    real = shimchild.read_proof

    def held(snap):
        if snap.marker == parked.launch.handle.marker:
            after_grace.wait(30)
        return real(snap)
    monkeypatch.setattr(node_runs.shimchild, "read_proof", held)
    monkeypatch.setattr(node_mod, "POST_KILL_SECONDS", 30.0)
    real_kill, real_report = w.node.kill_runs, w.node.report_stopped
    at_report: list = []

    def kill_runs():
        after_grace.set()
        return real_kill()

    def report_stopped():
        at_report.append(parked.state)
        return real_report()
    monkeypatch.setattr(w.node, "kill_runs", kill_runs)
    monkeypatch.setattr(w.node, "report_stopped", report_stopped)
    shut_down(w.node)
    assert at_report == [node_runs.RELEASED], "released within the post-KILL window, before the reports"
    assert parked.state == node_runs.RELEASED and w.hub.ended("r2") == [
        {"state": "ended", "error": node_runs.STOPPED_BEFORE_GO}]


def test_c3_2c_a_shutdown_with_an_unprovable_run_is_bounded_and_keeps_its_record(worlds, monkeypatch):
    w = worlds()
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    stuck = threading.Event()
    monkeypatch.setattr(node_runs.shimchild, "read_proof", lambda snap: stuck.wait(60) or None)
    t0 = time.monotonic()
    try:
        shut_down(w.node)
        took = time.monotonic() - t0
    finally:
        stuck.set()
    assert took < 1 + 1 + node_mod.POST_KILL_SECONDS + node_runs.OWNER_JOIN_SECONDS + 2, took
    assert w.hub.ended("r1") == [] and w.journal_ids() == [sr.attempt]
    assert json.loads((w.log_dir / node_mod.STATE_FILE).read_text()) == {}


# ---------------------------------------------------------------- Sol's review of 859f45b


def test_sol1_a_fast_exit_racing_its_acceptance_has_one_owner_one_release_one_report(w, monkeypatch):
    """(Finding 1) The CLI exits and its supervisor proves it gone WHILE the loop is still in `accept()` (the run owner
    already running, from an earlier run). The run owner leaves the attempt alone until it is handed over, so the start
    is accepted, then proved, released and reported ONCE, with its exit code; nothing is parked.

    (The mutation rows on 77df2cc) Since af67bf6 the ended report is the attempt's disposition, made durable by its
    proof: an owner that took the attempt during `accept` would still send this same ended body (attached, its exit
    code and checkout), while the start itself is refused at acceptance (no `running`). So what is pinned is the START:
    accepted (`running`), THEN released once. And not timed: `accept` returns only once the run owner has taken
    STEPS full steps since its supervisor was over with nothing of this attempt in flight (no proof job, no result, no
    lift), so an owner that touches it has done so by then."""
    started(w, "r0", "out first")
    assert w.tick_until(lambda: w.hub.ended("r0"))
    steps = [0]
    real_step = node_runs.RunOwner.step

    def counted(self):
        real_step(self)
        steps[0] += 1       # (the owner's thread only: one writer)
    monkeypatch.setattr(node_runs.RunOwner, "step", counted)
    real = shimlaunch.Launch.accept
    STEPS = 5

    def late(self, groups, pause=None):
        assert wait_for(lambda: self.handle.shim_poll() is not None), "its supervisor is over before the accept"
        sr = w.node.running["r1"].sup      # (stored before `accept`: A1)
        mark, end = steps[0], time.monotonic() + 30
        while time.monotonic() < end:
            if sr.job is not None or sr.result is not None or sr.lift_owed:
                mark = steps[0]
            elif steps[0] >= mark + STEPS:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("the run owner did not step")
        return real(self, groups, pause)
    monkeypatch.setattr(shimlaunch.Launch, "accept", late)
    w.hub.assign("r1", "out x exit 2")
    assert w.tick_until(lambda: w.hub.ended("r1"))
    for _ in range(10):
        w.node.tick()
        time.sleep(0.05)
    assert [b["state"] for r, b in w.hub.reports if r == "r1"] == ["running", "ended"], \
        "accepted (running), then released and reported once"
    assert w.hub.ended("r1") == [{"state": "ended", "exit_code": 2, "checkout": node_mod.checkout_state(w.work)}]
    assert w.node.sup_parked == {} and w.journal_ids() == []


def test_sol2_a_stop_request_is_checked_and_written_under_the_attempts_lock(w):
    """(Finding 2) `ask` checks and writes the stop request in one hold of the attempt's lock: a "terminate" asked while
    another thread holds it waits, and a "kill" written meanwhile is never overwritten by it."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    with sr._lock:
        t = threading.Thread(target=lambda: sr.ask("terminate", "the owner's deadline"), daemon=True)
        t.start()
        t.join(0.2)
        assert t.is_alive(), "the check and the write wait for the attempt's lock"
        sr.want, sr.why = "kill", "the hub's kill"
    t.join(5)
    assert sr.wanted() == "kill" and sr.view()["state"] in (node_runs.RUNNING, node_runs.STOPPING)
    assert w.tick_until(lambda: w.hub.ended("r1"))


@pytest.mark.parametrize("how", ["withdrawn", "stopped"])
def test_sol3_an_assignment_withdrawn_or_stopped_before_go_starts_no_cli(w, how):
    """(Finding 3) The hub withdraws the assignment, or asks it stopped, after the node fetched it and while its launch
    is under way (after the record's commit): the GO boundary reads the assignment again and withdraws, so no CLI runs;
    the record stays owned until its never-started proof; then the run is reported ended, stopped before start."""
    def hub_side(la):
        if how == "withdrawn":
            w.hub.runs.pop("r1")
        else:
            w.hub.runs["r1"]["stop"] = "terminate"
    w.at["admitted"] = hub_side
    w.hub.assign("r1", "out ran")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.launch.outcome == shimlaunch.WITHDRAWN and "r1" not in w.node.running
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") == [{"state": "ended", "error": node_runs.STOPPED_BEFORE_GO}]
    assert w.log("r1") == b"" and w.journal_ids() == []


def test_sol4_a_supervisor_that_never_ends_is_held_visibly_at_its_bound_then_released_by_a_late_proof(worlds):
    """(Finding 4) A stop whose supervisor never ends (paused, its command channel closed: CLOSED) is not left stopping
    for ever: at its proof bound it is HELD, visibly (the node's word and its checkout's fence say so), its fence and
    its record kept, nothing reported. A proof that comes later (the supervisor continued) still releases it."""
    w = worlds(seam_kw={"proof_seconds": 1.0})
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    assert wait_for(lambda: sr.launch.handle.cli_pid is not None)
    h = sr.launch.handle
    h._kill_shim(signal.SIGSTOP)
    try:
        h.close_commands()
        w.hub.runs["r1"]["stop"] = "terminate"
        assert w.tick_until(lambda: sr.state == node_runs.HELD), sr.view()
        assert sr.closed and sr.view()["reason"] == node_runs.EXPIRED.format(seconds=1.0)
        assert [v["state"] for v in w.node.run_ownership()] == [node_runs.HELD]
        assert w.node.groups.blocked(w.work) and w.journal_ids() == [sr.attempt] and w.hub.ended("r1") == []
        assert "not proved gone" in w.node._held_checkouts()[0]["reason"]
    finally:
        h._kill_shim(signal.SIGCONT)
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.journal_ids() == [] and not w.node.groups.blocked(w.work)


def test_sol4_a_proof_worker_that_cannot_start_is_asked_again(w, monkeypatch):
    """(Finding 4) The proof worker's thread fails to start: nothing stays outstanding, the proof is asked again, and
    the run is released and reported."""
    import types
    real = threading.Thread
    failed = []

    class Thread(real):
        def start(self):
            if self.name == "node-run-proof" and not failed:
                failed.append(self.name)
                raise RuntimeError("can't start new thread")
            return super().start()
    monkeypatch.setattr(node_runs, "threading", types.SimpleNamespace(
        Thread=Thread, Lock=threading.Lock, current_thread=threading.current_thread))
    started(w, "r1", "out x")
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert failed == ["node-run-proof"] and w.journal_ids() == []


def test_sol5_an_admission_race_after_the_commit_waits_and_starts_again(w):
    """(Finding 5) Another group fences the checkout between the launch's first look and its admission (after its
    record's commit): no CLI. As main's refused spawn, the run WAITS (never reported); its attempt is owned until its
    proof, its empty run log removed; once the fence goes, the run starts again and completes."""
    blocker = ("run", "blocker")

    def fence(la):
        w.at.clear()
        w.node.groups.start(w.work, blocker, lambda: None)
        w.node.groups.stopping(blocker)
    w.at["committed"] = fence
    w.hub.assign("r1", "out again")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.launch.outcome == shimlaunch.REFUSED_AFTER_COMMIT and sr.retry
    assert w.tick_until(lambda: "r1" not in w.node.sup_parked)
    w.node.tick()
    assert w.hub.ended("r1") == [] and "r1" not in w.node.running and w.journal_ids() == []
    assert not (w.log_dir / "r1.log").exists(), "the refused attempt's empty run log is gone"
    w.node.groups.try_lift(blocker)
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1")[0]["exit_code"] == 0 and w.log("r1") == b"again\n"


def test_sol5_a_genuine_failure_after_the_commit_is_reported_only_after_its_release(w, monkeypatch):
    """(Finding 5, apart from the race) A launch that raises after its record's commit is a genuine failure: owned
    (parked) until its proof, and only then reported ended with its error; nothing starts again."""
    def boom(la):
        raise RuntimeError("a failure after the commit")
    w.at["admitted"] = boom
    seen = []
    real_call = w.node._call

    def call(method, path, **kw):
        if kw.get("json", {}).get("state") == "ended":
            seen.append(w.journal_ids())
        return real_call(method, path, **kw)
    monkeypatch.setattr(w.node, "_call", call)
    w.hub.assign("r1", "out never")
    w.node.tick()
    w.at.clear()
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") == [{"state": "ended", "error": "RuntimeError: a failure after the commit"}]
    assert seen == [[]], "reported only once its record was removed"


def test_sol6_the_running_report_says_go_was_confirmed_and_carries_no_pid(w):
    """(Finding 6) A supervised run's `running` report means GO was confirmed whole, not that its CLI exec'd: it carries
    no pid, even when the CLI's pid is already known (an exec outcome on the wire is 2c-b's)."""
    def known(la):
        la.handle.cli_pid = 4242
    w.at["handed"] = known
    started(w, "r1", "out x")
    # (C3-2c-b-2) and it names its hub attempt
    assert w.hub.reports[0] == ("r1", {"state": "running", "pid": None, "attempt": w.hub.attempts["r1"]})
    assert w.tick_until(lambda: w.hub.ended("r1"))


def test_sol7_the_run_owners_log_lines_carry_no_exception_text():
    """(Finding 7) node_runs.py logs no exception's message: no `log.exception`, and no log call is given an exception
    bound by an `except ... as` (only `hostlog.facts(e)` or a type name)."""
    tree = ast.parse((ROOT / "agent_comms" / "node_runs.py").read_text())
    bound = {n.name for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler) and n.name}
    bad = []
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                and n.func.value.id == "log"):
            if n.func.attr == "exception":
                bad.append((n.lineno, "exception"))
            bad += [(n.lineno, a.id) for a in n.args if isinstance(a, ast.Name) and a.id in bound]
    assert bound and bad == [], bad


# ---------------------------------------------------------------- Sol's review of 6120165


def _threads(monkeypatch, fail: set | None = None, always: bool = False) -> list:
    """node_runs' threads through a stand-in module: each start recorded by name; a name in `fail` fails ONCE (every
    time while `always`, until the test empties `fail`)."""
    import types
    real = threading.Thread
    starts: list = []

    class Thread(real):
        def start(self):
            if fail and self.name in fail:
                if not always:
                    fail.discard(self.name)
                raise RuntimeError("can't start new thread")
            starts.append(self.name)
            return super().start()
    monkeypatch.setattr(node_runs, "threading", types.SimpleNamespace(
        Thread=Thread, Lock=threading.Lock, current_thread=threading.current_thread))
    return starts


def test_sol_6120165_2_a_run_owner_that_cannot_start_lets_no_cli_run_and_the_run_stays_retryable(w, monkeypatch):
    """(Sol's review of 6120165, finding 2; of b61c43c, finding 1; apart from the proof worker's pin) The run owner's
    thread (`node-runs`) fails to start, on every try: GO stays closed (no CLI ever runs without the owner of its
    deadlines), nothing is handed to the ordinary spawn-failure handler (no `ended`), and the attempt stays owned. Once
    the owner can start, the attempt is proved and released unreported, and the run starts again and completes once."""
    fail = {"node-runs"}
    starts = _threads(monkeypatch, fail, always=True)
    w.hub.assign("r1", "out x exit 3")
    for _ in range(3):
        w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.retry and sr.launch.outcome == shimlaunch.WITHDRAWN and "r1" not in w.node.running
    assert sr.launch.handle.cli_pid is None and w.log("r1") == b"" and w.journal_ids() == [sr.attempt]
    assert w.hub.ended("r1") == [] and "node-runs" not in starts
    fail.clear()
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert starts.count("node-runs") == 1
    assert w.hub.ended("r1") == [{"state": "ended", "exit_code": 3, "checkout": node_mod.checkout_state(w.work)}]


_AFFIRMED = {"run_attempts": 1}     # (the hub's word that it speaks the protocol: C3-2c-c part 2's `Node.affirms`)


@pytest.mark.parametrize("body", [_AFFIRMED, _AFFIRMED | {"runs": "r1"}, _AFFIRMED | {"runs": 7}, "the listing",
                                  _AFFIRMED | {"runs": [{"run_id": "r1", "state": "assigned"}] * 2},
                                  _AFFIRMED | {"runs": [{"run_id": "r1", "state": 7}]}, _AFFIRMED | {"runs": [{}]},
                                  _AFFIRMED | {"runs": ["r1"]}, _AFFIRMED | {"runs": [{"run_id": 7, "state": "assigned"}]}],
                         ids=["no-runs", "runs-not-a-list", "runs-a-number", "not-an-object", "listed-twice",
                              "state-not-text", "entry-without-run-id", "entry-not-an-object", "run-id-not-text"])
def test_sol_b61c43c_2_a_malformed_listing_at_go_is_no_withdrawal(w, monkeypatch, body):
    """(Sol's review of b61c43c, finding 2) The GO boundary's read answers with a listing that is not well-formed: it is
    not the hub's word. GO stays closed, the attempt is released on its proof unreported, and the run starts again on a
    well-formed listing and completes. (Restated after C3-2c-c part 2's dcfe0d0: each dict body carries the hub's
    affirmation of the protocol, so the listing's own checks decide, not the missing affirmation before them.)"""
    real = w.node._call
    sent = []

    def call(method, path, **kw):
        if path == "/api/nodes/assignments" and w.seen and not sent:
            sent.append(path)
            return body
        return real(method, path, **kw)
    monkeypatch.setattr(w.node, "_call", call)
    w.hub.assign("r1", "out ran")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sent and sr is not None and sr.retry and sr.launch.outcome == shimlaunch.WITHDRAWN
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") == [{"state": "ended", "exit_code": 0, "checkout": node_mod.checkout_state(w.work)}]


def test_sol_6120165_3_one_snapshot_has_each_launch_once_across_a_refused_acceptance(w, monkeypatch):
    """(Finding 3) A refused acceptance moves the attempt from `running` to `sup_parked`; whoever reads the attempts at
    any point of that move sees it once (the ONE published snapshot), and it is then released and reported once."""
    seen: list = []

    class Watching(dict):
        def __setitem__(self, k, v):
            super().__setitem__(k, v)
            seen.append([sr.run_id for sr in w.node.sup_attempts()])
    w.node.sup_parked = Watching()
    monkeypatch.setattr(shimlaunch.Launch, "accept", lambda self, groups, pause=None: False)
    w.hub.assign("r1", "out x")
    w.node.tick()
    assert seen == [["r1"]], seen
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended_uncoded("r1") == [{"state": "ended", "error": "its supervised start was refused at acceptance"}]


@pytest.mark.parametrize("end", ["released", "held"])
def test_sol_6120165_4_a_terminal_transition_starts_no_further_proof_worker(w, monkeypatch, end):
    """(Finding 4) Once its result makes an attempt RELEASED (a parked one) or finally HELD (no proof can come), the run
    owner starts no further proof worker for it: one proof worker, however many steps follow."""
    starts = _threads(monkeypatch)
    if end == "released":
        withdraw_once(w, "r1")
        w.hub.assign("r1", "out never")
        w.node.tick()
        assert w.tick_until(lambda: w.hub.ended("r1"))
    else:
        monkeypatch.setattr(node_runs.shimchild, "read_proof", lambda snap: shimchild.ProofRead(snap, "lost", None))
        sr = started(w, "r1", "out x")
        assert wait_for(lambda: sr.state == node_runs.HELD and sr.final)
    time.sleep(10 * node_runs.STEP_SECONDS)
    assert starts.count("node-run-proof") == 1, starts


def test_sol_6120165_5_a_failed_running_report_is_said_by_type_only(w, caplog):
    """(Finding 5) The supervised `running` report fails with a distinctive text: the node says it by type only (no
    message, no traceback), and the run goes on to its end."""
    import logging
    caplog.set_level(logging.INFO, logger="agent_comms")
    w.hub.fail_running = True
    started(w, "r1", "out x")
    w.hub.fail_running = False
    assert wait_for(lambda: any("as running" in r.getMessage() for r in caplog.records))
    said = [r for r in caplog.records if "as running" in r.getMessage()]
    assert len(said) == 1 and said[0].levelno == logging.WARNING and "ConnectError" in said[0].getMessage()
    # (hostlog keeps a traceback as the record's `exc_text`, rendered by its writer: none here, on any line)
    assert all("SECRET-RUNNING-TEXT" not in r.getMessage() and r.exc_info is None and not getattr(r, "exc_text", None)
               for r in caplog.records), [(r.getMessage(), getattr(r, "exc_text", None)) for r in caplog.records]
    assert w.tick_until(lambda: w.hub.ended("r1"))


# ---------------------------------------------------------------- C3-2c-b, Part 0 (the review of #149)


def _owner_threads() -> list:
    return [t for t in threading.enumerate() if t.name == "node-runs" and t.is_alive()]


def test_c3_2c_b_p0_1_a_run_owner_thread_that_died_is_replaced_by_one_owner(w, monkeypatch):
    """(P0-1; B3) The run owner's thread dies (its step raises out of its loop). The next start replaces it (liveness,
    not existence, decides): the next run is owned, completes and is reported once, and ONE `node-runs` thread runs."""
    started(w, "r0", "out first")
    assert w.tick_until(lambda: w.hub.ended("r0"))
    owner = w.node.run_owner
    first = owner.thread
    assert first is not None and first.is_alive()
    monkeypatch.setattr(threading, "excepthook", lambda args: None)     # (the planted death, not a test failure)
    real = w.node.sup_attempts
    died: list = []

    def dies():
        if not died:
            died.append(threading.current_thread().name)
            raise RuntimeError("the owner's step raised out of its loop")
        return real()
    monkeypatch.setattr(w.node, "sup_attempts", dies)
    assert wait_for(lambda: not first.is_alive()) and died == ["node-runs"]
    w.hub.assign("r1", "out x exit 3")
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") == [{"state": "ended", "exit_code": 3, "checkout": node_mod.checkout_state(w.work)}]
    assert owner.thread is not first and _owner_threads() == [owner.thread]


def test_c3_2c_b_p0_1_no_go_while_the_run_owners_thread_is_not_alive(w, monkeypatch):
    """(P0-1) The owner's thread starts but is dead by the GO boundary (it exits at once): GO stays closed as without
    an owner (no CLI, parked with `retry`, nothing reported); once an owner runs, the attempt is released unreported and
    the run starts again and completes once."""
    owner = w.node.run_owner
    real_loop, real_start = owner._owner_loop, owner.start
    dying = [True]

    def start_then_die():
        real_start()
        if dying and owner.thread is not None:
            owner.thread.join(5)        # (dead, deterministically, before anything looks at it)
    monkeypatch.setattr(owner, "_owner_loop", lambda: None if dying else real_loop())
    monkeypatch.setattr(owner, "start", start_then_die)
    w.hub.assign("r1", "out x exit 3")
    for _ in range(3):
        w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and sr.retry and sr.launch.outcome == shimlaunch.WITHDRAWN and "r1" not in w.node.running
    assert sr.launch.handle.cli_pid is None and w.log("r1") == b"" and w.hub.ended("r1") == []
    dying.clear()
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended("r1") == [{"state": "ended", "exit_code": 3, "checkout": node_mod.checkout_state(w.work)}]
    assert _owner_threads() == [owner.thread]


@pytest.mark.parametrize("faults", [1, 2], ids=["once", "again-in-the-recovery"])
def test_c3_2c_b_p0_2_a_late_step_that_raises_leaves_the_attempt_owned_and_unreported(w, monkeypatch, caplog, faults):
    """(P0-2; B3) A step after the supervised launch returned (here: publishing the started attempt, before its
    acceptance) raises. Nothing reaches `Node._start`'s failure handler: no `ended` report and no browser output removed
    before the proof; the attempt keeps ONE owner (parked: never accepted), is released on its proof, and only then
    reported ended, once, with the failure's type and not its text. (Sol's review of 2079517, finding 2) `again-in-the-
    recovery`: the same fault strikes the recovery's publication too; still nothing reaches that handler, and the next
    pass publishes the parked owner."""
    import logging
    caplog.set_level(logging.INFO, logger="agent_comms")
    real = node_runs.publish
    raised: list = []

    def late(node):
        if ("r1" in node.running or "r1" in node.sup_parked) and len(raised) < faults:
            raised.append(1)
            raise RuntimeError("SECRET-LATE-TEXT")
        return real(node)
    monkeypatch.setattr(node_runs, "publish", late)
    seen = []
    real_call = w.node._call

    def call(method, path, **kw):
        if kw.get("json", {}).get("state") == "ended":
            seen.append(w.journal_ids())
        return real_call(method, path, **kw)
    monkeypatch.setattr(w.node, "_call", call)
    w.hub.assign("r1", f"hold {w.tmp / 'never'}")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert len(raised) == faults and sr is not None and not sr.accepting and "r1" not in w.node.running
    assert w.hub.ended("r1") == [] and w.journal_ids() == [sr.attempt]
    assert [s.run_id for s in w.node.sup_attempts()] == ["r1"]
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended_uncoded("r1") == [{"state": "ended",
                                          "error": "its supervised start failed after its launch (RuntimeError)"}]
    assert seen == [[]], "reported only once its record was removed"
    assert all("SECRET-LATE-TEXT" not in r.getMessage() for r in caplog.records)


def test_c3_2c_b_p0_3_the_shutdown_waits_its_grace_for_a_supervised_attempt_before_any_kill(w):
    """(P0-3; B3) Shutdown with a running supervised attempt that ends on TERM: the grace wait observes it still owned
    (not released) with only a terminate asked, and it is released within the grace: no KILL is ever asked of it."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    assert wait_for(lambda: sr.launch.handle.cli_pid is not None)
    seen = []
    real = w.node.sleep

    def sleep(s):
        seen.append((sr.view()["state"], sr.wanted()))
        real(s)
    w.node.sleep = sleep
    shut_down(w.node)
    assert any(state != node_runs.RELEASED and want == "term" for state, want in seen), seen
    assert sr.wanted() == "term" and sr.state == node_runs.RELEASED
    assert len(w.hub.ended("r1")) == 1 and w.hub.ended("r1")[0]["error"] == "node shut down"


def test_c3_2c_b_a_shutdown_reports_an_attempt_released_while_its_pipes_are_still_being_closed(w, monkeypatch):
    """(C3-2c-b: the lost report at shutdown, in 2c-a's code) The owner releases the attempt during the shutdown and is
    slow to close its supervisor's pipes: whatever saw it RELEASED (the grace wait, then `report_stopped`) finds it
    queued, so it is reported ended ONCE, "node shut down" with its leader's exit code, and only after its record's
    removal.

    (The mutation rows on 77df2cc) Since P0-6 the shutdown joins the run owner (`finish`, bounded by
    OWNER_JOIN_SECONDS) before that read, so a close shorter than the bound hides the order. The close is held, on an
    event, until the shutdown has returned: the join's bound passes with the owner still inside `_released`, and only
    an attempt queued BEFORE its pipes are closed is read.

    (C3-2c-b-3, P0-3) And the owner's arrival there is not left to the clock: the shutdown's `finish` (the join, then
    the one read of the queue) begins only once the owner is INSIDE that close, past every step `_released` takes
    before it (the test waits for it there), so the order alone decides what the read finds."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    assert wait_for(lambda: sr.launch.handle.cli_pid is not None)
    real = shimchild.ShimChild.close
    closing = threading.Event()
    let_close = threading.Event()

    def held(self):
        if self is sr.launch.handle:
            closing.set()
            let_close.wait(60)
        return real(self)
    monkeypatch.setattr(shimchild.ShimChild, "close", held)
    real_finish = w.node.run_owner.finish

    def finish(timeout=node_runs.OWNER_JOIN_SECONDS):
        assert closing.wait(60), "the owner reached the release's close before the shutdown's join and read"
        return real_finish(timeout)
    monkeypatch.setattr(w.node.run_owner, "finish", finish)
    seen = []
    real_call = w.node._call

    def call(method, path, **kw):
        if kw.get("json", {}).get("state") == "ended":
            seen.append(w.journal_ids())
        return real_call(method, path, **kw)
    monkeypatch.setattr(w.node, "_call", call)
    try:
        shut_down(w.node)
        assert closing.is_set(), "the owner was inside the close when the shutdown read its queue"
        assert sr.state == node_runs.RELEASED and isinstance(sr.exit_code, int)
        assert w.hub.ended("r1") == [{"state": "ended", "exit_code": sr.exit_code, "error": "node shut down",
                                      "checkout": node_mod.checkout_state(w.work)}]
        assert seen == [[]], "one report, after the record's removal"
    finally:
        let_close.set()
        t = w.node.run_owner.thread
        if t is not None:
            t.join(10)


def test_c3_2c_b_2_p0_5_a_refused_acceptance_whose_abandon_raises_is_parked_and_released(w, monkeypatch):
    """(P0-5) `accept` refuses, and `abandon` raises after its own `finally` made the launch ABANDONED: the owner is not
    taken as handed over (it is attached to an abandoned launch); it is parked, its writer let go of, released on its
    proof and reported once, never held at its bound."""
    monkeypatch.setattr(shimlaunch.Launch, "accept", lambda self, groups, pause=None: False)
    real = shimlaunch.abandon

    def abandon(groups, la):
        real(groups, la)
        raise RuntimeError("abandon raised after its own finally")
    monkeypatch.setattr(node_runs.shimlaunch, "abandon", abandon)
    w.hub.assign("r1", f"hold {w.tmp / 'never'}")
    w.node.tick()
    sr = w.node.sup_parked.get("r1")
    assert sr is not None and not sr.attached and "r1" not in w.node.running
    assert sr.launch.lifecycle == shimlaunch.Launch.ABANDONED
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert w.hub.ended_uncoded("r1") == [{"state": "ended",
                                  "error": "its supervised start failed after its launch (RuntimeError)"}]
    assert w.journal_ids() == [] and sr.state == node_runs.RELEASED


def test_c3_2c_b_2_p0_6_a_proof_landing_after_the_shutdowns_window_is_still_reported(w, monkeypatch):
    """(P0-6) The proof lands only once the shutdown ends the run owner (after its grace and its post-KILL window):
    the owner is ended and its last steps taken BEFORE the one final read of the queue, so the attempt is released,
    reported once ("node shut down") after its record's removal, never left queued and unread."""
    sr = started(w, "r1", f"hold {w.tmp / 'never'}")
    assert wait_for(lambda: sr.launch.handle.cli_pid is not None)
    gate = threading.Event()
    real_read = shimchild.read_proof
    monkeypatch.setattr(node_runs.shimchild, "read_proof", lambda snap: gate.wait(30) and real_read(snap))
    real_end = w.node.run_owner.end

    def end(timeout=node_runs.OWNER_JOIN_SECONDS):
        gate.set()
        return real_end(timeout)
    monkeypatch.setattr(w.node.run_owner, "end", end)
    seen = []
    real_call = w.node._call

    def call(method, path, **kw):
        if kw.get("json", {}).get("state") == "ended":
            seen.append(w.journal_ids())
        return real_call(method, path, **kw)
    monkeypatch.setattr(w.node, "_call", call)
    shut_down(w.node)
    assert sr.state == node_runs.RELEASED and len(w.hub.ended("r1")) == 1
    assert w.hub.ended("r1")[0]["error"] == "node shut down" and seen == [[]]


def test_c3_2c_b_a_launch_given_a_hub_attempt_commits_it_in_a_version_4_record_before_go(w):
    """(C3-2c-b, item 1 and B4; the foundation) A real supervised launch given the hub's attempt: its record, durable
    at the commit (before any GO), is version 4 with the run, this launch's id as its local attempt and the hub's
    attempt apart. Withdrawn at GO here (no CLI), it is released on its never-started proof and its record removed."""
    sup = w.node.run_sup
    hub_attempt = "a" * 32
    at = []
    w.at["committed"] = lambda la: at.append(sup.journal.get(la.launch_id))
    la = shimlaunch.launch(groups=w.node.groups, journal=sup.journal, owners=sup.owners, marker_dir=sup.marker_dir,
                           cwd=w.work, argv=[sys.executable, "-c", "pass"], env=dict(os.environ), kill_grace=1,
                           log=str(w.log_dir / "r1.shim.log"), stderr_log=str(w.tmp / "r1.out"), piped=False,
                           python=sup.python, go_timeout=WAIT, pause=w._pause, run="r1", hub_attempt=hub_attempt,
                           proceed=lambda la: False)
    (rec,) = at
    assert rec.version == shimjournal.HUB_RECORD_VERSION and rec.run == "r1" and rec.hub_attempt == hub_attempt
    assert rec.launch_id == la.launch_id != hub_attempt
    assert rec.to_json()["run"] == {"run_id": "r1", "attempt": la.launch_id, "hub_attempt": hub_attempt}
    assert la.outcome == shimlaunch.WITHDRAWN and la.handle.cli_pid is None
    assert wait_for(lambda: la.handle.shim_poll() is not None)
    read = shimchild.read_proof(la.handle.proof_snapshot())
    got = shimlaunch.release_if_abandoned(w.node.groups, sup.journal, sup.owners, la, evidence=read)
    assert got in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED) and w.journal_ids() == []
