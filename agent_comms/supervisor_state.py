"""(Supervisor review fixes, R3 (ii) and R5 S3; Sol's plan check, point 2) Where a node keeps its supervision state, and
which node process owns it. DESIGN_NOTES "Supervisor review fixes (before the switch)".

WHERE. ONE function decides it (`resolve`), once, at the node's start, before the restore: the supervised-launch journal
(`<root>/shim-journal`) and the supervisors' marker directory (`<root>/supervisor-markers`). The root is
`AGENT_COMMS_SUPERVISOR_STATE` (ENV) when it is set: an absolute path, resolved, which a LaunchAgent sets to a directory
outside every checkout (scripts/install-launchagents.py). Unset, it is the node's data directory (its log directory),
today's location, so tests and existing layouts are unchanged. The restore reads the journal there, and every launch
writes its record and its marker there (the production construction point takes them from here).

NEVER SILENTLY ABANDONED. A change of location must not leave records behind unseen: a node whose root is elsewhere
than records already journalled (at the data directory's own journal, or at the external root a pointer file says the
last such node used) closes admission for the whole node, naming both places. A person moves the records (no CLI of
theirs running) or points the variable back. An unusable value (relative, empty) closes admission too; it is never
replaced by the default.

WHO. `take` takes an exclusive `flock` on `<data dir>/node.lock` and, for an external root, on `<root>/node.lock` too,
so neither two node processes on one data directory nor two data directories on one external root can run. The data
directory's lock comes FIRST, before any of the migration state is read (Sol's review of 3ef583c, finding 2). Taken
before the restore, the status reset and any worker (`node._run`, before `Node(...)`); a second process is refused with
one clear line and does not start. The descriptors are close-on-exec (never inherited by a CLI or a supervisor) and are held
for the process's life: the kernel lets go of an flock when its last descriptor closes, so a node that crashes (even
SIGKILL) or exits releases them at once, and a stale lock file is harmless (its contents are only a diagnostic).
"""
from __future__ import annotations

import dataclasses
import errno
import fcntl
import json
import os
import secrets
import stat
import time
from dataclasses import dataclass
from typing import Any, Mapping

from . import shimjournal

ENV = "AGENT_COMMS_SUPERVISOR_STATE"
MARKER_DIR = "supervisor-markers"
LOCK_FILE = "node.lock"
POINTER_FILE = "supervisor-state.json"   # in the data directory, only while the root is external
ROOT_ID_FILE = "supervisor-root-id"     # (Sol's review of 80d67ae) in an external root: WHICH storage it is
BINDING_FILE = "supervisor-root-ids.json"   # (Sol's review of 20e2b57) in the data directory: root -> its storage id


@dataclass(frozen=True)
class State:
    """Where this node's supervision state is. `refusal`: why admission is closed for the whole node (an unusable
    location, or records left at another one), else None. `root_owned`: (Sol's review of 07fb81c, finding 1) False only
    when `take` could not lock an EXTERNAL root: its records may still be read, but this node does not own them, so it
    applies no proof to them and takes no person's release of them."""
    data_dir: str
    root: str
    journal: str
    markers: str
    external: bool
    refusal: str | None = None
    root_owned: bool = True
    recorded: bool = False      # (Sol's review of 874c511, finding 3) the pointer names this root: it was made before
    # (Sol's review of c6eea71, finding 1) the root's identity (device, inode) as `resolve` saw it, then as `take`
    # locked it (one directory, or the start is refused): the node's baseline for "still the same root"
    root_identity: tuple | None = None


def _has_records(journal_dir: str) -> bool:
    """Whether anything but Finder's file is in that journal directory (any entry could be a launch's record)."""
    try:
        names = os.listdir(journal_dir)
    except FileNotFoundError:
        return False
    except OSError:
        return True         # cannot look: the conservative answer
    return any(n != shimjournal.FINDER_FILE for n in names)


# (Sol's review of 39ea92c) the run outbox's directory under a root (run_outbox.OUTBOX_DIR; its own constant here, as
# this module stays apart from run_outbox: tests/test_c3_2c_c_2.py pins that the two agree)
OUTBOX_DIR = "run-outbox"


