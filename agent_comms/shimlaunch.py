"""(Ownership C3-2b-1) The lifecycle of ONE supervised launch: start it (`launch`), release it on evidence only
(`release`), and send it commands (`request_term`, `request_kill`, then `classify` when a command finds the pipe
closed). DESIGN_NOTES "Ownership C3-2b-1: the journal, restore-and-reserve, and the launch helpers (nothing can start
a shim yet)" and its "review round 1" have the crash windows, the launch states and the results as tables.

UNREACHABLE from production: (C3-2b-3) the session host imports it for its two-phase supervised start, reached only
through its TEST-ONLY seam (`SessionHost(supervision=...)`), which no code under agent_comms/ passes and no config key
selects (tests/test_shim_static.py and tests/test_supervised_launch.py pin both). The switch comes with C3-2b-5, once
the stop, shutdown and release paths (C3-2b-4) are complete.

Locks and I/O (a rule the wiring is bound by). Every helper here is called WITHOUT any host lock held. `launch` commits
the journal (two full syncs, three the first time) and writes GO, and `release` reads the marker
(`ShimChild.empty()`/`refused()`) and syncs the journal's directory: proof reads, journal syncs and GO stay OFF
deadline-critical paths and OUTSIDE the node's runner lock. The registry's lock is taken only for in-memory steps
(`Groups.admit_provisional`, `confirm_live`, `stopping`, `restore_held`, and `Groups.release`'s own): NO I/O, and never
GO, under it (review round 1, R1). A launch's own lock (`Launch.state_lock`, a host lock) serialises its lifecycle,
its release and its `accept` (review round 2, R6). No logging: results are returned (and a failure is raised).
"""
from __future__ import annotations

import os
import sys
import threading
import dataclasses
from dataclasses import dataclass, field
from typing import Any, Callable, Hashable

from . import hostlog, node_groups, shimchild, shimjournal, shimtrust
from .dispatch import process_start
from .shimchild import ABANDON_SECONDS, STATUS_UNKNOWN, ProofRead, ShimChild
from .shimjournal import Journal, Record

# `launch` outcomes
STARTED = "started"                         # GO confirmed whole; the entry still PROVISIONAL (fencing); the record
#                                             durable; HANDED_OFF to the caller, who stores it, then `accept()`s: (c)
NOT_ADMITTED = "not_admitted"               # the checkout was fenced (or admission closed) at the first look: nothing
REFUSED_AFTER_COMMIT = "refused_after_commit"   # fenced at the admission after the commit: no GO; record + HELD: (b)
GO_FAILED = "go_failed"                     # GO failed or is ambiguous: record + entry (STOPPING) retained: (b)
WITHDRAWN = "withdrawn"                     # (C3-2b-3) the receiver withdrew the start before GO (`proceed`): no GO;
#                                             record + HELD, the writer closed (never started): (b)
FAILED = "failed"                           # raised (an interrupt included): (a) or (b), as `launch` says; `error`
# `release` results
RELEASED = "released"                       # THIS call removed the record and lifted the entry (exactly one call does)
ALREADY_RELEASED = "already_released"       # an earlier (or a concurrent, waited-for) call released it
KEPT = "kept"                               # no evidence yet, or the record's removal failed: nothing lifted, HELD
SKIPPED = "skipped"                         # (R8, the sweep) not ABANDONED at that moment: nothing done, nothing changed
REMOVED = "removed"                         # (C3-2b-4c, Q2) proved and the record removed; the entry still fenced
BUSY = "busy"                               # (C3-2b-4c, Q2) `lift`: a lock was held; nothing changed, asked again
# command results
QUEUED, PENDING, CLOSED = "queued", "pending", "closed"
# `classify`
RUNNING, PROVED, REFUSED, LOST, UNKNOWN = "running", "proved", "refused", "lost", "unknown"

# How far a launch got (its handler's one question): before the commit was entered; inside the commit; after it.
_BEFORE_COMMIT, _COMMITTING, _COMMITTED = 0, 1, 2


