"""(Ownership C3-2c-c part 1) The fail-closed DRAIN CHECKS a person, or a deploy script, runs BEFORE a downgrade.
DESIGN_NOTES "Ownership C3-2c-c part 1" has the rollback procedure.

Code older than FLOOR (the deployed build 6d51950, and main before C3-2c-b, included) cannot own a supervised attempt:
given a hub database that holds one it drops the mark and can end an unreleased attempt; given a node's launch journal
with a version-3 or version-4 record it cannot read it. A stored marker would protect nothing (old code ignores it), so
the protection is these checks, each answering "yes" (drained: nothing of a supervised attempt is left, exit 0), "no"
(something is: listed by its ids, exit 1) or "unknown" (something could not be read or parsed: never taken as drained,
exit 3).

- `hub(db_path)`: every attempt in the hub's `node.run.*` and `dispatch.run.*` records released AND settled (the
  dispatch record of that very attempt in a settled status, carrying it as `released_attempt` and `requests_settled`);
  nothing held, stopping, unreleased or unsettled; contradictory or malformed settlement evidence is "unknown". The
  database is opened READ-ONLY (`mode=ro`) and read in ONE read transaction (SQLite's shared read lock, held for two
  SELECTs); nothing is migrated or repaired, and the database and its `-wal` are never written. (The independent
  review of 46d9e19, nit 2) SQLite itself may CREATE or update the `-shm` (the WAL's shared-memory index) beside them,
  when a `-wal` is there without one (after a hub crash, or a copied database): that file only.
- `node(data_dir)`: the node's supervision state at every place a node of this installation may have left it: the
  root `supervisor_state.resolve` decides, the data directory's own, and (the independent review of 46d9e19, should 1)
  the root the data directory's pointer names when it is another. That last root must be there and readable, else
  "unknown"; an unreadable or malformed pointer is "unknown" too. There: no launch journal record an older build
  cannot read (version 3 or more) or that names a run or a hub attempt, and no run outbox entry in any phase (a
  temporary file included). Files only: it can run while the node is stopped. It locks nothing but the instant's
  shared flock `node_release.node_running` takes to say whether a node runs there; it never writes, sweeps or repairs
  (the node's own start sweeps outbox temporaries; this never does).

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
# (Sol's review of 630d2fc, finding 2) the statuses a SETTLED supervised run's dispatch record has (`_finish`: exited,
# timeout, stopped; `_supervised_orphan`: stopped, gone, timeout). Any other status outside ACTIVE is "unknown"
SETTLED = ("exited", "timeout", "stopped", "gone")
# (Sol's approval of 07e569d) Every status an ORDINARY dispatch record can carry, from the code of this build, of main
# (6a8e7cc: the same dispatch.py statuses) and of the deployed build (6d51950, read with `git show`): `_launch` starting,
# running, spawn_failed; `check_orphans` orphaned, gone, stopped (its stop mode or `ended_as`), timeout (`_reap_orphans`'
# `ended_as`); `_finish` exited, timeout (`_reap`, `_ended_status`), stopped (`stop_children`); `_launch_due`
# preflight_failed; `_route_by_access` routed. (The independent review of 46d9e19, nit 5) Two other writers store
# dispatch records, and neither adds a status: `workstreams.reserve_delivery` stores the record `_launch` built (status
# starting), and `workstreams.reset_delivery` only adds `reset_by_human` to an ended one, so the set is still every
# status. Any other value (empty, unrecognized) is no ordinary run's: "unknown". (C3-2c-c part 2) `_launch` unpublished:
# a supervised launch whose node stopped being ready before its publication (nothing published; its record unmarked)
ORDINARY_STATUSES = ("starting", "running", "orphaned") + SETTLED + ("spawn_failed", "preflight_failed", "routed",
                                                                     "unpublished")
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
        rid = key.split(".", 2)[2]
        if not run_attempts.supervised(rec) and not _ordinary(rec, rid, key.startswith(NODE_RUN)):
            # (Sol's review of f347dfc, finding 1) neither marked nor shaped as an ordinary run's: never taken as one
            unknown.append(f"record {key} is neither an ordinary run's nor marked supervised")
            continue
        (node_runs if key.startswith(NODE_RUN) else dispatch_runs)[rid] = rec
    pending: dict[str, dict] = {}
    judged = set()
    for rid, r in node_runs.items():
        if not run_attempts.supervised(r):
            continue
        judged.add(rid)
        if not run_attempts.identity_ok(r):
            unknown.append(f"run {rid}: a supervised record whose attempt cannot be told")
            continue
        if not run_attempts.may_settle(r):
            disp = r.get("disposition") if isinstance(r.get("disposition"), dict) else {}
            pending[rid] = {"run_id": rid, "attempt": r["attempt"],
                            "why": f"not released ({disp.get('state') or r.get('state')})"}
            continue
        _settled(rid, r["attempt"], dispatch_runs.get(rid), pending, unknown, ACTIVE, "released, ")
    for rid, d in dispatch_runs.items():
        if rid in judged or not run_attempts.supervised(d):
            continue
        if not run_attempts.identity_ok(d) or rid in node_runs:
            # (Sol's review of 630d2fc, finding 2) an unusable identity, or a hub record of the run WITHOUT the mark
            unknown.append(f"run {rid}: a supervised dispatch record whose attempt or pairing cannot be told")
            continue
        _settled(rid, d["attempt"], d, pending, unknown, ACTIVE, "")
    return _answer(sorted(pending.values(), key=lambda x: x["run_id"]), unknown)


# the fields only a supervised run's records carry: on an unmarked record, contradictory ownership evidence
_OWNED = ("attempt", "disposition", "person_release", "released_attempt", "requests_settled", "released_by_person")


def _ordinary(rec: dict, rid: str, hub_side: bool) -> bool:
    """(Sol's review of f347dfc, finding 1) An unmarked record is taken as an ORDINARY run's only when it has the shape
    every writer gives one: its own run id (its key's), and on the hub's side its node and a state (nodes.assign), on
    the dispatcher's a status (every `_record`); and none of the fields only a supervised run's records carry. A
    damaged record (`{}`), or an unmarked one carrying an attempt, is "unknown"."""
    if rec.get("run_id") != rid or any(k in rec for k in _OWNED):
        return False
    if hub_side:
        return isinstance(rec.get("node"), str) and rec.get("state") in ("assigned", "running", "ended")
    return rec.get("status") in ORDINARY_STATUSES


def _settled(rid: str, attempt: str, d: Any, pending: dict, unknown: list, active: tuple, released: str) -> None:
    """(Sol's review of 630d2fc, findings 1 and 2) Whether a released attempt's dispatch record proves it SETTLED: the
    record is a supervised one of this very attempt, its status one a settled supervised run has (SETTLED), the release
    taken (`released_attempt`) and every request settled (`requests_settled`, which the dispatcher writes only once all
    of them returned: a dispatcher that died between the settled status and its requests has not written it). A
    missing record, another attempt, no mark, or a status that is neither active nor settled is "unknown"."""
    if not isinstance(d, dict):
        unknown.append(f"run {rid}: no dispatch record for its released attempt")
        return
    if not run_attempts.identity_ok(d) or d["attempt"] != attempt:
        unknown.append(f"run {rid}: its dispatch record names no supervised attempt, or another")
        return
    status = d.get("status")
    if status in active:
        why = "not settled"
    elif status not in SETTLED:
        unknown.append(f"run {rid}: its dispatch status is not one a settled run has")
        return
    elif d.get("released_attempt") != attempt:
        why = "settled without its release taken"
    elif d.get("requests_settled") != attempt:
        why = "its requests not settled"
    else:
        return
    pending[rid] = {"run_id": rid, "attempt": attempt, "why": released + why}


def node(data_dir: Any, environ: Mapping[str, str] | None = None) -> dict:
    """Whether a node's own state is drained of supervised attempts (see the module's docstring)."""
    from . import node_release
    state = supervisor_state.resolve(data_dir, environ)
    running = node_release.node_running(state.data_dir)
    # where it read (an installation other than the node's reads another, possibly empty, place: said, never guessed)
    roots = [state.root, state.data_dir]
    pending, unknown = [], []
    # (The independent review of 46d9e19, should 1) the root the pointer names: a node of this installation used it
    # last, and may have left an outbox entry there with no journal record (which `resolve` alone would not see).
    # (Sol's review of 388f31c) EVERY stored pointer is validated, before the roots are deduplicated, whether or not it
    # names the root resolved now: one that is unreadable, malformed or not absolute, or a root it names that is missing
    # or cannot be listed (an unmounted volume, say), is "unknown": that root's state cannot be shown empty
    pointed = supervisor_state._pointer(state.data_dir)
    # (Sol's review of 403c370) absent means NOTHING at the pointer's name: `_pointer` reads a dangling link as absent
    # (its open raises FileNotFoundError), so the name itself is looked at; any other failure to look is not absence
    try:
        os.lstat(os.path.join(state.data_dir, supervisor_state.POINTER_FILE))
        named = True
    except FileNotFoundError:
        named = False
    except OSError:
        named = True
    if pointed is None and named:
        pointed = ""        # (there, and no pointer read from it: malformed, "unknown" below)
    # (C3-2c-c part 2, Part 0 c) such an answer stays "unknown" until a person acts, so it says what clears it
    clears = (f"; first check that root is not merely unmounted, moved or unreadable to you (mount it, or run the "
              f"check as the node's user); if it is gone for good and held nothing, removing the pointer file "
              f"{os.path.join(state.data_dir, supervisor_state.POINTER_FILE)!r} clears this (this check writes nothing)")
    if pointed is not None:
        if not os.path.isabs(pointed):
            unknown.append(f"the state root pointer in {state.data_dir!r} is unreadable, malformed or not absolute"
                           + clears)
        else:
            pointed = os.path.realpath(pointed)
            roots.append(pointed)
            try:
                os.lstat(pointed)
                os.listdir(pointed)
            except OSError as e:
                unknown.append(f"the state root the pointer names, {pointed!r}, cannot be read (errno {e.errno})"
                               + clears)
    read = list(dict.fromkeys(roots))
    if state.refusal is not None:
        return _answer([], [f"the node's supervision state has no single location: {state.refusal}"] + unknown,
                       node_running=running, read=read)
    for root in read:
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