def _left_releases(root: str) -> bool:
    """(Sol's review of 39ea92c) Whether a run outbox at `root` holds anything (a release prepared or owed, a refused or
    voided one, an unreadable one, a write in flight): state a move must not leave behind, as a journal record. Its
    launch record may be gone already (removed after the disposition was prepared), so the journal alone cannot say."""
    # (Sol's review of 874c511, finding 2) the entry itself first: only nothing at its name is "no outbox"; a link
    # (dangling or not) or anything but a directory cannot be shown empty
    path = os.path.join(root, OUTBOX_DIR)
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return _has_records(path)


def _ident(path: str) -> tuple | None:
    """A directory's identity (device, inode), not through a link; None when it is not there or not a directory."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None


def _listable(root: str) -> bool:
    """(Sol's review of e245485) The root itself can be listed: missing (FileNotFoundError included) or unreadable is
    not, so its absence is never taken for an empty location."""
    try:
        os.listdir(root)
    except OSError:
        return False
    return True


def _was_locked(root: str) -> bool:
    """(Sol's review of ccc9624) A node's lock file is in `root` (anything else at its name fails `_lock` after)."""
    return os.path.lexists(os.path.join(root, LOCK_FILE))


def _regular_text(path: str) -> str | None:
    """A regular file's whole text, never through a link and never waited on; None when it cannot be read so."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)   # (as `_pointer`'s)
        with os.fdopen(fd, encoding="utf-8") as f:
            return f.read() if stat.S_ISREG(os.fstat(f.fileno()).st_mode) else None
    except (OSError, ValueError):
        return None


def _is_id(v: Any) -> bool:
    return isinstance(v, str) and len(v) == 32 and all(c in "0123456789abcdef" for c in v)


def _root_id(root: str) -> str | None:
    """(Sol's review of 80d67ae) The storage id written in `root` at its first use as a state root, else None."""
    got = _regular_text(os.path.join(root, ROOT_ID_FILE))
    return got.strip() if got is not None and _is_id(got.strip()) else None


def _bindings(data_dir: str) -> dict | None:
    """(Sol's review of 20e2b57) Each external root this data directory's node took -> the storage id it found or wrote
    there, in a file no older build writes (the pointer stays main's, so a downgrade that rewrites it loses nothing).
    {} when there is no such file; None when it cannot be read whole or is malformed (an id that is null included)."""
    path = os.path.join(data_dir, BINDING_FILE)
    if not os.path.lexists(path):
        return {}
    text = _regular_text(path)
    try:
        got = json.loads(text) if text is not None else None
    except ValueError:
        got = None
    ok = isinstance(got, dict) and all(isinstance(k, str) and _is_id(v) for k, v in got.items())
    return got if ok else None


def _write_synced(directory: str, name: str, text: str) -> None:
    """`name` in `directory` replaced whole: written to a temporary name, synced, renamed, the directory synced."""
    tmp = os.path.join(directory, name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, os.path.join(directory, name))
    _sync_dir(directory)


def _same_dir(a: str, b: str) -> bool:
    """(Sol's third review, on 87a5b96) Whether two differently spelled resolved paths name one directory: ONLY by
    matching file-system identity (a case-insensitive volume keeps the casing it is given). (Sol's review of 89c17db)
    Any failure to read either identity is "not the same": names are never compared here, because "the same" SKIPS a
    check (the old journal's records, the external root's lock), and on a case-sensitive volume two distinct roots can
    fold to one string. Not the same, the old location is looked at, and one that cannot be read keeps admission
    closed (`_has_records` answers True)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _pointer(data_dir: str) -> str | None:
    """The root the pointer names; None only when NOTHING is at its name; "" when it cannot be read as a regular file
    holding an absolute root (judged as a root that may hold records). (Sol's review of 874c511, finding 1) A link (a
    dangling one included), a FIFO or any other non-regular file, and a relative root, are unreadable: never opened
    through a link, never waited on."""
    path = os.path.join(data_dir, POINTER_FILE)
    try:
        # (a link, dangling or not: ELOOP; a FIFO: opened without waiting, read empty; a directory: unreadable)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, encoding="utf-8") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return ""       # (Sol's review of c6eea71, finding 3: what was opened, a FIFO with data included)
            root = json.load(f).get("root")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        return ""           # unreadable: judged as a root that may hold records
    # (Sol's review of c4a2f05, finding 5) a NUL in it names no path: malformed, as a relative one
    return root if isinstance(root, str) and os.path.isabs(root) and "\x00" not in root else ""


def resolve(data_dir: Any, environ: Mapping[str, str] | None = None) -> State:
    """THE location of this node's supervision state (see the module's docstring). Pure apart from looking."""
    env = os.environ if environ is None else environ
    data = os.path.realpath(os.fspath(data_dir))
    raw = env.get(ENV)
    refusal = None
    if raw is None:
        root = data
    elif not raw or not os.path.isabs(raw):
        root = data
        refusal = (f"{ENV} must be an absolute path (it is {raw!r}): the node's supervision state has no usable "
                   f"location")
    else:
        root = os.path.realpath(raw)
    if root != data and _same_dir(root, data):
        root = data     # (Sol's third review: another spelling of the data directory itself is today's location)
    external = root != data
    if refusal is None:
        here = shimjournal.journal_for(data).directory
        if external and _has_records(here):
            refusal = (f"supervised launches are journalled at {here!r}, but {ENV} places the journal at "
                       f"{shimjournal.journal_for(root).directory!r}: move the records there (no CLI of theirs "
                       f"running) or unset the variable")
        elif external and _left_releases(data):
            # (Sol's review of 39ea92c) a run's release left in the data directory's run outbox, its record gone
            refusal = (f"run releases are kept at {os.path.join(data, OUTBOX_DIR)!r}, but {ENV} places this node's "
                       f"state at {root!r}: move them there (with the journal) or unset the variable")
        last = _pointer(data)
        if refusal is None and last and not _listable(last):
            # (Sol's reviews of e245485 and 9861f0a) the location this node last used cannot be looked at (an unmounted
            # volume, a deleted or unreadable directory), WHETHER OR NOT the variable still names it: what it holds
            # cannot be shown empty, so nothing is taken there or elsewhere and the pointer is kept (and `take` makes
            # no directory for a refused start); a person mounts it, or removes the pointer once it is gone for good
            refusal = (f"the location this node last used, {last!r}, cannot be read, so what it holds cannot be "
                       f"shown empty: make it readable again (mount it), or set {ENV} back; if it is gone for "
                       f"good and held nothing, remove the pointer file {os.path.join(data, POINTER_FILE)!r}")
        elif refusal is None and last and not _was_locked(last):
            # (Sol's review of ccc9624) POSITIVE evidence that it is the location used: every root a pointer names was
            # locked before the pointer was written (here and on main), and its lock file is never removed. A listable
            # directory without one (an empty mount point left by an unmount while the node was stopped) is not it
            refusal = (f"the location this node last used, {last!r}, holds no {LOCK_FILE!r}, which every location a "
                       f"node used keeps, so it is not that location (a volume not mounted over it?): mount it, or set "
                       f"{ENV} back; if it is gone for good and held nothing, remove the pointer file "
                       f"{os.path.join(data, POINTER_FILE)!r}")
        elif refusal is None and last and (bound := _bindings(data)) is None:
            # (Sol's review of 20e2b57) the record of which storage each root was cannot be read whole: none is shown
            refusal = (f"the record of the storage this node used, {os.path.join(data, BINDING_FILE)!r}, cannot be "
                       f"read: restore it, or remove it and the pointer file {os.path.join(data, POINTER_FILE)!r} if "
                       f"{last!r} is the location this node used")
        elif refusal is None and last and last in bound and _root_id(last) != bound[last]:
            # (Sol's reviews of 80d67ae and 20e2b57) a lock file proves only that SOME node used the directory: the
            # binding records which storage (the id `take` found or wrote in it), and a directory without that id (a
            # mount point once used as a root itself, its volume not mounted now) is not that storage
            refusal = (f"the location this node last used, {last!r}, is not the storage it used there (its "
                       f"{ROOT_ID_FILE!r} is missing or another: a volume not mounted over it?): mount it, or set "
                       f"{ENV} back; if it is gone for good and held nothing, remove the pointer file "
                       f"{os.path.join(data, POINTER_FILE)!r}")
        if refusal is None and last is not None and last != root and not (last and _same_dir(last, root)):
            old = shimjournal.journal_for(last).directory if last else "an unreadable location"
            if not last or _has_records(old):
                refusal = (f"supervised launches are journalled at {old!r} (the location this node last used), but "
                           f"this node's journal is at {shimjournal.journal_for(root).directory!r}: move the records "
                           f"here (no CLI of theirs running) or set {ENV} back")
            elif _left_releases(last):
                # (Sol's review of 39ea92c) the same for a release left in the run outbox the pointer's root holds
                refusal = (f"run releases are kept at {os.path.join(last, OUTBOX_DIR)!r} (the location this node "
                           f"last used), but this node's state is at {root!r}: move them here or set {ENV} back")
    recorded = refusal is None and bool(last) and (last == root or _same_dir(last, root))
    return State(data_dir=data, root=root, journal=shimjournal.journal_for(root).directory,
                 markers=os.path.join(root, MARKER_DIR), external=external, refusal=refusal, recorded=recorded,
                 root_identity=_ident(root))


class NodeLocked(RuntimeError):
    """Another node process owns this data directory (or this external state root); or (ruling S2 (ii)) the data
    directory cannot be locked at all. Either way the start ends with this one line."""


class LockUnusable(Exception):
    """(Ruling S2) A directory that cannot be made, opened or locked for a reason other than another process holding
    its lock: its text is the error's type and errno name only (never its message, never what the path holds)."""


