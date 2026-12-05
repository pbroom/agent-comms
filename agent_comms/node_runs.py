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

from . import hostlog, node_groups, run_outbox, shimchild, shimlaunch

log = hostlog.get("agent_comms.node_runs")

RUNNING, STOPPING, HELD, RELEASED = "running", "stopping", "held", "released"
STEP_SECONDS = 0.05         # the run owner's cadence (wall time)
RETRY_SECONDS = 1.0         # a proof or a removal that did not complete is asked again after this (node clock)
OWNER_JOIN_SECONDS = 2.0    # the bound on joining the run owner at the node's shutdown

# Why an attempt stays held, in a person's words (fixed texts: nothing of a message or an exception)
LOST = "its supervisor ended without proving its process group gone"
UNKNOWN_EXIT = "its supervisor's exit could not be observed"
EXPIRED = "its supervisor did not prove its process group gone within {seconds:g} s of its stop"
STOPPED_BEFORE_GO = "stopped before start (its supervised launch was withdrawn before GO)"
COLLISION = "another launch's release is kept in the run outbox for its hub attempt: a person's (see the node's log)"
# (Sol's review of 859f45b, finding 3) the proof bound's default: the restore watch's (its grace, repeated, + a margin)
PROOF_ROUNDS, PROOF_MARGIN = 3, 30.0

# (C3-2c-c part 2) The run-attempt protocol this node speaks: in its hello's capability (`run_attempts`) and on every
# assignment fetch (`?run_attempts=`). The hub serves a marked assignment only to a fetch that states it
RUN_ATTEMPTS_VERSION = 1
# Why a node with the key on is not ready (typed, said in its hello and shown in the hub's dispatch status)
NOT_READY_SUPERVISION = "supervision_not_working"    # supervision refused on this machine (the session start's checks)
NOT_READY_JOURNAL = "journal_not_whole"             # the launch journal was not restored whole at this start
NOT_READY_OUTBOX = "outbox_unreadable"              # the run outbox could not be read on the last try
# The typed refusals of a marked assignment before GO (`refuse_before_go`): the hub settles such a run ONCE, as a
# failed start (its requests blocked, never requeued: relaunching cannot fix a missing prerequisite)
REFUSED_KEY_OFF = "refused_key_off"                         # this node's [dispatch.runs] supervisor is off now
REFUSED_SUPERVISION = "refused_supervision_not_working"     # supervision does not work on this machine
REFUSALS = (REFUSED_KEY_OFF, REFUSED_SUPERVISION)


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
    # (Sol's review of 859f45b, finding 4) how long a stopping attempt may go unproved before it is HELD, visibly (its
    # fence and record kept; a later proof still releases it). None: PROOF_ROUNDS x its grace + PROOF_MARGIN
    proof_seconds: float | None = None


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
    """ONE supervised attempt of a dispatched run (attempt id: its launch id), and its ONE owner from the launch's
    return to its release: the node's loop holds it while `accepting` (its receiver's `accept()` under way: the run
    owner does not touch it), then hands it to the run owner, attached or parked, as the SAME object. The run owner's
    thread writes everything but the stop request, which the node's loop asks through `ask`. (Sol's review of
    859f45b, finding 2) The stop request and the ownership fields are changed and read under `_lock`, a memory-only
    lock (no log call, no I/O, no other lock under it), so a stop only ever escalates and `view` is one snapshot."""

    def __init__(self, run_id: str, launch: Any, grace: float, timeout: float, started: float, *, attached: bool,
                 error: str | None = None, browser_out: str | None = None, cwd: str | None = None,
                 accepting: bool = False, retry: bool = False, proof_seconds: float | None = None,
                 hub_attempt: str | None = None):
        self._lock = threading.Lock()
        self.run_id, self.launch, self.attempt = run_id, launch, launch.launch_id
        # (C3-2c-b-2) the HUB's attempt, apart from `attempt` (the local launch). (The independent review of 06af4bf,
        # finding 1) Given by `start`, which knows it from the assignment BEFORE the launch, so it is set whether or not
        # a record was ever written (a launch that raised before its record has none); the record's only as a fallback
        self.hub_attempt = hub_attempt if hub_attempt is not None else getattr(
            getattr(launch, "record", None), "hub_attempt", None)
        self.grace, self.timeout, self.started = grace, timeout, started
        self.attached = attached        # accepted by its receiver (else parked: a launch that never reached it)
        self.accepting = accepting      # (finding 1) handed to the run owner only once this is False
        self.error = error              # (parked) the ended report's error once released; None: reported as stopped
        # (finding 5) refused at its admission after its commit: released, it is NOT reported; the assignment waits
        self.retry = retry
        self.browser_out, self.cwd = browser_out, cwd
        self.state = RUNNING if attached else STOPPING
        self.since: float | None = None if attached else started    # (finding 4) when it began stopping
        self.bound = proof_seconds if proof_seconds is not None else PROOF_ROUNDS * grace + PROOF_MARGIN
        self.final = False              # held with no proof possible (lost, or its exit unobserved)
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
        """A stop: "terminate" (TERM) or "kill" (TERM, then KILL at once: the supervisor holds it to its grace). Checked
        and written in one hold of `_lock`: a "kill" is never overwritten by a "term"."""
        with self._lock:
            if how == "kill":
                self.want = "kill"
            elif self.want is None:
                self.want = "term"
            if self.why is None:
                self.why = why

    def wanted(self) -> str | None:
        with self._lock:
            return self.want

    def settle(self, **fields: Any) -> None:
        """(The run owner) ownership fields changed together, in one hold of `_lock`."""
        with self._lock:
            for k, v in fields.items():
                setattr(self, k, v)

    def view(self) -> dict:
        """The node's word on this attempt, one snapshot (memory only): the run, its attempt, stopping/held/released and
        why, and its exit code apart."""
        with self._lock:
            return {"run": self.run_id, "attempt": self.attempt, "state": self.state, "reason": self.reason,
                    "exit_code": self.exit_code}