@dataclass
class Launch:
    """ONE supervised launch, and its cleanup OWNER (review round 1, R4): from before its shim can exist until
    `release` lets it go, this object holds the shim's handle; while it is in state (b) it is parked in the node's
    `Owners`, where a later `release` finds it whether or not `launch` returned it.

    (Review round 2, R6) Its LIFECYCLE, changed only under its own `state_lock`: ACTIVE (being launched by the thread
    that created it: findable, never eligible for cleanup) -> HANDED_OFF (returned STARTED to its receiver) or
    ABANDONED (the launch failed, or nothing was admitted: cleanup may take it) -> RELEASED (set only by the one
    `release` call that removed the record and lifted the reservation, or found nothing to remove: never committed,
    its shim reaped). `release` acts only on HANDED_OFF and ABANDONED launches; `accept` only on HANDED_OFF ones."""
    ACTIVE, HANDED_OFF, ABANDONED, RELEASED = "active", "handed_off", "abandoned", "released"
    launch_id: str
    token: tuple                            # (node_groups.SUPERVISED, launch_id)
    key: Hashable                           # the checkout's identity, taken once (node_groups.key)
    cwd: str
    handle: ShimChild | None = None
    record: Record | None = None
    outcome: str | None = None
    error: BaseException | None = None      # GO's failure (GO_FAILED), or what `launch` raised (FAILED)
    lifecycle: str = "active"               # (R6) ACTIVE, HANDED_OFF, ABANDONED, RELEASED: under `state_lock` only
    # (C3-2b-2, Part 0.2) Whether a record of this launch is, or may be, on disk: set when `journal.commit` RETURNED,
    # or when a commit that raised left something at the record's path (`_settle`'s (b)). `release` decides "has a
    # record" from this, never from `record` (which is built before the commit is entered).
    committed: bool = False
    # (C3-2b-4c, Q2) Set only by `remove_record` (under `state_lock`): proved gone and its durable record removed (the
    # directory synced), its registry entry still fenced; the receiver's `lift` then makes it RELEASED
    removed: bool = False
    # (C3-2b-2, Part 0.1) The table this launch is parked in (`launch` sets it): `accept` unparks it there, whatever it
    # answers, so a STARTED launch stays findable from `launch`'s return until its receiver has taken it.
    owners: Any = field(default=None, repr=False, compare=False)
    # (Review rounds 1 and 2, R4.2 and R6) This launch's own lock: its lifecycle, its release and its `accept`. A host
    # lock (a native RLock, entered only as `with hostlog.BOUNDARY, launch.state_lock:`); I/O (the proof's reads, the
    # record's removal) runs under it, never under the registry's; the registry's lock is taken inside it, never the
    # reverse.
    state_lock: Any = field(default_factory=lambda: threading.RLock(), repr=False, compare=False)

    def accept(self, groups: node_groups.Groups, pause: Callable[[str, "Launch"], None] | None = None) -> bool:
        """(Review rounds 2 and 3, R5 and R7) The RECEIVER's last step, after it has stored this launch where its own
        stop and shutdown paths will find it: the entry, PROVISIONAL since the admission (the checkout fenced, while
        the CLI may already run), becomes LIVE (`Groups.confirm_live`), and from then on C1's sharing rule applies as
        for a direct start. True only when that took effect. False, with nothing changed, when the launch is not
        HANDED_OFF or its entry is no longer PROVISIONAL (made STOPPING or HELD meanwhile, or gone): the caller then
        treats the launch as STOPPING, never as started.

        Exactly two outcomes for the registry (R7): the LIVE transition did not commit (nothing is changed by
        `accept`; an exception or interrupt before the commit turns a still-PROVISIONAL entry HELD, so the checkout
        stays fenced), or it committed and STAYS LIVE: nothing here fences, holds or changes the entry after that,
        whatever is raised. The handler decides from the REGISTRY's state, in one step under its lock
        (`Groups.hold_if_provisional`), never from a local that an interrupt between the registry's unlock and its
        assignment could leave unset.

        When `accept` RAISES, the receiver asks `is_live(groups)`: True, the launch is started and must be stopped by
        its NORMAL stop and shutdown paths, as any LIVE group (the exception is usually the node's own shutdown); False,
        it is fenced (HELD), and is stopped and released on its proof like a launch whose `accept` answered False.

        (C3-2b-2, Part 0.1; C3-2b-3, Part 0.c) A STARTED launch stays parked in its `Owners` from `launch`'s return
        until `accept` answers TRUE, which unparks it (the receiver stored it before calling, and owns it now). A
        refused `accept`, or one that raised, leaves it parked for its proof: `release` unparks it.

        `pause(step, launch)`: TEST-ONLY, at "accepting" (before `confirm_live`) and "accepted" (its result
        recorded)."""
        with hostlog.BOUNDARY, self.state_lock:
            if self.lifecycle != Launch.HANDED_OFF:
                return False
            try:
                _pause(pause, "accepting", self)
                done = groups.confirm_live(self.token)
                _pause(pause, "accepted", self)
            except BaseException:
                groups.hold_if_provisional(self.token)
                raise
            if done is True and self.owners is not None:
                self.owners.unpark(self)        # (Part 0.c: accepted only; else parked until its proof's release)
            return done

    def is_live(self, groups: node_groups.Groups) -> bool:
        """(Review round 3, R7) Whether this launch's entry is LIVE in the registry (a query under its lock): what the
        receiver asks when `accept` raised."""
        return groups.state(self.token) == node_groups.Groups.LIVE


def _move(launch: Launch, to: str, frm: tuple[str, ...]) -> bool:
    """(R6) The launch's lifecycle moved to `to` from one of `frm`, under its own lock; False (unchanged) otherwise."""
    with hostlog.BOUNDARY, launch.state_lock:
        if launch.lifecycle not in frm:
            return False
        launch.lifecycle = to
        return True


class Owners:
    """(Review round 1, R4) Where the node finds every launch it must still ask for proof: each `Launch` is parked
    here BEFORE its shim can exist, and stays while it is in state (b) (committed and fenced) or while its shim,
    abandoned before GO, could not be reaped; (C3-2b-2, Part 0.1) a STARTED launch, (c), stays too, until its
    receiver's `accept()` (whatever it answers); it leaves then, or when `launch` reaches state (a) (nothing exists),
    or when `release` lets it go. One dict keyed by launch id: one store, one pop, one
    copy each (atomic under the GIL), no lock and no I/O. The node keeps ONE `Owners`, beside its journal (the wiring
    PR), and sweeps it with `sweep_abandoned` on its passes (review round 3, R8: ABANDONED launches only).

    (Review round 2, R6) This table only STORES: being parked makes a launch FINDABLE, not eligible. A launch's
    lifecycle (ACTIVE, HANDED_OFF, ABANDONED, RELEASED) is serialised by each launch's own lock (`Launch.state_lock`),
    never by this table: a sweep that finds an ACTIVE launch here is answered KEPT, and nothing is done to it."""

    def __init__(self) -> None:
        self._by_id: dict[str, Launch] = {}

    def park(self, launch: Launch) -> None:
        self._by_id[launch.launch_id] = launch

    def unpark(self, launch: Launch) -> None:
        self._by_id.pop(launch.launch_id, None)

    def parked(self) -> list[Launch]:
        return list(self._by_id.values())


def _pause(pause: Callable[[str, Launch], None] | None, step: str, out: Launch) -> None:
    if pause is not None:
        pause(step, out)