def _facts(e: OSError) -> str:
    name = errno.errorcode.get(e.errno, str(e.errno)) if isinstance(e.errno, int) else "no errno"
    return f"{type(e).__name__} {name}"


# (Supervised steering, Part 0, P3) How long a contended lock is asked for again before the start is refused. A reader
# that only LOOKS (`node_release.node_running`, `consuming`: a shared flock taken and let go at once, as flock cannot
# be tested without taking it) holds it for an instant; a running node holds it for its life, so a second node is
# still refused, this much later.
CONTENDED_RETRY_SECONDS = 0.5
CONTENDED_STEP_SECONDS = 0.01


def _lock(directory: str, what: str, create: bool = True, expect: tuple | None = None,
          seen: list | None = None) -> int:
    """(Sol's review of c6eea71, finding 1) The directory is opened ONCE: its identity checked against `expect` (what
    `resolve` looked at; another directory in its place since is unusable) and given back in `seen`, and the lock
    file opened through that descriptor, so what was judged, what is locked and the node's baseline are one."""
    try:
        if create:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except PermissionError:
            dfd = None      # (Sol's review of c4a2f05) a directory this user may write and search, not read: as before
        try:
            st = os.fstat(dfd) if dfd is not None else os.lstat(directory)
            if expect is not None and (st.st_dev, st.st_ino) != expect:
                raise OSError(errno.ESTALE, "replaced since it was looked at")
            # (Sol's review of ccc9624) a root not made here gets no lock file either: a recorded root has one (checked
            # by `resolve`), and a refused start never leaves the evidence a later start would take for "used here"
            flags = os.O_RDWR | (os.O_CREAT if create else 0) | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = (os.open(LOCK_FILE, flags, 0o600, dir_fd=dfd) if dfd is not None
                  else os.open(os.path.join(directory, LOCK_FILE), flags, 0o600))
        finally:
            if dfd is not None:
                os.close(dfd)
        if seen is not None:
            seen.append((st.st_dev, st.st_ino))
    except OSError as e:
        raise LockUnusable(_facts(e)) from None
    try:
        give_up = time.monotonic() + CONTENDED_RETRY_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES) or time.monotonic() >= give_up:
                    raise
                time.sleep(CONTENDED_STEP_SECONDS)     # (P3: a reader's instant; asked again)
    except OSError as e:
        try:
            holder = os.pread(fd, 64, 0).decode("ascii", "replace").strip()
        except OSError:
            holder = ""
        os.close(fd)
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            raise NodeLocked(f"another node process already runs on this {what} ({directory}"
                             + (f", pid {holder}" if holder.isdigit() else "")
                             + "): this one does not start. Stop that one first") from None
        raise LockUnusable(_facts(e)) from None
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()}\n".encode("ascii"), 0)
    except OSError:
        pass        # (the pid is a diagnostic only: the lock is held)
    return fd


