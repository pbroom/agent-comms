"""(Ownership C3-3) Restore after restart: what a node does, after its start, with the supervised launches it found in
its journal. DESIGN_NOTES "Ownership C3-3: restore after restart (test-driven only)" has the state table.

At the node's start `shimjournal.restore` has already made every record a HELD reservation, before any work is
admitted (unchanged, R1). This module then PROVES each restored launch gone, or hands it to a person. The node's loop
(`step`, from `Node.tick`) DECIDES everything; workers only read, check and remove:

- a record of another boot (the machine restarted since its launch) is handed to a person at once, before anything is
  read: a reboot is no proof in this PR, whatever its marker says (R5);
- a record of this boot is WATCHED until the watch's deadline (the supervisor's own bound: its grace, repeated, plus a
  margin, counted from the loop's FIRST step, so the node's start-up work does not use it up): a READ worker checks its
  proof (shimlaunch `restart_proof`: the shim's restart attestation against the record's verifier) and answers, the
  launch read longest ago first (no launch starved while reads come back; NOT a promise that every launch is read
  before the deadline: with reads stalled in every slot, or a backlog beyond the readers, one may never be read, and is
  held at the deadline all the same, as UNREAD). A proof is applied
  only if the launch is still watched when the loop takes the answer: it AUTHORIZES the removal. An answer that comes
  after the deadline is ignored (the watch is over);
- the DEADLINE is the loop's own: at it every launch still watched is handed to a person (EXPIRED), whether or not any
  read has come back (a stalled read holds nothing but its own slot, and can no longer authorize anything);
- what the attestation protects against: accidents, and another launch's or another boot's marker. NOT against a
  hostile process of this user that can write the node's data directory: it can rewrite a record's verifiers and write
  a matching marker without the key (the same-user limit; tests/test_shim_restart.py pins it as a known limit);
- an AUTHORIZED removal (by a proof in time, or by a person's request that passed its check) is retried by an ACTION
  worker until it is durable (unlink, then the directory's sync; a retry after an unlink whose sync failed completes
  it), after the deadline too. Only then does the loop lift THAT record's token's fence, without waiting
  (`Groups.try_lift`; busy: asked again on the next step);
- anything else stays HELD, for a person, with a stated reason (`held`). NO timeout ever releases (R4); only a
  verified attestation in time, or a person's explicit release (`release_by_person`), does;
- the person's view and release are node-local files (node_release.py: `board node-held`, `board node-release`): the
  INBOX is two jobs, each one at a time, PUBLISH (the held view) and TAKE (the requests, which the loop hands to
  `release_by_person`), so a publish stalled on disk never stops the requests being read. A request is refused unless
  its launch is HANDED TO A PERSON (final): never while it is still being proved (independent review, S1), nor for a
  launch not held here (R6). And it must carry the RELEASE TOKEN of the launch's CURRENT final entry (fresh each time
  the launch becomes final, published in the held view, never sent to the hub; Sol's fifth review), so a request made
  while the launch was still being proved, against an earlier final entry, or left over, is refused whenever it is
  read. A request that passes is checked by an action worker against the WHOLE restored record (a
  replaced record, or one gone, is refused); passing, it is an authorized removal like any other. NOTHING shows that a
  person asked: any process of this user can write a request (node_release.py, the same-user limit).

Reads and actions have their own bounded worker pools (JOBS_MAX each), so stalled reads never hold up a person's
release. Nothing here signals, stops or probes any process (a record's pid and start time are diagnostic only, R6),
and it never logs (the node logs the transitions it reads from `held` and `by_person`).
"""
from __future__ import annotations

import hmac
import os
import queue
import secrets
import threading
from typing import Any, Callable

from . import node_groups, node_release, shimjournal, shimlaunch
from .shimjournal import Journal, Record