class RunOwner:
    """The node's run owner: ONE lifecycle thread (`node-runs`) stepping every supervised attempt (`step`)."""

    def __init__(self, node: Any):
        self.node = node
        self.done: queue.SimpleQueue = queue.SimpleQueue()     # released attempts, for the node's loop to report
        self.thread: threading.Thread | None = None
        self.ended = False

    def alive(self) -> bool:
        """(C3-2c-b, P0-1) The owner's thread exists AND runs: a thread that died owns nothing."""
        t = self.thread
        return t is not None and t.is_alive()

    def start(self) -> None:
        """Started once; never raises. (Sol's review of 6120165, finding 2) A thread that cannot be started is not
        kept: the next call (every pass of the node's loop, `reap`) tries again, and the attempts stay owned meanwhile
        (their supervisors keep their own clocks: a stop is asked, and acted on once the owner runs). (C3-2c-b, P0-1)
        A thread that DIED is dropped and started again here: liveness, not existence, decides. A dead thread steps no
        more, and an alive one is never replaced, so there is never more than ONE owner."""
        if self.alive() or self.ended:
            return
        self.thread = None
        t = threading.Thread(target=self._owner_loop, name="node-runs", daemon=True)
        try:
            t.start()
        except Exception as e:
            log.warning("the run owner could not be started (%s); the next pass tries again", hostlog.facts(e))
            return
        self.thread = t

    def end(self, timeout: float = OWNER_JOIN_SECONDS) -> None:
        """Asked to end, and joined within `timeout` (a daemon: it cannot keep the process alive)."""
        self.ended = True
        t = self.thread
        if t is not None and t is not threading.current_thread():
            t.join(max(0.0, timeout))

    def finish(self, timeout: float = OWNER_JOIN_SECONDS) -> None:
        """(Shutdown; C3-2c-b-2, P0-6) The owner ended and joined, then, on the CALLING thread (the only stepper once
        the owner's thread is gone), its last steps, until no attempt has a proof in flight, a result untaken or a lift
        owed, or ONE deadline `timeout` from now passes: whatever is proved by then is released and QUEUED before the
        shutdown's one final read of the queue (`report_stopped`), and nothing can be queued after it. An owner thread
        that did not end within the deadline still steps: then nothing is stepped here (never two steppers)."""
        until = time.monotonic() + max(0.0, timeout)
        self.end(timeout)
        t = self.thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            return
        while True:
            self.step()
            owed = [sr for sr in self.node.sup_attempts()
                    if sr.state != RELEASED and not sr.final and (sr.job is not None or sr.result is not None
                                                                  or sr.lift_owed)]
            if not owed or time.monotonic() >= until:
                return
            time.sleep(STEP_SECONDS)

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
            except Exception as e:
                # (Sol's review of 859f45b, finding 7) the exception's type and reviewed facts only, never its text
                log.warning("run %s: its supervised attempt could not take a step (%s); the next one tries again",
                            sr.run_id, hostlog.facts(e))

    def _step(self, sr: SupRun, now: float) -> None:
        if sr.accepting or sr.state == RELEASED or sr.final:
            return      # (finding 1: not handed over yet; or nothing left to do)
        if sr.result is not None:
            self._take(sr, now)
            if sr.state == RELEASED or sr.final:
                return      # (Sol's review of 6120165, finding 4: a terminal transition; no further proof work)
        if sr.lift_owed:
            self._lift(sr)
            return
        la, h = sr.launch, sr.launch.handle
        status = h.shim_poll()          # (non-blocking: a WNOHANG wait, a non-blocking pipe read)
        leader = h.leader_code
        if sr.attached:
            if leader is not None and sr.exit_code is None:
                sr.settle(exit_code=leader)     # (A6: the observed exit code is kept, whatever the cleanup)
            if now - sr.started >= sr.timeout:
                sr.ask("terminate", "its timeout")      # (each a no-op once a stop is asked: `ask` only escalates)
            elif self.node.lost_contact(now):
                sr.ask("terminate", "no hub contact")
            elif leader is not None and status is None:
                sr.ask("terminate", "its leader exited leaving members of its group")     # (A6: cleanup starts)
            want = sr.wanted()
            if sr.state == RUNNING and (want is not None or status is not None or leader is not None):
                # fenced BEFORE any command (nothing starts in its checkout until the proof), the registry only tried
                if self.node.groups.try_stopping(la.token) == node_groups.Groups.BUSY:
                    return
                sr.settle(state=STOPPING, since=now)
            if want is not None and status is None and not sr.closed:
                self._command(sr, want, now)
        if sr.state == STOPPING and sr.since is not None and now - sr.since >= sr.bound:
            # (finding 4) unproved for its bound (its supervisor never ending, a channel found closed, a proof read or a
            # removal that never completes): HELD, visibly; its fence and its record kept; a later proof releases it
            self._hold(sr, EXPIRED.format(seconds=sr.bound), final=False)
        if status is None or sr.job is not None or now < sr.retry_at:
            return
        # The supervisor is over: its proof, never on this thread (a worker reads the marker and removes the record)
        if status == shimchild.STATUS_UNKNOWN:
            self._hold(sr, UNKNOWN_EXIT, final=True)
            return
        evidence = shimlaunch.REFUSED_EVIDENCE if h.refused() else None
        snap = None if evidence is not None else h.proof_snapshot()
        job = threading.Thread(target=self._proof_job, args=(sr, evidence, snap), name="node-run-proof", daemon=True)
        try:
            job.start()
        except Exception as e:
            # (finding 4) no thread: nothing is outstanding, and the proof is asked again after RETRY_SECONDS
            sr.retry_at = now + RETRY_SECONDS
            log.warning("run %s: its proof worker could not be started (%s); asked again", sr.run_id,
                        hostlog.facts(e))
            return
        sr.job = job

    def _command(self, sr: SupRun, want: str, now: float) -> None:
        """One command, through the capability alone (`ShimCommands`: never a wait, never a number). PENDING
        (backpressure, or the command lock held): asked again on the next step. CLOSED: no command is sent again; the
        supervisor's end is observed and proved like any other, or the attempt is held at its bound."""
        if not sr.term_queued:
            got = sr.commands.term()
            if got == shimchild.QUEUED:
                sr.term_queued, sr.term_at = True, now
            elif got == shimchild.CLOSED:
                sr.closed = True
            return
        if not sr.kill_queued and (want == "kill" or now - sr.term_at >= sr.grace):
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
                outbox = getattr(self.node, "outbox", None)
                if sr.hub_attempt is None or sr.retry or outbox is None:
                    # (a retried attempt is never reported: no disposition; a launch with no hub attempt has none)
                    sr.result = ("answer", fn(self.node.groups, sup.journal, sup.owners, sr.launch, evidence=evidence))
                    return
                # (C3-2c-b-2, item 4; B8) the disposition PREPARED and durable, THEN the record's durable removal, THEN
                # sendable (`Outbox.release`): only a confirmed durable removal is the acknowledgment
                raw: list = []

                def remove() -> Any:
                    got = fn(self.node.groups, sup.journal, sup.owners, sr.launch, evidence=evidence)
                    raw.append(got)
                    return run_outbox.RECORD_REMOVED if got in DURABLY_REMOVED else got
                outbox.release(disposition(sr, evidence), remove)
                sr.result = ("answer", raw[0] if raw else shimlaunch.KEPT)
            except run_outbox.Collision as e:
                sr.result = ("collision", e.kept_launch)    # (nothing was written or removed: ruling 1d)
            except Exception as e:
                sr.result = ("failed", type(e).__name__)

    def _take(self, sr: SupRun, now: float) -> None:
        if sr.job is not None and sr.job.is_alive():
            return
        kind, answer = sr.result
        sr.result, sr.job = None, None
        if kind == "lost":
            self._hold(sr, LOST, final=True)
        elif kind == "collision":
            # (The independent review of 6ba07fa, ruling 1d) another launch's disposition is kept for this very hub
            # attempt: neither is sent as the other's. HELD for a person (final: no proof or removal is tried again in
            # this process; its record and fence kept, so the next start restores it and holds it again), said once with
            # both launches and the attempt. Its live attempt keeps the loop from sending the other entry meanwhile
            sr.settle(state=HELD, reason=COLLISION, final=True)
            log.warning("run %s: another launch's release (%s) is kept in the run outbox for its hub attempt %s, so "
                        "this launch's (%s) cannot be recorded: neither is sent; held for a person, its checkout and "
                        "record kept (a person deletes the entry that is wrong, then restarts the node)", sr.run_id,
                        answer, sr.hub_attempt, sr.attempt)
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
        """Called once per attempt, on this thread, after its proof AND its record's durable removal (and the fence's
        lift). (C3-2c-b: the lost report at shutdown) Its exit code is settled, THEN it is queued for the loop, THEN it is
        made RELEASED, THEN its pipes are closed: whoever sees RELEASED (the shutdown's grace wait, its post-KILL window,
        then `report_stopped`'s one read of the queue) finds it queued. The loop may take it from the queue a moment
        before RELEASED is set; `reap` reads only what was settled before the queueing (its exit code and placement)."""
        h = sr.launch.handle
        code = sr.exit_code if sr.exit_code is not None or h is None else h.leader_code    # (or the proof's marker's)
        sr.settle(exit_code=code)
        self.done.put(sr)
        sr.settle(state=RELEASED, reason=None)
        try:
            if h is not None:
                h.close()       # (its supervisor is over: its pipes)
        except Exception:
            pass

    def _hold(self, sr: SupRun, why: str, final: bool) -> None:
        """HELD, visibly (its fence and its record kept). `final`: no proof can come (lost, or its exit unobserved):
        held for the life of this node process. Else (its bound passed) a later proof still releases it."""
        sr.settle(state=HELD, reason=why, final=final)
        log.warning("run %s: its supervised process group was not proved gone: its checkout stays held, and its record "
                    "for the next start (attempt %s; %s)", sr.run_id, sr.attempt,
                    "no proof can come" if final else "a later proof still releases it")


