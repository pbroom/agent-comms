"""Session host: agent processes this machine owns, so a message can start a turn in them.

A dispatched run (dispatch.py, node.py) is one process per prompt: it cannot be told anything once it is going. A hosted
session is one long-lived process per conversation that takes turns on its stdin. A message for an idle session starts
a turn on the next pass; a message for a busy one waits in the session's inbox and becomes the next turn. Nothing
running is ever interrupted to make room.

This module is local only (PR 1): no hub registry, no node protocol, no routes, no CLI. A caller opens sessions, sends
messages and drives `tick()`; everything the host learned in a pass comes back as `HostEvent`s.

- One process per session, started from this machine's own runner template for the agent (`[dispatch.runners]`), with
  the same scoping, writable roots and minimal environment a dispatched run gets. The wire protocol is the provider's
  (providers/): the host only moves bytes and keeps time.
- The session id is issued by the caller (the hub, later) and handed to the provider, which refuses a process that
  reports another one. That ends the one session, never the host.
- `tick()` is synchronous and does all the work: there are no threads, and the clock, the spawner and the process
  probes are injected. Pipes are non-blocking, so a child that stops reading or writing delays nothing.
- One turn in flight per session. A message counts as delivered once its bytes are in the child's stdin, not before.
- A turn that outlives the timeout gets its process group SIGTERMed (SIGKILL after the grace period) and is reported
  failed. Once the whole group is gone (not just its leader: a tool process may outlive it) the session is dormant
  (no process); the next message starts a process that resumes the provider's session. A turn that was cut short is
  never written again by the host.
- Every stdout line is appended to `<log dir>/sessions/<session id>.jsonl` (mode 600). The live processes are listed
  in `<log dir>/node-sessions.json`, so a host that starts after a crash stops what the last one left (`recover`,
  verified by pid and start time like node.py's runs) before it starts anything.
- A provider that issues its own id for a session (Codex's thread id) has it recorded in
  `<log dir>/node-session-providers.json` (mode 600) before the first turn is written to that session, and is
  handed it again (`adopt`) when the session is opened after a restart: a recorded id is resumed, whatever the
  caller knows. The id never comes from the hub. It is dropped when the provider refuses to resume it.
- A message waits while the provider runs something of its own in the session (`holds_turns`): Codex's own turn,
  or a turn Claude Code started itself in a process the adapter verified (DESIGN_NOTES "Claude turn correlation").
  A turn's frames that the adapter says are no message's (`Event.turn` "other") never settle the turn in flight.
  Every other behaviour of turn correlation is scoped to a VERIFIED Claude incarnation (`_correlated`), the write
  barrier's own rules (`_barrier`) included: with no Claude version verified, and for Codex always, the host is
  main's. In a verified incarnation a message is never held while staged: the inbox owns the hold. A staged turn
  not one byte of which was accepted when the CLI is seen to begin a turn of its own is taken back (`_unstage`:
  only its own bytes leave the buffer) and put first in the inbox again; once any byte of it is accepted the write
  owns it, as on main. The wait is bounded by the message's own no-progress budget, in COUNTED time: only time in
  which the agent's process is what holds it back (its own turn while nothing on the host side withholds it, or
  its pipe taking none of the staged line), kept across unstages, restagings and a downgrade (`_decide`, `_spent`).
  A first spent budget that was earned under a verified process is one restart, the message never written and kept
  for the next process; a second one fails it. Host-side waits (no process, one going down, the turn gate,
  `may_start`, a stopping group, no slot, a binding to take) count nothing and are main's, without limit.
- A provider with a handshake (`waits_for_ready`) gets `handshake_seconds` for it, not the turn timeout.
- Restart (DESIGN_NOTES "Restarting a running turn"): the caller asks for the turn in flight to be interrupted in-band
  for the message that replaces it (`interrupt_for`); that message itself is the caller's next ordinary message and
  comes through `send` like any other, once the turn has ended. The interrupt is written only while the turn it names
  is the one in flight here and the provider says it can (`providers.modes`); otherwise nothing happens and the turn
  ends by itself. The turn's end says `restarted_by` (labelled INTERRUPTED) only when the interrupt was written
  whole, the provider did not refuse it, and the provider says it ended the turn.
- Mid-turn steering (DESIGN_NOTES "Mid-turn steering, loose contract", parts D-F; step 2: Codex only, Claude's adapter
  says it cannot). One steer slot per session (`SteerSlot`), bound to the turn in flight N, written at most once, by
  this host, into this process: the caller offers it (`steer_offer`: the hub's offer, with whether the node's write
  authority held for it) and revokes it for good (`steer_revoke`: an authoritative omission, or the node's contact
  lost). It is written while N is in flight here, the process is live and not stopping, its binding is the
  session's, the turn gate and `may_start` allow it, the node's authority holds at write time (`steer_authority`)
  and the provider has proved the turn N's (Codex: `owns`). A frame the pipe took in part is completed while all of
  that lasts, for at most STEER_PARTIAL_SECONDS; otherwise the host stops writing, reads what the process wrote and
  stops it (the cut: STEER_CUT). N's end, however it comes, carries the steer's outcome (`HostEvent.steer`), decided
  there once: `in_turn` (Codex's valid answer to that very `turn/steer` before N's own end), `not_delivered` (not one
  byte written, a frame not one byte of which went is taken back, or Codex refused it), `unconfirmed` (anything
  else, also every end the host makes itself once a byte was written).
- Claude steering (DESIGN_NOTES "Mid-turn steering, step 3: Claude steering, as built"): the same slot, write
  boundary, authority and outcomes, for a verified Claude incarnation of a version that passed gate M8 (the adapter
  says so: `steers`). The line is S's own (`steer_named`). If N's native result does not settle a steer written whole,
  N's end is HELD (`Session.held`): N stays in flight here (nothing else is written; the node reports nothing of N),
  its native end is kept unaltered and sent to the hub once as a checkpoint (`HostEvent` kind "held"), and one end of
  N is published later: N's native result plus S's outcome, and for `next_turn` S's own result. The bound is the turn
  timeout from N's native end, and a fresh one from the `init` that opens S's own turn. Any other end the host makes
  of N meanwhile (its timeout, an exit, a cancel, a close, the cut, a deviation) is the finalizer: what was read
  decides S (`next_turn` failed if S's own turn was proved and cut, else `unconfirmed`), the process is stopped, and
  N's end is published once its group is gone or 2 x kill_grace after the stop (the bounded publication; main's
  stopping-group barrier holds whatever lingers). A stop of every turn and shutdown publish at main's point, as
  "Shutdown simplified" says, reading nothing more.
- Stops (DESIGN_NOTES "Shutdown simplified"): a stop of every turn (`stop_turns`), shutdown (`stop_all`) and an
  unexpected error (`_end` from `tick`) are main's, whether or not a steer is live: they read nothing more, and S's
  outcome is what was already read (N's native end with its evidence, else `unconfirmed` once a byte was written and
  `not_delivered` with none). Only a single-session stop of a live attempt's turn (reap, the turn timeout, a broken
  pipe, close, a cancel of the live turn, the cut) first reads what it wrote (`_drain_before_stop`), inline, where
  main settles that process, within one shared STEER_DRAIN_SECONDS per hold of the node's lock. The stop latch
  (`steer_stopping`) is the evidence cutoff for every steer: no cut begins, no drain reads and no native end counts
  for S once it is set.
"""
from __future__ import annotations

import errno
import json
import os
import queue
import signal
import threading
import time
import dataclasses
import itertools
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import hostlog, node_groups, providers, runner_preflight, session_access, shimlaunch
from .dispatch import (DispatchConfig, _signal_group, _within, child_env, probe_process, process_start,
                       render_argv, spawn_piped, stop_verified, with_writable_roots)
from .providers import Event, ProviderSession, validate_model, validate_session_id
from . import shimchild
from .shimchild import STATUS_UNKNOWN, ShimChild

# (Review round 5, ruling W) The threads that run the node's deadline watchdog (node_sessions registers its own). On
# them the host only reads clocks and memory, takes the cutoff lock, makes a claim, sends signals and appends events
# already built: a state save is left for the loop (`_save_due`) and a transcript line waits in memory
# (`tee_pending`). (Its log lines are deferred records like every host-side line; that the watchdog never drains is
# hostlog's own registry, `hostlog.ENQUEUE_ONLY`, not this one.)
WATCH_THREADS: set[int] = set()


def on_watch() -> bool:
    return threading.get_ident() in WATCH_THREADS


log = hostlog.get("agent_comms.session_host")

STATE_FILE = "node-sessions.json"   # session id -> {pid, proc_start, ...}: what a restarted host must clean up
PROVIDER_FILE = "node-session-providers.json"   # session id -> the provider's own id for it (Codex's thread id)
_NO_RECORD = object()       # (final reads off the lock) a record waiting for a copy of PROVIDER_FILE: "drop it"
WHOLE_READ = "\x00"         # ... a whole-file read's text, when the file was read (or is absent: "{}")
IDS_READ = "provider-ids"   # ... the first item of the key of a read of the provider ids' file
HANDSHAKE_SECONDS = 60.0            # a process whose provider has a handshake must be ready within this
# (C3-2b-4a, L5) A supervised start its supervisor REFUSED (it exited before any fork) is retried for the same starting
# message at most this many starts in all, each after the previous refusal's release, with these waits between them
# (no existing constant counts starts; the waits, 3 s in all, stay well inside HANDSHAKE_SECONDS, the bound on a start
# becoming ready); past them the message fails once (REFUSED_STARTS)
REFUSED_STARTS_MAX = 3
REFUSED_BACKOFF_SECONDS = (1.0, 2.0)
SESSIONS_DIR = "sessions"           # <session id>.jsonl (stdout) and <session id>.stderr.log
STATES = ("starting", "idle", "running", "waiting", "ended")
TURN_WITHDRAWN = ("the message was not delivered: before all of it was written to the agent's process, the session "
                  "lost what it needs to take a turn (a child session's parent no longer vouches for it). The "
                  "process was stopped, so the part already written is never completed or acted on")
MESSAGE_ID_MAX = 200
INTERRUPTED = "interrupted by a restart: message {n} replaced it"
STEER_PARTIAL_SECONDS = 5.0         # the most a steer frame the pipe took in part is given to be completed (part D)
STEER_CUT = "the session's process was stopped: a steer to it could not be written whole"
# (Enabling PR, ruling S1) The causes of a single-session stop that may take the reserved path (`SessionHost._reserves`
# decides from the cause and the session's recorded steering state; callers only name the cause).
CAUSE_HOLD_CUT = "hold_cut"         # a held end's deadline cut (its contact ran out, its authority went, or `lost`)
CAUSE_TIMEOUT = "timeout"           # the turn timeout (and the interrupted branch of it)
CAUSE_CANCEL = "cancel"             # a cancel of the turn by the session that started it
CAUSE_STEER_BYTES = "steer_bytes"   # a broken pipe or a partial write while writing the steer frame's bytes
CAUSE_WRITE = "write"               # a broken pipe while writing an ordinary reply
# Before a single-session stop that would discard it (and in the cut), what a steering session's process wrote is read
# while its reads make progress (lines, or bytes taken into a line not yet complete), for at most this long on the
# host's clock IN ALL for one host pass, however many sessions it drains (R2-05; the shutdown simplification) ...
STEER_DRAIN_SECONDS = 2.0
STEER_DRAIN_READS = 4096    # ... and at most this many reads (a clock that does not move)
STEER_CONTACT_SECONDS = 75.0    # an attempt's contact: each acknowledgement counts from its receipt to 75 s after its send
STEER_UNATTRIBUTED = "the turn's result could not be attributed after a steer"  # (part A's third exception)
HOLD = {"outcome": None, "why": "held"}     # `_steer_end`'s word for a held end (never published as such)
STEER_S_CUT = "its own turn was cut: {why}"     # S's result when its proved own turn is cut (part D)


# Part E's receipt rule (R4-02): a receipt time is the clock read AFTER the lock is taken, never one sampled before
# waiting for it: an acknowledgement in an attempt's record (`SteerSlot.ack`, the record's lock) and a fetch's answer
# (node_sessions, the lock that freezes the fetch's history), each as `with hostlog.BOUNDARY, lock:` then the read
# (review round 3, R18: no generator holds a host lock; this was `received_under`, a context manager).


# (PS1, the shared read path) at most this many RECOVERABLE faults (a raise after a frame's commit point: its state's
# save) per process incarnation; the next one is TERMINAL (main's host error). DESIGN_NOTES "The shared read path keeps
# a batch's unprocessed frames (all sessions)".
FRAME_FAULTS_MAX = 3
# (PS1b, A1) A state save that failed after a frame's commit point is OWED: retried by `tick`'s guarded step, first
# after SAVE_RETRY_FIRST seconds on the host's clock, the wait doubling up to SAVE_RETRY_MAX (one cheap attempt a
# minute while a disk stays full). Any successful state-file replacement pays it.
SAVE_RETRY_FIRST = 1.0
SAVE_RETRY_MAX = 60.0


class _AfterCommit(Exception):
    """(PS1) A raise in a step AFTER a frame's commit point (`SessionHost._committed`): the frame is complete but for
    that step, and what was left is idempotent (`redo`: completed by the recovery; the whole state's save: written by
    the next save). Never escapes `_take_lines`: it is a recoverable fault there, or turned back into its cause."""

    def __init__(self, cause: Exception, redo: tuple = ()):
        super().__init__(type(cause).__name__)
        self.cause, self.redo = cause, redo


class SupervisedRouteUnfinished(RuntimeError):
    """(Ownership C3-2b-3) A route that a supervised session would need and that is not built yet (C3-2b-4: its stops,
    by command; and the reads of its child, the three facts): refused LOUDLY, before anything is changed, never a
    fall-through to a numeric signal or a numeric probe. Reachable only through the test-only seam (`Supervision`)."""


@dataclass
class Supervision:
    """(Ownership C3-2b-3) THE seam that makes a host start a session's process through the per-group supervisor
    (`shimlaunch.launch`). (Ownership C3-2b-5, the switch) Production builds it in ONE place, `node_supervision`, for a
    node's session runner with `[dispatch.sessions] supervisor = true`, and nowhere else (tests/test_supervised_launch.py
    pins that); tests also build it directly. `selects(session)`: which sessions it supervises (all of them when None:
    production passes None, there is no per-session choice). `refusal`: set when the node's machine-wide readiness
    failed at its start (`shimchild.preflight`, the marker directory): every supervised start is then refused with it,
    and never falls back to an unsupervised one."""
    journal: Any
    owners: Any
    marker_dir: str
    select: Callable[["Session"], bool] | None = None
    python: str | None = None
    go_timeout: float = 5.0
    test_gate: str | None = None
    pause: Callable[[str, Any], None] | None = None     # shimlaunch.launch's test-only pauses
    refusal: str | None = None
    # (C3-2b-5, K2) the node's known checkout directories that overlap the runtime (start-up diagnostics only: a launch
    # there is refused by its own check)
    diagnostics: tuple = ()
    # (Switch follow-ups, F5; Sol's review) the known checkouts the diagnostics could not check (said apart)
    unchecked: tuple = ()

    def selects(self, s: "Session") -> bool:
        return self.select is None or bool(self.select(s))


def node_supervision(config: DispatchConfig, state: Any = None, log_dir: Any = None) -> Supervision | None:
    """(Ownership C3-2b-5, the switch) THE production construction point (Sol's plan check 1): the `Supervision` of a
    node's session runner when `[dispatch.sessions] supervisor = true`, else None (and then nothing of it is built,
    read or created: the node is main's). `state`: the node's `supervisor_state.State`, from `supervisor_state.resolve`,
    the ONE place that decides where supervision state lives; its journal and marker directory are there, the same
    location the node's restore read before any admission. Its registry is the host's own (the node's shared one); its
    readiness is judged here, once (`shimlaunch.node_supervision_parts`): a refusal is kept on it, for every supervised
    start to refuse. A runner built without the node's state (a test's, or a node's that predates it) has the resolver
    asked here, for its log directory, and only with the key on (off, nothing is read)."""
    if getattr(getattr(config, "sessions", None), "supervisor", False) is not True:
        return None
    if state is None:
        from . import supervisor_state
        state = supervisor_state.resolve(log_dir)
    journal, owners, marker, refusal = shimlaunch.node_supervision_parts(state)
    # (Switch follow-ups, F5) what a session can be started in: the configured projects, and the checkouts in the
    # roots that hold the runtime or the state (`checkouts_in_roots`: what `discovered_checkout` accepts, so a root
    # only by being nested strictly inside another root; a root by itself is no session's directory), so a root only
    # containing projects is not said. Judged as the launch judges (B1): the runtime and the supervision state.
    # (Sol's review) Advisory only: any failure is contained here and said as "not checked", never an abort
    diagnostics, unchecked = (), ()
    if refusal is None:
        try:
            known = {f"project {k}": v for k, v in (getattr(config, "worktrees", None) or {}).items()}
            discovered = getattr(config, "discovered_checkout", None)
            probes: list = []       # (Sol's approval of 58787f4) a directory whose discovery probe raised
            if getattr(config, "checkout_roots", None) and discovered is not None:
                known |= shimlaunch.checkouts_in_roots(discovered, journal_dir=journal.directory, marker_dir=marker,
                                                       failed=probes)
            overlaps, failed = shimlaunch.checkout_diagnostics(known, journal_dir=journal.directory, marker_dir=marker)
            diagnostics, unchecked = tuple(overlaps), tuple(probes) + tuple(failed)
        except Exception as e:
            unchecked = (f"the known checkouts: {type(e).__name__}",)
    return Supervision(journal=journal, owners=owners, marker_dir=marker or "", refusal=refusal,
                       diagnostics=diagnostics, unchecked=unchecked)


class _Attempt:
    """(Ownership C3-2b-3, B) ONE supervised start of one session's process, for one turn: what owns a pending start.
    The registry's PROVISIONAL entry fences the checkout but cannot say which session and turn the start is for; this
    record does. Its states (DESIGN_NOTES "Ownership C3-2b-3" has the table):
    - RESERVED: made under the runner lock by the pass (`SessionHost._reserve`), with everything the launch needs
      computed there (argv, environment, paths): nothing of the session is read off the lock;
    - LAUNCHING: taken by the loop thread (`reserved_attempts`, under the lock), then launched OFF the lock
      (`run_attempt`);
    - DONE: `shimlaunch.launch` returned or raised;
    - then, under the lock again (`attach_attempts`), it leaves the host: attached (stored, then accepted) or given up.
    `invalid` (why it was withdrawn: closed, cancelled, shutdown, the watchdog) and `go_begun` are written only under
    `lock`, a host lock held for a few memory operations: by the runner-lock holders that withdraw it, and by the
    launching thread at the GO boundary (`proceed`). So either the withdrawal comes first and no byte of GO is ever
    written, or GO had begun and the result is never attached or accepted. Nobody waits under the runner lock behind
    GO: the launching thread holds `lock` only for its check."""
    RESERVED, LAUNCHING, DONE = "reserved", "launching", "done"

    def __init__(self, seq: int, session_id: str, gen: int, turn: str | None, argv: list, env: dict, cwd: str,
                 log: str, stderr_log: str, bind: str | None = None, gate: Callable[[], bool] | None = None):
        self.seq, self.session_id, self.gen, self.turn = seq, session_id, gen, turn
        self.argv, self.env, self.cwd, self.log, self.stderr_log = argv, env, cwd, log, stderr_log
        # (Review round 3, S1) the binding the process is started with: the one its environment (`env`) carries, from
        # the reserve; recorded as the process's own (`proc_bind`) at the attach, so main's `unbound` sees a change
        self.bind = bind
        # (Review round 3, S2) the host's start gate (`SessionHost.may_start`: the node's self-stop deadline), asked
        # again at the GO boundary (`proceed`)
        self.gate = gate
        self.state = _Attempt.RESERVED
        self.lock = threading.Lock()    # (a host lock: `with hostlog.BOUNDARY, a.lock:`)
        self.invalid: str | None = None
        self.go_begun = False
        self.launch: Any = None         # the Launch, from the GO boundary on (and whatever `launch` returned)
        self.error: BaseException | None = None

    def withdraw(self, why: str) -> None:
        with hostlog.BOUNDARY, self.lock:
            if self.invalid is None:
                self.invalid = why

    def withdrawn(self) -> str | None:
        with hostlog.BOUNDARY, self.lock:
            return self.invalid

    def proceed(self, launch: Any) -> bool:
        """The GO boundary (shimlaunch.launch's `proceed`), on the launching thread, off the runner lock. (Review round
        3, S2) The start gate is asked again here, BEFORE this record's lock is taken (so the two never nest): past
        the node's self-stop deadline nothing starts, as on main, where the gate and the spawn are one critical
        section. Answered False (or raising): the start is withdrawn ("self-stop") and no byte of GO is written.
        (C3-2b-3b Part 0.b, Sol) Exactly what is serialized: GO's authorization uses the gate's SAMPLE, taken before this
        record's lock, so it can age before the lock is taken (the deadline may pass in between); a WITHDRAWAL, by
        contrast, is serialized at this lock (a close, a cancel, a shutdown or the watchdog either comes first and no
        GO is written, or GO had begun); and the attach asks the gate again (`attach_attempts`), so a launch whose GO
        went just before the deadline is given up rather than attached. A failed start found past the cutoff there
        does not end its session: its message stays queued, as main's gate leaves it."""
        try:
            allowed = self.gate is None or bool(self.gate())
        except Exception:
            allowed = False
        with hostlog.BOUNDARY, self.lock:
            self.launch = launch
            if not allowed and self.invalid is None:
                self.invalid = "self-stop"
            if self.invalid is not None:
                return False
            self.go_begun = True
            return True


class SupervisedView:
    """(Ownership C3-2b-3b, A) What a session holds as its `child` for a supervised process: the ONLY thing code under
    the runner lock can reach of it. It offers:
    - the CACHED lifecycle facts, written only by the proof phase's apply step (`SessionHost.apply_observation`, under
      the runner lock) from an observation made OFF the lock: the CLI's exit as last pumped (`leader_code`), the
      shim's status as last observed (`shim_status`), the last proof result (`proof`: None yet, "empty", "refused",
      "lost" or "unknown") and whether its start was unobserved (`start_unknown`);
    - the piped-child I/O the session loop needs (`write`, `read_lines`, `close_stdin`, `close` of its own pipe ends,
      `eof`, `bytes_read`), over the shim's stdio pipes, which the CLI inherits (non-blocking, as main's).
    It has NO process identity (`pid` is None), no `waitpid`, no proof (`empty()`, `classify`, a marker read), no
    command API and no journal: those stay on the full handle, reachable only through `Session.launch`, from the proof
    phase, off the lock. `poll()` answers the cached exit (memory only)."""
    pid = None

    def __init__(self, io: Any):
        self._io = io
        self.leader_code: int | None = None
        self.shim_status: Any = None
        self.proof: str | None = None
        self.start_unknown = False
        self.cut = False        # (C3-2b-4b-1, S2) set once a stop is committed (or asked): no byte reaches its stdin

    def cut_writes(self) -> None:
        """(C3-2b-4b-1, S2) From now on `write` writes nothing (it answers 0, so nothing is taken as written)."""
        self.cut = True

    @property
    def over(self) -> bool:
        """The CLI's exit is known, or the launch has a proof result (empty, refused, lost, unknown), or (review round
        2, R6) the shim's own end was observed, even with the CLI's exit unknown and before (or without) any proof
        result: the CLI is no longer supervised, so it takes no further turn, and nothing more is written to it (no
        fresh turn, no continuation of a staged write) until its proof result is applied; the launch stays fenced and
        attached meanwhile."""
        return self.leader_code is not None or self.proof is not None or self.shim_status is not None

    def poll(self) -> int | None:
        return self.leader_code

    def write(self, data: bytes) -> int:
        if self.cut:
            return 0            # (S2: its stop is committed or asked: nothing more reaches the CLI)
        if self._io is None:
            raise BrokenPipeError(32, "this supervised process's stdio is not piped to the node")
        return self._io.write(data)

    def read_lines(self) -> list[bytes]:
        return [] if self._io is None else self._io.read_lines()

    def close_stdin(self) -> None:
        if self._io is not None:
            self._io.close_stdin()

    def close(self) -> None:
        if self._io is not None:
            self._io.close()

    @property
    def eof(self) -> bool:
        return self._io is None or self._io.eof

    @property
    def bytes_read(self) -> int:
        return 0 if self._io is None else self._io.bytes_read


@dataclass(frozen=True)
class Observation:
    """(C3-2b-3b, B) One off-lock observation of a supervised launch's full handle (`observe`), applied under the lock
    to the session's view only when the session, its incarnation and its launch still match."""
    leader_code: int | None
    shim_status: Any
    proof: str | None
    start_unknown: bool


def observe_quickly(la: Any) -> Observation:
    """(C3-2b-3b, review round 1, R2) The proof phase's FIRST, non-blocking observation of a supervised launch, made
    off the runner lock for every target before any marker read. Its only calls: the shim's status through the
    handle's own `waitpid(pid, WNOHANG)` (`shim_poll`: it never waits for the shim), which also pumps the event pipe
    (a NON-BLOCKING pipe read, bounded per call, and drained to its EOF only once the shim has exited); and `refused()`,
    which is the same status read. NO marker read, no journal I/O: nothing that can stall on a filesystem. What it can
    tell: the CLI's exit (its LEADER_EXIT event), an UNKNOWN status, a REFUSED launch (an observed exit in `REFUSED_EXITS`: 2, 7 or 8); an
    empty or lost proof needs the marker, and is a proof reader's (`ProofReaders`, C3-2b-4a review round 1, R2)."""
    h = la.handle
    status = h.shim_poll()
    proof = "unknown" if status == STATUS_UNKNOWN else ("refused" if h.refused() else None)
    return Observation(leader_code=h.leader_code, shim_status=status, proof=proof, start_unknown=bool(h.start_unknown))


# (C3-2b-4a, review round 1, R2) At most this many proof reads outstanding at once, over every launch. Each reader
# blocks on the same thing (one local marker directory: a hung filesystem hangs them all alike), so more threads buy no
# progress, only threads stuck in the kernel; a few let reads that are merely slow overlap. A launch that finds no
# capacity is asked again on the next pass, and its proof-pending deadline (`sup_over_since`) runs meanwhile
PROOF_READERS_MAX = 4
RELEASE_JOBS_MAX = 16       # (C3-2b-4c, Q2) release jobs outstanding at once (`ReleaseWorkers`)


class ProofReaders:
    """(C3-2b-4a, review round 1, R2) The proof reads, OFF the loop thread. The loop REQUESTS a read with an immutable
    snapshot (`shimchild.ProofSnapshot`, taken once the shim's terminal status is applied and fenced) and COLLECTS
    completed results WITHOUT WAITING (`take`). A reader thread runs `shimchild.read_proof(snapshot)` (the marker read
    and its classification: a pure function of the snapshot) and puts `(key, result)` on a `queue.SimpleQueue`; it
    holds no handle, calls no stateful handle API, takes no host lock (no launch's `state_lock`, the runner's, the
    registry's) and decides nothing: any release is the loop's (`shimlaunch.release`, with the result as evidence).
    At most ONE read is outstanding per launch, and at most PROOF_READERS_MAX in all; a read that raises is answered
    FAILED and asked again on a later pass. A result is keyed by (session id, incarnation, launch id) (the sweep's by
    (None, None, launch id)) and kept until its key is no longer wanted (`retain`), so taking it again is idempotent.
    (C3-2b-4b-2, review finding 2) The loop and the node's shutdown watch can both reach here at once (a loop pass
    already past its `stopping` check, in its sweep, while the watch sweeps the same parked launch), so the bookkeeping
    (`collect`, `take`, `retain`) is serialized by `_book`. It is held only for dictionary updates (review 2, finding
    2: a reader is started outside it): never across a thread's start, a marker read (the readers' own) or any other
    I/O, and never with another lock taken under it. The shutdown's watch only tries it (`take`, `wait` False)."""

    FAILED = object()
    UNSTARTED = object()        # (review 4, finding 1) a reserved read that no worker took

    def __init__(self, cap: int = PROOF_READERS_MAX, clock: Callable[[], float] = time.monotonic):
        self.cap, self.clock = cap, clock
        self._done: queue.SimpleQueue = queue.SimpleQueue()
        self.outstanding: dict[str, tuple] = {}     # launch id -> key, while its reader runs
        self.results: dict[tuple, Any] = {}         # key -> its ProofRead (FAILED is never kept)
        # (C3-2b-4b-1, P3(d)) key -> (reads FAILED in a row, when the next may start): a read that keeps failing waits
        # REFUSED_BACKOFF_SECONDS (1 s, then 2 s) before its next reader, never one every pass
        self.failed: dict[tuple, tuple[int, float]] = {}
        self.started = 0                            # reads started (for the tests: one per launch, no more)
        self._book = threading.Lock()
        self.workers: WatchPool | None = None       # (review 3, finding 1) the shutdown watch's reads run here

    def collect(self) -> None:
        """The completed reads, taken without waiting (`get_nowait`)."""
        with self._book:
            self._collect()

    def take(self, key: tuple, snapshot: shimchild.ProofSnapshot, wait: bool = True) -> shimchild.ProofRead | None:
        """This key's completed result, or None (`_take`). (C3-2b-4b-2, review 2, finding 2) A new reader's slot is
        RESERVED under `_book` and the reader is started OUTSIDE it: `Thread.start` waits for the new thread, so
        `_book` is held only for dictionary updates. `wait` False (the shutdown's watch): `_book` is only TRIED; if it
        is held, nothing is asked this step (None), and the next look asks again."""
        if wait:
            self._book.acquire()
        elif not self._book.acquire(blocking=False):
            return None
        try:
            result, reader = self._take(key, snapshot)
        finally:
            self._book.release()
        if reader is not None and not wait:
            # (review 3, finding 1) the shutdown's watch starts no thread: its read is a job for a worker started
            # before the shutdown (`workers`); with none, the slot is given back and the read is asked next look
            if self.workers is None or not self.workers.submit(lambda: self._proof_reader(key, snapshot)):
                # (review 4, finding 1) never a wait for `_book` here: the refusal is posted as this read's completion
                # (UNSTARTED), and the next collection gives its slot back
                self._done.put((key, self.UNSTARTED))
            return result
        if reader is not None:
            try:
                reader.start()
            except BaseException:
                # (C3-2b-4a, review round 2, R4) no reader exists to complete it: its slot is rolled back, so a later
                # pass retries (the caller says it); the launch keeps aging toward its deadline meanwhile
                with self._book:
                    if self.outstanding.get(key[2]) == key:
                        del self.outstanding[key[2]]
                        self.started -= 1
                raise
        return result

    def retain(self, keys: set, sweep: bool) -> None:
        """Drop the kept results of the session targets (or, `sweep`, of the sweep's launches) not in `keys`."""
        with self._book:
            self._retain(keys, sweep)

    def _collect(self) -> None:
        while True:
            try:
                key, res = self._done.get_nowait()
            except queue.Empty:
                return
            if self.outstanding.get(key[2]) == key:
                del self.outstanding[key[2]]
            if res is self.UNSTARTED:
                self.started -= 1       # (review 4, finding 1: a watch's read no worker took: no result, no backoff)
                continue
            if res is not self.FAILED:
                self.results[key] = res
                self.failed.pop(key, None)
            else:
                n = self.failed.get(key, (0, 0.0))[0] + 1
                wait = REFUSED_BACKOFF_SECONDS[min(n, len(REFUSED_BACKOFF_SECONDS)) - 1]
                self.failed[key] = (n, self.clock() + wait)

    def _take(self, key: tuple, snapshot: shimchild.ProofSnapshot) -> tuple[Any, threading.Thread | None]:
        """(Under `_book`) (this key's completed result or None, a reader to start or None): a read is reserved for it,
        unless one is outstanding for its launch, every reader is busy, or its last read failed less than its backoff
        ago (the next pass asks again). Never waits; starts nothing (`take` starts the reader, outside `_book`)."""
        self._collect()
        if key in self.results:
            return self.results[key], None
        if key in self.failed and self.clock() < self.failed[key][1]:
            return None, None
        if key[2] not in self.outstanding and len(self.outstanding) < self.cap:
            reader = threading.Thread(target=self._proof_reader, args=(key, snapshot), daemon=True,
                                      name=f"proof-reader-{key[2]}")
            self.outstanding[key[2]] = key      # (the slot, reserved here: one reader per launch, the cap held)
            self.started += 1
            return None, reader
        return None, None

    def _proof_reader(self, key: tuple, snapshot: shimchild.ProofSnapshot) -> None:
        # (a lifecycle thread, as every thread the host starts: it only enqueues, never waits for the log writer;
        # `enqueue_only` marks the thread in a set and takes no host lock)
        with hostlog.enqueue_only():
            try:
                res = shimchild.read_proof(snapshot)
            except BaseException:
                res = self.FAILED
            self._done.put((key, res))

    def _retain(self, keys: set, sweep: bool) -> None:
        for key in [k for k in self.results if (k[0] is None) == sweep and k not in keys]:
            del self.results[key]
        for key in [k for k in self.failed if (k[0] is None) == sweep and k not in keys]:
            del self.failed[key]


class WatchPool:
    """(Ownership C3-2b-4b-2, review 3, finding 1) Worker threads for the node shutdown's OWN jobs: its fresh proof reads
    (`ProofReaders.take`, `wait` False) and its releases (`ReleaseWorkers`). They are STARTED BEFORE any shutdown, by
    the loop, when it launches a supervised start (`SessionHost.run_attempt`: every supervised launch begins there),
    never by the shutdown's thread. A job is only ENQUEUED (`queue.SimpleQueue.put`, which never waits), so no thread's
    start can hold the watch. With no worker (no supervised launch was ever made) a job is refused (False): its launch
    stays unproved, and its record is retained. `stop` (at the end of `stop_all`) lets each idle worker go; a worker in
    a hung job stays with it, as a hung reader would."""

    def __init__(self, size: int, name: str):
        self.size, self.name = size, name
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._workers: list[threading.Thread] = []
        self._closed = False

    def start(self) -> None:
        """(The loop's thread only; idempotent) Every worker started, unless the pool is closed. (Review 4, finding 2)
        No lock: a closure that comes while a worker is starting is seen just after its start, and that worker is sent
        its own exit (a spare exit, if `stop` counted it already, is left unused)."""
        while not self._closed and len(self._workers) < self.size:
            worker = threading.Thread(target=self._work, daemon=True, name=f"{self.name}-{len(self._workers)}")
            worker.start()
            self._workers.append(worker)
            if self._closed:
                self._jobs.put(None)        # (closed during its start: it exits)

    def submit(self, job: Callable[[], None]) -> bool:
        """The job enqueued for a worker (True), or refused (False: no worker, or closed). Never waits; starts
        nothing."""
        if self._closed or not self._workers:
            return False
        self._jobs.put(job)
        return True

    def stop(self) -> None:
        """(Review 4, finding 2) Closed for good, then every worker started so far sent its exit. Never waits."""
        self._closed = True
        for _ in list(self._workers):
            self._jobs.put(None)

    def _work(self) -> None:
        with hostlog.enqueue_only():        # (a lifecycle thread: it only enqueues, never waits for the log writer)
            while True:
                job = self._jobs.get()
                if job is None:
                    return
                try:
                    job()
                except BaseException:       # (each job answers for itself: a reader FAILED, a release None)
                    pass


class ReleaseWorkers:
    """(Ownership C3-2b-4b-2, H3 and H5; Sol's plan check #4) The node's SHUTDOWN makes no synchronous release: it
    never removes a journal record, syncs a directory or waits on a launch's `state_lock` on its own thread. A release
    the shutdown's watch may make (on genuine evidence: a proof reader's result, or a refusal) is handed to a worker
    thread here, ONE per launch at a time; the watch collects COMPLETED releases without waiting (`collect`). A
    release still running at the watch's cutoff is simply not collected: its launch counts as unproved, and its
    in-memory reservation stays until the process exits. What the journal keeps depends on where the release stopped
    (review finding 4): blocked before the unlink (the launch's `state_lock`, or the removal itself), the record is
    retained for the next start. Blocked AFTER the unlink, in the directory's sync, the record is already gone from
    the directory: the next start finds no record, and reserves nothing. That happens only after a genuine proof (a
    release is made on one only), so no unproved group is given away.

    (Ownership C3-2b-4c, Q2; Sol's plan check #3) ONE mechanism, in normal operation too: the loop's proof phase and
    its sweep hand their releases here as the shutdown's watch does; no journal removal or directory sync is ever made
    on the loop or the watchdog. ONE job per launch (incarnation: a launch id is never reused) across both paths, at
    most RELEASE_JOBS_MAX outstanding (more: asked again on a later pass). (Sol's review, F3) The cap's check and the
    slot's reservation are ONE operation under `_slots` (held only for those dict operations, never across a
    submission or any I/O): the loop takes it; the shutdown's watch only tries it (`wait=False`: busy, nothing is
    submitted and it is asked again on its next look). A slot is freed (`collect`, a refused submission) without it:
    a free only lowers the count. A job's effect is recorded ON THE LAUNCH (an
    attached one's `removed`, a parked one's RELEASED), so whoever collects its completion (the loop, or the watch once
    stopping), nothing is lost and nothing is done twice."""

    def __init__(self, pool: WatchPool):
        self._done: queue.SimpleQueue = queue.SimpleQueue()
        self.outstanding: dict[str, object] = {}
        self._slots = threading.Lock()      # (review F3: the cap's check and the reservation, one operation)
        self.pool = pool        # (review 3, finding 1: workers started before the shutdown; none started here)

    def submit(self, launch_id: str, release: Callable[[], str], wait: bool = True) -> None:
        """`release()` handed to a worker of the pool, unless one is outstanding for this launch (or the cap is
        reached). Waits on no I/O and starts no thread. With no worker, nothing is released: asked again later.
        `wait` False: the slots' lock only tried (busy: nothing submitted, asked again)."""
        if not self._slots.acquire(blocking=wait):
            return
        try:
            if len(self.outstanding) >= RELEASE_JOBS_MAX:
                return
            mine = object()
            if self.outstanding.setdefault(launch_id, mine) is not mine:
                return      # (one job per launch: another path reserved it first)
        finally:
            self._slots.release()
        if not self.pool.submit(lambda: self._run_release(launch_id, release)):
            self.outstanding.pop(launch_id, None)

    def _run_release(self, launch_id: str, release: Callable[[], str]) -> None:
        with hostlog.enqueue_only():        # (a lifecycle thread: it only enqueues)
            try:
                answer = release()
            except BaseException:
                answer = None
            self._done.put((launch_id, answer))

    def collect(self) -> list[tuple[str, str | None]]:
        """The completed releases, (launch id, its answer), taken without waiting."""
        done = []
        while True:
            try:
                launch_id, answer = self._done.get_nowait()
            except queue.Empty:
                return done
            self.outstanding.pop(launch_id, None)
            done.append((launch_id, answer))


FINAL_READERS = 2           # (final reads off the lock) the pool's workers for a process's stderr log read
FINAL_READ_SECONDS = 5.0    # ... a read not done by then is given up: main's decision for an unreadable log
FINAL_READS_PENDING = 64    # ... reads waiting for a free worker, at most (one more is given up at once)
FINAL_READ_LOCKED_BUDGET = 0.25     # ... what one pass may wait, under the runner lock, IN TOTAL, for the results of
                                    # reads its reaps submitted (a process that ended after the pass's look)
STDERR_READ_BYTES = 65536   # what main reads of the log, from where the process's own part of it starts


class FinalReads:
    """(DESIGN_NOTES_FINAL_READS.md) A process's final FILE read, its stderr log for the start-mode correction, made
    off the runner lock and off the registry lock, by a FIXED pool of workers (`WatchPool`'s). The workers are started
    by the loop's thread with no lock held (`start`: the pass's look, a supervised launch), never by a submission.
    ONE read per key (session id, incarnation, the exact process handle, the log offset). A submission only ENQUEUES:
    the read waits (`pending`, at most FINAL_READS_PENDING) until a worker is free, and is handed over then. The loop
    waits for the outstanding reads with the runner lock let go (`wait`), each up to FINAL_READ_SECONDS from its
    submission; a read past that, or one whose worker returned it only after that, is given up (`""`, main's decision
    when the log cannot be read; a content-free line). A read that never returns keeps its worker: no worker replaces
    it. With every worker held by a read past its deadline (wedged), a new read is given up at once; one more beyond
    the pending bound too. What is applied under the lock comes from `results` only, for the session's CURRENT key: a
    result for a process since replaced is never found, and goes at the next `prune`. Loop thread only, but for the
    workers' queue."""

    def __init__(self, size: int = FINAL_READERS, seconds: float = FINAL_READ_SECONDS,
                 pending_cap: int = FINAL_READS_PENDING):
        self.size, self.seconds, self.pending_cap = size, seconds, pending_cap
        self.pool = WatchPool(size, "hosted-sessions-final-reads")
        self.closed = False
        self.all_wedged = False             # (N2) every worker held by a read past its deadline, said once
        self._done: queue.SimpleQueue = queue.SimpleQueue()
        self.pending: dict = {}             # key -> (path, offset): waiting for a free worker, in submission order
        self.running: dict = {}             # key -> its deadline: on a worker that has not returned (holds that worker)
        self.outstanding: dict = {}         # key -> (session id, its deadline): pending or running, not yet decided
        self.results: dict = {}             # key -> the text read ("" given up, or unreadable)

    def result(self, key: tuple) -> str | None:
        return self.results.get(key)

    def start(self) -> None:
        """(The loop's thread, NO lock held; idempotent) The fixed workers started, then the reads waiting for one
        handed over. Never called under the runner lock: a thread's start waits for that thread."""
        if not self.closed:
            self.pool.start()
        self._admit()

    def stop(self) -> None:
        """(`stop_all`, at its end) Closed: each idle worker let go (a wedged one keeps); a later read is given up at
        once."""
        self.closed = True
        self.pool.stop()

    def submit(self, key: tuple, session_id: str, path: Path, offset: int, whole: bool = False) -> None:
        """(Under the runner lock too: never waits, starts no thread, reads nothing) The read ENQUEUED, and handed to a
        worker if one is free. Given up now (`""`, said once with no content) only with every worker held by a wedged
        read (each past its deadline), with the pending bound reached, or once closed."""
        self.collect()
        if key in self.results or key in self.outstanding:
            return
        now = time.monotonic()
        wedged = len(self.running) >= self.size and all(d <= now for d in self.running.values())
        if wedged and not self.all_wedged:
            # (The independent review, N2) said ONCE for the node, until a worker returns (`collect`)
            self.all_wedged = True
            log.warning("every final-reads worker is held by a read that never returned: stderr reads are given up "
                        "at once until one returns")
        if wedged or len(self.pending) >= self.pending_cap or self.closed:
            self.results[key] = ""
            self._say(key, session_id, "busy")
            return
        self.outstanding[key] = (session_id, now + self.seconds)
        self.pending[key] = (path, offset, whole)
        self._admit()

    def _admit(self) -> None:
        """Reads waiting for a worker handed over, in submission order, while a worker is free (one per read not yet
        returned). Only enqueues (`WatchPool.submit`): with no worker started yet, each keeps waiting. A read past its
        deadline is not handed over (`wait` gives it up)."""
        now = time.monotonic()
        for key in list(self.pending):
            if len(self.running) >= self.size:
                return
            sid_deadline = self.outstanding.get(key)
            if sid_deadline is None or sid_deadline[1] <= now:
                continue
            path, offset, whole = self.pending[key]
            if not self.pool.submit(lambda key=key, path=path, offset=offset, whole=whole:
                                    self._read(key, path, offset, whole)):
                return
            del self.pending[key]
            self.running[key] = sid_deadline[1]

    def _read(self, key: tuple, path: Path, offset: int, whole: bool = False) -> None:
        # (on a worker: main's read, exactly; an OSError is main's unreadable log; when it was done, for its deadline)
        # (`whole`: the provider ids' file, all of it, its text after WHOLE_READ; absent: WHOLE_READ + "{}", main's
        # answer for no file; any other failure "", the same as a read given up: what the file holds is unknown)
        try:
            with open(path, "rb") as f:
                if whole:
                    raw = f.read()
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        text = ""       # (Sol's review of 6115ce9, finding 2: main's ValueError, not a record: {})
                    got = (WHOLE_READ + text, None)
                else:
                    f.seek(offset)
                    got = (f.read(STDERR_READ_BYTES).decode("utf-8", "replace"), None)
        except FileNotFoundError:
            got = (WHOLE_READ + "{}" if whole else "", None)
        except OSError:
            got = ("", None)
        except BaseException as e:
            got = ("", type(e).__name__)
        self._done.put((key, got, time.monotonic()))

    def collect(self) -> None:
        """Completed reads taken, without waiting, then waiting reads handed to the workers they freed. A result for a
        read already given up is dropped; one completed after its deadline is given up (as `wait` would have)."""
        while True:
            try:
                key, (text, error), done_at = self._done.get_nowait()
            except queue.Empty:
                break
            self.running.pop(key, None)
            if self.all_wedged:
                self.all_wedged = False     # (N2: said once, as the wedging was)
                log.warning("a final-reads worker is free again: stderr reads are made again")
            sid_deadline = self.outstanding.pop(key, None)
            if sid_deadline is None:
                continue        # (given up already, or pruned: nothing of it is applied)
            sid, deadline = sid_deadline
            if done_at > deadline:
                self.results[key] = ""
                self._say(key, sid, "late")
                continue
            if error is not None:
                self._say(key, sid, "error", error)
            self.results[key] = text
        now = time.monotonic()
        for key, (sid, deadline) in list(self.outstanding.items()):
            if now >= deadline:
                # (past its bound, waiting for a worker or on one: given up; a worker keeps a read that never returns)
                del self.outstanding[key]
                self.pending.pop(key, None)
                self.results[key] = ""
                self._say(key, sid, "late")
        self._admit()

    def _say(self, key: tuple, sid: str | None, kind: str, error: str | None = None) -> None:
        """A read given up, or failed, said once with no content: the session, the bound, an exception's TYPE. The
        provider ids' file's read (key IDS_READ) says its own consequence: its records wait for a later read."""
        how = (f"could not be read within {self.seconds:g} s" if kind == "late" else f"could not be read ({error})")
        if key[:1] == (IDS_READ,):
            if kind == "busy":
                log.warning("no reader was free for %s; its records wait for a later read", PROVIDER_FILE)
            else:
                log.warning("%s %s; its records wait for a later read", PROVIDER_FILE, how)
        elif kind == "busy":
            log.warning("session %s: no reader was free for its process's stderr log; its start mode is decided "
                        "without it", sid)
        else:
            log.warning("session %s: its process's stderr log %s; its start mode is decided without it", sid, how)

    def wait(self) -> None:
        """(The loop's thread, the runner lock LET GO) Until every outstanding read has completed or passed its
        deadline (`collect` gives it up then). Never longer than FINAL_READ_SECONDS from the latest submission."""
        while True:
            self.collect()
            if not self.outstanding:
                return
            left = min(deadline for _, deadline in self.outstanding.values()) - time.monotonic()
            try:
                got = self._done.get(timeout=max(0.0, min(left, 1.0)))
            except queue.Empty:
                continue
            self._done.put(got)     # (handled by `collect`, in arrival order)

    def prune(self, keys: set) -> None:
        """Results and outstanding reads for keys no session has any more (a process replaced, a session gone). A read
        on a worker keeps that worker until it returns."""
        for key in [k for k in self.results if k not in keys]:
            del self.results[key]
        for key in [k for k in self.outstanding if k not in keys]:
            del self.outstanding[key]
            self.pending.pop(key, None)

    def wait_for(self, key: tuple, seconds: float) -> None:
        """(Under the runner lock, the orchestrator's option 1) Up to `seconds` for this ONE read's result, from its
        worker: the read itself never runs here. Returns at once when it is done, given up or gone."""
        end = time.monotonic() + seconds
        self.collect()
        while self.results.get(key) is None and key in self.outstanding:
            left = end - time.monotonic()
            if left <= 0:
                return
            try:
                got = self._done.get(timeout=left)
            except queue.Empty:
                return
            self._done.put(got)     # (handled by `collect`, in arrival order)
            self.collect()


def group_alive(pgid: int) -> bool:
    """Whether any process is left in this process group (signal 0: nothing is sent). A group this user may not
    signal is not one of ours; macOS also answers EPERM for the instant in which a killed group holds only
    processes that have exited and are not yet reaped."""
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


@dataclass(frozen=True)
class HostEvent:
    """What happened to a session in one pass.
    - `delivered`: the message's bytes are in the process's stdin; its turn is in flight.
    - `turn_started`: the provider began the turn.
    - `turn_ended`: the turn is over. `ok` False: the provider reported it failed, or the host gave up on it
      (`detail`: timed out, the process exited, the session ended). `delivered` False: the message never reached the
      process. `denials`: the tools the provider refused in it, names only. `text`: the reply, capped
      (providers.cap_reply); for the human who sent the message only.
    - `approval_requested`: the provider is waiting for a tool to be allowed (`denials` names it).
    - `ended`: the session is over (`detail`); `undelivered` lists the queued messages that were never written.
    A `turn_ended` with `restarted_by`: the interrupt asked for that message (`interrupt_for`) ended the turn, as the
    provider said."""
    session_id: str
    kind: str
    message_id: str | None = None
    ok: bool | None = None
    delivered: bool = True
    denials: tuple[str, ...] = ()
    meta: dict[str, Any] = field(default_factory=dict)
    detail: str = ""
    undelivered: tuple[str, ...] = ()
    text: str = ""
    # `turn_ended` only: the provider TOOK the turn and ended it itself, as its adapter says (providers.Event.answered:
    # a success or an error of its own; not Codex refusing to start it). False: the provider did not take it, or the
    # host gave up on it (the process went, a timeout with no answer, a write that failed), and whether the provider
    # ever read it is not known. Never read off `ok`.
    answered: bool = False
    restarted_by: str | None = None     # turn_ended: the restart whose interrupt the provider said ended this turn
    # turn_ended: the outcome of the steer into this turn, decided here once ({"outcome", "why"}); None: it took none
    steer: dict | None = None
    # (Review round 5, ruling X) the event's identity, given when it is published into an outbox: (session id, the
    # session's incarnation, the host's publication sequence). Every queue that receives it takes it by this.
    ident: tuple | None = field(default=None, compare=False, repr=False)


@dataclass
class SteerSlot:
    """The one steer attempt of a session (the module text). `mark`: where its frame sits in `outbuf` while not all
    of it reached the process; `sent`: its bytes the pipe took. Once N's outcome is decided (`outcome`) nothing about
    it changes; a frame that was taken in part is still completed, or the process stopped."""
    uuid: str
    into: str                       # the message id of N, the turn it is bound to
    text: str
    authorized: bool = False        # an offer the node's write authority held for (part E)
    revoked: str | None = None      # its authority is lost for good (why): it is never written from then on
    refused: str | None = None      # never writable here (why): the node's own cap
    proved: bool = False            # the provider proved N's turn its own at some pass (Codex: `owns`)
    mark: Any = None
    sent: int = 0
    length: int = 0
    partial_since: float | None = None
    outcome: dict | None = None
    fenced: bool = False            # the last listing did not name `steer`: nothing is written meanwhile (S2-05)
    frame: bytes | None = None      # the frame's bytes once made (one request: a fenced frame goes again as it was)
    # Review round 3, structure 1: this slot IS the attempt's one authority record, keyed by (session, N, uuid). Its
    # contact clock (`cover_until`: authority holds while now is before it; None for a host driven without a node),
    # its break latch (`revoked`), fence, gate losses and bytes written live here and nowhere else, under `lock`,
    # which the write boundary holds across its fresh check and its non-blocking write, and which an
    # acknowledgement takes to count or to latch a break (`ack`, `contact_ok`).
    session_id: str = ""
    cover_until: float | None = None
    stopping: bool = False          # the node is stopping: set under `lock` (`steer_stopping`), never written then
    # (Host-side logging, review round 1, R1) a lock a line can be logged under (callbacks of the write gate): a
    # host lock (native, entered as `with hostlog.BOUNDARY, lock:`, R18)
    lock: Any = field(default_factory=lambda: threading.RLock(), repr=False, compare=False)
    # (R9-02) The process this attempt was taken for. The slot goes when that process is let go of
    # (`_release_steer`); a cut is only ever made for the current process's own slot.
    process: Any = field(default=None, repr=False, compare=False)
    # Claude steering (review round 1, ruling A): what the one adjudicator (`_steer_adjudicate`) has taken as
    # evidence for this attempt, before N's end: a deviation while it was live (`lost`: no S turn can be proved).
    lost: bool = False
    # (Review round 2, ruling G) The contact clock's expiry, latched on its own: write revocation (`revoked`, whose
    # first reason stays) and contact expiry are tracked apart, so an authoritative omission never masks the contact
    # running out later (a fully written attempt's hold is still cut then).
    expired: bool = False
    # (Round 3, step 2 parity) The attempt is a Claude one (its adapter holds N's end): only its contact clock is kept
    # after an omission revoked its writing; a Codex attempt's is main's.
    holds: bool = False

    def _expire(self, now: float) -> None:
        """(Under `lock`.) Past the contact clock: expired for good, and never written from then on."""
        if self.cover_until is not None and not self.expired and now >= self.cover_until:
            self.expired = True
            if self.revoked is None:
                self.revoked = "contact"

    def contact_ran_out(self, now: float) -> bool:
        """The attempt's own contact clock has run out (whatever else revoked its writing): latched, for good."""
        with hostlog.BOUNDARY, self.lock:
            self._expire(now)
            return self.expired

    @property
    def key(self) -> tuple[str, str, str]:
        return self.session_id, self.into, self.uuid

    def ack(self, sent: float, clock: Callable[[], float], about: str | None, n: Any) -> None:
        """An acknowledgement, SENT at `sent`, received now: its receipt time is `clock` read under this record's
        lock (R4-02). A hello (`about` None), or a report on `about` whose answer named `n` in
        flight. It counts for this attempt only if it is evidence for exactly this session and N; received after the
        contact ran out, it latches the break for good instead (S2-03, R2-07)."""
        with hostlog.BOUNDARY, self.lock:
            received = clock()      # (R4-02: the receipt time is read AFTER the lock is taken)
            if self.cover_until is None or self.expired or (self.revoked is not None and not self.holds):
                return      # (round 3, step 2 parity: a revoked Codex attempt's contact is main's: not extended)
            if about is not None and not (about == self.session_id and type(n) is int and str(n) == self.into):
                return
            if received >= self.cover_until:
                self._expire(received)
                return
            # (ruling G) an acknowledgement keeps the contact of an attempt whose writing an omission revoked: the
            # contact clock is its own, never masked by the revocation
            self.cover_until = max(self.cover_until, sent + STEER_CONTACT_SECONDS)

    def contact_ok(self, now: float) -> bool:
        """The contact holds at `now` (read under this lock); run out, the break is latched for good."""
        with hostlog.BOUNDARY, self.lock:
            self._expire(now)
            return self.revoked is None



class _Outbox(list):
    """(Review round 3, ruling M) The host's outbox: published events in order, each tagged with the incarnation
    of its session when it was published, so an id opened again never receives an old event, and a forgotten
    session's entries are purged. A list of HostEvent to every reader."""

    def __init__(self, host: "SessionHost"):
        super().__init__()
        self._host, self._gens = host, []

    def _gen(self, ev: HostEvent):
        s = self._host.sessions.get(ev.session_id)
        return s.gen if s is not None else None

    def append(self, ev: HostEvent) -> None:
        gen = self._gen(ev)
        if ev.ident is None:        # (ruling X) its identity, at publication
            ev = dataclasses.replace(ev, ident=(ev.session_id, gen, next(self._host._pub_seq)))
        super().append(ev)
        self._gens.append(gen)

    def extend(self, evs) -> None:
        for ev in evs:
            self.append(ev)

    def purge(self, session_id: str) -> None:
        keep = [(e, g) for e, g in zip(self, self._gens) if e.session_id != session_id]
        self[:] = [e for e, _ in keep]
        self._gens = [g for _, g in keep]

    def current(self) -> list[HostEvent]:
        return [e for e, g in zip(self, self._gens) if g is None or g == self._gen(e)]

    def remove_ident(self, ident: tuple) -> None:
        """(Ruling X) The source's half of a handoff: the entry with this identity leaves, once its taker has it."""
        for i, e in enumerate(self):
            if e.ident == ident:
                del self[i]
                del self._gens[i]
                return


@dataclass
class _Held:
    """N's end, held while a steer written into N is unresolved (Claude steering, the module text): N's native end
    exactly as it came (`end`, with no steer outcome on it), when it came (`since`), whether S's own turn was proved
    (`s_turn`), and, once the finalizer stopped the process, when (`fenced_at`), S's decided outcome (`decided`) and
    what waits behind N's end (`after`: a close's `ended`)."""
    end: HostEvent
    since: float
    s_turn: bool = False
    fenced_at: float | None = None
    decided: dict | None = None
    after: list = field(default_factory=list)
    lost: bool = False              # evidence says nothing later can prove S quiet: the finalizer, at once


@dataclass
class _Message:
    id: str
    text: str
    kind: str = "user"      # providers.TURN_KINDS: whose turn it is, passed on to the provider with the text
    # Turn correlation's no-progress budget (`_decide`, `_spent`), for a message not one byte of whose line was
    # accepted yet. `counted`: seconds of COUNTED time since it was EARNED (None: not earned, no budget). It is
    # earned at a decision point at which the session's process was verified right then and the message was in a
    # counted state (only then does it have a budget at all; nothing is remembered from reading lines: review
    # rounds 14 and 15); `counted` set is the one record of that. `counted_at`: the
    # time of the last pass that ENDED with it in a counted state (None: the last one did not). `recovered`: its one
    # 7b restart is spent. On the message itself, so they go when it goes (and survive an unstage, a restage, a
    # downgrade and a replacement process).
    counted: float | None = field(default=None, compare=False)
    counted_at: float | None = field(default=None, compare=False)
    recovered: bool = field(default=False, compare=False)


@dataclass
class Session:
    session_id: str
    agent: str
    runtime: str | None
    project: str
    cwd: str
    template: list[str]             # the runner template, scoped and with writable roots; the provider makes the argv
    provider: ProviderSession
    model: str | None = None
    thread_id: int = 0
    resume: bool = False            # the provider's session exists: the next process resumes it
    provider_id: str | None = None
    inbox: deque = field(default_factory=deque)
    child: Any = None
    proc_start: str | None = None
    ready: bool = False             # this process confirmed the session
    writing: _Message | None = None     # its turn is being written (not yet delivered)
    in_flight: _Message | None = None   # delivered; its turn has not ended
    outbuf: bytearray = field(default_factory=bytearray)
    busy_since: float | None = None     # when the turn (or a handshake the provider waits for) began
    held_since: float | None = None     # since when the next message waits for a turn of the provider's own
    gen: int = 0                        # (ruling M) this session's incarnation on this host (`_Outbox`)
    # Turn correlation (a verified Claude incarnation only): where the staged turn starts in `outbuf` while none of
    # it is accepted, and how many bytes it is (only for an adapter that asks, `barrier_before_first_byte`).
    turn_at: int | None = None
    turn_len: int = 0
    fresh_start: bool = False           # the provider refused to resume its session: the next process starts a new one
    interrupted_at: float | None = None
    # (Review round 5, ruling Z2) its leader went after the stop latch, leaving its group: registered as stopping for
    # the bulk stop, which owns it; no SIGTERM was sent for it (so no SIGKILL may come of this)
    parked: bool = False
    tee_pending: list = field(default_factory=list)     # (ruling W) transcript lines the watchdog's thread read
    stopping_since: float | None = None
    killed: bool = False
    waiting: bool = False
    denials: tuple[str, ...] = ()   # tools refused in the last turn (names only)
    ended: bool = False
    error: str = ""
    transcript_fd: int | None = None
    tee_failed: bool = False
    # (PS1) a read's tail retained after a RECOVERABLE fault: (the frame's events not yet handled, the lines not yet
    # teed or fed), with the exact child they came from (`unread_of`); handled before any newer read, never fed to
    # another process's stream. `frame_faults`: the recoverable faults of the incarnation `frame_faults_of`.
    unread: tuple | None = None
    unread_of: Any = None
    # (PS1, third review) a tail a FINAL read left (the release, the exit's settlement wait for it): the host pass it
    # was kept in; it is handled only in a later pass, never in the rest of this one (outside the drain's budget)
    unread_after: int | None = None
    frame_faults: int = 0
    frame_faults_of: Any = None
    stderr_from: int = 0           # size of the stderr log when this process started: what it wrote comes after
    # (final reads off the lock) its process ended and its stderr text is not in memory yet: its reap waits for the
    # next pass, and it takes no other step in this one (set by `_reap` only, cleared by its next call)
    final_read_wait: bool = False
    # (final reads off the lock) a supervised settlement whose final pipe reads were made (once) and whose start-mode
    # correction waits for its stderr text: the key of the process it is for (`_stderr_key`; another key is stale)
    start_mode_due: tuple | None = None
    # Access (session_access): `asked`, the word it was opened with (None: a session of its own, which runs its
    # runner as configured); `access`, what it HAS, computed from its command line when it was opened and never
    # changed by anything its process says afterwards (that can only end it).
    asked: str | None = None
    access: str | None = None
    effort: str | None = None
    # How bypass was switched off on its command line (session_access.claude_sealed): None (a `full` launch, or not
    # Claude), "inline" or "merged" (a settings file this host wrote from the runner's own: then every process of
    # the session must first say the key is in force, and no turn is written to it before it has: `checking`).
    seal: str | None = None
    # What a process said is that process's, so each is kept as THE PROCESS that said it and counts only while that
    # one is the session's live process: `sealed_by` (the key is in force), `confirmed_by` (it runs with full
    # access: Claude's `init` says bypassPermissions, Codex's answer to thread/start names dangerFullAccess).
    sealed_by: Any = None
    confirmed_by: Any = None
    # The key that proves a process is this session's (hosted_spawn.bind_key), from the hub with child sessions on:
    # every process of the session gets it in its environment (BIND_ENV), which the board's MCP server inherits.
    # `proc_bind`: the binding the LIVE process was started with. A turn is written only to a process started with
    # the binding the session has now (`unbound`, `_write`): one given or withdrawn since restarts the process first.
    bind: str | None = None
    proc_bind: str | None = None
    linger_logged: float = float("-inf")     # when a group that outlived its SIGKILL was last said in the log
    group_token: Any = None                  # its live process's entry in the node's registry (node_groups)
    # (Enabling PR, review round 1, A3) The registry key (its checkout's identity) that entry was made under, computed
    # once by `_spawn` and given to `Groups.start`; set and cleared with the live process, as `group_token` is
    group_key: Any = None
    # (Sol's review of 1d25b8e) That checkout resolved and folded (node_groups.resolve_dir), computed once by `_spawn`
    # beside the key and given to `Groups.start`; the reserved stop's barrier keeps it with no filesystem call. Set and
    # cleared with the key
    group_dir: str | None = None
    # Restart (the module text). `restart_by`: the message the caller asked to interrupt the turn `restart_into` for.
    # `restart_mark`: where the interrupt's bytes sit in `outbuf` (start, length) until all of them reached the
    # process (`restart_written`).
    restart_by: str | None = None
    restart_into: str | None = None
    restart_sent: bool = False
    restart_written: bool = False
    restart_mark: Any = None
    begun: bool = False         # the provider said the turn in flight began (`turn_started`)
    # Mid-turn steering (the module text): the slot of the steer bound to the turn in flight, and every steer uuid
    # this host ever took (a repeated offer of one is never a second attempt).
    steer: SteerSlot | None = None
    steered: set = field(default_factory=set)
    held: _Held | None = None       # N's end, held (Claude steering): N stays `in_flight` meanwhile
    # (Ownership C3-2b-3; the test-only seam) A supervised start that is pending (`_Attempt`, under the runner lock),
    # and the supervised launch whose handle is `child` once one is attached (`shimlaunch.Launch`)
    attempt: Any = None
    launch: Any = None
    # (C3-2b-3b, C; review round 1, R1 and R3) The attached supervised process's TERMINAL OBSERVATION and its
    # BOOKKEEPING, kept apart (each written only by the apply step, under the runner lock):
    # - `sup_seen`: what was seen, and what owns the checkout: None (running), "exit" (its CLI's exit: fenced
    #   STOPPING), "refused" (never started: fenced) or "lost" (the anchor gone without a proof, or an unknown status:
    #   HELD). The fence is applied AT the observation. "lost" may follow "exit" (R3: the checkout becomes HELD, the
    #   settled turn untouched); nothing follows "lost";
    # - `sup_read`: its final reads were made (once: what was consumed is never read again);
    # - `sup_settled`: its turn was settled (or failed, or requeued), once: COMPLETED bookkeeping. A step that raises
    #   leaves it unset, and a later pass finishes only what is unfinished.
    # The release is authorized only by completed bookkeeping of an "exit" or a "refused" (never "lost")
    sup_seen: str | None = None
    sup_read: bool = False
    sup_settled: bool = False
    # (C3-2b-4a, L1) this launch's start already failed (its handshake refused: `start_failed`, its message failed
    # through `_fail_start`); `_settle` then takes neither handshake branch, so no later message is failed with it.
    # Per launch: reset with `sup_seen`
    sup_start_failed: bool = False
    # (C3-2b-4a, L4) when this launch's terminal shim status was FIRST observed (the host's monotonic clock): the
    # proof-pending deadline counts from here, and nothing resets it but a new launch (reset with `sup_seen`)
    sup_over_since: float | None = None
    # (C3-2b-4a, review round 1, R1) its proof-pending deadline expired (`_expire_proof`): ended, its checkout held;
    # a release AUTHORIZED before the expiry may still be applied on a genuine proof (once), nothing else. Per launch.
    # (C3-2b-4b-1, P3(a)) The expiry's reason (None: not expired), kept so an ending step that raised is finished with it
    sup_expired: str | None = None
    # (C3-2b-4b-1, S1 to S4) the attached launch's command capability (`shimchild.ShimCommands`: TERM and KILL to its
    # supervisor, never a number), and the command still to DELIVER ("TERM" or "KILL"; None: none, or the last was
    # QUEUED or CLOSED). Delivery is apart from the node's stop-intent clock (`stopping_since`). Per launch
    sup_commands: Any = None
    sup_cmd: str | None = None
    # (C3-2b-4b-1) the reason a turn still unsettled when its exit is settled is failed with, given by a stop's route
    # that did not fail it itself (a broken stdin write; a self-stop whose fence met a busy registry), unless the
    # launch was REFUSED (L5: the turn never reached a process, and is put back). Per launch
    sup_stop_reason: str | None = None
    # (Review 3, finding 1) the id of the message that reason belongs to (the turn in flight or being written, else
    # the starting message at the head of the inbox, when it was kept): it fails THAT message only, never a later one
    sup_stop_for: str | None = None
    # (Supervisor review fixes, R6) whether that reason is a broken pipe's (retried after a refused launch) rather than
    # a route's decision (failed once, a refused launch included)
    sup_stop_retry: bool = False
    # (Review, findings 2 and 3) a stop asked whose fence met a BUSY registry: kept, and retried by `_kill_if_due` on
    # every pass of the loop and of the deadline watchdog, whatever the hub's contact; its stdin is cut off meanwhile
    sup_stop_wanted: bool = False
    # (Review 2, finding 1) a session END a route asked (a close, a fatal frame, a host error) whose stop met a BUSY
    # registry: nothing was settled; the end is made (`_end`) once the kept stop commits, or at the exit's settlement
    sup_end_wanted: str | None = None
    # (C3-2b-6, Sol's Q2) a supervised steering stop that met a busy registry: its stdin is cut and its stop kept
    # (`sup_stop_wanted`), and its decision is kept here, KEYED to the launch, N and S: (launch, N, S's uuid or None,
    # the route's kind, its reason). Committed once, by `_kill_if_due`, after the kept stop commits, only while the
    # key still matches; dropped otherwise, and at the detach (a replacement never sees it)
    sup_steer: tuple | None = None
    # (C3-2b-4c, Q1) the cleanup stop of a CLI that exited by itself while its supervisor runs (a member of its group
    # lives): asked once per launch, after its natural exit is settled (`_sup_cleanup`)
    sup_cleanup: bool = False
    # (C3-2b-4a, L5) refused supervised starts of the message at the head of the inbox: (its id, how many, when the
    # next start may be reserved); kept across launches (a refused launch is released and replaced), keyed by the message
    refused_starts: tuple | None = None

    @property
    def supervised(self) -> bool:
        """(C3-2b-3, A; C3-2b-3b, A) THE predicate: this session's attached process is a supervised one. Decided from
        the attached child's KIND alone, the narrow view (never from the configuration, which may change between a
        spawn and a stop): every site asks this, through `SessionHost._supervised`."""
        return isinstance(self.child, SupervisedView)

    @property
    def unbound(self) -> bool:
        """Its live process was started with another binding than the session has now (given, or withdrawn)."""
        return self.child is not None and self.proc_bind != self.bind

    @property
    def sealed(self) -> bool:
        return self.child is not None and self.sealed_by is self.child

    @property
    def checking(self) -> bool:
        """Its process has been asked whether bypass is switched off in it and has not said so: no turn yet."""
        return self.seal == "merged" and self.child is not None and not self.sealed

    @property
    def full_confirmed(self) -> bool:
        """The session's LIVE process said it runs with full access. Not one that is gone, going down or has
        exited, and not the one before it: nothing has to be cleared for that, the process is simply another.
        (C3-2b-3) A supervised process is never taken as confirmed here: its `poll()` reads a file, which no caller
        under the runner lock may cause, and its reads are C3-2b-4's (the narrower answer: `ceiling` says workspace)."""
        if self.supervised:
            return False
        return (self.child is not None and self.confirmed_by is self.child and self.stopping_since is None
                and self.child.poll() is None)

    @property
    def ceiling(self) -> str | None:
        """The most a CHILD of this session may have now. Its own access, except that `full` counts only while the
        process that confirmed it is alive: what a session was started as is not yet what the CLI accepted, and
        what one process accepted says nothing about the next."""
        return "workspace" if self.access == "full" and not self.full_confirmed else self.access

    @property
    def dormant(self) -> bool:
        """No process: the next message starts one."""
        return self.child is None and not self.ended

    @property
    def busy(self) -> bool:
        return self.writing is not None or self.in_flight is not None

    @property
    def state(self) -> str:
        if self.ended:
            return "ended"
        if self.waiting:
            return "waiting"
        if self.attempt is not None and self.child is None and self.attempt.withdrawn() is None:
            # (C3-2b-3) a supervised start is pending: as a process that is starting; (C3-2b-3b Part 0.e, N4) not one
            # that was withdrawn (a shutdown's final status says what main says of a session with no process)
            return "starting"
        if self.busy:
            return "running" if self.ready else "starting"
        if self.child is not None and self.stopping_since is None and (
                self.checking or (not self.ready and self.provider.waits_for_ready)):
            return "starting"
        return "idle"


DRY_RUN_ID = "00000000-0000-4000-8000-000000000000"
BINDING_CHANGED = ("the session's binding changed while this turn was being written to its process, so it was not "
                   "delivered (the process was stopped; send the message again)")
# The environment variables of a session's binding (hosted_spawn.HOSTED_ENV, KEY_ENV), named here so that the node
# does not import the hub's module.
BIND_ENV = ("AGENT_COMMS_HOSTED_SESSION", "AGENT_COMMS_HOSTED_KEY")


def _toml_item(v: Any) -> str | None:
    """One entry of an `env_vars` list as TOML (a name, or a table of strings), or None when it is neither."""
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, dict) and all(isinstance(k, str) and k.replace("_", "").isalnum() and isinstance(x, str)
                                   for k, x in v.items()):
        return "{" + ", ".join(f"{k} = {json.dumps(x)}" for k, x in v.items()) + "}"
    return None


def bound_template(template: list[str], bind: str | None, codex_config: dict | None = None) -> list[str]:
    """A Codex runner of a session with a binding: Codex starts an MCP server with a small fixed environment, not
    its own, so it is told to pass the two binding variables on to the board's server: `-c
    mcp_servers.agent-comms.env_vars=[...]`, the list in force for that server with the two names added. In force:
    the runner's own last `-c` of that key, else the user's Codex configuration (`codex_config`, its config.toml,
    read only). Seen with codex-cli 0.171.0 (`codex mcp get --json` in a private CODEX_HOME): such a `-c` replaces
    that one key of a server the TOML defines and keeps the rest; a `-c` for a server Codex has no entry for makes an
    entry with no transport, and Codex refuses to start ("invalid transport"). So the server's entry is first
    resolved as Codex would use it (`_effective_server`: config.toml with the runner's `-c` values over it), and the
    list is added only to a stdio server (`command`, no `url`): never to a URL server, also not one a runner's `-c`
    names for something else (a tool's approval), and never to a server that is not there. Without
    it the session's board server has no binding, and the spawn tools refuse it as hosted (never taking it for
    anything else when it can be seen inside the session: hosted_spawn.LOOKS_HOSTED). A Claude runner needs nothing:
    Claude Code gives an MCP server its own environment."""
    if bind is None or not template or os.path.basename(template[0]) != "codex":
        return template
    entry = _effective_server(template, codex_config)
    if entry is None or not isinstance(entry.get("command"), str) or "url" in entry:
        return template         # no such server, one this host cannot read, or not a stdio one: nothing to pass on
    current: Any = entry.get("env_vars", [])
    if not isinstance(current, list):
        return template
    names = {v if isinstance(v, str) else v.get("name") for v in current if isinstance(v, (str, dict))}
    merged = list(current) + [n for n in BIND_ENV if n not in names]
    items = [_toml_item(v) for v in merged]
    if any(x is None for x in items):
        return template
    return [*template, "-c", f"mcp_servers.{session_access.BOARD_SERVER}.env_vars=[{', '.join(items)}]"]


def _effective_server(template: list[str], codex_config: dict | None) -> dict | None:
    """The board server's entry as Codex would use it: the user's config.toml entry (read only), with the runner's
    own `-c mcp_servers.agent-comms...` values (in every form the Codex adapter takes) applied over it in order, as Codex applies them (a value it cannot read
    as TOML is a string). None when there is no such server, or when this host cannot tell what it is (a value it
    cannot place). Its transport is then known: `command` (stdio) or `url` (HTTP), whatever key a `-c` set (a tool's
    approval, say)."""
    import copy
    import tomllib
    servers = (codex_config or {}).get("mcp_servers") if isinstance(codex_config, dict) else None
    base = servers.get(session_access.BOARD_SERVER) if isinstance(servers, dict) else None
    entry: Any = copy.deepcopy(base) if isinstance(base, dict) else None
    name = f"mcp_servers.{session_access.BOARD_SERVER}"
    from .providers.codex import config_values
    try:
        given = config_values(template)     # the adapter's own reading: `-c k=v`, `-ck=v`, `--config=k=v`, ...
    except ValueError:
        return None                         # a runner the adapter refuses anyway: nothing is added to it
    for value in given:
        key, sep, raw = value.partition("=")
        key = key.strip()
        if not sep or not (key == name or key.startswith(name + ".")):
            continue
        try:
            val = tomllib.loads("x = " + raw)["x"]
        except (tomllib.TOMLDecodeError, KeyError):
            val = raw
        path = [p for p in key[len(name):].split(".") if p]
        if not path:
            if not isinstance(val, dict):
                return None
            entry = copy.deepcopy(val)
            continue
        entry = entry if isinstance(entry, dict) else {}
        cur = entry
        for part in path[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = cur[part] = {}
            cur = nxt
        cur[path[-1]] = val
    return entry if isinstance(entry, dict) else None


def codex_config_of(env: dict[str, str]) -> dict | None:
    """The Codex configuration a process with this environment would load (CODEX_HOME, else ~/.codex), read only:
    what `bound_template` merges with. None when there is none, or it cannot be read."""
    import tomllib
    home = env.get("CODEX_HOME") or (os.path.join(env["HOME"], ".codex") if env.get("HOME") else None)
    if not home:
        return None
    try:
        with open(os.path.join(home, "config.toml"), "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def runner_dir(template: list[str]) -> str | None:
    """The one directory a runner can be a session in, when it names one itself (a Codex runner's `--cd` with a
    path: a hosted session works in the directory its node starts it in, so that path is the only one it may be).
    None: any run directory."""
    if template and os.path.basename(template[0]) == "codex":
        from .providers.codex import named_directory
        return named_directory(template)
    return None


def child_words(config: DispatchConfig, template: list[str]) -> list[str]:
    """The access words a CHILD session of this runner can be started at on this machine: for each word, what
    opening such a session does to the template (session_access.prepare and claude_launch, the adapter's own argv),
    tried here without starting or writing anything. Empty: no adapter for its CLI (Codex with `[dispatch.sessions]
    codex` off), or a runner the adapter refuses at every word (a Codex runner with `--approve-for-me`). `full` is
    in it only where this machine allows full access. For a runner that names its own directory (`runner_dir`) the
    words are those it has IN that directory: whether a child would run there is checked when one is asked for."""
    factory = providers.provider_for(template, codex=config.sessions.codex)
    if factory is None:
        return []
    words, cwd = [], runner_dir(template)
    for word in session_access.LEVELS:
        try:
            prep = session_access.prepare(template, word, allow_full=config.sessions.allow_full_access, cwd=cwd)
            launch = prep.template
            if os.path.basename(launch[0]) == "claude":
                launch, _ = session_access.claude_launch(launch, cwd)
            provider = factory()
            if cwd is not None and getattr(provider, "runs_in", None) is not None:
                provider.runs_in(cwd)
            if prep.configure is not None:
                provider.configure(access=prep.configure, effort=None)
            provider.argv(launch, session_id=DRY_RUN_ID, resume=False, model=None)
        except Exception:
            continue
        words.append(word)
    return words


@hostlog.entries       # (host-side logging) every public method is an entry point: its lines are written as it returns
class SessionHost:
    def __init__(self, config: DispatchConfig, log_dir: Path, *, timeout_minutes: float | None = None,
                 kill_grace_seconds: float | None = None, spawner: Callable[..., Any] = spawn_piped,
                 clock: Callable[[], float] = time.monotonic, probe: Callable[[Any, Any], str] = probe_process,
                 start_of: Callable[[int], Any] = process_start,
                 signal_group: Callable[[int, int], None] = _signal_group,
                 sleep: Callable[[float], None] = time.sleep,
                 group_alive: Callable[[int], bool] = group_alive,
                 group_absent: Callable[[int], bool] | None = None,
                 provider_for: Callable[[list[str]], Callable[[], ProviderSession] | None] | None = None,
                 handshake_seconds: float = HANDSHAKE_SECONDS, supervision: Supervision | None = None):
        self.config, self.log_dir, self.spawner, self.clock = config, Path(log_dir), spawner, clock
        # (Ownership C3-2b-3) TEST-ONLY: None in production (no caller under agent_comms/ passes it, no config key
        # selects it). Set, a selected session's process is started through the supervisor in two phases (`_reserve`
        # under the runner lock, `run_attempt` off it, `attach_attempts` under it again); `_attempts` are the pending
        # ones, in the order they were reserved (touched only under the runner lock, and by the loop thread)
        self.supervision = supervision
        # (C3-2b-4a, L4) how long a supervised launch may stay proof-pending (its shim's end observed, no proof result
        # applied) before the deadline watchdog ends it with its checkout HELD; set by the node's runner from its
        # shutdown budget (`node_sessions.shutdown_bound`); None: no runner, no watchdog, no expiry
        self.proof_deadline: float | None = None
        # (C3-2b-4a, review round 1, R2) the proof reads, off the loop thread: requested and collected by the loop only
        self.readers = ProofReaders()
        # (C3-2b-4b-2, H3) the shutdown's releases, off its own thread; (review 3, finding 1) its reads and its releases
        # run on workers the loop starts before any shutdown (`run_attempt`)
        self.readers.workers = WatchPool(PROOF_READERS_MAX, "supervised-watch-reader")
        self.releasers = ReleaseWorkers(WatchPool(2, "supervised-watch-release"))
        # (C3-2b-4c, Q2) the parked launches handed to a release worker (the sweep's, the watch's): launch id -> its
        # launch, its handle closed once its job is over and it was released (`_close_parked`; review F2)
        self._swept: dict[str, Any] = {}
        self._attempts: list[_Attempt] = []
        self._attempt_seq = itertools.count(1)
        self.probe, self.start_of, self.signal_group, self.sleep = probe, start_of, signal_group, sleep
        # Codex has an adapter only on a machine that turned it on ([dispatch.sessions] codex = true).
        self.provider_for = provider_for or (
            lambda template: providers.provider_for(template, codex=config.sessions.codex))
        self.group_alive = group_alive
        # (Ownership until verified exit, C1) The membership half of the release rule's proof (node_groups
        # `group_absent`: a complete listing of the group with no member). A host given its own group probe and no
        # proof (a test's fake processes) proves absence by that probe.
        self.group_absent = group_absent if group_absent is not None else (
            node_groups.group_absent if group_alive is globals()["group_alive"] else (lambda pgid: not group_alive(pgid)))
        self.handshake_seconds = float(handshake_seconds)
        if not self.handshake_seconds > 0:
            raise ValueError("handshake_seconds must be positive")
        self.timeout_minutes = float(config.timeout_minutes if timeout_minutes is None else timeout_minutes)
        if not self.timeout_minutes > 0:
            raise ValueError("timeout_minutes must be positive")
        self.kill_grace = float(config.kill_grace_seconds if kill_grace_seconds is None else kill_grace_seconds)
        self.sessions: dict[str, Session] = {}
        # Asked at the moment a turn is about to be written, and again before every later write of the same turn
        # (a pipe can take it in pieces). False before anything of it is buffered keeps the message in the session's
        # inbox; False once it is on its way withdraws it (TURN_WITHDRAWN). Its caller's rule: a child session's
        # parent must still be what the child needs.
        self.turn_gate: Callable[[Session], bool] | None = None
        # (DESIGN_NOTES_FINAL_READS.md) A node's host makes a process's final file reads off its runner's lock
        # (`enable_final_reads`, by the runner): the stderr log through `final_reads`, and the provider ids' file from
        # its copy in memory (`_ids_mem`, as this host last read or wrote it). None: main's reads, in place.
        self.final_reads: FinalReads | None = None
        self._ids_mem: dict | None = None
        # (The orchestrator's option 1) what is left of this pass's budget for waiting, under the runner lock, on a
        # read's result (FINAL_READ_LOCKED_BUDGET, granted by the pass's look; none until a look grants it)
        self._locked_wait_left = 0.0
        # (Sol's review of f04c435, findings 1 and 2) records of the provider ids' file waiting for a copy of it; the
        # current whole-file read of it on a worker, if any
        self._ids_pending: dict = {}
        self._ids_key: tuple | None = None
        self._ids_reads = 0
        # Every process group this host starts, and every one it stops, is in the node's one registry (node_groups:
        # nothing starts in a directory holding a group being stopped). node.Node shares it with its dispatched runs.
        from .node_groups import Groups
        self.groups = Groups()
        self._group_seq = itertools.count(1)
        # Asked at the moment a session's process would be started, for every start (node_sessions sets it: a slot
        # within max_live). False: the message waits in the inbox and the start is asked again on a later pass.
        self.admit: Callable[[Session], bool] | None = None
        # Asked before every process start and every new turn written to a process (node_sessions sets it: not while
        # the node is past its self-stop deadline, until a listing fetched since has been applied). False: nothing
        # starts and no turn is taken from the inbox; the messages wait there, and nothing is failed.
        self.may_start: Callable[[], bool] | None = None
        # The same question with no side effect (node_sessions: `may_start` itself sets the node's latch at the
        # self-stop deadline): read by turn correlation's budget accounting only, which must change nothing main
        # would not (review round 13). Not set: `may_start` is read instead (a test's, with no side effect).
        self.may_start_query: Callable[[], bool] | None = None
        self._in_tick = False       # `tick` is not re-entrant
        self._passes = 0            # (PS1, third review) host passes begun: a final read's retained tail waits a pass
        # Asked before every write of a steer's bytes (node_sessions sets it: the node's write authority, part E, for
        # this session and its turn in flight). False: nothing of the steer is written now.
        self.steer_authority: Callable[[Session], bool] | None = None
        # A test's hook at the steer write boundary (`_steer_write`): called with "before" and "after" and the
        # session, outside the attempt's lock. None in production.
        self.steer_write_hook: Callable[[str, Session], None] | None = None
        # The drain's budget for the host pass under way (`tick`, `steer_deadlines`): None outside one, else the
        # deadline (None until the pass's first drain) every drain in it shares (`_drain_before_stop`).
        self._drain_pass = False
        self._drain_deadline: float | None = None
        # Review round 5, R5-01: THE steering stop latch. Set once, with every held record marked, under
        # `_steer_stop_lock` (`steer_stopping`); a slot is installed under the same lock (`steer_offer`), so one
        # installed after the latch is born stopped. The write boundary reads it inside the record's critical section.
        self.steer_stopped = False
        # (R7-04) A stop has begun (`steer_stopping` was called, its latch perhaps not set yet): a drain takes no next
        # batch, so a waiting stop never loses the latch's lock to it.
        self._stop_pending = False
        # A stop of every turn (`stop_turns`, `stop_all`), or an unexpected error's end of a session (rule 5), is under
        # way: a held end (Claude steering) is published at its point, at once, reading nothing more.
        self._at_once = False
        # A test's hook at a slot's installation (`steer_offer`): "before" and "after" outside the latch's lock,
        # "inside" under it. None in production.
        self.steer_install_hook: Callable[[str, Session], None] | None = None
        # Tests' hooks: at a cut, before it takes ownership under the latch's lock (`_steer_cut`), and before each of a
        # drain's reads (`_drain_reads`). None in production.
        self.steer_cut_hook: Callable[[Session], None] | None = None
        self.steer_drain_hook: Callable[[Session], None] | None = None
        # (Review round 2, ruling J) asked at every write of a steer's bytes, in the write gate only: the hub can take
        # this session's steer (a Claude one: the hub names `held`). Never part of the attempt's authority.
        self.steer_capable: Callable[[Session], bool] | None = None
        self._recovered = False
        self._next_message = 0
        # Runner key -> window -> the latest plan usage a session of that runner's provider reported for it (`usage`
        # events), with when (`at`, this host's clock). Read by the node's hello from another thread: under
        # `usage_lock` (`note_usage`).
        import threading
        self.usage: dict[str, dict] = {}
        self.usage_lock = threading.Lock()
        # The steering stop latch's (above): THE cutoff lock, a host lock (native, `with hostlog.BOUNDARY, ...:`, R18: no log handler runs on a
        # thread that holds it)
        self._steer_stop_lock = threading.RLock()
        # (Review round 2, ruling I) Every event the host publishes goes here at the moment of publication; `tick`,
        # `close`, `cancel`, `stop_turns` and `stop_all` return it, emptied, when they return. An exception that
        # escapes one of them leaves it as it is, and the next of them delivers it: exactly once.
        self._pub_seq = itertools.count(1)      # (ruling X) the publication sequence of every event
        # (Ruling X) True for a host driven by a node (SessionRunner): a public call returns what the outbox holds and
        # leaves it there; the node takes each event (put, by its identity) and only then removes it (`ack`).
        self.keep_outbox = False
        self._outbox: _Outbox = _Outbox(self)
        # (Ruling T) The thread making a claim's decision or a reserved stop's commit under the cutoff lock: a held
        # end published there saves nothing (`_emit_hold`: the loop's next tick saves). Its only reader since the
        # logging PR (host-side logging: every line is deferred; nothing about logging is decided here).
        self._claimer: int | None = None
        self._gens = itertools.count(1)     # (ruling M) each opened session's incarnation, for the outbox's entries
        self._defer_save = False    # (ruling H) a stop of every turn: held publications persist after every SIGTERM
        self._save_due = False      # (round 4, ruling T) a save the watchdog's path left to the loop's next tick
        # (PS1b, A1) a save owed after a recoverable fault (never `_save_due`: its unguarded save in `tick` would raise
        # on every pass while a disk stays full): when the guarded retry may next try, and its current wait
        self._save_owed = False
        self._save_retry_at = 0.0
        self._save_wait = SAVE_RETRY_FIRST

    # ------------------------------------------------------------ local state (survives a host restart)

    @property
    def sessions_dir(self) -> Path:
        return self.log_dir / SESSIONS_DIR

    def transcript_path(self, session_id: str) -> Path:
        return self.sessions_dir / f"{validate_session_id(session_id)}.jsonl"

    def _state_path(self) -> Path:
        return self.log_dir / STATE_FILE

    def _load_state(self) -> dict:
        try:
            data = json.loads(self._state_path().read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        if on_watch():
            # (Review round 5, ruling W) never on the watchdog's thread, whatever path reached here: the loop's next
            # tick saves (a stalled or failing disk cannot hold up a due SIGKILL or fence)
            self._save_due = True
            return
        self.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # (C3-2b-3) A supervised process is recorded with NO pid: its record is the supervised-launch journal (restored
        # HELD at the next start), and the legacy recovery (`recover`: `stop_verified`) signals a recorded pid by
        # number, which must never reach a shim
        # (Delivery D2b) With the report journal on, the node's runner sets `unsettled` (session id -> the message
        # whose turn ended here and whose end is not yet durable): that `turn` is kept until the end is, so a
        # restart's recovery has it even when the runner's own record of what it handed over is missing or behind.
        kept = self.unsettled() if getattr(self, "unsettled", None) is not None else {}
        data = {s.session_id: {"pid": None if s.supervised else getattr(s.child, "pid", None),
                               "proc_start": None if s.supervised else s.proc_start, "cwd": s.cwd,
                               "resume": s.resume,
                               "turn": (s.in_flight or s.writing).id if s.busy else kept.get(s.session_id)}
                for s in self.sessions.values() if s.child is not None or s.session_id in kept}
        tmp = self._state_path().with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
            # (PS1b, review) the whole payload, or no replacement: a filesystem out of space can take part of it; the
            # rest is written, and a write that takes nothing (or raises) fails the save before `os.replace`, so the
            # previous state file stays and an owed save stays owed. One write when it takes everything, as on main.
            payload = memoryview(json.dumps(data).encode())
            while payload:
                n = os.write(fd, payload)
                if n <= 0:
                    raise OSError(errno.ENOSPC, "the state file took no bytes")
                payload = payload[n:]
        finally:
            os.close(fd)
        os.replace(tmp, self._state_path())
        if self._save_owed:
            # (PS1b, A1) the state file was replaced: an owed save is paid, whoever made this save
            self._save_owed, self._save_wait = False, SAVE_RETRY_FIRST
            log.info("the sessions' state is saved again")

    def _owe_save(self, e: BaseException) -> None:
        """(PS1b, A1) A state save after a frame's commit point failed: a save is owed. The first failure is said once
        (the exception's TYPE only); the guarded retry (`_retry_owed_save`) writes the CURRENT state later."""
        if not self._save_owed:
            self._save_owed, self._save_wait = True, SAVE_RETRY_FIRST
            self._save_retry_at = self.clock() + SAVE_RETRY_FIRST
            log.warning("the sessions' state could not be saved (%s); it is retried", type(e).__name__)

    def _retry_owed_save(self) -> None:
        """(PS1b, A1; on the loop, in `tick`, before the pass) The owed save, when its wait is over: the current state
        written (`_save_state`); a failure is never raised out of the pass, it doubles the wait (up to SAVE_RETRY_MAX)
        and says nothing more. Nothing when nothing is owed."""
        if not self._save_owed or self.clock() < self._save_retry_at:
            return
        try:
            self._save_state()
        except Exception:
            self._save_wait = min(self._save_wait * 2, SAVE_RETRY_MAX)
            self._save_retry_at = self.clock() + self._save_wait

    def _provider_ids(self) -> dict[str, str]:
        """session id -> the provider's own id, as recorded when a process confirmed the session. (Final reads off
        the lock) What it read is also kept in memory (`_ids_mem`), the copy `_record_fresh_start` takes: what the
        file holds (no file, or content that is not a record, are main's `{}`, and stay so). A read that FAILS (any
        other OSError: a moment's EACCES, EIO, EMFILE) says nothing of what the file holds: the copy is left as it was
        (Sol's review, finding 2: a correction must not write a failed read's `{}` over its siblings' records)."""
        known = True
        try:
            text = (self.log_dir / PROVIDER_FILE).read_text()
        except OSError as e:
            text, known = None, isinstance(e, FileNotFoundError)
        except ValueError:
            text = None     # (Sol's review of 6115ce9, finding 2: invalid UTF-8, main's ValueError: not a record, {})
        ids = self._parse_ids(text)
        if known:
            self._ids_mem = dict(ids)
        return ids

    @staticmethod
    def _parse_ids(text: str | None) -> dict[str, str]:
        """The file's text as `_provider_ids` takes it (None, or content that is not a record: `{}`)."""
        try:
            data = json.loads(text) if text is not None else None
        except ValueError:
            data = None
        return {k: v for k, v in data.items() if isinstance(k, str) and providers.SESSION_ID_RE.fullmatch(k)
                and (v is None or providers.valid_provider_id(v))} if isinstance(data, dict) else {}

    # (Sol's review of f04c435, findings 1 and 2) On a node (`final_reads` set) the provider ids' file is never read
    # under the runner lock: every record is made from the copy in memory (this host is the file's one writer, so the
    # copy is what the file holds: main's outcome). The file is read at the runner's start and by the pass's look (no
    # lock) while there is no copy; a start-mode correction with no copy reads it on a worker, within the pass's budget.
    # A record that cannot be made for want of a copy is kept (`_ids_pending`) and written as soon as a copy is known.

    def _ids_copy(self) -> dict | None:
        """(On a node) The file as this host last read or wrote it, with the records still waiting for a copy on top;
        None: no copy yet (every read of it failed)."""
        if self._ids_mem is None:
            return None
        ids = dict(self._ids_mem)
        for sid, value in self._ids_pending.items():
            if value is _NO_RECORD:
                ids.pop(sid, None)
            else:
                ids[sid] = value
        return ids

    def _supersede(self, session_id: str, value: Any) -> None:
        """(Sol's review of 8c21561) A newer record for a session replaces the one still waiting for it: an older
        waiting record is never written over a newer one (a failed write keeps the NEWER one waiting)."""
        if session_id in self._ids_pending:
            self._ids_pending[session_id] = value

    def _keep_pending(self, session_id: str, value: Any) -> None:
        """(On a node, no copy) A record kept until a copy is known (`_ids_known`); said once, with no content."""
        self._ids_pending[session_id] = value
        log.warning("session %s: its provider id's record waits until %s can be read", session_id, PROVIDER_FILE)

    def _ids_known(self) -> None:
        """A copy is known now: the records that waited for one are written, on top of it. (Sol's review of 6115ce9,
        finding 3) They keep waiting until a write that holds them SUCCEEDS (`_write_provider_ids`): a write that fails
        loses none of them, and the next pass's look tries again."""
        if not self._ids_pending or self._ids_mem is None:
            return
        ids = self._ids_copy()
        if ids == self._ids_mem:
            self._ids_pending = {}      # (the file holds them already)
            return
        self._write_provider_ids(ids)

    def _ids_submit(self, session_id: str | None) -> None:
        """(A node, no copy; no lock, or under it: only enqueues) The whole file's read handed to `FinalReads`. One at a
        time: while a read of it is still outstanding, or still holds a worker (given up but never returned), none
        more is made, so a stalled file holds at most one worker."""
        fr = self.final_reads
        key = self._ids_key
        if key is not None and (key in fr.outstanding or key in fr.running):
            return
        self._ids_reads += 1
        self._ids_key = (IDS_READ, self._ids_reads)
        fr.submit(self._ids_key, session_id, self.log_dir / PROVIDER_FILE, 0, whole=True)

    def _ids_take(self) -> None:
        """(A node) A whole-file read's result, if it came and there is still no copy, taken as the copy."""
        if self._ids_mem is not None or self._ids_key is None:
            return
        got = self.final_reads.result(self._ids_key)
        if got is not None and got.startswith(WHOLE_READ):
            self._ids_mem = self._parse_ids(got[len(WHOLE_READ):])

    def _ids_read_locked(self, session_id: str) -> dict | None:
        """(Under the runner lock, a node, no copy) The file read on a worker (`FinalReads`, the whole file), waited
        for out of the pass's one budget; a copy if it came (the waiting records written on top), else None."""
        self._ids_submit(session_id)
        self._wait_locked(self._ids_key)
        self._ids_take()
        if self._ids_mem is None:
            return None
        self._ids_known()
        return self._ids_copy()

    def _record_provider_id(self, session_id: str, provider_id: str | None) -> None:
        """Keep (or, with None, drop) the provider's id for a session. Only an id that is not the session id itself
        is worth a record. A record that cannot be written costs the conversation at the next restart, not now.
        Recording an id also replaces a fresh-start mark (below): the new session is the one to resume from now on."""
        keep = providers.valid_provider_id(provider_id) if provider_id != session_id else None
        if self.final_reads is not None:
            ids = self._ids_copy()          # (a node: never read under the runner lock)
            if ids is None:
                self._keep_pending(session_id, _NO_RECORD if keep is None else keep)
                return
            self._supersede(session_id, _NO_RECORD if keep is None else keep)
        else:
            ids = self._provider_ids()
        if keep is None:
            if session_id not in ids:
                return
            del ids[session_id]
        elif ids.get(session_id) == keep:
            return
        else:
            ids[session_id] = keep
        self._write_provider_ids(ids)

    def _record_fresh_start(self, session_id: str) -> None:
        """The provider refused to resume its session for this one: the next process must start a NEW one, whatever
        anybody else still believes. Kept as the session's entry with no id (JSON null) until the new session's id
        takes its place. `open` reads it after a restart and lets it overrule the caller's `resume`: the hub may
        never have heard of the refusal (the node died before its report), and would send the session back into the
        same refused resume."""
        # (final reads off the lock) a node's host takes the file as it last read or wrote it, from memory: on this path
        # (the start-mode correction, at a process's end, under the runner lock) the file is written, never read here.
        # This host is the file's one writer, so that copy is what the file holds. With no copy (every read of it so
        # far failed) it is read on a worker within the pass's budget: readable, the mark is written beside its
        # siblings' records before the failure is published, as main writes it. Still none: the mark waits, and is
        # written once a copy is known (the pass's look reads the file again, off the lock); never written over
        # records it does not know
        if self.final_reads is not None:
            ids = self._ids_copy()
            if ids is None:
                ids = self._ids_read_locked(session_id)
            if ids is None:
                self._keep_pending(session_id, None)
                return
            self._supersede(session_id, None)
        else:
            ids = self._provider_ids()
        if session_id in ids and ids[session_id] is None:
            return
        ids[session_id] = None
        self._write_provider_ids(ids)

    def _write_provider_ids(self, ids: dict[str, str | None]) -> None:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = self.log_dir / PROVIDER_FILE
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, json.dumps(ids).encode())
            finally:
                os.close(fd)
            os.replace(tmp, path)
            self._ids_mem = dict(ids)       # (what the file holds now: written whole)
            # (Sol's review of 6115ce9, finding 3) a record that waited for a copy goes only once a write holds it
            self._ids_pending = {k: v for k, v in self._ids_pending.items()
                                 if not ((k not in ids) if v is _NO_RECORD else (k in ids and ids[k] == v))}
        except OSError as e:
            log.warning("could not record the providers' session ids in %s (%s)", PROVIDER_FILE, hostlog.facts(e))

    def keep_provider_ids(self, session_ids) -> None:
        """Drop the recorded provider ids of every session not named here (the hub no longer lists them)."""
        if self.final_reads is not None:
            ids = self._ids_copy()          # (a node: never read under the runner lock)
            if ids is None:
                return      # (main's failed read: `{}`, nothing to drop)
            # (a record waits only for a session of this host; one leaves it by `forget`, whose own record, the
            # drop, supersedes what waited: so nothing dropped here is waiting)
        else:
            ids = self._provider_ids()
        kept = {k: v for k, v in ids.items() if k in session_ids or k in self.sessions}
        if kept != ids:
            self._write_provider_ids(kept)

    def recover(self) -> dict[str, dict]:
        """Once, before this host starts anything: stop the session processes an earlier host on this machine left.
        Only a process whose pid still leads its own group and whose start time matches the record is signalled
        (SIGTERM, then SIGKILL after the grace period), and a group one of those led is killed even when its leader
        went on SIGTERM and a member did not. Returns what was recorded, per session id: `stopped` (a live process
        was signalled), `turn` (the message whose turn was in flight: it is lost, never replayed) and `resume` (the
        provider's session exists, so reopening it should resume)."""
        if self._recovered:
            return {}
        self._recovered = True
        left = {k: d for k, d in self._load_state().items()
                if isinstance(k, str) and providers.SESSION_ID_RE.fullmatch(k) and isinstance(d, dict)}
        stopped = set(stop_verified([(d.get("pid"), d.get("proc_start")) for d in left.values()], probe=self.probe,
                                    signal_group=self.signal_group, sleep=self.sleep, grace=self.kill_grace))
        # stop_verified kills only a pid that still verifies after the grace period. A leader that exited on SIGTERM
        # no longer does, yet a tool process in its group may have ignored the signal: a resumed session must not
        # start beside it. Only groups whose leader was verified and signalled above are touched.
        lingering = [pid for pid in stopped if self.group_alive(pid)]
        for pid in lingering:
            self.signal_group(pid, signal.SIGKILL)
        deadline = self.clock() + self.kill_grace
        while any(self.group_alive(pid) for pid in lingering) and self.clock() < deadline:
            self.sleep(0.2)
        if left or self._state_path().exists():
            self._save_state()
        return {k: {"stopped": d.get("pid") in stopped, "resume": d.get("resume") is True,
                    "turn": d["turn"] if isinstance(d.get("turn"), str) else None} for k, d in left.items()}

    # ------------------------------------------------------------ the caller's side

    def open(self, session_id: str, *, agent: str, project: str, runtime: str | None = None, model: str | None = None,
             resume: bool = False, thread_id: int = 0, access: str | None = None, effort: str | None = None,
             cwd: str | None = None, bind: str | None = None) -> Session:
        """Register a session. Nothing starts until it has a message. `resume`: the provider already has this session
        (an earlier host ran it). `access`: the access word it is to run at (session_access; None: as its runner has
        it), `effort`: one of session_access.EFFORTS, `cwd`: its run directory when that is not the project's
        checkout (a child session's own worktree). Raises when this machine cannot host it: no runner, no adapter
        for the runner's CLI, no run directory, a runner or model that cannot be used, an access level this machine
        does not grant."""
        validate_session_id(session_id)
        validate_model(model)
        session_access.effort(effort)
        if session_id in self.sessions:
            raise ValueError("session is already open on this host")
        template = self.config.runner_for(agent, runtime)
        if template is None:
            raise LookupError(f"no runner configured on this machine for {agent}")
        factory = self.provider_for(template)
        if factory is None:
            raise LookupError(f"the runner for {agent} cannot be hosted as a session")
        checkout = self.config.checkout_for(project)
        if not checkout or not os.path.isabs(checkout) or not os.path.isdir(checkout):
            raise FileNotFoundError(f"this machine has no run directory for project {project!r}")
        if cwd is None:
            cwd = checkout
        elif not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise FileNotFoundError("the session's own run directory does not exist")
        conflict = self.config.launch_blocker(agent, runtime, cwd)     # account folders (agent_accounts.py)
        if conflict:
            raise LookupError(conflict)
        if bind is not None and (not isinstance(bind, str) or len(bind) != 64
                                 or any(ch not in "0123456789abcdef" for ch in bind)):
            raise ValueError("a session's binding key must be 64 hex characters")
        try:
            s = self._open(session_id, agent, runtime, project, cwd, template, factory, model, thread_id, resume,
                           access, effort, bind)
        except Exception:
            self._drop_files(session_id)        # what was written for a session that is not opened after all
            raise
        return s

    def _open(self, session_id, agent, runtime, project, cwd, template, factory, model, thread_id, resume, access,
              effort, bind=None) -> Session:
        # The access word becomes flags here, from this machine's runner and settings (nothing executable came from
        # the hub). Without a word the template is as configured; a Claude runner that names no permission mode
        # gets the standard one pinned, so that no settings file decides it.
        prep = session_access.prepare(template, access, allow_full=self.config.sessions.allow_full_access, cwd=cwd,
                                      board_mcp=lambda configs: self._board_mcp(session_id, configs, cwd))
        template = prep.template
        if (prep.as_configured and prep.configure != "full"
                and runner_preflight.scoped(template, project, self.config.claude_tool_projects)):
            template = runner_preflight.with_denied_tool_instruction(runner_preflight.scoped_template(template))
        if prep.as_configured or prep.granted != "read-only":      # a session narrowed to read-only gets no extra roots
            template = with_writable_roots(template, self.config.extra_roots(template, project))
        # What the session has is computed from the command line it is started with, here and now: no process
        # has to say anything first. (For Claude from the final template, scoping included.)
        label, seal = prep.granted, None
        if os.path.basename(template[0]) == "claude":
            label = session_access.claude_label(template)
            # Last of all, on the command line as it will be run: refused if Claude would not run it as labelled
            # (--restricted beside bypass), and bypass switched off by a settings key unless it is a `full` launch.
            # A runner's own --settings becomes a file written here: Claude takes only its last one.
            template, seal = session_access.claude_launch(
                template, cwd, write=lambda data: self._private_json(session_id, "settings", data))
        s = Session(session_id, agent, runtime, project, cwd, template, factory(), model=model,
                    thread_id=int(thread_id), resume=bool(resume), asked=access, access=label, effort=effort,
                    seal=seal, bind=bind)
        s.gen = next(self._gens)
        if hasattr(s.provider, "steering_on"):
            # (Review round 9, ruling F; the enabling PR) Claude steering as `[dispatch.sessions] claude_steer` says
            # (on by default): off, the adapter says it steers nothing, so no Claude steer mode is reported and no
            # offer is taken
            s.provider.steering_on = self.claude_steer()
        runs_in = getattr(s.provider, "runs_in", None)
        if runs_in is not None:
            runs_in(cwd)        # a child's own worktree when it has one: the process, and so the thread, works there
        if prep.configure is not None or effort is not None:
            configure = getattr(s.provider, "configure", None)
            if configure is None:
                raise ValueError(f"the runner for {agent} takes no access level or effort as a hosted session")
            configure(access=prep.configure, effort=effort)
        adopt = getattr(s.provider, "adopt", None)
        if adopt is not None:
            # This machine's own record, never an id from the hub. It is written before the first turn goes to the
            # provider's session (`_write`), so its being there says a turn may be in that session, whatever the
            # caller's `resume` says: a node that crashed before it could report the turn must not start a NEW
            # conversation and silently lose that one.
            # An entry with no id is the other decision made here (`_record_fresh_start`): the provider refused to
            # resume, so a new session is started, even if the caller (the hub, which may not have heard) says resume.
            if self.final_reads is not None:
                # (a node: never read under the runner lock; no copy yet is main's failed read, `{}`)
                ids = self._ids_copy() or {}
            else:
                ids = self._provider_ids()
            s.provider_id = ids.get(session_id)
            adopt(s.provider_id)
            if session_id in ids:
                s.resume, s.fresh_start = s.provider_id is not None, s.provider_id is None
        self._argv(s)       # now, so a runner that cannot be used is refused here and not at the first message
        self.sessions[session_id] = s
        return s

    PRIVATE_FILES = ("mcp", "settings")     # <session id>.<kind>.json beside the transcript, each mode 600

    def _private_json(self, session_id: str, kind: str, data: dict) -> str:
        """Write `<sessions dir>/<session id>.<kind>.json` (mode 600, atomically) and return its path: a file this
        host makes for one session's command line. Removed when the session is forgotten."""
        self.sessions_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.sessions_dir.mkdir(exist_ok=True, mode=0o700)
        path = self.sessions_dir / f"{validate_session_id(session_id)}.{kind}.json"
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, json.dumps(data).encode())
        finally:
            os.close(fd)
        os.replace(tmp, path)
        return str(path)

    def keep_private_files(self, session_ids) -> None:
        """Remove the files this host made for sessions that are neither named here (the hub no longer lists them)
        nor open: `<session id>.<kind>.json` for the PRIVATE_FILES kinds, and nothing else in the directory. A
        session's files go with it when it is forgotten (`forget`), but one that was closed while this machine's
        node was down is never opened again, and a merged settings file can hold the runner's credentials. Looked
        at when the set of sessions changes (so also once when the node starts)."""
        wanted = frozenset(session_ids) | frozenset(self.sessions)
        if wanted == getattr(self, "_private_kept_for", None):
            return
        self._private_kept_for = wanted
        try:
            names = os.listdir(self.sessions_dir)
        except OSError:
            return
        for name in names:
            sid, _, rest = name.partition(".")
            if (rest in {f"{kind}.json" for kind in self.PRIVATE_FILES} and providers.SESSION_ID_RE.fullmatch(sid)
                    and sid not in wanted):
                try:
                    (self.sessions_dir / name).unlink()
                    log.info("removed %s: its session is gone", name)
                except OSError as e:
                    log.warning("could not remove %s (%s)", name, hostlog.facts(e))

    def _drop_files(self, session_id: str) -> None:
        for kind in self.PRIVATE_FILES:
            try:
                (self.sessions_dir / f"{session_id}.{kind}.json").unlink()
            except OSError:
                pass

    def _session_writable(self, path: str, cwd: str) -> bool:
        """`path` lies where sessions are meant to write: this session's run directory, any directory this machine
        runs a project in (`[dispatch.worktrees]`, `checkout_roots`), or the directory session and run worktrees
        are made in. By filesystem identity, symlinks resolved."""
        places = [cwd, *self.config.worktrees.values(), *self.config.checkout_roots, self.config.worktree_root()]
        return any(_within(path, place) for place in places if isinstance(place, str) and place)

    def _board_mcp(self, session_id: str, configs: list[str], cwd: str) -> str | None:
        """For a read-only Claude session: a config holding ONLY the board's MCP server, as the runner's own
        `--mcp-config` values define it (each a file, or the JSON itself), written beside the session's transcript
        (mode 600; it names the launcher, never a token). None when the runner names no config with that server:
        the session then has no MCP server at all. Nothing is looked for in the user's own Claude configuration.

        A config FILE inside a checkout or a worktree is not read (`_session_writable`; a relative path is one in
        the run directory): that is where other sessions write, and the entry names a command this session would
        start. Such a runner's read-only child gets no board tools, like one whose runner names no config."""
        entry = None
        for value in configs:
            try:
                if not value.lstrip().startswith("{") and (not os.path.isabs(value)
                                                           or self._session_writable(value, cwd)):
                    log.warning("session %s: the runner's MCP config lies in a checkout or worktree, where sessions "
                                "write; it is not used for a read-only session", session_id)
                    continue
                text = value if value.lstrip().startswith("{") else Path(value).read_text()
                servers = json.loads(text).get("mcpServers")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(servers, dict) and isinstance(servers.get(session_access.BOARD_SERVER), dict):
                entry = servers[session_access.BOARD_SERVER]
        if entry is None:
            return None
        return self._private_json(session_id, "mcp", {"mcpServers": {session_access.BOARD_SERVER: entry}})

    def send(self, session_id: str, text: str, *, message_id: str | None = None, kind: str = "user") -> str:
        """Queue a message for the session (first in, first out). Returns its id. `kind` (providers.TURN_KINDS):
        whose turn it is, for the provider (`turn`)."""
        s = self._session(session_id)
        if s.ended:
            raise ValueError("session has ended")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("message text is empty")
        if kind not in providers.TURN_KINDS:
            raise ValueError("unknown message kind")
        if message_id is None:
            self._next_message += 1
            message_id = f"m{self._next_message}"
        if not isinstance(message_id, str) or not 0 < len(message_id) <= MESSAGE_ID_MAX:
            raise ValueError("message id must be a short string")
        s.inbox.append(_Message(message_id, text, kind))
        return message_id

    def interrupt_for(self, session_id: str, into: str, by: str) -> None:
        """Interrupt the turn in flight `into` in-band, for message `by` (which the caller sends afterwards as its
        next ordinary message): written on a pass while `into` is the turn in flight here and the provider can (the
        module text). One at a time; asking again for the same message changes nothing."""
        s = self._session(session_id)
        for v in (into, by):
            if not isinstance(v, str) or not 0 < len(v) <= MESSAGE_ID_MAX:
                raise ValueError("message id must be a short string")
        if s.ended or s.restart_by is not None:
            return
        s.restart_by, s.restart_into, s.restart_sent, s.restart_written = by, into, False, False

    def steer_offer(self, session_id: str, into: str, uuid: str, text: str, *, authorized: bool,
                    refused: str | None = None, cover_until: float | None = None) -> str | None:
        """The hub offers steer `uuid` into the turn in flight `into` (part G). A slot is made only for the turn in
        flight here, of a provider that steers, and only for a steer this host never took; a repeated offer of the
        same steer adds only that an offer held authority (never once it was revoked)."""
        s = self._session(session_id)
        for v in (into, uuid):
            if not isinstance(v, str) or not 0 < len(v) <= MESSAGE_ID_MAX:
                raise ValueError("a steer's ids must be short strings")
        slot = s.steer
        if slot is not None:
            if slot.key != (s.session_id, into, uuid):
                # Not this attempt (another steer, or this uuid for another N): rejected before it touches anything
                # of the record (R3-02). Said by the caller, once per held attempt, outside its locks (R8-04).
                return "not the held attempt"
            with hostlog.BOUNDARY, slot.lock:
                if authorized and slot.revoked is None and slot.refused is None and slot.outcome is None:
                    # Only an offer the node's authority held for (fresh, within the cap), of this very steer for this
                    # very N, adds authority or lifts a fence (S2-05, R2-02); a stale one changes nothing.
                    slot.authorized = True
                    slot.fenced = False
            return
        if uuid in s.steered or s.ended or s.in_flight is None or s.in_flight.id != into:
            return
        if "steer" not in providers.modes(s.provider) or not isinstance(text, str):
            # (C3-2b-6, Q5) also a supervised session's stale offer: its CLI cannot steer (the capability absent): no
            # slot, nothing written; the hub settles the steer at N's end. (R8's blanket refusal of a supervised
            # session is gone: its steering stops are built, so its offer takes a slot as any session's does)
            return
        hook = self.steer_install_hook
        if hook is not None:
            hook("before", s)
        with hostlog.BOUNDARY, self._steer_stop_lock:
            # (R5-01) serialized with the stop latch: installed before it (and then marked by it), or born stopped.
            slot = SteerSlot(uuid, into, text, authorized=bool(authorized) and refused is None, refused=refused,
                             session_id=s.session_id, cover_until=cover_until, process=s.child)
            slot.stopping = self.steer_stopped
            slot.holds = getattr(s.provider, "steer_named", None) is not None     # (round 3, step 2 parity)
            s.steer = slot
            s.steered.add(uuid)
            if hook is not None:
                hook("inside", s)
        if hook is not None:
            hook("after", s)

    def steer_revoke(self, session_id: str, uuid: str, why: str, into: str | None = None) -> None:
        """Steer `uuid` (for N `into`, when given) loses its authority for good (part E): an authoritative listing no
        longer lists it. Revalidated against the held attempt's key when applied (R3-02): it never touches another
        attempt. Nothing more of it is written; one fully written keeps its outcome to be decided."""
        s = self.sessions.get(session_id)
        slot = s.steer if s is not None else None
        if slot is None or slot.uuid != uuid or (into is not None and slot.into != into):
            return
        with hostlog.BOUNDARY, slot.lock:
            if slot.revoked is None:
                slot.revoked = why[:40]

    def steer_stopping(self) -> None:
        """The node is stopping (R4-01, R5-01): the steering stop latch is set and every held attempt's record marked,
        as one step under the latch's lock, so no slot can be installed between the two (one installed later is born
        stopped). Each record is marked under its own lock, so a write already inside its critical section has
        returned when this does. The node publishes its stopping event only after this returns (`_Stopping`)."""
        self._stop_pending = True
        with hostlog.BOUNDARY, self._steer_stop_lock:
            self.steer_stopped = True
            for slot in self.attempts():
                with hostlog.BOUNDARY, slot.lock:
                    slot.stopping = True

    def _steer_stopped(self, slot: SteerSlot) -> bool:
        """(R5-02) The stop latch is set, or this record is marked: a gate that fails for it does nothing else."""
        return self.steer_stopped or slot.stopping

    def attempts(self) -> list:
        """Every held steer attempt (its record), for an acknowledgement to be counted in. Read without the host's
        lock (a dict's values listed at once, each session's `steer` read once): an acknowledgement never waits on
        the host's work (R2-09). An attempt that ends meanwhile takes it harmlessly: nothing reads it again."""
        return [slot for slot in [s.steer for s in list(self.sessions.values())] if slot is not None]

    def steer_slot(self, session_id: str):
        s = self.sessions.get(session_id)
        return s.steer if s is not None else None

    def steer_fence(self, session_id: str) -> None:
        """A listing that does not name `steer` (an older hub, or one whose capability is unknown): nothing of the
        held steer is written until an authoritative listing lists it again (S2-05). Nothing is revoked."""
        s = self.sessions.get(session_id)
        if s is not None and s.steer is not None:
            with hostlog.BOUNDARY, s.steer.lock:
                s.steer.fenced = True

    def steer_live(self, session_id: str) -> tuple[str, str] | None:
        """(N, the steer's uuid) while the session holds a steer whose outcome is open or whose frame is still being
        written, else None."""
        s = self.sessions.get(session_id)
        if s is None or s.steer is None:
            return None
        return s.steer.into, s.steer.uuid

    def steer_deadlines(self, into: list | None = None, watchdog: bool = False) -> list[HostEvent]:
        """A partial steer frame whose authority is gone or whose time is up is cut now (`_steer_pass`), also between
        passes: the node's deadline watchdog calls this."""
        # (Review round 5, rulings S and X) What this boundary publishes goes into an outbox of its own: put into
        # `into` (the node's `watched_steer`) in a `finally`, before anything can raise past it; what the outbox held
        # before stays there. `watchdog` (ruling W, the node's watchdog thread): a Claude attempt's frame taken in
        # part is not cut here (no drain off the loop: the write gate already fences it and the loop's next pass cuts
        # it, reading N's end first), and a held end's cut decides from what was read so far (no drain).
        retained, self._outbox = self._outbox, _Outbox(self)
        out = self._outbox
        now = self.clock()
        self._defer_save = True     # (ruling T) the watchdog's path persists nothing: the loop's next tick does
        try:
            self._steer_deadlines(now, out, watchdog)
        finally:
            self._defer_save = False
            mine, self._outbox = self._outbox, retained
            if mine:
                self._save_due = True
                if into is not None:
                    into.extend(mine.current())
                else:
                    self._outbox.extend(mine.current())
        return mine.current() if into is not None else self._take_outbox()

    def _steer_deadlines(self, now: float, out: list[HostEvent], watchdog: bool = False) -> None:
        refused = None
        with self.one_drain_budget():      # one drain deadline for every cut in this call
            for s in list(self.sessions.values()):
                try:
                    slot = s.steer
                    if (slot is not None and slot.mark is not None and slot.sent > 0 and s.child is not None
                            and s.stopping_since is None and not self._steer_stopped(slot)
                            and not (watchdog and slot.holds and not self._supervised(s))
                            and not self._steer_gate(s, slot, now)):
                        # (Sol's review of 1a256be, finding 1) a SUPERVISED session's frame, Claude's included, is cut
                        # on the watchdog too, with no drain (what was read so far decides, as a held end's cut on the
                        # watchdog) and by command only; an ordinary Claude frame waits for the loop (ruling W)
                        if self._supervised(s):
                            self._steer_cut(s, self.clock(), out, drain=not watchdog)
                        else:
                            self._steer_cut(s, self.clock(), out)       # (main's call, unchanged)
                    elif s.held is not None:
                        # (Review round 2, ruling G) the same boundary cuts a fully written hold whose contact ran out
                        # or whose authority is gone, also while the loop is blocked on hub I/O; and (round 3, ruling
                        # N) publishes a fenced one whose deadline passed, into the outbox, with no loop tick needed
                        self._hold_cut(s, self.clock(), out, drain=not watchdog)
                        if s.held is not None:
                            self._hold_deadline(s, self.clock(), out)
                except SupervisedRouteUnfinished as e:
                    refused = e     # (C3-2b-3b, review round 3, R8: every other session first, then the refusal)
        if refused is not None:
            raise refused

    def live_attempt(self, s: Session) -> bool:
        """The session holds a live steer attempt: N's outcome open, its process up and not stopping."""
        return (s.steer is not None and s.steer.outcome is None and s.child is not None and s.stopping_since is None
                and not s.ended)

    def _drain_deadline_now(self) -> float:
        """The deadline a drain starting now has: the host pass's shared one (from its first drain), or its own."""
        if not self._drain_pass:
            return self.clock() + STEER_DRAIN_SECONDS
        if self._drain_deadline is None:
            self._drain_deadline = self.clock() + STEER_DRAIN_SECONDS
        return self._drain_deadline

    def _drain_reads(self, s: Session, into: str, now: float, out: list[HostEvent], deadline: float) -> None:
        """The drain's reads of the session's process: while N is in flight, they make progress and the deadline has
        not passed. Each read is made under the stop latch's lock, after a look at the latch (review round 6, R6-01):
        once the node began to stop the drain reads no more, so nothing read after that cutoff is evidence for S (and
        the latch is never set in the middle of a read). Never raises."""
        try:
            for _ in range(STEER_DRAIN_READS):
                if s.child is None or s.in_flight is None or s.in_flight.id != into:
                    break       # N's end is read (or N is no longer in flight): nothing more is needed
                if self.clock() >= deadline:
                    break       # the pass's deadline has passed
                if s.unread is not None:
                    # (PS1) a read's retained tail first, before any newer batch: no read made and no lock taken for
                    # it; it counts as one of the drain's reads, under the same deadline. (Third review) One a final read
                    # left waits for a later host pass: the drain reads nothing more meanwhile
                    if not self._unread_due(s):
                        break
                    self._take_unread(s, now, out)
                    continue
                hook = self.steer_drain_hook
                if hook is not None:
                    hook(s)
                with hostlog.BOUNDARY, self._steer_stop_lock:
                    # A batch is admitted only here, under the latch's lock: not once the node began to stop
                    # (R6-01), nor once a stop is waiting for this lock (R7-04, R8-03: read inside it, so a stop that
                    # announces itself before this lock is taken is never overtaken by a fresh batch).
                    if self.steer_stopped or self._stop_pending:
                        break
                    before = getattr(s.child, "bytes_read", None)
                    lines = s.child.read_lines()        # (R7-04) only the read itself under the lock
                got = self._take_lines(s, now, out, lines)      # the bookkeeping after it (transcript, state)
                after = getattr(s.child, "bytes_read", None) if s.child is not None else before
                if (not got and (before is None or after == before)) or self.clock() >= deadline:
                    break
        except Exception as e:
            # (R8-04) The type only: no exception text (which could carry a path or a line the process wrote).
            log.error("session %s: could not read what its process wrote before stopping it (%s)", s.session_id,
                      type(e).__name__)

    def _drain_before_stop(self, s: Session, now: float, out: list[HostEvent]) -> float:
        """The drain, called only on the single-session paths that end a live steer attempt's turn (reap, the turn
        timeout, a broken pipe, close, a cancel of the live turn, the cut), before N is failed; each caller rechecks
        N after it. Never on a stop of every turn, shutdown or an unexpected error: those read nothing more (the
        shutdown simplification). It reads while the reads make progress (a line, or bytes into one not complete yet:
        `bytes_read`), and stops at once when N's end is read, when a read makes no progress, or at the deadline: ONE
        for the whole host pass (`_drain_deadline`, STEER_DRAIN_SECONDS from the pass's first drain; outside a pass,
        from now), so an attempt that cannot be drained in what is left is stopped without one (at most
        STEER_DRAIN_READS reads). Never raises: an error ends the reading and what was read stays in `out`. Returns the
        time to date what follows by: `now` for a session holding no live attempt (not read here at all: main's path
        is unchanged), else the clock after the drain, so no signal after it is backdated."""
        if not self.live_attempt(s):
            return now
        self._drain_reads(s, s.steer.into, now, out, self._drain_deadline_now())
        return self.clock()     # (R6-04) what follows, a signal included, is dated when it is done

    @contextmanager
    def one_drain_budget(self):
        """A host pass (`tick`, `steer_deadlines`, and the node's reconciliation of a listing, whose closes and cancels
        are each a single-session stop): every drain in it shares one deadline (`_drain_before_stop`). Nested calls
        share the outer."""
        outer = not self._drain_pass
        if outer:
            self._drain_pass, self._drain_deadline = True, None
        try:
            yield
        finally:
            if outer:
                self._drain_pass, self._drain_deadline = False, None

    def enable_final_reads(self) -> None:
        """(DESIGN_NOTES_FINAL_READS.md; the node's runner, at its start: no lock held, nothing running yet) A process's
        final file reads are made off the runner lock from now on: its stderr log by `FinalReads`, the provider ids'
        file from this copy in memory, read here once."""
        self.final_reads = FinalReads()
        self._provider_ids()

    def _start_final_reads(self) -> None:
        """(The loop's thread, NO lock held: the pass's look, a supervised launch) The final reads' fixed workers
        started (once), and reads waiting for one handed over. A start that fails is said by its type only; the reads
        wait (and are given up at their bound), and the next call tries again."""
        if self.final_reads is None:
            return
        try:
            self.final_reads.start()
        except Exception as e:
            log.warning("the final reads' workers could not all be started (%s); the next pass tries again",
                        type(e).__name__)

    def prefetch_final_reads(self) -> None:
        """(The loop's thread, before its pass's locked section, WITHOUT the runner lock) The reads still outstanding
        (each submitted by a reap or a settlement under the lock: a process whose exit that locked step saw, and whose
        text its 0.25 s budget did not bring) are waited for, each up to its deadline: the pass's reaps then find the
        text in memory. Results for processes no session has any more go. The watchdog takes the lock whenever it needs
        it meanwhile.
        (The independent review, B1) The look never probes a process: no `poll()` here, which would REAP an exited
        leader (freeing its pid) outside the runner lock while its group is still signallable by number; only the
        locked reap reaps, and it fences the group (HELD) in the same hold when its release must wait. A prompt read is
        made and applied in the reap's own tick (its budget); only a stalled one is waited for here, a pass later.
        It reads only the session's key fields (identity, no call on the process)."""
        fr = self.final_reads
        if fr is None:
            return
        self._start_final_reads()
        self._locked_wait_left = FINAL_READ_LOCKED_BUDGET      # (this pass's one budget, shared by all its reaps)
        if self._ids_mem is None:
            # (no copy of the provider ids' file yet: read again on a worker, waited for below, bounded; Sol's review
            # of 6115ce9, finding 1: never a read on this thread, whose stall would keep every reap waiting)
            self._ids_submit(None)
        keys = {self._ids_key} if self._ids_key is not None else set()
        for s in list(self.sessions.values()):
            if s.child is not None:
                keys.add(self._stderr_key(s))   # (identity only: nothing is asked of the process)
        fr.prune(keys)
        fr.wait()
        self._ids_take()                # (the provider ids' file, if it was read: the copy)
        self._ids_known()               # (a copy known now: the records that waited for one are written)

    def holds(self, session_id: str) -> bool:
        """The session's adapter is one whose steers are held (Claude's, `steer_named`): its steering is offered and
        written only to a hub that names `held` (review round 2, ruling J). Whether its process steers now is
        `modes`'s."""
        s = self.sessions.get(session_id)
        return s is not None and getattr(s.provider, "steer_named", None) is not None

    def claude_steer(self) -> bool:
        """(Review round 9, ruling F; the enabling PR) `[dispatch.sessions] claude_steer`, read on the node: Claude
        steering, on by default; `claude_steer = false` turns it off (Codex steering is unaffected either way)."""
        return bool(getattr(getattr(self.config, "sessions", None), "claude_steer", True))

    def modes(self, session_id: str) -> tuple[str, ...]:
        """What this session's LIVE process can do with a turn in flight (providers.MODES), as its adapter says now
        (Claude: what this process's `init` said). Nothing while it has no process, or one going down."""
        s = self._session(session_id)
        if s.child is None or s.stopping_since is not None or s.ended:
            return ()       # (also a supervised start reserved or pending: no process yet, so no mode at all)
        # (C3-2b-6, Q4) a supervised session advertises what its CLI says, as any session (L2's filter is gone: its
        # steering stops are built); one whose CLI cannot steer says so, and the hub refuses a steer up front (`cli`)
        return providers.modes(s.provider)

    def state(self, session_id: str) -> str:
        return self._session(session_id).state

    def close(self, session_id: str, detail: str = "closed") -> list[HostEvent]:
        """End a session now: its process is terminated, its turn in flight fails, its queue is dropped."""
        out = self._outbox
        s = self._session(session_id)
        if not s.ended:
            live = self.live_attempt(s)
            self._end(s, detail, self._drain_before_stop(s, self.clock(), out), out, at_signal=live)
        return self._take_outbox()

    def forget(self, session_id: str) -> None:
        """Drop an ended session whose process is gone, so its id no longer counts as open here."""
        s = self._session(session_id)
        if not s.ended or s.child is not None:
            raise ValueError("session has not ended, or its process is still stopping")
        del self.sessions[session_id]
        self._outbox.purge(session_id)      # (ruling M) nothing of it is delivered once it is forgotten
        self._record_provider_id(session_id, None)
        self._drop_files(session_id)    # a read-only session's board-only MCP config, a merged settings file

    def _session(self, session_id: str) -> Session:
        s = self.sessions.get(session_id)
        if s is None:
            raise LookupError("no such session on this host")
        return s

    # ------------------------------------------------------------ one pass

    def tick(self) -> list[HostEvent]:
        """One pass over every session: read what its process wrote, notice an exit, hold the turn to its timeout,
        then write the next message if nothing is in flight. One session's failure never stops the others."""
        if self._in_tick:
            raise RuntimeError("SessionHost.tick is not re-entrant")
        self._in_tick = True
        self._passes += 1
        try:
            if not self._recovered:
                self.recover()
            for s in list(self.sessions.values()):
                self._flush_tee(s)
            if self._save_due:      # (ruling T) what the watchdog's path published is persisted here, by the loop
                self._save_due = False
                self._save_state()
            self._retry_owed_save()     # (PS1b, A1: guarded; nothing when no save is owed)
            self._tick(self.clock(), self._outbox)
        finally:
            self._in_tick = False
        return self._take_outbox()

    def _take_outbox(self) -> list[HostEvent]:
        """What was published since the last delivery, in order, handed over once (ruling I); an entry whose session
        is gone or was opened again since (another incarnation of the id) is never delivered (ruling M). (Review round
        5, ruling X) For a node's host (`keep_outbox`) nothing is detached: the events stay until the node acks each
        one (`ack`), after it took it."""
        if self.keep_outbox:
            return self._outbox.current()
        out, self._outbox = self._outbox, _Outbox(self)
        return out.current()

    def outbox_head(self) -> HostEvent | None:
        """(Ruling X) The oldest event the outbox holds for delivery, or None."""
        cur = self._outbox.current()
        return cur[0] if cur else None

    def ack(self, ev: HostEvent) -> None:
        """(Ruling X) The node took this event (by its identity): it leaves the outbox."""
        if ev.ident is not None:
            self._outbox.remove_ident(ev.ident)

    def take_outbox(self) -> list[HostEvent]:
        """(Review round 3, ruling M) What waits in the outbox now, for the node's ONE dispatcher: drained before a
        reconciliation can synthesise LOST for a session, and before a session is forgotten."""
        return self._take_outbox()

    def _tick(self, now: float, out: list[HostEvent]) -> None:
        # Main's pass, in main's order, at the pass's `now`, for every session. A live steer attempt's turn end is
        # settled inline, where main settles that process (review round 6): its bounded drain there, then main's own
        # handling. Every drain in the pass shares one deadline (`one_drain_budget`; in the node's pass, the one of the
        # whole hold of its lock).
        with self.one_drain_budget():
            # (Claude steering, review round 1, ruling B) A held end the finalizer decided is published once its
            # deadline passes, checked here first, before any read can fail.
            for s in list(self.sessions.values()):
                if s.held is not None:
                    self._hold_deadline(s, now, out)
            # Every exit first: a leader that went by itself leaving members of its group is registered as stopping
            # (`_reap`) before this pass starts any process, so nothing it starts goes beside such a group.
            # (C3-2b-3, review round 1, R2; C3-2b-3b) Fail closed PER supervised session: a supervised process is read
            # and written as any (through its narrow view), and its facts are applied by the proof phase; a route it
            # would need that is not built yet (a stop of a running CLI: C3-2b-4's) refuses for that session alone;
            # every other session's pass runs in full, in main's order; the refusals are raised once, at the end
            refused: list[str] = []
            for s in list(self.sessions.values()):
                if s.child is not None and s.stopping_since is None and not self._over(s):
                    try:
                        self._read(s, now, out)
                        self._reap(s, now, out)
                    except SupervisedRouteUnfinished as e:
                        refused.append(str(e))      # (not a host error that would end and stop it)
                    except Exception as e:
                        log.exception("session %s failed", s.session_id)
                        self._served_error(s, e, now, out, refused)     # (rule 2: no drain; rule 5: a held end at once)
            for s in list(self.sessions.values()):
                try:
                    self._pass(s, now, out)
                except SupervisedRouteUnfinished as e:
                    refused.append(str(e))
                except Exception as e:
                    log.exception("session %s failed", s.session_id)
                    self._served_error(s, e, now, out, refused)
            if refused:
                raise SupervisedRouteUnfinished(f"{'; '.join(dict.fromkeys(refused))} (every other session was served)")

    def _hold_deadline(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """Ruling B: the bounded publication's deadline, independent of any read (an error here is logged; the held
        end is then published at once: rule 5)."""
        try:
            self._hold_fence(s, now, out)
        except Exception:
            log.exception("session %s: could not publish a held end at its deadline", s.session_id)
            self._publish_now(s, out)

    def _host_error(self, s: Session, e: Exception, now: float, out: list[HostEvent]) -> None:
        """An unexpected error in a session's pass: main ends the session (`_end`). "Shutdown simplified" rule 5: a
        held end (Claude steering) is published at once from the evidence in hand, nothing deferred and nothing read;
        and whatever happened, no held end and no `ended` is ever stranded behind a later read (ruling B)."""
        try:
            if not s.ended:
                self._at_once = True
                try:
                    self._end(s, f"host error: {type(e).__name__}", now, out)
                finally:
                    self._at_once = False
        finally:
            self._publish_now(s, out)

    def _publish_now(self, s: Session, out: list[HostEvent]) -> None:
        """A held end still there (whatever failed): published now, S by what was adjudicated."""
        held = s.held
        if held is None:
            return
        if held.decided is None and self.steer_stopped and not self._at_once:
            return      # (ruling T) after the latch no new decision here: the bulk stop owns it
        if held.decided is None:
            held.decided = ({"outcome": "next_turn", "why": "own_turn_cut", "result": {
                "ok": False, "detail": STEER_S_CUT.format(why="a host error")[:300], "denials": [], "meta": {},
                "text": "", "answered": False}} if held.s_turn else {"outcome": "unconfirmed", "why": "turn_cut"})
        self._publish_hold(s, out, held.decided)

    def _pass(self, s: Session, now: float, out: list[HostEvent]) -> None:
        gates = self._steps(s, now, out)
        self._mark(s, now, gates)

    def _steps(self, s: Session, now: float, out: list[HostEvent]) -> tuple[bool, bool] | None:
        if s.final_read_wait and s.child is not None and s.stopping_since is None:
            # (DESIGN_NOTES_FINAL_READS.md) its process ended and its reap waits for its stderr text (read off the
            # lock): no further step in this pass (no write, timer or stop), as for a process reaped in it
            return None
        if self._over(s):
            # (C3-2b-3b, C) its CLI is over and its facts applied (fenced, drained, settled): no further step (no read,
            # write, timer or stop) until its release result is applied; the launch stays attached: no respawn.
            # (C3-2b-4b-1, review, finding 1) but a committed stop's escalation goes on while its shim runs
            if s.stopping_since is not None:
                self._kill_if_due(s, now)
            return None
        if s.child is not None and s.sup_stop_wanted and s.stopping_since is None:
            self._kill_if_due(s, now)       # (C3-2b-4b-1, review, findings 2 and 3: a kept stop, asked again)
        if s.child is not None:
            self._read(s, now, out)
            self._reap(s, now, out)
            if (s.child is not None and s.stopping_since is None and not self._supervised(s)
                    and not self.groups.may_signal(s.group_token)):     # (C3-2b-3b: never asked of a supervised one)
                # (C1, R2; review round 2, A1: a stopping one keeps main's stop: its clock, its bounded publication,
                # its reap and its lines) HELD (its group not proved gone where main let it go: `_release`): proof-only; nothing
                # more is done with it (no write, no stop, no signal) until a later pass proves it gone.
                return None
            if s.child is not None and s.stopping_since is None and self._tail_of(s, s.child):
                # (PS1, fourth review) its process still has a retained tail (a final read's, deferred to a later
                # pass, or one a second fault left in this pass's read): no timeout, interrupt-grace or stop decision
                # and no write is made for it before that tail, which may hold the turn's native end, is handled
                return None
        if (s.child is not None and s.stopping_since is None and not s.ended and s.writing is not None
                and s.turn_at is not None and s.writing.counted is None):
            # A deadline is decided before anything that can discard its input (review round 16): for a staged line
            # with no budget (not earned), main's write-timer check (main's clock, no gates: it acts only if due)
            # comes before the take-back, which would clear that clock (and let the decision earn it afresh). An
            # earned one keeps the take-back: its budget is its clock, not this one. (After the decision it runs
            # again, as on main: at the same time, what was not due here is not due there.)
            self._hold_to_timeout(s, now, out)
        if s.held is not None:
            self._hold_pass(s, now, out)        # (Claude steering: nothing for a session holding no end)
        if s.child is not None and s.stopping_since is None and not s.ended:
            self._take_back(s, now, out)
        # The session's ONE decision point in this tick (review round 14): after every read and reap that precede it
        # (`tick`'s first drain of every session, then the passes of the sessions before this one, then this one's
        # second drain, the check above and the take-back), before any other timeout or write. Its one gate reading (`gates`, None if none was
        # needed) serves the earning, the budget, the write timer's choice of clock and the pass's end mark.
        acted, gates = (False, None) if s.ended else self._decide(s, now, out)
        if s.child is not None and s.stopping_since is None and not s.ended:
            self._hold_to_timeout(s, now, out, gates)
        if s.child is not None and s.stopping_since is not None:
            self._kill_if_due(s, now)
            self._reap(s, now, out)
            if s.held is not None:
                self._hold_fence(s, now, out)   # (Claude steering: a held end the finalizer decided)
            if s.child is not None:
                self._lingering(s, now)
                return gates    # still going down: nothing new starts beside it
        if acted:
            return gates    # the budget stopped its process (or failed it) in this pass: what comes next, the next
        if s.sup_stop_wanted:
            # (C3-2b-4b-1, review 3, finding 1) its stop is asked but not yet fenced (the registry was busy): its native
            # output is still read (above), but no new turn is staged and nothing is written (an interrupt, a turn)
            return gates
        if s.unread is not None and s.child is not None and s.unread_of is s.child:
            # (PS1) its read's tail is still retained: handled first, by the next read; no new turn is staged over it
            # and nothing is written meanwhile. (Fourth review) A tail from this pass's read now returns earlier, before
            # any timeout decision; this stays as stated defence for one a drain made inside this pass's timeout path
            # (a live steer attempt's, returning without a stop): its row was retired, DESIGN_NOTES
            return gates
        if not s.ended:
            self._restart_pass(s, now, out)
            self._steer_pass(s, now, out)
            if s.child is not None and s.stopping_since is not None:
                return gates    # a steer frame was cut: the process goes down, nothing more is written to it
            self._write(s, now, out)
            if s.child is not None and s.stopping_since is not None:
                self._reap(s, now, out)     # a write that failed stopped it
        return gates

    def _read(self, s: Session, now: float, out: list[HostEvent]) -> int:
        if s.unread is not None:
            # (PS1) a read's tail retained after a recoverable fault comes first, before any newer batch; still
            # retained (another fault): no newer batch is read (at most one outstanding per child). (Third review) A
            # tail a final read left waits for a later host pass: nothing is read or handled before then
            if not self._unread_due(s):
                return 0
            got = self._take_unread(s, now, out)
            if s.unread is not None or s.child is None:
                return got
            return got + self._take_lines(s, now, out, s.child.read_lines())
        return self._take_lines(s, now, out, s.child.read_lines())

    def _tail_of(self, s: Session, child: Any) -> bool:
        """(PS1, third review) Whether `child` (the session's process) still has a retained tail: then nothing is
        settled or released for it this pass (the reap's release, the exit of a leader that left members, the
        supervised settlement); the next pass's read handles the tail first, in its own bounded step."""
        return s.unread is not None and child is not None and s.unread_of is child

    def _defer_tail(self, s: Session) -> bool:
        """(PS1, third review) After a FINAL read (and its drain): True if this child still has a retained tail, which
        is then marked for a LATER host pass (`unread_after`): not handled in the rest of this one, outside the drain's
        budget; the caller settles and releases nothing this pass."""
        if not self._tail_of(s, s.child):
            return False
        s.unread_after = self._passes
        return True

    def _unread_due(self, s: Session) -> bool:
        """(PS1, third review) Whether the retained tail may be handled now: always, unless a final read left it in
        this same host pass."""
        return s.unread_after is None or self._passes > s.unread_after

    def _read_final(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """(PS1, review F2) The SHUTDOWN's last read (`stop_all`, after the loop is joined: no later pass exists to
        defer to): main's one `_read`, then what it left retained is finished (`_finish_retained`: only what was
        already read). The pass-time final reads defer instead (`_tail_of`). When nothing raises, `_read` once."""
        self._read(s, now, out)
        self._finish_retained(s, now, out)

    def _finish_retained(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """(PS1, second review, F1 and F2) Before a final settlement or release: this child's retained tail, ALREADY
        READ, handled to its end; never a new pipe read (no batch beyond main's one final read; a surviving member
        still writing changes nothing here), and nothing of a drain's budget (its reads, its shared deadline) is used.
        Bounded by the tail itself: each pass over it handles at least the frame that faulted (the rest retained again,
        shorter), and the FRAME_FAULTS_MAX+1st fault is terminal. Nothing when nothing is retained."""
        while s.unread is not None and s.child is not None and s.unread_of is s.child:
            self._take_unread(s, now, out)

    def _take_lines(self, s: Session, now: float, out: list[HostEvent], lines: list) -> int:
        """What `_read` does with the lines read (main's body of it): a drain reads under the stop latch's lock and
        does this after (R7-04). (PS1) A raise while handling line k: TERMINAL if it came before or inside the
        adapter's commit (`feed`), the later lines accounted (`_abandon`) before main's boundary; RECOVERABLE if it
        came after a commit point (`_committed`), the rest of the read retained and handled next (`_recover`). Nothing
        differs from main when nothing raises."""
        keep = getattr(s.provider, "transcript_line", None)
        for i, line in enumerate(lines):
            try:
                # The transcript keeps what the process wrote, except what the provider says must not be kept (Claude's
                # answer to `get_settings`: the settings in force, which can hold credentials): its own record instead.
                self._tee(s, line if keep is None else keep(line))
                if s.ended:
                    continue
                events, replies = s.provider.feed(line)
            except Exception as e:
                self._abandon(s, e, (), lines[i + 1:], keep)     # (PS1: the adapter's state part way: never replayed)
                raise
            if s.stopping_since is None:        # (main: a stopping process's replies are not queued)
                for data in replies:
                    s.outbuf += data
            if not self._after_feed(s, events, lines, i + 1, now, out, keep):
                return len(lines)
        return len(lines)       # (how many lines it read: a drain reads on while there are any)

    def _after_feed(self, s: Session, events: list, lines: list, nxt: int, now: float, out: list[HostEvent],
                    keep) -> bool:
        """(PS1) A fed frame's events, in order (main's body after `feed`; its replies are already queued). False: a
        recoverable fault retained the frame's later events and the read's later lines (`lines[nxt:]`); a terminal
        one raises (after `_abandon`). (Review F1) That tail is materialized only on a raise: nothing is copied per
        frame on the path where nothing raises."""
        if s.stopping_since is not None:
            # This process's turn was already given up: its late turn events are dropped. That the provider's
            # session exists still counts, or the next process would start it anew and be refused.
            # (Not for a provider with a handshake: its `ready` says only that an id was issued, see `_write`.)
            if any(ev.kind == "ready" for ev in events) and not s.resume and not s.provider.waits_for_ready:
                s.resume = True
                try:
                    self._committed(self._save_state)
                except _AfterCommit as e:
                    self._recover(s, e, "ready", (), lines[nxt:], keep)
                    return False
            return True
        for j, ev in enumerate(events):
            before, mark = (s.in_flight, len(out)) if ev.kind == "turn_ended" else (None, 0)
            try:
                self._on_event(s, ev, now, out)
            except _AfterCommit as e:
                self._recover(s, e, ev.kind, events[j + 1:], lines[nxt:], keep)
                return False
            except Exception as e:
                if before is not None and s.in_flight is None and not self._end_published(s, before, out, mark):
                    s.in_flight = before    # (PS1) its end was not published: the session's end fails it, once
                self._abandon(s, e, events[j + 1:], lines[nxt:], keep)
                raise
        return True

    @staticmethod
    def _end_published(s: Session, msg: Any, out: list[HostEvent], mark: int) -> bool:
        """(PS1, review F3) Whether the turn end of `msg` was published by the handler that raised: by its identity,
        never inferred from `in_flight` (a publication can commit and its step still raise): a `turn_ended` of this
        message among what the handler appended to `out` (from `mark`), or its end held (`_hold`)."""
        return (any(e.kind == "turn_ended" and e.message_id == msg.id for e in out[mark:])
                or (s.held is not None and s.held.end.message_id == msg.id))

    def _committed(self, *steps: Callable[[], None]) -> None:
        """(PS1) The steps after a frame's commit point, in main's order. A raise in one is RECOVERABLE (`_AfterCommit`):
        the steps before the last (idempotent, memory only) are redone by the recovery, and the last, the whole
        state's save, is written by the next save. Nothing differs from main when none raises."""
        try:
            for step in steps:
                step()
        except Exception as e:
            raise _AfterCommit(e, steps[:-1]) from e

    def _recover(self, s: Session, e: _AfterCommit, kind: str, events, rest, keep) -> None:
        """(PS1) A RECOVERABLE fault in frame k (after its commit point): frame k is complete but for the failed step
        (its idempotent steps redone; its save left to the next save); its later events and the read's later lines are
        RETAINED with this child and handled next, before any newer read. Past FRAME_FAULTS_MAX in this incarnation, or
        a redo that raises: TERMINAL (the cause on to main's boundary, the tail accounted)."""
        self._owe_save(e.cause)     # (PS1b, A1: the state save did not complete; it is retried)
        if s.frame_faults_of is not s.child:
            s.frame_faults_of, s.frame_faults = s.child, 0
        s.frame_faults += 1
        if s.frame_faults > FRAME_FAULTS_MAX:
            self._abandon(s, e.cause, events, rest, keep)
            raise e.cause
        try:
            for step in e.redo:
                step()
        except Exception as again:
            self._abandon(s, again, events, rest, keep)
            raise
        # (the event kind is the adapters' fixed vocabulary; the exception's TYPE only, never its text or the frame)
        log.warning("session %s: a %s frame was handled but a step after it failed (%s); the rest of its read is kept "
                    "and handled next", s.session_id, kind, type(e.cause).__name__)
        if events or rest:
            s.unread, s.unread_of = (list(events), list(rest)), s.child

    def _abandon(self, s: Session, e: BaseException, events, rest, keep) -> None:
        """(PS1) TERMINAL: before main's boundary, the frames after the one whose handling raised are accounted: teed
        (the transcript keeps what the process wrote; a line its provider cannot redact is not kept), never fed; how
        many, logged (never their content, nor the exception's text)."""
        kept = 0
        for line in rest:
            try:
                self._tee(s, line if keep is None else keep(line))
                kept += 1
            except Exception:
                pass
        if events or rest:
            log.warning("session %s: a frame's handling failed (%s): %d later frame(s) of its read and %d event(s) of "
                        "it were not handled (%d of those frames kept in its transcript)", s.session_id,
                        type(e).__name__, len(rest), len(events), kept)

    def _take_unread(self, s: Session, now: float, out: list[HostEvent]) -> int:
        """(PS1) The retained tail, handled once, in order: the frame's later events, then the read's later lines. A
        tail whose child is no longer the session's (an exit and a respawn before the resume) is dropped and counted,
        never fed to another process's stream."""
        (events, rest), of = s.unread, s.unread_of
        s.unread = s.unread_of = s.unread_after = None
        if of is not s.child:
            log.warning("session %s: %d frame(s) and %d event(s) kept from an earlier process were dropped, never "
                        "handled for another process", s.session_id, len(rest), len(events))
            return 0
        keep = getattr(s.provider, "transcript_line", None)
        if events and not s.ended and not self._after_feed(s, events, rest, 0, now, out, keep):
            return len(events)      # (another recoverable fault: the rest retained again)
        # (an ended session's retained events are not handled, as its fed frames' are not; its lines are teed only)
        return len(events) + self._take_lines(s, now, out, rest)

    def _on_event(self, s: Session, ev: Event, now: float, out: list[HostEvent]) -> None:
        if (ev.steer is not None or ev.turn == "steer") and ev.steer not in ("n_with_s", "n_without_s", "s_only"):
            if self._steer_adjudicate(s, ev, now, out):
                if ev.kind == "turn_started":
                    self._check_access(s, ev, now, out)
                return
            if ev.kind == "usage" and not ev.usage:
                return      # (evidence alone)
        if ev.kind == "ready":
            if getattr(s.provider, "reports_sandbox", False):
                # Codex: the answer to thread/start (or resume) names the thread's sandbox. It ends a session
                # whose sandbox is not what it was started as, and is what confirms a full one for its children.
                problem, confirmed = session_access.verify_codex(s.access, ev.mode, s.asked)
                if problem is not None:
                    log.warning("session %s: %s", s.session_id, problem)
                    self._end(s, problem, now, out)
                    return
                s.confirmed_by = s.child if confirmed else None
            s.ready, s.provider_id = True, ev.provider_id
            if not s.provider.waits_for_ready:
                s.resume = True     # Claude: `ready` comes with the first turn, and the session exists from then on
            if not s.busy and not s.checking:   # (a process still being asked about its settings stays on the clock)
                s.busy_since = None
            self._committed(self._save_state)       # (PS1: its commit point passed; a failed save is recoverable)
        elif ev.kind == "turn_started":
            if not self._check_access(s, ev, now, out):
                return
            if ev.turn == "steer":
                return      # (S's own turn: `_steer_adjudicate`)
            if ev.turn == "other":
                # Not the turn in flight (the adapter's evidence, providers.OWNERS: a turn the CLI started itself, or
                # another `init` inside the turn's own bracket): its access was checked above, and that is all.
                log.info("session %s: an init that is no message's turn (checked, nothing started)", s.session_id)
                return
            if s.in_flight is not None:
                s.begun = True      # the provider began the turn in flight (its `init`: Claude's capabilities)
                out.append(HostEvent(s.session_id, "turn_started", s.in_flight.id))
        elif ev.kind == "sealed":
            # The process's own word on whether bypass is switched off in it (asked when it started, for a session
            # started from a settings file this host merged: Claude ignores a file it finds invalid, whole). Until
            # it says yes nothing else is written to it (`checking`); if it says no the session ends, and the
            # message that was waiting is reported as never delivered.
            if not ev.ok:
                log.warning("session %s: %s", s.session_id, session_access.NOT_SEALED)
                self._end(s, session_access.NOT_SEALED, now, out)
                return
            s.sealed_by = s.child
            if not s.busy:
                s.busy_since = None     # the check is over; the turn's own clock starts when it is written
        elif ev.kind == "turn_ended":
            if ev.turn == "steer":
                return      # (S's own turn: `_steer_adjudicate`)
            if ev.turn == "other":
                # A turn the CLI started itself ended, or a result that is no message's (providers.OWNERS): the turn
                # in flight, if any, is not settled by it (Claude turn correlation).
                log.info("session %s: a turn that is no message's ended; the turn in flight goes on", s.session_id)
                return
            if s.in_flight is None:
                log.warning("session %s: a turn ended that the host did not start", s.session_id)
                return
            msg, s.in_flight, s.busy_since = s.in_flight, None, None
            timed_out, s.interrupted_at = s.interrupted_at is not None, None
            s.denials, s.waiting = ev.denials, bool(ev.denials)
            ok = bool(ev.ok) and not timed_out
            self._unwritten(s)      # an interrupt not one byte of which reached the process is never written
            # Interrupted by the restart only when its interrupt was written whole and the provider says that ended
            # the turn (an abort it did not refuse, `interrupted`): a turn that finished first, or failed for another
            # reason, keeps its own outcome and the restart's message simply runs next.
            check = getattr(s.provider, "interrupted", None)
            by_restart = (s.restart_by is not None and s.restart_into == msg.id and s.restart_written
                          and not timed_out and check is not None and bool(check(ev)))
            detail = (self._timeout_detail() if timed_out else INTERRUPTED.format(n=s.restart_by) if by_restart
                      else ev.detail)
            end = HostEvent(s.session_id, "turn_ended", msg.id, ok=ok, denials=ev.denials, meta=dict(ev.meta),
                            detail=detail, text=ev.text,
                            answered=bool(ev.answered),     # the adapter's word: the provider took the turn
                            restarted_by=s.restart_by if by_restart else None)
            steer = self._steer_end(s, msg.id, native=bool(ev.answered), evidence=ev.steer)
            if steer is HOLD and not self.claude_steer():
                steer = None        # (round 9, ruling F) Claude steering off: never a hold (unreachable: no steer)
            if steer is HOLD:
                s.in_flight = msg       # held: N stays in flight here until its end is published
                self._hold(s, end, now, out)
            else:
                out.append(dataclasses.replace(end, steer=steer) if steer is not None else end)
            # the old turn has settled: the restart's message is the next ordinary one. (PS1) Its end is published:
            # a raise from here on is recoverable (`_forget_restart` redone, idempotent; the save left to the next)
            self._committed(lambda: self._forget_restart(s), self._save_state)
        elif ev.kind == "approval_requested":
            if s.held is not None:
                # (Claude steering) N's end is held: an approval request now is the steer's own turn's, or the CLI's,
                # never N's (N is over); it is said in the log, and nothing of N changes.
                log.info("session %s: an approval request while the end of message %s is held (not that turn's)",
                         s.session_id, s.held.end.message_id)
                return
            s.denials, s.waiting = ev.denials, True
            out.append(HostEvent(s.session_id, "approval_requested", s.in_flight.id if s.in_flight else None,
                                 denials=ev.denials))
        elif ev.kind == "usage":
            # What the provider said about its plan's usage (providers.KINDS): each window's latest per runner, with
            # its own time, for the node's hello (account_pools.py). Advisory: nothing about the session or its turn
            # changes, and nothing here can fail (`note_usage`).
            self.note_usage(self.config.runner_key(s.agent, s.runtime), ev.usage, now)
        elif ev.kind == "fatal":
            self._end(s, ev.detail or "the provider reported a fatal error", now, out)
        elif ev.kind == "start_failed":
            # This process cannot serve the session (its handshake was refused). The message that was waiting on it
            # fails with the reason, the process is stopped, the session stays: the next message starts another.
            # If the provider says its session cannot be resumed, that is put on record FIRST (the flag, the state
            # file, the provider id's record): a host that restarts right after the failure was reported must not
            # try the same resume again.
            if not self._correct_start_mode(s):
                # (Final reads off the lock; the independent review, S1) a correction that needs a stderr text not in
                # memory is not supported on this path (no provider has both: tests/test_final_reads.py's static pin):
                # it is skipped, and said once, content-free
                log.warning("session %s: its start-mode correction was skipped: its stderr text was not in memory",
                            s.session_id)
            self._save_state()
            refused = ev.detail or "the agent process refused to start the session"
            if not self._sup_fence_first(s, now, reason=refused):
                return      # (review 2, finding 1: BUSY: nothing settled; the stop kept, with its reason)
            if self._supervised(s):
                s.sup_start_failed = True       # (C3-2b-4a, L1: the settlement's handshake branches are not taken)
            self._fail_start(s, refused, out)
            self._stop(s, now)

    def _check_access(self, s: Session, ev: Event, now: float, out: list[HostEvent]) -> bool:
        """The kill switch, on every `init` (whatever turn it starts: a message's, the CLI's own, a steer's own). The
        session's access was decided from its command line before it started; what the process says it really runs
        this turn with can only end it: bypassed where it was not started as full, not bypassed where it was, more
        than read-only where that was asked, or nothing verifiable where the access asked for depends on it. False:
        the session ended."""
        problem = (session_access.verify(s.asked, s.access, ev.mode, ev.tools)
                   if getattr(s.provider, "verifies_mode", False) else None)
        if problem is not None:
            log.warning("session %s: %s", s.session_id, problem)
            self._end(s, problem, now, out)
            return False
        if s.access == "full" and ev.mode == "bypassPermissions":
            s.confirmed_by = s.child    # Claude took the mode: while THIS process lives a child may be `full`
        return True

    def note_usage(self, key: str | None, observations, now: float) -> None:
        """Keep each window's newest observation for runner `key` (`usage`: key -> window -> observation | {at}),
        each through providers.clean_usage, at most providers.USAGE_WINDOWS_MAX windows (the newest). It never
        raises: usage is advisory (account_pools.py, rule (b))."""
        try:
            if key is None or not isinstance(observations, list):
                return
            with self.usage_lock:
                windows = dict(self.usage.get(key) or {})
                for obs in observations[:providers.USAGE_WINDOWS_MAX]:
                    clean = providers.clean_usage(obs)
                    if clean is not None:
                        windows[clean["window"] or "-"] = clean | {"at": now}
                newest = sorted(windows.items(), key=lambda kv: -kv[1]["at"])[:providers.USAGE_WINDOWS_MAX]
                self.usage[key] = dict(newest)
        except Exception:
            log.debug("a usage observation could not be kept; it is advisory and was dropped", exc_info=True)

    def _reap(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """The process is let go of only once its whole process group is gone, however its leader ended: stopped by
        the host (a close, a timeout, a withdrawn turn, a failed write), or on its own (it exited, or crashed). A
        leader that exits on its own while members of its group are left is treated as an exit at once (its work
        fails as below), and its group is then stopped the way the stop path stops one (SIGTERM, SIGKILL after the
        grace): the handle is kept until the group is gone, and so is its entry in the node's registry (node_groups):
        nothing this node starts goes into that directory meanwhile, a session's process or a dispatched run."""
        s.final_read_wait = False
        if self._supervised(s):
            # (C3-2b-3b, C) a supervised process's facts (its exit, LOST or UNKNOWN, REFUSED) are applied by the proof
            # phase's apply step (`apply_observation`), from an observation made off the runner lock; nothing of C1's
            # pid-based reap (its probe, its proof, its survivor stop) is ever taken for it
            return
        code = s.child.poll()
        if code is None:
            return
        if self.group_alive(s.child.pid) and (s.stopping_since is not None or self.groups.may_signal(s.group_token)):
            if s.stopping_since is None and self.steer_stopped and (s.parked or self._steering(s)):
                # (ruling T) after the latch the bulk stop owns a steering session: nothing decided or signalled
                # here; its group is only registered as stopping, so nothing starts beside it. (Review round 5,
                # ruling Z2) That registration is no SIGTERM: `stopping_since` stays unset, so no SIGKILL can come
                # of it; the bulk stop sends the SIGTERM (`_stop`) and the SIGKILL follows the grace from it. Parked:
                # what a later read settles changes nothing here (no ordinary path after the latch for it).
                s.parked = True
                self.groups.stopping(s.group_token)
                return
            if s.stopping_since is None:
                if self._stderr_wait(s):
                    # (DESIGN_NOTES_FINAL_READS.md) its stderr text is not in memory yet (it ended after this pass's
                    # reads were taken): nothing is decided or read here until a later pass has it; its group is only
                    # registered as stopping meanwhile (no signal), so nothing starts beside it
                    self.groups.stopping(s.group_token)
                    s.final_read_wait = True
                    return
                # It went by itself, leaving members of its group behind (a tool it started, say).
                self._read(s, now, out)
                live = self.live_attempt(s)
                now = self._drain_before_stop(s, now, out)      # a live steer attempt: all it wrote first (R3-05)
                if self._defer_tail(s):
                    # (PS1, third review) its read or drain left a retained tail: this exit is not settled and its
                    # members not stopped this pass; the group is registered as stopping (nothing starts beside it, no
                    # signal sent), the child stays attached, and the next pass's read handles the tail first
                    self.groups.stopping(s.group_token)
                    return
                if not s.ready:
                    self._correct_start_mode(s)
                def stop():
                    # main's stop of a leader that went leaving members, by identity (main's own line first)
                    log.warning("session %s: its process exited (code %s) and left members of its group: stopping "
                                "them", s.session_id, code)
                    self._stop_from(s, now, live)
                if self._steering(s):
                    if not self._claim(s, lambda: self._went_by_itself(s, code, s.ready, s.checking, out), stop):
                        s.parked = True     # (the latch came meanwhile: registered only, as above)
                        self.groups.stopping(s.group_token)
                        return
                else:
                    self._went_by_itself(s, code, s.ready, s.checking, out)
                    stop()
            return      # its leader is gone, but not its group: nothing starts beside that, nothing is reported reaped
        child, seen = s.child, {}

        def last_reads() -> None:
            # (C1, review round 2, A3: after the release rule fenced the checkout) main's last reads of it
            self._read(s, now, out)     # what it wrote on its way out (a result that just made it still counts)
            self._drain_before_stop(s, now, out)      # a live steer attempt: all it wrote, across reads (R3-05)
            self._defer_tail(s)     # (PS1, third review: a tail left here waits a pass; the release's proof sees it)
            if not s.ready and not self._correct_start_mode(s):
                seen["wait"] = True     # (its stderr text not in memory yet: the proof is not taken this pass)
            seen["ready"], seen["checking"] = s.ready, s.checking
        if not self._release(s, child, last_reads, hold=lambda: seen.get("wait", False)):
            # (C1) its leader exited; its group is not proved gone: kept, the next pass asks again. (Final reads off
            # the lock) Or its stderr text is not in memory yet: the fence stays (HELD, main's retry state for final
            # reads that did not finish), and the next pass, which has the text, releases it
            s.final_read_wait = seen.get("wait", False)
            return
        was_ready, was_checking = seen["ready"], seen["checking"]
        if s.held is not None and (s.held.fenced_at is not None or s.stopping_since is not None):
            # Its group is gone: published before any cleanup (B). (After #119, ruling A3) Also a held end whose stop
            # was armed but whose decision never ran (a reserved stop's commit, or a claim's decision, that raised
            # after escalation): settled here as the finalizer settles it, the process being gone.
            if s.held.decided is None:
                self._finalize_hold(s, "the process was stopped", out)     # (no process: published at once)
            else:
                self._publish_hold(s, out, s.held.decided)
        s.sealed_by = s.confirmed_by = None     # what that process said went with it
        stopped, s.stopping_since, s.killed, s.interrupted_at = s.stopping_since is not None, None, False, None
        s.parked = False
        s.outbuf.clear()
        if s.steer is not None and s.steer.outcome is not None:
            s.steer = None          # its turn is decided and its process is gone: nothing more of it is written
        close = getattr(child, "close", None)
        if close is not None:
            close()
        if s.transcript_fd is not None:
            os.close(s.transcript_fd)
            s.transcript_fd = None
        if not stopped:
            self._went_by_itself(s, code, was_ready, was_checking, out)
        self._release_steer(s)
        self._forget_restart(s)     # nothing is left to interrupt
        s.held_since = None
        self._save_state()

    def _proved_gone(self, child: Any) -> bool:
        """The proof the release rule asks for (`_release`), as an observation only: the leader's exit seen by its
        own handle (`poll()`) AND a complete listing of its group with no member (`group_absent`). Nothing is
        signalled; a probe that raises is no proof."""
        try:
            return child.poll() is not None and self.group_absent(child.pid) is True
        except Exception:
            return False

    def _release(self, s: Session, child: Any, prepare: Callable[[], None] | None = None,
                 final: bool = False, hold: Callable[[], bool] | None = None) -> bool:
        """(Ownership until verified exit, C1) The session's side of THE release rule (`Groups.release`), for the
        reap and the shutdown: the proof is the leader's exit OBSERVED by its own handle (`poll()`) AND a complete,
        successful membership observation of its group showing no member (`group_absent`). Proved: the tracking
        record (the process handle, its start time, the exact token and key) goes with the registry entry, so the
        durable entry goes at the next save. Not proved: everything is kept, HELD at once."""
        if child is None:
            return True
        self._never_c1(s, "C1's release")    # (C3-2b-3: C1's pid-based proof never touches a supervised process)
        token = s.group_token

        def forget() -> None:
            s.child, s.proc_start, s.ready = None, None, False
            s.group_token = s.group_key = s.group_dir = None
        fence = (s.group_key if s.group_key is not None else node_groups.key(s.cwd), s.cwd)
        # (PS1, third review) a child whose final reads left a retained tail (a recoverable fault in them, the drain's
        # included) is not released this pass: it stays attached and HELD (fenced), and the next pass's read handles
        # the tail, in its own bounded step, before this release is asked again
        absent = {"proved": False, "waited": False}

        def proof() -> bool:
            # (Final reads off the lock) `hold` True after `prepare`: its final reads are not finished (the stderr text
            # not in memory yet), so no proof is taken: the token is HELD, as when final reads raise, and asked again
            if hold is not None and hold():
                absent["waited"] = True
                return False
            # (PS1b, A4) the absence check's own answer is kept apart from the retained tail's deferral
            absent["proved"] = self._proved_gone(child)
            return absent["proved"] and not self._tail_of(s, child)
        released = False
        try:
            released = self.groups.release(token, proof, forget, fence, prepare)
        finally:
            # (C1, review round 3, S2) the one retention line, also when the final reads raised after the fence (the
            # token is HELD), so no hold is ever silent; (review round 4, R11 and A4) written once the group has
            # stayed unproved for the kill grace, or when the shutdown keeps it (`final`), and only once. (PS1b, A4)
            # Not asked when the group WAS proved gone and only a retained tail kept it (its line would be untrue).
            # (Final reads off the lock, after the #141 merge) Nor when only the stderr wait kept it: no absence check
            # was made, so neither the line nor its clock may come of it; the wait is bounded (FINAL_READ_SECONDS), and
            # the next pass's real proof arms the clock if the group is still there
            if (not released and not absent["waited"] and not (absent["proved"] and self._tail_of(s, child))
                    and self.groups.unproved_line(token, self.clock(), self.kill_grace, final)):
                log.warning("session %s: its process group could not be proved gone: its checkout stays held (no "
                            "signal is sent to it again)", s.session_id)
        return released

    LINGER_LOG_SECONDS = 60.0       # how often a process group that outlives its SIGKILL is said again

    def _lingering(self, s: Session, now: float) -> None:
        """A process group that is still there well after its SIGKILL (a member in uninterruptible sleep, say) keeps
        this session's next process, and any run this node would start in its directory, waiting. That shows here, in
        the node's log, not on the hub (an owner decision, review round 6): one line, repeated at intervals."""
        if not s.killed or now - (s.stopping_since or now) < 2 * self.kill_grace:
            return
        if now - s.linger_logged >= self.LINGER_LOG_SECONDS:
            s.linger_logged = now
            log.warning("session %s: its process group (pid %s) in %s is still there %.0f s after it was stopped and "
                        "killed; nothing starts in that directory on this node until it is gone", s.session_id,
                        getattr(s.child, "pid", None), s.cwd, now - (s.stopping_since or now))

    def _went_by_itself(self, s: Session, code: int, was_ready: bool, was_checking: bool,
                        out: list[HostEvent]) -> None:
        """Its process went by itself. The turn it had is lost; the next message starts a fresh process."""
        if s.ended:
            return
        if s.in_flight is not None:
            self._fail(s, f"the process exited (code {code}) before the turn ended", out)
        elif s.writing is not None:
            self._fail(s, f"the process exited (code {code}) before the message was written", out)
        elif s.inbox and ((s.provider.waits_for_ready and not was_ready) or was_checking):
            # It went during its handshake (or before it answered the question it was asked at its start). The
            # message that made it start fails with it: otherwise a process that can never start (a runner flag
            # Codex refuses) would be started again on every pass.
            self._fail_start(s, f"the process exited (code {code}) before it was ready", out)
        s.busy_since = None

    def _stderr_key(self, s: Session) -> tuple:
        """(Final reads off the lock) What a stderr read is taken for: the session, its incarnation, its exact process
        handle and where that process's part of the log starts."""
        return (s.session_id, s.gen, s.child, s.stderr_from)

    def _stderr_due(self, s: Session) -> bool:
        """(Final reads off the lock) A node's host would read this process's stderr log for its start-mode correction:
        its provider decides from that text, and the process never confirmed the session."""
        return (self.final_reads is not None and s.child is not None and not s.ready
                and getattr(s.provider, "session_exists", None) is not None
                and getattr(s.provider, "start_mode_reads_stderr", True) is not False)

    def _stderr_wait(self, s: Session) -> bool:
        """(Final reads off the lock) This process's stderr text is due and not in memory: its read is submitted (if
        it was not), and True while it is not done (a later pass, after the loop's wait off the lock, has it)."""
        if not self._stderr_due(s):
            return False
        key = self._stderr_key(s)
        if self.final_reads.result(key) is None:
            self.final_reads.submit(key, s.session_id, self.sessions_dir / f"{s.session_id}.stderr.log",
                                    s.stderr_from)
            self._wait_locked(key)
        return self.final_reads.result(key) is None

    def _wait_locked(self, key: tuple) -> None:
        """(The orchestrator's option 1; under the runner lock, the loop's thread) A read a reap just submitted (its
        process ended after the pass's look): its result waited for, from its worker, out of what is left of the pass's
        ONE budget (FINAL_READ_LOCKED_BUDGET, 0.25 s, for all its reaps together). A prompt read is in memory then, and
        the reap is main's, in main's tick; once the budget is spent the reap waits for a later pass, as before. The
        read never runs on this thread. (Never on the watchdog's thread: its steps reap nothing; a guard only.)"""
        left = self._locked_wait_left
        if on_watch():
            return
        began = time.monotonic()
        self.final_reads.wait_for(key, left)
        self._locked_wait_left = max(0.0, left - (time.monotonic() - began))

    def _correct_start_mode(self, s: Session) -> bool:
        """A process that went without ever confirming the session may have said why (stderr): the session it was told
        to create exists, or the one it was told to resume does not. The next process then starts the other way, so
        a wrong guess (a crash between the provider creating the session and anyone recording it) costs one failed
        message instead of every later one. Nothing is retried here.
        (DESIGN_NOTES_FINAL_READS.md) On a node's host the log is never read here: its text comes from memory, read
        off the lock (`FinalReads`, for this exact process). Not there yet (its process ended after the pass's reads
        were taken): the read is submitted, nothing is applied, and False (the caller waits for a later pass). A
        provider that decides from its protocol alone (Codex) reads nothing, as main's unreadable log. True: done."""
        said = getattr(s.provider, "session_exists", None)
        if said is None:
            return True
        if self.final_reads is None:
            try:
                with open(self.sessions_dir / f"{s.session_id}.stderr.log", "rb") as f:
                    f.seek(s.stderr_from)
                    stderr = f.read(STDERR_READ_BYTES).decode("utf-8", "replace")
            except OSError:
                stderr = ""     # a provider may know from its own protocol instead (Codex's refused thread/resume)
        elif getattr(s.provider, "start_mode_reads_stderr", True) is False:
            stderr = ""         # (its own protocol decides: the log is not read)
        else:
            key = self._stderr_key(s)
            got = self.final_reads.result(key)
            if got is None:
                self.final_reads.submit(key, s.session_id, self.sessions_dir / f"{s.session_id}.stderr.log",
                                        s.stderr_from)
                self._wait_locked(key)                  # (out of the pass's one budget)
                got = self.final_reads.result(key)
                if got is None:
                    return False
            stderr = got
        exists = said(stderr)
        if exists is not None and exists != s.resume:
            log.warning("session %s: its process said the session %s; the next one %s", s.session_id,
                        "already exists" if exists else "does not exist", "resumes it" if exists else "creates it")
            s.resume = exists
            if not exists and s.provider.waits_for_ready:
                # The provider's own session (it issued the id) is not to be resumed again: its id is forgotten, and
                # the fresh start is put on record in its place, where a restarted host finds it.
                s.provider_id, s.fresh_start = None, True
                self._record_fresh_start(s.session_id)
        return True

    def _timeout_detail(self) -> str:
        return f"timed out after {self.timeout_minutes:g} minutes"

    def _take_back(self, s: Session, now: float, out: list[HostEvent]) -> None:
        if s.writing is not None and s.turn_at is not None and self.holding(s):
            # A message is never held while staged (a verified Claude incarnation; `turn_at` is tracked for no other):
            # not one byte of it accepted and the CLI runs a turn of its own, so it goes back to the inbox. Seen here,
            # after the pass's reads and, for a line with no budget, main's write-timer check (review round 16), and
            # before its budget, any other timeout or any write is looked at (`_steps`).
            self._unstage(s, now, out)

    def _hold_to_timeout(self, s: Session, now: float, out: list[HostEvent],
                         gates: tuple[bool, bool] | None = None) -> None:
        if (s.writing is not None and s.turn_at is not None and s.writing.counted is not None and gates is not None
                and self._counting(s, s.writing, gates)):
            # ONE clock at every pass for a message staged with not one byte accepted (review rounds 11 and 12): an
            # EARNED message's budget while its counted state holds (`_decide`, earlier in this pass; not this
            # staging's write timer, C5-01, C6-01); otherwise main's write timer from the staging, below, exactly as
            # on main: while the host withholds it (`may_start` false: a latch the watchdog does not see), or with
            # no budget (not earned: a candidate's, an other version's: main's path, entirely, C7-01). The write
            # timer never restarts while the line stays staged, so it never gets more than that timer plus its
            # counted budgets; and the gates are the decision point's one reading (`_decide`).
            return
        if s.busy_since is None:
            return
        if s.interrupted_at is not None:
            if now - s.interrupted_at >= self.kill_grace:     # the provider's own interrupt did not end the turn
                live = self.live_attempt(s)
                if live:
                    now = self._drain_before_stop(s, now, out)      # (R3-05)
                    if s.in_flight is None and s.writing is None:
                        return
                if self._steering(s):
                    # (ruling T; enabling PR, ruling S1: the cause and the session's state decide the path)
                    self._cutoff_stop(s, self._timeout_detail(), now, out, live=live, cause=CAUSE_TIMEOUT)
                    return
                if not self._sup_fence_first(s, now, reason=self._timeout_detail()):
                    return      # (review 2, finding 1: BUSY: nothing settled; the stop kept)
                self._fail(s, self._timeout_detail(), out)
                self._stop_from(s, now, live)
            return
        if not s.busy and (not s.ready or s.checking):
            # A handshake, not a turn. It has its own short limit, so a process that never becomes ready fails the
            # message waiting on it now and not after a whole turn's timeout.
            if now - s.busy_since < self.handshake_seconds:
                return
            if s.checking:
                # It never said whether bypass is switched off in it: not accepted where it may not be. Nothing
                # was written to it but the question.
                log.warning("session %s: %s", s.session_id, session_access.SEAL_UNVERIFIED)
                self._end(s, session_access.SEAL_UNVERIFIED, now, out)
                return
            limit = f"the agent process was not ready after {self.handshake_seconds:g} seconds"
            if not self._sup_fence_first(s, now, reason=limit):
                return      # (review 2, finding 1: BUSY: nothing settled; the stop kept)
            if self._supervised(s):
                s.sup_start_failed = True   # (review 3, finding 2: the start is answered; a loss takes no handshake
                #                             branch for the next message, as for a refused handshake: L1)
            self._fail_start(s, limit, out)
            self._stop(s, now)
            return
        if now - s.busy_since < self.timeout_minutes * 60:
            return
        data = s.provider.interrupt() if s.in_flight is not None and not s.outbuf else None
        if data is not None:
            for b in data:
                s.outbuf += b
            s.interrupted_at = now
            return
        live = self.live_attempt(s)
        if live:
            now = self._drain_before_stop(s, now, out)      # a native end behind buffered output is N's own (R3-05)
            if s.in_flight is None and s.writing is None:
                return
            if (s.held is not None and s.busy_since is not None
                    and now - s.busy_since < self.timeout_minutes * 60):
                return      # the drain found S's own turn begun: its fresh clock holds (part D)
        if s.held is None and s.steer is not None and s.steer.lost and s.steer.outcome is None:
            detail = STEER_UNATTRIBUTED     # (part A's third exception: N's result was never attributed)
        else:
            detail = self._timeout_detail()
        if live or s.held is not None:
            # (ruling N: the held timeout too. Enabling PR, ruling S1: a held end's own timeout, with steering on,
            # reserves without waiting; a live attempt's timeout before N's native end, as every other (a Codex
            # attempt's included), is main's)
            self._cutoff_stop(s, detail, now, out, live=live, cause=CAUSE_TIMEOUT)
            return
        if not self._sup_fence_first(s, now, reason=detail):
            return      # (review 2, finding 1: BUSY: nothing settled; the stop kept)
        self._fail(s, detail, out)
        self._stop_from(s, now, live)

    def _unwritten(self, s: Session) -> None:
        """At the end of the turn a restart's interrupt was for: if not one byte of it reached the process (a pipe that
        took nothing, `restart_mark`), it is taken out of the buffer and never written, and the turn keeps its own
        outcome."""
        mark = s.restart_mark
        if mark is None or mark[0] < 0:
            return
        start, length = mark
        del s.outbuf[start:start + length]
        s.restart_mark = None
        s.restart_written = False
        if s.steer is not None and s.steer.mark is not None and s.steer.mark[0] > start:
            s.steer.mark = (s.steer.mark[0] - length, s.steer.mark[1])

    @staticmethod
    def _forget_restart(s: Session) -> None:
        s.restart_by = s.restart_into = s.restart_mark = None
        s.restart_sent = s.restart_written = False

    def _fail(self, s: Session, detail: str, out: list[HostEvent]) -> None:
        """Give up on the session's turn: failed, and never written again (a restart asked for it: no link). A held
        end (Claude steering) is not failed: the finalizer decides S and publishes N's native end (`_finalize_hold`)."""
        if s.held is not None and s.in_flight is not None and s.in_flight.id == s.held.end.message_id:
            self._finalize_hold(s, detail, out)
            self._forget_restart(s)
            return
        msg, delivered = (s.in_flight, True) if s.in_flight is not None else (s.writing, False)
        s.in_flight = s.writing = s.busy_since = None
        if msg is not None:
            out.append(HostEvent(s.session_id, "turn_ended", msg.id, ok=False, delivered=delivered, detail=detail,
                                 steer=self._steer_end(s, msg.id, native=False) if delivered else None))
        self._forget_restart(s)

    def _fail_start(self, s: Session, detail: str, out: list[HostEvent]) -> None:
        """A process did not get through its handshake (refused, timed out, exited, or would not take the bytes). The
        message that made it start fails with it, exactly once: it leaves the inbox here, so whichever path sees the
        failure first settles it and nothing starts a process for it again."""
        if not s.busy and s.inbox:
            s.writing = s.inbox.popleft()
        self._fail(s, detail, out)

    @staticmethod
    def holding(s: Session) -> bool:
        """The session's provider is running something of its own in it (`holds_turns`): a turn nobody here started.
        Its process is then not idle, whatever the host's own books say."""
        holds = getattr(s.provider, "holds_turns", None)
        return s.child is not None and holds is not None and bool(holds())

    def _held(self, s: Session, now: float, out: list[HostEvent]) -> bool:
        """The provider's session is busy with something of its own (`holds_turns`): the next message waits, for at
        most the turn timeout. Past that the message fails and the process is stopped (the next one resumes)."""
        if not self.holding(s):
            s.held_since = None
            return False
        if s.held_since is None:
            s.held_since = now
        if now - s.held_since >= self.timeout_minutes * 60:
            s.writing, s.held_since = s.inbox.popleft(), None
            busy = (f"the agent was busy with a turn of its own for {self.timeout_minutes:g} minutes; the message "
                    "was not written")
            if not self._sup_fence_first(s, now, reason=busy):
                return True     # (review 2, finding 1: BUSY: nothing settled; the stop kept; the message, being
                #                 written, is failed with this reason by the exit's settlement; its stdin is cut off)
            self._fail(s, busy, out)
            self._stop(s, now)
        return True

    @staticmethod
    def _correlated(s: Session) -> bool:
        """The session's live process is a Claude incarnation its adapter verified (turn correlation): the only one
        whose host behaviour differs from main's."""
        return s.child is not None and getattr(s.provider, "verified", False) is True

    # What was observed, not why (review round 8, C8-03): a held message and a pipe that takes nothing look alike.
    HELD = ("not one byte of the message was accepted by the agent's process in two periods of {m:g} minutes; the "
            "message was not written")

    def _barrier(self, s: Session, now: float, out: list[HostEvent]) -> bool:
        """The write barrier of a verified Claude incarnation (`holds_turns`: a turn the CLI started itself runs),
        owned by the inbox: True, its first message waits (never one being written: `_unstage`). The wait is
        bounded by the message's one no-progress budget, in counted time (`_decide`, `_spent`), also on the binding
        path (`unbound`), where only the CLI's own turn stands between the message and the restart it needs."""
        return self.holding(s)

    def _holder(self, s: Session) -> _Message | None:
        """The message whose budget can run now: the one staged with not one byte of its line accepted, or the first
        in the inbox with nothing being written or in flight."""
        if s.writing is not None:
            return s.writing if s.turn_at is not None else None
        return s.inbox[0] if s.inbox and s.in_flight is None else None

    def _counting(self, s: Session, msg: _Message, gates: tuple[bool, bool]) -> bool:
        """Is `msg` in a COUNTED state now, one in which the agent's process is what holds it back? Exactly two, in a
        live process and with nothing on the host side withholding it (`_withheld`, ONE list for both): (b) it is
        staged with not one byte of its line accepted, and its process was started with the binding the session has
        now (on a new binding main withdraws the staged line, BINDING_CHANGED, later in this pass); (a) it is first in
        the inbox and the CLI's own turn is open (`holding`). Nothing else counts: no process, one going down (the
        restart for a new binding included), the turn gate closed, `may_start` false, a handshake or settings check
        pending, a stopping group, no slot. A new binding while the CLI's turn runs is (a): the host would restart
        the process for it at once, and waits only because the agent runs a turn of its own (and main's Claude path
        waits for no such turn at all). `gates`: the decision point's one reading (`_decide`)."""
        if s.child is None or s.stopping_since is not None or s.ended:
            return False
        if s.writing is not None:
            if s.writing is not msg or s.turn_at is None or s.unbound:
                return False
        elif s.in_flight is not None or not s.inbox or s.inbox[0] is not msg or not self.holding(s):
            return False
        return not self._withheld(s, gates)

    @staticmethod
    def _withheld(s: Session, gates: tuple[bool, bool]) -> bool:
        """The host-side conditions under which the host itself withholds a session's next (or staged) message, for
        both counted states (`_counting`): a handshake or a settings check pending, the turn gate closed (main
        withdraws a staged line then, TURN_WITHDRAWN, later in this pass), `may_start` false."""
        turn_gate, may_start = gates
        return bool(s.checking or (s.provider.waits_for_ready and not s.ready) or not turn_gate or not may_start)

    def _read_gates(self, s: Session) -> tuple[bool, bool]:
        """The turn gate and `may_start`, read at a decision point (`_decide`), only for a message with a budget, or
        one that could earn one there (its process verified right then and not stopping): `may_start` through `may_start_query` (the
        node's `may_start` sets its latch at the self-stop deadline; the query never does). The turn gate is the
        node's own question (node_sessions `_turn_allowed`; for a `full` child it polls the parent's process): so
        for an off-version or no-init process with no budgeted message, main's sequence of those calls, exactly."""
        may = self.may_start_query if self.may_start_query is not None else self.may_start
        return (self.turn_gate is None or bool(self.turn_gate(s)), may is None or bool(may()))

    def _decide(self, s: Session, now: float, out: list[HostEvent]) -> tuple[bool, tuple[bool, bool] | None]:
        """THE session's one decision point in a tick (`_steps`). Nothing is remembered from reading lines (review
        round 15): what decides is the state as it is here, after the tick's reads, reaps and the take-back. For the
        message in the budget position (first in the inbox with nothing written or in flight, or staged with not one
        byte accepted):
        - no budget, and the process not verified right now (`_correlated`) or going down (review round 17), or the
          line staged with main's write timer due (`_overdue`: earning cannot rescue an overdue line, review round
          15): nothing at all, not even a gate read (main's path: its write timer, `_hold_to_timeout`);
        - otherwise the gates are read once (`_read_gates`), and with that reading: with no budget yet it is EARNED
          if its counted state holds now (the process verified, live, not stopping, nothing host-side withholding),
          and its budget starts here, from zero (`counted`; the first interval counts from this pass's end, `_mark`);
        - with a budget: the interval since the last pass's end is added if the message was in a counted state at
          both ends (the end of the last pass, `counted_at`; now, in this reading), and `_spent` compares.
        Conservative: no time in which the host may have withheld it, or the CLI's turn may have ended, is counted; it
        loses at most one pass interval each time the message enters or leaves a counted state. A budget is acted
        on at the decision at which it is reached, in its counted state, so it never stops a process nor fails a
        message while the host withholds it. Returns (whether it acted, the gate reading or None); when it acted,
        nothing else is written in that pass."""
        msg = self._holder(s)
        if msg is None or (msg.counted is None and (not self._correlated(s) or s.stopping_since is not None
                                                     or self._overdue(s, msg, now))):
            return False, None      # (a stopping process earns nothing: no reading could decide anything, round 17)
        gates = self._read_gates(s)
        counting = self._counting(s, msg, gates)
        if msg.counted is None:
            if counting:
                msg.counted = 0.0       # earned: counting starts, from zero, here (`_mark` sets its end)
            return False, gates
        if not counting:
            return False, gates
        if msg.counted_at is not None:
            msg.counted += now - msg.counted_at
        return self._spent(s, msg, now, out), gates

    def _overdue(self, s: Session, msg: _Message, now: float) -> bool:
        """`msg` is the line staged with main's write timer due now (as `_hold_to_timeout` will find it)."""
        return s.writing is msg and s.busy_since is not None and now - s.busy_since >= self.timeout_minutes * 60

    def _mark(self, s: Session, now: float, gates: tuple[bool, bool] | None) -> None:
        """The end of every pass: one end of the next interval (`_decide`): a message with a budget is in a counted
        state as the pass ends, in the decision point's reading (none taken: it is not), or it is not."""
        msg = self._holder(s)
        if msg is not None and msg.counted is not None:
            msg.counted_at = now if gates is not None and self._counting(s, msg, gates) else None

    def _spent(self, s: Session, msg: _Message, now: float, out: list[HostEvent]) -> bool:
        """THE one comparison of a message's no-progress budget with the turn timeout, made only by `_decide`, in a
        counted state (a live process exists). A message has a budget only once it is EARNED (`_decide`: its process
        verified and its counted state, both at a decision point; review rounds 14 and 15: no provisional budget, no
        evidence carried), and from then on that budget governs it until the first byte of its line is
        accepted (`_write`), whatever the process's verification state is meanwhile; with VERIFIED empty no message
        ever has one, and its path is main's. It counts only COUNTED time (`_counting`), from its earning, kept
        across unstages, restagings, the end of the CLI's turns and a downgrade. When it reaches the timeout:
        - a first budget is the 7b restart: True; the message stays (or goes back, unstaged) first in the
          inbox, its second budget starts from nothing, and its process is stopped;
        - a second budget: True; it fails as main's `_held` fails it, never written.
        So an unwritten budgeted message accumulates at most two timeouts of counted time (each plus at most one
        pass); the budget never fails it at its first expiry (that is the 7b), and a host-side wait never makes the
        BUDGET act (it is not a counted state). Main's write timer still applies to a staged line the host withholds
        with `may_start` false (latched, not silent: it stays staged), and can fail it then, as on main. Its wall
        time is unbounded only by host-side waits, as on main."""
        if msg.counted is None or msg.counted < self.timeout_minutes * 60:
            return False
        if s.writing is msg:
            self._unstage(s, now, out)      # exactly its own bytes leave the buffer: it is first in the inbox again
        if not msg.recovered:
            msg.recovered, msg.counted, msg.counted_at = True, 0.0, None
            log.warning("session %s: message %s made no progress for %g minutes (not one byte of it accepted on "
                        "stdin); its process is stopped and the message, never written, waits for the next one",
                        s.session_id, msg.id, self.timeout_minutes)
            self._stop(s, now)
            self._save_state()
            return True
        log.warning("session %s: message %s made no progress for a second %g minutes (not one byte of it accepted "
                    "on stdin); it fails, never written", s.session_id, msg.id, self.timeout_minutes)
        s.writing = s.inbox.popleft()
        if not self._sup_fence_first(s, now, reason=self.HELD.format(m=self.timeout_minutes)):
            return True     # (review 2, finding 1: BUSY: nothing settled; the stop kept, with its reason)
        self._fail(s, self.HELD.format(m=self.timeout_minutes), out)
        self._stop(s, now)
        return True

    def _unstage(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """A staged turn not one byte of which was accepted, and the CLI is seen to run a turn of its own: the
        message goes back FIRST in the inbox, ahead of any successor, and exactly its own bytes leave the buffer
        (`turn_at`, `turn_len`: the rest of a partly written control frame before it, and anything queued after
        it, stay exactly as they were, and still go). The adapter keeps no trace of it (`unstaged`), so a later
        staging is a first one, with its own write clock; the inbox owns the wait from now (`_barrier`, at the
        pass's write decision, as for any message in the inbox), within the message's one budget (`_spent`)."""
        msg = s.writing
        del s.outbuf[s.turn_at:s.turn_at + s.turn_len]
        s.writing = s.busy_since = s.turn_at = None
        s.inbox.appendleft(msg)
        s.provider.unstaged()
        log.info("session %s: message %s, not one byte of it written, waits again: the agent began a turn of its own",
                 s.session_id, msg.id)
        self._save_state()

    def awaiting_text(self, s: Session) -> bool:
        """(Final reads off the lock; Sol's reviews of 2901f16 and 5fa0b90) The session's leader is reaped and its reap
        waits for its stderr text, with no stop sent: the survivor branch's (a member was alive at that reap's probe)
        or the release's (its group HELD as well). That probe is the only evidence its group number is still its own:
        no signal by number is sent to it on that evidence, at any site (`_stop`, the shutdown's TERM and KILL steps,
        `stop_all`'s bulk KILL; `_kill_if_due` needs a stop clock, which it never gets); the next reap probes again (or
        the shutdown's final release proves the group gone, or keeps it HELD). False whenever the read was prompt."""
        return s.child is not None and s.final_read_wait and s.stopping_since is None

    def _stop(self, s: Session, now: float, at_signal: bool = False, reserved: bool = False,
              shutdown: bool = False) -> None:
        """`at_signal` (review round 8, R8-01): passed True only by a single-session steering caller, for the stop
        that directly follows a live attempt's drain in that same call, or the contact cut's: the stop is then dated
        by a clock read immediately before its SIGTERM (after the registry, `poll` and the group probe, R8-02), so no
        SIGKILL comes before the grace from it. Every other caller passes nothing: main's `now`, exactly as on main.
        Nothing about the dating is stored or inferred from a slot or a past drain.
        `shutdown` (review round 4, R10's audit; only `_stop_all`): a group vetoed but not HELD (the node's shutdown
        KILL came first, node_sessions `kill`, where main's shutdown then ran this stop in full) keeps main's
        bookkeeping, its stop's clock and its STOPPING mark, with no signal, so the shutdown's final reads decide as
        on main (a stopping process's late turn events are dropped, `_take_lines`). A HELD one gets nothing (R2)."""
        if self._supervised(s):
            if reserved or shutdown:
                # (the reserved stop is C1's numeric kind, which every steering route branches away from first, and the
                # node's shutdown is C3-2b-4b-2's; refused before anything is changed. C3-2b-6: `at_signal` is no
                # longer refused: it only dates a SIGTERM, and a supervised stop sends none, the shim dating its own)
                self._unfinished(s, "stopping")
            if not s.child.over:
                self._sup_stop(s, now)      # (C3-2b-4b-1: by command; never `may_signal` or a number)
            return      # (C3-2b-3b: its CLI is over, so there is nothing to stop: its release comes by proof alone)
        if self.awaiting_text(s):
            # (Final reads off the lock; Sol's reviews of 2901f16 and 5fa0b90) its leader is reaped, a member of its
            # group was alive at that reap's probe, and the reap waits for its stderr text before main's stop of the
            # survivors: no signal by number now, on that older probe (the last member may have gone since, its pgid a
            # stranger's), and no stop clock (so no KILL). The next reap probes again and stops the survivors in that
            # same hold, as main's reap does, or releases a group found gone. The shutdown's too: its final release
            # proves the group gone, or keeps it HELD (C1's rule for a group not proved gone at shutdown)
            return
        if s.child is not None and not self.groups.may_signal(s.group_token):
            if shutdown and s.stopping_since is None and self.groups.state(s.group_token) != self.groups.HELD:
                s.stopping_since = now
                self.groups.stopping(s.group_token)
            return      # (C1, R2) HELD: proof-only; no signal and no signal clock
        if s.child is not None and s.stopping_since is None:
            s.stopping_since = now
            # (Review round 9, ruling D1) `reserved`: the claim already marked the group STOPPING without waiting
            # (`_claim`); that is the one difference from main's `_stop`. Everything after it is main's code, so a
            # failure after it (a SIGTERM that raises) is main's, in main's form: the kill clock stays and the kill scan
            # escalates to SIGKILL after the grace.
            if not reserved:
                self.groups.stopping(s.group_token)     # from now on nothing starts in its directory until it is gone
            # The whole process group (PopenChild). Not once all of it is known to be gone (a caller may have
            # stopped it already, node.shut_down): its id could be another group's by now.
            if s.child.poll() is None or self.group_alive(s.child.pid):
                if at_signal:
                    s.stopping_since = self.clock()
                if s.held is not None and s.held.fenced_at is not None:
                    s.held.fenced_at = self.clock()     # (shoulds) the bounded publication counts from the SIGTERM
                s.child.terminate()

    def _release_steer(self, s: Session) -> None:
        """(Review round 9, R9-02) Releasing a process releases its steer slot: the attempt was taken for that
        process, and N's end (settled before this on every path that lets a process go) decided it. Only the uuid
        stays, in `steered`, so the same steer is never taken again; a replacement process starts with no slot."""
        s.steer = None      # (one process at a time: any slot held now was taken for the one let go of)

    def _sup_stop(self, s: Session, now: float) -> bool:
        """(Ownership C3-2b-4b-1, S2 to S4; under the runner lock) The stop of a supervised CLI that still runs, by
        command only. COMMITTED (True) in one step: the checkout FENCED (STOPPING), the stop-intent clock set
        (`stopping_since`: from it, nothing more is written to the session, as main's `_steps` writes nothing to a
        stopping process) and the view's stdin cut off; then TERM is asked for (`_sup_deliver`). (Review, findings 2
        and 3) The fence only TRIES the registry (`try_stopping`), on the loop's path as on the watchdog's: it can be
        held across an ordinary spawn, and the runner lock is held here. BUSY commits NOTHING (no clock, no
        settlement, no command; False): its stdin is cut off at once and the stop request is KEPT (`sup_stop_wanted`),
        retried by `_kill_if_due` on every pass of the loop and of the deadline watchdog, whatever the hub's contact.
        Already stopping: True, nothing changed. No pid, no group id, no `may_signal`, no veto (S4)."""
        if s.stopping_since is not None:
            return True
        if self.groups.try_stopping(s.group_token) == node_groups.Groups.BUSY:
            s.child.cut_writes()        # (nothing committed; nothing more reaches the CLI meanwhile)
            s.sup_stop_wanted = True
            return False
        s.sup_stop_wanted = False
        s.stopping_since = now
        s.child.cut_writes()
        s.sup_cmd = "TERM"
        self._sup_deliver(s, now)
        return True

    # (C3-2b-6) the kinds of a supervised steering stop's decision: a steer frame cut (N failed STEER_CUT, the slot
    # let go), or a route's failure of N (a held end's cut, a timeout, a broken pipe, a cancel: `_fail`, which hands
    # a held N to the finalizer)
    SUP_CUT, SUP_FAIL = "cut", "fail"

    def _sup_steering_stop(self, s: Session, now: float, kind: str, why: str, out: list[HostEvent]) -> bool:
        """(Ownership C3-2b-6, Sol's Q1 and Q2; under the runner lock, also on the deadline watchdog) THE stop of a
        supervised session for a steering route (`_steer_cut`; `_cutoff_stop`: a held end's cut, a timeout, a broken
        pipe while writing; a cancel of a steering turn), in place of `_reserved_stop`, which a supervised session
        never reaches: no pid, no group id, no probe, no signal. Under the cutoff latch (after it, the bulk stop owns
        the session: False, nothing done):
        - the stop by command, `_sup_stop`: the launch's token tried in the registry WITHOUT waiting; COMMITTED, the
          checkout fenced (STOPPING), the stop-intent clock set, stdin cut off (a steer frame written in part
          included: nothing more of it reaches the CLI) and TERM asked; escalation is then `_kill_if_due`'s (KILL owed
          once the grace from the intent is over; the shim sends none before its own TERM attempt plus the grace);
        - then the route's decision, ONCE (`_sup_steer_commit`): N's outcome by the route's existing rule, S's by the
          existing evidence rules (a held end goes to the finalizer, published within 2 x kill grace of this commit).
        BUSY: stdin is cut off, the stop is kept (`sup_stop_wanted`), the decision is kept KEYED to the launch, N and S
        (`sup_steer`), and the route's reason is kept for the exit's settlement, bound to N (`_sup_keep_reason`), in
        case the CLI ends before the stop commits: False, nothing decided or published. Memory and non-blocking calls
        only (the registry tried, the command capability asked once), so the watchdog may make it."""
        slot = s.steer
        with hostlog.BOUNDARY, self._steer_stop_lock:
            if self.steer_stopped or (slot is not None and slot.stopping):
                return False
            n = s.held.end.message_id if s.held is not None else (
                slot.into if slot is not None else (s.in_flight or s.writing).id if s.busy else None)
            key = (s.launch, n, slot.uuid if slot is not None else None)
            if s.stopping_since is None and not self._sup_stop(s, now):
                if s.sup_steer is None or s.sup_steer[:3] != key:
                    # (Sol's review of 1a256be, finding 3) ONE authoritative decision per launch, N and S: the first
                    # route kept stands (a cancel kept on a busy registry is never replaced by a later cut of the same
                    # frame); only a stale one, kept for another key, is replaced
                    s.sup_steer = key + (kind, why)
                self._sup_keep_reason(s, why)
                return False
            kept, s.sup_steer = s.sup_steer, None
            if kept is not None and kept[:3] == key:
                # (Sol's review of cf4b4a5) the stop commits on THIS route's call (the registry freed before
                # `kill_due` retried the kept stop): the decision kept earlier for the same launch, N and S is the one
                # made, never this later route's; one kept for another key is stale and dropped
                kind, why = kept[3], kept[4]
            self._claimer = threading.get_ident()
            try:
                self._sup_steer_commit(s, kind, why, out)
            finally:
                self._claimer = None
        return True

    def _sup_steer_commit(self, s: Session, kind: str, why: str, out: list[HostEvent]) -> None:
        """(C3-2b-6; the cutoff lock held, the stop committed) A supervised steering route's decision, as the ordinary
        route makes it after its stop (its log lines are deferred records)."""
        if kind == self.SUP_CUT:
            slot = s.steer
            s.outbuf.clear()
            log.warning("session %s: a steer to its process could not be written whole: the process is stopped",
                        s.session_id)
            if slot is not None and s.in_flight is not None and s.in_flight.id == slot.into:
                self._fail(s, STEER_CUT, out)
            s.steer = None
            return
        if s.writing is not None:
            s.outbuf.clear()        # (a turn half written is never completed: its process is stopped)
        self._fail(s, why, out)

    def _sup_steer_kept(self, s: Session) -> None:
        """(C3-2b-6, Q2; under the runner lock, also on the watchdog) The kept stop just committed: the kept steering
        decision, ONCE, only if its key still holds (the same launch attached, N still the turn in flight or held, S's
        slot still the one it was kept for); otherwise it is dropped (N ended natively meanwhile, or the launch was
        replaced: a stale intent never touches a replacement). After the latch, nothing (the bulk stop owns it)."""
        kept, s.sup_steer = s.sup_steer, None
        if kept is None:
            return
        launch, n, uuid, kind, why = kept
        current = s.held.end.message_id if s.held is not None else (s.in_flight.id if s.in_flight is not None else None)
        if (launch is not s.launch or n is None or current != n
                or (uuid is not None and s.held is None and (s.steer is None or s.steer.uuid != uuid))):
            return
        with hostlog.BOUNDARY, self._steer_stop_lock:
            if self.steer_stopped or (s.steer is not None and s.steer.stopping):
                return
            self._claimer = threading.get_ident()
            try:
                self._sup_steer_commit(s, kind, why, self._outbox)
            finally:
                self._claimer = None

    def _sup_fence_first(self, s: Session, now: float, reason: str | None = None, end: str | None = None) -> bool:
        """(C3-2b-4b-1, review 2, finding 1; under the runner lock) A route that SETTLES and then stops (a cancel, a
        timeout, a session's end...) calls this first, before anything is settled. True: nothing to stop (not
        supervised, no process, its CLI over, or already stopping) or the stop is COMMITTED now (fenced): the route
        goes on as for an ordinary session, its own stop then a no-op. False: the registry was BUSY: NOTHING is settled
        or published; the stop request is kept (`_sup_stop`), with what the route would settle: `reason`, the turn's
        failure, made by the exit's settlement if the turn is still unsettled then; `end`, a session end, made once
        the kept stop commits (`_kill_if_due`) or at the exit's settlement."""
        if not self._supervised(s) or s.child is None or s.child.over or s.stopping_since is not None:
            return True
        if self._sup_stop(s, now):
            return True
        if reason is not None:
            self._sup_keep_reason(s, reason)
        if end is not None:
            s.sup_end_wanted = s.sup_end_wanted or end
        return False

    @staticmethod
    def _sup_keep_reason(s: Session, reason: str, retry: bool = False) -> None:
        """(C3-2b-4b-1, review 3, finding 1) Keep the reason a stop's route did not settle with, BOUND to its message:
        the turn in flight or being written, else the starting message at the head of the inbox. The first kept reason
        stands. The settlement applies it to that message only, so a turn that ended natively meanwhile, or a later
        message, is never failed with it. (Supervisor review fixes, R6; area B S2) Its KIND is kept with it: `retry`
        only for a broken pipe (a refused launch's CLI never started, which is why it broke: the turn is put back and
        retried, L5); a route's decision (a cancel, a timeout, a withdrawn turn, a shutdown) fails its message once,
        a refused launch included."""
        if s.sup_stop_reason is None:
            m = s.in_flight or s.writing or (s.inbox[0] if s.inbox else None)
            s.sup_stop_reason, s.sup_stop_for = reason[:300], (m.id if m is not None else None)
            s.sup_stop_retry = retry

    def _sup_deliver(self, s: Session, now: float) -> None:
        """(C3-2b-4b-1, S1 and S3) ONE attempt to deliver the command still owed (`sup_cmd`) through the capability,
        which never waits. QUEUED: delivered (it proves only that it was enqueued); a queued KILL ends the node's part,
        the shim repeating KILL from then on (`killed`). PENDING (the command lock held, or the pipe full): nothing
        advances; asked again by `_kill_if_due`, on the loop's pass and on the deadline watchdog's (`kill_due`).
        CLOSED: nothing more can be sent, and nothing is proved: the proof phase observes the shim off the lock on its
        next pass, and the proof deadline (L4) runs from now if no terminal status was observed yet, so a shim that
        runs on with a closed command channel ends visibly, HELD, at that bound."""
        word = s.sup_cmd
        if word is None or s.sup_commands is None:
            return
        answer = s.sup_commands.term() if word == "TERM" else s.sup_commands.kill()
        if answer == shimchild.PENDING:
            return
        s.sup_cmd = None
        if word == "KILL":
            s.killed = True
        if answer == shimchild.CLOSED:
            s.sup_over_since = now if s.sup_over_since is None else s.sup_over_since   # (L4 runs from here)
            # (Switch follow-ups, F6) what is SAID only, the handling the same: the expected order, as captured at this
            # very command (the node closed the channel itself, or its supervisor had already been seen to end with
            # its marker published, as at a clean node stop: `alive` reaped it after the TERM it obeyed, and `kill`
            # then owed KILL) at INFO; a channel found closed otherwise (an abnormal end included), WARNING
            let_go = getattr(s.sup_commands, "let_go", None)
            if let_go is not None and let_go():
                log.info("session %s: its supervisor's command channel is closed: its supervisor had already ended, "
                         "or the node let it go; its stop is left to its proof", s.session_id)
            else:
                log.warning("session %s: its supervisor's command channel is closed: its stop is left to its proof",
                            s.session_id)

    def _stop_from(self, s: Session, now: float, steering: bool) -> None:
        """A single-session path's stop (R8-01): dated at its SIGTERM when `steering` (this call drained a live
        attempt, or is the cut); otherwise main's own call, `_stop(s, now)`, unchanged in shape."""
        if steering:
            self._stop(s, now, at_signal=True)
        else:
            self._stop(s, now)

    def _end(self, s: Session, detail: str, now: float, out: list[HostEvent], at_signal: bool = False) -> None:
        self._withdraw(s, "ended")      # (C3-2b-3, B.3: a pending supervised start never attaches to an ended session)
        if not self._sup_fence_first(s, now, end=detail):
            return      # (C3-2b-4b-1, review 2, finding 1: BUSY: nothing decided or published; the end is kept)

        def decide():
            s.ended, s.error, s.waiting = True, detail[:300], False
            self._fail(s, f"session ended: {detail}"[:300], out)
        def stop():
            # main's stop of a session's end, by identity
            undelivered = tuple(m.id for m in s.inbox)
            s.inbox.clear()
            try:
                self._stop_from(s, now, at_signal)
            finally:
                # (Review round 3, ruling M) the decided `ended` is transferred whatever the stop did (it may raise)
                ended = HostEvent(s.session_id, "ended", detail=s.error, undelivered=undelivered)
                if s.held is not None and s.held.fenced_at is not None:
                    s.held.after.append(ended)      # N's held end comes first, once the bounded stop is over (part D)
                else:
                    out.append(ended)
        if self._steering(s):
            # (ruling T; R1) a close, a fatal frame or a host error of a steering session: claimed under the cutoff
            # lock, then main's stop, then the claim's lines; after the latch, nothing (the bulk stop owns it)
            self._claim(s, decide, stop)
        else:
            decide()
            stop()

    # ------------------------------------------------------------ starting and writing

    def _argv(self, s: Session) -> list[str]:
        codex = s.bind is not None and os.path.basename(s.template[0]) == "codex"
        argv = s.provider.argv(bound_template(s.template, s.bind, codex_config_of(self._env(s)) if codex else None),
                               session_id=s.session_id, resume=s.resume, model=s.model)
        return render_argv(argv, prompt="", project=s.cwd, thread_id=s.thread_id)

    def _env(self, s: Session) -> dict[str, str]:
        """The process's environment: a dispatched run's (dispatch.child_env), and the session's binding when it has
        one (hosted_spawn: the session id and its key, which the board's MCP server inherits and passes on)."""
        env = child_env(s.agent, self.config, runtime=s.runtime)
        if s.bind is not None:
            env |= {BIND_ENV[0]: s.session_id, BIND_ENV[1]: s.bind}
        return env

    def cancel(self, session_id: str, message_id: str, detail: str) -> list[HostEvent]:
        """The session that started this turn cancelled it (hosted_spawn.cancel): a turn in flight, or one being
        written, fails with `detail` and the process is stopped (the next message starts one that resumes the
        conversation; a turn half written is never completed); one still in the inbox is dropped, never written.
        Anything else (the turn is over, or another one) is left alone."""
        s, out = self._session(session_id), self._outbox
        now = self.clock()
        drained = False
        if (s.in_flight is not None and s.in_flight.id == message_id) or (
                s.writing is not None and s.writing.id == message_id):
            # Only a cancel of the live turn stops the process: what it wrote is read first, so a native end already
            # in the pipe settles N as N's own (S2-06). A cancel of a message behind it reads nothing (R2-04).
            drained = self.live_attempt(s)
            now = self._drain_before_stop(s, now, out)
        # A restart's message that is cancelled no longer asks for the interrupt: one not written yet never is, and the
        # turn keeps its own outcome either way. (The message itself is the caller's, not here.)
        if s.restart_by == message_id:
            if not s.restart_written and s.restart_mark is not None:
                self._unwritten(s)
            self._forget_restart(s)
            return self._take_outbox()
        if (s.in_flight is not None and s.in_flight.id == message_id) or (
                s.writing is not None and s.writing.id == message_id):
            if self._supervised(s) and (drained or self._steering(s)):
                # (C3-2b-6, Q1) a cancel of a steering turn (a live attempt, or a held N): the supervised steering stop,
                # the cancel's failure of N its decision (a held N to the finalizer); busy, nothing settled, both kept,
                # and the hub lists the cancel again
                self._sup_steering_stop(s, now, self.SUP_FAIL, detail, out)
                return self._take_outbox()
            if self._reserves(s, CAUSE_CANCEL):
                # (Enabling PR, ruling S1.4) A cancel of held N after its native end (main would already have settled
                # N: it has no cancel-and-signal there): the reserved stop. Busy: nothing committed and N stays
                # unsettled; the intent is kept by the hub, which lists the cancel again on each listing until the
                # node reports N, and that listing retries without waiting. Further steering is fenced meanwhile by
                # the one slot the held end keeps (any other steer is "not the held attempt"). Once committed, N is
                # published when the group is verified gone (or at the bounded deadline from the SIGTERM).
                self._reserved_stop(s, now, lambda: self._fail(s, detail, out))
                return self._take_outbox()
            if self._steering(s):
                # (ruling T; R1) a steering session: the claim under the cutoff lock, then main's stop, then the
                # claim's lines; after the latch, nothing
                self._claim(s, lambda: (s.outbuf.clear() if s.writing is not None else None,
                                        self._fail(s, detail, out)), lambda: self._stop_from(s, now, drained))
                return self._take_outbox()
            if not self._sup_fence_first(s, now, reason=detail):
                return self._take_outbox()      # (review 2, finding 1: BUSY: nothing settled; the stop kept)
            if s.writing is not None:
                s.outbuf = bytearray()
            self._fail(s, detail, out)
            self._stop_from(s, now, drained)
            return self._take_outbox()
        for box in (s.inbox,):
            for m in list(box):
                if m.id == message_id:
                    if s.attempt is not None and s.attempt.turn == message_id:
                        self._withdraw(s, "cancelled")      # (C3-2b-3, B.3: the start was for this turn)
                    box.remove(m)
                    out.append(HostEvent(s.session_id, "turn_ended", m.id, ok=False, delivered=False, detail=detail))
        return self._take_outbox()

    def _restart_pass(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """Write the interrupt asked for (`interrupt_for`; the module text): while its turn is the one in flight here,
        once the provider can. A turn no longer in flight, or a CLI that cannot, interrupts nothing: the request goes,
        and the turn ends by itself."""
        if s.restart_by is None or s.restart_sent:
            return
        if s.writing is not None and s.writing.id == s.restart_into:
            return      # its turn is still being written
        if s.in_flight is None or s.in_flight.id != s.restart_into:
            log.info("session %s: message %s is not in flight here: nothing to interrupt for message %s",
                     s.session_id, s.restart_into, s.restart_by)
            self._forget_restart(s)
            return
        write = getattr(s.provider, "interrupt_turn", None) if "restart" in providers.modes(s.provider) else None
        if write is None:
            if s.begun:     # what this process can do is known once it began the turn (Claude: its `init`)
                log.info("session %s: its agent CLI cannot interrupt a turn in-band: message %s runs after it",
                         s.session_id, s.restart_by)
                self._forget_restart(s)
            return
        if s.child is None or s.stopping_since is not None:
            return
        takes = getattr(s.provider, "takes_interrupt", None)
        if takes is not None and not takes():
            return      # not yet, as the provider says (Claude: before this turn's `init`; providers.takes_interrupt)
        data = write()
        if data is None:
            return      # the provider cannot take it yet (Codex before it named the turn)
        start = len(s.outbuf)
        for b in data:
            s.outbuf += b
        s.restart_sent, s.restart_mark = True, (start, len(s.outbuf) - start)

    def _steer_gate(self, s: Session, slot: SteerSlot, now: float, fence: bool = True) -> bool:
        """Every gate of a write of the steer's bytes, asked at the write itself (review round 1, S2-02): exactly
        while N's attempt may run in this process (part D's authority): not revoked, refused or fenced, N's outcome
        open, N the turn in flight and not ended, the process live and not stopping, its binding the session's, the
        CLI able to steer, `may_start`, the parent's turn gate, the node's authority now, and a frame taken in part
        still within STEER_PARTIAL_SECONDS of its first byte. That limit is asked LAST, on the clock read after
        every callback above (R2-03): a callback that takes time cannot carry the write past it. `fence`: False asks
        whether only the fence stands in the way. Under the attempt's lock (re-entrant: the write boundary holds it
        across this check and its write, R3-01), the contact read on a clock taken under that lock."""
        with hostlog.BOUNDARY, slot.lock:
            return self._steer_gate_locked(s, slot, fence)

    def _steer_gate_locked(self, s: Session, slot: SteerSlot, fence: bool) -> bool:
        """(The attempt's lock held.) Every rule; the two clocks LAST, on one reading taken after every callback has
        returned (R2-03, R3-01): the contact (whose expiry latches the break) and the 5 s of a frame taken in part."""
        if not (slot.revoked is None and slot.refused is None
                and (not fence or (not slot.fenced and (self.steer_capable is None or self.steer_capable(s))))
                and slot.outcome is None and not slot.stopping and not self.steer_stopped
                and s.in_flight is not None and s.in_flight.id == slot.into and s.child is not None
                and s.stopping_since is None and not s.ended and not s.unbound
                and "steer" in providers.modes(s.provider)
                and (self.may_start is None or self.may_start())
                and (self.turn_gate is None or self.turn_gate(s))
                and (self.steer_authority is not None and self.steer_authority(s))):
            return False
        now = self.clock()
        return slot.contact_ok(now) and (slot.partial_since is None or now - slot.partial_since < STEER_PARTIAL_SECONDS)

    def _steer_writable(self, s: Session, slot: SteerSlot, now: float) -> bool:
        """The steer's first byte may be queued NOW: an offer held authority for it, and every gate holds."""
        return slot.authorized and self._steer_gate(s, slot, now)

    def _steer_hold(self, s: Session, slot: SteerSlot, now: float, out: list[HostEvent]) -> bool:
        """At a write boundary, with the steer's frame queued: True when its bytes may go now. Otherwise, a frame
        taken in part is cut (S2-02); one not a byte of which went is taken out of the buffer, and, unless the
        fence of a listing that does not name `steer` is all that stands in the way (S2-05: kept, to be queued
        again once an authoritative listing still lists S), revoked for good before that (S2-04)."""
        if self._steer_gate(s, slot, now):
            return True
        self._steer_hold_failed(s, slot, now, out)
        return False

    def _steer_hold_failed(self, s: Session, slot: SteerSlot, now: float, out: list[HostEvent]) -> None:
        """A gate failed with the frame queued: cut it if taken in part; keep it out of the buffer if only the fence
        stands in the way; else revoke it for good and take it out. Once the node is stopping (R5-02): nothing at all,
        no cut, no drain, no read, no signal; the frame stays as it is (a partial frame stays partial) and the stop of
        every turn decides N by what was already read."""
        if self._steer_stopped(slot):
            return
        if slot.sent > 0:
            self._steer_cut(s, now, out)
        elif slot.fenced and self._steer_gate(s, slot, now, fence=False):
            self._steer_unqueue(s, slot, keep=True)
        else:
            with hostlog.BOUNDARY, slot.lock:
                slot.revoked = slot.revoked or "gate"
            self._steer_unqueue(s, slot)

    def _steer_write(self, s: Session, now: float, out: list[HostEvent]):
        """Review round 3, structure 1: THE write boundary for a buffer that holds steer bytes. The buffer is prepared
        first; then, holding the attempt's lock, the clock is read fresh, every rule is evaluated
        (`_steer_gate_locked`: the contact clock and its latch, the fence, every gate, N, the 5 s) and the
        non-blocking pipe write is made; then the lock is released. An acknowledgement that latches a break takes the
        same lock (SteerSlot.ack), so a break is either seen by this check or comes after the write returned (R3-01).
        The bytes the pipe took or the OSError; None when a rule failed (the frame then held, cut or revoked)."""
        slot = s.steer
        data = bytes(s.outbuf)
        hook = self.steer_write_hook
        if hook is not None:
            hook("before", s)
        with hostlog.BOUNDARY, slot.lock:
            ok = self._steer_gate_locked(s, slot, True)
            n = None
            if ok:
                try:
                    n = s.child.write(data)
                except OSError as e:
                    n = e
                if not isinstance(n, OSError):
                    self._steer_count(s, slot, n)
        if hook is not None:
            hook("after", s)
        if not ok:
            self._steer_hold_failed(s, slot, now, out)
        return n

    def _steer_count(self, s: Session, slot: SteerSlot, n: int) -> None:
        """(The attempt's lock held.) What a write of `n` bytes did to the frame: written whole, or taken in part."""
        self._steer_count_bytes(s, slot, n)
        facts = getattr(s.provider, "steer_facts", None)
        if facts is not None and slot.sent > 0:
            facts(sent=slot.sent)       # (Claude: no order fallback for N in THIS attempt once a byte went)

    def _steer_count_bytes(self, s: Session, slot: SteerSlot, n: int) -> None:
        start, length = slot.mark
        start -= n
        if start + length <= 0:
            slot.mark, slot.sent = None, length     # the whole frame is in the pipe
            written = getattr(s.provider, "steer_written", None)
            if written is not None:
                written()           # only an answer read from now on is evidence (S2-01)
        else:
            slot.mark = (start, length)
            if start < 0:       # some of it is in the pipe: completed within STEER_PARTIAL_SECONDS, or cut
                slot.sent = -start
                if slot.partial_since is None:
                    slot.partial_since = self.clock()

    def _steer_pass(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """Write the steer while it may be written (`_steer_writable`), once; complete a frame taken in part, or cut
        it; take back a frame not one byte of which went, once its authority is lost."""
        slot = s.steer
        if slot is None or s.child is None or s.stopping_since is not None:
            return
        owns = getattr(s.provider, "owns", None)
        if slot.outcome is None and owns is not None and owns():
            slot.proved = True
        if self._steer_stopped(slot):
            return      # (R5-02) the node is stopping: the frame stays as it is; nothing is cut, dropped or read
        if slot.mark is not None:
            if slot.outcome is None or slot.sent > 0:
                self._steer_hold(s, slot, now, out)
            return
        if (slot.authorized and slot.sent == 0 and slot.outcome is None and slot.revoked is None
                and not self._steer_gate(s, slot, now, fence=False)):
            # Once authorized, a gate other than the fence that is seen closed is latched, as for a frame in the
            # buffer (S2-04, R2-02), whether a frame was made yet or not (R4-01): never written from then on.
            with hostlog.BOUNDARY, slot.lock:
                slot.revoked = slot.revoked or "gate"      # (the node's authority may have said "contact" just now)
            if slot.frame is not None:
                self._steer_drop_frame(s, slot)
            return
        if slot.sent > 0 or slot.outcome is not None or not self._steer_writable(s, slot, now):
            return
        named = getattr(s.provider, "steer_named", None)
        data = ([slot.frame] if slot.frame is not None else named(slot.text, slot.uuid) if named is not None
                else s.provider.steer(slot.text))
        if not data:
            return      # the provider cannot yet (Codex: N's turn is not proved its own)
        start = len(s.outbuf)
        for b in data:
            s.outbuf += b
        slot.mark, slot.length = (start, len(s.outbuf) - start), len(s.outbuf) - start
        slot.frame = bytes(s.outbuf[start:])

    def _steer_unqueue(self, s: Session, slot: SteerSlot, keep: bool = False) -> None:
        """A queued steer frame not one byte of which reached the process is taken out of the buffer. Its request is
        retired (it is never written), unless `keep` (a fence: the very same frame may go later, S2-05)."""
        start, length = slot.mark
        del s.outbuf[start:start + length]
        slot.mark = None
        if s.restart_mark is not None and s.restart_mark[0] > start:
            s.restart_mark = (s.restart_mark[0] - length, s.restart_mark[1])
        if keep:
            return
        self._steer_drop_frame(s, slot)

    def _steer_drop_frame(self, s: Session, slot: SteerSlot) -> None:
        """The steer's frame, never written, is given up: its request is retired (never answered, never sent)."""
        slot.frame = None
        retire = getattr(s.provider, "steer_retire", None)
        if retire is not None:
            retire()

    def _steer_cut(self, s: Session, now: float, out: list[HostEvent], drain: bool = True) -> None:
        """The cut (part D): a steer frame taken in part cannot be completed. Writing stops, what the process wrote
        is read (N's own end may be there), N is reported honestly (its native result if it had one, else failed with
        STEER_CUT) and the process is stopped. `drain` False (the watchdog's call): a supervised session's cut reads
        nothing first; an ordinary session's path ignores it (unchanged)."""
        slot = s.steer
        if slot is None or slot.process is not s.child:
            # (R9-02) Not this process's attempt (its own went when it was let go of): nothing to cut here.
            if slot is not None:
                s.steer = None
            return
        hook = self.steer_cut_hook
        if hook is not None:
            hook(s)
        if self._supervised(s):
            # (C3-2b-6, Q1 and Q2) the supervised steering stop: what the process wrote is read first (N's own end may
            # be there; never after the latch), then the stop by command and the cut's decision, once; busy, the stop
            # and the decision are kept (stdin cut off meanwhile)
            if self.steer_stopped:
                return
            if drain:       # (finding 1: never on the watchdog's thread)
                now = self._drain_before_stop(s, now, out)
            if self._sup_steering_stop(s, now, self.SUP_CUT, STEER_CUT, out):
                if self._defer_save:
                    self._save_due = True
                else:
                    self._save_state()
            return
        if self._reserves(s, CAUSE_STEER_BYTES):
            # (Enabling PR, rulings S1 and S2) A Claude attempt's frame taken in part (steering on): the reserved stop.
            # Nothing is cleared, logged or decided before it owns the checkout; what the process wrote is read first
            # (N's own end may be there); busy, the frame stays as it is and the next pass cuts again.
            if self.steer_stopped:
                return
            now = self._drain_before_stop(s, now, out)

            def commit() -> None:
                s.outbuf.clear()
                log.warning("session %s: a steer to its process could not be written whole: the process is stopped",
                            s.session_id)
                if s.in_flight is not None and s.in_flight.id == slot.into:
                    self._fail(s, STEER_CUT, out)
                s.steer = None
            if self._reserved_stop(s, now, commit):
                if self._defer_save:
                    self._save_due = True
                else:
                    self._save_state()
            return
        with hostlog.BOUNDARY, self._steer_stop_lock:
            # (R6-01) The cut takes ownership under the stop latch's lock: it cannot begin once the node began to stop
            # (the stop of every turn decides N then, nothing else is done here), and the latch is never set in the
            # middle of this check and the cut's first act. Its drain stops reading at the latch.
            if self.steer_stopped:
                return
            s.outbuf.clear()
        log.warning("session %s: a steer to its process could not be written whole: the process is stopped",
                    s.session_id)       # (R7-04: outside the latch's lock)
        now = self._drain_before_stop(s, now, out)    # across reads while they make progress (R2-05); never raises

        def stop():
            s.steer = None
            self._stop(s, now, at_signal=True)      # (R8-01) the cut's own stop, with or without a drain
        if s.in_flight is not None and slot is not None and s.in_flight.id == slot.into and self._steering(s):
            # (ruling T; R1) claimed, then the cut's stop, then the claim's lines (unreachable with Claude steering
            # on, which takes the reserved branch above; kept for a steering session the predicate does not reserve)
            if not self._claim(s, lambda: self._fail(s, STEER_CUT, out), stop):
                return      # (ruling T) the latch came during the drain: the bulk stop owns it now
        else:
            if s.in_flight is not None and slot is not None and s.in_flight.id == slot.into:
                self._fail(s, STEER_CUT, out)       # (a Codex attempt: main's step 2, R6-01, unchanged)
            stop()
        if self._defer_save:
            self._save_due = True       # (ruling T) the watchdog's boundary persists nothing: the loop's next tick does
        else:
            self._save_state()

    def _steer_end(self, s: Session, msg_id: str, native: bool, evidence: str | None = None) -> dict | None:
        """N (`msg_id`) ended, natively (the provider's own end of it) or not (the host gave it up): the outcome of the
        steer into it, decided now, once (part F's table; for Claude, from the typed evidence of N's end, `evidence`,
        as the one adjudicator's rules say: `_steer_adjudicate`)."""
        slot = s.steer
        if slot is None or slot.into != msg_id or slot.outcome is not None:
            return None
        with hostlog.BOUNDARY, self._steer_stop_lock:
            # (R7-01) S's evidence eligibility is the ONE global latch, read under its lock, so the decision is
            # linearized with `steer_stopping` setting it: evidence processed once it is set never counts for S,
            # whether or not this slot was marked yet (rule 2). N's own end is handled as on main either way.
            if slot.stopping or self.steer_stopped:
                native = False
            if slot.mark is not None and slot.sent == 0:
                self._steer_unqueue(s, slot)
                outcome = {"outcome": "not_delivered", "why": "not_written"}
            elif slot.sent == 0:
                outcome = {"outcome": "not_delivered", "why": "not_written" if slot.proved else "not_owned"}
            elif slot.mark is not None:
                outcome = {"outcome": "unconfirmed", "why": "partial"}
            elif not native:
                outcome = {"outcome": "unconfirmed", "why": "turn_cut"}     # N ended with the process, or given up
            elif getattr(s.provider, "steer_named", None) is not None:
                # Claude (review round 1, ruling A): N's own result with exactly [N, S] is `in_turn`; the S-only
                # result inside N's own bracket is N's, S `unconfirmed`; any other native end of N with S written
                # whole holds N's end (S is queued in the CLI): `_hold`.
                if evidence == "n_with_s":
                    outcome = {"outcome": "in_turn", "why": "answered"}
                elif evidence == "s_only":
                    outcome = {"outcome": "unconfirmed", "why": "s_only"}
                elif evidence == "n_unproved":
                    # (ruling L) N's own result with N's identity intact, in a shape that proves nothing about S
                    outcome = {"outcome": "unconfirmed", "why": "unproved"}
                else:
                    return HOLD
            else:
                said = getattr(s.provider, "steer_result", lambda: None)()
                outcome = ({"outcome": "in_turn", "why": "answered"} if said == "ok" else
                           {"outcome": "not_delivered", "why": "refused"} if said == "refused" else
                           {"outcome": "unconfirmed", "why": "no_answer" if said is None else "other_answer"})
            slot.outcome = outcome
            done = getattr(s.provider, "steer_done", None)
            if done is not None:
                done()      # (Claude: the attempt is retired before any further frame is read; ruling H: atomically)
        if slot.mark is None or s.child is None:
            s.steer = None      # decided, and nothing of it is left to write
        log.info("session %s: the steer into message %s: %s (%s)", s.session_id, msg_id, outcome["outcome"],
                 outcome["why"])
        return dict(outcome)

    def _hold(self, s: Session, end: HostEvent, now: float, out: list[HostEvent]) -> None:
        """N's native end came and a steer written whole into N is not settled by it: N's end is held (module text).
        N stays in flight (nothing else is written; the node reports nothing of N), on the bound of a turn timeout
        from now, and the checkpoint (`held`: N's native end, as it came) goes to the node once. In an incarnation
        already unverified, or after a deviation in this attempt, nothing can prove S quiet: the finalizer, at once
        (`_hold_pass`)."""
        slot = s.steer
        s.held = _Held(end, now, lost=bool(slot is not None and slot.lost) or not getattr(s.provider, "verified", True))
        s.busy_since = now
        facts = getattr(s.provider, "steer_facts", None)
        if facts is not None:
            facts(phase="held")
        out.append(HostEvent(s.session_id, "held", end.message_id, ok=end.ok, denials=end.denials,
                             meta=dict(end.meta), detail=end.detail, text=end.text, answered=end.answered))
        log.info("session %s: the end of message %s is held while the steer into it is unresolved", s.session_id,
                 end.message_id)

    def _steer_adjudicate(self, s: Session, ev: Event, now: float, out: list[HostEvent]) -> bool:
        """THE one adjudicator of the evidence for a Claude steer S after N's native end, and of a deviation before it
        (review round 1, ruling A; N's end itself is `_steer_end`'s, called from here's caller under the same latch).
        Inside the stop latch's lock: evidence read once the node began to stop never counts (rule 2), so the stop of
        every turn decides S by what was adjudicated before. It decides, records and publishes; the adapter only
        classified. True: the event was S's own (no message's), and nothing more of it is handled."""
        slot, held = s.steer, s.held
        own = ev.turn == "steer"
        if ev.steer is None or slot is None or slot.outcome is not None:
            return own
        retired = None
        with hostlog.BOUNDARY, self._steer_stop_lock:
            # (Review round 2, ruling H) Only the decision and the adapter's retirement are inside the cutoff lock;
            # the log line, the event and the state saved come after it.
            if slot.stopping or self.steer_stopped:
                return own      # after the latch: no evidence counts for S
            if ev.steer == "lost":
                slot.lost = True
                if held is not None:
                    held.lost = True
                return own
            if held is None or held.fenced_at is not None:
                return own      # N's end (n_with_s, n_without_s, s_only) is decided at N's end (`_steer_end`)
            if ev.steer == "s_open" and not held.s_turn:
                # S's own turn: a fresh clock (part D), from the moment its `init` was read (a drain's read is later
                # than the pass's `now`)
                held.s_turn, s.busy_since = True, self.clock()
                facts = getattr(s.provider, "steer_facts", None)
                if facts is not None:
                    facts(phase="s_turn")
                return True
            if ev.steer == "s_end" and held.s_turn:
                retired = self._retire_hold(s, {"outcome": "next_turn", "why": "own_turn", "result": {
                    "ok": bool(ev.ok), "detail": ev.detail[:300], "denials": list(ev.denials), "meta": dict(ev.meta),
                    "text": ev.text, "answered": bool(ev.answered)}})
                own = True
            elif ev.steer == "s_consumed" and not held.s_turn:
                retired = self._retire_hold(s, {"outcome": "unconfirmed", "why": "consumed"})
        if retired is not None:
            self._emit_hold(s, out, *retired)
        return own

    def _publish_hold(self, s: Session, out: list[HostEvent], steer: dict) -> None:
        """N's end, once: its native end unaltered plus S's outcome (`steer`), then what waited behind it. The
        attempt is retired in the adapter FIRST, before any further frame is read (ruling A)."""
        self._emit_hold(s, out, *self._retire_hold(s, steer))

    def _retire_hold(self, s: Session, steer: dict) -> tuple:
        """The decision's state, atomically (under the cutoff lock where the adjudicator calls it, ruling H): the
        adapter's attempt retired, the hold taken, the slot's outcome set, N no longer in flight. No log, no I/O."""
        done = getattr(s.provider, "steer_done", None)
        if done is not None:
            done()
        held, s.held = s.held, None
        slot = s.steer
        if slot is not None and slot.into == held.end.message_id:
            with hostlog.BOUNDARY, slot.lock:
                slot.outcome = {"outcome": steer["outcome"], "why": steer["why"]}
            if slot.mark is None or s.child is None:
                s.steer = None
        if s.in_flight is not None and s.in_flight.id == held.end.message_id:
            s.in_flight, s.busy_since = None, None
        return held, steer

    def _emit_hold(self, s: Session, out: list[HostEvent], held: "_Held", steer: dict) -> None:
        """The decided hold made public: the log line, N's end and what waited behind it into the host's outbox
        (ruling I), and the state saved, outside the cutoff lock (ruling H); during a stop of every turn the save
        waits until every session has its SIGTERM (`stop_turns`, `stop_all`)."""
        out.append(dataclasses.replace(held.end, steer=dict(steer)))
        out.extend(held.after)      # (ruling M: the events first; a raising log handler or save loses nothing)
        try:
            log.info("session %s: the steer into message %s: %s (%s)", s.session_id, held.end.message_id,
                     steer["outcome"], steer["why"])
            if self._claimer == threading.get_ident():
                self._save_due = True       # (ruling T: nothing persisted under the cutoff lock; the loop saves)
            elif not self._defer_save:
                self._save_state()
        except Exception:
            log.exception("session %s: could not record the sessions' state after a held end", s.session_id)

    def _finalize_hold(self, s: Session, why: str, out: list[HostEvent]) -> None:
        """The finalizer (part D) on any end the host makes of a held N: S as what was adjudicated decides it
        (`next_turn` failed if S's own turn was proved, else `unconfirmed`). Published at once when the process is
        gone, at a stop of every turn, at shutdown, at an unexpected error's end (rule 5), or once the node began to
        stop; otherwise after the caller's stop, when the group is gone or 2 x kill_grace has passed (`_hold_fence`,
        checked first in every tick, before any read: ruling B)."""
        held = s.held
        if held.decided is None:
            if held.s_turn:
                held.decided = {"outcome": "next_turn", "why": "own_turn_cut",
                                "result": {"ok": False, "detail": STEER_S_CUT.format(why=why)[:300], "denials": [],
                                           "meta": {}, "text": "", "answered": False}}
            else:
                held.decided = {"outcome": "unconfirmed", "why": "turn_cut"}
        if s.child is None or self._at_once or self.steer_stopped:
            self._publish_hold(s, out, held.decided)
            return
        if held.fenced_at is None:
            held.fenced_at = self.clock()

    def _hold_fence(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """A held end the finalizer decided: published once the process is gone or the bound of the stop has
        passed (2 x kill_grace from it); a member that lingers longer stays under main's stopping-group barrier.
        Called first for every session in every tick, before any read (ruling B), and after each reap."""
        held = s.held
        if held is None or held.fenced_at is None:
            return
        if s.child is None or now - held.fenced_at >= 2 * self.kill_grace:
            self._publish_hold(s, out, held.decided)

    def _hold_pass(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """After the pass's reads, for a held end: the finalizer at once when the adjudicated evidence says nothing
        can prove S quiet (`lost`), or when the attempt's own contact clock ran out or the node's write authority is
        gone (the cut, as for any live attempt: ruling A). The watchdog's boundary makes the same cut
        (`steer_deadlines`, ruling G)."""
        self._hold_cut(s, now, out)

    def _hold_cut(self, s: Session, now: float, out: list[HostEvent], drain: bool = True) -> None:
        """THE cut of a held end (review round 2, ruling G; callers: `_hold_pass` in the loop's pass, and
        `steer_deadlines`, the deadline watchdog's boundary). After the global stop latch it initiates nothing: the
        latch is checked under its lock, which is held across the decision and the SIGTERM, so a stop of every turn
        (Shutdown simplified) publishes the held end from the evidence already processed."""
        held, slot = s.held, s.steer
        if held is None or held.fenced_at is not None or s.child is None or s.stopping_since is not None:
            return
        if self.steer_stopped or (slot is not None and slot.stopping):
            return
        with hostlog.BOUNDARY, self._steer_stop_lock:
            # (Review round 4, ruling T) the latch check that matters is this one, under the cutoff lock, with the
            # expiry's own state change: a latch that came after the check above changes nothing here
            if self.steer_stopped or (slot is not None and slot.stopping):
                return
            why = None
            if held.lost:
                why = "the process could not show that the steer was settled"
            elif slot is not None and (slot.contact_ran_out(now) or (
                    self.steer_authority is not None and not self.steer_authority(s))):
                why = "the steer's contact with the hub ran out"
        if why is None:
            return
        # (C3-2b-6) a supervised session's held end is cut as any: `_cutoff_stop`'s supervised branch stops it by command
        if drain:       # (ruling W: never on the watchdog's thread; S is then decided from what was read so far)
            now = self._drain_before_stop(s, now, out)
        if s.held is held:
            self._cutoff_stop(s, why, now, out, live=True, cause=CAUSE_HOLD_CUT)     # (S1: never waits)

    def _steering(self, s: Session) -> bool:
        """The session holds a Claude steer whose outcome is open, or a held end: from the latch on the bulk stop
        owns it (ruling T). A Codex attempt keeps step 2's rule (R6-01: a close whose drain met the latch decides N by
        what was read before it), pinned by tests/test_codex_steering.py, which this round leaves unchanged."""
        return s.held is not None or (s.steer is not None and s.steer.outcome is None and s.steer.holds)

    def _claim(self, s: Session, decide: Callable[[], None], stop: Callable[[], None]) -> bool:
        """(Review round 4, ruling T; enabling PR, review round 1, R1, A1 and A2) THE claim of a single-session stop
        of a steering session on one of main's routes, and the order of that whole stop, in this one place:
        (a) under the cutoff lock: the latch checked and the decision made (`decide`: N failed, S decided, the fence
            stamped), memory only; after the latch it claims nothing, decides nothing and stops nothing (False): the
            bulk stop owns the session;
        (b) the cutoff lock let go (the runner lock, when the caller holds it, stays held), the route's OWN main stop,
            passed in by the caller and run by identity (`_stop_from`, or what that route runs on main, with main's
            registry wait) whatever `decide` raised.
        Its lines, and the route's own stop's (the survivor reap's "left members of its group" warning before its
        SIGTERM included), are deferred records like every host-side line (hostlog): written by the caller's drain,
        after the signal and once no host lock is held. The exception that propagates is the first: `decide`'s if it
        raised, else the stop's. A steering-only stop never comes here: `_reserved_stop`."""
        first: BaseException | None = None
        with hostlog.BOUNDARY, self._steer_stop_lock:
            if self.steer_stopped or (s.steer is not None and s.steer.stopping):
                return False
            self._claimer = threading.get_ident()
            try:
                decide()
            except BaseException as e:      # (A1: the claim is made; its stop still runs)
                first = e
            finally:
                self._claimer = None
        try:
            stop()
        except BaseException:
            if first is None:
                raise
        if first is not None:
            raise first
        return True

    def _reserves(self, s: Session, cause: str) -> bool:
        """(Enabling PR, ruling S1; review round 10, rulings G1 and H2) THE one predicate of the stop's path, from the
        stop's CAUSE and the session's recorded steering state; callers pass the cause, none chooses the path. True
        (the reserved stop, `_reserved_stop`: never waits on the registry) only for a stop main e6b421f would NOT
        perform in that state, with Claude steering switched on for this node and the session's adapter a Claude one
        it was copied onto (`steering_on`: no Codex adapter has it):
        - CAUSE_HOLD_CUT, CAUSE_TIMEOUT, CAUSE_CANCEL with a held end (`s.held`): N's native end came and is held
          (main would already have settled N: no cut, no timeout, no cancel-and-signal of it there);
        - CAUSE_STEER_BYTES for a Claude attempt (`slot.holds`, recorded at the offer): the steer frame's own write
          failed or was cut in part.
        False for every other cause and state (an explicit close, a fatal error, a host error, a reap with survivors,
        parking, a cancel or timeout before N's native end, a broken pipe while writing an ordinary reply): main's
        path, unchanged, with main's registry wait. With the switch off it is false for every session; for a Codex
        session it is false with the switch on too."""
        if not (self.claude_steer() and getattr(s.provider, "steering_on", False) is True):
            return False
        if self._supervised(s):
            return False        # (C3-2b-3b: the reserved stop is C1's numeric kind; a supervised stop is C3-2b-4's)
        if s.group_key is None:
            # (Review round 1, A3) a live process without its cached registry key: an invariant violation, never
            # reached in production (`_spawn` caches it with every process); main's path (claimed, owned, main's
            # registry call), never a filesystem lookup on the reserved path
            return False
        if cause in (CAUSE_HOLD_CUT, CAUSE_TIMEOUT, CAUSE_CANCEL):
            return s.held is not None
        if cause == CAUSE_STEER_BYTES:
            return s.steer is not None and s.steer.holds
        return False

    def _cutoff_stop(self, s: Session, why: str, now: float, out: list[HostEvent], live: bool, cause: str) -> bool:
        """THE single-session stop that fails N and stops its process (review round 3, ruling N; callers: `_hold_cut`,
        the turn timeout `_hold_to_timeout` (both its branches), and a broken pipe while writing an ordinary reply).
        The path is `_reserves`'s, from `cause`: true, the reserved stop; false, main e6b421f's path: the turn is failed
        and stopped (`_fail`, `_stop_from`, main's registry wait in `_stop`), for a steering session claimed first
        under the cutoff lock as on every other of main's routes (ruling T: after the latch the bulk stop owns it; the
        decision's log lines deferred), for any other session exactly main's two calls. False return: it did nothing
        (the registry was busy, or the claim was lost to the latch)."""
        if self._supervised(s):
            # (C3-2b-6, Q2) before `_reserves` and any numeric preparation: the supervised steering stop, N's failure
            # its decision (a held N to the finalizer); busy, both kept
            return self._sup_steering_stop(s, now, self.SUP_FAIL, why, out)
        if self._reserves(s, cause):
            return self._reserved_stop(s, now, lambda: self._fail(s, why, out))
        if self._steering(s):
            return self._claim(s, lambda: self._fail(s, why, out), lambda: self._stop_from(s, now, live))
        self._fail(s, why, out)
        self._stop_from(s, now, live)
        return True

    def _reserved_stop(self, s: Session, now: float, commit: Callable[[], None]) -> bool:
        """(Enabling PR, rulings S2 and S3; rounds 8 to 10; review round 1, R2, R3 and A3) THE stop of a steering-only
        cause (`_reserves`). Before the cutoff lock: the group's probe (a token made if the live child has none). No
        filesystem call anywhere on this path: the checkout's registry key is the one `_spawn` cached with the process
        (`group_key`). Then, under the cutoff lock, in this order:
        (a) the claim confirmed available (the latch); nothing is changed by preparing: the buffer, the slot, the hold
            and the adapter are as they were;
        (b) the checkout reserved in the registry WITHOUT waiting (`try_stopping`); a live group the registry does not
            know gets the normal STOPPING entry under the checkout's key, bound to this child (its token attached
            to the session, so the verified reap's `gone` removes exactly that entry); a verified exit needs none;
        (c) BUSY: False; no stop is committed and the buffer, the slot, the hold and the adapter are as they were;
            the next pass, tick or listing retries. (BUSY does not mean nothing happened: a drain the caller made
            before this may already have processed native evidence, and a token made for a child without one has
            advanced the counter);
        (d) escalation armed FIRST, main's `_stop` body (the kill clock and the SIGTERM, dated at the signal: R8-01; a
            raising SIGTERM keeps main's clock, D1), THEN `commit`: the decision, the adapter's callbacks, the
            buffer, publication and any diagnostic (its log lines are deferred records, hostlog: written by the
            caller's drain once no host lock is held; no log handler runs here). Whatever `commit` raises, the kill
            scan escalates the group to SIGKILL after the grace.
        Lock order: this cutoff lock, then the registry's non-blocking attempt: nothing that holds the registry waits
        for this lock, so no deadlock. Nothing is undone: there is no rollback of a reservation."""
        child = s.child
        if child is None:
            return False
        self._never_c1(s, "its reserved stop")    # (C3-2b-3: before its probe; C3-2b-3b: `_reserves` never picks it)
        token, fresh = s.group_token, s.group_token is None
        if fresh:
            token = ("session", s.session_id, next(self._group_seq))
        try:
            alive = child.poll() is None or self.group_alive(child.pid)
        except Exception:
            alive = True        # (a probe that fails is taken as "still going", as at shutdown)
        barrier = (s.group_key, s.cwd) if alive else None
        with hostlog.BOUNDARY, self._steer_stop_lock:
            if self.steer_stopped or (s.steer is not None and s.steer.stopping):
                return False
            got = self.groups.try_stopping(token, barrier, resolved=s.group_dir)     # (cached: no filesystem call)
            if got == self.groups.BUSY:
                return False
            if fresh and got == self.groups.RESERVED:
                s.group_token = token
            try:
                self._stop(s, now, at_signal=True, reserved=True)
            finally:
                self._claimer = threading.get_ident()
                try:
                    commit()
                finally:
                    self._claimer = None
        return True

    def _spawn(self, s: Session, now: float, out: list[HostEvent]) -> None:
        try:
            # Account folders at every process start, not only at `open`: the folder as it is now, and the directory
            # the process starts in (agent_accounts.py). A start refused here ends the session with the reason.
            argv = self._argv(s)
            # Account folders at every process start, on the very argv the provider will execute (its writable roots
            # included) and the directory it starts in, with the folder as it is now (agent_accounts.py).
            blocked = self.config.launch_blocker(s.agent, s.runtime, s.cwd, argv=argv)
            if blocked:
                raise LookupError(blocked)
            self.sessions_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.sessions_dir.mkdir(exist_ok=True, mode=0o700)
            try:
                s.stderr_from = os.path.getsize(self.sessions_dir / f"{s.session_id}.stderr.log")
            except OSError:
                s.stderr_from = 0
            if self.supervision is not None and self.supervision.selects(s):
                if self.supervision.refusal is not None:
                    # (C3-2b-5, K2) the node's supervised launches are refused machine-wide (said once at its start):
                    # this start is refused with that reason, as a launch blocker is; NEVER started unsupervised
                    raise LookupError(f"supervised starts are refused on this node: {self.supervision.refusal}")
                # (C3-2b-3, B.1) the start is RESERVED here, under the runner lock; the loop thread launches it once
                # it has let the lock go (`run_attempt`), and attaches it under the lock again
                self._reserve(s, argv)
                return
            token = ("session", s.session_id, next(self._group_seq))
            k = node_groups.key(s.cwd)      # (A3: once, here; the very key the entry is made under)
            real = node_groups.resolve_dir(s.cwd)   # (Sol's review of 1d25b8e: once, here, as the key is)
            started, child = self.groups.start(s.cwd, token, lambda: self.spawner(
                argv, cwd=s.cwd, env=self._env(s), log_path=self.sessions_dir / f"{s.session_id}.stderr.log"), k=k,
                resolved=real)
            if not started:
                # A process group of this node is being stopped in that directory (a session's, or a dispatched
                # run's): nothing starts beside it. The message waits in the inbox.
                return
            s.group_token, s.group_key, s.group_dir = token, k, real
        except Exception as e:
            log.warning("could not start session %s: %s", s.session_id, hostlog.facts(e))
            self._end(s, f"could not start: {type(e).__name__}: {e}", now, out)
            return
        try:
            proc_start = self.start_of(child.pid)
        except Exception:
            proc_start = None
        self._started(s, child, proc_start, now, s.bind)

    def _started(self, s: Session, child: Any, proc_start: Any, now: float, proc_bind: str | None) -> None:
        """Main's bookkeeping of a process that has just started (`_spawn`'s own tail; C3-2b-3: also an attached
        supervised one, `_attach`, whose start time is the shim's, from its journal record: no process probe).
        `proc_bind`: the binding the process was started with (main: the session's now; a supervised one: the
        attempt's, from its reserve, review round 3 S1, so a binding changed since makes it `unbound`)."""
        s.child, s.ready, s.stopping_since, s.killed = child, False, None, False
        s.proc_bind = proc_bind
        s.proc_start = proc_start
        s.outbuf = bytearray(b"".join(s.provider.on_open()))
        s.busy_since = now if s.provider.waits_for_ready or s.checking else None     # a handshake has its own limit
        try:
            fd = os.open(self.transcript_path(s.session_id),
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.fchmod(fd, 0o600)
            s.transcript_fd = fd
        except OSError as e:
            log.warning("session %s: no transcript (%s)", s.session_id, hostlog.facts(e))
        self._save_state()
        log.info("started session %s for %s (pid %s)", s.session_id, s.agent, getattr(child, "pid", None))

    # ------------------------------------------------------------ (C3-2b-3) the supervised start, in two phases

    def _supervised(self, s: Session) -> bool:
        """(C3-2b-3, A) THE predicate, at every site: from the attached handle's kind (`Session.supervised`)."""
        return s.supervised

    def _unfinished(self, s: Session, route: str) -> None:
        """(C3-2b-3) Fail closed: a route a supervised session would need that C3-2b-4 builds (its stop by command,
        the reads of its child) is refused LOUDLY, before anything is changed, and never falls through to a numeric
        signal or a numeric probe. (C3-2b-3b) Its reads are built now: what still refuses is a STOP of a supervised
        process whose CLI is still running (no exit, no proof result applied to its view); once its CLI is over there
        is nothing to stop, and its release comes by proof alone. (C3-2b-4b-1) Its stops are built now, by command:
        what still calls this is a route no supervised session reaches (the reserved stop's or the shutdown's `_stop`:
        (C3-2b-6) every steering route branches to the supervised steering stop first, and the shutdown handles
        supervised sessions before it), and each refuses ANY supervised session; the "only while its CLI runs" clause
        was removed as dead (an over CLI never reaches these routes), so none of them can ever pass a supervised session
        on to its numeric preparation."""
        if self._supervised(s):
            # (Supervisor review fixes, R8: the text no longer says supervised stops are unbuilt; these routes stay
            # refused by design. C3-2b-6: steering's stops are built, by command; only the numeric kinds refuse)
            raise SupervisedRouteUnfinished(f"session {s.session_id}: {route} is never taken for a supervised process "
                                            f"(the reserved and the shutdown's numeric stops refuse it)")

    def _over(self, s: Session) -> bool:
        """(C3-2b-3b, C) A supervised process whose CLI is over (its exit, or a proof result, applied to its view): it
        takes no further step (nothing read, written, timed or stopped) until its release result is applied. The
        launch stays attached meanwhile, so nothing respawns for the session."""
        return s.child is not None and self._supervised(s) and s.child.over

    def _served_error(self, s: Session, e: Exception, now: float, out: list[HostEvent], refused: list) -> None:
        """(C3-2b-3b) `_host_error` for one session of the pass; a supervised one's refusal there (its end would need a
        stop of a running CLI) is kept with the pass's refusals, so no other session is skipped."""
        try:
            self._host_error(s, e, now, out)
        except SupervisedRouteUnfinished as r:
            refused.append(str(r))

    def _never_c1(self, s: Session, route: str) -> None:
        """(C3-2b-3b) A route of C1's pid-based kind (its proof, `group_alive`, `may_signal`, the numeric veto) is never
        taken for a supervised process, whatever its state: refused loudly."""
        if self._supervised(s):
            raise SupervisedRouteUnfinished(f"session {s.session_id}: {route} is never taken for a supervised process")

    def _reserve(self, s: Session, argv: list[str]) -> None:
        """(C3-2b-3, B.1; under the runner lock, from `_spawn`) ONE start attempt for this session, its incarnation
        (`gen`) and the turn at the head of its inbox, with everything the launch needs computed now: nothing of the
        session is read off the lock. While it is pending, `_write` neither starts another process for the session
        nor writes to it; a later message waits in the inbox behind it, as behind a process that is starting."""
        stderr_log = str(self.sessions_dir / f"{s.session_id}.stderr.log")
        a = _Attempt(next(self._attempt_seq), s.session_id, s.gen, s.inbox[0].id if s.inbox else None, list(argv),
                     dict(self._env(s)), s.cwd, str(self.sessions_dir / f"{s.session_id}.shim.log"), stderr_log,
                     bind=s.bind, gate=self.may_start)
        s.attempt = a
        self._attempts.append(a)
        log.info("session %s: a supervised start is reserved (attempt %s)", s.session_id, a.seq)

    def _withdraw(self, s: Session, why: str) -> None:
        """(C3-2b-3, B.3; under the runner lock) Close, cancel, shutdown and the watchdog withdraw a pending start,
        also before any handle exists: from the GO boundary on it is never attached or accepted."""
        if s.attempt is not None:
            s.attempt.withdraw(why)

    def withdraw_starts(self, why: str) -> None:
        """(C3-2b-3, B.1 and B.3; under the runner lock) Every pending supervised start withdrawn: the shutdown
        (`SessionRunner.signal`, `stop_all`) and the deadline watchdog's self-stop (`SessionRunner.enforce_deadlines`:
        past that deadline nothing starts). A withdrawn start leaves its message in the inbox."""
        for a in self._attempts:
            a.withdraw(why)

    def reserved_attempts(self) -> list[_Attempt]:
        """(C3-2b-3, B.2; under the runner lock, by the loop thread) The reserved starts, now LAUNCHING: the loop thread
        launches each one once it has let the lock go (`run_attempt`)."""
        todo = [a for a in self._attempts if a.state == _Attempt.RESERVED]
        for a in todo:
            a.state = _Attempt.LAUNCHING
        return todo

    def run_attempt(self, a: _Attempt) -> None:
        """(C3-2b-3, B.2) OFF the runner lock, on the loop thread: `shimlaunch.launch` for one attempt (the journal's
        syncs and GO, bounded by the supervision's `go_timeout`). It reads and writes nothing of the session: only the
        attempt (its result) and what the launch itself touches (the registry under its own lock, the journal, the
        owners). Withdrawn before it begins: nothing is launched. Withdrawn before GO: `proceed` answers False at the
        GO boundary and nothing is started (WITHDRAWN). A launch that raises is still owned (parked in `Owners`).
        (C3-2b-4b-2, review 3, finding 1) First, the shutdown watch's workers are started here, on the loop thread,
        before any supervised launch exists: the shutdown's thread never starts one."""
        sup = self.supervision
        try:
            self.readers.workers.start()
            self.releasers.pool.start()
        except Exception:
            log.exception("the shutdown watch's workers could not all be started; the next start tries again")
        self._start_final_reads()       # (final reads off the lock: a supervised settlement's reader, started here too)
        try:
            if a.withdrawn() is not None:
                return
            a.launch = shimlaunch.launch(
                groups=self.groups, journal=sup.journal, owners=sup.owners, marker_dir=sup.marker_dir, cwd=a.cwd,
                argv=a.argv, env=a.env, kill_grace=self.kill_grace, log=a.log, stderr_log=a.stderr_log, piped=True,
                python=sup.python, go_timeout=sup.go_timeout, test_gate=sup.test_gate, pause=sup.pause,
                proceed=a.proceed, session=a.session_id)    # (C3-3: the owning session, kept in the record)
        except Exception as e:
            a.error = e
        finally:
            a.state = _Attempt.DONE

    def attach_attempts(self, stopping: bool = False) -> list:
        """(C3-2b-3, B.4; under the runner lock) Every DONE attempt leaves the host here. RE-CHECKED first: the session
        is still there, of the same incarnation, this is still its attempt, it was not withdrawn (or the node is not
        stopping: `stopping`), it has no process and has not ended. Then, and only then, a STARTED launch is STORED
        on the session and accepted (`_attach`). A STARTED launch that fails the re-check (withdrawn while GO was in
        flight, or after it) is never attached or accepted: it is returned, for the caller to give up OFF the lock
        (`give_up`). Nothing started (not admitted, refused after its commit, withdrawn before GO): the message waits
        in the inbox, as behind a start the registry refused. A failed start (GO failed, or the launch raised) ends the
        session as main ends one whose spawn failed. Launches that end here are owned by `Owners` (parked), whatever
        the session does."""
        give_up: list = []
        now = self.clock()
        for a in [x for x in self._attempts if x.state == _Attempt.DONE]:
            la = a.launch
            started = la is not None and la.outcome == shimlaunch.STARTED
            s = None
            try:
                self._attempts.remove(a)
                s = self.sessions.get(a.session_id)
                mine = s is not None and s.gen == a.gen and s.attempt is a
                if mine:
                    s.attempt = None
                valid = (mine and not stopping and a.withdrawn() is None and s.child is None and not s.ended
                         and (self.may_start is None or self.may_start()))    # (S2: nothing past the self-stop gate)
                if started and valid:
                    self._attach(s, la, now, a.bind)    # (kept or not: decided in the `finally`, from the registry)
                elif not started and valid and (
                        a.error is not None or (la is not None and la.outcome == shimlaunch.GO_FAILED)):
                    e = a.error if a.error is not None else la.error
                    log.warning("could not start session %s: %s", s.session_id, hostlog.facts(e))
                    self._end(s, f"could not start: {type(e).__name__}: {e}", now, self._outbox)
            finally:
                # (Review rounds 1 and 2, R3 and R5) Cleanup eligibility is PUBLISHED for THIS attempt here, in the
                # step that dropped it, whatever its handling raised: a started launch that is not stored on its
                # session as an accepted, LIVE one (withdrawn, refused at acceptance, or its attachment raised) is
                # un-stored if need be and made ABANDONED, parked, fenced STOPPING (memory only: the launch's own lock
                # and the registry's, briefly). So no started, un-attached launch is ever off `_attempts` and not
                # ABANDONED. An accepted one is never abandoned. If the off-lock close (`give_up`) never runs or
                # raises, the sweep finds the launch, completes the close (`sweep`) and releases it on its proof.
                if started and not (s is not None and s.launch is la
                                    and self.groups.state(la.token) == node_groups.Groups.LIVE):
                    if s is not None and s.launch is la:
                        s.launch = s.child = s.group_token = s.group_key = s.group_dir = None
                    shimlaunch.abandon(self.groups, la)
                    give_up.append(la)
        return give_up

    def _attach(self, s: Session, la: Any, now: float, bind: str | None) -> bool:
        """(C3-2b-3, B.4) STORE the launch on the session where every stop and shutdown path finds it, THEN `accept()`.
        True (LIVE), or `accept()` raised and the launch `is_live`: started, main's bookkeeping (`_started`), its start
        time the shim's from its journal record. A refused `accept()` (its entry fenced meanwhile), or one that raised
        before the LIVE commit: stopping; un-stored, and given up by the caller (`give_up`: STOPPING, the writer
        closed, parked until the release on its proof). False then. (C3-2b-3b, A) The session's `child` is the narrow
        view (`SupervisedView`) over the handle's stdio pipes; the full handle stays on `s.launch`."""
        assert isinstance(la.handle, ShimChild)
        view = SupervisedView(la.handle.piped_io)
        s.sup_start_failed, s.sup_over_since = False, None      # (C3-2b-4a, L1 and L4: per launch, as `sup_seen`)
        s.sup_expired = None                                    # (and review round 1, R1)
        s.sup_commands, s.sup_cmd = la.handle.commands, None    # (C3-2b-4b-1, S1: its stop, by command only)
        s.sup_stop_reason, s.sup_stop_wanted, s.sup_end_wanted = None, False, None
        s.sup_stop_for, s.sup_cleanup = None, False                 # (C3-2b-4c, Q1: per launch)
        s.launch, s.child, s.group_token, s.group_key, s.group_dir = la, view, la.token, la.key, None
        s.sup_seen, s.sup_read, s.sup_settled = None, False, False
        try:
            ok = la.accept(self.groups)
        except Exception:
            log.exception("session %s: accepting its supervised start raised", s.session_id)
            ok = la.is_live(self.groups)
        if not ok:
            s.launch = s.child = s.group_token = s.group_key = s.group_dir = None
            log.warning("session %s: its supervised start was refused at acceptance: it is stopped", s.session_id)
            return False
        self._started(s, view, getattr(la.record, "shim_start", None), now, bind)    # (S1: the reserve's binding)
        return True

    def give_up(self, launches: list) -> None:
        """(C3-2b-3, B.3 and B.4) OFF the runner lock: each STARTED launch that will never be kept, already published
        ABANDONED, parked and fenced STOPPING under the lock (`attach_attempts`, review round 1 R3), has its writer
        closed (`shimlaunch.let_go`: the shim stops its CLI on EOF and proves the group gone); the sweep releases it on
        that proof. A close that raises here is completed by the next `sweep`."""
        for la in launches:
            try:
                shimlaunch.let_go(la)
            except Exception:
                log.exception("a supervised start that was given up could not be let go yet; the sweep completes it")

    def sweep(self) -> dict:
        """(C3-2b-3) OFF the runner lock, on the loop thread: first every parked ABANDONED launch has its writer closed
        (`shimlaunch.let_go`, idempotent: review round 1, R3, a give-up whose close never ran or raised is completed
        here), then each one's release (`shimlaunch.release_if_abandoned`): every ABANDONED launch released on its
        proof, nothing else. (C3-2b-4c, Q2) Each release is HANDED to a release worker (one job per launch; its journal
        removal and directory sync, and any lstat, off this thread); a completed one's handle is closed here, or by
        `apply_removed`, whichever collects it first. Returns the launch ids handed to a worker by this sweep."""
        if self.supervision is None:
            return {}
        sup = self.supervision
        self.releasers.collect()
        self._close_parked()
        parked = sup.owners.parked()
        for la in parked:
            if la.lifecycle == shimlaunch.Launch.ABANDONED:
                shimlaunch.let_go(la)
        swept: dict = {}
        self.readers.retain({(None, None, la.launch_id) for la in parked}, sweep=True)
        for la in parked:
            try:
                # (C3-2b-4a, review round 1, R2) no marker read on this thread: the release is given the evidence (a
                # refusal's status, or a proof reader's completed result); a read still outstanding: asked next pass
                waiting, evidence = self._sweep_evidence(la)
                if waiting:
                    continue
                self.releasers.submit(la.launch_id, lambda la=la, ev=evidence: shimlaunch.release_if_abandoned(
                    self.groups, sup.journal, sup.owners, la, evidence=ev))
                self._swept[la.launch_id] = la      # (review F2: after the submission, so never settled before it)
                swept[la.launch_id] = "submitted"
            except Exception:
                log.exception("an abandoned supervised start could not be released yet; the next sweep retries")
        return swept

    def _close_parked(self) -> list:
        """(C3-2b-4c, Q2; the loop's thread, or the watch's under the runner lock) Of the parked launches handed to a
        release worker, each whose job is over: its handle's pipes closed now if its launch was released (C3-2b-3b,
        review round 4: its shim is over, that is its proof; never left to the garbage collector), else forgotten (a
        later sweep hands it over again). (Sol's review, F2) Found from the launches' own state, not from a list of
        completions: a collection whose list was dropped (the watch's step that missed the runner lock) loses
        nothing. A job is over once collected (no longer outstanding: one job per launch, whoever submitted it).
        Returns the launches closed."""
        closed = []
        for launch_id, la in list(self._swept.items()):
            if launch_id in self.releasers.outstanding or self._swept.pop(launch_id, None) is None:
                continue        # (its job still running; or another thread settled it)
            if la.lifecycle == shimlaunch.Launch.RELEASED and la.handle is not None:
                try:
                    la.handle.close()
                except Exception:
                    log.exception("a released supervised start's pipes could not be closed")
                closed.append(la)
        return closed

    def _sweep_evidence(self, la: Any, wait: bool = True) -> tuple[bool, Any]:
        """(C3-2b-4a, review round 1, R2; the loop thread, nothing that blocks) (waiting, evidence) for the sweep's
        release of `la`: waiting True while its proof reader's result has not come (no release is asked this pass).
        A launch not ABANDONED now, one with no handle, a shim still running (the release answers KEPT before any
        proof), or an UNKNOWN status (no proof can come): NO_EVIDENCE, never a marker read; a refusal: its status."""
        h = la.handle
        if la.lifecycle != shimlaunch.Launch.ABANDONED or h is None or h.shim_poll() is None:
            return False, shimlaunch.NO_EVIDENCE
        if h.refused():
            return False, shimlaunch.REFUSED_EVIDENCE
        snap = h.proof_snapshot()
        if snap is None:
            return False, shimlaunch.NO_EVIDENCE
        read = self.readers.take((None, None, la.launch_id), snap, wait=wait)
        return read is None, read

    @staticmethod
    def released_launches(results: list[tuple]) -> list:
        """(C3-2b-4a, L6(a)) The launches of these proof results whose release answered RELEASED or ALREADY_RELEASED,
        whatever applying them did: their handles are closed by the caller, off the lock."""
        return [la for _sid, _gen, la, _obs, rel in results
                if rel in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED) and la.handle is not None]

    # ------------------------------------------------------------ (C3-2b-3b) the proof phase and the three facts

    def proof_targets(self) -> list[tuple]:
        """(C3-2b-3b, B.1; under the runner lock) What the proof phase observes: every attached supervised launch,
        keyed by (session id, session incarnation, launch), with whether its release is AUTHORIZED: only by COMPLETED
        bookkeeping (`sup_settled`) of an "exit" or a "refused" (`sup_seen`; never "lost"), applied by an earlier apply
        step, of an earlier pass or of this one. (Review round 1, decision 1) And the facts already APPLIED to its view
        (the CLI's exit, the shim's status, the proof result), so the second sub-phase can tell a fact it is the first
        to see. Memory only. (C3-2b-4a, review round 1, R1) A launch whose deadline expired AFTER its release was
        authorized stays a target (its genuine proof may still release it, once); one expired unsettled is held for
        good. (R2; the loop thread) The proof readers' kept results of launches no longer targets are dropped."""
        targets = self._targets()
        self.readers.collect()      # (every completed read frees its reader, wanted or not)
        self.readers.retain({(sid, gen, la.launch_id) for sid, gen, la, *_ in targets}, sweep=False)
        return targets

    def _targets(self) -> list[tuple]:
        """(C3-2b-4b-2, review 3, finding 2) `proof_targets`' list alone: memory only, no reader bookkeeping. The node
        shutdown's snapshot (`sup_shutdown_watch`) takes this, so the watch never waits on the readers' lock."""
        targets = [(s.session_id, s.gen, s.launch, s.sup_settled and s.sup_seen in ("exit", "refused"),
                    (s.child.leader_code, s.child.shim_status, s.child.proof))
                   for s in self.sessions.values()
                   if s.launch is not None and self._supervised(s) and not self.held_for_good(s)]
        return targets

    def held_for_good(self, s: Session) -> bool:
        """(C3-2b-3b, review round 3, N6) A supervised launch whose LOST (or UNKNOWN) observation is applied and whose
        bookkeeping is complete: its checkout HELD for a person, its proof never waited for (none can come: the shim's
        end is observed and its events drained, and an exit with no release pair, or an unobserved status, never
        proves). Nothing here can change it: it is no longer a proof target (no marker read on every pass), and it does
        not keep the node on its short cadence. HELD stays: it is lifted only by a release, which is never authorized
        for it, and this only stops looking."""
        return self._supervised(s) and s.sup_seen == "lost" and s.sup_settled

    def observe_targets(self, targets: list[tuple]) -> list[tuple]:
        """(C3-2b-3b, review round 1, R2) The proof phase's FIRST sub-phase, OFF the runner lock: every target observed
        WITHOUT anything that can block (`observe_quickly`: a non-blocking `waitpid`, a non-blocking pipe read; no
        marker, no journal), so that every terminal observation (an exit, an unknown status, a refusal) is applied and
        FENCED under the lock before any marker read or release, for this launch or any other, can stall the loop."""
        results = []
        for sid, gen, la, *_ in targets:
            try:
                results.append((sid, gen, la, observe_quickly(la), None))
            except Exception:
                log.exception("session %s: its supervised process could not be observed; the next pass retries", sid)
        return results

    def prove(self, targets: list[tuple], watch: bool = False) -> list[tuple]:
        """(C3-2b-3b, B.2; review round 1, R2 and decision 1) The proof phase's SECOND sub-phase, OFF the runner lock,
        once every terminal observation of the first is applied and fenced. The runner calls it for ONE target at a
        time and applies that target's result under the lock before it proves the next (`_launch_phase`). For each:
        - FIRST the non-blocking observation (`observe_quickly`). If the shim still runs (there is no proof to read
          while it runs), or this observation sees any fact not yet applied to the view (`known`: the CLI's exit, the
          shim's end, a refusal or an unknown status first seen now), it is returned AS IT IS: no marker read, no
          release, nothing that can block, before it is applied and fenced;
        - only otherwise (the shim's end already applied, and so fenced, and its event pipe drained to EOF, with no
          writer left: nothing new can arrive) its proof and, for an AUTHORIZED one whose observation still supports it
          (not lost or unknown: R3), its release (`shimlaunch.release`: on proof, the journal record removed, then the
          registry entry lifted). (C3-2b-4a, review round 1, R2) The proof is NEVER read here: a refusal is its
          observed status alone (`shimlaunch.REFUSED_EVIDENCE`); an exit's marker is read by a proof reader
          (`ProofReaders`, from the handle's immutable snapshot), whose COMPLETED result is collected without waiting,
          or, while it is still outstanding, the target is returned with no proof and no release, and asked again on
          a later pass. A result is taken by its own handle only (`ShimChild.take_proof`: its marker, secret, boot and
          observed status), and the release is given that result as its evidence, so it reads no marker either.
        (C3-2b-4b-2, H3; C3-2b-4c, Q2) No release is made here, on the loop or at shutdown: a supported release is
        HANDED to a release worker (`_submit_release`: the journal record's removal and its directory sync off this
        thread), its result applied by the receiver on a later pass (`apply_removed`). `watch` (the node's shutdown):
        its reader requests only TRY the readers' bookkeeping lock (review 2, finding 2: `ProofReaders.take`, `wait`).
        Reads and writes nothing of a session."""
        results = []
        for sid, gen, la, authorized, known in targets:
            try:
                obs, rel = observe_quickly(la), None
                if obs.shim_status is not None and not self._new(obs, known):
                    evidence = None
                    if obs.proof == "refused":
                        evidence = shimlaunch.REFUSED_EVIDENCE
                    elif obs.proof is None:
                        evidence = self._proof_read(sid, gen, la, wait=not watch)
                        if evidence is not None:
                            took = la.handle.take_proof(evidence)
                            obs = dataclasses.replace(obs, leader_code=la.handle.leader_code,
                                                      proof="empty" if took else "lost")
                    if authorized and evidence is not None and obs.proof in ("empty", "refused"):
                        # (R3: never on a result that no longer supports it; and the release itself takes a reader's
                        # result only through `take_proof`, so a lost or foreign one proves nothing there either)
                        # (C3-2b-4b-1, P2: a journal removal that raises is no proof to `Groups.release`, which then
                        # answers KEPT with the token HELD; the observation, its proof included, is applied as usual)
                        self._submit_release(la, evidence, wait=not watch)      # (C3-2b-4c, Q2: on a worker)
            except Exception:
                log.exception("session %s: its supervised process could not be observed; the next pass retries", sid)
                continue
            results.append((sid, gen, la, obs, rel))
        return results

    def _submit_release(self, la: Any, evidence: Any, wait: bool = True) -> None:
        """(C3-2b-4c, Q2) An attached launch's supported release, handed to a release worker (`ReleaseWorkers`, one job
        per launch): `shimlaunch.remove_record` there (the proof taken, the record removed and its directory synced, the
        entry left fenced). Never waits on I/O; its result is applied by `apply_removed`, or at shutdown by `stop_all`.
        `wait` False (the shutdown's watch): the slot's lock only tried (review F3)."""
        sup = self.supervision
        self.releasers.submit(la.launch_id, lambda: shimlaunch.remove_record(self.groups, sup.journal, sup.owners, la,
                                                                           evidence=evidence), wait=wait)

    def apply_removed(self) -> list:
        """(C3-2b-4c, Q2; under the runner lock, the loop's) Completed release jobs are collected (their slots freed),
        and each attached supervised launch whose record a worker removed (`removed`; or one it found nothing durable
        for: RELEASED) is LIFTED (`shimlaunch.lift`: its fenced entry removed) and DETACHED (`_released`) in this one
        critical section: one admission transition, so no start is admitted on its checkout before the session lets the
        launch go. Never waits: a launch lock a worker holds, or a busy registry, leaves it for the next pass. A session
        held for good (LOST, or its proof deadline expired) is detached the same way and stays ended: nothing reopens.
        Returns the launches let go (attached ones, and parked ones a sweep job released), whose handles the caller
        closes off the lock."""
        sup = self.supervision
        if sup is None:
            return []
        self.releasers.collect()
        self._close_parked()     # (a sweep's jobs: those launches have no session)
        closed = []
        for s in list(self.sessions.values()):
            la = s.launch
            if la is None or not self._supervised(s) or not (la.removed or la.lifecycle == shimlaunch.Launch.RELEASED):
                continue
            try:
                io: list = []
                answer = shimlaunch.lift(self.groups, sup.owners, la, during=lambda s=s: io.append(self._detach(s)))
                if answer in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED):
                    closed.append(la)       # (C3-2b-4a, L6(a): its handle closed whatever applying it does)
                    if io:      # (review, finding 1: detached inside the lift's registry transition; I/O after it)
                        self._released_io(s, *io[0])
            except Exception:
                log.exception("session %s: its release could not be applied yet; the next pass retries", s.session_id)
        return closed

    def _proof_read(self, sid: str | None, gen: int | None, la: Any,
                    wait: bool = True) -> shimchild.ProofRead | None:
        """(C3-2b-4a, review round 1, R2; the loop thread) This launch's proof reader's completed result, else None (a
        read requested, outstanding, or waiting for a free reader). The snapshot is taken from the handle here (a
        status already observed: no I/O) and handed to the reader; nothing else of the handle is."""
        snap = la.handle.proof_snapshot()
        if snap is None:
            return None
        return self.readers.take((sid, gen, la.launch_id), snap, wait=wait)

    @staticmethod
    def _new(obs: Observation, known: tuple) -> bool:
        """Whether a non-blocking observation sees a fact the view did not have when the targets were taken (facts are
        monotonic: a fact once seen is never unseen)."""
        code, status, proof = known
        return ((obs.leader_code is not None and code is None) or (obs.shim_status is not None and status is None)
                or (obs.proof is not None and proof is None))

    def apply_proofs(self, results: list[tuple]) -> list:
        """(C3-2b-3b, B.3; under the runner lock) Each result is applied ONLY to its own session, incarnation and launch
        (the session still there, `gen` the same, `s.launch is la`); a stale one is dropped. (Review round 1, R1) One
        session's application that raises is said and skips no other: its fence, applied at its observation, stays,
        and its unfinished bookkeeping is finished by a later pass. (Review round 2, R5) In TWO steps: FIRST every
        matching observation is applied and FENCED, for ALL the results (`apply_observation`: memory and the registry
        only); ONLY THEN each one's bookkeeping (final reads, which may read a file, and settlement) and an applied
        release (`finish_observation`). So one session's stalled bookkeeping never leaves another's known exit
        unfenced. Returns the launches whose release was applied, for their full handles' pipes to be closed off the
        lock."""
        now, released, matched = self.clock(), [], []
        for sid, gen, la, obs, rel in results:
            s = self.sessions.get(sid)
            if s is None or s.gen != gen or s.launch is not la or not self._supervised(s):
                continue        # (stale: an old incarnation, or a replaced launch)
            if self.held_for_good(s) and rel not in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED):
                continue        # (C3-2b-4a, L4: a late result for a launch held for good, its LOST settled or its
                #                 proof-pending deadline expired unsettled: nothing reopens, nothing is undone; review
                #                 round 1, R1(b): but a release that DID happen, on proof, is applied: detached, still
                #                 ended, nothing resettled, nothing respawned)
            matched.append((sid, s, la, obs, rel))
        for sid, s, la, obs, rel in matched:
            try:
                self.apply_observation(s, obs, rel, now)
            except Exception:
                log.exception("session %s: applying what its supervised process did raised; the next pass applies it "
                              "again", sid)
        for sid, s, la, obs, rel in matched:
            try:
                if self.finish_observation(s, rel, now):
                    released.append(la)
            except Exception:
                log.exception("session %s: applying what its supervised process did raised; its fence stays and the "
                              "next pass finishes its bookkeeping", sid)
        return released

    LOST_DETAIL = ("the supervisor of the session's process was lost (its exit could not be proved): the turn is "
                   "failed, and its checkout is held for a person to check")
    REFUSED_DETAIL = "the agent's process never started"
    # (C3-2b-4a, L3) why a LOST session is ended (the hub's `error`; every message it had not settled fails with it)
    LOST_ENDED = ("the supervisor of the session's process was lost: the session is ended, and its checkout is held "
                  "for a person to check (nothing was released)")

    def apply_observation(self, s: Session, obs: Observation, rel: str | None, now: float,
                          fenced: bool = False) -> bool:
        """(C3-2b-3b, C; review round 1, R1 to R3; under the runner lock, for the matching incarnation only) The three
        facts, in Sol's order: FENCE, SETTLE, THEN RELEASE. The view's cached facts are updated first (monotonically:
        a fact once seen is never unseen). Then two steps, kept apart (review round 2, R5: step 1 here, for every
        result of the batch first; step 2 and the release in `finish_observation`, after them all):
        1. the OWNERSHIP transition, at the observation (`sup_seen`), whatever the turn's state:
           - LOST or UNKNOWN (asked first, also while the CLI's exit is unknown, and also after an exit: R3): HELD at
             once (fenced, proof-only), said once (facts only); no release is authorized from then on;
           - REFUSED (the shim exited before any fork): fenced (STOPPING);
           - the CLI's EXIT known (or the group proved empty; START_UNKNOWN is this path: it may have run): fenced
             (STOPPING) at once: no admission beside an unproved group from this moment;
        2. the BOOKKEEPING, once, and only what is unfinished (`sup_read`, then `sup_settled`; a step that raises
           leaves the rest for a later pass, its fence kept): main's final reads (output that arrived with the exit
           is delivered; what was consumed is never read again), then the turn settled exactly as main does
           (`_went_by_itself`) for an exit, or a turn STILL unsettled failed once with LOST_DETAIL for a loss (a native
           result stands), or, for a refusal, a message being written or written into a stdin no process read put
           back first in the inbox. An exit or a refusal's release is authorized only once this is complete.
        The launch stays attached (no respawn) until its release result is applied: then (`finish_observation`, True)
        main's end of the process (`_released`), and the session stays, to respawn for a later message.
        (C3-2b-4b-2, review finding 1) `fenced`: the caller (the node's shutdown watch) has already made the fence with
        the registry's non-blocking calls; no registry call is made here."""
        if rel in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED):
            return False        # (nothing to fence: the release, on proof, is applied by `finish_observation`)
        v = s.child
        if obs.leader_code is not None:
            v.leader_code = obs.leader_code
        if obs.shim_status is not None:
            if s.sup_over_since is None:
                s.sup_over_since = now      # (C3-2b-4a, L4: the FIRST observation of its terminal status; never reset)
            v.shim_status = obs.shim_status
        if obs.proof is not None:
            v.proof = obs.proof
        v.start_unknown = v.start_unknown or obs.start_unknown
        seen = self._terminal(v)
        if seen is None:
            if v.shim_status is not None and not fenced:
                # (Review round 1, decision 1) the shim's end is seen, its proof not yet read (the marker, read only
                # once this is applied): the anchor is gone, so the checkout is fenced now (STOPPING; never HELD
                # undone), before any proof read; what it was (LOST: HELD; or an exit) is applied when the proof says
                self.groups.stopping(s.group_token)
            return False
        if seen == "lost":
            if s.sup_seen != "lost":
                if not fenced:
                    self.groups.restore_held(s.group_token, [s.group_key], s.cwd)      # (fenced, proof-only, first)
                s.sup_seen = "lost"
                log.warning("session %s: the supervisor of its process was lost: its checkout stays held (nothing is "
                            "released)", s.session_id)
        elif s.sup_seen is None:
            if not fenced:
                self.groups.stopping(s.group_token)     # (FIRST: the fence, at the observation)
            s.sup_seen = seen
        return False

    def finish_observation(self, s: Session, rel: str | None, now: float) -> bool:
        """(Review round 2, R5; under the runner lock, after `apply_observation` of EVERY result of the batch) An
        applied release (True: main's end of the process, `_released`), or else the terminal bookkeeping of an applied
        observation, once and only what is unfinished (`_settle`)."""
        if rel in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED):
            self._released(s)
            return True
        if s.sup_seen is None:
            return False
        # (Final reads off the lock) `_settle` may also return unsettled while its correction waits for its stderr text:
        # what follows requires a settled turn (the LOST end's check; `_sup_cleanup`'s `sup_settled` guard), so nothing
        # after a waiting settlement runs before it
        if not s.sup_settled:
            self._settle(s, now)
        if s.sup_seen == "lost" and s.sup_settled and not s.ended:
            self._end_held(s, self.LOST_ENDED, now)
        # (C3-2b-4c, Q1) the cleanup stop after the settlement: kept as stated defence; `_sup_cleanup`'s `sup_settled`
        # guard (PS1) is what now makes it wait for the settlement, whatever the order
        self._sup_cleanup(s, now)
        return False

    def _sup_cleanup(self, s: Session, now: float) -> None:
        """(Ownership C3-2b-4c, Q1; under the runner lock) A supervised CLI that EXITED BY ITSELF while its supervisor
        still runs (a member of its group lives): main's reap stops such a group. Asked only once its natural exit is
        SETTLED (`sup_settled`: the turn's outcome is the natural one, made by `_went_by_itself` while no stop clock is
        set), and ONCE per launch (`sup_cleanup`). It is the 4b-1 stop by command (`_sup_stop`: TERM, then KILL a full
        grace later by the supervisor's own clock, through `_kill_if_due`; a busy registry keeps it and retries). A stop
        already committed or kept is reused; no reason is kept, so nothing in the inbox is failed by it, and a settled
        turn is not touched. The proof phase does the rest: the shim's end, its proof, the release. No numeric path.
        Called by `finish_observation` only AFTER `_settle` has completed (a settlement that raises never reaches it), so
        the stop clock can never suppress the natural outcome (`_settle` skips `_went_by_itself` once it is set).
        (PS1, third review) `_settle` can now also RETURN unsettled (its final reads left a retained tail, deferred to a
        later pass), so `sup_settled` is checked here, not only implied by the call order: no stop before the turn's
        natural outcome, which the retained tail may hold."""
        if (not self._supervised(s) or s.child is None or s.sup_cleanup or s.sup_seen != "exit"
                or not s.sup_settled or s.child.shim_status is not None):
            return
        s.sup_cleanup = True
        if s.stopping_since is None and not s.sup_stop_wanted:
            self._sup_stop(s, now)

    def _end_held(self, s: Session, detail: str, now: float, out: list | None = None) -> None:
        """(C3-2b-4a, L3; under the runner lock) A supervised session whose launch can never be released here (LOST, or
        its proof never came: L4) is ENDED through main's terminal path (`_end`): the turn it still had is failed, what
        it had queued is reported undelivered with the `ended` event (the hub fails every message it had not settled,
        once, with this reason), and further messages are refused as for any ended session. Its checkout stays HELD:
        the registry entry and the journal record are left as they are (HELD is undone only by a proof), nothing
        respawns (an ended session never starts a process), and the launch stays on the session (`s.launch`, its view
        `s.child`), which is kept while its process is attached (`forget` refuses it): where a later proof or restart
        path (C3-3) finds its handle."""
        self._end(s, detail, now, self._outbox if out is None else out)

    def proof_deadlines(self, into: list | None = None) -> list[HostEvent]:
        """(C3-2b-4a, L4; the node's deadline watchdog, under the runner lock, from memory only) A supervised launch
        whose shim's terminal status was observed (`sup_over_since`) and whose proof result never came (its
        classification raising, or a proof read that never returns on the loop thread: this path is not that thread)
        is bounded: `proof_deadline` after that FIRST observation, it is HELD (`restore_held`: fenced, proof-only), its
        turn still unsettled is failed ONCE with PROOF_EXPIRED (a pending handshake message included; a turn already
        settled is left alone), its bookkeeping is complete, and the session is ended (`_end_held`). Nothing here reads
        a pipe, a marker or a file: nothing still in the CLI's pipe at the expiry is read, whenever it was written. What
        this boundary publishes goes into `into` (the node's `watched_steer`).

        (C3-2b-4b-1, P2) The deadline runs until the release is APPLIED (`_released` detaches the launch and resets
        `sup_over_since`), not until a proof is read: a valid proof whose journal removal keeps failing, or whose sync
        hangs on the loop, is bounded too. (P3(a)) Each session is handled on its own (one that raises is said and skips
        no other), and a supervised session held for good (its LOST settled, or its deadline expired) that is not yet
        ended, because an earlier ending step raised, is ended here with its reason."""
        if self.proof_deadline is None or self.supervision is None:
            return []
        kept, own = self._outbox, _Outbox(self)
        self._outbox, now = own, self.clock()
        self._defer_save = True     # (as the steer deadlines: on the watchdog's path nothing is persisted here)
        try:
            for s in list(self.sessions.values()):
                try:
                    if not self._supervised(s) or s.launch is None:
                        continue
                    since = self._bound_since(s)
                    if s.ended:
                        # (C3-2b-4b-1, review, finding 4) an ENDED session's attached launch is still bounded (a close
                        # whose stop met a closed command channel, say): at its deadline its reservation is promoted
                        # to HELD, and no second end is published
                        if (s.sup_expired is None and since is not None
                                and now - since >= self.proof_deadline):
                            self._expire_proof(s, now, own, stuck=s.sup_over_since is None)
                        continue
                    if s.sup_expired is not None or self.held_for_good(s):
                        # (P3(a)) an ending step that raised before: the session is ended now, with its reason
                        self._end_held(s, s.sup_expired or self.LOST_ENDED, now, own)
                    elif since is not None and now - since >= self.proof_deadline:
                        self._expire_proof(s, now, own, stuck=s.sup_over_since is None)
                except Exception:
                    log.exception("session %s: its proof deadline could not be enforced; the next pass retries",
                                  s.session_id)
        finally:
            self._defer_save = False
            self._outbox = kept
            published = own.current()
            if published:
                self._save_due = True
                (into if into is not None else kept).extend(published)
        return published if into is not None else self._take_outbox()

    def _bound_since(self, s: Session) -> float | None:
        """(C3-2b-4a, L4; C3-2b-6, Sol's review of 1a256be, finding 2) Where a supervised launch's proof deadline
        counts from: the FIRST observation of its shim's terminal status (`sup_over_since`); or, for a stop committed
        by command whose shim has reported none (its command pipe full, so every TERM stays PENDING; or KILL queued and
        the shim wedged, which ends the node's asking), the end of the kill grace after the stop intent. So a stop
        intent always reaches a visible outcome: at `proof_deadline` past that point the session is ended and its
        checkout HELD, its reservation and journal record kept (`_expire_proof`). Memory only."""
        if s.sup_over_since is not None:
            return s.sup_over_since
        if s.stopping_since is not None and s.child is not None and s.child.shim_status is None:
            return s.stopping_since + self.kill_grace
        return None

    PROOF_EXPIRED = ("the supervisor of the session's process ended and its exit could not be proved in time: the "
                     "turn is failed, and its checkout is held for a person to check")
    # (C3-2b-6, Sol's review of 1a256be, finding 2) the stop intent's bound: the supervisor never reported an end
    STOP_EXPIRED = ("the session's process was being stopped and its supervisor never reported that it ended in time: "
                    "the turn is failed, and its checkout is held for a person to check")
    # (Review round 2, R5) the expiry's reason when no reservation was left to hold: the release won the race
    PROOF_EXPIRED_RELEASED = ("the session reached its proof deadline as the end of its process was being proved: the "
                              "session is ended, and its checkout was released")
    # (C3-2b-4c, Sol's review F4) the release job had removed the record (the exit proved), but its release was not yet
    # applied: the checkout is still fenced, and is released when the application lifts it (no reservation to hold)
    PROOF_EXPIRED_APPLYING = ("the session reached its proof deadline after the end of its process was proved and its "
                              "record removed: the session is ended, and its checkout is released as soon as that "
                              "release is applied")
    # (C3-2b-4b-1, P1) its turn had already ended (the release AUTHORIZED, not yet applied) and no proof came: the turn
    # is not failed, and a genuine proof may still release the checkout later
    PROOF_EXPIRED_SETTLED = ("the supervisor of the session's process ended and its exit could not be proved in time: "
                             "the session is ended (its turn had already ended), and its checkout is held until its "
                             "exit is proved")
    # (P2) the exit WAS proved, but the release's journal record could not be removed (its removal failing, or not
    # finished) by the deadline
    PROOF_EXPIRED_UNREMOVED = ("the supervisor of the session's process ended and its exit was proved, but its record "
                               "could not be removed in time: the session is ended, and its checkout is held")

    def _expire_proof(self, s: Session, now: float, out: list[HostEvent], stuck: bool = False) -> None:
        """(C3-2b-4a, L4; review round 1, R1) The expiry PROMOTES the launch's existing reservation to HELD
        (`Groups.hold`, atomically under the registry's lock) and never installs one: with no entry (its group was
        released on proof, its result not applied yet) nothing is held. A release AUTHORIZED before now (an exit whose
        bookkeeping was complete) stays authorized: its genuine proof may still clear the journal and the fence, once,
        and is applied as a release (detached, the session still ended); anything else is LOST from now on (held for
        good: no proof target, a late result dropped).

        (C3-2b-4b-1, P3(b)) The promotion never waits for the registry (`Groups.try_hold`): BUSY changes nothing, and
        the expiry is made on a later pass. (P1, P2) The reason says what became of the checkout and the turn:
        - no reservation left (the release won the race): PROOF_EXPIRED_RELEASED;
        - promoted, the exit proved (the view's proof, or the handle's release pair taken on the loop, which a hung
          journal sync keeps from being applied) but its record not removed: PROOF_EXPIRED_UNREMOVED;
        - promoted, no proof, the release authorized (the turn had ended): PROOF_EXPIRED_SETTLED;
        - promoted, no proof, the turn unsettled (failed here): PROOF_EXPIRED.
        (C3-2b-4c, Q2) A launch whose release job already REMOVED its record (proved; the entry kept fenced only until
        the release is applied) is released in substance: nothing is promoted (as MISSING); the application then lifts
        its entry and detaches it, the session staying ended. (Sol's review, F4) Its reason is PROOF_EXPIRED_APPLYING,
        not PROOF_EXPIRED_RELEASED: the checkout is still fenced until that application, not already released."""
        removed = s.launch is not None and s.launch.removed
        if removed:
            promoted = node_groups.Groups.MISSING
        else:
            promoted = self.groups.try_hold(s.group_token)      # (fenced, proof-only; promote only, never install)
        if promoted == node_groups.Groups.BUSY:
            return                  # (nothing changed: the registry is held, maybe across a spawn; asked again)
        authorized = s.sup_settled and s.sup_seen in ("exit", "refused")
        # (C3-2b-4c, Q2) the handle's taken proof is defence in depth: a proof the loop takes is applied in the same
        # pass (`prove` returns it), so the view's proof is set whenever the handle holds it, unless that apply raised
        proved = s.child.proof in ("empty", "refused") or bool(getattr(s.launch.handle, "proved", False))
        if promoted == node_groups.Groups.MISSING:
            reason = self.PROOF_EXPIRED_RELEASED
        elif proved:
            reason = self.PROOF_EXPIRED_UNREMOVED
        elif authorized:
            reason = self.PROOF_EXPIRED_SETTLED
        else:
            # (C3-2b-6, finding 2) `stuck`: bounded from the stop intent (`_bound_since`): no terminal status came
            reason = self.STOP_EXPIRED if stuck else self.PROOF_EXPIRED
        if removed:
            reason = self.PROOF_EXPIRED_APPLYING        # (review F4: removed durably, its lift not yet applied)
        s.sup_expired = reason
        if not authorized:
            s.sup_seen = "lost"
        if removed:
            log.warning("session %s: ended at its proof deadline; its record is removed and its checkout is released "
                        "when that release is applied", s.session_id)
        elif promoted == node_groups.Groups.MISSING:
            log.warning("session %s: ended at its proof deadline; its checkout was already released on proof",
                        s.session_id)
        else:
            log.warning("session %s: its supervised process's release did not complete in time: its checkout stays "
                        "held", s.session_id)
        if s.ended:
            s.sup_read = s.sup_settled = True   # (review, finding 4: its end answered its turn and queue already)
            return
        if not s.sup_settled:       # (the settlement guard: a turn already settled is never settled again)
            failed = self.STOP_EXPIRED if stuck else self.PROOF_EXPIRED
            if s.in_flight is not None or s.writing is not None:
                s.outbuf.clear()
                self._fail(s, failed, out)
            elif not s.sup_start_failed and s.inbox and ((s.provider.waits_for_ready and not s.ready) or s.checking):
                s.outbuf.clear()
                self._fail_start(s, failed, out)
            s.sup_read = s.sup_settled = True
        self._end_held(s, reason, now, out)

    @staticmethod
    def _terminal(v: SupervisedView) -> str | None:
        """What the view's facts say owns the checkout now: "lost" (a lost or unknown proof, before anything else),
        "refused", "exit" (the CLI's exit, or the group proved empty), or None (still running)."""
        if v.proof in ("lost", "unknown"):
            return "lost"
        if v.proof == "refused":
            return "refused"
        if v.leader_code is not None or v.proof == "empty":
            return "exit"
        return None

    def _settle(self, s: Session, now: float, io: bool = True) -> None:
        """(C3-2b-3b, review round 1, R1) The terminal BOOKKEEPING of `sup_seen`, finishing only what is unfinished:
        the final reads once (`sup_read`), then the turn once (`sup_settled`, set last: an exception before it leaves
        the settlement for a later pass). The caller's guard on `sup_settled` (the settlement guard, kept: limit (v) as
        ruled) is what keeps it from running twice; `_went_by_itself` acting only on a turn still in flight is NOT
        relied on (its handshake branch fails a QUEUED message).
        (C3-2b-4b-2, review finding 1) `io` False: the node's shutdown watch, under a lock taken with the watch's own
        timeout: memory only. No final read (a pipe, the transcript, the startup stderr log) and no state save; the
        turn is settled as an ordinary session's at shutdown, which is failed before anything is read, and `stop_all`
        makes main's final read and its save after the join."""
        out = self._outbox
        if s.sup_seen == "refused":
            for m in (s.in_flight, s.writing):
                if m is not None:
                    s.inbox.appendleft(m)       # (never read by any process: waits, as behind a start not made)
            s.in_flight = s.writing = None
            s.outbuf.clear()
            s.busy_since = None
            if s.sup_stop_reason is not None and not s.sup_stop_retry:
                # (Supervisor review fixes, R6; area B S2) a ROUTE's kept decision (a cancel, a timeout, a withdrawn
                # turn) for one of these messages: it fails once, as never delivered (its CLI never started), and is
                # never put back to run; only a broken pipe's reason is retried (L5)
                kept = next((m for m in s.inbox if m.id == s.sup_stop_for), None)
                if kept is not None:
                    s.inbox.remove(kept)
                    s.writing = kept
                    self._fail(s, s.sup_stop_reason, out)
                s.sup_stop_reason = None
            if s.sup_end_wanted is not None and not s.ended:
                # (C3-2b-4b-1, PR review) a session END kept while its stop met a busy registry, the refusal come
                # first: made now (its CLI never started, so its stop is a no-op), answering every message once; nothing
                # is put back to run (`_end` empties the inbox, so `_refused_start` below finds no message to retry)
                end, s.sup_end_wanted = s.sup_end_wanted, None
                self._end(s, end, now, out)
            self._refused_start(s, now, out)
        else:
            if not s.sup_read and io:
                corrected = self._final_reads(s, now, out)          # (THEN: what arrived with the exit)
                if self._defer_tail(s):
                    # (PS1, third review) its final reads left a retained tail: the settlement waits (fenced since the
                    # exit, attached until its release); the next pass's settlement reads it first, in its own step
                    return
                if not corrected:
                    s.start_mode_due = self._stderr_key(s)
                s.sup_read = True
            if io and s.start_mode_due is not None:
                # (Final reads off the lock) its pipes were read once, above; its start-mode correction waits for its
                # stderr text (read off the lock): a later pass settles it, nothing of it read again
                if s.start_mode_due == self._stderr_key(s) and not self._correct_start_mode(s):
                    return
                s.start_mode_due = None
            if s.sup_end_wanted is not None and not s.ended:
                # (review 2, finding 1) a session end asked while its stop met a busy registry, the exit come first:
                # made now (its CLI is over, so its stop is a no-op), answering its turn and queue once
                end, s.sup_end_wanted = s.sup_end_wanted, None
                self._end(s, end, now, out)
            target = s.in_flight or s.writing or (s.inbox[0] if s.inbox else None)
            if s.sup_stop_reason is not None and target is not None and target.id == s.sup_stop_for:
                # (review 3, finding 1: only the message the reason was kept for; one that ended natively meanwhile is
                # not there, and a later one is not it)
                # (C3-2b-4b-1) its stdin write failed and its stop was committed then: the turn fails now with that
                # route's reason, as the ordinary route fails it (the message that made it start, during its handshake;
                # else the turn), once; a native end read just above stands
                s.outbuf.clear()
                if (s.provider.waits_for_ready and not s.ready) or s.checking:
                    if not s.sup_start_failed and s.inbox:
                        self._fail_start(s, s.sup_stop_reason, out)
                        # (review 2, finding 2) the start's failure is answered: no handshake branch below (a loss's)
                        # takes the next message for it
                        s.sup_start_failed = True
                elif s.in_flight is not None or s.writing is not None:
                    self._fail(s, s.sup_stop_reason, out)
            if s.sup_seen == "lost":
                if s.in_flight is not None or s.writing is not None:
                    s.outbuf.clear()
                    self._fail(s, self.LOST_DETAIL, out)
                elif not s.sup_start_failed and s.inbox and ((s.provider.waits_for_ready and not s.ready) or s.checking):
                    # (Review round 3, R7) lost during its handshake (never ready, nothing in flight or being written):
                    # the message that made it start fails once with the loss, as main's `_went_by_itself` fails it for
                    # a process that goes before it is ready (`_fail_start`); a later message stays in the inbox.
                    # (C3-2b-4a, L1) Not when this launch's start already failed (its message failed then): main's
                    # stop mark makes its reap skip that branch; a supervised `_stop` leaves no mark, this flag does
                    s.outbuf.clear()
                    self._fail_start(s, self.LOST_DETAIL, out)
            else:
                # (C3-2b-4a, L1) a start that already failed takes no handshake branch here either
                handshake = not s.sup_start_failed
                if s.stopping_since is None:
                    self._went_by_itself(s, s.child.leader_code, s.ready or not handshake, s.checking and handshake,
                                         out)
                # (C3-2b-4b-1, S5) else its stop was COMMITTED by a route (`_sup_stop`), which settled the turn with its
                # own reason before the stop: main's reap takes no `_went_by_itself` for a stopped process either
        s.sup_settled = True
        if io:
            self._save_state()

    REFUSED_STARTS = ("the agent's process could not be started: its supervisor refused every start "
                      f"({REFUSED_STARTS_MAX} in all)")

    def _refused_start(self, s: Session, now: float, out: list[HostEvent]) -> None:
        """(C3-2b-4a, L5; under the runner lock, in a refusal's settlement) One more refused start of the message at the
        head of the inbox: below the bound, the next start waits (REFUSED_BACKOFF_SECONDS, asked by `_write` before it
        reserves one; the next start is reserved only once this refused launch is released, so never beside an
        unproved group); at the bound, that message fails once (a start that could not be made), and the next message,
        if any, starts afresh under the session's normal policy."""
        head = s.inbox[0].id if s.inbox else None
        if head is None:
            s.refused_starts = None
            return
        n = s.refused_starts[1] + 1 if s.refused_starts is not None and s.refused_starts[0] == head else 1
        if n >= REFUSED_STARTS_MAX:
            s.refused_starts = None
            self._fail_start(s, self.REFUSED_STARTS, out)
            return
        s.refused_starts = (head, n, now + REFUSED_BACKOFF_SECONDS[min(n, len(REFUSED_BACKOFF_SECONDS)) - 1])

    def _final_reads(self, s: Session, now: float, out: list[HostEvent]) -> bool:
        """Main's bounded final-read path at a process's end (the reap's `last_reads`): what it wrote and is there, a
        live steer attempt's drain, the start-mode correction. (Final reads off the lock) False: the stderr text is
        not in memory yet (submitted): the final reads are not finished, and a later pass makes them again."""
        self._read(s, now, out)
        self._drain_before_stop(s, now, out)
        if not s.ready:
            return self._correct_start_mode(s)
        return True

    def _released(self, s: Session, save: bool = True) -> None:
        """(C3-2b-3b, C; under the runner lock) The matching release result is applied: the group is proved gone, its
        journal record removed and its registry entry lifted (`shimlaunch.release`). Main's end of the process (the
        reap's, once its group is gone): the attachment cleared, the view's pipe ends closed, the transcript closed;
        the turn was settled at the exit's application. The session stays, and may respawn for its next message.
        (C3-2b-4b-2, review 2, finding 1) `save` False: `stop_all`, whose own final save records it.
        (C3-2b-4c, review, finding 1) In two parts: the DETACH, memory only (`_detach`), which an attached launch's
        release runs inside the registry transition that lifts its entry (`shimlaunch.lift`), then the I/O
        (`_released_io`: the pipe ends and the transcript closed, the state saved), after it."""
        self._released_io(s, *self._detach(s), save=save)

    def _detach(self, s: Session) -> tuple:
        """(C3-2b-4c, review, finding 1; memory only, and never raises) The attachment cleared and the process's
        bookkeeping reset, as `_released` makes them; returns (the view, the transcript's descriptor) for
        `_released_io`. Run under the registry's lock by `shimlaunch.lift`, so no start is admitted on the checkout
        while the session still holds its launch: one admission transition."""
        if s.held is not None and (s.held.fenced_at is not None or s.stopping_since is not None):
            try:
                if s.held.decided is None:
                    self._finalize_hold(s, "the process was stopped", self._outbox)
                else:
                    self._publish_hold(s, self._outbox, s.held.decided)
            except Exception:
                log.exception("session %s: its held end could not be published at its release", s.session_id)
        view, fd = s.child, s.transcript_fd
        s.sealed_by = s.confirmed_by = None
        s.stopping_since, s.killed, s.interrupted_at, s.parked = None, False, None, False
        s.outbuf.clear()
        if s.steer is not None and s.steer.outcome is not None:
            s.steer = None
        s.child, s.launch, s.proc_start, s.ready = None, None, None, False
        s.group_token = s.group_key = s.group_dir = None
        s.sup_seen, s.sup_read, s.sup_settled = None, False, False
        s.sup_start_failed, s.sup_over_since, s.sup_expired = False, None, None
        s.sup_cleanup = False
        s.sup_commands, s.sup_cmd, s.sup_stop_reason, s.sup_stop_wanted = None, None, None, False
        s.sup_end_wanted, s.sup_stop_for = None, None
        s.sup_steer = None      # (C3-2b-6: a kept steering decision is its launch's; never a replacement's)
        s.transcript_fd = None
        self._release_steer(s)
        self._forget_restart(s)
        s.held_since = None
        return view, fd

    def _released_io(self, s: Session, view: Any, fd: int | None, save: bool = True) -> None:
        """(C3-2b-4c, review, finding 1) A release's I/O, after its detach: the view's pipe ends and the transcript
        closed, then (`save`) the state saved."""
        try:
            if view is not None:
                view.close()
        finally:
            if fd is not None:
                os.close(fd)
            if save:
                self._save_state()

    def _tee(self, s: Session, line: bytes) -> None:
        if s.transcript_fd is None:
            return
        if on_watch():
            s.tee_pending.append(line)      # (ruling W) written by the loop, in order, before its next line
            return
        self._flush_tee(s)
        try:
            os.write(s.transcript_fd, line + b"\n")
        except OSError as e:
            if not s.tee_failed:
                s.tee_failed = True
                log.warning("session %s: could not write its transcript (%s)", s.session_id, hostlog.facts(e))

    def _flush_tee(self, s: Session) -> None:
        """(Ruling W) What the watchdog's thread read is written to the transcript here, on the loop's thread."""
        while s.tee_pending and s.transcript_fd is not None:
            line = s.tee_pending.pop(0)
            try:
                os.write(s.transcript_fd, line + b"\n")
            except OSError as e:
                if not s.tee_failed:
                    s.tee_failed = True
                    log.warning("session %s: could not write its transcript (%s)", s.session_id, hostlog.facts(e))

    def _write(self, s: Session, now: float, out: list[HostEvent]) -> None:
        if s.child is None:
            if s.attempt is not None:
                return      # (C3-2b-3, B.1) its supervised start is pending: no second start, nothing written
            if not s.inbox:
                return
            if (s.refused_starts is not None and s.refused_starts[0] == s.inbox[0].id
                    and now < s.refused_starts[2]):
                return      # (C3-2b-4a, L5) its supervisor refused this message's last start: the next one waits
            #               (never set without the test-only seam: an ordinary session's start is main's)
            if self.may_start is not None and not self.may_start():
                return      # the node is past its self-stop deadline: nothing starts (node_sessions `_may_start`)
            if self.groups.blocked(s.cwd):
                return      # its checkout holds a stopping group: it waits for that first (and stops nobody for a slot)
            if self.admit is not None and not self.admit(s):
                return      # no slot now (max_live): it waits, and asks again
            self._spawn(s, now, out)
            if s.child is None:
                return
        if not s.busy and s.inbox and s.unbound:
            # The write boundary for the binding: a message is never written to a process started without the binding
            # the session has now (or with one it no longer has), also one that came into the inbox during the
            # process's handshake. The process is stopped (not while its provider runs a turn of its own) and the
            # message stays in the inbox for the next one, which gets the binding as it is then.
            if self._correlated(s):
                if not self._barrier(s, now, out):      # with its deadline (main's path below has none)
                    log.info("session %s: its process is restarted to take its binding as it is now", s.session_id)
                    self._stop(s, now)
            elif not self.holding(s):
                log.info("session %s: its process is restarted to take its binding as it is now", s.session_id)
                self._stop(s, now)
            return
        if (not s.busy and s.inbox and (s.ready or not s.provider.waits_for_ready) and not s.checking
                and not (s.steer is not None and s.steer.mark is not None)     # a steer frame first, whole
                and (self.may_start is None or self.may_start())      # ... and no new turn is written
                and (self.turn_gate is None or self.turn_gate(s))
                and not (self._barrier(s, now, out) if self._correlated(s) else self._held(s, now, out))):
            s.writing = s.inbox.popleft()
            s.waiting, s.denials, s.busy_since = False, (), now
            if s.provider.waits_for_ready and not s.resume:
                # The first turn for a session the provider only issued an id for (Codex's thread). From the moment
                # its bytes may be in the pipe the provider may have recorded the turn, so that the session is to be
                # RESUMED is on record first: the flag and the id (PROVIDER_FILE, which `open` trusts after a
                # restart). If the provider never got the turn, the resume is refused and that is said out loud.
                s.resume, s.fresh_start = True, False
                self._record_provider_id(s.session_id, s.provider_id)
            # Where the turn starts, while none of it is written: only for an adapter that asks (Claude while it
            # can be verified), so main's write path is untouched otherwise.
            # ... and for a message with a budget, whatever the process's verification is now: its budget governs it
            # until a byte of it is accepted (C6-01).
            track = getattr(s.provider, "barrier_before_first_byte", False) or s.writing.counted is not None
            s.turn_at = len(s.outbuf) if track else None
            for data in s.provider.turn(s.writing.text, kind=s.writing.kind):
                s.outbuf += data
            if s.turn_at is not None:
                s.turn_len = len(s.outbuf) - s.turn_at
            self._save_state()      # the turn is on record before its first byte is written
        if s.writing is not None and s.busy_since is None:
            # (Supervisor review fixes, R6; area B S1) a message a KEPT stop popped (`_held`, the no-progress budget:
            # the registry was BUSY), none of it staged: it is never written and never `delivered`; the stop's
            # settlement fails it as not written
            return
        if s.writing is not None and s.unbound:
            # The binding changed between two writes of one turn (a pipe can take a turn in pieces, over several
            # passes): the rest never goes to the process started with the old one. As for the turn gate below: the
            # half-written line is not completed, the process is stopped, and the message fails as never delivered
            # (BINDING_CHANGED), for its sender to send again; it is not replayed, since part of it reached a process.
            log.warning("session %s: its binding changed while a turn was being written", s.session_id)
            if not self._sup_fence_first(s, now, reason=BINDING_CHANGED):
                return      # (review 2, finding 1: BUSY: nothing settled; the stop kept, with its reason)
            s.outbuf.clear()
            self._fail(s, BINDING_CHANGED, out)
            self._stop(s, now)
            return
        if s.writing is not None and self.turn_gate is not None and not self.turn_gate(s):
            # The gate is asked before EVERY write of a turn, not only before the first: a pipe may take a turn in
            # pieces, over several passes, and what the session needs can go between two of them. A half-written
            # line must not be completed later, nor left for the process to act on: the process is stopped and the
            # message fails as never delivered. The session stays, with no process; it starts another for its next
            # message, when it may take one again.
            log.warning("session %s: a turn was withdrawn while it was being written", s.session_id)
            if not self._sup_fence_first(s, now, reason=TURN_WITHDRAWN):
                return      # (review 2, finding 1: BUSY: nothing settled; the stop kept, with its reason)
            s.outbuf.clear()
            self._fail(s, TURN_WITHDRAWN, out)
            self._stop(s, now)
            return
        n = None
        steered = None
        if s.steer is not None and s.steer.mark is not None and s.outbuf:
            # The steer's bytes go only through the one boundary (`_steer_write`, R3-01).
            steered = s.steer
            n = self._steer_write(s, now, out)
            if n is None and (s.child is None or s.stopping_since is not None):
                return      # the cut stopped the process
            if n is None and s.steer is not None and s.steer.mark is not None:
                return      # (R5-02) the node is stopping: the frame stays in the buffer, and nothing of it goes
        if n is None and s.outbuf:
            steered = None
            try:
                n = s.child.write(bytes(s.outbuf))
            except OSError as e:
                n = e
        if isinstance(n, OSError):
            detail = f"could not write to the process: {type(n).__name__}"
            if self._supervised(s) and steered is not None:
                # (C3-2b-6, Q1) the steer frame's own write failed: as the ordinary route's (the reserved stop, N
                # failed with this reason), by the supervised steering stop: read first, then the stop by command and
                # the decision once; busy, both kept
                if self.live_attempt(s):
                    now = self._drain_before_stop(s, now, out)
                self._sup_steering_stop(s, now, self.SUP_FAIL, detail, out)
                return
            if self._supervised(s):
                # (C3-2b-4b-1) a supervised CLI that no longer reads: its stop is COMMITTED now, as the ordinary route
                # stops its process (fence, stdin cut off, TERM), but the turn's failure is the settlement's, once its
                # end is applied: with this route's reason for an exit or a loss (`sup_stop_reason`), while a launch
                # its supervisor REFUSED (it never started a CLI, which is why the pipe is broken) has the turn put back
                # and retried (L5), never failed here
                self._sup_keep_reason(s, detail, retry=True)    # (R6: a broken pipe's kind: retried if refused)
                self._sup_stop(s, now)
                return
            if steered is not None and self._reserves(s, CAUSE_STEER_BYTES):
                # (Enabling PR, rulings S1 and S2) The steer frame's own write failed (a Claude attempt, steering on):
                # the reserved stop. Its preparation changes nothing: the buffer is read across (a native end behind
                # it is N's own) and cleared only once escalation is armed; busy, the next pass retries.
                if self.live_attempt(s):
                    now = self._drain_before_stop(s, now, out)
                self._reserved_stop(s, now, lambda: (s.outbuf.clear(), self._fail(s, detail, out)))
                return
            # The process no longer reads. A message that was not fully written never reached it; a turn in
            # flight (an answer to the process could not be written) is lost with the process. During a
            # handshake the message that made the process start is still in the inbox: it fails here too.
            s.outbuf.clear()
            live = self.live_attempt(s)
            if live:
                now = self._drain_before_stop(s, now, out)      # a native end behind buffered output is N's own
            if (s.provider.waits_for_ready and not s.ready) or s.checking:
                self._fail_start(s, detail, out)
            elif self._steering(s):
                # (ruling T; enabling PR, ruling S1: an ordinary reply's broken pipe is main's path)
                self._cutoff_stop(s, detail, now, out, live=live, cause=CAUSE_WRITE)
                return
            else:
                self._fail(s, detail, out)
            self._stop_from(s, now, live)
            return
        if n is not None:
            del s.outbuf[:n]
            if s.turn_at is not None:
                # None once any byte of the turn is accepted: from then on the write owns it, as on main (and its
                # no-progress budget is over)
                s.turn_at = s.turn_at - n if n <= s.turn_at else None
                if s.turn_at is None and s.writing is not None:
                    s.writing.counted = s.writing.counted_at = None
            if s.restart_mark is not None:
                start, length = s.restart_mark
                s.restart_mark = (start - n, length)    # where its bytes are now; below zero: some are written
            if s.steer is not None and s.steer.mark is not None and steered is None:
                with hostlog.BOUNDARY, s.steer.lock:
                    self._steer_count(s, s.steer, n)    # (a write that held no steer byte: only the mark moves)
            if s.steer is not None and s.steer.mark is None and s.steer.outcome is not None:
                s.steer = None      # its turn was already decided: the frame is whole, nothing is left
        if s.restart_mark is not None and s.restart_mark[0] + s.restart_mark[1] <= 0:
            s.restart_written = True    # the whole interrupt is in the pipe: an abort from now on is its doing
            s.restart_mark = None
        if not s.outbuf and s.writing is not None:
            s.in_flight, s.writing, s.begun, s.turn_at = s.writing, None, False, None
            if getattr(s.provider, "barrier_before_first_byte", False):
                s.provider.delivered()      # every byte of it is in the pipe: only now can rule 10 settle it
            out.append(HostEvent(s.session_id, "delivered", s.in_flight.id))

    # ------------------------------------------------------------ stopping a process, keeping the session

    def park(self, session_id: str) -> bool:
        """Stop an idle session's process (an idle limit, or room for another session). The session stays: its next
        message starts a process that resumes it. False, and nothing is touched, when it has a turn or a message
        waiting, no process, or one already going down, or when its provider is running a turn of its own in it:
        nothing running is interrupted."""
        s = self._session(session_id)
        if (s.child is None or s.ended or s.busy or s.inbox or s.stopping_since is not None or self.holding(s)):
            return False
        if self._over(s):
            return False        # (C3-2b-3b: its CLI is over: nothing to stop; it goes when its release is applied)
        self._stop(s, self.clock())
        return True

    def _kill_if_due(self, s: Session, now: float) -> bool:
        if self._supervised(s):
            # (C3-2b-4b-1, S1, S3, S4) never `may_signal`, a veto or a number: a command still owed is asked again, and
            # once the grace after the node's stop intent is over, KILL is owed (taking over a TERM still pending: the
            # shim attempts TERM first if it has not, and sends no KILL before its OWN first TERM attempt + the grace)
            if (s.child is not None and s.sup_stop_wanted and s.stopping_since is None
                    and s.child.shim_status is None):
                self._sup_stop(s, now)      # (review, findings 2 and 3: a stop kept on a busy registry, retried)
                if s.stopping_since is not None and s.sup_steer is not None:
                    self._sup_steer_kept(s)     # (C3-2b-6, Q2: the kept steering decision, once, if still its own)
                if s.stopping_since is not None and s.sup_end_wanted is not None and not s.ended:
                    end, s.sup_end_wanted = s.sup_end_wanted, None
                    self._end(s, end, now, self._outbox)    # (review 2, finding 1: the kept end, now fenced)
                return False
            # (Review, finding 1) gated on the SHIM's terminal status, never on the CLI's exit: a leader that exited
            # on TERM can leave a member of its group that ignores it, and the shim runs on until that group is gone
            if s.child is None or s.stopping_since is None or s.killed or s.child.shim_status is not None:
                return False
            if now - s.stopping_since >= self.kill_grace:
                s.sup_cmd = "KILL"
            self._sup_deliver(s, now)
            return s.killed
        if s.child is not None and s.stopping_since is not None and not s.killed \
                and now - s.stopping_since >= self.kill_grace and self.groups.may_signal(s.group_token):
            s.killed = True
            self.groups.veto(s.group_token)     # (C1, R5: from this attempt on, sent or raised, proof-only)
            s.child.kill()
            return True
        return False

    def kill_due(self) -> list[tuple[str, float]]:
        """SIGKILL for every process group whose grace after its SIGTERM is over, as a pass does (`_pass`). Called
        between passes too (node_sessions' deadline watchdog), so that a kill never waits for a pass that is held up
        by a hub call. Returns (session id, when its kill was due) for each one killed."""
        now = self.clock()
        killed, refused = [], None
        for s in list(self.sessions.values()):
            try:
                if self._kill_if_due(s, now):
                    killed.append((s.session_id, s.stopping_since + self.kill_grace))
            except SupervisedRouteUnfinished as e:
                refused = e     # (C3-2b-3: every sibling's due KILL first, then the refusal, loudly)
        if refused is not None:
            raise refused
        return killed

    def stop_turns(self, detail: str, own: bool = False, into: list | None = None) -> list[HostEvent]:
        """Give up on every turn in flight: each is reported failed and its process is stopped (the caller lost the
        hub, so nobody could see or stop the turn). Idle processes and the sessions themselves stay. (Ruling H) Every
        session gets its SIGTERM before anything a held publication records is persisted: the state is saved once,
        after the loop."""
        # (Review round 4, ruling S) `own` (the watchdog's self-stop): the split is made at publication: what this
        # stop publishes goes into an outbox of its own and is all it returns; what was already in the outbox stays
        # there for the loop's pre-reconciliation handoff (never behind a LOST).
        retained = None
        if own:
            retained, self._outbox = self._outbox, _Outbox(self)
        out = self._outbox
        now = self.clock()
        self._at_once = self._defer_save = True     # a held end is published here, at main's point (shutdown simplified)
        done = False
        refused = None
        try:
            for s in list(self.sessions.values()):
                if s.child is not None and s.busy and not s.ended:
                    if self._supervised(s):
                        # (C3-2b-4b-1) its stop is COMMITTED first (fence, intent clock, stdin cut off; TERM asked for),
                        # then its turn is failed as an ordinary one's. On the watchdog's path (`own`) the registry is
                        # only tried: BUSY commits nothing (its turn stays unsettled), and this self-stop, made on
                        # every watchdog pass and every loop pass past the deadline, asks again
                        try:
                            if not s.child.over:
                                if self._sup_stop(s, now):
                                    self._fail(s, detail[:300], out)
                                else:
                                    # (review, finding 3) BUSY: the kept stop is retried whatever the hub's contact,
                                    # and its turn, still unsettled when its exit is settled, fails with this reason
                                    self._sup_keep_reason(s, detail)
                        except Exception:
                            log.exception("session %s: could not stop its turn", s.session_id)
                        continue
                    try:        # (ruling N) one session's fault never skips the others
                        self._fail(s, detail[:300], out)
                        self._stop(s, now)
                    except Exception:
                        log.exception("session %s: could not stop its turn", s.session_id)
            done = True
        finally:
            self._at_once = self._defer_save = False
            if own:
                # (Review round 5, rulings W and X) whether the stop returned or raised: what it published is put
                # into `into` (the node's `watched`, its lane) before anything else can raise, or kept behind what
                # the outbox held; and nothing is saved on this path (the loop's next tick saves)
                mine, self._outbox = self._outbox, retained
                if into is not None:
                    into.extend(mine.current())
                elif not done:
                    self._outbox.extend(mine.current())     # (raised: kept behind what the outbox held)
                if mine:
                    self._save_due = True
            elif out:
                self._save_state()
        if refused is not None:
            raise refused       # (C3-2b-3: loudly, once every other session's turn was stopped and published)
        if own:
            return mine.current()
        return self._take_outbox()

    # ------------------------------------------------------------ shutdown

    # ------------------------------------------------------------ (C3-2b-4b-2) the node's shutdown, supervised sessions

    SHUT_DOWN = "the session host shut down"    # (the reason main's `stop_all` fails a turn in flight with)

    def _sup_shutdown_stop(self, s: Session, now: float, kill: bool = False) -> None:
        """(C3-2b-4b-2, H5, H6; under the runner lock) One non-blocking step of a supervised session's stop at shutdown,
        tracked by its SHIM (a CLI leader that exited with members alive still needs escalation): while its shim
        runs, a stop not asked yet is asked (4b-1's `_sup_stop`: fence, intent clock, stdin cut; its turn's failure
        kept with the shutdown's reason, bound to that turn, for the settlement), and, `kill`, KILL is owed; then any
        command still owed, or a stop kept on a busy registry, is asked again (`_kill_if_due`: the capability, never
        a wait, never a number). The shim enforces the full grace from ITS first TERM attempt, whenever KILL is queued
        (S3), and EOF on its command pipe (the node's exit) hands it the rest."""
        if s.child is None or not self._supervised(s) or s.child.shim_status is not None:
            return
        if s.stopping_since is None and not s.sup_stop_wanted:
            if s.in_flight is not None or s.writing is not None:
                self._sup_keep_reason(s, self.SHUT_DOWN)
            self._sup_stop(s, now)
        if kill and s.stopping_since is not None and not s.killed:
            s.sup_cmd = "KILL"
        self._kill_if_due(s, now)

    def sup_shutdown_stops(self, kill: bool = False) -> None:
        """(C3-2b-4b-2; under the runner lock) `_sup_shutdown_stop` for every attached supervised session: the node's
        `signal` (after admission is closed), its grace wait (the retries the stopped watchdog no longer makes), its
        `kill` (`kill`: KILL owed), and its post-KILL watch."""
        now = self.clock()
        for s in list(self.sessions.values()):
            try:
                self._sup_shutdown_stop(s, now, kill)
            except Exception:
                log.exception("session %s: its supervised stop at shutdown could not be asked yet", s.session_id)

    def sup_shutdown_watch(self) -> tuple[list, list]:
        """(C3-2b-4b-2, H2; under the runner lock) What the post-KILL watch looks at, taken now (admission is closed:
        `withdraw_starts`, and the loop attaches nothing once stopping): every attached supervised launch (its proof
        target, with its authorization; a CLI that ended with its group unproved included) and every parked launch
        (`Owners`: an abandoned start, also one parked after an earlier look). Memory only: (review 3, finding 2) no
        reader bookkeeping (`_targets`, not `proof_targets`), so it never waits on the readers' lock."""
        if self.supervision is None:
            return [], []
        return self._targets(), list(self.supervision.owners.parked())

    def sup_shutdown_step(self, targets: list, parked: list) -> tuple[list, list]:
        """(C3-2b-4b-2, H3; OFF the runner lock, on the shutdown's thread) One bounded step of the watch: each target
        observed without blocking (`observe_quickly`), its proof read collected from a reader without waiting, and a
        release the evidence supports HANDED to a worker (`ReleaseWorkers`), never made here: no marker read, no journal
        removal or sync, no wait on a launch's `state_lock`, GO or the loop. The same for each parked launch (on a
        reader's result or a refusal only). Returns (the observations, the releases completed so far)."""
        sup = self.supervision
        if sup is None:
            return [], []
        results = self.prove(targets, watch=True)     # (C3-2b-4c, Q2: the same release jobs as the loop's)
        for la in parked:
            try:
                waiting, evidence = self._sweep_evidence(la, wait=False)    # (bookkeeping held: asked next look)
                if not waiting and (isinstance(evidence, shimchild.ProofRead)
                                    or evidence == shimlaunch.REFUSED_EVIDENCE):
                    self.releasers.submit(la.launch_id, lambda la=la, ev=evidence: shimlaunch.release_if_abandoned(
                        self.groups, sup.journal, sup.owners, la, evidence=ev), wait=False)
                    self._swept[la.launch_id] = la      # (review F2: its handle closed by whoever settles it)
            except Exception:
                log.exception("a parked supervised start could not be looked at during the shutdown")
        return results, self.releasers.collect()

    def sup_shutdown_apply(self, results: list, done: list) -> None:
        """(C3-2b-4b-2; under the runner lock, taken with the watch's own timeout) A step applied, from cached
        evidence with non-blocking transitions only (review finding 1): nothing here waits for the registry, reads a
        pipe or a file, or saves state. Each observation for its own incarnation (`_sup_watch_observe`). (C3-2b-4c, Q2)
        A completed release job records its effect on its launch (`removed`; a parked one's RELEASED), whichever thread
        collected it (`done` is not needed: review F2, a step that missed the lock drops it and loses nothing; a parked
        launch's handle is closed from its state, `_close_parked`): such a launch counts as proved (`sup_shutdown_unproved`), and `stop_all` lifts and
        detaches it after the join. One not completed: unproved, its reservation and record retained."""
        now = self.clock()
        for sid, gen, la, obs, _rel in results:
            s = self.sessions.get(sid)
            if s is None or s.gen != gen or s.launch is not la or not self._supervised(s) or self.held_for_good(s):
                continue        # (stale, or held for good: nothing reopens; the watch makes no release of its own)
            try:
                self._sup_watch_observe(s, obs, now)
            except Exception:
                log.exception("session %s: what its supervised process did could not be applied at shutdown", sid)
        self._close_parked()        # (a parked launch's job over: its handle, as the loop's; review F2, not from `done`)

    def _sup_watch_observe(self, s: Session, obs: Observation, now: float) -> None:
        """(C3-2b-4b-2, review finding 1; under the runner lock) One observation applied in the shutdown's watch. The
        fence is made FIRST, with the registry's non-blocking calls: `try_hold` for a loss (its HELD mark), else
        `try_stopping`. BUSY applies NOTHING of the observation: the next look observes it again (the handle keeps its
        status). Then the facts (`apply_observation`, `fenced`: no registry call), and the settlement once, memory only
        (`_settle`, `io` False), so that a release can be authorized. A loss ends the session as on the loop. MISSING
        (no entry) installs nothing: the journal record stays, for the next start."""
        v = s.child
        merged = (obs.leader_code if obs.leader_code is not None else v.leader_code,
                  obs.shim_status if obs.shim_status is not None else v.shim_status,
                  obs.proof if obs.proof is not None else v.proof)
        if all(f is None for f in merged):
            return      # (nothing terminal: its CLI and its shim still run)
        lost = merged[2] in ("lost", "unknown") or s.sup_seen == "lost"
        fence = self.groups.try_hold(s.group_token) if lost else self.groups.try_stopping(s.group_token)
        if fence == node_groups.Groups.BUSY:
            return
        self.apply_observation(s, obs, None, now, fenced=True)
        if s.sup_seen is not None and not s.sup_settled:
            self._settle(s, now, io=False)
        if not s.ended and s.sup_seen == "lost" and s.sup_settled:
            self._end_held(s, self.LOST_ENDED, now)     # (as `finish_observation`: a loss ends the session)

    def sup_shutdown_unproved(self) -> bool:
        """(C3-2b-4b-2; under the runner lock, memory only) Whether any supervised launch is still unreleased: one still
        attached to its session whose release job has not completed (C3-2b-4c, Q2: its record not `removed`, nor the
        launch RELEASED), or a parked one not RELEASED."""
        if self.supervision is None:
            return False
        return (any(s.launch is not None and self._supervised(s)
                    and not (s.launch.removed or s.launch.lifecycle == shimlaunch.Launch.RELEASED)
                    for s in self.sessions.values())
                or any(la.lifecycle != shimlaunch.Launch.RELEASED for la in self.supervision.owners.parked()))

    def stop_all(self, watched_until: float | None = None) -> list[HostEvent]:
        """Shutdown: terminate every session's process group, wait the grace period, kill what remains of each group
        (its leader may be gone while a member is not). A turn in flight is reported failed. Sessions are not ended:
        a later host may reopen them with resume. (Ruling H) Every SIGTERM goes before anything is persisted."""
        # (Review round 7, ruling R7-2) No log handler runs ahead of any signal (a held end's diagnostic, a raising
        # SIGTERM's or SIGKILL's line, anything else): every line is a deferred record (hostlog), and this entry
        # point's drain writes them when it returns or raises, after the last SIGKILL attempt and the final save,
        # with no host lock held (under the node: once the node lets go of its runner lock).
        out = self._outbox
        now = self.clock()
        self.withdraw_starts("shutdown")    # (C3-2b-3, B.3: no pending supervised start attaches after this)
        # (C3-2b-4b-2) A supervised process is left out of main's shutdown below (`live`: its TERM, grace, KILL and
        # C1's proof are numeric): its stop is by command (`_sup_shutdown_stop`, asked here too if the node's earlier
        # steps did not run: a direct shutdown, or one of them failed; KILL owed), its turn still unsettled is failed
        # as an ordinary one's, and it stays attached, its record and reservation retained, unless its release was
        # applied by the watch; EOF on its command pipe at the node's exit hands the rest to its supervisor
        supervised = [s for s in self.sessions.values() if s.child is not None and self._supervised(s)]
        live = [s for s in self.sessions.values() if s.child is not None and not self._supervised(s)]
        self._at_once = self._defer_save = True     # a held end is published here, at main's point (shutdown simplified)
        try:
            for s in live:
                try:        # (ruling N) one session's fault never skips the others
                    self._fail(s, "the session host shut down", out)
                    self._stop(s, now, shutdown=True)
                except Exception:
                    log.exception("session %s: could not stop it at shutdown", s.session_id)
            for s in supervised:
                try:
                    self._sup_shutdown_stop(s, now, kill=True)
                    self._fail(s, self.SHUT_DOWN, out)
                    la = s.launch
                    if la is not None and (la.removed or la.lifecycle == shimlaunch.Launch.RELEASED):
                        # (review finding 1; review 2, finding 1; C3-2b-4c, Q2 and its review, finding 1) a release
                        # whose job completed (its record removed), lifted with its detach in one registry transition
                        # (never waiting: a busy lock leaves it retained) and applied here, after the join. No read (its
                        # output could reach a transcript write that blocks, `_tee`) and no save of its own: the final
                        # save below records it
                        io: list = []
                        if shimlaunch.lift(self.groups, self.supervision.owners, la,
                                           during=lambda s=s: io.append(self._detach(s))) in (
                                shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED) and io:
                            self._released_io(s, *io[0], save=False)
                except Exception:
                    log.exception("session %s: could not stop it at shutdown", s.session_id)
        finally:
            self._at_once = self._defer_save = False
        def going(s: Session) -> bool:
            try:
                return s.child.poll() is None or self.group_alive(s.child.pid)
            except Exception:       # (ruling T) a probe that fails is taken as "still going": it is killed below
                return True
        try:
            deadline = self.clock() + self.kill_grace
            while any(going(s) for s in live) and self.clock() < deadline:
                self.sleep(0.2)
            # (Review round 6, ruling N2) The bulk signal pass first: every group still going gets its SIGKILL
            # before anything of any session is read or written to a transcript (a transcript write that stalls,
            # the watchdog's buffered lines included, never holds up a group's SIGKILL or a sibling's).
            failed: set[str] = set()
            attempted: list[Session] = []
            for s in live:
                try:
                    if going(s) and self.groups.may_signal(s.group_token):     # (C1, R2: never a HELD one)
                        if self.awaiting_text(s):
                            continue    # (final reads off the lock: nor one whose reap awaits its text)
                        attempted.append(s)
                        self.groups.veto(s.group_token)     # (C1, R5: from this attempt on, proof-only)
                        s.child.kill()
                except Exception:
                    failed.add(s.session_id)
                    log.exception("session %s: its SIGKILL at shutdown failed", s.session_id)
            # (C1, review rounds 4 and 5, R9, A2 and R13) every KILL of this pass is made: one bounded watch, with no
            # signal, of EVERY session that still has its process and is not yet proved gone (whoever sent its KILL,
            # and whether one was: a group vetoed by an earlier pass, a leader that went on its SIGTERM), before the
            # reads and the releases (`poll()` is still None just after a SIGKILL). Its deadline: a fresh window when
            # this pass sent a KILL now; else the node's watch's own deadline (`watched_until`), which already watched
            # these sessions, so a group that cannot be proved gone spends the one window once; else a fresh one.
            # Nothing unproved: no wait.
            if attempted or watched_until is None:
                kill_seen = self.clock() + node_groups.POST_KILL_SECONDS
            else:
                kill_seen = watched_until
            for _ in range(int(node_groups.POST_KILL_SECONDS / node_groups.POST_KILL_STEP) + 1):
                left = kill_seen - self.clock()
                if left <= 0 or all(self._proved_gone(s.child) for s in live):
                    break
                self.sleep(min(node_groups.POST_KILL_STEP, left))
            for s in live:
                # (Review round 4, ruling T) every step of the traversal per session: one session's fault (its
                # read, close or cleanup) skips no other, and the final save runs in the `finally`
                steps = (lambda: self._flush_tee(s),       # (ruling W: what a watchdog's drain left, first)
                         lambda: self._read_final(s, now, out),     # the transcript keeps what was written until the end
                         lambda: (getattr(s.child, "close", None) or (lambda: None))(),
                         lambda: (os.close(s.transcript_fd) if s.transcript_fd is not None else None))
                failed_here = s.session_id in failed
                for step in steps:
                    try:
                        step()
                    except Exception:
                        failed_here = True
                        log.exception("session %s: a step of its shutdown failed", s.session_id)
                s.transcript_fd = None
                try:
                    # (C1, review round 1, A1) after the KILL attempt, sent or raised, a group not proved gone is
                    # HELD: kept, fenced, and never signalled by number again (identity-safe retries are C2 and C3)
                    released = self._release(s, s.child, final=True)
                except Exception:
                    released = s.child is None
                    log.exception("session %s: its group's record could not be cleared", s.session_id)
                if not released:
                    # (Review round 5, ruling Z; C1) its group is not proved gone (a member survived its SIGKILL, its
                    # SIGKILL raised, or it cannot be told): the session keeps its process handle, the exact token and
                    # its group's entry, HELD (no checkout is given away under it, and no signal is sent to it again),
                    # and the final save below records it. Its siblings go on. (The next node process's recovery
                    # signals only a leader it verifies: a leaderless survivor is C3's to stop.)
                    log.warning("session %s: its process group may still be running after shutdown: kept", s.session_id)
                    continue
                s.stopping_since, s.killed = None, False
                s.outbuf.clear()
                self._release_steer(s)
            for s in self.sessions.values():
                s.sealed_by = s.confirmed_by = None     # this host is done: what its processes said goes with it
        finally:
            self._save_state()
        self.readers.workers.stop()     # (review 3, finding 1: each idle watch worker let go; nothing waited for)
        self.releasers.pool.stop()
        if self.final_reads is not None:
            self.final_reads.stop()     # (final reads off the lock: each idle reader let go; a wedged one keeps)
        return self._take_outbox()