POLL_SECONDS = 1.0          # the watch's cadence on the node's clock
WATCH_MARGIN = 30.0         # added to the supervisor's own bound (KILL_ROUNDS x its grace)
KILL_ROUNDS = 3             # the shim's TERM, its KILL a grace later, and one more grace for the KILL to land
JOBS_MAX = 4                # outstanding jobs per pool (reads; actions): a stalled one holds only its own slot

# Why a restored launch is held, in a person's words (shimlaunch's RESTART_* for the proof's own answers).
WAITING = "waiting for its supervisor's proof"
EXPIRED = "its supervisor left no proof within {seconds:g} s of this node's start"
UNREAD = ("its supervisor's proof could not be read within {seconds:g} s of this node's start (its readers were busy "
          "or stalled)")
REBOOTED = "the machine restarted since this launch: a restart is not proof, so it waits for a person"
# (Supervisor review fixes, R8; area C N8) an unreadable boot identity is not a restart: said as what it is
BOOT_UNKNOWN = ("this machine's boot identity could not be read, so a restart since this launch cannot be ruled out: "
                "it waits for a person")
# (R8; area C N1) why a person's request was not acted on, shown in the held view and logged by the node
NOT_HELD_HERE = "the request named a launch this node does not hold"
STILL_PROVED = "the request came while the launch was still being proved: ask again once it is listed 'for a person'"
STALE_TOKEN = "the request's release token is not the launch's current one (made against an older view): ask again"
REMOVING = "its release is authorized; its record's removal is not durable yet (asked again)"
LIFTING = "its record is removed; its checkout is freed on the next pass"
ANOTHER_CHECKOUT = "a release was asked for another checkout than this launch's: nothing was released"
REPLACED = "the journal's record for this launch is not the one this node restored: nothing was released"
GONE = "this launch's record is no longer in the journal: nothing was released"
# (C3-2c-b-2) a dispatched run's record that names its hub attempt, on a node that cannot record its release for the hub
NO_OUTBOX = ("a supervised run's record whose release this node cannot record for the hub (no run outbox here): "
             "kept, and its checkout held, until a node with supervised runs starts")
REAPPEARED = ("this launch's record reappeared in the journal after this node removed it (an offline repair?): "
              "nothing was released")
# (The independent review of 6ba07fa, ruling 1d) ids only: the launch whose release is kept, and the hub attempt
COLLISION = ("another launch's release ({kept}) is kept in the run outbox for this launch's hub attempt {attempt}: "
             "nothing was released and neither is sent; a person deletes the entry that is wrong, then restarts the node")
# (Sol's review of 07fb81c, finding 1) the external state root could be read but not locked: its records are held
NOT_OWNED = ("this node does not own its supervision state's location (it cannot use its lock), so no proof is applied "
             "and no person's release is taken until that is fixed and the node restarted")

# Worker answers
_PROVED, _NO_PROOF, _BAD, _LEGACY = "proved", "no proof", "bad", "legacy"     # a read
_REMOVED, _ALLOWED, _REFUSED = "removed", "allowed", "refused"      # an action
_UNLINKED, _VOID = "unlinked", "void"   # a removal: unlinked but not synced yet; its authorization void (record changed)
_RETRY, _ASKED, _PUBLISHED = "retry", "asked", "published"
_PUBLISH, _TAKE = "\0publish", "\0take"     # the inbox's two jobs' keys (never a launch id)
_READ, _ACT = "read", "act"


