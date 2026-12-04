"""(Ownership C3-2c-b) The node's durable outbox of supervised runs' terminal DISPOSITIONS: "the hub's attempt X of
run R was released (its leader's exit code N, or unknown)", kept until the hub has taken it, across node restarts.
DESIGN_NOTES "Ownership C3-2c-b: the hub owns a supervised run's attempt (dark)" has the rules.

INERT until wired: no production code imports it (tests/test_c3_2c_b_foundations.py pins that), and nothing in the
node writes one yet.

Why it exists (2c-a's crash gap, A7). A supervised attempt is released only after its proof AND the durable removal of
its launch record (the record is what fences its checkout after a restart). A node that dies between that removal and
its report to the hub leaves nothing that says which attempt was released: the hub would hold it for ever. So the
disposition is made durable HERE, keyed by the hub's attempt, in TWO steps around the record's removal (B8):
- `prepare` (before the removal): the disposition, PREPARED. A prepared disposition is never sent: the removal may
  still fail (and then nothing is released).
- the launch record's durable removal (the caller's: shimlaunch / shimrestore);
- `_sendable` (after it; private, reached only through `release` and `resume`): the same disposition, SENDABLE. Only
  a sendable one is ever sent.
- `taken` (after the hub's acknowledgement of that exact attempt): removed. A hub that committed and whose answer was
  lost gets the same report again: the hub's side is idempotent.
- `refused` (the hub refused it for good, a 4xx): kept, REFUSED, visible, never sent again and never dropped silently.
`reconcile` (a restart, before anything is sent) resumes from either side of the removal: a PREPARED disposition whose
launch record is still in the journal stays prepared (its owner removes the record again, on its proof); one whose
record is gone has the journal's directory synced (an unlink whose directory sync failed is completed), then is made
SENDABLE; a sync that fails leaves it prepared.

Apart from the launch journal on purpose (B7): the journal keeps its meaning (a record restored from it installs a
fence), and an unacknowledged disposition never fences a proved and released checkout. Apart from the sessions' report
journal too: the same durability rules (a private 0700 directory, a file written whole to a temporary name, synced,
renamed, the directory synced; only a write that RETURNS is durable), none of its sequencing, fallback or expiry.

One file per hub attempt, `<hub attempt>.json`. No lock: an attempt has one owner at a time (its proof worker
prepares, then the node's loop makes it sendable, sends it and removes it), and different attempts never share a
file. (Sol's review of 2079517, finding 4) Each write has a temporary name of its own, a scan (`load`) never removes
one, and only `sweep_temporaries` (start-up, before any worker) does; the integration (C3-2c-b's second PR) must still
serialize the mutations of one attempt (its one owner) and pin that. No logging here: errors are raised (the caller
logs facts only).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
from dataclasses import asdict, dataclass
from typing import Any, Callable

from . import shimjournal
from .shimjournal import _check_private, _fullsync, _sync_dir, _write_all

VERSION = 1
OUTBOX_DIR = "run-outbox"       # under the node's data directory, beside shim-journal
PREPARED, SENDABLE, REFUSED = "prepared", "sendable", "refused"
# (Sol's check of 17814fa) a prepared disposition whose removal the restore worker REFUSED (the record gone by another
# hand, replaced, or back): kept as evidence, never resumed, never sent
VOIDED = "voided"
RELEASED = "released"
BY_PROOF, BY_PERSON = "proof", "person"
# (Sol's approval of b4136c0, finding 1) `release`'s one acknowledgment that the launch record's removal is durable
RECORD_REMOVED = "run_outbox: the launch record's removal is durable"
# (The PR bot's finding on 06af4bf) The bounds of every field an entry accepts, in characters, and ENTRY_MAX sized from
# them: an entry `check` accepts is storable in EVERY state (prepared, sendable, sealed, refused) and read back by
# `load`. An entry is written as ASCII JSON, where one character costs at most ESCAPED bytes (a character outside the
# BMP: a surrogate pair, `😀`). Unbounded text: the error, the cwd and the checkout's detail and path, each
# bounded here; the rest is fixed-size (ids of 32 hex, a run id of at most RUN_ID_LIMIT ASCII characters, an exit code
# of 32 bits, words, booleans) and within FIXED_MAX with the keys and punctuation.
ERROR_LIMIT = 300               # the error's characters (a longer one is cut to this BEFORE it is sealed)
DETAIL_LIMIT = 300              # the checkout detail's characters (main's `checkout_state` cut)
PATH_LIMIT = 4096               # a cwd's or the checkout path's characters (main's `checkout_state` cut)
RUN_ID_LIMIT = 200              # shimjournal.RUN_ID
ESCAPED = 12                    # bytes one character can take, escaped
FIXED_MAX = 2048                # everything else, keys and punctuation included (about 400 at most)
ENTRY_MAX = ESCAPED * (ERROR_LIMIT + DETAIL_LIMIT + 2 * PATH_LIMIT) + RUN_ID_LIMIT + FIXED_MAX   # 107,752 bytes
FINDER_FILE = shimjournal.FINDER_FILE
_NAME = re.compile(r"([0-9a-f]{32})\.json")
_TMP = re.compile(r"([0-9a-f]{32})\.json\.[0-9a-f]{16}\.tmp")     # (one per write: finding 4)
_KEYS = frozenset({"v", "run_id", "hub_attempt", "launch_id", "phase", "disposition", "exit_code", "go", "by",
                   "refused_status", "error", "cwd", "checkout", "sealed"})
_CHECKOUT_KEYS = frozenset({"clean", "detail", "path"})


def storable_cwd(cwd: Any) -> str | None:
    """A checkout directory as an entry can keep it (an absolute path of at most PATH_LIMIT characters, no NUL), else
    None: the report then names NO checkout (as main's does when it cannot inspect one), never a cut one, and the
    attempt's outcome is still written (a path no entry could hold never keeps it from being released)."""
    ok = type(cwd) is str and os.path.isabs(cwd) and "\0" not in cwd and len(cwd) <= PATH_LIMIT
    return cwd if ok else None


def _checkout_ok(c: Any) -> bool:
    return c is None or (type(c) is dict and set(c) <= _CHECKOUT_KEYS and type(c.get("clean")) is bool
                         and type(c.get("detail", "")) is str and len(c.get("detail", "")) <= DETAIL_LIMIT
                         and type(c.get("path", "")) is str and len(c.get("path", "")) <= PATH_LIMIT)


def is_attempt(value: Any) -> bool:
    """A hub attempt id's shape (32 lowercase hex), for the node's side that names none of the journal itself."""
    return shimjournal.is_attempt_id(value)


class OutboxUnreadable(Exception):
    """An outbox entry cannot be read, parsed or validated: `reason` names it (never its content)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Collision(ValueError):
    """(The independent review of 6ba07fa, ruling 1d) `prepare` met ANOTHER launch's disposition kept for the same hub
    attempt: nothing was written, and neither is ever sent as the other's. Its fields are ids only (no message text):
    the attempt, the launch whose entry is kept, the launch that asked."""

    def __init__(self, hub_attempt: str, kept_launch: str, launch: str):
        super().__init__("another launch's disposition is kept for this hub attempt")
        self.hub_attempt, self.kept_launch, self.launch = hub_attempt, kept_launch, launch


class Unreadable(str):
    """(The independent review of 6ba07fa, ruling 1b) One reason `load` gives for an entry it cannot read (a text, as
    before), and the hub attempt its FILE NAME names (`attempt`; None when the name is not an entry's): the attempt an
    unreadable entry still fences."""
    attempt: str | None

    def __new__(cls, text: str, attempt: str | None):
        self = super().__new__(cls, text)
        self.attempt = attempt
        return self


@dataclass(frozen=True)
class Disposition:
    """One supervised attempt's terminal disposition, as the hub is to be told it."""
    run_id: str
    hub_attempt: str
    launch_id: str                  # the local launch whose record's durable removal makes it sendable
    exit_code: int | None = None    # the leader's OBSERVED exit code; None: unknown (said so explicitly)
    go: bool | None = None          # True: GO confirmed; False: proved never started (a no-GO); None: not known
    by: str = BY_PROOF              # its supervisor's proof, or a person's release (`board node-release`)
    phase: str = PREPARED
    disposition: str = RELEASED
    refused_status: int | None = None   # (REFUSED) the hub's status
    # (C3-2c-b-2) what the report says beside: a parked attempt's error (fixed texts, or a launch failure's type and
    # text as main reports it), and the checkout an attached attempt ran in (inspected when the report is sent)
    error: str | None = None
    cwd: str | None = None
    # (Sol's review of 7dc7ffd, finding 5) the report's last fields, made durable ONCE before its first send (`seal`):
    # the checkout as inspected then, and the final error; every send of it, a replay after a restart included, is the
    # same body
    checkout: dict | None = None
    sealed: bool = False

    def to_json(self) -> dict:
        return {"v": VERSION} | asdict(self)

    def report(self) -> dict:
        """The report body the hub is sent for it (C3-2c-b's wire): ended, naming the attempt, with its exit code
        (or none: unknown), whether it ever got GO, who released it, and (as main's) its error or its checkout."""
        return ({"state": "ended", "attempt": self.hub_attempt, "disposition": self.disposition,
                 "exit_code": self.exit_code, "go": self.go, "released_by": self.by}
                | ({"error": self.error} if self.error else {})
                | ({"checkout": dict(self.checkout)} if self.checkout is not None else {}))

    def check(self) -> None:
        _from_json(self.to_json(), f"{self.hub_attempt}.json")


def _from_json(rec: Any, name: str) -> Disposition:
    def bad(why: str):
        return ValueError(f"{name}: {why}")
    m = _NAME.fullmatch(name)
    if m is None:
        raise bad("not an entry's name")
    if type(rec) is not dict or set(rec) != _KEYS or rec.get("v") != VERSION:
        raise bad("not an entry (its fields or version)")
    if not shimjournal.is_attempt_id(rec["hub_attempt"]) or rec["hub_attempt"] != m.group(1):
        raise bad("its hub attempt is not its name's")
    if not shimjournal.is_attempt_id(rec["launch_id"]):
        raise bad("its launch id is malformed")
    if type(rec["run_id"]) is not str or not shimjournal.RUN_ID.fullmatch(rec["run_id"]):
        raise bad("its run id is malformed")
    if rec["phase"] not in (PREPARED, SENDABLE, REFUSED, VOIDED) or rec["disposition"] != RELEASED:
        raise bad("its phase or disposition is unknown")
    code = rec["exit_code"]
    if not (code is None or (type(code) is int and -(2 ** 31) <= code < 2 ** 31)):
        raise bad("its exit code is malformed")
    go = rec["go"]      # (C3-2c-b-2, P0-8: by identity: JSON 0, 1 and 1.0 are no booleans)
    if not (go is None or go is True or go is False) or rec["by"] not in (BY_PROOF, BY_PERSON):
        raise bad("its go or its releaser is malformed")
    st = rec["refused_status"]
    # (Sol's check of dd7d687) exactly: an int (never a bool) of 400..499 when REFUSED, else None; anything else, of
    # any size, is a malformed entry (never one taken through `prepare` and then unstorable in its next state)
    if not ((type(st) is int and 400 <= st < 500) if rec["phase"] == REFUSED else st is None):
        raise bad("its refusal status is malformed")
    err, cwd = rec["error"], rec["cwd"]
    if not (err is None or (type(err) is str and 0 < len(err) <= ERROR_LIMIT)):
        raise bad("its error is malformed")
    if not (cwd is None or storable_cwd(cwd) == cwd):
        raise bad("its checkout is malformed")
    if not _checkout_ok(rec["checkout"]):
        raise bad("its checkout state is malformed")
    if type(rec["sealed"]) is not bool:
        raise bad("its seal is malformed")
    return Disposition(**{k: v for k, v in rec.items() if k != "v"})


class Outbox:
    def __init__(self, directory: Any):
        self.directory = os.path.abspath(os.fspath(directory))
        self._parent_synced = False

    def _path(self, hub_attempt: str, suffix: str = "") -> str:
        if not shimjournal.is_attempt_id(hub_attempt):
            raise ValueError("not a hub attempt id")
        return os.path.join(self.directory, f"{hub_attempt}.json{suffix}")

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

    def _store(self, d: Disposition) -> None:
        """`d` made durable: written whole to its temporary name (0600, never through a symlink), synced, renamed over
        its entry, then the directory synced. Raises on any failure (before the rename nothing changed)."""
        d.check()
        data = (json.dumps(d.to_json(), sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()
        if len(data) > ENTRY_MAX:
            raise ValueError("the entry is too large")
        self._make()
        # (Sol's review of 2079517, finding 4) a temporary name of this write's own: two writes never share one
        path, tmp = self._path(d.hub_attempt), self._path(d.hub_attempt, f".{secrets.token_hex(8)}.tmp")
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
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _sync_dir(self.directory)

    def get(self, hub_attempt: str) -> Disposition | None:
        """This attempt's entry, or None. Raises OSError or ValueError when it cannot be read whole."""
        try:
            os.lstat(self.directory)
        except FileNotFoundError:
            return None
        _check_private(self.directory)
        try:
            return self._read(os.path.basename(self._path(hub_attempt)))
        except FileNotFoundError:
            return None

    def _durable(self) -> None:
        """(Sol's review of 2079517, finding 1) An entry found in place may be one whose rename returned and whose
        directory sync then FAILED: its existence is not yet durable. Before an existing entry is answered as success,
        the directory (and, until once synced, its parent) is synced again; a sync that fails raises."""
        self._make()
        _sync_dir(self.directory)

    def prepare(self, d: Disposition, rearm: bool = False) -> Disposition:
        """(BEFORE the launch record's removal) `d`, PREPARED, durable. Idempotent: an entry already there for this
        attempt is kept as it is (a sendable or refused one never goes back to prepared) and returned, once its
        durability is re-established (`_durable`). (Sol's check of 164459f) A VOIDED one is made PREPARED again only
        with `rearm`: the FRESH authorization of a worker that has just read the very record again, right before its
        own unlink; any other prepare (`release`'s own) leaves it VOIDED."""
        old = self.get(d.hub_attempt)
        if old is not None:
            if old.launch_id != d.launch_id or old.run_id != d.run_id:
                raise Collision(d.hub_attempt, old.launch_id, d.launch_id)
            if old.phase == VOIDED and rearm:
                new = Disposition(**(asdict(d) | {"phase": PREPARED, "refused_status": None, "sealed": False,
                                                  "checkout": None}))
                self._store(new)
                return new
            self._durable()
            return old
        d = Disposition(**(asdict(d) | {"phase": PREPARED, "refused_status": None}))
        self._store(d)
        return d

    def _sendable(self, hub_attempt: str) -> Disposition | None:
        """(AFTER the launch record's durable removal; PRIVATE: C3-2c-b-2, P0-2) the prepared entry made SENDABLE,
        durable; one already sendable or refused is returned as it is, once durable (`_durable`); None when there is
        none. Reached only through `release` (after the caller's acknowledged removal) and `resume` (after it found
        the record gone and synced the journal's directory): the order lives there, in one place."""
        old = self.get(hub_attempt)
        if old is None:
            return None
        if old.phase != PREPARED:
            self._durable()
            return old
        new = Disposition(**(asdict(old) | {"phase": SENDABLE}))
        self._store(new)
        return new

    def release(self, d: Disposition, remove: Callable[[], Any]) -> Disposition | None:
        """(B8) THE order, in one place: `d` prepared and durable (or this raises, and nothing else is done), THEN the
        caller's durable removal of the launch record, THEN sendable. (Sol's approval of b4136c0, finding 1) `remove()`
        must answer exactly RECORD_REMOVED (the caller's explicit acknowledgment that the record's removal is durable;
        the caller maps its own outcomes, e.g. shimlaunch's REMOVED or RELEASED, to it); ANY other answer, a truthy one
        such as shimlaunch's KEPT included, or a raise: nothing more, the disposition stays prepared and is never sent.
        Returns the sendable disposition, or None when the removal was not acknowledged."""
        self.prepare(d)
        ack = remove()
        if not (type(ack) is str and ack == RECORD_REMOVED):
            return None
        return self._sendable(d.hub_attempt)

    def taken(self, hub_attempt: str) -> None:
        """(The hub acknowledged this exact attempt) removed: unlinked, then the directory synced. One already gone is
        no error. A prepared entry is never removed here (ValueError): it was never sent."""
        old = self.get(hub_attempt)
        if old is not None and old.phase == PREPARED:
            raise ValueError("a prepared disposition was never sent")
        try:
            os.unlink(self._path(hub_attempt))
        except FileNotFoundError:
            pass
        try:
            _sync_dir(self.directory)
        except FileNotFoundError:
            pass

    def seal(self, hub_attempt: str, error: str | None, checkout: dict | None) -> Disposition | None:
        """(Sol's review of 7dc7ffd, finding 5; the node's loop, before the FIRST send) a SENDABLE entry's last report
        fields made durable: its final error (or the one it has) and its checkout as inspected now. Once sealed it is
        never changed again (returned as it is, once durable): every send is the same body."""
        old = self.get(hub_attempt)
        if old is None:
            return None
        if old.phase != SENDABLE or old.sealed:
            self._durable()
            return old
        # (The PR bot's finding on 06af4bf) nothing given here can make the sealed entry unstorable: the error is cut to
        # ERROR_LIMIT BEFORE it is sealed (so every send carries the same cut), and a checkout outside the schema is
        # sealed as none (the report then names no checkout, never a cut one)
        new = Disposition(**(asdict(old) | {"sealed": True, "error": (error or old.error or None),
                                            "checkout": checkout if _checkout_ok(checkout) else None}))
        if new.error is not None:
            new = Disposition(**(asdict(new) | {"error": new.error[:ERROR_LIMIT]}))
        self._store(new)
        return new

    def void(self, hub_attempt: str) -> Disposition | None:
        """(Sol's check of 17814fa) The removal this PREPARED entry stood for was refused by its worker: made VOIDED,
        durably, so no later `resume` can take the record's absence for this node's own removal. Any other phase is
        returned as it is."""
        old = self.get(hub_attempt)
        if old is None or old.phase != PREPARED:
            return old
        new = Disposition(**(asdict(old) | {"phase": VOIDED}))
        self._store(new)
        return new

    def refused(self, hub_attempt: str, status: int) -> Disposition | None:
        """(The hub refused it for good: a 4xx) kept, REFUSED, with the status: visible, never sent again."""
        old = self.get(hub_attempt)
        if old is None:
            return None
        if old.phase != SENDABLE:
            self._durable()
            return old
        new = Disposition(**(asdict(old) | {"phase": REFUSED, "refused_status": int(status)}))
        self._store(new)
        return new

    def load(self) -> tuple[list[Disposition], list[str]]:
        """Every entry, and the reasons of those that cannot be read (named by path, never by content): an unreadable
        entry is kept, never removed or skipped silently. A temporary file is not an entry and is LEFT ALONE: a scan
        can run while a write is in flight (Sol's review of 2079517, finding 4); only `sweep_temporaries`, at the
        start, removes one. Absent directory: nothing."""
        try:
            os.lstat(self.directory)
        except FileNotFoundError:
            return [], []
        _check_private(self.directory)
        out, problems = [], []
        for name in sorted(os.listdir(self.directory)):
            if name == FINDER_FILE or _TMP.fullmatch(name):
                continue
            try:
                out.append(self._read(name))
            except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:
                what = f"errno {e.errno}" if isinstance(e, OSError) else type(e).__name__
                named = _NAME.fullmatch(name)
                problems.append(Unreadable(f"run outbox entry {os.path.join(self.directory, name)!r}: {what}",
                                           named.group(1) if named is not None else None))
        return out, problems

    def sweep_temporaries(self) -> None:
        """(START-UP ONLY, before any worker of this outbox runs: Sol's review of 2079517, finding 4) Every temporary
        file a write of an earlier process left (never renamed: nothing durable) removed. Never called while a write
        can be in flight."""
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return
        _check_private(self.directory)
        for name in names:
            if _TMP.fullmatch(name):
                try:
                    os.unlink(os.path.join(self.directory, name))
                except OSError:
                    pass

    def reconcile(self, journal: "shimjournal.Journal", skip: Any = frozenset(),
                  only: Any = None) -> tuple[list[Disposition], list[str]]:
        """(A restart, before anything is sent) `sweep_temporaries`, then `resume`: START-UP ONLY, before any worker
        can write. Returns every entry afterwards, and the reasons of the unreadable ones (as `load`). (Sol's check of
        72ec6de) `skip`: the hub attempts of the launches restored at this start, left PREPARED as every later pass
        leaves them (`resume`'s `skip`). (Sol's check of 0aa3bdf) `only`: as `resume`'s (an empty one promotes
        nothing: the caller's journal was not restored whole, so a record's absence there proves nothing)."""
        self.sweep_temporaries()
        return self.resume(journal, only=only, skip=skip)

    def resume(self, journal: "shimjournal.Journal", only: Any = None,
               skip: Any = frozenset()) -> tuple[list[Disposition], list[str]]:
        """Every PREPARED entry (of `only`'s hub attempts, when given) resumed from its side of the record's removal:
        its launch record still in the journal: it stays prepared (the record's owner, the restore watch, removes it
        on its proof and then makes it sendable); the record gone: the journal's directory synced (completing an
        unlink whose sync failed), then SENDABLE. A record that cannot be looked at, or a sync that fails, leaves it
        prepared. Returns every entry afterwards. (Sol's approval of b4136c0, finding 3) The RETRY path: it sweeps
        nothing and needs no restored launch, so it can be called again at any time after the start (a directory sync
        that failed at the start is retried here without restarting the node); for an attempt whose removal a live
        owner of this process may still be making, the caller leaves it out (`only`). (C3-2c-b-2, P0-8) Returns the
        entries and the reasons of the unreadable ones (as `load`), never dropping them. (P0-1) A journal DIRECTORY that
        does not exist holds no record: the node's own restore reads it as an empty journal (`Journal.load`), so nothing
        fences that launch's checkout again, and `Journal.remove` takes it as already gone (nothing to sync); here too.
        (Sol's check of 72ec6de) `skip`: attempts left prepared whatever `only` says (another launch of the same hub
        attempt is restored and held: an entry whose own record is absent is NOT that attempt's removal)."""
        entries, problems = self.load()
        out = []
        for d in entries:
            if d.phase == PREPARED and (only is None or d.hub_attempt in only) and d.hub_attempt not in skip:
                try:
                    gone = _absent(journal.directory) or journal.get(d.launch_id) is None
                    if gone:
                        journal.remove(d.launch_id, unlink=False)
                        d = self._sendable(d.hub_attempt) or d
                except (OSError, ValueError):
                    pass
            out.append(d)
        return out, problems

    def _read(self, name: str) -> Disposition:
        if _NAME.fullmatch(name) is None:
            raise ValueError("not an entry's name")
        path = os.path.join(self.directory, name)
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > ENTRY_MAX:
            raise ValueError("not a regular file of an entry's size")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            got = os.fstat(fd)
            if not stat.S_ISREG(got.st_mode) or (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
                raise ValueError("not the file that was looked at")
            data = os.read(fd, ENTRY_MAX + 1)
        finally:
            os.close(fd)
        if len(data) > ENTRY_MAX or not data.endswith(b"\n") or data.count(b"\n") != 1:
            raise ValueError("not one complete entry line")
        return _from_json(json.loads(data.decode("ascii")), name)


def _absent(path: str) -> bool:
    """(Sol's review of 7dc7ffd, finding 4) True only when a look says nothing is there (FileNotFoundError); any other
    failure to look raises (the caller keeps the disposition prepared), never taken as absence."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


def outbox_for(data_dir: Any) -> Outbox:
    """The node's outbox: `<data dir>/run-outbox` (beside the journal, `<data dir>/shim-journal`)."""
    return Outbox(os.path.join(os.fspath(data_dir), OUTBOX_DIR))
