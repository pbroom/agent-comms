"""(Ownership C3-3, R4) A person's view of, and explicit release for, the supervised launches a node restored HELD at
its start and could not prove gone: the node-local files between `board node-held` / `board node-release` and the
running node. DESIGN_NOTES "Ownership C3-3: restore after restart (test-driven only)".

- STATUS (`supervised-held.json` in the node's log directory): the held launches as the running node last saw them,
  written by its restore watch's worker (`publish`), read by `board node-held` (`held`).
- REQUESTS (`supervised-release/` in the node's log directory): one file per release a person asked for (`ask`), named
  by the launch and carrying its checkout and the person's confirmation that its process group is gone. The node's
  restore watch reads and removes them on a worker (`take`) and asks its watch to release that ONE launch, which
  rechecks the record's identity (that launch id, that checkout) before the record is removed and its fence lifted.

Nothing here talks to the hub, starts, signals or probes a process, or imports the supervisor's modules. Both files
live in the node's private log directory (mode 0700): whoever can write there is this machine's same user, who can
also edit the journal itself (the same-user trust limit, DESIGN_NOTES). A request is consumed when read: a node that
dies before applying it leaves the launch HELD, and the person asks again."""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

STATUS = "supervised-held.json"
REQUESTS = "supervised-release"
REQUEST_VERSION = 1
STATUS_VERSION = 1
MAX_REQUEST_BYTES = 4096
MAX_STATUS_BYTES = 1 << 20
MAX_REQUESTS = 64           # read per pass (the rest wait for the next)
_LAUNCH = re.compile(r"[0-9a-f]{32}")
_HELD_KEYS = ("launch", "checkout", "session", "reason", "final", "shim_pid")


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
    """Write whole, then rename into place (never a partial file under the final name), mode 0600."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


# ---------------------------------------------------------------- the status (the node writes, the person reads)

def publish(data_dir: Any, held: list[dict]) -> None:
    """(The restore watch's worker) The held launches, for `board node-held`."""
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = {"v": STATUS_VERSION, "held": [{k: h.get(k) for k in _HELD_KEYS} for h in held]}
    _write_private(d / STATUS, (json.dumps(body, sort_keys=True) + "\n").encode())


def held(data_dir: Any) -> list[dict] | None:
    """The held launches the node last published; None when it never published any (no supervised launch was ever
    restored here) or the file is not one it wrote."""
    data = _read_private(Path(data_dir) / STATUS, MAX_STATUS_BYTES)
    if data is None:
        return None
    try:
        body = json.loads(data)
    except ValueError:
        return None
    if type(body) is not dict or body.get("v") != STATUS_VERSION or type(body.get("held")) is not list:
        return None
    return [h for h in body["held"] if type(h) is dict and type(h.get("launch")) is str
            and type(h.get("checkout")) is str]


# ---------------------------------------------------------------- the requests (the person writes, the node reads)

def ask(data_dir: Any, launch: str, checkout: str) -> Path:
    """(`board node-release`) A person's release of ONE launch for ONE checkout, after they verified its process group
    is gone. Only asked: the running node applies it (rechecking the record) on its next pass."""
    if _LAUNCH.fullmatch(launch) is None:
        raise ValueError("a launch id is 32 lowercase hex digits (board node-held lists them)")
    if not os.path.isabs(checkout) or "\0" in checkout:
        raise ValueError("the checkout must be an absolute path")
    d = Path(data_dir) / REQUESTS
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = d / f"{launch}.json"
    body = {"v": REQUEST_VERSION, "launch": launch, "checkout": checkout, "group_gone": True}
    _write_private(path, (json.dumps(body, sort_keys=True) + "\n").encode())
    return path


def take(data_dir: Any) -> list[tuple[str, str]]:
    """(The restore watch's worker) Every well-formed request, removed as it is read: (launch id, checkout). A file
    that is not one is removed too (and never acted on)."""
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
        if (type(body) is dict and set(body) == {"v", "launch", "checkout", "group_gone"}
                and body["v"] == REQUEST_VERSION and body["group_gone"] is True
                and type(body["launch"]) is str and _LAUNCH.fullmatch(body["launch"])
                and name == f"{body['launch']}.json"
                and type(body["checkout"]) is str and os.path.isabs(body["checkout"])):
            out.append((body["launch"], body["checkout"]))
    return out