class Restored:
    """The launches restored HELD at this node's start, until each is released (on its proof, or by a person) or held
    for a person. `step()` is the node loop's; everything that reads or writes a file is a worker's."""

    def __init__(self, groups: node_groups.Groups, journal: Journal, records: list[Record], boot: str | None,
                 clock: Callable[[], float], kill_grace: float, data_dir: Any = None, consumer: Any = None,
                 owned: bool = True):
        self.groups, self.journal, self.clock, self.boot = groups, journal, clock, boot
        # (Sol's review of 07fb81c, finding 1) False: the journal's root is not this node's (its lock could not be
        # taken). Every record is then a person's at once (NOT_OWNED), so none is ever watched and no proof is read;
        # but no release token is ever minted for one and no request is taken, so no removal is ever authorized: only
        # the view is published. (No consumer lock either: `watch_from_start`)
        self.owned = owned
        self.data_dir = data_dir                # the node's log directory (None: no person's files, as in some tests)
        # (Independent review, nit) the INBOX is two jobs, each one at a time: PUBLISH (the held view) and TAKE (the
        # person's requests), so a publish stalled on disk never stops the requests being read
        self._publish_busy = self._take_busy = False
        self._published: list[dict] | None = None   # the held view last written (None: never, or it failed)
        self._consumer = consumer               # (S5) the lock that says a node reads requests here (node_release)
        self.ignored: list[str] = []            # requests that named a launch not held for a person here (acted on nothing)
        self.by_person: dict[str, str] = {}     # (S4) released by a person's request: launch id -> its checkout
        self._person_ok: set[str] = set()       # its removal authorized by a person's request (not by a proof)
        self._last_read: dict[str, float] = {}  # (fair reads) launch id -> when its last read was started
        self.pending: dict[str, Record] = {r.launch_id: r for r in records}    # restored, not released
        self.final: dict[str, str] = {}         # launch id -> why it is handed to a person (no automatic release)
        self.waiting: set[str] = set()          # watched: a proof read in time authorizes its removal
        self.removing: set[str] = set()         # its removal AUTHORIZED: retried until durable
        self._unlinked: set[str] = set()        # removals that unlinked their record and owe only the sync
        self.lift_owed: set[str] = set()        # removed durably; its fence not lifted yet (the registry was busy)
        self.released: list[str] = []           # in the order they were released (for the node's log and tests)
        self.watch_seconds = KILL_ROUNDS * kill_grace + WATCH_MARGIN
        # (Independent review, nit) set at the FIRST step, not here: the node's start-up work (its recover, the first
        # hello) must not use up the window before anything is read
        self.deadline: float | None = None
        self._next_poll = float("-inf")
        self._jobs: set[tuple[str, str]] = set()    # (launch id, pool) outstanding: a stalled read never holds an action
        self._done: queue.SimpleQueue = queue.SimpleQueue()
        self._asked: dict[str, str] = {}        # launch id -> the checkout a person released it for (`release_by_person`)
        # (Sol's fifth review) launch id -> the RELEASE TOKEN of its current final entry: fresh each time it becomes
        # final, published in the held view, required in a person's request (`release_by_person`)
        self._tokens: dict[str, str] = {}
        # (Supervisor review fixes, R5 S2) launch id -> the last diagnostic of a proof that did not verify (a marker
        # half-written, or damaged): it stays WATCHED, read again, until the deadline, where it is handed to a person
        # with this diagnostic
        self._last_bad: dict[str, str] = {}
        # (R8; area C N1) requests not acted on: (launch id, why), for the node to log (drained by it), and the last
        # one per held launch, shown in the held view
        self.refusals: list[tuple[str, str]] = []
        self._refusal: dict[str, str] = {}
        # (R2, R5 S1) what the node's status adds to the person's view: its live held checkouts and a closed admission
        self.extra: dict = {"checkouts": [], "closed": None}
        # (C3-2c-b-2, item 4) the node's run outbox, set by the node (with its seam) after this watch is made: a record
        # that names a HUB attempt (version 4) gets its disposition PREPARED before its removal and made SENDABLE once
        # the removal is durable, on this watch's own worker (one attempt's writes one at a time)
        self.outbox: Any = None
        for lid, r in self.pending.items():
            if not owned:
                self._finalize(lid, NOT_OWNED)
            elif boot is None:
                self._finalize(lid, BOOT_UNKNOWN)   # (R8: never watched, as a restart could not be ruled out)
            elif r.boot != boot:
                self._finalize(lid, REBOOTED)   # (R5: decided here, before any read; never watched)
            else:
                self.waiting.add(lid)

    def _finalize(self, lid: str, why: str) -> None:
        """The launch is handed to a person, for `why`: watched no more, and a FRESH release token minted for this final
        entry (a request made against any earlier state of it, or none, no longer matches)."""
        self.final[lid] = why
        self.waiting.discard(lid)
        self._tokens[lid] = secrets.token_hex(16)

    def token_of(self, launch_id: str) -> str | None:
        """The release token of the launch's current final entry (None: not final, or not held here, or not owned)."""
        if (self.owned and launch_id in self.final and launch_id not in self.removing
                and launch_id not in self.lift_owed):
            return self._tokens.get(launch_id)
        return None

    # ------------------------------------------------------------ the node's loop

    def step(self) -> None:
        """(The node's loop: never waits, never reads a file.) Completions applied (each only if its launch is still
        eligible), the deadline applied, owed lifts retried, and the jobs that are due handed to workers."""
        if self.deadline is None:
            self.deadline = self.clock() + self.watch_seconds
        while True:
            try:
                lid, pool, kind, why = self._done.get_nowait()
            except queue.Empty:
                break
            if lid == _PUBLISH:
                self._publish_busy = False
                if kind != _PUBLISHED:
                    self._published = None      # (the view not written: written again on the next pass)
                continue
            if lid == _TAKE:
                self._take_busy = False
                requests, fd = why if kind == _ASKED else ((), None)
                if fd is not None:
                    self._consumer = fd     # (R8; area C N4: the consumer lock, taken on a retry)
                for launch, checkout, token in requests:
                    refused = self._refused(launch, token)
                    if refused is not None or not self.release_by_person(launch, checkout, token):
                        self.ignored.append(launch)
                        refused = refused or STALE_TOKEN
                        self.refusals.append((launch, refused))
                        if launch in self.pending:
                            self._refusal[launch] = refused
                    else:
                        self._refusal.pop(launch, None)
                continue
            self._jobs.discard((lid, pool))
            if lid not in self.pending:
                continue        # (a stale completion: that launch was already settled here)
            self._apply(lid, kind, why)
        if self.clock() >= self.deadline:
            for lid in list(self.waiting):      # (the loop's own deadline: no read needs to have come back)
                # (Sol's fifth review) one never read (its readers busy or stalled) says so; HELD either way.
                # (Review fixes, R5 S2) one whose proof never verified keeps its last diagnostic
                self._finalize(lid, self._last_bad.get(lid) or (
                    EXPIRED if lid in self._last_read else UNREAD).format(seconds=self.watch_seconds))
        for lid in list(self.lift_owed):
            r = self.pending[lid]
            if self.groups.try_lift(r.token) == node_groups.Groups.BUSY:
                continue        # (asked again on the next step; the record is gone, the fence still holds)
            self.lift_owed.discard(lid)
            self.final.pop(lid, None)
            self._tokens.pop(lid, None)
            self._asked.pop(lid, None)
            if lid in self._person_ok:
                self.by_person[lid] = r.cwd     # (S4: the node logs it as a person's release)
            del self.pending[lid]
            self.released.append(lid)
        now = self.clock()
        if now < self._next_poll:
            return
        self._next_poll = now + POLL_SECONDS
        for lid, r in list(self.pending.items()):       # actions: authorized removals, then persons' requests
            if (lid, _ACT) in self._jobs or lid in self.lift_owed:
                continue
            if lid in self.removing:
                self._start(lid, _ACT, lambda r=r, u=lid in self._unlinked: self._remove(r, u))
            elif lid in self._asked:
                self._start(lid, _ACT, lambda r=r, cwd=self._asked[lid]: self._person(r, cwd))
        # Reads, in their own pool, FAIRLY (the Codex review's finding): the launch read longest ago (or never) first,
        # so no launch is starved while reads come back. NOT a promise that every launch is read before the deadline
        # (Sol's fifth review): with reads stalled in every slot, or more launches than JOBS_MAX x the polls in the
        # window, some may never be read; at the deadline those are HELD for a person all the same (UNREAD)
        due = [lid for lid in self.pending
               if lid in self.waiting and (lid, _READ) not in self._jobs and lid not in self.removing]
        for lid in sorted(due, key=lambda x: self._last_read.get(x, float("-inf"))):
            r = self.pending[lid]
            if self._start(lid, _READ, lambda r=r: self._check(r)):
                self._last_read[lid] = now
        if self.data_dir is None:
            return
        view = {"held": self.held(), "checkouts": list(self.extra.get("checkouts") or []),
                "closed": self.extra.get("closed")}
        if not self._publish_busy and view != self._published:
            self._published, self._publish_busy = view, True
            self._start(_PUBLISH, None, lambda: self._publish(view))
        if self.owned and not self._take_busy and self.pending:
            # (R8; area C N4; Sol 4) without the consumer lock the job only tries to take it again: a watch without it
            # never takes requests
            self._take_busy = True
            need = self._consumer is None
            self._start(_TAKE, None, lambda: self._take(need))
        if (not self.pending and not self._publish_busy and self._published is not None
                and self._published["held"] == [] and self._consumer is not None):
            # (S5) nothing is held any more and the empty view is written: this node reads no more requests, and says
            # so (`board node-release` refuses to leave a request nothing would read)
            node_release.let_go(self._consumer)
            self._consumer = None

    def _apply(self, lid: str, kind: str, why: Any) -> None:
        if kind == _PROVED:
            # A proof AUTHORIZES the removal only while the launch is watched: not after the deadline (expired, or
            # about to be in this step), not once it is a person's
            if lid in self.waiting and self.clock() < self.deadline:
                self.waiting.discard(lid)
                self.removing.add(lid)
        elif kind == _BAD:
            # (Supervisor review fixes, R5 S2) a proof that does not verify (half-written while the supervisor writes
            # it, or damaged) is NO PROOF YET: read again until the deadline, its last diagnostic kept for then
            if lid in self.waiting:
                self._last_bad[lid] = why
        elif kind == _LEGACY:
            if lid in self.waiting:
                self._finalize(lid, why)
        elif kind == _ALLOWED:
            if self._asked.pop(lid, None) is not None:
                self.waiting.discard(lid)
                self.removing.add(lid)
                self._person_ok.add(lid)
        elif kind == _REFUSED:
            if self._asked.pop(lid, None) is not None and lid not in self.removing:
                self._finalize(lid, why)    # (a person's request that failed its check: not asked again; a new token)
        elif kind == _REMOVED:
            if lid in self.removing:
                self.removing.discard(lid)
                self._unlinked.discard(lid)
                self.lift_owed.add(lid)
        elif kind == _UNLINKED:
            if lid in self.removing:
                self._unlinked.add(lid)     # (this removal unlinked it: its retry only syncs)
        elif kind == _VOID:
            if lid in self.removing:
                self.removing.discard(lid)
                self._unlinked.discard(lid)
                self._finalize(lid, why)    # (the record changed under the authorization: a person's, fence kept)
        # (_NO_PROOF: watched on, until the deadline; _RETRY: asked again on the next poll, the fence kept)

    def held(self) -> list[dict]:
        """Every restored launch not released yet, with why: for the node's status and the hub (a person's view). The
        shim's pid is diagnostic only (it may have been reused): nothing here acts on it."""
        def reason(lid: str) -> str:
            if lid in self.lift_owed:
                return LIFTING
            if lid in self.removing:
                return REMOVING
            if lid in self.waiting and lid in self._last_bad:
                return f"{WAITING} (its last read: {self._last_bad[lid]})"
            return self.final.get(lid, WAITING)
        # (C3-2c-a) a dispatched run's record says its run (only then: a session's entry is as before)
        return [{"launch": lid, "checkout": r.cwd, "session": r.session, "reason": reason(lid),
                 "final": lid in self.final and lid not in self.removing and lid not in self.lift_owed,
                 "shim_pid": r.shim_pid, "release_token": self.token_of(lid), "request": self._refusal.get(lid)}
                | ({"run": r.run} if r.run is not None else {})
                for lid, r in sorted(self.pending.items())]

    def held_runs(self) -> set[str]:
        """(C3-2c-a) The dispatched runs whose restored attempt is not released yet (memory only; a copy)."""
        return {r.run for r in list(self.pending.values()) if r.run is not None}

    def _refused(self, launch_id: str, token: Any) -> str | None:
        """(R8; area C N1) Why a person's request will not be acted on, or None (then `release_by_person` decides)."""
        if launch_id not in self.pending:
            return NOT_HELD_HERE
        if launch_id not in self.final:
            return STILL_PROVED
        return None

    def release_by_person(self, launch_id: str, checkout: str, token: Any = None) -> bool:
        """(R4) A person's explicit release of ONE restored launch, for the checkout they name, after they verified
        its process group is gone: asked here, then checked by a worker against the whole restored record and the
        checkout, and, passing, an authorized removal (`step` lifts the fence of this launch's token only, once the
        removal is durable).

        (Independent review, S1) Only for a launch HANDED TO A PERSON (final): while it is still being proved (watched:
        its supervisor may still be stopping its processes) the request is REFUSED (False), as it is for a launch not
        held here. Nothing here checks who asked: the request comes from a file a process of this user can write (the
        same-user limit, node_release.py).

        (Sol's fifth review) And only with the RELEASE TOKEN of the launch's CURRENT final entry (`token_of`, published
        in the held view since it became final): a request made while it was still being proved, or against an earlier
        final entry, or left over, carries no such token and is refused, whenever it is read."""
        current = self.token_of(launch_id)
        if (launch_id not in self.pending or launch_id not in self.final or current is None
                or not isinstance(token, str) or not hmac.compare_digest(token, current)):
            return False
        if launch_id not in self.removing and launch_id not in self.lift_owed:
            self._asked[launch_id] = checkout
            self._next_poll = float("-inf")
        return True

    # ------------------------------------------------------------ the workers

    def _start(self, lid: str, pool: str | None, job: Callable[[], tuple[str, Any]]) -> bool:
        """A job on its own daemon thread; True if it was started (False: its pool is full, or no thread could be
        made, and nothing stays reserved)."""
        if pool is not None:
            if sum(1 for _, p in self._jobs if p == pool) >= JOBS_MAX:
                return False
            self._jobs.add((lid, pool))

        def run() -> None:
            try:
                kind, why = job()
            except Exception:
                kind, why = _RETRY, None
            self._done.put((lid, pool, kind, why))
        try:
            threading.Thread(target=run, name="supervised-restore", daemon=True).start()
        except Exception:
            # (Sol's second review, finding 2) No thread, so no completion will ever free what was reserved: undone
            # here, and the job is asked again on the next poll (the fence kept meanwhile)
            if pool is not None:
                self._jobs.discard((lid, pool))
            elif lid == _PUBLISH:
                self._publish_busy, self._published = False, None
            elif lid == _TAKE:
                self._take_busy = False
            return False
        return True

    def _check(self, r: Record) -> tuple[str, Any]:
        outcome, why = shimlaunch.restart_proof(r)
        if outcome is not None:
            return _PROVED, outcome
        if why == shimlaunch.RESTART_LEGACY:
            return _LEGACY, why     # (the RECORD has no verifier: no marker can ever prove it; a person's at once)
        return (_NO_PROOF, why) if why == shimlaunch.RESTART_NO_PROOF else (_BAD, why)

    def _remove(self, r: Record, unlinked: bool) -> tuple[str, Any]:
        """(C3-2c-b-2, item 4; B8) A record naming a hub attempt: its disposition (released, by its proof or a person; no
        exit code after a restart, said as unknown: B9) PREPARED and durable first (a failure raises: nothing removed,
        retried); then the removal; then, ONLY on a confirmed durable removal (`_REMOVED`, after `_durable`), sendable.
        A disposition that could not be made sendable stays prepared: the node's `resume` does it once this launch is
        no longer held here."""
        from . import run_outbox
        d = None
        if r.hub_attempt is not None and self.outbox is None:
            # (Sol's review of 7dc7ffd, finding 2) the record is the only durable link to its hub attempt: with no outbox
            # here (no seam) its release could not be recorded for the hub, so it is NOT removed: record and fence kept,
            # a person's, until a node that can record it starts
            return _VOID, NO_OUTBOX
        if self.outbox is not None and r.hub_attempt is not None and r.run is not None:
            d = run_outbox.Disposition(run_id=r.run, hub_attempt=r.hub_attempt, launch_id=r.launch_id,
                                       by=run_outbox.BY_PERSON if r.launch_id in self._person_ok
                                       else run_outbox.BY_PROOF, cwd=run_outbox.storable_cwd(r.cwd))
        # (Sol's check of 17814fa) prepared only once THIS worker has seen the record it restored, right before its OWN
        # unlink (a record gone by another hand, or replaced, gets no disposition at all)
        # (Sol's check of 164459f) with `rearm`: this read of the very record is a FRESH authorization, so a disposition
        # an earlier refused removal VOIDED (the record back since, restored again and proved) is prepared again
        try:
            kind, why = self._remove_record(r, unlinked,
                                            (lambda: self.outbox.prepare(d, rearm=True)) if d is not None else None)
        except run_outbox.Collision as e:
            # (The independent review of 6ba07fa, ruling 1d) another launch's disposition is kept for this very hub
            # attempt: nothing written, nothing removed, and the other entry is NEVER voided or sent as this one's.
            # A person's (final: no retry), its record and fence kept, said once (the node says a final hold once)
            return _VOID, COLLISION.format(kept=e.kept_launch, attempt=e.hub_attempt)
        if d is not None and kind == _REMOVED:
            try:
                self.outbox.release(d, lambda: run_outbox.RECORD_REMOVED)
            except Exception:
                pass
        elif d is not None and kind == _VOID:
            # (Sol's check of 17814fa) its removal refused after the disposition was prepared (gone between the read and
            # the unlink by another hand, or back after it): VOIDED, durably, so no later `resume` takes the record's
            # absence for this node's own removal. A failure raises: the job is retried, and voids it then
            self.outbox.void(d.hub_attempt)
        return kind, why

    def _remove_record(self, r: Record, unlinked: bool, before_unlink: Callable[[], Any] | None = None
                       ) -> tuple[str, Any]:
        """(Sol's second review, finding 1) The removal checks the EXACT restored record at its own boundary: the
        journal's record for this launch must still be the one restored (every field), else nothing is removed and the
        authorization is void (a replaced record: REPLACED). A record that is no longer there is a sync-only retry only
        when THIS removal already unlinked it (`unlinked`, from its earlier attempt); otherwise GONE. (What remains is
        the window between this read and the unlink, open to a same-user writer: the same-user limit.) (Sol's third
        review) `unlinked` is recorded only from THIS worker's own unlink (`SyncFailed.unlinked`), and the sync-only
        retry never unlinks: a record that reappeared is refused. (Sol's fourth review) Both paths check again for a
        reappeared record after their sync (`_durable`) before they report the removal."""
        current = self.journal.get(r.launch_id)     # (review fixes, R8: this launch's record alone)
        if unlinked:
            # (Sol's third review) The sync-only retry: this removal's own unlink succeeded earlier. A record there now
            # REAPPEARED (an offline repair put it back): refused, never unlinked again, a person's
            if current is not None:
                return _VOID, REAPPEARED
            self.journal.remove(r.launch_id, unlink=False)      # (the directory's sync only)
            return self._durable(r)
        if current is None:
            return _VOID, GONE
        if current != r:
            return _VOID, REPLACED
        if before_unlink is not None:
            before_unlink()     # (C3-2c-b-2: the disposition prepared, durable, before this worker's own unlink)
            # (Sol's check of 164459f) that write synced; the record is read AGAIN, so the last identity check stays
            # adjacent to the unlink (a replacement during the write is refused, never unlinked)
            current = self.journal.get(r.launch_id)
            if current is None:
                return _VOID, GONE
            if current != r:
                return _VOID, REPLACED
        try:
            did = self.journal.remove(r.launch_id)  # (unlink, then the directory's sync)
        except shimjournal.SyncFailed as e:
            if e.unlinked:
                return _UNLINKED, None          # (THIS call's unlink succeeded, its sync failed: the retry syncs only)
            raise
        if not did:
            return _VOID, GONE      # (gone between the read and the unlink, by someone else: nothing lifted)
        return self._durable(r)

    def _durable(self, r: Record) -> tuple[str, Any]:
        """(Sol's fourth review) After the sync, on the worker, before the completion is reported: nothing may be back at
        the record's path. A record restored while the sync waited (an operator's repair) is REAPPEARED: the fence is
        kept and the launch is a person's. `exists` answers True on any doubt. (The loop lifts only after this; the window
        between this check and the lift stays open to a same-user writer: the same-user limit.)"""
        if self.journal.exists(r.launch_id):
            return _VOID, REAPPEARED
        return _REMOVED, None

    def _person(self, r: Record, checkout: str) -> tuple[str, Any]:
        current = self.journal.get(r.launch_id)     # (review fixes, R8: this launch's record alone)
        if current is None:
            return _REFUSED, GONE
        if current != r:
            return _REFUSED, REPLACED       # (every field: the token, keys, boot, marker, verifiers, session, pids)
        if os.path.realpath(checkout) != os.path.realpath(r.cwd):
            return _REFUSED, ANOTHER_CHECKOUT
        return _ALLOWED, None

    def _publish(self, view: dict) -> tuple[str, Any]:
        node_release.publish(self.data_dir, view["held"], checkouts=view["checkouts"], closed=view["closed"])
        return _PUBLISHED, None

    def _take(self, need_consumer: bool = False) -> tuple[str, Any]:
        """The person's requests, and (R8; area C N4) the consumer lock first when the watch has none: without it,
        nothing is taken."""
        fd = None
        if need_consumer:
            fd = node_release.hold(self.data_dir)
            if fd is None:
                return _ASKED, ((), None)
        return _ASKED, (node_release.take(self.data_dir), fd)


