"""(Ownership C3-2c-c part 1) The fail-closed DRAIN CHECKS a person, or a deploy script, runs BEFORE a downgrade.
DESIGN_NOTES "Ownership C3-2c-c part 1" has the rollback procedure.

Code older than FLOOR (the deployed build 6d51950, and main before C3-2c-b, included) cannot own a supervised attempt:
given a hub database that holds one it drops the mark and can end an unreleased attempt; given a node's launch journal
with a version-3 or version-4 record it cannot read it. A stored marker would protect nothing (old code ignores it), so
the protection is these checks, each answering "yes" (drained: nothing of a supervised attempt is left, exit 0), "no"
(something is: listed by its ids, exit 1) or "unknown" (something could not be read or parsed: never taken as drained,
exit 3).

- `hub(db_path)`: every attempt in the hub's `node.run.*` and `dispatch.run.*` records released AND settled (the
  dispatch record no longer active and carrying that attempt as `released_attempt`); nothing held, stopping, unreleased
  or unsettled. The database is opened READ-ONLY (`mode=ro`) and read in ONE read transaction (SQLite's shared read
  lock, held for two SELECTs); nothing is migrated, written or repaired.
- `node(data_dir)`: the node's supervision state at the location `supervisor_state.resolve` decides (and its data
  directory's own, when they differ): no launch journal record an older build cannot read (version 3 or more) or that
  names a run or a hub attempt, and no run outbox entry in any phase (a temporary file included). Files only: it can
  run while the node is stopped. It locks nothing but the instant's shared flock `node_release.node_running` takes to
  say whether a node runs there; it never writes, sweeps or repairs (the node's own start sweeps outbox temporaries;
  this never does).

Read only, both: they change no state, mint, release or prune nothing. No logging.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Mapping

from . import run_attempts, run_outbox, shimjournal, supervisor_state

# The oldest commit that may open state holding a supervised attempt: the hub and dispatcher that own one (C3-2c-b-3,
# #153). Anything older must not open a hub database or a node directory these checks do not call drained.
FLOOR = "6a8e7cc8381f81fa6b464793b0ffb1df2df1be58"
YES, NO, UNKNOWN = "yes", "no", "unknown"
EXIT = {YES: 0, NO: 1, UNKNOWN: 3}      # (2 is argparse's own usage error)
NODE_RUN, DISPATCH_RUN = "node.run.", "dispatch.run."
_TMP = re.compile(r"[0-9a-f]{32}\.json\.[0-9a-f]{16}\.tmp")


def _answer(pending: list[dict], unknown: list[str], **more: Any) -> dict:
    drained = UNKNOWN if unknown else NO if pending else YES
    return {"drained": drained, "pending": pending, "unknown": unknown, "floor": FLOOR, **more}


def _rows(db_path: Any) -> list[tuple[str, str]]:
    """Every `node.run.*` and `dispatch.run.*` row, in ONE read transaction of a read-only connection."""
    uri = Path(os.fspath(db_path)).absolute().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
    try:
        conn.execute("BEGIN")
        rows = []
        for prefix in (NODE_RUN, DISPATCH_RUN):
            rows += conn.execute("SELECT key, value FROM board_state WHERE key >= ? AND key < ? ORDER BY key",
                                 (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1))).fetchall()
        conn.execute("COMMIT")
        return rows
    finally:
        conn.close()


def hub(db_path: Any) -> dict:
    """Whether the hub's database is drained of supervised attempts (see the module's docstring)."""
    from .dispatch import ACTIVE
    try:
        rows = _rows(db_path)
    except (sqlite3.Error, OSError, ValueError) as e:
        return _answer([], [f"the hub's database cannot be read ({type(e).__name__})"])
    node_runs, dispatch_runs, unknown = {}, {}, []
    for key, value in rows:
        try:
            rec = json.loads(value)
        except (TypeError, ValueError, RecursionError):
            rec = None
        if not isinstance(rec, dict):
            unknown.append(f"record {key} cannot be parsed")
            continue
        (node_runs if key.startswith(NODE_RUN) else dispatch_runs)[key.split(".", 2)[2]] = rec
    pending: dict[str, dict] = {}
    for rid, r in node_runs.items():
        if not run_attempts.supervised(r):
            continue
        if not run_attempts.identity_ok(r):
            unknown.append(f"run {rid}: a supervised record whose attempt cannot be told")
            continue
        d = dispatch_runs.get(rid)
        if not run_attempts.may_settle(r):
            disp = r.get("disposition") if isinstance(r.get("disposition"), dict) else {}
            pending[rid] = {"run_id": rid, "attempt": r["attempt"],
                            "why": f"not released ({disp.get('state') or r.get('state')})"}
        elif not (isinstance(d, dict) and d.get("status") not in ACTIVE and d.get("released_attempt") == r["attempt"]):
            pending[rid] = {"run_id": rid, "attempt": r["attempt"], "why": "released, not settled"}
    for rid, d in dispatch_runs.items():
        if not run_attempts.supervised(d) or rid in pending:
            continue
        if not run_attempts.identity_ok(d):
            unknown.append(f"run {rid}: a supervised dispatch record whose attempt cannot be told")
        elif d.get("status") in ACTIVE or d.get("released_attempt") != d["attempt"]:
            pending[rid] = {"run_id": rid, "attempt": d["attempt"], "why": "not settled"}
    return _answer(sorted(pending.values(), key=lambda x: x["run_id"]), unknown)


def node(data_dir: Any, environ: Mapping[str, str] | None = None) -> dict:
    """Whether a node's own state is drained of supervised attempts (see the module's docstring)."""
    from . import node_release
    state = supervisor_state.resolve(data_dir, environ)
    running = node_release.node_running(state.data_dir)
    # where it read (an installation other than the node's reads another, possibly empty, place: said, never guessed)
    read = list(dict.fromkeys((state.root, state.data_dir)))
    if state.refusal is not None:
        return _answer([], [f"the node's supervision state has no single location: {state.refusal}"],
                       node_running=running, read=read)
    pending, unknown = [], []
    for root in dict.fromkeys((state.root, state.data_dir)):
        journal = shimjournal.journal_for(root)
        try:
            records = journal.load()
        except shimjournal.JournalUnreadable as e:
            unknown.append(e.reason)
            records = []
        for r in records:
            if r.version > shimjournal.RECORD_VERSION or r.run is not None or r.hub_attempt is not None:
                pending.append({"launch": r.launch_id, "run_id": r.run, "attempt": r.hub_attempt,
                                "why": f"a run's launch record (version {r.version}) in {journal.directory}"})
        outbox = run_outbox.outbox_for(root)
        try:
            entries, problems = outbox.load()
            names = os.listdir(outbox.directory) if os.path.lexists(outbox.directory) else []
        except OSError as e:
            unknown.append(f"the run outbox {outbox.directory!r} cannot be read (errno {e.errno})")
            continue
        unknown += [str(p) for p in problems]
        for d in entries:
            pending.append({"launch": d.launch_id, "run_id": d.run_id, "attempt": d.hub_attempt,
                            "why": f"a run outbox entry ({d.phase}) in {outbox.directory}"})
        for name in sorted(n for n in names if _TMP.fullmatch(n)):
            pending.append({"launch": None, "run_id": None, "attempt": name[:32],
                            "why": f"a run outbox write left or in flight ({name}) in {outbox.directory}"})
    return _answer(pending, unknown, node_running=running, read=read)
