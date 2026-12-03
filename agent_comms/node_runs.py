"""(Ownership C3-2c-a) A SUPERVISED dispatched run on the node, behind a test seam: DARK. DESIGN_NOTES "Ownership
C3-2c-a: a supervised dispatched run on the node (dark)" has the decisions, their pins and rows.

UNREACHABLE from production: the only way in is `Node(supervised_runs=RunSupervision(...))`, which no code under
agent_comms/ passes and no config key selects (tests/test_supervised_runs.py pins it). With it unset nothing here is
built or started, and every run path of the node is main's.

One supervised ATTEMPT of a run (`SupRun`) is started by `shimlaunch.launch(piped=False)` (the run log as the CLI's
merged stdout and stderr, the attempt's record in the node's ONE journal, its token in the node's shared registry) and
owned from before its `accept()` by the node's run owner (`RunOwner`), ONE lifecycle thread that:
- observes each attempt without blocking (`shim_poll`: a WNOHANG wait and a non-blocking pipe read);
- keeps its deadlines (its timeout, the node's lost hub contact, a leader that exited leaving members) on its own clock,
  so they progress while a hub call, a launch, a proof read or a report blocks the node's loop;
- stops it ONLY by command to its own supervisor (`ShimChild.try_command`: never a wait, never a number): TERM, then KILL
  once the node's kill grace has passed since the TERM was queued (or at once when the hub asked for a kill). The
  supervisor's own clock decides when that KILL can land (never before its first TERM + the grace);
- once the supervisor is over, hands the proof to a worker (`node-run-proof`: the marker read, then the record's
  durable removal, `shimlaunch.remove_record`, or for a launch that never reached its receiver
  `shimlaunch.release_if_abandoned`), and LIFTS the fence itself (`shimlaunch.lift`, never waiting);
- publishes each released attempt to the node's loop (`done`), which only then removes its browser output and reports
  it ended (`reap`).
An attempt is RUNNING, STOPPING (fenced, being stopped or proved), HELD (no proof can come: its checkout stays held for
the life of this node process; its record stays for the next start's restore) or RELEASED. Its exit code (the leader's
observed one) is kept apart from that ownership.

Locks: none of its own. Its threads coordinate by attribute writes and one queue; every lock they take is an existing
host lock (the registry's, a launch's, a handle's), held for memory steps or a non-blocking syscall, except the proof
worker's (the launch's lock across the journal's sync, as every release worker does).
"""
from __future__ import annotations

import dataclasses
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from . import hostlog, node_groups, shimchild, shimlaunch

log = hostlog.get("agent_comms.node_runs")

RUNNING, STOPPING, HELD, RELEASED = "running", "stopping", "held", "released"
STEP_SECONDS = 0.05         # the run owner's cadence (wall time)
RETRY_SECONDS = 1.0         # a proof or a removal that did not complete is asked again after this (node clock)
OWNER_JOIN_SECONDS = 2.0    # the bound on joining the run owner at the node's shutdown

# Why an attempt stays held, in a person's words (fixed texts: nothing of a message or an exception)
LOST = "its supervisor ended without proving its process group gone"
UNKNOWN_EXIT = "its supervisor's exit could not be observed"
STOPPED_BEFORE_GO = "stopped before start (its supervised launch was withdrawn before GO)"


@dataclass
class RunSupervision:
    """THE seam (test-only). Unset parts are the node's own, at its ONE supervision state (`resolve`)."""
    journal: Any = None
    owners: Any = None
    marker_dir: str | None = None
    python: str | None = None
    go_timeout: float = 5.0
    test_gate: str | None = None
    pause: Callable[[str, Any], None] | None = None    # shimlaunch.launch's test-only pauses
    refusal: str | None = None


