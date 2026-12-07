"""(Ownership C3-2c-b) The hub's ownership of a supervised dispatched run's ATTEMPT, as pure decisions over a run's
record (nodes.py RUN_PREFIX, `board_state`). DESIGN_NOTES "Ownership C3-2c-b: the hub owns a supervised run's attempt
(dark)" has the rules.

(C3-2c-b-3) Wired on the hub side only (nodes.py, dispatch.py; tests/test_c3_2c_b_foundations.py pins that): the
hub's transaction that reads a run's record applies these and writes the result. Nothing in production marks an
assignment supervised (only the dispatcher's test seam does). The functions take and return plain dicts and do no I/O.

A supervised run's record carries, beside main's fields (all additive, so an ordinary run's record is main's):
- `supervised: true` and `attempt`: the hub's attempt id (32 lowercase hex), minted when the assignment is published
  (`new_attempt`), before any node sees it; a retry is a NEW run id, so a new attempt too;
- `disposition`: None until the node says, then {"state": "stopping" | "held" | "released", "reason": text or None,
  "exit_code": int or None, "go": bool or None, "by": "proof" | "person" | None}. Only "released" is terminal.
Rules:
- IDENTITY FIRST (B2): a report about a supervised run must name its attempt, and is applied only to the attempt it
  names: one naming another attempt is STALE (refused, nothing changed), whatever the record's state; then main's
  terminal idempotency (a duplicate terminal report changes nothing).
- A delayed "stopping" or "held" never regresses a release (B9); "running" only moves an assigned run to running.
- `may_settle`: an ordinary run settles as on main (`ended`); a supervised one only once its attempt is RELEASED.
  Silence never settles it (`lost_ends` False while not released): nothing on the hub substitutes for its node's word.
- `stop` (B2): a stop of a supervised run is an INTENT kept on the record (`stop`), never an end, even while it is
  `assigned` (it may have passed GO with its `running` report lost); it ends only on a release (a confirmed no-GO
  included).
- (C3-2c-c part 1) `person_release`: a person's release of an attempt whose node is gone for good, the same release
  `apply` makes (`by: person`) with who, when and why kept beside it; a late report of that node changes nothing.
"""
from __future__ import annotations

import secrets
from typing import Any

STOPPING, HELD, RELEASED = "stopping", "held", "released"
DISPOSITIONS = (STOPPING, HELD, RELEASED)
REASON_LIMIT = 300
STALE = "stale"                 # a report or stop that names another attempt: refused, nothing changed
NOT_SUPERVISED = "not_supervised"   # a report naming an attempt for a run that has none
MISSING = "missing_attempt"     # a supervised run's report that names no attempt
INVALID = "invalid_record"      # a supervised run's record whose own identity is malformed: owned, nothing applied
MALFORMED = "malformed_report"  # (C3-2c-b-2, P0-4) a report whose own fields do not fit: refused, nothing applied
# (C3-2c-c part 2) A node's typed refusal of a marked assignment before GO (node_runs.REFUSALS, the node's words for
# them): such a release is settled ONCE as a failed start (`refused_before_go`)
REFUSALS = ("refused_key_off", "refused_supervision_not_working")


def refused_before_go(r: Any) -> str | None:
    """(C3-2c-c part 2) The typed refusal a supervised run's release carries (released with no GO, its node refused it
    before any launch: a missing prerequisite there), else None."""
    d = r.get("disposition") if isinstance(r, dict) else None
    if not (identity_ok(r) and released(r) and d.get("go") is False and d.get("reason") in REFUSALS):
        return None
    return d["reason"]


def new_attempt() -> str:
    """A fresh hub attempt id: 32 lowercase hex digits (the shape `shimjournal.is_attempt_id` accepts)."""
    return secrets.token_hex(16)


def is_attempt(value: Any) -> bool:
    return (type(value) is str and len(value) == 32 and all(c in "0123456789abcdef" for c in value))


