"""(Delivery D2b) The node's session reports through the report journal (report_journal.py), when
`[dispatch.sessions] report_journal = true`. node_sessions.SessionRunner imports this module only then, at its start;
with the switch off nothing here (or in report_journal) is imported or runs, and the runner's report path is main's.
DESIGN_NOTES_DELIVERY.md, "Delivery D2b", has the rules.

The runner keeps its report queue, `pending`, as main does: here it is the in-memory MIRROR of what the journal holds
for each session (and what is staged for it), in order, so every check main makes on it (the LOST detection of a
reconciliation, a cancel, an end, `active`, a checkpoint waiting behind earlier reports) sees what is durable.

Publication (W2). An event is staged under the runner lock where main put it into `pending` (`add`, reached through
`_put`/`_add`), and its SOURCE (the host's outbox, the watchdog's lanes) is NOT acknowledged then: `deliver` walks the
sources in main's order without taking anything from them. `publish`, outside the runner lock, commits the staged
events to the journal (file and directory synced), then, under the lock, acknowledges each source by the event's
identity. Until then the session is fenced (`fenced`, asked by the host before it writes a turn: the runner's
`turn_gate`): a terminal event the host published, still in its source or staged from it, holds the START of the
session's next turn, wherever the host is about to start it (also from its own inbox inside `tick`); never a turn
already being written or in flight, nor for an end the runner made itself. A commit that fails leaves the event in
its source and the session fenced, and says so.

Sending (W4, W5). Worker threads (SEND_WORKERS) claim sessions from the journal, one report in flight per session,
and POST its exact stored bytes; the loop's pass never waits on a POST. `send_by` and the hub's capability are
checked immediately before each POST. Only while a listing has said what the hub takes (`features_known`); a hub that
no longer names report ids pauses every keyed report (the journal's `takes_ids`). A replayed answer renews the node
loop's contact from the request's send time and nothing else (no steer acknowledgement); an applied or stale one is
an acknowledgement as on main (`_ack_report`). 429, 409, 5xx and timeouts are the journal's, per session.

No exception text and no payload is ever logged here: an exception's type, a status code, a session id at most.
"""
from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from . import hostlog
from . import report_journal as rj

log = logging.getLogger("agent_comms.report_delivery")

SEND_WORKERS = 4            # reports in flight at once, across sessions (one per session: the journal's claims)
SEND_TIMEOUT = 30.0         # one POST, from connect to answer
FINAL_SECONDS = 10.0        # shutdown's bound on its last commit and send pass (W6): a wedged disk or hub holds it no more
IDLE_WAIT = 1.0             # a worker with nothing due looks again at most this late (`wake` brings it sooner)
PUBLISHERS = 4              # (review, finding 2) commits at once, across sessions (one per session)
COMMIT_RETRY_SECONDS = 1.0  # a publisher tries a session's failed commit again no sooner
STATUS_FILE = "report-journal-status.json"      # the journal's view, for a person (W6), in the node's log directory
TERMINAL = frozenset({"turn_ended"})            # what fences its session's next turn until it is durable
SYNTH_GEN = 2 ** 53         # the incarnation part of a key for an event the runner made itself (no host identity)
# (Review, finding 6) the hub's code for a keyed report of a session it does not host (hosted.ReportSessionUnknown),
# named here so the node never imports the hub's module
UNKNOWN_SESSION_CODE = "report_session_unknown"
SAID_MAX = 1024              # (independent review nit 4) the said-once memory's bound


def _end_key(e: dict) -> tuple | None:
    """(Third review, finding 2) What the reconciliation would make again if it missed it: a turn's end (by its
    message), or the session's `ended`."""
    if e.get("kind") == "turn_ended" and type(e.get("message")) is int:
        return ("turn_ended", e["message"])
    if e.get("kind") == "ended":
        return ("ended",)
    return None


@dataclass
class _Staged:
    sid: str
    event: dict                 # the runner's own dict, also in `pending` (the mirror): identity matters
    key: tuple                  # (incarnation, publication sequence) for the journal
    source: Any = None          # the HostEvent it came from (None: one the runner made), acknowledged after commit
    committed: bool = False