# ---------------------------------------------------------------- the node's side (its loop thread)

def start(node: Any, r: dict, argv: list[str], env: dict[str, str], cwd: str, browser_out: str | None) -> None:
    """(The node's loop) One run's supervised start, in place of main's spawn. Called with the run's checks done and its
    browser output made; it reports, waits or keeps exactly as main's start would, except that what a launch left
    (anything committed and not started) stays owned and is reported only once released."""
    rid = r["run_id"]
    attempt = hub_attempt_of(r)     # (C3-2c-b-2: valid, or `Node._start` would not have come here)
    grace, timeout = float(r.get("kill_grace_seconds") or 10), float(r.get("timeout_seconds") or 1800)
    sup = node.run_sup
    if sup.refusal is not None:
        node._remove_browser_output(rid, browser_out)
        # (C3-2c-c part 2: typed; `Node._start` refuses it before this, so this is a second line only)
        no_go(node, rid, attempt, f"supervised runs are refused on this node: {sup.refusal}"[:300],
              reason=REFUSED_SUPERVISION)
        return
    before = {la.launch_id for la in sup.owners.parked()}
    bound = sup.proof_seconds
    uncertain: list = []    # (Sol's review of 6120165, finding 1) why GO stayed closed without the hub's word

    def proceed(_la: Any) -> bool:
        """(The GO boundary; Sol's review of 859f45b, finding 3) GO only for an assignment the hub STILL lists as this
        run's, assigned and not stopped, read now (one hub call, after the record's commit, before any byte of GO), and
        with hub contact. Anything else withdraws: no GO, no CLI. (A hub stop that comes after this answer and before GO
        is not seen here; the `running` report's answer stops it then, as main's does: the window 2c-b's attempt-scoped
        authorization must close before enablement.) (Sol's review of 6120165, finding 1) Without the hub's word (no
        contact, or the read failed) GO stays closed too, but that is NOT a withdrawal: the attempt is released on its
        proof unreported, and the assignment is started again on a later pass. (Sol's review of b61c43c) The same for a
        run owner that cannot be started (no CLI runs without the owner of its deadlines) and for a listing that is not
        a well-formed one (no `runs` list, or this run listed more than once, or not as an object with a text state):
        only a well-formed listing is the hub's word. (C3-2c-b-2, B5) The hub's word must name THIS attempt: the entry
        marked supervised with exactly the hub attempt this launch was given; a marker that is not one well-formed
        attempt is no word (uncertain); another attempt, or none, is a withdrawal. The read and the GO byte written next
        cannot be one atomic step across the wire: a stop committed between them is seen at the `running` report's
        answer (it carries the stop) or on the next pass, and is then asked of the owner."""
        node.run_owner.start()
        if not node.run_owner.alive():      # (C3-2c-b, P0-1: a thread that died is no owner)
            uncertain.append("the run owner could not be started")
            return False
        if node.lost_contact(node.clock()):
            uncertain.append("no hub contact")
            return False
        try:
            got = node.fetch_assignments()      # (C3-2c-c part 2: stating the protocol, or a marked run is not listed)
        except Exception:
            uncertain.append("the assignment could not be read")
            return False
        if not node.affirms(got):
            # (Sol's review of fb13118, finding 2) no affirmative word that the hub speaks the protocol (a hub that lists
            # marks without enforcing it): no GO; uncertain, as a failed read
            uncertain.append("the hub did not affirm the run-attempt protocol")
            return False
        runs = got.get("runs") if isinstance(got, dict) else None
        if not isinstance(runs, list):
            uncertain.append("the hub's listing was not well-formed (its shape)")
            return False
        # (Sol's approval of ae066d3) every entry an object with a text run id, so an absence is the hub's own word
        if not all(isinstance(x, dict) and isinstance(x.get("run_id"), str) for x in runs):
            uncertain.append("the hub's listing was not well-formed (an entry)")
            return False
        mine = [x for x in runs if x["run_id"] == rid]
        if len(mine) > 1 or (mine and not isinstance(mine[0].get("state"), str)):
            uncertain.append("the hub's listing was not well-formed (this run's entry)")
            return False
        if mine and mine[0].get("supervised") is not None and hub_attempt_of(mine[0]) is None:
            uncertain.append("the hub's listing was not well-formed (this run's attempt)")
            return False
        return (len(mine) == 1 and mine[0].get("state") == "assigned" and not mine[0].get("stop")
                and hub_attempt_of(mine[0]) == attempt)
    try:
        la = shimlaunch.launch(
            groups=node.groups, journal=sup.journal, owners=sup.owners, marker_dir=sup.marker_dir, cwd=cwd, argv=argv,
            env=env, kill_grace=grace, log=str(node.log_dir / f"{rid}.shim.log"),
            stderr_log=str(node.log_dir / f"{rid}.log"), piped=False, python=sup.python, go_timeout=sup.go_timeout,
            test_gate=sup.test_gate, pause=sup.pause, run=rid, proceed=proceed, hub_attempt=attempt)
    except BaseException as e:
        left = [la for la in sup.owners.parked() if la.launch_id not in before]
        if left:        # (b): committed and fenced, the writer closed: owned until its proof, reported after
            _contained(node, rid, left[0], lambda: _park(node, SupRun(
                rid, left[0], grace, timeout, node.clock(), attached=False, browser_out=browser_out, cwd=cwd,
                error=f"{type(e).__name__}: {e}"[:300], proof_seconds=bound, hub_attempt=attempt)),
                grace, timeout, bound, browser_out, cwd, hub_attempt=attempt)
        if not isinstance(e, Exception):
            raise
        log.warning("could not start run %s: %s", rid, hostlog.facts(e))
        if not left:    # (a): nothing exists, as main's failed spawn (a no-GO of this attempt)
            node._remove_browser_output(rid, browser_out)
            no_go(node, rid, attempt, f"{type(e).__name__}: {e}"[:300])
        return
    # (C3-2c-b, P0-2; B3) from here the launch has returned: what it committed is OWNED, so nothing after this point may
    # reach `Node._start`'s failure handler (main's: it removes the browser output and reports the run ended, before any
    # proof). A step that raises leaves the attempt owned (one owner, handed to the run owner) and unreported
    _contained(node, rid, la, lambda: _after_launch(node, r, la, uncertain, grace, timeout, bound, browser_out, cwd),
               grace, timeout, bound, browser_out, cwd, hub_attempt=attempt)