def launch(*, groups: node_groups.Groups, journal: Journal, owners: Owners, marker_dir: str, cwd: str,
           argv: list[str], env: dict[str, str], kill_grace: float, log: str, stderr_log: str, piped: bool = True,
           python: str | None = None, go_timeout: float = 5.0, start_of: Callable[[int], Any] = process_start,
           test_gate: str | None = None, pause: Callable[[str, Launch], None] | None = None,
           proceed: Callable[[Launch], bool] | None = None, session: str | None = None,
           run: str | None = None, hub_attempt: str | None = None) -> Launch:
    """Start one supervised launch, TRANSACTIONALLY. Call it with no host lock held.

    0. (The trust boundary's cheap checks, DESIGN_NOTES "The supervisor's trust boundary") `shimtrust.require`, before
       anything else: a checkout that holds or is inside the package root (or the package directory) the shim
       imports from, or holds one of its four package files or the interpreter it runs; a group- or world-writable
       package file, package directory or interpreter; a missing package source; or a package file with another hard
       link; (Supervisor review fixes, R3) a checkout that holds or is inside this launch's journal or marker
       directory, RAISES
       `shimtrust.Untrusted` (its `reason` and `what` are facts) with nothing done: no shim, no record, no entry.
    1. A first look (`groups.blocked`): a fenced checkout (or closed admission) gets NOT_ADMITTED, nothing done.
    2. The owner (the returned `Launch`) is parked in `owners`; then `ShimChild.start` hands it the handle the moment
       the handle exists (`adopt`): the shim, its cwd "/" (outside every checkout), a fresh marker in the node's
       private marker directory, the secret sent. It waits for GO and can start nothing without it.
    3. The record (`Record`), then `journal.commit`: durable before anything is reserved or started. NO registry entry
       exists for the checkout before this commit.
    4. `groups.admit_provisional`: under the registry lock, the admission check and a PROVISIONAL entry that FENCES
       the checkout; no I/O. Refused: REFUSED_AFTER_COMMIT (no GO; the writer closed; a HELD reservation for the
       record; the owner parked).
    5. GO, OUTSIDE the registry lock (bounded by `go_timeout`). When GO is CONFIRMED whole the launch is STARTED and
       handed to the caller (HANDED_OFF; still parked until its `accept()`, C3-2b-2 Part 0.1) with its entry STILL
       PROVISIONAL: nothing in `launch` makes it
       LIVE (review round 2, R5). The receiver stores it where its own stop and shutdown paths will find it, THEN
       calls `Launch.accept()`, the last transition (LIVE); an `accept()` that answers False means "stopping". A GO
       that failed or is ambiguous: GO_FAILED (the entry STOPPING, the record kept, the writer closed so the shim
       cleans up on EOF: never started, or its CLI stopped; the owner parked, ABANDONED).

    Every exit, at any line (an exception or an interrupt included), leaves exactly one of (DESIGN_NOTES, review
    rounds 1 and 2, the launch-state table): (a) nothing exists (no unreaped shim, no record, no entry; the owner
    unparked; ABANDONED); (b) committed and fenced (the record, a fencing entry: PROVISIONAL, STOPPING or HELD; the
    writer closed; the owner parked in `owners`, ABANDONED, and returned when `launch` returns); (c) GO confirmed,
    PROVISIONAL, HANDED_OFF, parked until `accept()`, and returned. Raised before the commit was entered: the shim abandoned before GO and
    reaped by its handle, (a). Raised by the commit: (b) if anything may be at the record's path (`Journal.exists`: a
    failed commit removes nothing, R3), else (a). Raised after the commit: the entry is made HELD (or installed HELD)
    under the registry lock, never dropped, the writer closed, (b). While `launch` runs the launch is ACTIVE: a
    concurrent `release` (a sweep over `owners`) finds it and does nothing (R6). (One stated limit: a shim that does
    not exit even after its SIGKILL within the bound stays parked, unreaped; no GO was ever attempted for it, so no
    CLI exists.)

    `proceed(launch)` (C3-2b-3, the receiver's GO boundary): asked once, right before GO is written, after the
    admission. False (the receiver withdrew the start: a close, a cancel, a shutdown, the watchdog): no byte of GO is
    written, the entry is made HELD, the writer closed (the shim publishes its never-started proof), and the launch is
    returned WITHDRAWN, ABANDONED and parked, (b): the sweep releases it on that proof. True: GO is written, and from
    then on the receiver can only give the result up (`abandon`), never stop GO. The receiver records the launch
    there, so it has it from that moment whatever follows.

    `pause(step, launch)`: TEST-ONLY (the node never passes it), at "started", "committed", "admitted", "go", "went"
    and "handed".

    `run` (Ownership C3-2c-a): the dispatched run this launch is an attempt of (its record is then version 3, with the
    run's id and this launch id as its attempt, and no session); a session's launch gives `session` instead, never
    both (ValueError, right after the trust check, before anything is done).

    `hub_attempt` (Ownership C3-2c-b): the hub's attempt id for that run (32 lowercase hex), given only for a run the
    hub assigned supervised: the record is then version 4, with it beside the run. Given without a run, or malformed:
    ValueError, at the same point."""
    # (Supervisor review fixes, R3 (i)) the launch's own journal and marker directory are B1 components too
    shimtrust.require(cwd, shimchild._PACKAGE_ROOT, python or sys.executable, journal_dir=journal.directory,
                      marker_dir=marker_dir)
    if session is not None and run is not None:
        raise ValueError("a launch is a session's or a run's, never both")
    if hub_attempt is not None and (run is None or not shimjournal.is_attempt_id(hub_attempt)):
        raise ValueError("a hub attempt is a run's, and 32 lowercase hex digits")
    k = node_groups.key(cwd)
    lid = shimjournal.new_launch_id()
    out = Launch(launch_id=lid, token=shimjournal.token_of(lid), key=k, cwd=cwd, owners=owners)
    if groups.blocked(cwd):
        out.outcome = NOT_ADMITTED
        _move(out, Launch.ABANDONED, (Launch.ACTIVE,))     # (nothing exists: a release finds nothing to remove)
        return out
    owners.park(out)        # (R4: the owner is findable before its shim can exist)
    step = _BEFORE_COMMIT
    try:
        ShimChild.start(marker_dir=marker_dir, log=log, stderr_log=stderr_log, cwd="/", python=python,
                        test_gate=test_gate, piped=piped, adopt=lambda h: setattr(out, "handle", h))
        _pause(pause, "started", out)
        try:
            start = start_of(out.handle.pid)
        except Exception:
            start = None
        # (C3-3) the record's restart verifiers (one-way commitments to the shim's restart attestation, from the launch
        # secret, which stays in the handle) and the owning session: durable before GO, like the record itself
        out.record = Record(launch_id=lid, checkout_key=k, cwd=cwd, boot=out.handle.boot, marker=out.handle.marker,
                            shim_pid=out.handle.pid, shim_start=start if isinstance(start, str) else None,
                            verifiers=restart_verifiers(lid, out.handle), session=session,
                            **({} if run is None else {"run": run, "version": shimjournal.RUN_RECORD_VERSION}))
        if hub_attempt is not None:     # (C3-2c-b: the hub's attempt beside the run, version 4)
            out.record = dataclasses.replace(out.record, hub_attempt=hub_attempt,
                                             version=shimjournal.HUB_RECORD_VERSION)
        step = _COMMITTING
        journal.commit(out.record)
        out.committed = True    # (Part 0.2: the one fact `release` reads for "has a record")
        step = _COMMITTED
        # ---- after the commit: the record is retained whatever happens, and the entry is never dropped
        _pause(pause, "committed", out)
        if not groups.admit_provisional(cwd, out.token, k):
            groups.restore_held(out.token, [k], cwd)
            out.handle.close_commands()
            out.outcome = REFUSED_AFTER_COMMIT
            _move(out, Launch.ABANDONED, (Launch.ACTIVE,))
            return out
        _pause(pause, "admitted", out)
        _pause(pause, "go", out)
        if proceed is not None and not proceed(out):
            # (C3-2b-3, B.3) the start was withdrawn before GO: nothing is started; fenced and owned until the proof
            groups.restore_held(out.token, [k], cwd)
            out.handle.close_commands()
            out.outcome = WITHDRAWN
            _move(out, Launch.ABANDONED, (Launch.ACTIVE,))
            return out
        try:
            out.handle.go(argv, cwd=cwd, env=env, kill_grace=kill_grace, timeout=go_timeout)
        except Exception as e:
            out.handle.close_commands()
            groups.stopping(out.token)
            out.outcome, out.error = GO_FAILED, e
            _move(out, Launch.ABANDONED, (Launch.ACTIVE,))
            return out
        _pause(pause, "went", out)
        out.outcome = STARTED   # (R5: the entry stays PROVISIONAL; the receiver's `accept()` makes it LIVE)
        # (c), (C3-2b-2, Part 0.1) It stays PARKED: findable (a shutdown stops and awaits it) from here until the
        # receiver's `accept()`, which unparks it; HANDED_OFF, it is never eligible for the abandoned-only sweep.
        _move(out, Launch.HANDED_OFF, (Launch.ACTIVE,))
        _pause(pause, "handed", out)
        return out
    except BaseException as e:
        _unwind(groups, journal, owners, out, step, e)
        raise


