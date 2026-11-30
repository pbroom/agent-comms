"""(Ownership C3-3) Restore after restart: what a node does, after its start, with the supervised launches it found in
its journal. DESIGN_NOTES "Ownership C3-3: restore after restart (test-driven only)" has the state table.

At the node's start `shimjournal.restore` has already made every record a HELD reservation, before any work is
admitted (unchanged, R1). This module then PROVES each restored launch gone, or hands it to a person:

- each record's proof (shimlaunch `restart_proof`: the shim's restart attestation against the record's verifier) is
  read, and on a proof the record removed and its directory synced, on a bounded set of daemon workers: never on the
  node's loop, never under a lock, and a worker that stalls (a hung sync) holds nothing but its own job;
- the node's loop (`step`, from `Node.tick`) applies each completion to the EXACT restored token it was made for, if
  that launch is still pending here, by lifting its fence without waiting (`Groups.try_lift`; busy: asked again on the
  next step). A removal that failed keeps the fence and is retried;
- a record with no marker yet, on this boot, is WATCHED: its marker polled on a bounded schedule, up to the
  supervisor's own bound (its grace, repeated, plus a margin), and released the moment its attestation verifies;
- anything else stays HELD, handed to a person, with a stated reason (`held`): the watch expired, the machine
  restarted since, the proof does not verify, the record has no verifier. NO timeout ever releases (R4); only a
  verified attestation, or a person's explicit release (`release_by_person`), does;
- the person's view and release are node-local files (node_release.py: `board node-held`, `board node-release`): one
  more worker (the INBOX, one at a time, on the same cadence) writes the held view and takes the person's requests,
  which the loop hands to `release_by_person`. A request for a launch not held here acts on nothing (R6).

Nothing here signals, stops or probes any process (a record's pid and start time are diagnostic only, R6), and it
never logs (the node logs the transitions it reads from `held`).
"""
from __future__ import annotations

import queue
import threading
from typing import Any, Callable

from . import node_groups, node_release, shimjournal, shimlaunch
from .shimjournal import Journal, Record

POLL_SECONDS = 1.0          # the watch's cadence on the node's clock
WATCH_MARGIN = 30.0         # added to the supervisor's own bound (KILL_ROUNDS x its grace)
KILL_ROUNDS = 3             # the shim's TERM, its KILL a grace later, and one more grace for the KILL to land
JOBS_MAX = 4                # restore jobs outstanding at once (a stalled one holds only its own slot)

# Why a restored launch is held, in a person's words (shimlaunch's RESTART_* for the proof's own answers).
WAITING = "waiting for its supervisor's proof"
EXPIRED = "its supervisor left no proof within {seconds:g} s of this node's start"
REBOOTED = "the machine restarted since this launch, and its supervisor left no proof"
NOT_REMOVED = "its proof verified, but its record could not be removed yet (asked again)"

_REMOVED, _NO_PROOF, _FINAL, _RETRY, _ASKED = "removed", "no proof", "final", "retry", "asked"
_INBOX = "\0inbox"          # the inbox job's key (never a launch id)