def _after_launch(node: Any, r: dict, la: Any, uncertain: list, grace: float, timeout: float, bound: Any,
                  browser_out: str | None, cwd: str) -> None:
    """(The node's loop) What `start` does once the launch has returned: park, wait, or hand the started attempt to
    its owner through its acceptance; then the `running` report."""
    from .node import _Local
    rid, attempt = r["run_id"], hub_attempt_of(r)
    if la.outcome == shimlaunch.NOT_ADMITTED:
        node._say_wait(rid, "run %s waits: a process group in %s is now being stopped", cwd)
        node._remove_browser_output(rid, browser_out)
        return
    if la.outcome == shimlaunch.REFUSED_AFTER_COMMIT or (la.outcome == shimlaunch.WITHDRAWN and uncertain):
        # (Sol's review of 859f45b, finding 5) a fence that came between the first look and the admission, after the
        # record's commit, or (of 6120165, finding 1) GO kept closed without the hub's word: no GO, no CLI. As main's
        # refused spawn, the run WAITS: owned until its proof, never reported; once released, the empty run log this
        # attempt made is removed so the next attempt can make its own
        _park(node, SupRun(rid, la, grace, timeout, node.clock(), attached=False, browser_out=browser_out, cwd=cwd,
                           retry=True, proof_seconds=bound, hub_attempt=attempt))
        node._say_wait(rid, "run %s waits: its supervised launch was not started (a fence, or no word from the hub); "
                            "it starts again after its proof (checkout %s)", cwd)
        return
    if la.outcome != shimlaunch.STARTED:
        # withdrawn at GO, or GO failed or ambiguous: owned (parked) until its proof, then reported ended
        error = (f"{type(la.error).__name__}: {la.error}"[:300] if la.error is not None else STOPPED_BEFORE_GO)
        _park(node, SupRun(rid, la, grace, timeout, node.clock(), attached=False, browser_out=browser_out, cwd=cwd,
                           error=error, proof_seconds=bound, hub_attempt=attempt))
        log.warning("run %s: its supervised launch did not start (%s): it is released on its proof", rid, la.outcome)
        return
    node.waits_said.discard(rid)
    # (Sol's review of 859f45b, finding 1) ONE owner: this SupRun, held by this loop (`accepting`) until `accept()` has
    # answered; then handed to the run owner, attached, or parked as the SAME object
    sr = SupRun(rid, la, grace, timeout, node.clock(), attached=True, browser_out=browser_out, cwd=cwd, accepting=True,
                proof_seconds=bound, hub_attempt=attempt)
    local = _Local(rid, None, sr.started, timeout, grace, cwd=cwd, browser_out=browser_out, key=la.key, sup=sr)
    node.running[rid] = local       # (A1: stored where the stops and the shutdown find it, BEFORE `accept`)
    publish(node)
    try:
        try:
            ok = la.accept(node.groups)
        except Exception as e:
            log.warning("run %s: accepting its supervised start raised (%s)", rid, hostlog.facts(e))
            ok = la.is_live(node.groups)
        if not ok:
            shimlaunch.abandon(node.groups, la)
            shimlaunch.let_go(la)
            sr.settle(attached=False, state=STOPPING, since=node.clock(),
                      error="its supervised start was refused at acceptance")
            node.sup_parked[rid] = sr       # (the same owner, parked; then out of `running`)
            node.running.pop(rid, None)
            publish(node)                   # (finding 3: one snapshot, one entry for it)
    finally:
        sr.accepting = False            # (handed to the run owner, whatever the acceptance did)
        node.run_owner.start()          # (never raises: finding 2)
    if not ok:
        return
    # (Sol's review of 859f45b, finding 6) `running` means GO was confirmed whole; it is NOT evidence that the CLI
    # exec'd (its STARTED event is read asynchronously), so it carries no pid; an exec outcome on the wire is 2c-b's.
    # (Sol's review of 6120165, finding 5) sent here, not through `Node._report`, so a failure says its type only
    # (C3-2c-b-2) it names its hub attempt; the hub's answer carries a stop committed after the GO boundary's read
    ack = _post(node, rid, {"state": "running", "pid": None, "attempt": sr.hub_attempt})
    if isinstance(ack, dict) and ack.get("state") == "ended":
        sr.ask("terminate", "the hub stopped it while it started")
    elif isinstance(ack, dict) and ack.get("stop") in ("terminate", "kill") and ack.get("attempt") == sr.hub_attempt:
        sr.ask(ack["stop"], "the hub stopped it while it started")
    log.info("started %s for thread %s (run %s)", r.get("agent"), r.get("thread_id"), rid)


