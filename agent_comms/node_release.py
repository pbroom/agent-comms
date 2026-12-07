"""(Ownership C3-3, R4) A person's view of, and explicit release for, the supervised launches a node restored HELD at
its start and could not prove gone: the node-local files between `board node-held` / `board node-release` and the
running node. DESIGN_NOTES "Ownership C3-3: restore after restart (test-driven only)".

- STATUS (`supervised-held.json` in the node's log directory): the held launches as the running node last saw them,
  written by its restore watch's worker (`publish`), read by `board node-held` (`held`).
- REQUESTS (`supervised-release/` in the node's log directory): one file per release asked for (`ask`), named by the
  launch and carrying its checkout and the asker's word that its process group is gone. The node's restore watch reads
  and removes them on a worker (`take`) and asks its watch to release that ONE launch, which refuses it unless the
  launch is handed to a person (final), and rechecks the record's identity (that launch id, that checkout, every field)
  before the record is removed and its fence lifted.
- CONSUMER (`supervised-release.lock`): an advisory lock the running node holds while it reads requests (`hold`); a
  free lock means no node reads them (`consuming`), and `board node-release` then asks nothing.

NOT AUTHENTICATION (independent review, S2). Nothing here shows that a PERSON asked. A request is a file any process
of this user can write, and `--confirm-gone` is a flag any such process can pass: the hosted agent CLIs this node runs
(they have a shell) and even a held CLI that survived could run `board node-held` and `board node-release`. This adds
no power that user lacks (it can edit the journal itself), but a documented command makes a "helpful" self-release
easier than hand-editing the journal. What the command and the node DO check is in `board node-release`'s help and
in DESIGN_NOTES (the launch is final; its record is the one restored; no process seems to run in its checkout).

Nothing here talks to the hub, starts or signals a process, or imports the supervisor's modules; the one probe is
`processes_in`, a read-only `lsof` listing for the CLI's liveness hint. The files live in the node's private log
directory (mode 0700). A request is consumed when read: a node that dies before applying it leaves the launch HELD,
and the person asks again."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

STATUS = "supervised-held.json"
REQUESTS = "supervised-release"
CONSUMER = "supervised-release.lock"
LSOF = "/usr/sbin/lsof"
LSOF_SECONDS = 10.0
REQUEST_VERSION = 2         # (Sol's fifth review) 2 carries the final entry's release token
STATUS_VERSION = 1
MAX_REQUEST_BYTES = 4096
MAX_STATUS_BYTES = 1 << 20
MAX_REQUESTS = 64           # read per pass (the rest wait for the next)
_LAUNCH = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[0-9a-f]{32}")       # a final entry's release token (shimrestore `_finalize`)
_HELD_KEYS = ("launch", "checkout", "session", "reason", "final", "shim_pid", "release_token", "request")
_CHECKOUT_KEYS = ("checkout", "reason", "session", "waiting_sessions", "waiting_runs")     # (review fixes, R2)


def log_dir() -> Path:
    """The node's log directory (node.py `_run`)."""
    from .config import home
    return home() / "data" / "node-logs"