def supervised(r: Any) -> bool:
    """The record is OWNED as a supervised run's: it carries the marker, whatever its value or its attempt. (Sol's
    review of 2079517, finding 3) Ownership is apart from identity: a marker with a missing or malformed attempt (or a
    marker that is not exactly `true`) is still owned (silence never ends it, nothing settles it) and its identity is
    invalid (`identity_ok`: every report refused). Only a record without the marker (or with it null or false) is an
    ordinary run's, as on main."""
    # (Sol's approval of b4136c0, finding 2) by IDENTITY, never equality: JSON 0 and 0.0 equal False, and are no
    # ordinary run's marker
    marker = r.get("supervised") if isinstance(r, dict) else None
    return isinstance(r, dict) and marker is not None and marker is not False


def identity_ok(r: Any) -> bool:
    """A supervised record's identity is well-formed: the marker exactly `true` and a well-formed attempt."""
    return isinstance(r, dict) and r.get("supervised") is True and is_attempt(r.get("attempt"))


def released(r: Any) -> bool:
    d = r.get("disposition") if isinstance(r, dict) else None
    return isinstance(d, dict) and d.get("state") == RELEASED


def may_settle(r: Any) -> bool:
    """Whether the dispatcher may treat the run as ended (settle, requeue, clean up): an ordinary run once `ended` (as
    main); a supervised one only once its attempt is released."""
    if not isinstance(r, dict):
        return False
    if supervised(r):
        return identity_ok(r) and released(r) and r.get("state") == "ended"
    return r.get("state") == "ended"


def lost_ends(r: Any) -> bool:
    """Whether node silence may end this run (`nodes.end_lost`): an ordinary run's, as main; never a supervised one's
    (silence proves neither exit nor release)."""
    return isinstance(r, dict) and not supervised(r)


def _boolean_or_none(v: Any) -> bool:
    """(C3-2c-b-2, P0-8) By identity: JSON 0, 1 and 1.0 are no booleans."""
    return v is None or v is True or v is False


def check_report(state: Any, attempt: Any = None, disposition: Any = None, reason: Any = None, go: Any = None,
                 released_by: Any = None, exit_code: Any = None) -> str | None:
    """Why the attempt-scoped fields of a report are malformed, else None (the hub answers 422 for one)."""
    if exit_code is not None and (type(exit_code) is not int or not -(2 ** 31) <= exit_code < 2 ** 31):
        return "exit_code must be an integer"       # (P0-8)
    if attempt is None:
        return None if disposition is None and reason is None and go is None and released_by is None \
            else "attempt-scoped fields need an attempt"
    if not is_attempt(attempt):
        return "attempt must be 32 lowercase hex digits"
    if state == "running":
        if disposition not in (None, STOPPING, HELD):
            return "a running report's disposition is stopping or held"
    elif state == "ended":
        if disposition != RELEASED:
            return "an ended report of an attempt is its release"
    else:
        return "state must be running or ended"
    if reason is not None and (not isinstance(reason, str) or not 0 < len(reason) <= REASON_LIMIT
                               or any(ord(c) < 32 or ord(c) == 127 for c in reason)):
        return f"reason must be text of at most {REASON_LIMIT} characters"
    if not _boolean_or_none(go) or released_by not in (None, "proof", "person"):
        return "go is a boolean, released_by proof or person"
    return None