def _owner_of(node: Any, la: Any) -> Any:
    """The SupRun that holds this launch now (running or parked), else None. Memory only (the node's loop)."""
    for sr in [l.sup for l in node.running.values() if l.sup is not None] + list(node.sup_parked.values()):
        if sr.launch is la:
            return sr
    return None


def _contained(node: Any, rid: str, la: Any, step: Callable[[], None], grace: float, timeout: float, bound: Any,
               browser_out: str | None, cwd: str, hub_attempt: str | None = None) -> None:
    """(C3-2c-b, P0-2; B3) Run `step` (what follows a launch's return) so that nothing it raises reaches
    `Node._start`'s failure handler. On a failure the launch keeps exactly ONE owner, handed to the run owner: the one
    already made, if it was handed over; else the one made but still `accepting` (never accepted: as a refused
    acceptance, `abandon` and `let_go`), parked; else a new one, parked. A launch that committed nothing
    (NOT_ADMITTED) owns nothing. The parked owner is released on its proof and only then reported, ended with the
    failure's type (never its text). (Sol's review of 2079517, finding 2) The recovery itself is guarded too: a fault
    that interrupted the hand-off and strikes again in the recovery (a publication that keeps failing) is said by type
    and goes no further; the owner is recorded (`sup_parked`) before anything that can fail, and the loop's next pass
    publishes it (`reap`)."""
    try:
        step()
        return
    except Exception as e:
        log.warning("run %s: a step after its supervised launch raised (%s): the attempt stays owned until its proof",
                    rid, hostlog.facts(e))
        why = f"its supervised start failed after its launch ({type(e).__name__})"
    try:
        _recover(node, rid, la, why, grace, timeout, bound, browser_out, cwd, hub_attempt)
    except Exception as e:
        log.warning("run %s: keeping its supervised launch owned raised (%s): it is published on the next pass",
                    rid, hostlog.facts(e))


def _recover(node: Any, rid: str, la: Any, why: str, grace: float, timeout: float, bound: Any,
             browser_out: str | None, cwd: str, hub_attempt: str | None = None) -> None:
    """(`_contained`'s recovery) One owner for the launch, parked and handed to the run owner (see `_contained`)."""
    if getattr(la, "outcome", None) == shimlaunch.NOT_ADMITTED:
        return
    sr = _owner_of(node, la)
    # (C3-2c-b-2, P0-5) handed over means: parked, or attached to a launch its receiver ACCEPTED. An owner still marked
    # attached whose launch was abandoned (a refused acceptance whose `abandon` raised after its own `finally` made the
    # launch ABANDONED) is no hand-over: `remove_record` would answer KEPT for it for ever. Decided on `attached` and the
    # launch's lifecycle, never on `accepting` alone
    if sr is not None and not sr.accepting and (not sr.attached or la.lifecycle != shimlaunch.Launch.ABANDONED):
        node.run_owner.start()
        return      # (owned and handed over: the failure was after the hand-off)
    try:
        if la.outcome == shimlaunch.STARTED:
            shimlaunch.abandon(node.groups, la)     # (never accepted: its CLI is let go of, as a refused acceptance)
    except Exception as e:
        log.warning("run %s: abandoning its supervised launch raised (%s)", rid, hostlog.facts(e))
    try:
        shimlaunch.let_go(la)       # (P0-5: apart, so an `abandon` that raised never skips it)
    except Exception as e:
        log.warning("run %s: letting go of its supervised launch raised (%s)", rid, hostlog.facts(e))
    if sr is None:
        sr = SupRun(rid, la, grace, timeout, node.clock(), attached=False, browser_out=browser_out, cwd=cwd,
                    error=why, proof_seconds=bound, hub_attempt=hub_attempt)
    else:
        sr.settle(attached=False, state=STOPPING, since=node.clock(), error=why)
    local = node.running.get(rid)
    if local is not None and local.sup is sr:
        node.running.pop(rid, None)
    node.sup_parked[rid] = sr
    sr.accepting = False
    publish(node)
    node.run_owner.start()


DURABLY_REMOVED = (shimlaunch.REMOVED, shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED)


def hub_attempt_of(r: Any) -> str | None:
    """(C3-2c-b-2) The hub attempt an assignment (or a listing entry) is marked supervised with: `supervised` exactly
    {"attempt": 32 lowercase hex}. None: not marked, or marked with anything else (the caller tells the two apart by
    `r.get("supervised") is not None`)."""
    v = r.get("supervised") if isinstance(r, dict) else None
    if isinstance(v, dict) and set(v) == {"attempt"} and run_outbox.is_attempt(v["attempt"]):
        return v["attempt"]
    return None


