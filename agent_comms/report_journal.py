"""(Delivery D2a) The node's private, durable report journal, and the sender's decisions over it. NOTHING IMPORTS
THIS MODULE YET: Delivery D2b wires it into the session runner behind a switch that is off by default
(tests/test_report_journal_static.py pins that no file under agent_comms/ imports it). DESIGN_NOTES_DELIVERY.md,
"Delivery D2a", has the rules, the bounds and what D2b must do.

What it is for. A session's reportable events (a turn's end above all) must reach the hub across a node crash and
an unreachable hub, each report must be retried byte for byte under its report id (the hub answers 409 to a
restamped one: Delivery D1), and one session's bad report must never hold its siblings back.

The parts:
- PUBLICATION (`commit`): the runner hands over a session's events, each keyed by (this journal's producer epoch,
  the session's incarnation on the host, the host's publication sequence). The epoch is drawn at open, apart from
  every epoch restored, because the host's incarnations and publication sequence start again at every boot. A
  commit is written and synced (file, then directory) before it returns; only a commit that RETURNS is durable.
  It is idempotent by key: a source that hands the same event over again (its acknowledgement failed after the
  commit) stores nothing twice.
- ATTEMPTS (`claim`, `begin`, `record`): one report in flight per session. `begin` gives a report its UUID and its
  exact bytes and persists them, with its retry state, before the caller sends it; every resend of it is those
  bytes (same `seq`, same report id, same events). `record` maps the hub's answer to a decision and persists it.
- STATUS (`view`): pending and quarantined reports for a person, without any payload or exception text.

The module takes its clock (wall-clock seconds: retry ages are persisted across restarts), its random source
(report ids, the epoch, the jitter) and its file root as parameters. It does no network I/O (the caller sends), logs
nothing (errors are raised or returned, as in shimjournal.py), and never takes a lock of its caller's. Its own state
lock is never held across a write or a sync; a session's write lock is held across that session's sync only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import stat
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

FILE_VERSION = 1
JOURNAL_DIR = "report-journal"      # under the node's data directory, beside shim-journal
_NAME = re.compile(r"([0-9a-f]{32})\.json")
_TMP = re.compile(r"([0-9a-f]{32})\.json\.tmp")
_EPOCH = re.compile(r"[0-9a-f]{32}")
FINDER_FILE = ".DS_Store"           # (as shimjournal: exactly this name is ignored, never opened or removed)

# ------------------------------------------------------------ bounds (DESIGN_NOTES_DELIVERY.md, "Delivery D2a")
# (Sol's review, finding 7) One event as stored and sent (ASCII JSON, so a character can take up to 12 bytes): room
# for everything the hub takes in one event (hosted.report): a reply of hosted.REPLY_LIMIT (64 KiB of UTF-8) at
# six bytes per byte in the worst case (a control character, `\u0001`) is 384 KiB; with the detail (300 characters),
# the meta (20 entries of 40 + 200 characters), 50 tool names and a steer extension with its result's reply (16 KiB
# and its note) it stays under 640 KiB. An event over this (outside what the hub takes) is never refused: it is kept
# with its outcome (`_fit`) and a diagnostic says so.
EVENT_MAX_BYTES = 768 * 1024
HUB_REPLY_BYTES = 64 * 1024             # hosted.REPLY_LIMIT: the reply text one event may carry, as UTF-8
REPORT_MAX_BYTES = 1024 * 1024          # one report's bytes: `claim` offers no more events than fit (at least one)
REPORT_SLACK_BYTES = 64 * 1024          # ... beside the events, for the status fields the caller adds
BATCH_EVENTS_MAX = 100                  # events in one report (node_sessions.MAX_BATCH)
SESSION_EVENTS_MAX = 1000               # accepted events of one session not yet cleared: then JournalFull
SESSION_EVENT_BYTES_MAX = 4 * 1024 * 1024   # ... and their bytes (five of the largest events)
SESSIONS_MAX = 256                      # session files
TOTAL_EVENT_BYTES_MAX = 32 * 1024 * 1024    # accepted event bytes across sessions
DIAG_MAX = 16                           # diagnostics kept per session (oldest dropped first, counted)
IGNORED_MAX = 100                       # ignored items kept per diagnostic (the rest counted)
HISTORY_MAX = 20                        # an attempt's last outcomes kept (the rest counted)
COMMITTED_MEMORY = 65536                # keys this process committed, remembered for idempotency after clearing

RETRY_MIN_SECONDS = 2.0
RETRY_MAX_SECONDS = 60.0
RETRY_FOR_SECONDS = 24 * 3600.0         # from the attempt's first send, persisted: then quarantined
RETRY_TRIES_MAX = 2000                  # ... and a count, so a wall clock set back cannot make it unbounded
# (D2b; the owner's decision of 2026-11-30) Whether those two limits stop automatic sending: the journal's `retry`,
# given once when it is opened (the node's `[dispatch.sessions] report_retry`), the one place the sender reads it
# from. RETRY_KEEP (the default): a report is sent, same id and bytes, at the capped backoff, for as long as the node
# runs and across restarts, never set aside for its age or tries. RETRY_STOP: both limits stop it (kept whole and
# visible for a person). A refusal (409; 400, 404, 422 past the fallbacks) and damage are the same under both.
RETRY_KEEP, RETRY_STOP = "keep", "stop_after_24h"

# (D2b, Part 0, F1) `forget`'s one evidence: the hub answered the session's report 404 (it does not know it)
UNKNOWN_SESSION = "unknown_session"
FORGOTTEN_WHY = "the hub does not know the session (404)"
DISCARDED_WHY = "discarded by a person"     # (`give_up`) the diagnostic's word for each event given up


DISCARDED_DETAIL = "its result was discarded on the node by a person"     # (`_in_place_of`) fixed wording


def _in_place_of(event: dict, reason: str) -> dict | None:
    """(Independent review S1) What a discarded report's event becomes, so that the hub is told the truth without
    the discarded result (never a resend of it):
    - `turn_ended`: a FAILED end for that message, its detail DISCARDED_DETAIL and why the report was held (cut to
      HELD_REASON_MAX); no reply, no denials, no meta, no steer, no `answered`, nothing the provider said; `delivered`
      as the node had it (whether the turn reached its process); `restarted_by` as the node had it (a link between
      messages). Its size, its numbers aside, is at most DISCARD_END_MAX_BYTES. If the hub had applied the first send after all, it settles nothing twice: it answers
      this end as ignored (already settled), and the real result stays.
    - `delivered`, `turn_started`: the same fact again, its kind and message only (they carry no result). The hub
      moves a message forward only, so a repeat changes nothing; without it, a message whose end is later would stay
      queued at the hub, and the provider's session would not be known to exist (`resume`).
    - `ended`: the session's end again, its node-made detail (at most 300 characters): without it the session could
      never end at the hub. `worktree_removed`: again, its kind only (no fields).
    - `approval_requested`: nothing. Its denials are part of the discarded turn's result; the failed end above sets
      the session's denials (to none) in its place.
    - anything else: nothing (no kind the node sends; never guessed at)."""
    kind, n = event.get("kind"), event.get("message")
    if kind == "turn_ended" and type(n) is int:
        out = {"kind": "turn_ended", "message": n, "ok": False, "delivered": event.get("delivered") is not False,
               # (Sol's review of 1e1e7ac) a bounded reason: the replacement's size has a known maximum
               "detail": f"{DISCARDED_DETAIL} (the report was held: {reason[:HELD_REASON_MAX]})", "denials": [],
               "meta": {}, "text": ""}
        if type(event.get("restarted_by")) is int:
            # (Round 2, nit a) the link between two messages, not result content: the hub applies it on any turn's
            # end, failed or not, before it looks at `ok` (hosted._apply)
            out["restarted_by"] = event["restarted_by"]
        return out
    if kind in ("delivered", "turn_started") and type(n) is int:
        return {"kind": kind, "message": n}
    if kind == "ended":
        detail = event.get("detail")
        return {"kind": "ended", "detail": detail[:300] if type(detail) is str else ""}
    if kind == "worktree_removed":
        return {"kind": "worktree_removed"}
    return None


HELD_REASON_MAX = 200       # a hold's reason, as a person's view and a discard's replacement carry it (cut)


HELD_BEHIND_SHOWN = 20    # (`held`) the events waiting behind a held report shown by kind; the rest counted
HELD_TEXT_MAX = 40         # (`held`) an event's kind cut to a bound (the node's kinds are at most 18); a reason to 200


def _kind_message(e: dict) -> dict:
    """An event as a person's view shows it: its kind (cut to HELD_TEXT_MAX) and message number, nothing else."""
    ev = e["event"]
    return {"kind": ev.get("kind")[:HELD_TEXT_MAX] if type(ev.get("kind")) is str else None,
            "message": ev.get("message") if type(ev.get("message")) is int else None}

CLEARED, RETRY, QUARANTINED, PAUSED, FALLBACK, NOT_CURRENT = (
    "cleared", "retry", "quarantined", "paused", "fallback", "not_current")
# (Sol's review, finding 1) Answers that say THIS request was not applied (hosted.report refuses before it applies
# anything: a model or validation refusal, an unknown session, a conflicting id, a full receipt quota). Anything
# else (no answer, a 5xx, a 408, a 2xx without a matching receipt) leaves open that it was.
NOT_APPLIED = frozenset({400, 404, 409, 422, 429})