def resolve(seam: RunSupervision, state: Any, sessions: Any = None) -> RunSupervision:
    """The seam's parts: the hosted sessions' journal and marker directory when they are supervised (one supervision
    state per node), else the node's state's own (`shimlaunch.node_supervision_parts`, the switch's one location);
    always an `Owners` of its own (the sessions' sweep never takes a run's launch). A refusal refuses every supervised
    start (said in its report), never an unsupervised one."""
    journal, marker, refusal = seam.journal, seam.marker_dir, seam.refusal
    if journal is None or marker is None:
        if sessions is not None:
            journal, marker, refusal = sessions.journal, sessions.marker_dir, refusal or sessions.refusal
        else:
            journal, _owners, marker, why = shimlaunch.node_supervision_parts(state, seam.python)
            refusal = refusal or why
    return dataclasses.replace(seam, journal=journal, marker_dir=marker or "", refusal=refusal,
                               owners=seam.owners if seam.owners is not None else shimlaunch.Owners())


class SupRun:
    """ONE supervised attempt of a dispatched run (attempt id: its launch id). The run owner's thread writes everything
    but `want`/`why`, which the node's loop asks through `ask` (a stop only ever escalates)."""

    def __init__(self, run_id: str, launch: Any, grace: float, timeout: float, started: float, *, attached: bool,
                 error: str | None = None, browser_out: str | None = None, cwd: str | None = None):
        self.run_id, self.launch, self.attempt = run_id, launch, launch.launch_id
        self.grace, self.timeout, self.started = grace, timeout, started
        self.attached = attached        # accepted by its receiver (else parked: a launch that never reached it)
        self.error = error              # (parked) the ended report's error once released; None: reported as stopped
        self.browser_out, self.cwd = browser_out, cwd
        self.state = RUNNING if attached else STOPPING
        self.reason: str | None = None
        self.want: str | None = None    # None, "term" or "kill": a stop asked
        self.why: str | None = None
        self.term_at: float | None = None   # when its TERM command was queued (the node's clock)
        self.term_queued = self.kill_queued = self.closed = False
        self.exit_code: int | None = None   # the leader's, as observed (outcome), apart from `state` (ownership)
        self.job: threading.Thread | None = None
        self.result: tuple | None = None    # the proof worker's answer
        self.retry_at = float("-inf")
        self.lift_owed = False
        self.commands = launch.handle.commands if launch.handle is not None else None

    def ask(self, how: str, why: str) -> None:
        """A stop: "terminate" (TERM) or "kill" (TERM, then KILL at once: the supervisor holds it to its grace)."""
        if how == "kill":
            self.want = "kill"
        elif self.want is None:
            self.want = "term"
        if self.why is None:
            self.why = why

    def view(self) -> dict:
        """The node's word on this attempt (memory only): the run, its attempt, stopping/held/released and why, and its
        exit code apart."""
        return {"run": self.run_id, "attempt": self.attempt, "state": self.state, "reason": self.reason,
                "exit_code": self.exit_code}