def disposition(sr: SupRun, evidence: Any = None) -> Any:
    """(The proof worker) The attempt's terminal disposition, as the outbox keeps it: its leader's observed exit code
    (or none), whether GO went, and what its report adds (a parked attempt's error; an attached one's checkout).
    (Sol's review of 7dc7ffd, finding 3) With no LEADER_EXIT observed (the event dropped), the code the VERIFIED
    marker carries (`evidence`, the proof read the removal is about to take): the same code `take_proof` gives the
    handle, known before the disposition is prepared."""
    h = sr.launch.handle
    code = sr.exit_code if sr.exit_code is not None or h is None else h.leader_code
    record = getattr(evidence, "record", None)
    if code is None and getattr(evidence, "kind", None) == "empty" and isinstance(record, dict) \
            and type(record.get("leader_exit")) is int:
        code = record["leader_exit"]
    outcome = getattr(sr.launch, "outcome", None)
    go = True if sr.attached or outcome == shimlaunch.STARTED else False if outcome == shimlaunch.WITHDRAWN else None
    if getattr(sr.launch, "record", None) is None:
        go = False      # (the independent review of 06af4bf, finding 1: no record, so never GO, which follows its commit)
    return run_outbox.Disposition(run_id=sr.run_id, hub_attempt=sr.hub_attempt, launch_id=sr.attempt,
                                  exit_code=code if isinstance(code, int) else None, go=go,
                                  error=None if sr.attached else (sr.error or STOPPED_BEFORE_GO)[:run_outbox.ERROR_LIMIT],
                                  cwd=run_outbox.storable_cwd(sr.cwd) if sr.attached else None)


def no_go(node: Any, rid: str, attempt: str, error: str, reason: str | None = None) -> Any:
    """(C3-2c-b-2) A supervised assignment that committed NOTHING (refused before its launch, or its launch failed with
    nothing left): this attempt released with no GO. Nothing local is owed, so it is not durable: the hub still lists
    the run until it takes this, and the next pass says it again. (C3-2c-c part 2) `reason`: a typed refusal
    (REFUSALS), sent only with one, so every other no-GO body is as before."""
    return _post(node, rid, {"state": "ended", "attempt": attempt, "disposition": RELEASED, "exit_code": None,
                             "go": False, "released_by": None, "error": error[:300]}
                 | ({"reason": reason} if reason is not None else {}))


def report_held(node: Any, rid: str, attempt: str | None) -> None:
    """(The node's loop; C3-2c-b-2, item 5) A run whose attempt was restored at this node's start (its record version 4,
    naming this very attempt) and is not released: the hub is told STOPPING (still watched for its proof) or HELD (a
    person's), with the reason, once per change. From the status owner's memory-only snapshot. Its release comes
    through the outbox (`send_dispositions`). A version-3 record names no hub attempt: never reported."""
    if attempt is None:
        return
    held = {h["launch"]: h for h in node.status_snapshot.get("held_launches") or ()}
    for rec in list(node.restored.pending.values()):
        if rec.run != rid or rec.hub_attempt != attempt or rec.launch_id not in held:
            continue
        h = held[rec.launch_id]
        state = HELD if h["final"] else STOPPING
        reason = "".join(c for c in str(h["reason"]) if c.isprintable())[:300] or state
        if node._held_said.get(rid) != f"{state}:{reason}":
            ack = _post(node, rid, {"state": "running", "attempt": attempt, "disposition": state, "reason": reason})
            if ack is not None:
                node._held_said[rid] = f"{state}:{reason}"
        return


def _post(node: Any, rid: str, body: dict) -> Any:
    """(Sol's review of 6120165, finding 5) One report of the supervised path, not through `Node._report`: a failure is
    one WARNING with the exception's reviewed facts and no traceback (`_report`'s `log.exception` gives an ERROR with
    a traceback of frames and the type; hostlog never renders the exception's text either way), and None is returned,
    as `_report` returns it."""
    try:
        return node._call("POST", f"/api/nodes/runs/{rid}", json=body)
    except Exception as e:
        log.warning("could not report run %s as %s (%s)", rid, body.get("state"), hostlog.facts(e))
        return None


def publish(node: Any) -> None:
    """(The node's loop, the only writer of `running` and `sup_parked`; Sol's review of 6120165, finding 3) The ONE
    snapshot of the supervised attempts, replaced whole after each hand-off, so the run owner and the status reader
    see each launch once (`Node.sup_attempts`)."""
    node.sup_snapshot = tuple([l.sup for l in node.running.values() if l.sup is not None]
                              + list(node.sup_parked.values()))


def _park(node: Any, sr: SupRun) -> None:
    shimlaunch.let_go(sr.launch)        # (idempotent: the supervisor takes the closed writer as the node letting go)
    node.sup_parked[sr.run_id] = sr
    publish(node)
    node.run_owner.start()


def _remove_empty_log(path: Any) -> None:
    """(Finding 5) The run log an attempt refused after its commit made (O_EXCL, before any GO: no CLI wrote it):
    removed only while it is still an empty regular file, so the next attempt can create its own; anything else is left
    (that attempt then fails as a launch that raised, and is reported)."""
    import os
    import stat as _stat
    try:
        st = os.lstat(path)
        if _stat.S_ISREG(st.st_mode) and st.st_size == 0:
            os.unlink(path)
    except OSError:
        pass


def reap(node: Any, final: bool = False) -> None:
    """(The node's loop; the shutdown's `report_stopped` with `final`) Every attempt the owner RELEASED: only now is its
    browser output removed and its end reported (the leader's observed exit code, the checkout as inspected); a report
    the hub did not take is sent again on the next pass (the run is not said ended by tick's "no local child" branch
    meanwhile). Then the reports still owed."""
    while True:
        try:
            sr = node.run_owner.done.get_nowait()
        except queue.Empty:
            break
        if sr.attached:
            node.running.pop(sr.run_id, None)
        else:
            node.sup_parked.pop(sr.run_id, None)
            if sr.retry:
                # (finding 5) no report: the assignment is still the hub's, and starts again on a later pass
                node._remove_browser_output(sr.run_id, sr.browser_out)
                _remove_empty_log(node.log_dir / f"{sr.run_id}.log")
                continue
        node._remove_browser_output(sr.run_id, sr.browser_out)
        # (C3-2c-b-2) the report is the outbox's (its disposition durable before the record's removal); this process
        # only adds what it alone knows: that the node is shutting down
        node.sup_unreported[sr.run_id] = {"attempt": sr.hub_attempt} | (
            {"error": "node shut down"} if final and sr.attached else {})
    publish(node)       # (finding 3: the released ones out of the one snapshot)
    if node.sup_snapshot:
        node.run_owner.start()      # (finding 2: an owner that could not be started is tried again on every pass)
    send_dispositions(node)


def _live_attempts(node: Any) -> set:
    """The hub attempts a live owner of this process still holds (the run owner's, the restore watch's): their outbox
    entries are written by that owner alone, so the loop writes none of them (one attempt's writes one at a time)."""
    live = {sr.hub_attempt for sr in node.sup_attempts() if sr.hub_attempt is not None}
    if node.restored is not None:
        live |= {r.hub_attempt for r in list(node.restored.pending.values()) if r.hub_attempt is not None}
    return live