def _unwind(groups: node_groups.Groups, journal: Journal, owners: Owners, out: Launch, step: int,
            e: BaseException) -> None:
    """`launch`'s one handler: settle the launch in state (a) or (b) (see `launch`), then the caller raises. The
    launch stays ACTIVE (no sweep acts on it) while it is settled, and becomes ABANDONED (eligible for cleanup) after,
    even if this is cut short (R6): it never reached its receiver, so a HANDED_OFF one becomes ABANDONED too. (C3-2b-3,
    Part 0.d) It is still parked here: `launch` parks it before its shim can exist and never unparks it before it
    returns (Part 0.1); a concurrent `release` answers KEPT for an ACTIVE launch, the sweep SKIPS a HANDED_OFF one,
    and only its receiver, which does not have it yet, calls `accept`. So no re-park is needed."""
    out.outcome, out.error = FAILED, e
    try:
        _settle(groups, journal, owners, out, step)
    finally:
        _move(out, Launch.ABANDONED, (Launch.ACTIVE, Launch.HANDED_OFF))


def _settle(groups: node_groups.Groups, journal: Journal, owners: Owners, out: Launch, step: int) -> None:
    handle = out.handle
    if step == _BEFORE_COMMIT or (step == _COMMITTING and not journal.exists(out.launch_id)):
        # (a): no record exists (and no entry ever did): no GO was ever attempted, so no CLI can exist; the shim is
        # abandoned and reaped by its handle, and the owner let go once it is
        if handle is None or handle.abandon_before_go(ABANDON_SECONDS) is not None:
            owners.unpark(out)
        return
    # (b): a record is (or may be) durable. FIRST the fence (in memory, under the registry lock: an existing entry,
    # PROVISIONAL, LIVE or STOPPING, becomes HELD; with none, one is installed), THEN the writer closed (the shim
    # cleans up on EOF: never started, or its CLI stopped); the owner stays parked for the proof (`release`)
    # (Part 0.2: a record is, or may be, at its path: `release` takes the record's path.) Not equivalent to `release`'s
    # `journal.exists` (C3-2b-3 review round 1, R4): if the file is gone by the release (removed by someone else),
    # only this fact sends the release through the proof, which lifts the HELD entry installed below
    out.committed = True
    groups.restore_held(out.token, [out.key], out.cwd)
    if handle is not None:
        handle.close_commands()