class JournalUnreadable(Exception):
    """The journal's directory cannot be used as this user's private one (`reason` says why; no payload)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class JournalFull(Exception):
    """(Admission refused, explicitly) A bound would be passed: nothing of the refused commit is stored, and
    everything accepted before it is kept. `reason` names the bound; no payload."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class SessionBlocked(Exception):
    """This session's journal file is damaged (committed state that cannot be read): nothing more is accepted for
    it until a person looks at the file. Its siblings are unaffected."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------ the file conventions (as agent_comms/shimjournal.py)


def _fullsync(fd: int) -> None:
    """fsync, with macOS's F_FULLFSYNC where it is taken (shimjournal._fullsync)."""
    try:
        import fcntl
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        return
    except (ImportError, AttributeError, OSError):
        pass
    os.fsync(fd)


def _sync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _fullsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(5, "a write wrote nothing")
        view = view[n:]


def _check_private(path: str) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(20, "the journal is not a real directory", path)
    if st.st_uid != os.geteuid():
        raise PermissionError(1, "the journal is owned by another user", path)
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise PermissionError(1, "the journal is open to its group or to others", path)


def _dumps(obj: Any) -> str:
    """Canonical-enough, ASCII, no NaN: what is stored and what is sent (a lone surrogate as its escape)."""
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


# (Sol's review of 1e1e7ac) The most a discard's replacement turn end can take, its message and restarted_by numbers
# aside (the end it replaces carried those too): every character of a cut reason escaped at its longest (12 bytes,
# a surrogate pair). A discard is never refused for size (a person is clearing a blocked session); it may leave the
# session's events, and the node's, above SESSION_EVENT_BYTES_MAX and TOTAL_EVENT_BYTES_MAX by at most this much per
# discarded turn end; the next `commit` is judged against the real limits.
DISCARD_END_MAX_BYTES = len(_dumps(_in_place_of({"kind": "turn_ended", "message": 0, "restarted_by": 0},
                                                "\U0001F600" * HELD_REASON_MAX)))


def _name(sid: str) -> str:
    return hashlib.sha256(sid.encode("utf-8", "surrogatepass")).hexdigest()[:32]


# ------------------------------------------------------------ what the caller sees


@dataclass(frozen=True)
class Attempt:
    """A report to send: POST `data` (exactly these bytes, `Content-Type: application/json`) to `path`."""
    session_id: str
    report_id: str
    data: bytes
    seq: int
    events: int                 # how many of the session's events it carries
    # (Sol's review, finding 3; round 3, finding 1) The SEND it is the handle of: `begin` or `resend` reserved it, one
    # per claim, and only this handle completes it (`record`) or gives it back (`release(maybe_sent=False)`). An
    # attempt shown in a Claim carries 0: it is no send handle.
    token: int = field(default=0, compare=False)
    # (Round 3, finding 2) Do not POST at or after this wall-clock time (the report's first send plus
    # RETRY_FOR_SECONDS): the caller checks it immediately before the POST; past it, `release` the handle unsent.
    send_by: float = field(default=float("-inf"), compare=False)

    @property
    def path(self) -> str:
        return f"/api/nodes/sessions/{self.session_id}"


@dataclass(frozen=True)
class Claim:
    """A session's turn to send. `attempt`: its outstanding report, to send again as it is, after `resend(claim)` has
    reserved the send (only the attempt it returns is sent). Else `events` (oldest first; possibly none, for a
    status-only report the caller asked for): the caller builds the report's body from them and calls `begin`, which
    reserves the first send. Either way the claim must end in `record` or `release` (in a `finally`): a claim is
    never taken back by age, since its send may still be under way (Sol's review, finding 3); a restart ends them all."""
    session_id: str
    attempt: Attempt | None
    events: tuple = ()
    token: int = 0


@dataclass(frozen=True)
class Decision:
    """What `record` decided. `contact`: the hub answered this report with a valid matching receipt (the caller may
    count the call as contact). `answer`: the hub's answer about the session NOW, only for `applied` and `stale`;
    never for `replayed`, which is no new acknowledgement (no state, no steer authority). `ignored`: the items the
    hub said it dropped, recorded with the clearing. `next_at`: when a retry is due."""
    kind: str
    outcome: str | None = None
    contact: bool = False
    answer: dict | None = None
    ignored: tuple = ()
    next_at: float | None = None
    reason: str | None = None


# ------------------------------------------------------------ the session's stored state


@dataclass
class _Session:
    sid: str
    events: list = field(default_factory=list)     # [{"key": [epoch, gen, pub], "event": {...}, "size": n}]
    attempt: dict | None = None                     # the one outstanding report (or the quarantined one)
    diag: list = field(default_factory=list)
    diag_dropped: int = 0
    event_bytes: int = 0
    unsynced: bool = False                          # its file was replaced but the directory sync failed

    def to_json(self) -> dict:
        return {"v": FILE_VERSION, "sid": self.sid, "events": self.events, "attempt": self.attempt,
                "diag": self.diag, "diag_dropped": self.diag_dropped}

    def empty(self) -> bool:
        return not self.events and self.attempt is None and not self.diag and not self.diag_dropped

    def quarantined(self) -> bool:
        return self.attempt is not None and self.attempt.get("quarantine") is not None


def _int(v: Any) -> bool:
    return type(v) is int and v >= 0


def _num(v: Any) -> bool:
    return type(v) in (int, float) and v == v and v not in (float("inf"), float("-inf"))


def _valid_key(k: Any) -> bool:
    return (type(k) is list and len(k) == 3 and type(k[0]) is str and _EPOCH.fullmatch(k[0]) is not None
            and _int(k[1]) and _int(k[2]))


def _from_json(rec: Any, name: str) -> _Session:
    """A session's file, validated whole: anything else is ValueError (the file is damaged)."""
    if type(rec) is not dict or set(rec) != {"v", "sid", "events", "attempt", "diag", "diag_dropped"}:
        raise ValueError("not a session record")
    if rec["v"] != FILE_VERSION or type(rec["sid"]) is not str or _name(rec["sid"]) != name:
        raise ValueError("its version or session is not its name's")
    events, attempt, diag = rec["events"], rec["attempt"], rec["diag"]
    if type(events) is not list or type(diag) is not list or not _int(rec["diag_dropped"]):
        raise ValueError("malformed lists")
    seen = set()
    total = 0
    for e in events:
        if (type(e) is not dict or set(e) != {"key", "event", "size"} or not _valid_key(e["key"])
                or type(e["event"]) is not dict or not _int(e["size"]) or e["size"] != len(_dumps(e["event"]))):
            raise ValueError("a malformed event")
        if tuple(e["key"]) in seen:
            raise ValueError("an event twice")
        seen.add(tuple(e["key"]))
        total += e["size"]
    if attempt is not None:
        need = {"id", "data", "seq", "keys", "first_at", "tries", "next_at", "history", "dropped", "quarantine",
                "doubt", "pending"}
        if type(attempt) is not dict or set(attempt) != need:
            raise ValueError("a malformed attempt")
        if (type(attempt["id"]) is not str or str(uuid.UUID(attempt["id"])) != attempt["id"]
                or type(attempt["data"]) is not str or not attempt["data"].isascii() or type(attempt["seq"]) is not int
                or type(attempt["keys"]) is not list or not _num(attempt["first_at"]) or not _int(attempt["tries"])
                or not _num(attempt["next_at"]) or type(attempt["history"]) is not list
                or not _int(attempt["dropped"]) or type(attempt["doubt"]) is not bool
                or type(attempt["pending"]) is not bool):
            raise ValueError("a malformed attempt")
        # (Delivery D2b, Part 0, F4) every key valid, no more of them than events: an invalid one is never filtered
        if (not all(_valid_key(k) for k in attempt["keys"]) or len(attempt["keys"]) > len(events)
                or [tuple(k) for k in attempt["keys"]] != [tuple(e["key"]) for e in events[:len(attempt["keys"])]]):
            raise ValueError("an attempt that is not its session's oldest events")
        for h in attempt["history"]:
            if type(h) is not dict or set(h) != {"at", "what"} or not _num(h["at"]) or type(h["what"]) is not str:
                raise ValueError("a malformed history entry")
        body = json.loads(attempt["data"])
        if (type(body) is not dict or body.get("report_id") != attempt["id"] or body.get("seq") != attempt["seq"]
                or type(body.get("events")) is not list or len(body["events"]) != len(attempt["keys"])):
            raise ValueError("an attempt whose bytes are not its own")
        q = attempt["quarantine"]
        if q is not None and (type(q) is not dict or set(q) - {"expiry"} != {"reason", "at"}
                              or type(q["reason"]) is not str or not _num(q["at"]) or q.get("expiry", True) is not True):
            raise ValueError("a malformed quarantine")
    for d in diag:
        # (D2b, Part 0, F4) whole, as `view` reads it: so a malformed one marks only its own session damaged
        if (type(d) is not dict or set(d) != {"report_id", "at", "outcome", "ignored", "more"}
                or type(d["report_id"]) is not str or not _num(d["at"]) or type(d["outcome"]) is not str
                or type(d["ignored"]) is not list or not _int(d["more"])
                or any(type(i) is not dict or any(type(k) is not str or not (v is None or type(v) in (int, str))
                                                  for k, v in i.items()) for i in d["ignored"])):
            raise ValueError("a malformed diagnostic")
    s = _Session(rec["sid"], events, attempt, diag, rec["diag_dropped"], total)
    return s