def watch_from_start(groups: node_groups.Groups, data_dir: Any, records: list[Record], clock: Callable[[], float],
                     kill_grace: float, journal_dir: Any = None, owned: bool = True) -> Restored | None:
    """The node's restore watch for the records `shimjournal.restore` installed HELD; None when there are none (a node
    with an empty journal reads nothing more, not even this boot's identity).

    (Independent review, S5) First, whatever an earlier node process left of the person's files is cleared: its held
    view (which no longer says anything true) and its unread requests (made against that view). Nothing is created
    when there was nothing. Then, with records, the node takes the CONSUMER lock that tells `board node-release` a node
    reads requests here (held until nothing is held any more), and the watch publishes the fresh view on its first
    pass. (Supervisor review fixes, R3) `journal_dir`: the root the journal was restored from (supervisor_state's one
    location); the person's files stay in the data directory, where `board node-held` reads them.

    (Sol's review of 07fb81c, finding 1) `owned` False: that root's lock could not be taken (supervisor_state's
    `root_owned`). The records stay reserved and the view is published, but nothing proves or releases them here: no
    consumer lock is taken (so `board node-release` refuses), no proof is read, no request taken."""
    node_release.reset(data_dir)
    if not records:
        return None
    from . import groupshim
    return Restored(groups, shimjournal.journal_for(data_dir if journal_dir is None else journal_dir), records,
                    groupshim.boot_id() if owned else None, clock, kill_grace, data_dir=data_dir,
                    consumer=node_release.hold(data_dir) if owned else None, owned=owned)