# (C3-3) What a RESTARTED node finds for one restored record (`restart_proof`), in words a person reads.
RESTART_LEGACY = "its record was written before restart evidence existed (it has no verifier)"
RESTART_NO_PROOF = "its supervisor has left no proof yet"
RESTART_BAD_PROOF = "its supervisor's proof does not verify"


SUP_STATE_UNOWNED = ("this node does not own its supervision state's location (its lock could not be taken): "
                     "supervised starts are refused until that is fixed and the node restarted")


def node_supervision_parts(state: Any, python: str | None = None) -> tuple[Journal, "Owners", str | None, str | None]:
    """(Ownership C3-2b-5, the switch) What a node with `[dispatch.sessions] supervisor = true` supervises with, at the
    location `supervisor_state.resolve` decided for the node (`state`, a `supervisor_state.State`: the ONE place that
    decides it, the same one the node's restore read at its start; nothing here decides a location): its journal at
    `state.root` (`shimjournal.journal_for`, so its directory is `state.journal`), fresh owners, and its private marker
    directory `state.markers` (created mode 0700 and checked, `shimchild.make_marker_dir`), with the machine-wide
    readiness judged once. Refused, with a reason every supervised start then gives: a location the resolver refused
    (`state.refusal`: the node admits no work then anyway), a root this node does not own (`state.root_owned`), the
    readiness check (`shimchild.preflight`), or the marker directory. Returns (journal, owners, marker directory or
    None, None or the reason). Nothing is launched here."""
    journal, owners = shimjournal.journal_for(state.root), Owners()
    if state.refusal is not None:
        refusal = f"the node's supervision state has no usable location: {state.refusal}"
    elif not state.root_owned:
        refusal = SUP_STATE_UNOWNED
    else:
        refusal = shimchild.preflight(python)
    marker = None
    if refusal is None:
        try:
            os.makedirs(state.root, mode=0o700, exist_ok=True)
            marker = shimchild.make_marker_dir(state.markers)
        except Exception as e:
            refusal = f"the supervisor's marker directory is refused: {type(e).__name__}"
    return journal, owners, marker, refusal


def checkouts_in_roots(discovered: Callable[[str], bool], python: str | None = None, *, journal_dir: str | None = None,
                       marker_dir: str | None = None, failed: list | None = None) -> dict:
    """(Switch follow-ups, F5) The checkouts inside the node's checkout roots that a session can be started in AND that
    hold a B1 component (the runtime's, or the node's supervision state's): each directory from a component's resolved
    path up to `/` that `discovered` accepts (`DispatchConfig.discovered_checkout`: an existing Git checkout STRICTLY
    inside a root, as its own real path; a hosted session's checkout is `checkout_for`, which takes nothing else from a
    root). A root is judged only as what `discovered` accepts: a root nested strictly inside ANOTHER root is a
    discovered checkout of that one (and a configured project is judged as a project); a root by itself is no session's
    directory, so it is not judged: `checkout_roots = ["~"]` holds the installed runtime, but a session in a project
    under it does not. Only the components' ancestors are looked at (never a scan of a root), each directory ONCE
    (Sol's review: the components share most of their ancestors). Named by path -> path, for `checkout_diagnostics`.
    Only checkouts that HOLD a component are found; a discovered checkout INSIDE the package root or a state directory
    is not looked for (the launch's own check judges it). Raises only if the components cannot be listed (the caller
    contains it: `session_host.node_supervision`). (Sol's approval of 58787f4) A directory whose probe raises is added
    to `failed` (said "could not be checked" by the caller), and the walk goes on with its parent."""
    comps = (shimtrust.runtime_components(shimchild._PACKAGE_ROOT, python or sys.executable)
             + shimtrust.state_components(journal_dir, marker_dir))
    out: dict = {}
    seen: set = set()
    for _what, path, _holds, _inside in comps:
        here = path
        while here not in seen:     # (an ancestor seen once: so were all of its own)
            seen.add(here)
            try:
                if discovered(here):
                    out[f"checkout {here} (in a checkout root)"] = here
            except Exception as e:
                # (diagnostics only: the launch judges it; said, never skipped silently: Sol's approval of 58787f4)
                if failed is not None:
                    failed.append(f"{here} (whether it is a checkout in a checkout root): {type(e).__name__}")
            parent = os.path.dirname(here)
            if parent == here:
                break
            here = parent
    return out


def checkout_diagnostics(dirs: dict, python: str | None = None, *, journal_dir: str | None = None,
                         marker_dir: str | None = None) -> tuple[list[str], list[str]]:
    """(Ownership C3-2b-5, K2; Sol's plan check 2) The trust boundary's B1 (the runtime and a checkout must not overlap)
    over the node's KNOWN checkout directories (`dirs`: a name for each -> its path: its configured projects, and since
    the switch follow-ups (F5) the checkouts in its roots that `checkouts_in_roots` finds), for its start-up
    diagnostics only. Returns (overlaps, unchecked): one line per directory that overlaps the runtime or (F5) the node's
    supervision state (`journal_dir`, `marker_dir`: the launch's own check judges both), with the fixed reason
    (`shimtrust.shares_checkout`); and (F5, Sol's review) one per directory whose check raised, APART, never said as an
    overlap. A launch in an overlapping directory is refused by its own check, which every launch still makes (a
    dynamically resolved checkout too); nothing here allows or refuses anything."""
    overlaps, unchecked = [], []
    for name, path in sorted(dirs.items()):
        try:
            found = shimtrust.shares_checkout(str(path), shimchild._PACKAGE_ROOT, python or sys.executable,
                                              journal_dir=journal_dir, marker_dir=marker_dir)
        except Exception as e:
            unchecked.append(f"{name}: {type(e).__name__}")
            continue
        if found is not None:
            overlaps.append(f"{name}: {found[0]} ({found[1]})")
    return overlaps, unchecked