class RunOwner:
    """The node's run owner: ONE lifecycle thread (`node-runs`) stepping every supervised attempt (`step`)."""

    def __init__(self, node: Any):
        self.node = node
        self.done: queue.SimpleQueue = queue.SimpleQueue()     # released attempts, for the node's loop to report
        self.thread: threading.Thread | None = None
        self.ended = False

    def start(self) -> None:
        if self.thread is None and not self.ended:
            self.thread = threading.Thread(target=self._owner_loop, name="node-runs", daemon=True)
            self.thread.start()

    def end(self, timeout: float = OWNER_JOIN_SECONDS) -> None:
        """Asked to end, and joined within `timeout` (a daemon: it cannot keep the process alive)."""
        self.ended = True
        t = self.thread
        if t is not None and t is not threading.current_thread():
            t.join(max(0.0, timeout))

    def _owner_loop(self) -> None:
        """(The `node-runs` thread) A lifecycle thread: it never waits for the log writer, makes no hub call and no
        file read; its one wait is its own cadence."""
        with hostlog.enqueue_only():
            while not self.ended:
                self.step()
                time.sleep(STEP_SECONDS)

    def step(self) -> None:
        for sr in self.node.sup_attempts():
            try:
                self._step(sr, self.node.clock())
            except Exception:
                log.exception("run %s: its supervised attempt could not take a step; the next one tries again",
                              sr.run_id)

    def _step(self, sr: SupRun, now: float) -> None:
        if sr.state == RELEASED:
            return
        if sr.result is not None:
            self._take(sr, now)
        if sr.lift_owed:
            self._lift(sr)
            return
        la, h = sr.launch, sr.launch.handle
        status = h.shim_poll()          # (non-blocking: a WNOHANG wait, a non-blocking pipe read)
        leader = h.leader_code
        if sr.attached and sr.state != HELD:
            if leader is not None and sr.exit_code is None:
                sr.exit_code = leader       # (A6: the observed exit code is kept, whatever the cleanup)
            if sr.want is None:
                if now - sr.started >= sr.timeout:
                    sr.ask("terminate", "its timeout")
                elif self.node.lost_contact(now):
                    sr.ask("terminate", "no hub contact")
                elif leader is not None and status is None:
                    sr.ask("terminate", "its leader exited leaving members of its group")     # (A6: cleanup starts)
            if sr.state == RUNNING and (sr.want is not None or status is not None or leader is not None):
                # fenced BEFORE any command (nothing starts in its checkout until the proof), the registry only tried
                if self.node.groups.try_stopping(la.token) == node_groups.Groups.BUSY:
                    return
                sr.state = STOPPING
            if sr.want is not None and status is None and not sr.closed:
                self._command(sr, now)
        if status is None or sr.state == HELD or sr.job is not None or now < sr.retry_at:
            return
        # The supervisor is over: its proof, never on this thread (a worker reads the marker and removes the record)
        if status == shimchild.STATUS_UNKNOWN:
            self._hold(sr, UNKNOWN_EXIT)
            return
        evidence = shimlaunch.REFUSED_EVIDENCE if h.refused() else None
        snap = None if evidence is not None else h.proof_snapshot()
        sr.job = threading.Thread(target=self._proof_job, args=(sr, evidence, snap), name="node-run-proof",
                                  daemon=True)
        sr.job.start()

    def _command(self, sr: SupRun, now: float) -> None:
        """One command, through the capability alone (`ShimCommands`: never a wait, never a number). PENDING
        (backpressure, or the command lock held): asked again on the next step. CLOSED: no command is sent again; the
        supervisor's end is observed and proved (or held) like any other."""
        if not sr.term_queued:
            got = sr.commands.term()
            if got == shimchild.QUEUED:
                sr.term_queued, sr.term_at = True, now
            elif got == shimchild.CLOSED:
                sr.closed = True
            return
        if not sr.kill_queued and (sr.want == "kill" or now - sr.term_at >= sr.grace):
            got = sr.commands.kill()        # (queued once: the supervisor alone repeats KILL)
            if got == shimchild.QUEUED:
                sr.kill_queued = True
            elif got == shimchild.CLOSED:
                sr.closed = True

    def _proof_job(self, sr: SupRun, evidence: Any, snap: Any) -> None:
        """(The `node-run-proof` thread, one per attempt at a time) The marker read, then the durable removal: the
        record's (an attached attempt: `remove_record`, the fence kept for the owner's `lift`), or the whole release (a
        parked one: `release_if_abandoned`). Decides nothing else; its answer is the owner's to apply."""
        with hostlog.enqueue_only():
            try:
                if evidence is None:
                    read = shimchild.read_proof(snap) if snap is not None else None
                    if read is None or read.kind != "empty":
                        sr.result = ("lost", None)
                        return
                    evidence = read
                sup = self.node.run_sup
                fn = shimlaunch.remove_record if sr.attached else shimlaunch.release_if_abandoned
                sr.result = ("answer", fn(self.node.groups, sup.journal, sup.owners, sr.launch, evidence=evidence))
            except Exception as e:
                sr.result = ("failed", type(e).__name__)

    def _take(self, sr: SupRun, now: float) -> None:
        if sr.job is not None and sr.job.is_alive():
            return
        kind, answer = sr.result
        sr.result, sr.job = None, None
        if kind == "lost":
            self._hold(sr, LOST)
        elif kind == "answer" and answer == shimlaunch.REMOVED:
            sr.lift_owed = True     # (the record durably gone, the fence kept: lifted by this thread, never waiting)
        elif kind == "answer" and answer in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED):
            self._released(sr)
        else:
            sr.retry_at = now + RETRY_SECONDS   # (no proof taken, or the record's removal failed: asked again)

    def _lift(self, sr: SupRun) -> None:
        got = shimlaunch.lift(self.node.groups, self.node.run_sup.owners, sr.launch)
        if got in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED):
            sr.lift_owed = False
            self._released(sr)
        # (BUSY: a lock was held; asked again on the next step)

    def _released(self, sr: SupRun) -> None:
        h = sr.launch.handle
        if sr.exit_code is None and h is not None:
            sr.exit_code = h.leader_code        # (the proof's marker carries it when no LEADER_EXIT came)
        sr.state = RELEASED
        try:
            if h is not None:
                h.close()       # (its supervisor is over: its pipes)
        except Exception:
            pass
        self.done.put(sr)

    def _hold(self, sr: SupRun, why: str) -> None:
        sr.state, sr.reason = HELD, why
        log.warning("run %s: its supervised process group could not be proved gone: its checkout stays held for the "
                    "life of this node process, and its record for the next start (attempt %s)", sr.run_id,
                    sr.attempt)


