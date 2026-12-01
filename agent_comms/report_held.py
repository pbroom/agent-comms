"""(Delivery end to end, F1) A person's view of, and explicit discard for, the session reports a node's report journal
HOLDS for a person: refused by the hub (a 409; a 400, 404 or 422 past its fallbacks) or, under `report_retry =
"stop_after_24h"`, set aside past its limits. A held report keeps its session's later events behind it, its close
included, until a person discards it. The node-local files between `board report-held` / `board report-discard` and
the running node, in the pattern of node_release.py (`board node-held` / `board node-release`).
DESIGN_NOTES_DELIVERY.md "Delivery end to end: the switch on", "Held reports: a person's view and discard".

- STATUS (`report-held.json` in the node's log directory): the held reports as the running node last saw them,
  written by its report delivery (report_delivery.py, on its status thread, or in the loop's report step when the
  node is driven pass by pass), read by `board report-held` (`held`). Per report: the session, the report id, why it
  is held, since when, how long it has waited, its tries, and the kind and message number of each event it carries
  and of each event waiting behind it. NO payload: no text, detail, meta or bytes.
- REQUESTS (`report-discard/` in the node's log directory): one file per discard asked for (`ask`), named by the
  report id and carrying the session. The running node reads and removes them (`take`) and asks its journal to give
  up that ONE report, which the journal refuses unless it is that session's report out and held, and not claimed
  (re-checked under the session's write lock when applied: `Journal.give_up`).
- CONSUMER (`report-discard.lock`): an advisory lock the running node holds while it reads requests (`hold`); a free
  lock means no node reads them (`consuming`), and `board report-discard` then asks nothing.

NOT AUTHENTICATION. Nothing here shows that a PERSON asked. A request is a file any process of this user can write,
and `--confirm-loss` is a flag any such process can pass, the hosted agent CLIs this node runs (they have a shell)
included. This adds no power that user lacks (it can edit the journal itself), but a documented command makes a
"helpful" discard easier than hand-editing the journal. The SAME-USER limit is the boundary: the files are this
user's, in the node's private log directory (0700), each 0600, never a link.

With `[dispatch.sessions] report_journal` off nothing here runs: report_delivery is never imported, so no file of
these is published, read or created by the node.

Nothing here talks to the hub, starts or signals a process, or reads the journal itself. A request is consumed when
read: a node that dies before applying it leaves the report held, and the person asks again."""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from pathlib import Path
from typing import Any

from .node_release import _read_private, _write_private

STATUS = "report-held.json"
REQUESTS = "report-discard"
CONSUMER = "report-discard.lock"
STATUS_VERSION = 1
REQUEST_VERSION = 1
MAX_REQUEST_BYTES = 4096
MAX_STATUS_BYTES = 1 << 22  # the view's bound, written and read (`encode`, `held`)
MAX_REQUESTS = 64           # read per pass (the rest wait for the next)
_HELD_KEYS = ("session_id", "report_id", "reason", "expiry", "since", "waited_seconds", "tries", "events",
              "events_total", "behind", "behind_total")


def log_dir() -> Path:
    """The node's log directory (node.py `_run`)."""
    from .config import home
    return home() / "data" / "node-logs"


def is_id(v: Any) -> bool:
    """A session id or a report id: a UUID in its canonical lowercase form."""
    if type(v) is not str:
        return False
    try:
        return str(uuid.UUID(v)) == v
    except ValueError:
        return False


# ---------------------------------------------------------------- the status (the node writes, the person reads)

def encode(held: list[dict]) -> bytes:
    """The view's bytes, never more than MAX_STATUS_BYTES, so `held` (the CLI) always reads it (Sol's review of
    dcffa87). `Journal.held` bounds each row (a report's events, a sample of what waits behind it, kinds and reasons
    cut), so SESSIONS_MAX rows fit; should a view still not fit, every row is kept with its ids, reason, tries and
    totals and its event lists are left out (`trimmed`): every held report stays listed, so discoverable and
    discardable. The rows are the journal's own, one per session, at most SESSIONS_MAX of them."""
    rows = [{k: h.get(k) for k in _HELD_KEYS} for h in held]
    data = (json.dumps({"v": STATUS_VERSION, "held": rows}, sort_keys=True) + "\n").encode()
    if len(data) <= MAX_STATUS_BYTES:
        return data
    rows = [r | {"events": [], "behind": [], "reason": str(r.get("reason"))[:200]} for r in rows]
    return (json.dumps({"v": STATUS_VERSION, "held": rows, "trimmed": True}, sort_keys=True) + "\n").encode()


def publish(data_dir: Any, held: list[dict]) -> None:
    """(The node's report delivery) The held reports, for `board report-held` (`Journal.held`'s rows; `encode`)."""
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_private(d / STATUS, encode(held))


def held(data_dir: Any) -> list[dict] | None:
    """The held reports the node last published; None when no node with the journal on published here (or the file
    is not one it wrote)."""
    data = _read_private(Path(data_dir) / STATUS, MAX_STATUS_BYTES)
    if data is None:
        return None
    try:
        body = json.loads(data)
    except ValueError:
        return None
    if type(body) is not dict or body.get("v") != STATUS_VERSION or type(body.get("held")) is not list:
        return None
    return [h for h in body["held"] if type(h) is dict and is_id(h.get("session_id")) and is_id(h.get("report_id"))]


# ---------------------------------------------------------------- the requests (the person writes, the node reads)

def ask(data_dir: Any, session_id: str, report_id: str) -> Path:
    """(`board report-discard`) A person's discard of ONE held report of ONE session. Only asked: the running node
    applies it on its next pass, through its journal, which re-checks that it is that session's held report."""
    if not is_id(session_id) or not is_id(report_id):
        raise ValueError("a session id and a report id, each as board report-held lists it")
    d = Path(data_dir) / REQUESTS
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = d / f"{report_id}.json"
    body = {"v": REQUEST_VERSION, "session_id": session_id, "report_id": report_id}
    _write_private(path, (json.dumps(body, sort_keys=True) + "\n").encode())
    return path


def take(data_dir: Any) -> list[tuple[str, str]]:
    """(The node's report delivery) Every well-formed request, removed as it is read: (session id, report id). A file
    that is not one is removed too, never acted on. No directory: nothing (and nothing created)."""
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
        if (type(body) is dict and set(body) == {"v", "session_id", "report_id"} and body["v"] == REQUEST_VERSION
                and is_id(body["session_id"]) and is_id(body["report_id"])
                and name == f"{body['report_id']}.json"):
            out.append((body["session_id"], body["report_id"]))
    return out


# ---------------------------------------------------------------- start, and who reads

def reset(data_dir: Any) -> None:
    """(At the node's start, with the journal on) What an earlier node process left: its held view (no longer known
    to be true) and its unread requests (made against that view), removed. Nothing is created."""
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
    """(The running node, with the journal on) The CONSUMER lock, held: its descriptor (None if it cannot be taken:
    `board report-discard` then says no node reads requests, the safe answer)."""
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
    try:
        os.close(fd)
    except OSError:
        pass


def consuming(data_dir: Any) -> bool:
    """(`board report-discard`) Whether a running node reads discard requests here: its consumer lock is held."""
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
        os.close(fd)
    return False