def restart_verifiers(launch_id: str, handle: ShimChild) -> dict:
    """(C3-3) The launch's restart verifiers for its record: per releasing outcome, the one-way commitment
    (shimjournal `verifier_of`) to the attestation the shim will publish (its handle's `restart_attestations`)."""
    return {o: shimjournal.verifier_of(launch_id, handle.boot, o, a)
            for o, a in handle.restart_attestations(shimjournal.RELEASING_OUTCOMES).items()}


def restart_proof(record: Record) -> tuple[str | None, str]:
    """(C3-3; the reads it makes are a restore worker's, never the loop's) For a restored record: (the outcome its
    marker PROVES, "") when the marker is a version-3 record whose outcome is a releasing one, whose boot is the
    record's, and whose restart attestation, with the RECORD's launch id and boot, matches the record's verifier for
    that outcome (compared in constant time); else (None, why): RESTART_LEGACY (no verifier: a version-1 record, or
    one written without), RESTART_NO_PROOF (nothing at the marker path), RESTART_BAD_PROOF (anything else: a partial,
    forged, swapped or other-boot marker). Nothing here can be satisfied by another launch's marker: the launch id and
    boot hashed are the record's own."""
    import hmac as _hmac
    if record.verifiers is None:
        return None, RESTART_LEGACY
    state, rec = shimchild.peek_marker(record.marker)
    if state == shimchild.MARKER_ABSENT:
        return None, RESTART_NO_PROOF
    if state != shimchild.MARKER_PRESENT:
        return None, RESTART_BAD_PROOF
    outcome, restart = rec.get("outcome"), rec.get("restart")
    if (outcome not in shimjournal.RELEASING_OUTCOMES or rec.get("boot") != record.boot or type(restart) is not str
            or len(restart) != 64 or not set(restart) <= set("0123456789abcdef")):
        return None, RESTART_BAD_PROOF
    want = record.verifiers[outcome]
    got = shimjournal.verifier_of(record.launch_id, record.boot, outcome, restart)
    if not _hmac.compare_digest(want, got):
        return None, RESTART_BAD_PROOF
    return outcome, ""


REFUSED_EVIDENCE = "refused"    # (C3-2b-4a, R2) `release`'s evidence: the shim's observed refusal (its status alone)
NO_EVIDENCE = "none"            # (C3-2b-4a, R2) evidence that proves nothing (and reads nothing)


def release(groups: node_groups.Groups, journal: Journal, owners: Owners, launch: Launch,
            pause: Callable[[str, Launch], None] | None = None, evidence: Any = None) -> str:
    """THE only way a supervised launch's reservation and record go. Call it with no host lock held: it reads the
    marker and syncs the journal's directory (off deadline-critical paths, outside the runner's lock).

    (Review rounds 1 and 2, R4.2 and R6) SERIALISED per launch, under the launch's own lock (never the registry's), and
    only for a launch that is HANDED_OFF (its receiver's) or ABANDONED: an ACTIVE launch (still being launched by its
    own thread) is answered KEPT and nothing is done to it. Exactly one call removes the record, lifts the entry, sets
    RELEASED and answers RELEASED; a concurrent call waits for it, and it and any later call answer ALREADY_RELEASED,
    which is never the answer while the launch's record or reservation exists. KEPT: nothing lifted (ACTIVE, no
    evidence yet, or the record could not be removed).

    Evidence, and only this: the handle's `empty()` (the authenticated release pair: the shim's own observed terminal
    status and its authentic marker) or its observed `refused()` (the shim exited before any fork with a status in
    `shimchild.REFUSED_EXITS`, 2, 7 or 8: nothing was ever started). On evidence, through `Groups.release` (its admission fence first): the durable record is removed
    FIRST (`journal.remove`, inside the proof: a removal that fails is no proof, and the caller asks again), THEN the
    in-memory reservation is lifted. `lost()`, an UNKNOWN shim status, or no evidence yet (the shim still running, a
    member of its group still alive): nothing is released, the registry entry is HELD (fenced, proof-only), and the
    caller keeps asking. (C3-2b-2, Part 0.3) While the shim still RUNS there can be no evidence: KEPT, and a CLI
    still running is left exactly as it is (a healthy LIVE group is never fenced here); (C3-2b-3, Part 0.b) a CLI
    that has ended while its shim runs (a member of its group alive) is marked STOPPING, fenced as on main. A launch
    that never committed (`committed` False AND nothing at its record's path, Part 0.2 and C3-2b-3 Part 0.a:
    NOT_ADMITTED, or one that failed before its commit created anything, whose abandoned shim was not yet reaped) is
    released once its shim, if any, is reaped by its handle: no record is removed and no registry entry is touched.
    The released owner is unparked.

    (C3-2b-4a, review round 1, R2) `evidence`: given by the session host, whose loop must never read a marker, it is
    the ONLY evidence considered and no marker is read here: `REFUSED_EVIDENCE` (the handle's observed `refused()`,
    its status alone) or a `shimchild.ProofRead` a proof reader returned, accepted only through `ShimChild.take_proof`
    (for this handle's marker, key and boot, and its observed exit status). None: as before (`empty()` reads it).

    `pause(step, launch)`: TEST-ONLY, at "record-removed" (the record gone, the reservation still installed)."""
    with hostlog.BOUNDARY, launch.state_lock:
        if launch.lifecycle == Launch.RELEASED:
            return ALREADY_RELEASED
        if launch.lifecycle == Launch.ACTIVE:
            return KEPT
        handle = launch.handle
        if not launch.committed and not journal.exists(launch.launch_id):
            # (Part 0.2; C3-2b-3, Part 0.a) No record was ever made durable: nothing was committed (`committed`) AND
            # nothing is at the record's path (one lstat: a commit that left its file and was cut before `committed`
            # was set takes the record's path below). No record to remove and no entry was ever installed; released
            # once its shim, if any, is reaped
            if handle is not None and handle.shim_poll() is None:
                return KEPT
            launch.lifecycle = Launch.RELEASED
            owners.unpark(launch)
            return RELEASED
        if handle is not None and handle.shim_poll() is None:
            # (C3-2b-2, Part 0.3) The shim runs: no evidence can exist (both `empty()` and `refused()` need its own
            # terminal status), so nothing is asked of the release rule, and the registry is never made HELD here: a
            # healthy LIVE group is left exactly as it is. (C3-2b-3, Part 0.b) But a CLI that has ENDED (its
            # LEADER_EXIT already pumped by `shim_poll`: no extra I/O) while its group is unproved is fenced as main
            # fences a leader that went leaving members: the entry is marked STOPPING (a HELD one stays HELD).
            if handle.leader_code is not None:
                groups.stopping(launch.token)
            return KEPT

        def proof() -> bool:
            if evidence is not None:
                # (C3-2b-4a, R2) the evidence the caller already validated, never a marker read here: the shim's
                # observed refusal (its status, read by this handle's own `waitpid`), or a proof reader's result for
                # THIS handle's snapshot and observed exit status (`ShimChild.take_proof`); anything else is no proof
                proved = (handle.refused() if evidence == REFUSED_EVIDENCE
                          else isinstance(evidence, ProofRead) and handle.take_proof(evidence))
            else:
                proved = handle.empty() or handle.refused()
            if not proved:
                return False
            journal.remove(launch.launch_id)
            return True

        def forget() -> None:
            _pause(pause, "record-removed", launch)
        if not groups.release(launch.token, proof, forget, fence=(launch.key, launch.cwd)):
            return KEPT
        launch.lifecycle = Launch.RELEASED     # (R6: only here, by the call that retired the record and the entry)
        owners.unpark(launch)
        return RELEASED