@dataclass
class Ownership:
    """The locks this node process holds for its life (descriptors, close-on-exec)."""
    fds: tuple[int, ...]


def _sync_dir(directory: str) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def take(data_dir: Any, environ: Mapping[str, str] | None = None) -> tuple[State, Ownership]:
    """(Sol's review of 3ef583c, finding 2) THE node's start, in this order, or NodeLocked having kept no lock:
    1. the DATA DIRECTORY's lock, first: nothing of the migration state is read before this process owns it, so no
       other node process can change the pointer or commit a launch between what is read and what is acted on;
    2. `resolve`, under that lock (the pointer, the records at the old location);
    3. an external root's lock;
    4. for an external root with nothing refused, the pointer written (the file synced, then its directory synced)
       BEFORE this returns, so before any launch can be admitted at the new root: a crash after a launch there always
       leaves a pointer that names it."""
    data = os.path.realpath(os.fspath(data_dir))
    try:
        fds = [_lock(data, "data directory")]
    except LockUnusable as e:
        # (Ruling S2 (ii)) one line and exit 2, like the second-node refusal: never a traceback
        raise NodeLocked(f"the node's data directory {data} cannot be used ({e}): this one does not start") from None
    try:
        state = resolve(data_dir, environ)
        if state.external:
            # (Sol's reviews of 9861f0a and 874c511, finding 3) only an ACCEPTED first use makes the root: a root the
            # pointer already names, and every refused start, is locked without making it, so one that is not there
            # (a volume not mounted, or gone since `resolve` looked) is never recreated empty: unusable, not owned
            # (Sol's review of c6eea71, finding 1) the directory locked is the one `resolve` saw (when it saw one), and
            # its identity is the node's baseline
            seen: list = []
            try:
                fds.append(_lock(state.root, "supervisor state directory",
                                 create=state.refusal is None and not state.recorded, expect=state.root_identity,
                                 seen=seen))
                state = dataclasses.replace(state, root_identity=seen[0])
            except LockUnusable as e:
                # (Ruling S2 (i)) an EXTERNAL root that cannot be made or locked (not another process holding it) is an
                # unusable value: the node starts, admission closed with this fixed reason (the error's type and errno
                # name only), and the default location is never used instead. (Sol's review of 07fb81c) Nor is the
                # root OWNED: any records readable there are held, never acted on
                state = dataclasses.replace(state, root_owned=False, refusal=state.refusal or (
                    f"{ENV} names a directory this node cannot use ({e}): the node's supervision state has no usable "
                    f"location, so this node admits no work until it is fixed (the default location is never used "
                    f"instead)"))
        if state.external and state.refusal is None:
            tmp = os.path.join(state.data_dir, POINTER_FILE + ".tmp")
            # (Sol's reviews of 80d67ae and 20e2b57) the root's storage id: the one it holds (checked against the
            # binding by `resolve`), else a new one written there; then the binding; both synced BEFORE the pointer
            # names the root. A root this node may lock but not write in gets none: unbound, as before this PR
            rid = _root_id(state.root)
            if rid is None:
                try:
                    _write_synced(state.root, ROOT_ID_FILE, new_id := secrets.token_hex(16))
                    rid = new_id
                except OSError:
                    pass
            if rid is not None:
                _write_synced(state.data_dir, BINDING_FILE,
                              json.dumps((_bindings(state.data_dir) or {}) | {state.root: rid}))
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.write(fd, json.dumps({"root": state.root}).encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, os.path.join(state.data_dir, POINTER_FILE))
            _sync_dir(state.data_dir)
    except BaseException:
        for fd in fds:
            os.close(fd)
        raise
    return state, Ownership(tuple(fds))