# ---------------------------------------------------------------- the node's side (its loop thread)

def start(node: Any, r: dict, argv: list[str], env: dict[str, str], cwd: str, browser_out: str | None) -> None:
    """(The node's loop) One run's supervised start, in place of main's spawn. Called with the run's checks done and its
    browser output made; it reports, waits or keeps exactly as main's start would, except that what a launch left
    (anything committed and not started) stays owned and is reported only once released."""
    from .node import _Local
    rid = r["run_id"]
    grace, timeout = float(r.get("kill_grace_seconds") or 10), float(r.get("timeout_seconds") or 1800)
    sup = node.run_sup
    if sup.refusal is not None:
        node._remove_browser_output(rid, browser_out)
        node._report(rid, "ended", error=f"supervised runs are refused on this node: {sup.refusal}"[:300])
        return
    before = {la.launch_id for la in sup.owners.parked()}
    try:
        la = shimlaunch.launch(
            groups=node.groups, journal=sup.journal, owners=sup.owners, marker_dir=sup.marker_dir, cwd=cwd, argv=argv,
            env=env, kill_grace=grace, log=str(node.log_dir / f"{rid}.shim.log"),
            stderr_log=str(node.log_dir / f"{rid}.log"), piped=False, python=sup.python, go_timeout=sup.go_timeout,
            test_gate=sup.test_gate, pause=sup.pause, run=rid,
            proceed=lambda _la: not node.lost_contact(node.clock()))     # (a confirmed withdrawal: no GO, no CLI)
    except BaseException as e:
        left = [la for la in sup.owners.parked() if la.launch_id not in before]
        if left:        # (b): committed and fenced, the writer closed: owned until its proof, reported after
            _park(node, SupRun(rid, left[0], grace, timeout, node.clock(), attached=False, browser_out=browser_out,
                               cwd=cwd, error=f"{type(e).__name__}: {e}"[:300]))
        if not isinstance(e, Exception):
            raise
        log.warning("could not start run %s: %s", rid, hostlog.facts(e))
        if not left:    # (a): nothing exists, as main's failed spawn
            node._remove_browser_output(rid, browser_out)
            node._report(rid, "ended", error=f"{type(e).__name__}: {e}"[:300])
        return
    if la.outcome == shimlaunch.NOT_ADMITTED:
        node._say_wait(rid, "run %s waits: a process group in %s is now being stopped", cwd)
        node._remove_browser_output(rid, browser_out)
        return
    if la.outcome != shimlaunch.STARTED:
        # committed and not started (or GO ambiguous): owned (parked) until its proof, then reported ended
        error = (f"{type(la.error).__name__}: {la.error}"[:300] if la.error is not None else STOPPED_BEFORE_GO)
        _park(node, SupRun(rid, la, grace, timeout, node.clock(), attached=False, browser_out=browser_out, cwd=cwd,
                           error=error))
        log.warning("run %s: its supervised launch did not start (%s): it is released on its proof", rid, la.outcome)
        return
    node.waits_said.discard(rid)
    sr = SupRun(rid, la, grace, timeout, node.clock(), attached=True, browser_out=browser_out, cwd=cwd)
    local = _Local(rid, None, sr.started, timeout, grace, cwd=cwd, browser_out=browser_out, key=la.key, sup=sr)
    node.running[rid] = local       # (A1: stored where the stops and the shutdown find it, BEFORE `accept`)
    node.run_owner.start()
    try:
        ok = la.accept(node.groups)
    except Exception:
        log.exception("run %s: accepting its supervised start raised", rid)
        ok = la.is_live(node.groups)
    if not ok:
        node.running.pop(rid, None)
        shimlaunch.abandon(node.groups, la)
        shimlaunch.let_go(la)
        _park(node, SupRun(rid, la, grace, timeout, sr.started, attached=False, browser_out=browser_out, cwd=cwd,
                           error="its supervised start was refused at acceptance"))
        return
    ack = node._report(rid, "running", pid=la.handle.cli_pid)      # (the CLI's pid, for the human's view only)
    if isinstance(ack, dict) and ack.get("state") == "ended":
        sr.ask("terminate", "the hub stopped it while it started")
    log.info("started %s for thread %s (run %s)", r.get("agent"), r.get("thread_id"), rid)