# ------------------------------------------------------------ the journal


def journal_for(data_dir: Any, **kw) -> "Journal":
    """The node's report journal: `<data dir>/report-journal`."""
    return Journal(os.path.join(os.fspath(data_dir), JOURNAL_DIR), **kw)


class Journal:
    def __init__(self, directory: Any, clock: Callable[[], float], rng: Any = None, retry: str = RETRY_KEEP):
        if retry not in (RETRY_KEEP, RETRY_STOP):
            raise ValueError("retry is RETRY_KEEP or RETRY_STOP")
        self.retry = retry
        self.stops = retry == RETRY_STOP        # (the age and tries limits stop automatic sending)
        self.directory = os.path.abspath(os.fspath(directory))
        self.clock = clock
        self.rng = rng if rng is not None else random.SystemRandom()
        self._lock = threading.Lock()                 # the in-memory state: never held across a write or a sync
        self._session_locks: dict[str, list] = {}      # file name -> [its write lock, holders and waiters]
        self._admitting: set[str] = set()               # new sessions whose first write is under way (a slot each)
        self._tmp_left: set[str] = set()                # failed writes' temporary files not yet removed (a slot each)
        self._sessions: dict[str, _Session] = {}       # by file name (the session id's hash)
        self._damaged: dict[str, str] = {}             # file name -> why its committed state cannot be read
        # file name -> [its claim's token, the token of the one send it reserved, or None] (round 3, finding 1)
        self._claims: dict[str, list] = {}
        self._tokens = 0
        self._cursor = ""                               # round robin: the file name served last
        self._known: OrderedDict = OrderedDict()       # (name, gen, pub) committed by this process
        self._reserved = 0                              # event bytes being written now (admission, exactly)
        self.torn: list[str] = []                       # uncommitted writes dropped at restore (file names)
        self.stray: list[str] = []                      # names that are not this journal's (left alone)
        self._parent_synced = False
        self._dir_owed = False                          # (D2b, Part 0, F3) restore's removals not yet synced
        self._evicted_diag = 0                          # (D2b, Part 0, F5) diagnostics eviction dropped (this process)
        self._restore()
        if not self.stops:
            # (The owner's decision) restored under RETRY_KEEP: a report set aside for its age or tries under
            # RETRY_STOP (its quarantine marked `expiry`) sends again; the next write of its session makes that
            # durable. A refusal's quarantine stays.
            for s in self._sessions.values():
                q = s.attempt["quarantine"] if s.attempt is not None else None
                if q is not None and q.get("expiry") is True:
                    s.attempt = dict(s.attempt) | {"quarantine": None}
        epochs = {e["key"][0] for s in self._sessions.values() for e in s.events}
        while True:
            self.epoch = "%032x" % self.rng.getrandbits(128)
            if self.epoch not in epochs:
                break

    # -------------------------------------------------------- restore (J6)

    def _restore(self) -> None:
        """Exactly the pending and quarantined state the last process made durable. A `<name>.json.tmp` is a write
        that never committed (the rename that commits it did not happen): torn, dropped. A `<name>.json` that cannot
        be read is DAMAGE to committed state: that session is blocked (`SessionBlocked`; shown by `view`) and its
        file is left for a person; every other session is restored. An unsafe directory: JournalUnreadable."""
        try:
            os.lstat(self.directory)
        except FileNotFoundError:
            return
        try:
            _check_private(self.directory)
            names = sorted(os.listdir(self.directory))
        except OSError as e:
            raise JournalUnreadable(f"the report journal's directory is not this user's private one (errno "
                                    f"{e.errno})") from None
        for n in names:
            if n == FINDER_FILE:
                continue
            if (t := _TMP.fullmatch(n)) is not None:
                try:
                    os.unlink(os.path.join(self.directory, n))
                except FileNotFoundError:
                    pass
                except OSError:
                    # (D2b, Part 0, F3) one entry that cannot be removed fails nothing: it holds a slot (`_count`)
                    # until `repair` removes it, and `view` shows it
                    self._tmp_left.add(t.group(1))
                    continue
                self.torn.append(n)
                continue
            m = _NAME.fullmatch(n)
            if m is None:
                self.stray.append(n)
                continue
            try:
                s = self._read(n)
            except (OSError, ValueError, UnicodeDecodeError, RecursionError, KeyError, TypeError) as e:
                self._damaged[m.group(1)] = (f"errno {e.errno}" if isinstance(e, OSError) else type(e).__name__)
                continue
            if s.attempt is not None and s.attempt["pending"]:
                # (Review round 2, finding 1) A send the process before reserved and never resolved: it may have been
                # applied (written with the next write). Every send is reserved, durably, before it goes.
                s.attempt = dict(s.attempt, doubt=True, pending=False)
            self._sessions[m.group(1)] = s
        if self.torn:
            try:
                _sync_dir(self.directory)
            except OSError:
                # (D2b, Part 0, F3) the removals are owed a sync: shown by `view`, paid by `repair`; the open goes on
                self._dir_owed = True

    def _read(self, n: str) -> _Session:
        path = os.path.join(self.directory, n)
        st = os.lstat(path)
        limit = 2 * SESSION_EVENT_BYTES_MAX + 2 * REPORT_MAX_BYTES
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise ValueError("not a regular file of a session record's size")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            got = os.fstat(fd)
            if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
                raise ValueError("not the file that was looked at")
            # (D2b, Part 0, F5) this user's file, private: another user's is damage; one open to its group or to
            # others (a copy, a restore from backup) is made 0600 again before it is read
            if got.st_uid != os.geteuid():
                raise ValueError("a session record owned by another user")
            if stat.S_IMODE(got.st_mode) & 0o077:
                os.fchmod(fd, 0o600)
            chunks = []
            while True:
                b = os.read(fd, 1 << 20)
                if not b:
                    break
                chunks.append(b)
        finally:
            os.close(fd)
        data = b"".join(chunks)
        if not data.endswith(b"\n") or data.count(b"\n") != 1:
            raise ValueError("not one complete record line")
        return _from_json(json.loads(data.decode("ascii")), n[:32])

    # -------------------------------------------------------- the one write

    def _make(self) -> None:
        parent = os.path.dirname(self.directory)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        try:
            os.mkdir(self.directory, 0o700)
        except FileExistsError:
            pass
        if not self._parent_synced:
            _sync_dir(parent)
            self._parent_synced = True
        _check_private(self.directory)

    def _store(self, name: str, s: _Session) -> int:
        """Make `s` the session's durable state: written whole to `<name>.json.tmp` (0600, never a symlink), synced,
        renamed over `<name>.json`, then the directory synced. An empty session's file is removed instead (and the
        directory synced). Returns the file's size. Raises on any failure: before the rename nothing changed; after
        it, `s.unsynced` is set (its file is in place, the directory sync is owed: the next write or commit pays
        it before anything returns)."""
        self._make()
        path = os.path.join(self.directory, f"{name}.json")
        if s.empty():
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            s.unsynced = True
            _sync_dir(self.directory)
            s.unsynced = False
            return 0
        data = (_dumps(s.to_json()) + "\n").encode("ascii")
        tmp = path + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, data)
                _fullsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
        except BaseException:
            self._drop_tmp(name)
            raise
        with self._lock:
            self._tmp_left.discard(name)
        s.unsynced = True
        _sync_dir(self.directory)
        s.unsynced = False
        return len(data)

    def _drop_tmp(self, name: str) -> bool:
        """(Under the session's write lock; review round 2, finding 4) A write that failed before its rename leaves
        no temporary file: it is removed (it is this journal's own, in its private directory; restore removes such
        files too). If it cannot be, its name is charged against SESSIONS_MAX (`_count`) until `repair` removes it,
        so failed first writes can never fill the directory past the cap. True: nothing is left."""
        try:
            os.unlink(os.path.join(self.directory, f"{name}.json.tmp"))
        except FileNotFoundError:
            pass
        except OSError:
            with self._lock:
                self._tmp_left.add(name)
            return False
        with self._lock:
            self._tmp_left.discard(name)
        return True

    @contextlib.contextmanager
    def _session_lock(self, name: str, blocking: bool = True):
        """The session's write lock, entered (yields whether it was taken: always, when `blocking`). (Sol's review,
        finding 6) The registry holds an entry only while someone holds or waits for it: counted under the state
        lock, removed at zero, so it never grows with the ids it has seen (refused ones included)."""
        with self._lock:
            entry = self._session_locks.get(name)
            if entry is None:
                entry = self._session_locks[name] = [threading.Lock(), 0]
            entry[1] += 1
        got = False
        try:
            got = entry[0].acquire(blocking)
            yield got
        finally:
            if got:
                entry[0].release()
            with self._lock:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._session_locks[name]

    def _admit(self, name: str, old: _Session | None) -> None:
        """(Under the state lock; Sol's review, finding 6) A NEW session takes one of SESSIONS_MAX slots now,
        reserved across its write (`_write` gives the reservation up once its state is installed or the write
        failed): two concurrent first writes can never both take the last slot."""
        if old is None and name not in self._sessions:
            if self._count() >= SESSIONS_MAX:
                raise JournalFull(f"the journal holds {SESSIONS_MAX} sessions")
            self._admitting.add(name)

    def _write(self, name: str, old: _Session | None, new: _Session, reserve: int = 0) -> None:
        """Under the session's write lock: store `new`, then install it. A failure before the rename leaves the old
        state installed (nothing changed on disk); after it, the new state is installed with its sync owed."""
        try:
            self._store(name, new)
        except BaseException:
            with self._lock:
                self._reserved -= reserve
                if new.unsynced:
                    self._install(name, new)
                self._admitting.discard(name)
            raise
        with self._lock:
            self._reserved -= reserve
            self._install(name, new)
            self._admitting.discard(name)

    def _install(self, name: str, s: _Session) -> None:
        if s.empty() and not s.unsynced:
            self._sessions.pop(name, None)
        else:
            self._sessions[name] = s

    def _total_event_bytes(self) -> int:
        return sum(s.event_bytes for s in self._sessions.values())

    # -------------------------------------------------------- publication (J1)

    def commit(self, session_id: str, items: Iterable[tuple[int, int, dict]]) -> list[bool]:
        """Make a session's events durable, in the order given: `items` are (incarnation, publication sequence,
        event), the event as the hub takes it (a JSON object). Returns, per item, True if it was stored now, False
        if this process had committed that key already (nothing stored twice). Returns only once every new item is
        written and synced, file and directory: the caller may then acknowledge its source. Raises JournalFull (a
        bound: nothing of this call stored), SessionBlocked (its file is damaged), ValueError (an event that is not a
        JSON object, or not finite) or OSError (the disk: nothing acknowledged). Never for an event's size: everything
        the hub takes fits, and a larger event is kept with its outcome and a diagnostic (`_fit`; Sol's review,
        finding 7)."""
        if type(session_id) is not str or not session_id:
            raise ValueError("not a session id")
        name = _name(session_id)
        prepared = []       # (encoded before any lock: the largest event is about 640 KiB of JSON)
        for gen, pub, event in items:
            if not (_int(gen) and _int(pub)):
                raise ValueError("an event key is (incarnation, publication sequence), two counts")
            if type(event) is not dict:
                raise ValueError("an event is a JSON object")
            try:
                encoded = _dumps(event)
            except (TypeError, RecursionError):
                # (D2b, Part 0, F5) the contract names one error: an event that is not JSON is a ValueError
                raise ValueError("an event that is not serialisable as JSON") from None
            norm, cut = _fit(json.loads(encoded))     # (as it is stored, restored and sent)
            prepared.append(((self.epoch, gen, pub), norm, len(_dumps(norm)), cut))
        with self._session_lock(name):
            self._room(name)
            with self._lock:
                if name in self._damaged:
                    raise SessionBlocked(f"its journal file is damaged ({self._damaged[name]})")
                old = self._sessions.get(name)
                have = {tuple(e["key"]) for e in old.events} if old is not None else set()
                fresh, out, cuts = [], [], []
                for key, norm, size, cut in prepared:
                    if key in have or (name, key[1], key[2]) in self._known or any(
                            tuple(e["key"]) == key for e in fresh):
                        out.append(False)
                        continue
                    fresh.append({"key": list(key), "event": norm, "size": size})
                    out.append(True)
                    if cut:
                        cuts.append({"kind": norm.get("kind"), "message": norm.get("message"),
                                     "why": "too large: its outcome kept, its reply cut"})
                owed = old is not None and old.unsynced
                if fresh:
                    add = sum(e["size"] for e in fresh)
                    n_events = (len(old.events) if old else 0) + len(fresh)
                    bytes_now = (old.event_bytes if old else 0) + add
                    if n_events > SESSION_EVENTS_MAX:
                        raise JournalFull(f"the session holds {SESSION_EVENTS_MAX} events not yet taken by the hub")
                    if bytes_now > SESSION_EVENT_BYTES_MAX:
                        raise JournalFull("the session's events not yet taken by the hub are at their byte bound")
                    if self._total_event_bytes() + self._reserved + add > TOTAL_EVENT_BYTES_MAX:
                        raise JournalFull("the node's events not yet taken by the hub are at their byte bound")
                    self._admit(name, old)
                    self._reserved += add
            if not fresh:
                if owed:
                    _sync_dir(self.directory)
                    with self._lock:
                        old.unsynced = False
                return out
            diag, dropped = list(old.diag if old else []), old.diag_dropped if old else 0
            if cuts:        # (Sol's review, finding 7: visible, and durable in the same write)
                diag.append({"report_id": "", "at": self.clock(), "outcome": "cut", "ignored": cuts, "more": 0})
                while len(diag) > DIAG_MAX:
                    diag.pop(0)
                    dropped += 1
            new = _Session(session_id, (old.events if old else []) + fresh, old.attempt if old else None,
                           diag, dropped, bytes_now)
            try:
                self._write(name, old, new, reserve=add)
            finally:
                # (Sol's review, finding 5) Whenever the new state is installed (durable, or in place with its
                # directory sync owed, so it can be sent once that sync is paid), its keys are known first: the
                # source's retry of this commit then stores nothing twice, even after the hub took and cleared it.
                with self._lock:
                    if self._sessions.get(name) is new:
                        for e in fresh:
                            self._known[(name, e["key"][1], e["key"][2])] = True
                        while len(self._known) > COMMITTED_MEMORY:
                            self._known.popitem(last=False)
            return out

    def _count(self) -> int:
        return len(self._sessions) + len(self._damaged) + len(self._admitting) + len(self._tmp_left)

    def _room(self, name: str) -> None:
        """(Holding `name`'s write lock, not the state lock) Before a NEW session is admitted at SESSIONS_MAX: the
        session holding diagnostics only (no work: no events, no report) whose last diagnostic is oldest has its file
        removed. Never one holding work, never a claimed one, and never by waiting for another session's write lock
        (taken without blocking). No such session: nothing is done here, and the admission check refuses."""
        while True:
            with self._lock:
                if name in self._sessions or name in self._damaged or self._count() < SESSIONS_MAX:
                    return
                victims = sorted((s.diag[-1]["at"] if s.diag else 0, n) for n, s in self._sessions.items()
                                 if not s.events and s.attempt is None and n not in self._claims and n != name)
            for _, v in victims:
                with self._session_lock(v, blocking=False) as got:
                    if not got:
                        continue
                    with self._lock:
                        s = self._sessions.get(v)
                    if s is None or s.events or s.attempt is not None:
                        continue
                    self._write(v, s, _Session(s.sid))      # (empty: its file is removed, the directory synced)
                    with self._lock:
                        # (D2b, Part 0, F5) what eviction dropped is counted, for `view`
                        self._evicted_diag += len(s.diag) + s.diag_dropped
                    break
            else:
                return

    # -------------------------------------------------------- the sender's turns (J4)

    def claim(self, limit: int, status_due: Iterable[str] = (), takes_ids: bool = True,
              skip: Iterable[str] = ()) -> list[Claim]:
        """Up to `limit` ready sessions, one claim each, taking turns: the sessions after the one served last come
        first (round robin by file name). Ready: not claimed, not blocked, not quarantined, its file synced, and
        either its outstanding report is due (`next_at` reached) or it has events and no report out (or no events but
        is named in `status_due`, for a status-only report). `takes_ids` False (the hub's listing no longer names
        report ids: it was rolled back): nothing is claimed; every keyed report waits, never resent without its id.
        No I/O at all (Sol's review, finding 5): a session whose directory sync is owed is not offered until
        `repair`, a later write of it, or its source's repeated commit has paid it. `skip`: sessions the caller holds
        back for now (D2b review, finding 5: a report that waits for a newer listing), its siblings unaffected."""
        if not takes_ids or limit <= 0:
            return []
        status_due = {_name(s): s for s in status_due if type(s) is str and s}
        held = {_name(s) for s in skip if type(s) is str and s}
        out: list[Claim] = []
        now = self.clock()
        with self._lock:
            names = sorted(set(self._sessions) | set(status_due))
            order = [n for n in names if n > self._cursor] + [n for n in names if n <= self._cursor]
            for name in order:
                if len(out) >= limit:
                    break
                s = self._sessions.get(name)
                at = None if name in held else self._due_at(name, s, now, status_due)
                if at is None or at > now:
                    continue
                token = self._next_token()
                if s is not None and s.attempt is not None:
                    claim = Claim(s.sid, self._attempt_of(s, 0), (), token)     # (no send handle: `resend`)
                elif s is not None and s.events:
                    claim = Claim(s.sid, None, tuple(self._batch(s.events)), token)
                else:
                    claim = Claim(status_due[name], None, (), token)
                self._claims[name] = [token, None]
                self._cursor = name
                out.append(claim)
        return out

    def _due_at(self, name: str, s: "_Session | None", now: float, status_due: dict) -> float | None:
        """(Under the state lock; review round 2, finding 5) THE readiness rule, for `claim` and `next_due` alike:
        when this session is next due (`now` or earlier: ready now), or None (nothing to send, or held: claimed,
        damaged, its sync owed, its report quarantined or past its limits). Its report out, at its `next_at`;
        else its oldest events, or a status-only report the caller asked for (whether or not the session is stored,
        a session holding diagnostics only included)."""
        if name in self._claims:
            return None         # (one report in flight per session: its claim ends only by record or release)
        if name in self._damaged or (s is not None and s.unsynced):
            return None
        if s is not None and s.attempt is not None:
            a = s.attempt
            if a["quarantine"] is not None or _expired(a, now, self.stops) is not None:
                return None
            if self.stops and a["next_at"] >= a["first_at"] + RETRY_FOR_SECONDS:
                return None     # (D2b, Part 0, F2: its next send would fall past its deadline: never due)
            return a["next_at"]
        if (s is not None and s.events) or name in status_due:
            return now
        return None

    def repair(self) -> bool:
        """Sessions whose file was renamed into place but whose directory sync failed: one directory sync, outside
        the state lock; once it returns, those sessions (the same state objects: a newer write replaces the object
        and pays its own) are durable and offered again. A sync that fails again leaves them owed, unoffered. The
        caller runs this off its send path (Sol's review, finding 5: a stalled repair must never hold a ready
        sibling's claim). Also removes the temporary files failed writes could not remove (review round 2, finding
        4), each only while no write of its session is under way. True: nothing is owed or left now."""
        with self._lock:
            left = sorted(self._tmp_left)
        for name in left:
            with self._session_lock(name, blocking=False) as got:
                if got:
                    self._drop_tmp(name)
        with self._lock:
            owed = [s for s in self._sessions.values() if s.unsynced]
            dir_owed = self._dir_owed
            if not owed and not dir_owed:
                return not self._tmp_left
        try:
            _sync_dir(self.directory)
        except OSError:
            return False
        with self._lock:
            if dir_owed:
                self._dir_owed = False      # (D2b, Part 0, F3: restore's removals, now durable)
            for s in owed:
                s.unsynced = False
                if s.empty():
                    name = _name(s.sid)
                    if self._sessions.get(name) is s:
                        del self._sessions[name]
            return (not any(s.unsynced for s in self._sessions.values()) and not self._tmp_left
                    and not self._dir_owed)

    def _next_token(self) -> int:
        self._tokens += 1
        return self._tokens

    @staticmethod
    def _batch(events: list) -> list[dict]:
        out, size = [], 0
        for e in events:
            if len(out) >= BATCH_EVENTS_MAX or (out and size + e["size"] > REPORT_MAX_BYTES - REPORT_SLACK_BYTES):
                break
            out.append(json.loads(_dumps(e["event"])))
            size += e["size"]
        return out

    def _attempt_of(self, s: _Session, token: int) -> Attempt:
        a = s.attempt
        return Attempt(s.sid, a["id"], a["data"].encode("ascii"), a["seq"], len(a["keys"]), token,
                       a["first_at"] + RETRY_FOR_SECONDS if self.stops else float("inf"))

    def _held(self, name: str, token: int) -> bool:
        """(Under the state lock) The session's claim is this claim token's."""
        c = self._claims.get(name)
        return c is not None and c[0] == token

    def _sent(self, name: str, token: int) -> bool:
        """(Under the state lock; round 3, finding 1) The session's claim reserved a send, and this is its handle."""
        c = self._claims.get(name)
        return c is not None and c[1] is not None and c[1] == token

    def _end_claim(self, name: str, token: int) -> None:
        with self._lock:
            if self._held(name, token):
                del self._claims[name]

    def _mark_send(self, name: str, claim: "Claim") -> int:
        """(Under the state lock; round 3, finding 1) The claim's ONE send: refused if it reserved one already. Its
        handle's token (marked now, before the reservation's write, so a second call on the claim is refused)."""
        if not self._held(name, claim.token):
            raise ValueError("the claim is no longer held")
        if self._claims[name][1] is not None:
            raise ValueError("this claim has reserved its send already")
        self._claims[name][1] = self._next_token()
        return self._claims[name][1]

    def _handed(self, name: str, claim: "Claim", new: "_Session", send: int) -> "Attempt | None":
        """(Round 3, finding 2) The send handle, once its reservation is durable, unless its deadline passed while it
        was written (a stalled sync): then the claim ends and nothing is to be sent (the reservation stands, unsent:
        doubt at the next reservation, and the report is past its age anyway)."""
        attempt = self._attempt_of(new, send)
        if self.clock() >= attempt.send_by:
            self._end_claim(name, claim.token)
            return None
        return attempt

    @staticmethod
    def _backoff(tries: int, rng: Any) -> float:
        base = min(RETRY_MAX_SECONDS, RETRY_MIN_SECONDS * 2 ** min(max(tries, 1) - 1, 32))
        return max(RETRY_MIN_SECONDS, base * (0.75 + 0.25 * rng.random()))

    def _reserve(self, a: dict, now: float) -> None:
        """(Review round 2, findings 1 and 2) A send of this report, reserved before it goes and written with it: a
        try counted and the backoff set NOW (so a send whose outcome is never recorded, or whose claim is released,
        still costs its try and its wait), and an earlier send still unresolved (`pending`) written down as doubt."""
        a["doubt"] = a["doubt"] or a["pending"]
        a["pending"] = True
        a["tries"] += 1
        a["next_at"] = now + self._backoff(a["tries"], self.rng)

    def release(self, handle: "Claim | Attempt", maybe_sent: bool = True) -> None:
        """The caller's send under this claim has ENDED (or never started) without an answer to record: the claim
        ends. Its send was reserved (`begin`, `resend`): its try and its backoff are spent and, unresolved, it is
        doubt at the next send (review round 2, finding 2: no send escapes the bounds). `maybe_sent=False` (say it
        only when no byte of the report left): the reservation is given back, written first (if that write fails,
        the reservation stands). (Review round 2, finding 2) Taken under the session's write lock: a `record` being
        made durable finishes first, and this then finds its claim ended. A claim or an attempt whose claim has
        already ended or been replaced: nothing.
        (Round 3, finding 1) `handle` is the Claim, or the send handle `begin`/`resend` returned under it. Only that
        send handle can give its reservation back; a Claim (or an attempt shown in it) never gives anything back, so a
        send left unresolved by an earlier claim can never be refunded by a later one."""
        name = _name(handle.session_id)
        with self._session_lock(name):
            with self._lock:
                c = self._claims.get(name)
                if isinstance(handle, Attempt):
                    if not self._sent(name, handle.token):
                        return
                elif not self._held(name, handle.token):
                    return
                s = self._sessions.get(name)
                if (maybe_sent or not isinstance(handle, Attempt) or s is None or s.attempt is None
                        or s.attempt["id"] != handle.report_id or not s.attempt["pending"]):
                    del self._claims[name]
                    return
                a = dict(s.attempt)
                a |= {"pending": False, "tries": a["tries"] - 1, "next_at": self.clock()}
                new = _Session(s.sid, s.events, a, s.diag, s.diag_dropped, s.event_bytes)
            try:
                self._write(name, s, new)
            finally:
                self._end_claim(name, c[0])

    def resend(self, claim: Claim) -> Attempt | None:
        """The send of a claim's outstanding report (`claim.attempt`): reserved durably first (`_reserve`: a try, the
        backoff, the doubt of an earlier unresolved send), then the same bytes returned to send. None: the report is
        past its limits now (quarantined, written), or its deadline passed while the reservation was written, and the
        claim has ended. Raises OSError if the reservation could not be written (the claim then ends; nothing is to be
        sent). (Round 3, finding 1) One send per claim: a second `resend` (or a `begin`) on it is ValueError."""
        if claim.attempt is None:
            raise ValueError("this claim has no report out: `begin` it")
        name = _name(claim.session_id)
        with self._session_lock(name):
            with self._lock:
                s = self._sessions.get(name)
                if (s is None or s.attempt is None or s.attempt["id"] != claim.attempt.report_id
                        or not self._held(name, claim.token)):
                    raise ValueError("the claim is no longer held")
                send = self._mark_send(name, claim)
                now = self.clock()
                a = dict(s.attempt)
                if (r := _expired(a, now, self.stops)) is not None:
                    _, _, new = self._quarantine(s, a, r, now, expiry=True)
                    send = None
                else:
                    self._reserve(a, now)
                    new = _Session(s.sid, s.events, a, s.diag, s.diag_dropped, s.event_bytes)
            try:
                self._write(name, s, new)
            except BaseException:
                self._end_claim(name, claim.token)
                raise
            if send is None:
                self._end_claim(name, claim.token)
                return None
            return self._handed(name, claim, new, send)

    def begin(self, claim: Claim, body: dict) -> Attempt | None:
        """The report for a claim without one: `body` built by the caller from the claim's events (in order, all of
        them, as the hub takes them) and the session's status, with its `seq`. Gives it a fresh report id, persists
        its exact bytes and retry state, and only then returns them to send (J2). A body that carries `held` (a
        checkpoint: those keep their own path) or a `report_id`, or whose events are not the claim's, is ValueError.
        None (D2b, Part 0, F5: as `resend`): the reservation's write outlasted the report's deadline (`send_by`), so
        nothing is to be sent, and the claim has ended."""
        name = _name(claim.session_id)
        if claim.attempt is not None:
            raise ValueError("this claim already has its report")
        if (type(body) is not dict or "report_id" in body or "held" in body or type(body.get("seq")) is not int
                or type(body.get("events")) is not list or len(body["events"]) != len(claim.events)):
            raise ValueError("not a report body for this claim")
        rid = str(uuid.UUID(int=self.rng.getrandbits(128), version=4))
        data = _dumps(dict(body) | {"report_id": rid})
        if len(data) > REPORT_MAX_BYTES:
            raise ValueError("the report is larger than REPORT_MAX_BYTES")
        with self._session_lock(name):
            self._room(name)
            with self._lock:
                if not self._held(name, claim.token):
                    raise ValueError("the claim is no longer held")
                old = self._sessions.get(name)
                if old is not None and old.attempt is not None:
                    raise ValueError("the session already has a report out")
                if old is None and claim.events:
                    raise ValueError("the claim's events are gone")
                evs = old.events[:len(claim.events)] if old else []
                if [e["event"] for e in evs] != list(claim.events):
                    raise ValueError("the claim's events are not the session's oldest")
                if not _projections(body["events"], [e["event"] for e in evs]):
                    raise ValueError("the body's events are not the claim's, in order")
                send = self._mark_send(name, claim)     # (after the caller's checks: a bad body leaves it unused)
                try:
                    self._admit(name, old)      # (last: nothing after it can raise before the write)
                except JournalFull:
                    del self._claims[name]
                    raise
                now = self.clock()
                attempt = {"id": rid, "data": data, "seq": body["seq"], "keys": [e["key"] for e in evs],
                           "first_at": now, "tries": 0, "next_at": now, "history": [], "dropped": 0,
                           "quarantine": None, "doubt": False, "pending": False}
                self._reserve(attempt, now)     # (its first send, reserved in the same write)
                new = _Session(claim.session_id, old.events if old else [], attempt, old.diag if old else [],
                               old.diag_dropped if old else 0, old.event_bytes if old else 0)
            try:
                self._write(name, old, new)
            except BaseException:
                self._end_claim(name, claim.token)  # (not sent: before the rename nothing changed; after it, owed)
                raise
            return self._handed(name, claim, new, send)

    # -------------------------------------------------------- outcomes (J3)

    def record(self, attempt: Attempt, status: int | None, answer: Any = None, *, fallback: dict | None = None,
               rolled_back: bool = False, transient: bool = False) -> Decision:
        """What the hub answered to `attempt` (`status` None: no answer: a timeout or a connection that failed), made
        durable before it returns, and the claim ended:
        - 2xx with a valid receipt for THIS report id (`applied`, `stale`, or `replayed` with its receipt): CLEARED,
          its events gone, and the items the hub said it ignored kept as a diagnostic IN THE SAME WRITE. A replay
          carries no answer (no state, no steer authority): `Decision.answer` is None for it.
        - no answer, 429, 5xx, 408, any other status, or a 2xx without a matching receipt: RETRY, the same bytes,
          after a jittered backoff from RETRY_MIN to RETRY_MAX seconds; past RETRY_FOR seconds from its first send (or
          RETRY_TRIES_MAX tries) QUARANTINED.
        - 409 (the hub holds this id for other bytes): QUARANTINED.
        - 400, 404, 422: the hub did not apply it (definitive). `rolled_back` (the caller's word: the hub no longer
          names report ids): PAUSED, nothing changes, the report waits for a hub that takes ids. `fallback` (the
          caller's next compatibility rung, built from the original body, without `report_id`): FALLBACK, a NEW report
          id is persisted for it (same events, same retry age). Neither: QUARANTINED.
        Never raises for the hub's answer; raises OSError if the decision could not be made durable (the claim then
        ends, the attempt unchanged on disk or its sync owed).
        (Sol's review, finding 3) Only the claim this attempt was handed out under completes it: a late completion
        from an earlier claim is NOT_CURRENT and changes nothing. The claim is kept until the decision is durable,
        so no other sender can claim the session's old state while it is being written. (Round 3, finding 1) Only
        the send handle `begin` or `resend` returned completes it: an attempt shown in a Claim, never reserved, is
        NOT_CURRENT."""
        name = _name(attempt.session_id)
        with self._session_lock(name):
            with self._lock:
                s = self._sessions.get(name)
                if (s is None or s.attempt is None or s.attempt["id"] != attempt.report_id
                        or not self._sent(name, attempt.token)):
                    return Decision(NOT_CURRENT)
                now = self.clock()
                a = dict(s.attempt)
                # (D2b review, finding 6) `transient`: the caller's word that this refusal is not the hub's (a bare
                # 404 of a proxy or a route): retried as a failed call, never taken as definitive
                kind, decision, new = self._decide(s, a, None if transient else status, answer, fallback,
                                                   rolled_back, now, what=str(status) if transient else None)
            try:
                self._write(name, s, new)
            finally:
                with self._lock:
                    if self._sent(name, attempt.token):
                        del self._claims[name]
            return decision

    def _decide(self, s: _Session, a: dict, status, answer, fallback, rolled_back, now, what: str | None = None):
        what = what or ("no answer" if status is None else str(status) if type(status) is int else "a malformed status")
        receipt = (_receipt(answer, a["id"], s.sid, [e["event"] for e in s.events[:len(a["keys"])]])
                   if type(status) is int and 200 <= status < 300 else None)
        if receipt is not None:
            outcome, ignored = receipt
            n = len(a["keys"])
            diag, dropped = list(s.diag), s.diag_dropped
            if ignored:
                diag.append({"report_id": a["id"], "at": now, "outcome": outcome, "ignored": list(ignored[:IGNORED_MAX]),
                             "more": max(0, len(ignored) - IGNORED_MAX)})
                while len(diag) > DIAG_MAX:
                    diag.pop(0)
                    dropped += 1
            new = _Session(s.sid, s.events[n:], None, diag, dropped, s.event_bytes - sum(e["size"] for e in s.events[:n]))
            fresh = outcome in ("applied", "stale")
            return CLEARED, Decision(CLEARED, outcome, True, answer if fresh else None, tuple(ignored)), new
        # (Review round 2, finding 1) this send's try was counted at its reservation; its outcome resolves it
        a["pending"] = False
        a["history"] = (a["history"] + [{"at": now, "what": what}])
        while len(a["history"]) > HISTORY_MAX:
            a["history"].pop(0)
            a["dropped"] += 1
        if not (type(status) is int and status in NOT_APPLIED):
            # (Sol's review, finding 1) this send may have committed at the hub: written down, never cleared again
            a["doubt"] = True
        if status in (400, 404, 422) and (r := _expired(a, now, self.stops)) is not None and (
                rolled_back or (fallback is not None and not a["doubt"])):
            # (Sol's review, finding 2) past its limits no rung is sent and nothing waits for a hub that takes ids.
            # (The owner's decision) set aside for its age, not refused, when within its limits it would have paused
            # or taken its next rung: marked `expiry`, so a journal restored under RETRY_KEEP sends it again. Any
            # other refusal past the limits keeps its own disposition below (review of 1abae9d: the hub's 404 stays
            # "404", the evidence `forget` takes)
            return self._quarantine(s, a, f"{r} ({what})", now, expiry=True)
        if status in (400, 404, 422):
            if rolled_back:
                # (no try is spent: the report waits, unchanged, for a hub that takes ids)
                a |= {"tries": a["tries"] - 1, "next_at": now}
                new = _Session(s.sid, s.events, a, s.diag, s.diag_dropped, s.event_bytes)
                return PAUSED, Decision(PAUSED, reason=what), new
            # (Sol's review, finding 1) a refusal speaks for its own request only: a new id is minted for a
            # compatibility rung only while no send of this id may have committed; else the report is quarantined
            if fallback is not None and not a["doubt"]:
                ok = (type(fallback) is dict and "report_id" not in fallback and "held" not in fallback
                      and fallback.get("seq") == a["seq"] and type(fallback.get("events")) is list
                      and _projections(fallback["events"], [e["event"] for e in s.events[:len(a["keys"])]]))
                if not ok:
                    # (Sol's review, finding 4) a caller's error: nothing recorded, its claim still held
                    raise ValueError("the fallback is not this report's events, in order, as the hub takes them")
                if ok:
                    rid = str(uuid.UUID(int=self.rng.getrandbits(128), version=4))
                    data = _dumps(dict(fallback) | {"report_id": rid})
                    if len(data) <= REPORT_MAX_BYTES:
                        a |= {"id": rid, "data": data, "next_at": now}
                        new = _Session(s.sid, s.events, a, s.diag, s.diag_dropped, s.event_bytes)
                        return FALLBACK, Decision(FALLBACK, reason=what, next_at=now), new
            return self._quarantine(s, a, what, now)
        if status == 409:
            return self._quarantine(s, a, what, now)
        if (r := _expired(a, now, self.stops)) is not None:
            return self._quarantine(s, a, f"{r} ({what})", now, expiry=True)
        a["next_at"] = now + self._backoff(a["tries"], self.rng)
        new = _Session(s.sid, s.events, a, s.diag, s.diag_dropped, s.event_bytes)
        return RETRY, Decision(RETRY, reason=what, next_at=a["next_at"]), new

    def discard(self, session_id: str, report_id: str) -> bool:
        """A PERSON's decision, never the sender's: `give_up`, True when it was done."""
        return self.give_up(session_id, report_id) is not None

    def give_up(self, session_id: str, report_id: str) -> dict | None:
        """A PERSON's decision, never the sender's (`board report-discard`, through report_held.py): the session's
        HELD report `report_id` (quarantined, or past its limits under stop_after_24h) and the events in it are given
        up, so that the session's later events can go, in order. Re-checked here, under the session's write lock: the
        report must be the session's own report out, held, and not claimed. Recorded as a diagnostic (`outcome`
        "discarded") naming, for each event given up, its kind and message number (no payload), with why it was held,
        so the loss stays visible. Returns {"events": the number given up (the session's oldest), "reason": why it
        was held, "synced": False when its write was installed but a sync after its rename failed (owed; repair pays
        it), "replacement": the events put in its place (`_in_place_of`), in order}, or None: nothing done (no such
        report, not held, or claimed). Raises only when NOTHING changed."""
        name = _name(session_id)
        with self._session_lock(name):
            with self._lock:
                s = self._sessions.get(name)
                if s is None or s.attempt is None or s.attempt["id"] != report_id or name in self._claims:
                    return None
                a = s.attempt
                reason = a["quarantine"]["reason"] if a["quarantine"] is not None else _expired(a, self.clock(),
                                                                                                  self.stops)
                if reason is None:
                    return None
                n = len(a["keys"])
                given = [_kind_message(e) | {"why": f"{DISCARDED_WHY} (held: {reason})"[:200]} for e in s.events[:n]]
                diag = (s.diag + [{"report_id": report_id, "at": self.clock(), "outcome": "discarded",
                                   "ignored": given[:IGNORED_MAX], "more": max(0, len(given) - IGNORED_MAX)}])
                dropped = s.diag_dropped + max(0, len(diag) - DIAG_MAX)
                # (Independent review S1) In the report's place, at the head of the session, under the same keys and in
                # the same order: what tells the hub the truth without the discarded result (`_in_place_of`); sent
                # as a NEW report, under a new id, by the ordinary path
                repl = [{"key": e["key"], "event": r, "size": len(_dumps(r))}
                        for e in s.events[:n] if (r := _in_place_of(e["event"], reason)) is not None]
                rest = s.events[n:]
                new = _Session(s.sid, repl + rest, None, diag[-DIAG_MAX:], dropped,
                               sum(e["size"] for e in repl) + sum(e["size"] for e in rest))
                replacement = [json.loads(_dumps(e["event"])) for e in repl]
            try:
                self._write(name, s, new)
            except Exception:
                # (Sol's review of e41a2a6) Whether it was given up is this journal's own fact, never inferred from a
                # view that moves with the clock: `_write` installs the new state only when its rename was done and
                # a sync after it failed (its sync owed, repair pays it). Installed: done, said `synced` False.
                # Otherwise nothing changed: the error goes to the caller and the report stays held.
                with self._lock:
                    installed = self._sessions.get(name) is new
                if not installed:
                    raise
                return {"events": n, "reason": reason, "synced": False, "replacement": replacement}
            return {"events": n, "reason": reason, "synced": True, "replacement": replacement}

    def holds(self, session_id: str, report_id: str) -> bool:
        """(Independent review N1) Whether `report_id` is the session's report out and HELD now: memory only, no I/O,
        no session lock. A cheap first look (`give_up` re-checks under the session's write lock)."""
        name = _name(session_id)
        with self._lock:
            s = self._sessions.get(name)
            a = s.attempt if s is not None else None
            return (a is not None and a["id"] == report_id
                    and (a["quarantine"] is not None or _expired(a, self.clock(), self.stops) is not None))

    def held(self) -> list[dict]:
        """(`board report-held`, through report_held.py) Every session's HELD report: quarantined (the hub refused it,
        or its file says so) or past its limits under stop_after_24h. Per report: the session, its id, why it is
        held, since when, how long it has waited from its first send, its tries, the kind and message number of each
        event it carries (at most BATCH_EVENTS_MAX: a report's bound) and of the first HELD_BEHIND_SHOWN events waiting
        behind it, with both totals. NO payload: no text, detail, meta or bytes. (Sol's review of dcffa87) Bounded per
        report: SESSIONS_MAX reports of it stay well under report_held.MAX_STATUS_BYTES, whatever waits behind them."""
        now = self.clock()
        out = []
        with self._lock:
            for _, s in sorted(self._sessions.items()):
                a = s.attempt
                if a is None:
                    continue
                if a["quarantine"] is not None:
                    reason, since = a["quarantine"]["reason"], a["quarantine"]["at"]
                else:
                    reason, since = _expired(a, now, self.stops), a["first_at"] + RETRY_FOR_SECONDS
                    if reason is None:
                        continue
                n = len(a["keys"])
                out.append({"session_id": s.sid, "report_id": a["id"], "reason": reason[:HELD_REASON_MAX],
                            "expiry": a["quarantine"] is None or a["quarantine"].get("expiry") is True,
                            # (Independent review S2) no age: the view changes only when what it says changes; the
                            # command computes how long it has waited from `first_at`
                            "since": since, "first_at": a["first_at"], "tries": a["tries"],
                            "events": [_kind_message(e) for e in s.events[:min(n, BATCH_EVENTS_MAX)]],
                            "events_total": n,
                            "behind": [_kind_message(e) for e in s.events[n:n + HELD_BEHIND_SHOWN]],
                            "behind_total": len(s.events) - n})
        return out

    def forget(self, session_id: str, evidence: str) -> int | None:
        """(D2b, Part 0, F1; Sol's plan check, item 3) Drop a session's work for which delivery can no longer
        proceed, on AUTHORITATIVE evidence only (never because a listing omits the session: listings omit ended
        sessions, and the hub still takes their ends, their worktree removals and replays of earlier commits).
        `evidence` UNKNOWN_SESSION: the hub answered this session's report 404 (it does not know the session, so it
        keeps no receipt for it either), and that report is quarantined for it. Serialised with the sender and with
        publication: taken under the session's write lock, refused (None) while the session is claimed or when the
        evidence is not there. What a person keeps: one diagnostic (`outcome` "forgotten") naming the report and,
        for every event dropped, its kind and message number, with the disposition; the session then holds
        diagnostics only (evictable at the cap, counted when evicted). Returns the number of events dropped: the
        session's oldest, so that a caller's mirror loses exactly those (a later event, committed once this returns,
        is a new batch the forget never covered; second review of 612f9dd, finding 3)."""
        if evidence != UNKNOWN_SESSION:
            raise ValueError("forget takes the hub's 404 for the session as its evidence")
        name = _name(session_id)
        with self._session_lock(name):
            with self._lock:
                s = self._sessions.get(name)
                if (s is None or name in self._claims or s.attempt is None or s.attempt["quarantine"] is None
                        or s.attempt["quarantine"]["reason"] != "404"):
                    return None
                items = [{"kind": e["event"].get("kind") if type(e["event"].get("kind")) is str else None,
                          "message": e["event"].get("message") if type(e["event"].get("message")) is int else None,
                          "why": FORGOTTEN_WHY} for e in s.events]
                diag = s.diag + [{"report_id": s.attempt["id"], "at": self.clock(), "outcome": "forgotten",
                                  "ignored": items[:IGNORED_MAX], "more": max(0, len(items) - IGNORED_MAX)}]
                dropped = s.diag_dropped + max(0, len(diag) - DIAG_MAX)
                new = _Session(s.sid, [], None, diag[-DIAG_MAX:], dropped, 0)
            self._write(name, s, new)
            return len(s.events)

    @staticmethod
    def _quarantine(s: _Session, a: dict, reason: str, now: float, expiry: bool = False):
        # (`expiry`: set aside under RETRY_STOP for its age or tries, not refused: RETRY_KEEP sends it again)
        a["quarantine"] = {"reason": reason, "at": now} | ({"expiry": True} if expiry else {})
        new = _Session(s.sid, s.events, a, s.diag, s.diag_dropped, s.event_bytes)
        return QUARANTINED, Decision(QUARANTINED, reason=reason), new

    def next_due(self, status_due: Iterable[str] = (), takes_ids: bool = True,
                 skip: Iterable[str] = ()) -> float | None:
        """When `claim` would next offer something (now, if something is ready), or None: nothing waits. A claimed
        session counts once its claim ends (`record`, `release`). The same rule as `claim` (`_due_at`), and the same
        `takes_ids` (D2b, Part 0, F5): False, nothing is due, since `claim` would refuse everything; and its `skip`."""
        if not takes_ids:
            return None
        status_due = {_name(s): s for s in status_due if type(s) is str and s}
        held = {_name(s) for s in skip if type(s) is str and s}
        now = self.clock()
        with self._lock:
            best = None
            for name in (set(self._sessions) | set(status_due)) - held:
                t = self._due_at(name, self._sessions.get(name), now, status_due)
                if t is not None:
                    t = max(now, t)
                    best = t if best is None else min(best, t)
            return best

    def blocked(self, session_id: str) -> bool:
        """(D2b) Nothing of this session can be sent until a person acts: its file is damaged, or its report out is
        quarantined or past its limits (its later events, a status-only report included, wait behind it)."""
        name, now = _name(session_id), self.clock()
        with self._lock:
            if name in self._damaged:
                return True
            s = self._sessions.get(name)
            a = s.attempt if s is not None else None
            return a is not None and (a["quarantine"] is not None or _expired(a, now, self.stops) is not None)

    def pending(self) -> list[tuple[str, list[dict]]]:
        """(D2b, W1) Every session's events not yet taken by the hub, oldest first (copies), for the runner to see at
        its start what is already durable here, before any listing is reconciled (so no LOST is made for a turn
        whose end is held). In memory only: never logged."""
        with self._lock:
            return [(s.sid, [json.loads(_dumps(e["event"])) for e in s.events])
                    for _, s in sorted(self._sessions.items()) if s.events]

    # -------------------------------------------------------- a person's view (J5)

    def view(self) -> dict:
        """Pending and quarantined reports, for the node's status: per session its waiting events (counts and message
        numbers), its report out (id, tries, first and next time, its history of outcomes), the quarantined one with
        its reason, the items the hub said it ignored, and any damage. NO payload: no event text, detail, meta or
        body bytes, and no exception text (an errno or an exception's type at most)."""
        now = self.clock()
        with self._lock:
            out = []
            for name, s in sorted(self._sessions.items()):
                row: dict[str, Any] = {"session_id": s.sid, "events": len(s.events),
                                       "messages": sorted({e["event"].get("message") for e in s.events
                                                           if type(e["event"].get("message")) is int})}
                if s.attempt is not None:
                    a = s.attempt
                    row["report"] = {"report_id": a["id"], "events": len(a["keys"]), "tries": a["tries"],
                                     "first_at": a["first_at"], "next_at": a["next_at"],
                                     "history": [dict(h) for h in a["history"]], "history_dropped": a["dropped"],
                                     # (D2b, Part 0, F2; Sol's plan check, item 1) refused and expired apart: a
                                     # refusal is the hub's word; expiry only stops automatic sending (24 hours),
                                     # the report kept whole and visible until a person discards it
                                     "quarantined": dict(a["quarantine"]) if a["quarantine"] else None,
                                     "expired": ({"reason": r, "since": a["first_at"] + RETRY_FOR_SECONDS}
                                                 if (r := _expired(a, now, self.stops)) else None),
                                     # (the owner's decision) how long it has waited, so a long outage shows
                                     "waiting_seconds": max(0.0, now - a["first_at"])}
                if s.diag or s.diag_dropped:
                    row["ignored"] = [{"report_id": d["report_id"], "at": d.get("at"), "outcome": d.get("outcome"),
                                       "items": [dict(i) for i in d["ignored"] if type(i) is dict],
                                       "more": d.get("more", 0)} for d in s.diag]
                    row["ignored_dropped"] = s.diag_dropped
                if s.unsynced:
                    row["unsynced"] = True
                out.append(row)
            return {"sessions": out, "damaged": [{"file": f"{n}.json", "why": why} for n, why in
                                                  sorted(self._damaged.items())],
                    "retry": self.retry,
                    "torn_dropped": len(self.torn), "stray": len(self.stray),
                    # (D2b, Part 0, F3) sync debt and leftovers, shown: repair() pays them
                    "sync_owed": self._dir_owed or any(s.unsynced for s in self._sessions.values()),
                    "temporary_left": len(self._tmp_left), "diagnostics_evicted": self._evicted_diag,
                    "event_bytes": self._total_event_bytes(), "bounds": {
                        "sessions": SESSIONS_MAX, "event_bytes": TOTAL_EVENT_BYTES_MAX,
                        "session_events": SESSION_EVENTS_MAX}}