class Restored:
    """The launches restored HELD at this node's start, until each is released (on its proof, or by a person) or held
    for a person. `step()` is the node loop's; everything that reads or writes a file is a worker's."""

    def __init__(self, groups: node_groups.Groups, journal: Journal, records: list[Record], boot: str | None,
                 clock: Callable[[], float], kill_grace: float, data_dir: Any = None):
        self.groups, self.journal, self.clock, self.boot = groups, journal, clock, boot
        self.data_dir = data_dir                # the node's log directory (None: no person's files, as in some tests)
        self._inbox_busy = False
        self._published: list[dict] | None = None   # the held view the inbox last wrote (None: never, or it failed)
        self.ignored: list[str] = []            # requests that named a launch not held here (acted on nothing)
        self.pending: dict[str, Record] = {r.launch_id: r for r in records}    # restored, not released
        self.final: dict[str, str] = {}         # launch id -> why it is handed to a person (no automatic release)
        self.waiting: set[str] = set(self.pending)
        self.lift_owed: set[str] = set()        # removed durably; its fence not lifted yet (the registry was busy)
        self.released: list[str] = []           # in the order they were released (for the node's log and tests)
        self.watch_seconds = KILL_ROUNDS * kill_grace + WATCH_MARGIN
        self.deadline = clock() + self.watch_seconds
        self._next_poll = float("-inf")
        self._jobs: set[str] = set()
        self._done: queue.SimpleQueue = queue.SimpleQueue()
        self._asked: dict[str, str] = {}        # launch id -> the checkout a person released it for (`release_by_person`)

    # ------------------------------------------------------------ the node's loop

    def step(self) -> None:
        """(The node's loop: never waits, never reads a file.) Completions applied, owed lifts retried, and the jobs
        that are due handed to workers."""
        while True:
            try:
                lid, kind, why = self._done.get_nowait()
            except queue.Empty:
                break
            if lid == _INBOX:
                self._inbox_busy = False
                if kind != _ASKED:
                    self._published = None      # (the view not written: written again on the next pass)
                    continue
                for launch, checkout in why:
                    if not self.release_by_person(launch, checkout):
                        self.ignored.append(launch)
                continue
            self._jobs.discard(lid)
            if lid not in self.pending:
                continue        # (a stale completion: that launch was already settled here)
            if kind == _REMOVED:
                self.lift_owed.add(lid)
            elif kind == _FINAL:
                self.final[lid] = why
                self.waiting.discard(lid)
                self._asked.pop(lid, None)      # (a person's request that failed its check is not asked again)
            elif kind == _NO_PROOF:
                r = self.pending[lid]
                if self.boot is None or r.boot != self.boot:
                    self.final[lid] = REBOOTED
                    self.waiting.discard(lid)
                elif self.clock() >= self.deadline:
                    self.final[lid] = EXPIRED.format(seconds=self.watch_seconds)
                    self.waiting.discard(lid)
        for lid in list(self.lift_owed):
            r = self.pending[lid]
            if self.groups.try_lift(r.token) == node_groups.Groups.BUSY:
                continue        # (asked again on the next step; the record is gone, the fence still holds)
            self.lift_owed.discard(lid)
            self.waiting.discard(lid)
            self.final.pop(lid, None)
            self._asked.pop(lid, None)
            del self.pending[lid]
            self.released.append(lid)
        now = self.clock()
        if now < self._next_poll:
            return
        self._next_poll = now + POLL_SECONDS
        for lid, r in list(self.pending.items()):
            if len(self._jobs) >= JOBS_MAX:
                break
            if lid in self._jobs or lid in self.lift_owed:
                continue
            if lid in self._asked:
                self._start(lid, lambda r=r, cwd=self._asked[lid]: self._person(r, cwd))
            elif lid in self.waiting:
                self._start(lid, lambda r=r: self._check(r))
        if self.data_dir is not None and not self._inbox_busy:
            view = self.held()
            if self.pending or view != self._published:
                snapshot = None if view == self._published else view
                self._published, self._inbox_busy = view, True
                self._start(_INBOX, lambda: self._inbox(snapshot), track=False)

    def held(self) -> list[dict]:
        """Every restored launch not released yet, with why: for the node's status and the hub (a person's view). The
        shim's pid is diagnostic only (it may have been reused): nothing here acts on it."""
        return [{"launch": lid, "checkout": r.cwd, "session": r.session,
                 "reason": self.final.get(lid, NOT_REMOVED if lid in self.lift_owed else WAITING),
                 "final": lid in self.final, "shim_pid": r.shim_pid}
                for lid, r in sorted(self.pending.items())]

    def release_by_person(self, launch_id: str, checkout: str) -> bool:
        """(R4) A person's explicit release of ONE restored launch, for the checkout they name, after they verified
        its process group is gone: asked here (False: no such launch is held here), then applied by a worker that
        rechecks the record's identity (this launch id, that checkout) before removing it, and by `step`, which lifts
        the fence of this launch's token only."""
        r = self.pending.get(launch_id)
        if r is None:
            return False
        self._asked[launch_id] = checkout
        self._next_poll = float("-inf")
        return True

    # ------------------------------------------------------------ the workers

    def _start(self, lid: str, job: Callable[[], tuple[str, Any]], track: bool = True) -> None:
        if track:
            self._jobs.add(lid)

        def run() -> None:
            try:
                kind, why = job()
            except Exception:
                kind, why = _RETRY, NOT_REMOVED
            self._done.put((lid, kind, why))
        threading.Thread(target=run, name="supervised-restore", daemon=True).start()

    def _check(self, r: Record) -> tuple[str, str]:
        outcome, why = shimlaunch.restart_proof(r)
        if outcome is None:
            return (_NO_PROOF, why) if why == shimlaunch.RESTART_NO_PROOF else (_FINAL, why)
        self.journal.remove(r.launch_id)        # (unlink, then the directory's sync: a failure keeps the fence)
        return _REMOVED, ""

    def _person(self, r: Record, checkout: str) -> tuple[str, str]:
        import os
        current = {x.launch_id: x for x in self.journal.load()}.get(r.launch_id)
        if current is None or current.cwd != r.cwd or os.path.realpath(checkout) != os.path.realpath(r.cwd):
            return _FINAL, "a release was asked for another checkout than this launch's: nothing was released"
        self.journal.remove(r.launch_id)
        return _REMOVED, ""

    def _inbox(self, snapshot: list[dict] | None) -> tuple[str, Any]:
        if snapshot is not None:
            node_release.publish(self.data_dir, snapshot)
        return _ASKED, node_release.take(self.data_dir)


def watch_from_start(groups: node_groups.Groups, data_dir: Any, records: list[Record], clock: Callable[[], float],
                     kill_grace: float) -> Restored | None:
    """The node's restore watch for the records `shimjournal.restore` installed HELD; None when there are none (a node
    with an empty journal does exactly what it did before C3-3: nothing is read, not even this boot's identity)."""
    if not records:
        return None
    from . import groupshim
    return Restored(groups, shimjournal.journal_for(data_dir), records, groupshim.boot_id(), clock, kill_grace,
                    data_dir=data_dir)