def _acknowledged(ack: Any, d: Any) -> bool:
    """The hub's answer acknowledges THIS exact disposition: its record names the attempt and says it released."""
    disp = ack.get("disposition") if isinstance(ack, dict) else None
    return (isinstance(ack, dict) and ack.get("attempt") == d.hub_attempt and isinstance(disp, dict)
            and disp.get("state") == RELEASED)


def _read(node: Any) -> Any:
    """(The node's loop) ONE read of the outbox, as every pass and every send sees it (the independent review of
    6ba07fa, ruling 1): the restored attempts and the live ones taken FIRST, then every entry, each PREPARED one no live
    owner holds resumed (`resume(only=...)`). Fills the view (`_view`) and returns (entries, live, owed);
    None when the read raised: then `outbox_read` is False (no marked assignment is started or no-GO
    reported until a read succeeds), said once until one does, and nothing derived from the outbox is changed (each
    only ever fences more: see DESIGN_NOTES, "The independent review of 6ba07fa", the sweep). Never raises.

    (Ruling 1c) Taken before the read, a restored run the restore watch releases between this read and a start (its
    entry prepared before its record's removal, its record dropped from `pending` on the status owner's thread) is in
    the view either way: owned through its entry, or as a run restored when the read began (`restored`)."""
    node.outbox_read = False
    try:
        live = _live_attempts(node)
        restored = [] if node.restored is None else [
            (r.hub_attempt, r.run) for r in list(node.restored.pending.values())]
        loaded, _ = node.outbox.load()
        only = {d.hub_attempt for d in loaded if d.phase == run_outbox.PREPARED and d.hub_attempt not in live}
        if not node.journal_whole:
            only = set()    # (Sol's check of 0aa3bdf: a record's absence from a journal not restored whole proves nothing)
        entries, problems = node.outbox.resume(node.run_sup.journal, only=only)
    except Exception as e:
        if not node.outbox_unread_said:
            node.outbox_unread_said = True
            log.warning("the run outbox could not be read (%s): no supervised assignment is started or reported "
                        "until it is; asked again on every pass", hostlog.facts(e))
        return None
    node.outbox_unread_said = False
    owed = _view(node, entries, problems, restored)
    node.outbox_read = True
    return entries, live, owed


def _view(node: Any, entries: list, problems: list, restored: list) -> dict:
    """(`_read`, and the node's start) What a successful read fills, BEFORE anything consults it: the attempt fence
    (every entry's attempt; never forgotten in this process), the attempts unreadable entries name by their file names
    (for as long as the file is there: replaced at each read), and the runs the outbox owns (`sup_outbox_runs`: an
    OWED entry's run, PREPARED or SENDABLE, and each run restored when the read began). Unreadable entries are said
    once each; a REFUSED or VOIDED entry once per node start (its run, attempt and phase; a refusal's status). Returns
    the owed attempts (attempt -> run)."""
    for why in problems:
        if why not in node.outbox_said:
            node.outbox_said.add(why)
            log.warning("%s: kept as it is, never sent; its attempt is never started or reported here while it is "
                        "there", why)
    for d in entries:
        if d.phase in (run_outbox.REFUSED, run_outbox.VOIDED) and (d.hub_attempt, d.phase) not in node.evidence_said:
            node.evidence_said.add((d.hub_attempt, d.phase))
            if d.phase == run_outbox.REFUSED:
                log.warning("run %s: the hub refused the release of its attempt %s (%s): kept in the run outbox as "
                            "evidence, never sent again; a person may delete it", d.run_id, d.hub_attempt,
                            d.refused_status)
            else:
                log.warning("run %s: the release of its attempt %s was voided here (its record's removal was refused "
                            "after its disposition was prepared): kept in the run outbox, never sent; the attempt is "
                            "never started or reported here while it is there; a person may delete it", d.run_id,
                            d.hub_attempt)
    node.sup_unreadable_attempts = {p.attempt for p in problems if getattr(p, "attempt", None) is not None}
    node.outbox_problems = len(problems)    # (Sol's review of fb13118, finding 6: readiness reads it)
    # (Sol's review of c4a2f05, finding 4) an unreadable entry whose name gives no attempt fences none: while there is
    # one, no decision from absence is made (`knows_all`); one with a recognizable name still fences its own attempt
    node.outbox_unattributed = any(getattr(p, "attempt", None) is None for p in problems)
    node.sup_done_attempts |= {d.hub_attempt for d in entries}
    owed = {d.hub_attempt: d.run_id for d in entries if d.phase in (run_outbox.PREPARED, run_outbox.SENDABLE)}
    node.sup_outbox_runs = set(owed.values()) | {rid for _, rid in restored if rid is not None}
    return owed


def fenced(node: Any, attempt: str | None) -> bool:
    """(The node's loop, after this pass's read succeeded: `outbox_read`, checked by each caller) Whether this hub
    attempt may NOT be started or no-GO reported here: already released here (any entry), or named by an unreadable
    entry's file name."""
    return attempt in node.sup_done_attempts or attempt in node.sup_unreadable_attempts


def knows_all(node: Any) -> bool:
    """(The node's loop) Whether the node may decide from ABSENCE about a marked assignment (start it, or no-GO report
    it): this pass's read of the outbox succeeded (the independent review of 6ba07fa, ruling 1a) AND the launch journal
    was restored whole at this start (Sol's check of 72ec6de), so no released attempt and no started one is unseen."""
    return node.outbox_read and node.journal_whole and not node.outbox_unattributed


def readiness(node: Any) -> dict:
    """(C3-2c-c part 2; the node's loop, building its hello, key on) Whether this node can take a NEW supervised
    attempt now: supervision works on this machine (the checks a supervised session's start makes: `resolve`'s
    refusal), its launch journal was restored whole at this start, and its run outbox reads now (one read, as each
    pass's). Not ready says the first reason (typed). The hub counts on ready only while this hello is fresh."""
    if node.run_sup.refusal is not None:
        why = NOT_READY_SUPERVISION
    elif not node.journal_whole:
        why = NOT_READY_JOURNAL
    else:
        _read(node)
        # (Sol's review of fb13118, finding 6) also not ready while any entry is unreadable (its attempt stays fenced
        # and its file kept, as before): only a whole read is ready
        why = None if node.outbox_read and not node.outbox_problems else NOT_READY_OUTBOX
    return {"version": RUN_ATTEMPTS_VERSION, "ready": why is None} | ({"reason": why} if why else {})