class Delivery:
    def __init__(self, runner):
        self.r = runner
        self.wall = time.time       # the journal's clock (wall seconds: retry ages are persisted); a test may set it
        # (Sol's plan check, item 5) an unusable journal stops the node's sessions loudly at start, never a silent
        # switch to main's sending: JournalUnreadable (its reason: no payload) goes to the caller
        # (The owner's decision of 2026-11-30) `[dispatch.sessions] report_retry`, read once here at the node's start
        # and held by the journal alone: the journal decides what is due and each send's deadline (`send_by`); the
        # sender only checks that deadline and what the journal offers
        self.journal = rj.journal_for(runner.log_dir, clock=lambda: self.wall(),
                                      retry=getattr(runner.config.sessions, "report_retry", rj.RETRY_KEEP))
        self.staged: list[_Staged] = []         # under the runner lock
        self.synth = 0
        self._source = None                     # the source of the event `_put` is taking now (deliver)
        self.wake = threading.Event()
        self.workers: list[threading.Thread] = []
        # (Review, finding 2) publication off the listing path: publisher threads, one session's commit at a time
        self.publishers: list[threading.Thread] = []
        self.pub_wake = threading.Event()
        self._committing: set[str] = set()      # sessions a commit is under way for (under the runner lock)
        self._retry_at: dict[str, float] = {}   # session -> when its failed commit is tried again (publishers)
        # (Sol's review of 0876d81) session -> the keys of its commits that raised since its last one that returned:
        # the journal may hold them (renamed, sync owed); under the runner lock
        self._raised: dict[str, set] = {}
        # session -> (the status its report out carries, its seq): for `reported`. (The Codex review bot; independent
        # review nit 4) By SESSION, not report id: a fallback rung is the same report under a new id, and a session
        # has one report out at a time; the entry goes when that report is cleared or quarantined
        self.status_of: dict[str, tuple] = {}
        # (Sol's review of 32236f0, finding 1) session -> (its report out's seq, its body as FIRST built): its mode rungs
        # go under new ids with less in them, and its rung without `supervised` starts again from this (`_unreduced`)
        self.origin: dict[str, tuple] = {}
        self.asked: dict[str, int] = {}         # report id -> the features generation its 422 asked the hub again in
        self.waiting: dict[str, int] = {}       # session -> the generation a newer listing must pass (finding 5)
        self._said: dict = {}                   # (session, what) said once: a failure, a quarantine, an expiry
        self._said_lock = threading.Lock()
        # (Review, finding 4) one stamp at a time across the workers (the runner's `seq` and its file, written through
        # one fixed temporary path), and one status-file write at a time; never a lock the watchdog takes
        self._stamp_lock = threading.Lock()
        self._status_lock = threading.Lock()
        # (Second review of 612f9dd, finding 4) with the threads running, the status file is written by a thread of
        # its own, woken by the senders: a stalled status write never parks a sender
        self.status_thread: threading.Thread | None = None
        self.status_wake = threading.Event()
        # (Review, finding 3) session -> [its completion lock, holders and waiters]: a session's send, from its claim
        # through the runner's updates after its answer (`_after`), is one at a time; an entry only while in use
        self._guards: dict[str, list] = {}
        self._guards_lock = threading.Lock()
        # (Third review, finding 1) recovery evidence: the host's state file keeps the `turn` of an end the host
        # published that is not yet durable (`unsettled`); session -> that message, until its end is committed
        self._unsettled: dict[str, int] = {}
        runner.host.unsettled = self.unsettled
        # (Third review, finding 2) completion evidence: session -> {an end the hub took: when its answer came here},
        # until a listing fetched after that is in: one fetched before may have been built before the hub took it
        self.taken: dict[str, dict[tuple, float]] = {}
        self._last_view: Any = None
        self._restore()
        # (Delivery end to end, F1) a person's view of the held reports and their discard requests (report_held.py):
        # what an earlier node process left is removed, and this process reads requests from now on (its consumer
        # lock). Only here: with the switch off this module is never imported, so none of it exists.
        from . import report_held
        self._held_mod = report_held
        report_held.reset(runner.log_dir)
        self._consumer = report_held.hold(runner.log_dir)
        self._last_held: Any = None
        self._persons_lock = threading.Lock()

    # -------------------------------------------------------- W1: what is durable, seen first

    def _restore(self) -> None:
        """Every event the journal holds, into the runner's `pending` (the mirror) before `recover()` and before any
        listing is reconciled: a turn whose end is durable here is never reported LOST by the reconciliation."""
        for sid, events in self.journal.pending():
            for e in events:
                self.r.pending.append((sid, e))

    # -------------------------------------------------------- W2: publication

    def add(self, sid: str, event: dict, ident: tuple | None) -> None:
        """(Under the runner lock; `_add`) As main: an event of a session the hub no longer lists goes nowhere (its
        receipt taken). Else it joins `pending` (with main's receipt, `_commit`) and is staged for the journal."""
        r = self.r
        if sid in r.dropped:
            if ident is not None:
                r.receipts.add(ident)
            return
        if (ident is not None and len(ident) == 3 and type(ident[1]) is int and ident[1] >= 0
                and type(ident[2]) is int and ident[2] >= 0):
            key = (ident[1], ident[2])
        else:
            self.synth += 1
            key = (SYNTH_GEN, self.synth)
        staged = _Staged(sid, event, key, self._source)
        r._commit(ident, lambda: (r.pending.append((sid, event)), self.staged.append(staged)),
                  lambda: (r.pending.pop(), self.staged.pop()))

    def deliver(self, late: bool) -> None:
        """(Under the runner lock; `_deliver`) Main's handoff ORDER over every source (the host's outbox, the
        watchdog's `watched_steer` and, `late`, its `watched`; the A1 promotion of an earlier same-incarnation
        watched event before an `ended` while `watched` waits), on copies: each event is put (`_put`, by its
        identity: one already taken is not taken again) and stays in its source until `publish` has made it
        durable. An event that is not staged (a checkpoint, a dropped session's) is let go of at once, as on main."""
        r = self.r
        self._prune_taken()     # (finding 2: each pass, before its listing is reconciled; the memory stays bounded)
        outbox = list(r.host._outbox.current())
        ws, w = list(r.watched_steer), list(r.watched)
        while True:
            heads = []
            if outbox:
                heads.append((outbox[0].ident[2], 0, outbox[0]))
            if ws:
                heads.append((ws[0].ident[2] if ws[0].ident else 0, 1, ws[0]))
            if late and w:
                heads.append((w[0].ident[2] if w[0].ident else 0, 2, w[0]))
            if not heads:
                return
            _, src, e = min(heads, key=lambda h: (h[0], h[1]))
            at = None
            if not late and e.kind == "ended" and e.ident is not None:
                at = next((i for i, x in enumerate(w) if x.ident is not None
                           and x.ident[:2] == e.ident[:2] and x.ident[2] < e.ident[2]), None)
                if at is not None:
                    src, e = 3, w[at]
            if src == 0:
                outbox.pop(0)
            elif src == 1:
                ws.pop(0)
            elif src == 2:
                w.pop(0)
            else:
                w.pop(at)
            self._take(e)

    def _take(self, e) -> None:
        r = self.r
        if e.ident is not None and e.ident in r.receipts:
            return      # (staged already: it waits in its source for its commit)
        before = len(self.staged)
        self._source = e
        try:
            r._put(e)
        finally:
            self._source = None
        if len(self.staged) > before and self.staged[-1].source is e:
            return      # staged: acknowledged once durable
        self._let_go(e)

    def _let_go(self, e) -> None:
        """(Under the runner lock) The source's half of a handoff, by identity, then the receipt forgotten."""
        r = self.r
        if e.ident is not None:
            r.host.ack(e)
        for lane in (r.watched_steer, r.watched):
            for i, x in enumerate(lane):
                if x is e:
                    del lane[i]
                    break
        if e.ident is not None:
            r.receipts.discard(e.ident)

    def publish(self) -> bool:
        """(Outside the runner lock) The staged events into the journal, per session and in order: each session's
        commit returns once its file and directory are synced. Then, under the lock, each committed event's source
        is acknowledged by its identity (the incarnation it was published in is the one acknowledged: an event of a
        session opened again since was never the new one's). A session whose commit fails keeps its events staged
        and in their sources (fenced), said once; its later events wait behind it; the others go on. True: nothing is
        left staged. (Review, finding 2) Inline: a node driven pass by pass, and shutdown's last pass; with the
        publisher threads running (`start`), the loop only wakes them (`flush`), and each session's commit is its
        own unit (`_pick`, `_commit_one`), never waited for by another session's."""
        r = self.r
        seen: set[str] = set()
        while True:
            with hostlog.BOUNDARY, r.lock:
                picked = self._pick(exclude=seen, now=None)
            if picked is None:
                break
            seen.add(picked[0])
            self._commit_one(*picked)
        with hostlog.BOUNDARY, r.lock:
            return not self.staged

    def _pick(self, exclude=(), now: float | None = None) -> tuple[str, list] | None:
        """(Under the runner lock; finding 2) The next session to commit: its staged events not yet committed, in
        order, the session marked as being committed (one commit per session at a time). Never one being committed
        by another thread, nor (`now` given: a publisher thread) one whose last commit failed less than
        COMMIT_RETRY_SECONDS ago."""
        for s in self.staged:
            if (s.committed or s.sid in self._committing or s.sid in exclude
                    or (now is not None and self._retry_at.get(s.sid, 0.0) > now)):
                continue
            items = [x for x in self.staged if x.sid == s.sid and not x.committed]
            self._committing.add(s.sid)
            return s.sid, items
        return None

    def _commit_one(self, sid: str, items: list) -> bool:
        """(Outside the runner lock) One session's staged events into the journal; then, under the lock, their
        sources let go (or, failing, the session waits and is said)."""
        r, ok, stored = self.r, False, []
        try:
            stored = self.journal.commit(sid, [(s.key[0], s.key[1], s.event) for s in items])
            ok = True
        except (OSError, rj.JournalFull, rj.SessionBlocked, ValueError) as e:
            self._say(sid, ("commit", type(e).__name__), logging.WARNING,
                      "session %s: its report could not be made durable here (%s); the session waits for it", sid,
                      type(e).__name__)
        finally:
            with hostlog.BOUNDARY, r.lock:
                self._committing.discard(sid)
                if ok:
                    for s in items:
                        s.committed = True
                        if s.source is not None:
                            self._let_go(s.source)
                        if (s.event.get("kind") in TERMINAL
                                and self._unsettled.get(sid, -1) == s.event.get("message")):
                            del self._unsettled[sid]    # (third review, finding 1: durable; the evidence may go)
                    # (Independent review nit 5) an item the journal did not store now leaves the mirror, by its own
                    # identity, when it is a REPEAT of a key committed before: the mirror never keeps what the journal
                    # does not. (Sol's review of 0876d81) Not when the key was this item's own, in a commit of this
                    # session that raised (its file renamed into place, its directory sync failed: the journal holds
                    # it, its sync owed, and the retry that pays it says False): that False is the journal's copy of
                    # THIS event, and its mirror entry is its only one
                    own = self._raised.pop(sid, set())
                    repeats = [s.event for s, new in zip(items, stored) if new is False and s.key not in own]
                    if repeats:
                        r.pending = [p for p in r.pending if not any(p[1] is e for e in repeats)]
                    self.staged = [s for s in self.staged if not s.committed]
                    self._retry_at.pop(sid, None)
                else:
                    self._retry_at[sid] = time.monotonic() + COMMIT_RETRY_SECONDS
                    # (whatever raised, the write may have been installed: these keys may be the journal's now)
                    self._raised.setdefault(sid, set()).update(s.key for s in items)
        return ok

    def _publish_work(self) -> None:
        """(Finding 2) A publisher thread: commits one session at a time, off the loop (a stalled sync holds this
        thread and that session only), and pays the journal's owed syncs when nothing is staged."""
        r = self.r
        with hostlog.enqueue_only():
            while not r.stopping.is_set():
                with hostlog.BOUNDARY, r.lock:
                    picked = self._pick(now=time.monotonic())
                if picked is None:
                    self.journal.repair()
                    self.pub_wake.wait(IDLE_WAIT)
                    self.pub_wake.clear()
                    continue
                if self._commit_one(*picked):
                    self.wake.set()

    def fenced(self, s) -> bool:
        """(The host's `turn_gate` and the hand-over, under the runner lock) The START of the session's next turn
        waits while an end the HOST published is not yet durable: still in the host's outbox or a watchdog lane (of
        its current incarnation; they are acknowledged only after the commit), or staged from one of them.
        (Independent review of 1bc377a, blocker 1) Nothing else is fenced:
        - a turn already being written, or in flight (the gate is asked again before every write of a turn and by
          the steer gate): it started only once the end before it was durable, so the fence has nothing to hold;
          answering False there would withdraw a half-written turn or refuse a steer into the turn in flight;
        - an end the runner made itself (staged with no source: a cancelled queued message's, a LOST, a dropped
          one's): no turn of this host ended in it, and a restart makes it again from what was handed over."""
        if s.writing is not None or s.in_flight is not None:
            return False
        r, sid = self.r, s.session_id
        gen = getattr(s, "gen", None)
        for e in (*r.host._outbox.current(), *r.watched_steer, *r.watched):
            if e.session_id == sid and e.kind in TERMINAL and (e.ident is None or e.ident[1] == gen):
                return True
        return any(x.sid == sid and x.source is not None and x.event.get("kind") in TERMINAL for x in self.staged)

    def unsettled(self) -> dict[str, str]:
        """(Third review, finding 1; the host's `_save_state`, on the runner's thread) Each session's latest message
        whose end the host published and that is not yet durable: in the host's outbox, a watchdog lane, or staged
        from one of those (an end the runner made itself, a cancel's, never was a turn here). Remembered until its
        commit (`_commit_one`), so a save made while the host has its outbox set aside still keeps it. The host keeps
        it as the session's `turn` in its state file: a restart's `recover` raises the record of what was handed over
        to it (main's own recovery), never lowers it."""
        r = self.r
        for e in (*r.host._outbox.current(), *list(r.watched_steer), *list(r.watched)):
            if e.kind in TERMINAL and isinstance(e.message_id, str) and e.message_id.isdigit():
                self._unsettled[e.session_id] = max(self._unsettled.get(e.session_id, 0), int(e.message_id))
        for x in list(self.staged):
            n = x.event.get("message")
            if x.source is not None and x.event.get("kind") in TERMINAL and type(n) is int and n > 0:
                self._unsettled[x.sid] = max(self._unsettled.get(x.sid, 0), n)
        return {sid: str(n) for sid, n in self._unsettled.items()}

    def holds(self, sid: str) -> bool:
        """(Under the runner lock) Something of this session is staged and not yet durable: it is not forgotten."""
        return any(x.sid == sid for x in self.staged)

    def busy(self) -> bool:
        """(`active`) Work for the loop's short cadence: only what is staged; sending is the workers'."""
        return bool(self.staged)

    # -------------------------------------------------------- the runner's flush, replaced (`_flush`)

    def flush(self, final: bool = False) -> bool:
        """The loop's report step: publish, let the checkpoints whose sessions have nothing pending go on their own
        path (as main's `_flush`), wake the workers. Never a POST of a report here (W5). `final` (shutdown): the same,
        then one send pass of what is due, the whole bounded by FINAL_SECONDS on a thread of its own: a wedged disk
        or hub never holds the shutdown; what is not sent stays in the journal, in order, for the next start; what
        could not be made durable keeps main's LOST recovery at the next start."""
        if final:
            done = threading.Event()
            box: list = []

            def last():
                try:
                    box.append(self.publish())
                    self._release_checkpoints(final=True)
                    self.send_once(final=True)
                except Exception as e:
                    log.warning("the shutdown's last report pass failed (%s); what is durable goes at the next start",
                                type(e).__name__)
                finally:
                    done.set()
            threading.Thread(target=last, name="hosted-sessions-final-reports", daemon=True).start()
            if not done.wait(FINAL_SECONDS):
                log.warning("the shutdown's last report pass is still under way after %g s; what is durable goes at "
                            "the next start", FINAL_SECONDS)
                self._stop_reading()
                return False
            self._stop_reading()
            return bool(box and box[0])
        if self.r.stopping.is_set():
            return False
        if self.publishers:
            self.pub_wake.set()     # (finding 2: the publisher threads commit and repair; the listing waits on none)
        else:
            self.publish()          # (a node driven pass by pass: inline)
            self.journal.repair()
        self._release_checkpoints()
        if self.status_thread is not None:
            self.status_wake.set()  # (F1: the status thread applies a person's discards and publishes the held view)
        else:
            self.persons()          # (a node driven pass by pass: inline)
        self.wake.set()
        # True: no hub call was made here, so none failed. (The loop reads False as "the hub could not be reached"
        # and holds its listing back: a disk that fails a commit must never hold the listing; it fences its session
        # and is said, `publish`.)
        return True

    def _release_checkpoints(self, final: bool = False) -> None:
        r = self.r
        with hostlog.BOUNDARY, r.lock:
            ready = {sid: r.checkpoints.pop(sid) for sid in list(r.checkpoints)
                     if not any(x == sid for x, _ in r.pending)}
        if ready and not r.stopping.is_set():
            if r.checkpoint_thread is not None:
                with r.checkpoint_cond:
                    r.checkpoint_queue.update(ready)
                    r.checkpoint_cond.notify()
            else:
                r._post_checkpoints(ready)

    # -------------------------------------------------------- W4, W5: sending

    def start(self) -> None:
        for i in range(PUBLISHERS):
            t = threading.Thread(target=self._publish_work, name=f"hosted-sessions-publish-{i}", daemon=True)
            t.start()
            self.publishers.append(t)
        self.status_thread = threading.Thread(target=self._status_work, name="hosted-sessions-report-status",
                                              daemon=True)
        self.status_thread.start()
        for i in range(SEND_WORKERS):
            t = threading.Thread(target=self._work, name=f"hosted-sessions-reports-{i}", daemon=True)
            t.start()
            self.workers.append(t)

    def _status_work(self) -> None:
        """(Second review, finding 4) The status file's own writer: woken by the senders (`_write_status`)."""
        with hostlog.enqueue_only():
            while not self.r.stopping.is_set():
                woken = self.status_wake.wait(IDLE_WAIT)
                if woken:
                    self.status_wake.clear()
                    with self._status_lock:
                        self._write_status_locked()
                self.persons()      # (F1: woken or not, at most IDLE_WAIT apart)

    def _work(self) -> None:
        with hostlog.enqueue_only():        # (a worker never waits for the log writer)
            while not self.r.stopping.is_set():
                try:
                    n = self.send_once(limit=1)
                except Exception as e:
                    log.warning("a report send failed (%s)", type(e).__name__)
                    n = 0
                if not n:
                    due = self.journal.next_due(self._status_due(), takes_ids=self._takes_ids(),
                                                skip=self._held_back())
                    wait = IDLE_WAIT if due is None else max(0.0, min(IDLE_WAIT, due - self.wall()))
                    self.wake.wait(wait)
                    self.wake.clear()

    def _held_back(self) -> list[str]:
        """(Finding 5) Sessions whose report waits for a listing newer than the one its 422 came under."""
        gen = self.r.features_gen
        for sid in [s for s, g in list(self.waiting.items()) if gen > g]:
            self.waiting.pop(sid, None)
        return list(self.waiting)

    def _takes_ids(self) -> bool:
        return self.r.features_known and "report_id" in self.r.hub_features

    def _status_due(self) -> list[str]:
        r = self.r
        return [sid for sid, st in list(r.status.items()) if r.reported.get(sid) != st and sid not in r.dropped]

    def send_once(self, limit: int = SEND_WORKERS, final: bool = False) -> int:
        """Claim up to `limit` sessions and send each one's report (its exact stored bytes). Nothing while no listing
        has said what the hub takes, or (unless `final`) once shutdown began. The number claimed."""
        r = self.r
        if not r.features_known or (r.stopping.is_set() and not final):
            return 0
        claims = self.journal.claim(limit, status_due=self._status_due(), takes_ids=self._takes_ids(),
                                    skip=self._held_back())
        for c in claims:
            self._send(c, final)
        self._write_status(final)
        return len(claims)

    def stamp(self) -> int:
        """The runner's `_stamp` (a report's `seq`, saved before it is used), one caller at a time (review, finding 4):
        each value above every other, the file never written by two at once."""
        with self._stamp_lock:
            return self.r._stamp()

    def _features(self) -> tuple[frozenset, bool]:
        """(Independent review of 1bc377a, should 2) What the hub takes, read ONCE for a new report: its capability
        checks and its body come from this one snapshot. (The loop clears the two fields one after the other: every
        mixed reading either fails the checks or is the set as it stood just before the clear.)"""
        r = self.r
        return frozenset(r.hub_features), bool(r.features_known)

    @staticmethod
    def _takes(event: dict, features: frozenset, known: bool) -> bool:
        """Main's `_takes`, on the snapshot: a turn's end with `restarted_by` waits while what the hub takes is not
        known."""
        return "restarted_by" not in event or "restart" in features or known

    def _body(self, claim, features: frozenset) -> tuple[dict, tuple | None]:
        """The report's body as main's `_post_pending` builds it (its events as this hub takes them, a new stamp,
        the session's status), the report id added by the journal; every feature-dependent part from `features`, the
        snapshot its checks were made on."""
        r, sid = self.r, claim.session_id
        drop = {k for k, f in r.OPTIONAL_FIELDS.items() if f not in features}
        body: dict[str, Any] = {"events": [{k: v for k, v in e.items() if k not in drop} for e in claim.events],
                                "seq": self.stamp()}
        status = r.status.get(sid)
        if status is not None:
            body |= {"state": status[0], "pid": status[1], "resume": status[2]}
            if status[3] is not None:
                body["provider_id"] = status[3]
            body |= {k: v for k, v in r.tree.get(sid, {}).items() if v is not None}
            if "restart" in features:
                body["modes"] = r._modes_for(status[4], set(features))
            # (C3-2b-5; the PR's automated review, P2) the ordinary path's rule: `supervised: true` with a supervised
            # process's status, only to a hub that took the hello's `supervisor` (`hub_takes_supervised`: not a listing
            # feature; set by the node's hello, read here ONCE, a plain attribute, no lock); nothing otherwise, so an
            # ordinary session's body (its report id's digest) is byte-for-byte what it was
            body |= r._supervised_field(status, r.hub_takes_supervised)
        return body, status

    @contextlib.contextmanager
    def _guard(self, sid: str):
        with self._guards_lock:
            entry = self._guards.setdefault(sid, [threading.Lock(), 0])
            entry[1] += 1
        entry[0].acquire()
        try:
            yield
        finally:
            entry[0].release()
            with self._guards_lock:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._guards[sid]

    def _send(self, claim, final: bool) -> None:
        """(Review, finding 3) Under the session's completion guard: the journal ends a claim inside `record`, so a
        newer report of the session can be claimed before this one's answer reaches the runner (`_after`); it then
        waits here, and the runner's acknowledgement and status are never overwritten by an older answer."""
        with self._guard(claim.session_id):
            self._send_guarded(claim, final)

    def _send_guarded(self, claim, final: bool) -> None:
        r, sid = self.r, claim.session_id
        attempt = None
        try:
            if claim.attempt is None:
                # (Should 2) one snapshot, checked before anything is stored: a body built while the features are
                # being cleared would be stored (and resent under its id) without the fields they name
                features, known = self._features()
                if not (known and "report_id" in features
                        and all(self._takes(e, features, known) for e in claim.events)):
                    return      # (nothing reserved: the claim is released below, the report built at the next try)
                body, status = self._body(claim, features)
                attempt = self.journal.begin(claim, body)
                if attempt is not None:
                    self.status_of[sid] = (status, body["seq"])
                    if "supervised" in body:    # (only such a report reaches `_unreduced`: Sol's approval of e638b42)
                        self.origin[sid] = (body["seq"], body)
            else:
                attempt = self.journal.resend(claim)
            if attempt is None:
                return      # (past its limits: nothing to send; the claim has ended)
            # (Sol's plan check, item 4) immediately before the POST: its deadline, the hub's capability, the stop
            if (self.wall() >= attempt.send_by or not self._takes_ids()
                    or (r.stopping.is_set() and not final)):
                self.journal.release(attempt, maybe_sent=False)
                attempt = None
                return
            gen = r.features_gen
            sgen = r.supervised_gen     # (the hello generation this send goes under: Sol's review of e7420b5)
            sent = r.clock()
            status_code, answer = None, None
            try:
                resp = r.client.request("POST", attempt.path, content=attempt.data,
                                        headers={"Content-Type": "application/json"}, timeout=SEND_TIMEOUT)
                status_code = resp.status_code
                try:
                    answer = resp.json()
                except ValueError:
                    answer = None
            except Exception:
                status_code = None      # (no answer: the journal's doubt and backoff)
            fallback, rolled_back, unsupervised = None, False, None
            if status_code == 422 and not ("report_id" in r.hub_features and self.asked.get(attempt.report_id, gen)
                                           < r.features_gen):
                # A refusal of the report's shape: first ask the hub again what it takes (a hub rolled back to one
                # without report ids says so in its next listing, and then nothing keyed is sent). The report waits,
                # no try spent. Refused again under a newer listing that still names ids: its next rung, or quarantine.
                self.asked.setdefault(attempt.report_id, gen)
                r.last_sync = float("-inf")
                rolled_back = True
                # (Review, finding 5) and the session is held back until a NEWER listing is applied: without that,
                # the paused report (no try spent, due at once) would be sent again and again while the listing
                # stalls; its siblings are not held
                self.waiting[sid] = r.features_gen
            elif status_code in (400, 422):
                rungs = r._rungs({k: v for k, v in json.loads(attempt.data).items() if k != "report_id"})
                fallback = rungs[1] if len(rungs) > 1 else None
                if fallback is None and status_code == 422 and "supervised" in rungs[0]:
                    # (C3-2b-5; Sol's review of e7420b5, finding 1) refused as its last mode rung too (every rung
                    # keeps `supervised`: a refusal of the modes never costs the hub its label), still carrying it:
                    # a hub rolled back since its hello took `supervisor`. As the ordinary path, the report's next
                    # rung is the body without it, and the field is not sent again until a hello's `supervisor` is
                    # taken, cleared only under the hello this send went under (`refused_supervised`). The rung is
                    # the journal's (a new id) only where it allows one: within the report's limits and with no
                    # earlier send of this id that may have committed; otherwise it quarantines as for any rung.
                    # (Sol's review of 32236f0, finding 1) It is the report as FIRST built, not its last mode rung:
                    # a hub that refuses only `supervised` takes its modes and every steer outcome
                    fallback = {k: v for k, v in self._unreduced(sid, attempt, rungs[0]).items() if k != "supervised"}
                    unsupervised = r.refused_supervised(sgen)
                    r.last_sync = float("-inf")
                elif fallback is not None:
                    log.warning("the hub refused the report for session %s (%s): sending it again as it takes it",
                                sid, status_code)
                    r.last_sync = float("-inf")
            # (Review, finding 6) A 404 is the hub's word that it does not know the session only with its own code
            # (hosted.ReportSessionUnknown); any other 404 (a proxy's, a route's, an older hub's) is retried
            transient = status_code == 404 and not (isinstance(answer, dict)
                                                    and answer.get("error") == UNKNOWN_SESSION_CODE)
            rid, n = attempt.report_id, attempt.events
            decision = self.journal.record(attempt, status_code, answer, fallback=fallback, rolled_back=rolled_back,
                                           transient=transient)
            attempt = None      # (ended by record)
            if unsupervised is not None:
                self._said_unsupervised(sid, unsupervised, decision.kind == rj.FALLBACK)
            self._after(sid, rid, n, decision, sent)
        except (OSError, rj.JournalFull, rj.SessionBlocked, ValueError) as e:
            self._say(sid, ("send", type(e).__name__), logging.WARNING,
                      "session %s: a report could not be sent or recorded here (%s); it is tried again", sid,
                      type(e).__name__)
        finally:
            if attempt is not None:
                self.journal.release(attempt)       # (reserved and perhaps sent: its try and its wait spent)
            self.journal.release(claim)             # (a no-op once ended)

    def _unreduced(self, sid: str, attempt, sent: dict) -> dict:
        """(Sol's review of 32236f0, finding 1) The report `sent` (refused as its last mode rung, still carrying
        `supervised`) as FIRST built: each mode rung went under a new id with less in it, and a hub that refuses only
        `supervised` takes the original modes and every steer outcome. Kept here from its `begin` (the same `seq`);
        after a restart, the journal's own copy of its events, as this hub takes them now, with the status as last
        sent (its modes as reduced: the session's next status says them again)."""
        seq, first = self.origin.get(sid, (None, None))
        if first is not None and seq == sent.get("seq"):
            return dict(first)
        held = next((events for s, events in self.journal.pending() if s == sid), None)
        if held is None or len(held) < attempt.events or len(sent["events"]) != attempt.events:
            return dict(sent)
        features = self._features()[0]
        drop = {k for k, f in self.r.OPTIONAL_FIELDS.items() if f not in features}
        return dict(sent) | {"events": [{k: v for k, v in e.items() if k not in drop} for e in held[:attempt.events]]}

    @staticmethod
    def _said_unsupervised(sid: str, cleared: bool, again: bool) -> None:
        """(Sol's review of 32236f0, finding 2) Said once the journal decided, what was established: whether the hub's
        capability was cleared (no newer hello since the send) and whether the report goes again without the field
        (else the journal set it aside, as for any rung, and says so itself). One fixed line each."""
        if cleared and again:
            log.warning("the hub refused the report for session %s with its supervised status (422): it is not sent "
                        "to this hub again until a hello's supervisor is taken; the report goes again without it", sid)
        elif cleared:
            log.warning("the hub refused the report for session %s with its supervised status (422): it is not sent "
                        "to this hub again until a hello's supervisor is taken; the report is not sent again", sid)
        elif again:
            log.warning("the hub refused the report for session %s with its supervised status (422): a newer hello "
                        "was answered since it was sent; the report goes again without it", sid)
        else:
            log.warning("the hub refused the report for session %s with its supervised status (422): a newer hello "
                        "was answered since it was sent; the report is not sent again", sid)

    def _after(self, sid: str, rid: str, n: int, d, sent: float) -> None:
        r = self.r
        if d.kind in (rj.CLEARED, rj.QUARANTINED, rj.FALLBACK):
            self.asked.pop(rid, None)   # (a fallback's rung goes under a new id: the old one's entry is done)
        if d.kind in (rj.CLEARED, rj.QUARANTINED):
            self.origin.pop(sid, None)  # (its report is done: Sol's review of 32236f0)
        if d.kind == rj.CLEARED:
            r._renew_contact(sent)      # (from the request's SEND time, a replay's too: hosted.report noted it)
            carried = self.status_of.pop(sid, None)
            self._unsay(sid)            # (nit 4: a cleared report ends what was said of its session)
            if d.answer is not None:    # applied or stale: an acknowledgement of the session now, as on main
                r._ack_report(sid, sent, d.answer)
                if carried is not None and carried[0] is not None:
                    r.reported[sid], r.sent[sid] = carried      # (the status it carried is the hub's now)
                r.refused.discard(sid)
            # (a replay: contact only; no acknowledgement, no status, no steer authority)
            self._cleared(sid, n, took=True)    # (applied, stale or replayed: the hub has these events)
            return
        if d.kind == rj.QUARANTINED:
            self.status_of.pop(sid, None)
            self._say(sid, ("quarantined", d.reason or ""), logging.WARNING,
                      "session %s: a report is held for a person (%s)", sid, d.reason)
            if d.reason == "404" and (gone := self.journal.forget(sid, rj.UNKNOWN_SESSION)) is not None:
                # (Second review of 612f9dd, finding 3) the mirror loses exactly the events the forget dropped (the
                # session's oldest), never one still staged, nor one a publisher committed since: that is durable
                # work, kept in view of the reconciliation, and sent (and, on the same answer, forgotten) in its turn
                self._cleared(sid, gone)
                with hostlog.BOUNDARY, r.lock:
                    if sid in r.status:
                        # (as main's `_post_pending` on a 404: the status is not reported again for a session the
                        # hub does not know; a later event of it is, and is forgotten again on the same answer)
                        r.reported[sid] = r.status[sid]

    def _cleared(self, sid: str, n: int, took: bool = False) -> None:
        """The `n` events the hub took leave the mirror: the journal's oldest of the session, so the mirror's oldest
        of it (a session's committed events come before its staged ones there, in the same order). `took` (the hub
        answered for them): each end among them is remembered as taken, in the same hold of the lock (finding 2)."""
        r = self.r
        with hostlog.BOUNDARY, r.lock:
            gone = set([i for i, (x, _) in enumerate(r.pending) if x == sid][:n])
            if took:
                at = r.clock()
                for i in gone:
                    if (k := _end_key(r.pending[i][1])) is not None:
                        self.taken.setdefault(sid, {})[k] = at
                self._prune_taken()
            r.pending = [p for i, p in enumerate(r.pending) if i not in gone]

    def took(self, sid: str, key: tuple, fetch_sent: float | None = None) -> bool:
        """(Third review, finding 2; under the runner lock, the reconciliation) The hub took this end of the session
        (`_end_key`: ("turn_ended", n), ("ended",)) after the listing being reconciled may have been built: that
        listing still shows the turn unsettled (or the session open), but nothing is missing. The reconciliation then
        makes no LOST, no second cancel's end, no second `ended`."""
        self._prune_taken(fetch_sent)
        return key in self.taken.get(sid, {})

    def _prune_taken(self, fetch_sent: float | None = None) -> None:
        """What a listing fetched after the hub took it reflects is forgotten (the newest listing received, or the
        one being reconciled: the loop fetches one at a time)."""
        r = self.r
        marks = [t for t in (fetch_sent, r.last_fetch[0] if r.last_fetch is not None else None) if t is not None]
        if not marks:
            return
        newest = max(marks)
        for sid in list(self.taken):
            kept = {k: at for k, at in self.taken[sid].items() if at >= newest}
            if kept:
                self.taken[sid] = kept
            else:
                del self.taken[sid]

    # -------------------------------------------------------- W6: for a person

    def view(self) -> dict:
        return self.journal.view()

    # -------------------------------------------------------- (F1) a person's held reports and their discards

    def persons(self) -> None:
        """A person's side of the held reports (report_held.py), one pass at a time: every discard request is taken
        and applied (`_discard`), then the held view is published when it changed (and once at the start). Never
        raises: a failure is said once, by its type."""
        if not self._persons_lock.acquire(blocking=False):
            return      # (another pass is under way: this one would find nothing more)
        try:
            d = self.r.log_dir
            if self._consumer is not None:
                # (Sol's review of dcffa87) every request taken is tried on its own: one that raises is said (the
                # report stays held; its asker asks again) and never keeps the others, already taken, from theirs
                for sid, rid in self._held_mod.take(d):
                    try:
                        self._discard(sid, rid)
                    except Exception as e:
                        log.warning("a person's request to discard report %s of session %s could not be applied "
                                    "(%s); the report stays held: ask again", rid, sid, type(e).__name__)
            held = self.journal.held()
            if held != self._last_held:
                self._held_mod.publish(d, held)
                self._last_held = held
        except Exception as e:
            self._say("", ("held", type(e).__name__), logging.WARNING,
                      "the held reports' view or a discard request could not be handled (%s)", type(e).__name__)
        finally:
            self._persons_lock.release()

    def _discard(self, sid: str, rid: str) -> None:
        """A person's discard of one held report, under the session's completion guard (no send of it under way):
        the journal re-checks that it is that session's held report and gives it up; the mirror then loses exactly
        those events (the session's oldest), the session's later events go in order, its close included. Logged as
        a person's discard: the session, the report id, why it was held; nothing else.
        (Independent review S1) In its place the journal puts what tells the hub the truth (`Journal.give_up`: a failed
        end, with why, for each turn end it carried; the result-free facts again), and the mirror takes the same."""
        # (Independent review N1) a first look, in memory and without the session's guard: a request for a session that
        # holds no such report (a file written by hand) never waits behind that session's send in flight
        if not self.journal.holds(sid, rid):
            log.warning("a person's request to discard report %s of session %s was refused: it is not that "
                        "session's held report", rid, sid)
            return
        with self._guard(sid):
            # The journal says whether it was given up (Sol's review of e41a2a6): it raises only when nothing changed
            # (the caller says so, the report stays held); a write installed with its sync owed is returned as done
            # (`synced` False; repair pays it), and the mirror then follows
            done = self.journal.give_up(sid, rid)
            if done is None:
                log.warning("a person's request to discard report %s of session %s was refused: it is not that "
                            "session's held report", rid, sid)
                return
            self._replaced(sid, done["events"], done["replacement"])
            self.status_of.pop(sid, None)
            self._unsay(sid)
        log.warning("session %s: report %s, held for a person (%s), was discarded at a person's request; its events "
                    "are given up and the session's later events go", sid, rid, done["reason"])
        self._write_status()
        self.wake.set()

    def _replaced(self, sid: str, n: int, replacement: list) -> None:
        """(Independent review S1) The mirror follows a discard: the session's `n` oldest events (the journal's, so the
        mirror's oldest of the session) leave it, and `replacement` takes their place, in order, ahead of the
        session's later events. The reconciliation then sees each turn's end on its way (the truthful one), so it
        never makes a LOST for it."""
        r = self.r
        with hostlog.BOUNDARY, r.lock:
            mine = [i for i, (x, _) in enumerate(r.pending) if x == sid]
            gone = set(mine[:n])
            at = mine[0] if mine else len(r.pending)
            kept = [p for i, p in enumerate(r.pending) if i not in gone]
            r.pending = kept[:at] + [(sid, dict(e)) for e in replacement] + kept[at:]

    def _stop_reading(self) -> None:
        """(Shutdown) No more discard requests are read: the consumer lock is let go."""
        fd, self._consumer = self._consumer, None
        if fd is not None:
            self._held_mod.let_go(fd)

    def _write_status(self, final: bool = False) -> None:
        """The journal's view into STATUS_FILE (private, written whole), when it changed; said once per session
        when a report is held for a person or expired, or a file is damaged. One writer at a time (finding 4). With
        the threads running, a sender only wakes the status thread (second review, finding 4); shutdown's last pass
        writes it only if no write is under way (a stalled one never holds the shutdown); a node driven pass by pass
        writes it here."""
        if self.status_thread is not None and not final:
            self.status_wake.set()
            return
        if not self._status_lock.acquire(blocking=not final):
            return
        try:
            self._write_status_locked()
        finally:
            self._status_lock.release()

    def _write_status_locked(self) -> None:
        try:
            v = self.journal.view()
            for row in v["sessions"]:
                rep = row.get("report") or {}
                if rep.get("expired"):
                    self._say(row["session_id"], ("expired", ""), logging.WARNING,
                              "session %s: a report was not taken in its 24 hours; automatic sending stopped, it is "
                              "kept for a person", row["session_id"])
            for d in v["damaged"]:
                self._say(d["file"], ("damaged", ""), logging.WARNING,
                          "the report journal's file %s cannot be read (%s); its session waits for a person",
                          d["file"], d["why"])
            if v != self._last_view:
                self.r._write_private(self.r.log_dir / STATUS_FILE, v)
                self._last_view = v
        except OSError as e:
            self._say("", ("status", type(e).__name__), logging.WARNING,
                      "the report journal's status could not be written (%s)", type(e).__name__)

    def _say(self, who: str, what: tuple, level: int, msg: str, *args) -> None:
        """Said once per (who, what). (Nit 4) Bounded: a session's entries go when its report is cleared
        (`_unsay`), and past SAID_MAX the oldest go (said again at worst)."""
        with self._said_lock:
            if (who, what) in self._said:
                return
            self._said[(who, what)] = None
            while len(self._said) > SAID_MAX:
                del self._said[next(iter(self._said))]
        log.log(level, msg, *args)

    def _unsay(self, who: str) -> None:
        with self._said_lock:
            for k in [k for k in self._said if k[0] == who]:
                del self._said[k]