def _read_private(path: Path, limit: int) -> bytes | None:
    """A regular file of this user's, not a link, at most `limit` bytes; None if absent or anything else."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_size > limit:
            return None
        data = os.read(fd, limit + 1)
        return data if len(data) <= limit else None
    finally:
        os.close(fd)


def _write_private(path: Path, data: bytes) -> None:
    """Write whole, then rename into place (never a partial file under the final name), mode 0600. (Sol's fifth review)
    A short write is continued until every byte is written; a write that takes nothing, or any failure, raises and
    removes the temporary file, so the destination is never replaced by a truncated one."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError(errno.ENOSPC, "the file took no bytes")
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- the status (the node writes, the person reads)

def publish(data_dir: Any, held: list[dict], checkouts: list[dict] | None = None, closed: str | None = None) -> None:
    """(The node's status worker) The held launches, for `board node-held`. (Supervisor review fixes, R2 and R5 S1)
    With the checkouts held or being stopped in the LIVE node (`checkouts`) and a closed admission's reason (`closed`),
    each only when there is one (a reader from before them reads the held launches as ever)."""
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    # (C3-2c-a) a dispatched run's restored attempt carries its run id (only then: a session's entry is as before)
    body: dict = {"v": STATUS_VERSION, "held": [{k: h.get(k) for k in _HELD_KEYS}
                                                | ({"run": h["run"]} if isinstance(h.get("run"), str) else {})
                                                for h in held]}
    if checkouts:
        # (C3-2b-6, Part 0, P4) with how many waiters the node left out of a list, only when it left some out
        body["checkouts"] = [{k: c.get(k) for k in _CHECKOUT_KEYS}
                             | ({"waiting_cut": c["waiting_cut"]} if c.get("waiting_cut") else {}) for c in checkouts]
    if closed is not None:
        body["closed"] = closed
    _write_private(d / STATUS, (json.dumps(body, sort_keys=True) + "\n").encode())


def _status_body(data_dir: Any) -> dict | None:
    data = _read_private(Path(data_dir) / STATUS, MAX_STATUS_BYTES)
    if data is None:
        return None
    try:
        body = json.loads(data)
    except ValueError:
        return None
    if type(body) is not dict or body.get("v") != STATUS_VERSION or type(body.get("held")) is not list:
        return None
    return body


def held(data_dir: Any) -> list[dict] | None:
    """The held launches the node last published; None when it never published any (no supervised launch was ever
    restored here) or the file is not one it wrote."""
    body = _status_body(data_dir)
    if body is None:
        return None
    return [h for h in body["held"] if type(h) is dict and type(h.get("launch")) is str
            and type(h.get("checkout")) is str]


def status(data_dir: Any) -> dict | None:
    """(R2, R5 S1) Everything the node last published: {held, checkouts, closed}; None as `held`."""
    body = _status_body(data_dir)
    if body is None:
        return None
    checkouts = body.get("checkouts")
    closed = body.get("closed")
    return {"held": held(data_dir) or [],
            "checkouts": [c for c in checkouts if type(c) is dict and type(c.get("checkout")) is str]
            if type(checkouts) is list else [],
            "closed": closed if type(closed) is str else None}


# ---------------------------------------------------------------- the requests (the person writes, the node reads)

def ask(data_dir: Any, launch: str, checkout: str, token: str) -> Path:
    """(`board node-release`) A person's release of ONE launch for ONE checkout, after they verified its process group
    is gone, against the final entry whose release `token` the held view shows (Sol's fifth review: a request made
    against any other state of the launch is refused by the node, whenever it is read). Only asked: the running node
    applies it (rechecking the token and the record) on its next pass."""
    if _LAUNCH.fullmatch(launch) is None:
        raise ValueError("a launch id is 32 lowercase hex digits (board node-held lists them)")
    if not os.path.isabs(checkout) or "\0" in checkout:
        raise ValueError("the checkout must be an absolute path")
    if not isinstance(token, str) or _TOKEN.fullmatch(token) is None:
        raise ValueError("no release token: the launch is not handed to a person in the node's view")
    d = Path(data_dir) / REQUESTS
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = d / f"{launch}.json"
    body = {"v": REQUEST_VERSION, "launch": launch, "checkout": checkout, "group_gone": True, "token": token}
    _write_private(path, (json.dumps(body, sort_keys=True) + "\n").encode())
    return path


def take(data_dir: Any) -> list[tuple[str, str, str]]:
    """(The restore watch's worker) Every well-formed request, removed as it is read: (launch id, checkout, release
    token). A file that is not one (a version-1 request without a token included) is removed too, never acted on."""
    d = Path(data_dir) / REQUESTS
    try:
        names = sorted(os.listdir(d))[:MAX_REQUESTS]
    except OSError:
        return []
    out = []
    for name in names:
        if name.startswith("."):
            continue        # (a request still being written)
        path = d / name
        data = _read_private(path, MAX_REQUEST_BYTES)
        try:
            os.unlink(path)
        except OSError:
            continue        # (not removable: not acted on either, so never applied twice)
        try:
            body = json.loads(data) if data is not None else None
        except ValueError:
            body = None
        if (type(body) is dict and set(body) == {"v", "launch", "checkout", "group_gone", "token"}
                and body["v"] == REQUEST_VERSION and body["group_gone"] is True
                and type(body["launch"]) is str and _LAUNCH.fullmatch(body["launch"])
                and name == f"{body['launch']}.json"
                and type(body["checkout"]) is str and os.path.isabs(body["checkout"])
                and type(body["token"]) is str and _TOKEN.fullmatch(body["token"])):
            out.append((body["launch"], body["checkout"], body["token"]))
    return out


# ---------------------------------------------------------------- start, and who reads (independent review, S5)

def reset(data_dir: Any) -> None:
    """(At the node's start, before its restore watch) What an earlier node process left: its held view (no longer
    true) and its unread requests (made against that view), removed. Nothing is created; nothing there, nothing done."""
    d = Path(data_dir)
    try:
        os.unlink(d / STATUS)
    except OSError:
        pass
    try:
        names = os.listdir(d / REQUESTS)
    except OSError:
        return
    for name in names:
        try:
            os.unlink(d / REQUESTS / name)
        except OSError:
            pass


def hold(data_dir: Any) -> int | None:
    """(The node, while its watch reads requests) The CONSUMER lock, held: its descriptor (None if it cannot be taken:
    the CLI then says no node reads requests, the safe answer)."""
    d = Path(data_dir)
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(d / CONSUMER, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def let_go(fd: int) -> None:
    """The consumer lock let go (nothing held any more: no request will be read)."""
    try:
        os.close(fd)
    except OSError:
        pass


def node_running(data_dir: Any) -> bool:
    """(The independent reviewer's nit 6) Whether a node process runs on this data directory: its data-directory lock
    (`supervisor_state.LOCK_FILE`, held for that process's life) is held. Unlike `consuming`, which a node holds only
    while launches it restored are pending, this says whether the view's writer is alive at all."""
    try:
        fd = os.open(Path(data_dir) / "node.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def consuming(data_dir: Any) -> bool:
    """(`board node-release`) Whether a running node reads requests here: its consumer lock is held."""
    try:
        fd = os.open(Path(data_dir) / CONSUMER, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)        # (also lets go of a shared lock this call took)
    return False


def processes_in(checkout: str) -> list[int] | None:
    """(`board node-release`'s liveness hint, independent review S1) The pids of this user's processes whose working
    directory is the checkout or inside it, by a read-only `lsof` listing: never a signal. None when it could not be
    told (no lsof, a failure, a timeout): the CLI says so. A hint only: a process that changed directory is not seen."""
    try:
        out = subprocess.run([LSOF, "-nP", "-w", "-d", "cwd", "-F", "pn"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=LSOF_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode not in (0, 1):
        return None
    root = os.path.realpath(checkout)
    pids, pid = [], None
    for line in out.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None and pid != os.getpid():
            path = line[1:]
            if path == root or path.startswith(root.rstrip("/") + "/"):
                pids.append(pid)
    return sorted(set(pids))