def admits(node: Any) -> str | None:
    """(C3-2c-c part 2) Why this node does NOT admit a new supervised attempt now (a typed refusal), else None: its key
    off (`run_admit`, read at its start), or supervision not working here. Decides only ADMISSION: an attempt already
    owned is finished under supervision whatever this says."""
    if not node.run_admit:
        return REFUSED_KEY_OFF
    if node.run_sup.refusal is not None:
        return REFUSED_SUPERVISION
    return None


def refuse_before_go(node: Any, rid: str, attempt: str, why: str) -> Any:
    """(C3-2c-c part 2) A marked assignment this node cannot admit, refused BEFORE any launch, for its exact attempt:
    a release with no GO, carrying the typed refusal (`reason`), through `no_go`. The caller has established that no
    CLI of it started here and nothing of it is owned here (`knows_all`, not `fenced`, not `_sup_owns`); without that
    it is never refused (it waits, visibly). Not durable, as every `no_go`: sent again on each pass while listed."""
    text = {REFUSED_KEY_OFF: "refused before start: this node does not admit supervised runs ([dispatch.runs] "
                             "supervisor is off)",
            REFUSED_SUPERVISION: "refused before start: supervision does not work on this node"}[why]
    return no_go(node, rid, attempt, text, reason=why)


def read_outbox(node: Any) -> None:
    """(The node's loop, at the START of each pass, before any assignment is looked at: ruling 1c) this pass's view."""
    _read(node)


def send_dispositions(node: Any) -> None:
    """(The node's loop, each pass; C3-2c-b-2, items 4 and 5) The outbox's dispositions not held by a live owner: a
    PREPARED one resumed (`resume(only=...)`: its record gone and the journal's directory synced, it becomes
    sendable), then every SENDABLE one sent, the same body each time, until the hub acknowledges that exact attempt
    (then `taken`); a permanent refusal (4xx) is kept, REFUSED and said; anything else is sent again on the next pass.
    Unreadable entries are said once each. Never raises."""
    from .node import checkout_state
    got = _read(node)
    if got is None:
        return
    entries, live, owed = got
    # (The independent review of 06af4bf, findings 1 and 5) what keeps a run owned here is what is still OWED: a PREPARED
    # or SENDABLE entry (`owed`), or an attempt a live owner holds. A REFUSED entry is evidence only (its group proved
    # gone, its record removed): it no longer owns its run. And a `sup_unreported` note whose attempt no entry will ever
    # match (none was written, or it was refused or taken) is dropped, so no run stays owned for the life of the process.
    # (The independent review of 6ba07fa, nit 4) A note's attempt is never live here: `reap` writes a note only for an
    # attempt its owner RELEASED, and publishes the snapshot without it before this call; and no second owner of that
    # attempt can start meanwhile (the note itself owns the run, `_sup_owns`), so `live` is not consulted
    try:
        _send_owed(node, node.outbox, entries, live, owed, checkout_state)
    finally:
        # (computed AFTER this pass's sends: a note whose release was refused or taken just now owns its run no more.
        # `sup_outbox_runs` is not set here: only the loop consults it, and only after the next pass's own read)
        for rid, extra in list(node.sup_unreported.items()):
            if extra.get("attempt") not in owed:
                node.sup_unreported.pop(rid, None)


def _send_owed(node: Any, outbox: Any, entries: list, live: set, owed: dict, checkout_state: Any) -> None:
    """(`send_dispositions`) Every SENDABLE entry no live owner holds, sealed then sent; one refused for good or taken
    leaves `owed`."""
    for d in entries:
        if d.phase != run_outbox.SENDABLE or d.hub_attempt in live:
            continue
        extra = node.sup_unreported.get(d.run_id) or {}
        # (Sol's review of 7dc7ffd, finding 5) the body's last fields made durable BEFORE the first send (the shutdown's
        # error, which only this process knows; the checkout as inspected now): every send of this attempt, a replay
        # after a restart included, is the same body. (Sol's review of 5c52fcf) And before EVERY send: an entry found
        # sealed may be one whose rename returned and whose directory sync failed, so `seal` re-establishes its
        # durability (its sealed path syncs, or raises) and nothing is sent until that succeeds
        try:
            if d.sealed:
                d = outbox.seal(d.hub_attempt, None, None) or d
            else:
                error = extra.get("error") if extra.get("attempt") == d.hub_attempt else None
                d = outbox.seal(d.hub_attempt, error, checkout_state(d.cwd) if d.cwd is not None else None) or d
        except Exception as e:
            log.warning("the run outbox could not be written (%s); asked again on the next pass", hostlog.facts(e))
            continue
        if not d.sealed:
            continue
        body = d.report()
        try:
            ack = node._call("POST", f"/api/nodes/runs/{d.run_id}", json=body)
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if not (isinstance(status, int) and 400 <= status < 500):
                log.warning("could not report run %s as released (%s): it is sent again", d.run_id, type(e).__name__)
                continue
            log.warning("run %s: the hub refused the release of its attempt %s (%s): kept in the run outbox as "
                        "evidence, never sent again; a person may delete it", d.run_id, d.hub_attempt, status)
            node.evidence_said.add((d.hub_attempt, run_outbox.REFUSED))     # (said now: not again in this process)
            if _outbox_step(lambda: outbox.refused(d.hub_attempt, status)):
                owed.pop(d.hub_attempt, None)
            continue
        if _acknowledged(ack, d) and _outbox_step(lambda: outbox.taken(d.hub_attempt)):
            owed.pop(d.hub_attempt, None)
            if extra.get("attempt") == d.hub_attempt:
                node.sup_unreported.pop(d.run_id, None)


def _outbox_step(step: Callable[[], Any]) -> bool:
    try:
        step()
        return True
    except Exception as e:
        log.warning("the run outbox could not be written (%s); asked again on the next pass", hostlog.facts(e))
        return False


def fence_reason(sr: SupRun) -> str:
    """(The node's status) Why a supervised run's checkout admits nothing now, with its run (reason text only)."""
    if sr.state == HELD:
        return (f"a supervised run's process group there was not proved gone ({sr.reason}; run {sr.run_id}): "
                "restart the node, then see board node-held there")[:300]
    return f"a supervised run's process group there is being stopped or proved gone (run {sr.run_id})"[:300]