# (Sol's review, finding 7) What a terminal event must keep when it is larger than any the hub takes.
OUTCOME_FIELDS = ("kind", "message", "ok", "delivered", "answered", "restarted_by", "denials", "detail")
CUT_NOTE = " [cut by the node: the event was too large to report whole]"


def _fit(event: dict) -> tuple[dict, bool]:
    """(Sol's review, finding 7) The event as stored: itself when it is within EVENT_MAX_BYTES (everything the hub
    takes is); else (only an event the hub would refuse whole) its outcome fields, its detail cut to 300
    characters, its tool names if they are small, and its reply cut to what the hub takes and to what fits, with a
    note; its meta and steer extension left out. True: it was cut (the caller records a diagnostic)."""
    if len(_dumps(event)) <= EVENT_MAX_BYTES:
        return event, False
    kept = {k: event[k] for k in OUTCOME_FIELDS if k in event}
    if type(kept.get("detail")) is str:
        kept["detail"] = kept["detail"][:300]
    if "denials" in kept and len(_dumps(kept["denials"])) > 64 * 1024:
        kept["denials"] = []
    if "detail" in kept and type(kept["detail"]) is not str:
        kept["detail"] = ""
    text = event.get("text")
    if type(text) is str:
        t = text.encode("utf-8", "surrogatepass")[:HUB_REPLY_BYTES - len(CUT_NOTE)].decode("utf-8", "ignore")
        while t and len(_dumps(kept | {"text": t + CUT_NOTE})) > EVENT_MAX_BYTES:
            t = t[:len(t) // 2]
        kept["text"] = t + CUT_NOTE
    if len(_dumps(kept)) > EVENT_MAX_BYTES:     # (only fields no node event has at this size: the bare outcome)
        kept = {k: kept[k] for k in ("kind", "message", "ok", "delivered", "answered")
                if k in kept and len(_dumps(kept[k])) <= 256}
    return kept, True


# (Sol's review, finding 4) The only fields a sent event may leave out of the journal's: what node_sessions'
# compatibility projections drop for a hub that does not name them (`_for_hub`: answered, restarted_by, steer) and
# the ladder's rungs (`_rung_two`, `_rungs`: the steer extension). Nothing is changed or added.
PROJECTABLE = frozenset({"answered", "restarted_by", "steer"})


def _projections(sent: Any, stored: list) -> bool:
    """`sent` is `stored`, event by event and in order, each with at most PROJECTABLE fields left out and every other
    field equal: so the events a receipt clears are exactly the ones the report carried."""
    if type(sent) is not list or len(sent) != len(stored):
        return False
    for x, e in zip(sent, stored):
        if (type(x) is not dict or not set(x) <= set(e) or not set(e) - set(x) <= PROJECTABLE
                or any(_dumps(x[k]) != _dumps(e[k]) for k in x)):     # (as JSON: true is not 1)
            return False
    return True


def _expired(a: dict, now: float, stops: bool) -> str | None:
    """(Sol's review, finding 2) A report past its limits, as of `now`: never handed out again, whatever happened
    since (a restart after days offline, a rollback, a fallback), since the hub keeps its receipt for
    hosted.REPORT_RECEIPT_SECONDS (48 h) only and a resend after that could apply it twice. An answer to a send
    already under way is still taken (`record` reads a valid receipt first). The reason, or None. (The owner's
    decision of 2026-11-30) Only under RETRY_STOP (`stops`): under RETRY_KEEP there are no such limits, the cost
    accepted (a retry past the hub's 48 hours is taken as new)."""
    if a["quarantine"] is not None or not stops:
        return None
    if now - a["first_at"] >= RETRY_FOR_SECONDS:
        return f"past its {RETRY_FOR_SECONDS / 3600:g} hours after {a['tries']} tries"
    if a["tries"] >= RETRY_TRIES_MAX:
        return f"still failing after {a['tries']} tries"
    return None


IGNORED_WHY = frozenset({"unknown", "settled", "ended"})     # hosted._ignored_end's reasons


def _receipt(answer: Any, report_id: str, session_id: str, events: list) -> tuple[str, list] | None:
    """A valid receipt for exactly this report, as (outcome, ignored items), or None (then nothing is cleared).
    (Sol's review, finding 8) Its shape is the hub's (hosted._report_answer, hosted._replayed): `applied` and
    `stale` name THIS session (their answer is the session's view, passed to the caller); `replayed` carries its
    receipt. Every ignored item is the hub's exactly ({index, kind, message, why}) and names one of the events this
    report carried (`events`, as the journal holds them, in order): its index, once, with that event's kind (a
    turn's end) and message, for one of the hub's reasons. (Review round 2, finding 3) Total over any JSON value:
    every field's type is checked before it is hashed, looked up or compared, so nothing here raises."""
    if type(answer) is not dict or type(answer.get("report_id")) is not str or answer["report_id"] != report_id:
        return None
    outcome = answer.get("outcome")
    if outcome in ("applied", "stale"):     # (tuples compare by ==, never hash: any value is safe here)
        if type(answer.get("session_id")) is not str or answer["session_id"] != session_id:
            return None
        ignored = answer.get("ignored")
    elif outcome == "replayed":
        r = answer.get("receipt")
        if type(r) is not dict or type(r.get("outcome")) is not str or r["outcome"] not in ("applied", "stale"):
            return None
        ignored = r.get("ignored")
    else:
        return None
    if type(ignored) is not list:
        return None
    seen, out = set(), []
    for i in ignored:
        if type(i) is not dict or set(i) != {"index", "kind", "message", "why"}:
            return None
        x = i["index"]
        if type(x) is not int or not 0 <= x < len(events) or x in seen:
            return None
        e = events[x]
        if type(i["kind"]) is not str or type(i["why"]) is not str or not (
                i["message"] is None or type(i["message"]) is int):
            return None
        if (i["kind"] != "turn_ended" or e.get("kind") != "turn_ended" or i["why"] not in IGNORED_WHY
                or _dumps(i["message"]) != _dumps(e.get("message"))):
            return None
        seen.add(x)
        out.append({"index": x, "kind": i["kind"], "message": i["message"], "why": i["why"]})
    return outcome, out