def apply(r: dict, state: str, now: float, *, attempt: Any = None, disposition: Any = None, reason: Any = None,
          exit_code: Any = None, error: Any = None, checkout: Any = None, go: Any = None,
          released_by: Any = None) -> tuple[dict, str | None]:
    """A report applied to a run's record: (the record to keep, None) or (the record unchanged, why refused). Only
    for a report that names an attempt or a supervised run's record; an ordinary run's ordinary report is main's
    (`nodes.report`), untouched. The checks run IDENTITY FIRST (B2), then terminal idempotency."""
    if not supervised(r):
        return r, NOT_SUPERVISED
    if not identity_ok(r):
        return r, INVALID       # (finding 3: owned, its identity unusable: nothing a node says is applied)
    if attempt is None:
        return r, MISSING
    if attempt != r["attempt"]:
        return r, STALE
    # (C3-2c-b-2, P0-4) `apply` checks its own report: a state other than running or ended, a disposition that does
    # not fit the state, a non-boolean `go` or a malformed exit code is refused here, whoever called it
    if check_report(state, attempt, disposition, reason, go, released_by, exit_code) is not None:
        return r, MALFORMED
    if released(r):
        return r, None          # (a duplicate terminal report, or a delayed stopping/held: never regresses)
    if r.get("state") == "ended":
        # (P0-3) ended WITHOUT its release: no writer of this PR makes one (a supervised run ends only by `apply`'s
        # release; `stop`, `lost_ends` and the hub's other enders leave it unended), so it is a damaged record: owned,
        # never taken as already released, and its node's real release is refused rather than swallowed
        return r, INVALID
    out = dict(r) | {"updated_at": now, "node_reported_at": now}
    if state == "running":
        if r.get("state") == "assigned":
            out["state"] = "running"
        if disposition in (STOPPING, HELD):
            out["disposition"] = {"state": disposition, "reason": reason, "exit_code": exit_code, "go": go,
                                  "by": None}
        return out, None
    # ended: the attempt's release (its proof, or a person's), with its observed exit code or none (unknown)
    out |= {"state": "ended", "exit_code": exit_code,
            "error": error if error is not None else ("stopped before start" if go is False else None),
            # (C3-2c-c part 2) a no-GO release's typed refusal kept as its reason (`refused_before_go`); every other
            # release carries none, as before
            "disposition": {"state": RELEASED, "reason": reason if go is False and reason in REFUSALS else None,
                            "exit_code": exit_code, "go": go, "by": released_by}}
    if checkout is not None:
        out["checkout"] = checkout
    return out, None


BY_NODE = "released_by_node"    # (C3-2c-c part 1) a person's release of an attempt its node has released already
PERSON_ERROR = "released by a person on the hub: its node is gone"


def by_person(r: Any) -> bool:
    """(C3-2c-c part 1) The record's attempt was released by a person on the hub (`person_release`), not by its node."""
    pr = r.get("person_release") if isinstance(r, dict) else None
    return released(r) and isinstance(pr, dict) and pr.get("attempt") == r.get("attempt")


def person_release(r: dict, attempt: Any, now: float, audit: dict) -> tuple[dict, str | None]:
    """(C3-2c-c part 1) A PERSON's release of a supervised attempt whose node is gone for good: (the record to keep,
    None); (r, None) unchanged for a duplicate of a person's release of THIS attempt; else (r, why refused). Identity
    first, as `apply`: an unmarked run, an unusable record or another attempt is refused; an attempt its NODE released is
    refused (its node's word stands); one ended without its release is a damaged record. The release itself is `apply`'s
    own (ended, `disposition` released, `by: person`, its exit code unknown), so the dispatcher settles it as after a
    node's release; `person_release` (who, when, why: `audit`) is kept beside it. The node's last report time is the
    node's, never the person's (`apply` stamps it; it is put back)."""
    if not supervised(r):
        return r, NOT_SUPERVISED
    # (identity before the duplicate's answer: another attempt is never answered as this one's release)
    why = INVALID if not identity_ok(r) else STALE if attempt != r["attempt"] else None
    if why is not None:
        return r, why
    if released(r):
        return r, (None if by_person(r) else BY_NODE)
    # (ended WITHOUT its release, a damaged record: `apply`'s own P0-3 refusal, INVALID)
    out, why = apply(r, "ended", now, attempt=attempt, disposition=RELEASED, error=PERSON_ERROR, go=None,
                     released_by="person")
    if why is not None:
        return r, why
    out.pop("node_reported_at")
    if "node_reported_at" in r:
        out["node_reported_at"] = r["node_reported_at"]
    out["person_release"] = dict(audit) | {"attempt": attempt}
    return out, None


def stop(r: dict, how: str, now: float, attempt: Any = None) -> tuple[dict | None, str | None]:
    """A stop of a supervised run: (the record to keep, None), (None, None) for nothing to write, or (None, STALE) for
    a stop that names another attempt (B10: a stop bound to an earlier attempt is no stop of this one). The intent is
    kept (`stop`, escalating only), never an end: the run ends on its release alone."""
    if attempt is not None and attempt != r.get("attempt"):
        return None, STALE
    if released(r) or r.get("state") == "ended":
        return None, None
    if r.get("stop") == "kill" or r.get("stop") == how:
        return None, None
    return dict(r) | {"stop": how, "updated_at": now}, None