def _park(node: Any, sr: SupRun) -> None:
    shimlaunch.let_go(sr.launch)        # (idempotent: the supervisor takes the closed writer as the node letting go)
    node.sup_parked[sr.run_id] = sr
    node.run_owner.start()


def reap(node: Any, final: bool = False) -> None:
    """(The node's loop; the shutdown's `report_stopped` with `final`) Every attempt the owner RELEASED: only now is its
    browser output removed and its end reported (the leader's observed exit code, the checkout as inspected); a report
    the hub did not take is sent again on the next pass (the run is not said ended by tick's "no local child" branch
    meanwhile). Then the reports still owed."""
    from .node import checkout_state
    while True:
        try:
            sr = node.run_owner.done.get_nowait()
        except queue.Empty:
            break
        if sr.attached:
            node.running.pop(sr.run_id, None)
            fields: dict = {"exit_code": sr.exit_code} | ({"error": "node shut down"} if final else {})
        else:
            node.sup_parked.pop(sr.run_id, None)
            fields = {"error": sr.error or STOPPED_BEFORE_GO}
        node._remove_browser_output(sr.run_id, sr.browser_out)
        c = checkout_state(sr.cwd) if sr.attached else None
        node.sup_unreported[sr.run_id] = fields | ({"checkout": c} if c is not None else {})
    for rid, fields in list(node.sup_unreported.items()):
        try:
            node._call("POST", f"/api/nodes/runs/{rid}", json={"state": "ended", **fields})
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if not (isinstance(status, int) and 400 <= status < 500):
                log.warning("could not report run %s as ended (%s): it is sent again", rid, type(e).__name__)
                continue
            log.warning("hub refused the report for run %s (%s); dropping it", rid, status)
        node.sup_unreported.pop(rid, None)


def fence_reason(sr: SupRun) -> str:
    """(The node's status) Why a supervised run's checkout admits nothing now, with its run (reason text only)."""
    if sr.state == HELD:
        return (f"a supervised run's process group there was not proved gone ({sr.reason}; run {sr.run_id}): "
                "restart the node, then see board node-held there")[:300]
    return f"a supervised run's process group there is being stopped or proved gone (run {sr.run_id})"[:300]