def remove_record(groups: node_groups.Groups, journal: Journal, owners: Owners, launch: Launch,
                  evidence: Any = None) -> str:
    """(Ownership C3-2b-4c, Q2) The release of an ATTACHED launch, in two halves: this is the WORKER's (a release
    worker's thread, never the loop's or the watchdog's), and `lift` is the receiver's. Under the launch's own lock, as
    `release`: a HANDED_OFF launch only (ABANDONED ones are the sweep's, `release_if_abandoned`); the same evidence; the
    same proof, with the durable record's removal (unlink, then the directory's sync) inside it, through
    `Groups.prove_gone`, which leaves the registry entry FENCED. REMOVED: the record is gone (`removed`), the
    reservation still fences the checkout. A launch that never committed has nothing to remove or lift: RELEASED, as
    `release` answers it. KEPT, as `release` (HELD on anything but a True proof): the receiver asks again."""
    with hostlog.BOUNDARY, launch.state_lock:
        if launch.removed:
            return REMOVED
        released = launch.lifecycle == Launch.RELEASED
        if released:
            return ALREADY_RELEASED
        if launch.lifecycle != Launch.HANDED_OFF:
            return KEPT
        handle = launch.handle
        if not (launch.committed or journal.exists(launch.launch_id)):
            return release(groups, journal, owners, launch, evidence=evidence)     # (nothing durable: as `release`)
        if handle is not None and handle.shim_poll() is None:
            if handle.leader_code is not None:      # (C3-2b-3, Part 0.b, as `release`)
                groups.stopping(launch.token)
            return KEPT

        def proof() -> bool:
            proved = (handle.refused() if evidence == REFUSED_EVIDENCE
                      else (isinstance(evidence, ProofRead) and handle.take_proof(evidence)))
            if not proved:
                return False
            journal.remove(launch.launch_id)
            return True
        if not groups.prove_gone(launch.token, proof, fence=(launch.key, launch.cwd)):
            return KEPT
        launch.removed = True
        return REMOVED


def lift(groups: node_groups.Groups, owners: Owners, launch: Launch,
         during: Callable[[], None] | None = None) -> str:
    """(Ownership C3-2b-4c, Q2) The receiver's half of an attached launch's release, under its own (runner) lock, in the
    same critical section in which it detaches the launch: one admission transition. Never waits: the launch's lock
    (a release worker may hold it, inside its I/O) and the registry's lock are only TRIED (BUSY: nothing changed).
    RELEASED: the fenced entry of a launch whose record was removed (`removed`) is lifted, the launch RELEASED and
    unparked. KEPT: nothing removed yet. ALREADY_RELEASED: as `release`. (Review, finding 1) `during()`, the
    receiver's detach (memory only), runs inside the registry transition that removes the entry (`Groups.try_lift`);
    for a launch released already (nothing durable, no entry left) it runs here."""
    with hostlog.BOUNDARY:      # (the native acquire and release of a host lock, inside a boundary)
        if not launch.state_lock.acquire(blocking=False):
            return BUSY
        try:
            if launch.lifecycle == Launch.RELEASED:
                if during is not None:
                    during()
                return ALREADY_RELEASED
            if not launch.removed:
                return KEPT
            if groups.try_lift(launch.token, during) == node_groups.Groups.BUSY:
                return BUSY
            launch.lifecycle = Launch.RELEASED
            owners.unpark(launch)
            return RELEASED
        finally:
            launch.state_lock.release()


def release_if_abandoned(groups: node_groups.Groups, journal: Journal, owners: Owners, launch: Launch,
                         pause: Callable[[str, Launch], None] | None = None, evidence: Any = None) -> str:
    """(Review round 3, R8) The SWEEP's release: under the launch's own lock, it proceeds (as `release`, in the same
    hold of that lock) only if the launch is ABANDONED at that moment; RELEASED ones answer ALREADY_RELEASED; ACTIVE
    and HANDED_OFF ones answer SKIPPED, and nothing is done or changed (no fence, no HELD). So a sweep acting on a
    stale list can never fence a launch that was handed off (and perhaps accepted) since. A receiver releases its OWN
    launch with `release`. (C3-2b-4a, R2) `evidence` is passed to `release` as it is."""
    with hostlog.BOUNDARY, launch.state_lock:   # (an RLock: `release` re-enters it, in this same hold)
        if launch.lifecycle == Launch.ABANDONED:
            return release(groups, journal, owners, launch, pause=pause, evidence=evidence)
        return ALREADY_RELEASED if launch.lifecycle == Launch.RELEASED else SKIPPED


def abandon(groups: node_groups.Groups, launch: Launch) -> bool:
    """(C3-2b-3) The receiver gives up a STARTED launch it will never keep: it was withdrawn after GO went (a close, a
    cancel, a shutdown or the watchdog came while GO was in flight, or before the receiver could store it), or its
    `accept()` was refused, or raised before the LIVE commit. Under the launch's own lock (and the registry's, briefly),
    a HANDED_OFF launch whose
    entry is not LIVE: its entry is marked STOPPING (fenced; a HELD one stays HELD), it becomes ABANDONED and stays
    parked in its `Owners` (parked again if need be), so `sweep_abandoned` takes it. MEMORY ONLY (review round 1, R3):
    the receiver calls it in the same critical section in which it lets go of its own record of the start (the
    session host: under its runner lock), so cleanup eligibility is published before that record goes; the writer's
    close is `let_go`, off that lock. False, nothing changed, for any other launch (an accepted, LIVE one is stopped by
    its receiver's normal paths)."""
    with hostlog.BOUNDARY, launch.state_lock:
        if launch.lifecycle != Launch.HANDED_OFF or groups.state(launch.token) == node_groups.Groups.LIVE:
            return False
        try:
            groups.stopping(launch.token)
        finally:
            launch.lifecycle = Launch.ABANDONED
            if launch.owners is not None:
                launch.owners.park(launch)
    return True


def let_go(launch: Launch) -> None:
    """(C3-2b-3, review round 1, R3) Close an ABANDONED launch's writer, which the shim takes as the node letting go:
    TERM, KILL after the grace, repeated, then the proof. Idempotent (a writer closed already is left as it is), never
    raises. Off every host lock. Every ABANDONED launch's writer is closed (or is to be: `launch` closes its own on
    each ABANDONED exit), so the host's sweep may call this for every parked ABANDONED launch before it sweeps: a
    give-up whose close never ran is completed there."""
    try:
        if launch.handle is not None:
            launch.handle.close_commands()
    except Exception:
        pass        # (the pipe is gone already: the shim has had its EOF, or has exited)


def sweep_abandoned(groups: node_groups.Groups, journal: Journal, owners: Owners) -> dict[str, str]:
    """(Review round 3, R8) The node's periodic cleanup pass: `release_if_abandoned` for each launch parked in
    `owners` now; {launch id: its answer}. Call it with no host lock held (proof reads, journal syncs)."""
    return {la.launch_id: release_if_abandoned(groups, journal, owners, la) for la in owners.parked()}


def _command(handle: ShimChild, word: str) -> str:
    try:
        if not handle.went:
            handle.close_commands()         # (before GO a stop is "never start")
            return CLOSED
    except Exception:
        return CLOSED                       # (C3-2b-2, Part 0.4: never raised; the caller classifies)
    try:
        if word == "TERM":
            handle.terminate()
        else:
            handle.kill()
    except BlockingIOError:
        return PENDING
    except Exception:
        return CLOSED
    return QUEUED


def request_term(handle: ShimChild) -> str:
    """One TERM command, never an exception. QUEUED: the write succeeded (the command is queued; nothing more is
    implied). PENDING: backpressure, the pipe is full: retry on the next pass. CLOSED: the pipe is broken or closed:
    CLASSIFY through the handle (`classify`), since a normal, proof-bearing exit can race the write."""
    return _command(handle, "TERM")


def request_kill(handle: ShimChild) -> str:
    """One KILL command, with `request_term`'s three results. KILL repetition has ONE owner, the shim: after its first
    KILL it repeats KILL every grace while its anchor holds. So a QUEUED KILL is NEVER sent again by the node; only a
    PENDING one is retried (it was not queued)."""
    return _command(handle, "KILL")


def classify(handle: ShimChild) -> str:
    """What the handle says of a launch, as a command's CLOSED asks: RUNNING (the shim has not exited), PROVED
    (`empty()`), REFUSED (`refused()`), UNKNOWN (someone else reaped the shim: no status was observed) or LOST (exited
    with no proof). Reads the marker: off deadline-critical paths, no host lock held."""
    status = handle.shim_poll()
    if status is None:
        return RUNNING
    if status == STATUS_UNKNOWN:
        return UNKNOWN
    if handle.empty():
        return PROVED
    if handle.refused():
        return REFUSED
    return LOST
