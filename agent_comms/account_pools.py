"""Account pools: one name for interchangeable agents, balanced by headroom (DESIGN_NOTES "Account pools").

Two subscriptions of one CLI work through the board as two agents (agent_accounts.py: `claude-work` beside
`claude-code`). A POOL names such agents in preference order, and a NEW session may be asked for by the pool's name
wherever its agent is named: `board_session_spawn(child_agent=...)`, the human's `board session start --agent` and
`start --parent ... --agent`. Three hub settings, all under `[dispatch.sessions.spawn]` and read on the hub only
(pools apply to the human's root starts whether or not child sessions are enabled):

- `pools`: pool name -> member agents, in preference order. A member appears once; a pool name is never a member of
  any pool. A pool whose name is also an agent's is void: the name means that agent, exactly as before, and
  capabilities say why the pool is not offered. Its active members must be of one runtime family (Claude or Codex),
  else a start naming it is refused with the reason; a member that is not an active agent is passed over, with that
  reason, like any member that cannot be started.
- `pool_rules`: project (as the board names it: agent_accounts.project_id) -> optional `prefer`, `only` and `never`
  lists of agent names (members of some pool). For a pool started in that project: `only` cuts it down to the listed
  members (an `only` that names none of THIS pool's members does not apply to it), `never` takes members out, and
  `prefer` puts the listed members first, in that order, ahead of the pool's own order. `never` wins over the other
  two (a name in both is simply out). They narrow and reorder and never add a member; nothing they say overrides
  [dispatch.agent_projects], what a node offers, access, the grant or any other check. A rule that leaves no member
  refuses the start with the reason.
- `pool_headroom`: `skip_at_percent` (90: a member with a usage window at or above this is skipped),
  `stale_minutes` (60: an observation older than this is ignored) and `cooldown_minutes` (30: how long an account that
  hit its limit counts as exhausted when no reset time is known).

Two rules hold everything here together:
(a) ELIGIBLE has one definition: the creating path's own checks for that agent. `choose` takes them as `eligible`
    from the path itself (hosted._root_problem, hosted_tree.member_problem, hosted_spawn._member_problem), which are
    the very functions the creation runs, so a member the choice passes is one the creation accepts, and one the
    creation would refuse is passed over with the reason it would give.
(b) USAGE IS ADVISORY AND TOTAL: every usage value, wherever it is read (a provider's stream, the host, the node's
    report, the hub's hello, the hub's own record), goes through `providers.clean_usage`, which cannot raise; what it
    cannot use is dropped. Usage can change which eligible member is taken, never whether one is, and nothing about
    it can make a turn, a session, a heartbeat or a request fail.

`choose` decides inside the write that creates the session, on the settings read once in that write: the members in
rule order; those that fail `eligible` are dropped with their reasons; of the rest the first with room is taken, a
member with a window at or over the threshold, or exhausted, being skipped ("overflow"). Unknown usage counts as room.
If every eligible member is near its limit the first eligible one is taken anyway and the reason says so: headroom
never refuses work. The session is then that member's, and its record keeps how it was chosen (`pool`: the name, the
reason and a short summary), for `board session show` and the spawn audit (which posts the summary only).

A pool may opt in to the BALANCING POLICY (`pool_headroom.balance.<pool>`, DESIGN_NOTES "Account pools: the balancing
policy"; `_balance`): the same eligible members, screened as above and by a per-member weekly reserve, then ranked by
weekly all-models usage (a reset within reset_window_hours first, else the pool's first member while it has more than
primary_until_left_percent left, else the most left). Under it the hub keeps each runner's newest weekly observation
in a field of its own beside main's windows (`_weekly_field`), read only by the policy. Without it, everything here
is as it was.

Usage comes from nodes (`store_usage`, from a hello that carries `usage`, which a node sends only after the hub's
hello answer asked for it: `report_usage`, said only while pools are configured): per runner, one observation per
window, each with its own age. Nothing here can tell which subscription a process really used: the board sets the
account folder, the CLI decides what it does with it.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Callable

from .config import NAME_RE
from .providers import FAILED_TURN, USAGE_WINDOWS_MAX, clean_usage, number

log = logging.getLogger("agent_comms.account_pools")

POOLS = "[dispatch.sessions.spawn.pools]"
RULES = "[dispatch.sessions.spawn.pool_rules]"
HEADROOM = "[dispatch.sessions.spawn.pool_headroom]"
RULE_KEYS = ("prefer", "only", "never")
MAX_POOLS, MAX_MEMBERS, MAX_RULES = 20, 10, 200
HEADROOM_DEFAULTS = {"skip_at_percent": 90, "stale_minutes": 60, "cooldown_minutes": 30}
HEADROOM_BOUNDS = {"skip_at_percent": (1, 100), "stale_minutes": (1, 7 * 24 * 60), "cooldown_minutes": (1, 7 * 24 * 60)}
# The opt-in balancing policy (DESIGN_NOTES "Account pools: the balancing policy"): pool name -> its settings, a table
# INSIDE pool_headroom (the spawn table's own keys are dispatch.py's), read wherever pool_headroom is. None: main's.
BALANCE = "[dispatch.sessions.spawn.pool_headroom.balance]"
BALANCE_DEFAULTS = {"primary_until_left_percent": 25, "reset_window_hours": 24}
BALANCE_BOUNDS = {"primary_until_left_percent": (0, 100), "reset_window_hours": (0, 7 * 24)}
WEEKLY = "seven_day"    # Claude's weekly ALL-MODELS window (`unifiedWindows`), never a per-model one (seven_day_opus)
# (The owner's ruling, B1(a); `_balance`) when only members with an UNVERIFIED reserve pass the screen and another was
# skipped only for a shorter window, the unverified one is taken. False: the one skipped for the shorter window.
UNVERIFIED_FIRST = True
SHORTER_WINDOWS = {"five_hour"}     # windows KNOWN to be shorter than the week: that rule's evidence (`_known_shorter`)
USAGE_PREFIX = "host.usage."       # <node>: runner key -> window -> the latest observation that node reported
WEEKLY_FIELD = "#weekly"    # ... and, only under a policy, runner key -> the policy's own weekly observation
                            # (`_weekly_field`; "#" is in no runner key, so it is never read as one)
RESET_HORIZON = 8 * 86400          # a reset time further out than this (the longest window is 7 days) is not believed
REASON_MAX = 300                   # characters of one member's reason kept in a choice's `why`
WHY_MAX = 4000                     # ... and of the whole `why`


# ---------------------------------------------------------------- settings (static checks: DispatchConfig loads them)


def _names(v: Any, what: str) -> list[str]:
    if (not isinstance(v, list) or not v or len(v) > MAX_MEMBERS
            or any(not isinstance(n, str) or not NAME_RE.match(n) for n in v) or len(set(v)) != len(v)):
        raise ValueError(f"{what} must be a list of 1 to {MAX_MEMBERS} distinct agent names")
    return list(v)


def parse_pools(v: Any) -> dict[str, list[str]]:
    if not isinstance(v, dict) or len(v) > MAX_POOLS:
        raise ValueError(f'{POOLS} must be a table of at most {MAX_POOLS} pool = ["agent", ...]')
    out = {}
    for name, members in v.items():
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ValueError(f"{POOLS}: a pool's name must be written like an agent name (lowercase, a-z0-9_-)")
        out[name] = _names(members, f"{POOLS} {name}")
    taken = {m for ms in out.values() for m in ms}
    both = sorted(taken & set(out))
    if both:
        raise ValueError(f"{POOLS}: {both[0]} is both a pool and a member of one; a pool's members are agents")
    return out


def parse_rules(v: Any) -> dict[str, dict[str, list[str]]]:
    """Each project's lists as written. A name in `never` and in `prefer` or `only` too is not an error: `never`
    wins (`ordered`)."""
    from .agent_accounts import project_id

    if not isinstance(v, dict) or len(v) > MAX_RULES:
        raise ValueError(f'{RULES} must be a table of at most {MAX_RULES} "/absolute/project" = {{prefer, only, '
                         'never}}')
    out = {}
    for project, rule in v.items():
        q = project_id(project)
        if (q is None or not q.startswith("/") or q.startswith("//") or len(q) > 1024
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in q) or q != _normal(q)):
            raise ValueError(f"{RULES}: each project must be an absolute, normalized path, as the board shows it")
        if not isinstance(rule, dict) or not rule or set(rule) - set(RULE_KEYS):
            raise ValueError(f"{RULES} {project} must be a table of prefer, only and/or never (lists of agent names)")
        if q in out:
            raise ValueError(f"{RULES}: {q} is given twice")
        out[q] = {k: _names(rule[k], f"{RULES} {project} {k}") for k in RULE_KEYS if k in rule}
    return out


def _normal(path: str) -> str:
    import os
    return os.path.normpath(path)


def parse_headroom(v: Any) -> dict[str, Any]:
    if not isinstance(v, dict):
        raise ValueError(f"{HEADROOM} must be a table")
    out = dict(HEADROOM_DEFAULTS)
    for k, x in v.items():
        if k == "balance":
            balance = parse_balance(x)
            if balance:         # an empty table is no policy: the settings stay main's
                out[k] = balance
            continue
        if k not in HEADROOM_BOUNDS:
            raise ValueError(f"unknown setting {HEADROOM} {k}")
        lo, hi = HEADROOM_BOUNDS[k]
        f = number(x)
        if f is None or not lo <= f <= hi:
            raise ValueError(f"{HEADROOM} {k} must be a number from {lo} to {hi}")
        out[k] = x
    return out


def parse_balance(v: Any) -> dict[str, dict]:
    """Each pool's policy, its defaults filled in: primary_until_left_percent, reset_window_hours and `reserve` (member
    -> the weekly percent to leave it). Whether the pool and the members exist is the board's to say at each start (the
    spawn table's cross-check is dispatch.py's): a policy of no pool, or a reserve of no member, does nothing, and
    `board pool show` says so (`notes`)."""
    if not isinstance(v, dict) or len(v) > MAX_POOLS:
        raise ValueError(f"{BALANCE} must be a table of at most {MAX_POOLS} pool = {{primary_until_left_percent, "
                         "reset_window_hours, reserve}")
    out = {}
    for pool, p in v.items():
        if not isinstance(pool, str) or not NAME_RE.match(pool) or not isinstance(p, dict):
            raise ValueError(f"{BALANCE}: each entry is a pool's name = a table")
        got: dict[str, Any] = dict(BALANCE_DEFAULTS) | {"reserve": {}}
        for k, x in p.items():
            if k == "reserve":
                if not isinstance(x, dict) or len(x) > MAX_MEMBERS or any(
                        not isinstance(n, str) or not NAME_RE.match(n) or number(r) is None or not 0 < number(r) < 100
                        for n, r in x.items()):
                    raise ValueError(f"{BALANCE} {pool} reserve must be a table of agent = a percent above 0 and "
                                     "below 100")
                got["reserve"] = {n: number(r) for n, r in x.items()}
                continue
            if k not in BALANCE_BOUNDS:
                raise ValueError(f"unknown setting {BALANCE} {pool} {k}")
            lo, hi = BALANCE_BOUNDS[k]
            f = number(x)
            if f is None or not lo <= f <= hi:
                raise ValueError(f"{BALANCE} {pool} {k} must be a number from {lo} to {hi}")
            got[k] = f
        out[pool] = got
    return out


def balance_of(cfg: Any, pool: str) -> dict | None:
    """The pool's balancing policy on this reading of the settings, or None: main's choice, byte for byte."""
    b = cfg.pool_headroom.get("balance") if isinstance(cfg.pool_headroom, dict) else None
    return b.get(pool) if isinstance(b, dict) else None


def cross_check(pools: dict[str, list[str]], rules: dict[str, dict[str, list[str]]]) -> None:
    """Every name a rule gives is a member of some pool (a rule never adds a member, so another name is a typo)."""
    members = {m for ms in pools.values() for m in ms}
    for project, rule in rules.items():
        for k, names in rule.items():
            for n in names:
                if n not in members:
                    raise ValueError(f"{RULES} {project} {k}: {n} is not a member of any pool in {POOLS}")


# ---------------------------------------------------------------- the hub's view


def _spawn(board: Any):
    from .hosted_tree import spawn_config
    return spawn_config(board)


def _agents(conn) -> dict[str, str]:
    from . import nodes
    return {r["name"]: r["runtime"] for r in conn.execute(
        "SELECT name, runtime FROM agents WHERE active = 1 AND is_human = 0 ORDER BY name")
        if r["runtime"] != nodes.NODE_RUNTIME}


def configured(board: Any, spawn: Any = None) -> bool:
    return bool((spawn if spawn is not None else _spawn(board)).pools)


def maybe_pool(board: Any, name: Any) -> bool:
    """Whether a creating path must look at `name` as a pool's, in its write (with a fresh reading of the settings
    there): pools are configured and `name` is not an agent's. An agent's name (or none) takes main's path untouched,
    whatever the settings say."""
    return isinstance(name, str) and configured(board) and name not in _agents(board.conn)


def pool_for(board: Any, name: Any, spawn: Any = None) -> str | None:
    """`name` as a pool to resolve on this reading of the settings (`spawn`), or None: no pools, not a pool's name,
    or also an agent's name, which then means that agent as it always did."""
    cfg = spawn if spawn is not None else _spawn(board)
    if not cfg.pools or not isinstance(name, str) or name not in cfg.pools:
        return None
    return None if name in _agents(board.conn) else name


def family(runtime: str) -> str:
    """The CLI an agent's runtime is: `claude-code` and every other claude* is Claude, codex* is Codex."""
    for f in ("claude", "codex"):
        if runtime.startswith(f):
            return f
    return runtime


def problem(board: Any, pool: str, spawn: Any = None) -> str | None:
    """What is wrong with the pool as a whole as the board stands now, or None: it has an agent's name, or its
    active members mix runtime families. (A member that is not an active agent is that member's problem only.)"""
    cfg = spawn if spawn is not None else _spawn(board)
    agents = _agents(board.conn)
    if pool in agents:
        return (f"pool {pool} has the name of an agent, so {pool} means that agent; rename the pool in {POOLS}")
    kinds = sorted({family(agents[m]) for m in cfg.pools[pool] if m in agents})
    if len(kinds) > 1:
        return (f"pool {pool} mixes runtimes ({', '.join(kinds)}); a pool's members must all be one CLI's accounts "
                f"(fix {POOLS})")
    return None


def ordered(cfg: Any, pool: str, project: Any) -> tuple[list[str], list[str]]:
    """(the pool's members in the order the project's rule leaves them, what the rule did, in words). `only` cuts
    (when it names a member of this pool), `never` removes (and wins over the others), `prefer` moves to the front."""
    from .agent_accounts import project_id

    members = list(cfg.pools[pool])
    rule = cfg.pool_rules.get(project_id(project) or "") or {}
    notes = []
    never = [n for n in rule.get("never", []) if n in members]
    only = [n for n in rule.get("only", []) if n in members]
    if only:
        members = [m for m in members if m in only]
        notes.append("only " + ", ".join(only))
    if never:
        members = [m for m in members if m not in never]
        notes.append("never " + ", ".join(never))
    prefer = [n for n in rule.get("prefer", []) if n in members]
    if prefer and prefer != members[:len(prefer)]:
        notes.append("prefer " + ", ".join(prefer))
    members = prefer + [m for m in members if m not in prefer]
    return members, notes


def describe(pool: str, members: list[str], balanced: bool = False) -> str:
    """One line for capabilities and the spawn frame: the order, never a promise of a member."""
    if balanced and len(members) > 1:   # the opt-in policy (`_balance`): no longer first-then-overflow
        return (f"{pool}: {', '.join(members)}, balanced by the hub (the pool's first member until its weekly usage "
                "runs low, then the most left; a member near its reset first)")
    if len(members) == 1:
        return f"{pool}: {members[0]} (the only member that can be started here)"
    if len(members) == 2:
        return f"{pool}: {members[0]} first, {members[1]} when it is near its limit"
    return (f"{pool}: {members[0]} first, then " + ", then ".join(members[1:])
            + ", each when the ones before it are near their limits")


def offered(board: Any, project: Any, placeable: list[str], spawn: Any = None) -> list[dict]:
    """The pools a caller could name: each with at least one member in `placeable` (agents that pass the start's own
    checks, as the caller found them), in rule order, and its line. Nothing when no pools are set."""
    cfg = spawn if spawn is not None else _spawn(board)
    out = []
    for pool in cfg.pools:
        if problem(board, pool, cfg) is not None:
            continue
        members = [m for m in ordered(cfg, pool, project)[0] if m in placeable]
        if members:
            balanced = balance_of(cfg, pool) is not None
            out.append({"pool": pool, "agents": members,
                        "about": describe(pool, members, True) if balanced else describe(pool, members)})
    return out


def problems(board: Any, spawn: Any = None) -> list[str]:
    cfg = spawn if spawn is not None else _spawn(board)
    return [p for p in (problem(board, pool, cfg) for pool in cfg.pools) if p]


# ---------------------------------------------------------------- headroom


def _observations(conn, node: str | None, agent: str, runtime: str | None) -> list[dict]:
    """What the hub keeps for the runner this agent runs with on `node`: every observation, each cleaned again on the
    way out (rule (b)), with the hub time it was seen. Never raises; anything unusable is left out."""
    from . import nodes
    try:
        if not node:
            return []
        info = nodes._get(conn, nodes.NODE_PREFIX + node)
        record = nodes._get(conn, USAGE_PREFIX + node)
        key = nodes.runner_key(info, agent, runtime) if isinstance(info, dict) else None
        windows = record.get(key) if isinstance(record, dict) and key else None
        out = []
        for obs in (windows.values() if isinstance(windows, dict) else ()):
            clean = clean_usage(obs)
            seen = number(obs.get("observed_at")) if isinstance(obs, dict) else None
            if clean is not None and seen is not None:
                out.append(clean | {"observed_at": seen})
        return out
    except Exception:
        _once("could not read a node's usage record; taking it as unknown")
        return []


def _at(ts: float) -> str:
    from .core import iso
    try:
        return (iso(ts) or "").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return "an unreadable time"


RANK = {"unknown": 0, "room": 1, "over": 2, "exhausted": 3}


def _reset(obs: dict) -> float | None:
    """The reading's reset time, when it is believed: at most RESET_HORIZON after the reading was seen."""
    resets = obs.get("resets_at")
    return float(resets) if resets is not None and resets <= float(obs["observed_at"]) + RESET_HORIZON else None


def expires(obs: dict, headroom: dict) -> tuple[float, bool]:
    """(when this reading stops counting, whether it is an exhausted mark), by its own rule (the usage table): an
    exhausted mark at its window's reset (a failed turn's only if that reset was ahead when the mark was seen), else at
    the end of the cool-down; any other reading at the earlier of its window's reset and `stale_minutes` after it was
    seen. A reset time is believed up to RESET_HORIZON after the observation. The one rule both the standing and the
    record's retention (`store_usage`) follow."""
    seen, resets = float(obs["observed_at"]), _reset(obs)
    if obs.get("exhausted") is True:
        cooldown = seen + float(headroom["cooldown_minutes"]) * 60
        if obs.get("window") == FAILED_TURN:
            # A turn that failed now: until a reset still ahead when it was seen, else the cool-down (a reset it
            # inherited from an earlier refusal, already past, says nothing about this one).
            return (resets if resets is not None and resets > seen else cooldown), True
        # The provider's own refusal of a window: until that window's reset (one already past when it was seen means
        # the window has reset: room), else the cool-down.
        return (resets if resets is not None else cooldown), True
    stale = seen + float(headroom["stale_minutes"]) * 60
    return (min(stale, resets) if resets is not None else stale), False


def standing_of(obs: dict, now: float, headroom: dict) -> tuple[str, str]:
    """One observation: ("room" | "unknown" | "over" | "exhausted", what was seen, in words), by the usage record's
    rules (DESIGN_NOTES "Account pools", the table; `USAGE_RULES` in the tests). Unknown and stale count as room."""
    until, marked = expires(obs, headroom)
    name = obs.get("label") or (obs.get("window") if obs.get("window") != FAILED_TURN else None)
    window = f" of its {name} window" if name else ""
    if marked:
        if now < until:
            which = f"its {name} limit" if name else "its limit"
            timed = until == _reset(obs)
            return "exhausted", f"hit {which} (until {_at(until)}" + ("" if timed else ", a cool-down") + ")"
        return "unknown", "its limit has reset since it was hit"
    if now >= until:
        return "unknown", "its usage window has reset since, or was last seen too long ago"
    pct = obs.get("percent")
    if pct is None:
        return "unknown", "its usage is not known"
    resets = _reset(obs)
    shown = f"{pct:g}%{window}" + (f" until {_at(resets)}" if resets is not None else "")
    return ("over" if pct >= float(headroom["skip_at_percent"]) else "room"), f"at {shown}"


def standing(observations: list[dict], now: float, headroom: dict) -> tuple[str, str]:
    """A member's standing: the worst of its observations (each window has its own), exhausted > over > room >
    unknown. No observation: unknown."""
    best = ("unknown", "no usage seen")
    for obs in observations:
        got = standing_of(obs, now, headroom)
        if RANK[got[0]] > RANK[best[0]]:
            best = got
    return best


def _known_shorter(obs: dict) -> bool:
    """Whether a window is KNOWN to be shorter than the week: an EXACT allowlist of identities (the window's own key,
    `SHORTER_WINDOWS`), nothing else. A label is never evidence; every `seven_day*`, `failed_turn`, every Codex slot
    whatever its label, and anything unrecognised does not qualify."""
    return obs.get("window") in SHORTER_WINDOWS


def _policy_observations(conn, node: str | None, agent: str, runtime: str | None) -> list[dict]:
    """What the balancing policy reads for a member: main's windows EXCEPT the weekly one, and the weekly observation
    from the policy's own field (`_weekly_field`) when it has an entry for the runner: then that entry ONLY (a clear
    included). With no entry there (a policy just enabled, or turned off and on, a runner re-added), main's own
    `seven_day` window, by the same `weekly` rules, until a weekly report writes the field. Never raises (rule (b))."""
    from . import nodes
    every = _observations(conn, node, agent, runtime)
    got = [o for o in every if o.get("window") != WEEKLY]
    try:
        info = nodes._get(conn, nodes.NODE_PREFIX + node)
        key = nodes.runner_key(info, agent, runtime)
        side = nodes._get(conn, USAGE_PREFIX + node).get(WEEKLY_FIELD)
        if not isinstance(side, dict) or key not in side:
            return got + [o for o in every if o.get("window") == WEEKLY]
        obs = side[key]
        clean, seen = clean_usage(obs), number(obs.get("observed_at"))
        return got + ([clean | {"observed_at": seen}] if clean is not None and seen is not None else [])
    except Exception:       # no field, no runner, nothing usable: no weekly figure (unknown)
        return got


def weekly(observations: list[dict], now: float, headroom: dict) -> dict:
    """A member's weekly all-models figure, for the balancing policy: `used` (percent, or None: unknown), `kind`
    ("fresh"; "estimate": past stale_minutes, kept until its own reset; "unknown"), `reset` (a credible weekly reset
    still ahead, kept past stale_minutes for the override, or None), `seen` (when it was observed) and `out` (no weekly
    usage left: a live refusal of the weekly window, or 100% used)."""
    obs = next((o for o in observations if o.get("window") == WEEKLY), None)
    if obs is None:
        return {"used": None, "kind": "unknown", "reset": None, "seen": None, "out": False}
    seen, reset = float(obs["observed_at"]), _reset(obs)
    stale = seen + float(headroom["stale_minutes"]) * 60
    fresh = now < (min(stale, reset) if reset is not None else stale)
    reset = reset if reset is not None and reset > now else None
    pct = obs.get("percent")
    kind = "unknown" if pct is None else "fresh" if fresh else "estimate" if reset is not None else "unknown"
    used = pct if kind != "unknown" else None
    marked = obs.get("exhausted") is True and now < expires(obs, headroom)[0]
    return {"used": used, "kind": kind, "reset": reset, "seen": seen,
            "out": marked or (used is not None and used >= 100)}


def _left(w: dict) -> str:
    return (f"{100 - w['used']:g}% of its weekly usage left"
            + (f" (an estimate: last seen {_at(w['seen'])})" if w["kind"] == "estimate" else ""))


def _balance(conn, cfg: Any, pool: str, policy: dict, can: list, agents: dict, now: float,
             headroom: dict) -> tuple[tuple, list[str], str]:
    """(the member taken, what was said, the summary's words) by the pool's balancing policy (DESIGN_NOTES "Account
    pools: the balancing policy"), over `can` (the eligible members in the project's order). Screen: a member
    exhausted or with a fresh window at or over skip_at_percent is skipped, as without a policy; a member with a
    reserve is held back while its weekly use is at or over 100 - reserve and another eligible member still has
    weekly usage. Rank: (a) the earliest weekly reset within reset_window_hours; (b) the primary (the pool's own first
    member) while it has more than primary_until_left_percent left (unknown counts as room, as everywhere here); (c)
    the most weekly usage left, a fresh reading before an estimate before an unknown one; ties and the fallback by the
    project's order. None left: the first eligible member that keeps every reserve, else the first: headroom never
    refuses work, and the reason says which rule was broken."""
    facts, short_only = {}, set()
    for m, node, _ in can:
        got = _policy_observations(conn, node, m, agents[m])
        facts[m] = (standing(got, now, headroom), weekly(got, now, headroom))
        blocking = [o for o in got if standing_of(o, now, headroom)[0] in ("over", "exhausted")]
        if blocking and all(_known_shorter(o) for o in blocking):
            short_only.add(m)       # screened ONLY by windows KNOWN to be shorter than the week (never failed_turn)
    reserve = {m: r for m, r in policy["reserve"].items() if m in facts}

    def held(m: str) -> bool:
        used = facts[m][1]["used"]
        return (m in reserve and used is not None and used >= 100 - reserve[m]
                and any(not facts[x][1]["out"] for x in facts if x != m))

    def doubt(m: str) -> bool:
        """An UNVERIFIED reserve: not held, but its weekly figure is unknown or only an estimate while another member
        has weekly usage, so it cannot be shown to keep its reserve."""
        return (m in reserve and facts[m][1]["kind"] != "fresh" and not held(m)
                and any(not facts[x][1]["out"] for x in facts if x != m))
    skipped, holds, cands = [], [], []
    for entry in can:
        m = entry[0]
        (state, seen), w = facts[m]
        if state in ("over", "exhausted"):
            skipped.append(f"{m} was {seen}" if state == "over" else f"{m} {seen}")
        elif held(m):
            holds.append(f"{m} is held back by its {reserve[m]:g}% reserve (its weekly usage is at {w['used']:g}%"
                         + (", an estimate" if w["kind"] == "estimate" else "") + ")")
        else:
            cands.append(entry)
    said = []
    if skipped:
        said.append("skipped: " + "; ".join(skipped)
                    + f" (at {float(headroom['skip_at_percent']):g}% or when exhausted)")
    said += holds
    primary, hours = cfg.pools[pool][0], float(policy["reset_window_hours"])
    soon = sorted((w["reset"], i) for i, (m, _, _) in enumerate(cands)
                  if (w := facts[m][1])["reset"] is not None and w["reset"] <= now + hours * 3600)
    names = [m for m, _, _ in cands]
    u, until = facts[primary][1]["used"] if primary in facts else None, float(policy["primary_until_left_percent"])
    # (The owner's ruling, B1(a)) every member that passed the screen has an UNVERIFIED reserve, and another was
    # skipped only for a shorter window than the week: UNVERIFIED_FIRST takes the unverified one (its next report
    # makes its figure fresh, and the reserve is then enforced on real numbers); False takes the skipped one instead.
    others = [e for e in can if e[0] not in names]
    shorter = [e for e in others if e[0] in short_only and not held(e[0]) and not facts[e[0]][1]["out"]]
    owners_rule = bool(cands) and all(doubt(x) for x in names)     # only unverified reserves passed the screen
    rule_a = owners_rule and UNVERIFIED_FIRST and others and len(shorter) == len(others)
    used = set()    # (follow-up to #158) whose unverified reserve the deciding branch used: its note is said below
    if owners_rule and shorter and not UNVERIFIED_FIRST:
        pick, used = shorter[0], set(names)     # the flip: its own choice, never the general fallback below
        said.append(f"{pick[0]}, skipped only for a window shorter than the week, was taken rather than "
                    f"{', '.join(names)}, whose reserve is unverified")
        short = "balance: one skipped only for a shorter window taken"
    elif not cands:
        # tiers: keeps every reserve, then an unverified reserve, then one known broken; out of weekly usage LAST
        tier = {x: (facts[x][1]["out"], 2 if x in reserve and (facts[x][1]["used"] or 0) >= 100 - reserve[x]
                    else 1 if doubt(x) else 0) for x, _, _ in can}
        pick = min(can, key=lambda e: tier[e[0]])
        used = {x for x, _, _ in can[:can.index(pick)] if tier[x] == (False, 1)}    # passed over for its doubt
        outs, (out, t) = [x for x in tier if tier[x][0]], tier[pick[0]]
        said.append("no member passed the screen, so " + ("the first that keeps every reserve", "the first not known "
                    "to break its reserve", "the first at or past its reserve line (none with weekly usage left "
                    "keeps every reserve)")[t] + " was taken anyway: headroom never refuses work"
                    + ("" if not outs else "; every member that can be started is out of weekly usage"
                       if out else f"; out of weekly usage, so taken last: {', '.join(outs)}"))
        short = "balance: none passed, " + ("the first keeping every reserve taken", "the first with an unverified "
                                            "reserve taken", "one at its reserve line taken")[t]
    elif soon:
        pick = cands[soon[0][1]]
        said.append(f"the reset override: {pick[0]}'s weekly usage resets at {_at(soon[0][0])}, the earliest within "
                    f"{hours:g} hours")
        short = "balance: the reset override"
    elif primary in names and (u is None or 100 - u > until):
        pick = cands[names.index(primary)]
        said.append(f"the primary: {primary} has {_left(facts[primary][1])}, more than {until:g}% left"
                    if u is not None else f"the primary: {primary}'s weekly usage is not known, which counts as room")
        short = "balance: the primary"
    else:
        kinds = {"fresh": 0, "estimate": 1, "unknown": 2}

        def rank(x: str) -> int:    # an unverified reserve's figure is never compared, and comes after an unknown one
            return 3 if doubt(x) else kinds[facts[x][1]["kind"]]

        def measure(i: int) -> tuple:     # (how it is known, its weekly use when compared, the project's order)
            used = facts[names[i]][1]["used"]
            return rank(names[i]), (used if used is not None and rank(names[i]) < 2 else 0), i
        i = min(range(len(cands)), key=measure)
        pick, w, r, used = cands[i], facts[names[i]][1], rank(names[i]), set(names)
        held_off = any(doubt(x) for x in names if x != pick[0])
        said.append(f"most weekly usage left: {pick[0]} has {_left(w)}"
                    + (" (a reserve's unverified figure is not compared)" if held_off else "") if r < 2 else
                    f"no member that passed the screen has a weekly figure to compare, so {pick[0]}, the first in "
                    "order" + (" without a reserve at stake" if held_off else "") + ", was taken" if r == 2 else
                    f"{pick[0]} was taken with its reserve unverified: no member with a verified weekly figure "
                    "passed the screen" + (", and every member that did not pass it was skipped only for a window "
                                           "shorter than the week (the owner's rule)" if rule_a else ""))
        short = ("balance: most weekly usage left", "balance: no figure to compare, the first in order",
                 "balance: an unverified reserve taken")[max(r - 1, 0)]
    m, w = pick[0], facts[pick[0]][1]
    if m in reserve and w["used"] is not None and w["used"] >= 100 - reserve[m]:
        others = [x for x in facts if x != m]
        said.append(f"{m}'s {reserve[m]:g}% reserve is not kept (its weekly usage is at {w['used']:g}%): " + (
            "no other member can be started here" if not others else
            "every other member that can be started is out of weekly usage" if all(facts[x][1]["out"] for x in others)
            else "every other member was skipped or is held by its own reserve"))
        short += ", a reserve not kept"
    # (follow-up to #158) an UNVERIFIED reserve (`doubt`) is said only where it had a part in the choice: the member
    # taken, or one whose doubt the deciding branch used (`used`: the flip, the measured ranking, the fallback's tiers);
    # never for the reset override or the primary step, which do not ask it
    said += [f"{x}'s {reserve[x]:g}% reserve is unverified (its weekly usage is "
             + ("an estimate" if facts[x][1]["kind"] == "estimate" else "not known") + ")"
             for x in dict.fromkeys(names + [e[0] for e in can]) if doubt(x) and (x == m or x in used)]
    return pick, said, short


@dataclass
class Choice:
    pool: str
    agent: str
    runtime: str
    node: str | None
    why: str
    summary: str
    access: str | None = None   # the access the creating path's checks judged this member at (when it says one)

    def record(self) -> dict:
        return {"name": self.pool, "why": self.why, "summary": self.summary}


def _short(text: str) -> str:
    text = text.rstrip(".")
    return text if len(text) <= REASON_MAX else text[:REASON_MAX - 3] + "..."


def choose(board: Any, conn, pool: str, project: Any,
           eligible: Callable[[str, str], tuple[str | None, str | None]], spawn: Any) -> Choice:
    """The member of `pool` a new session in `project` is for, on this reading of the settings (`spawn`, the one the
    caller recognised the pool on, in its write). `eligible(agent, runtime)` -> (its node, None[, the access it
    judged]) when the creating path's own checks pass for that agent, else (None, why not[, None]) (rule (a)); the
    chosen member's node and access are carried to the start (`Choice.node`, `Choice.access`). Read in the caller's write transaction
    (`conn`). Conflict with the reason when the pool is broken, the project's rule leaves no member, or no member can
    be started; never because of headroom."""
    from .core import Conflict

    cfg = spawn
    broken = problem(board, pool, cfg)
    if broken:
        raise Conflict(broken)
    agents = _agents(conn)
    members, notes = ordered(cfg, pool, project)
    rule = f"the project rule for {project} ({'; '.join(notes)})" if notes else None
    if not members:
        raise Conflict(f"no member of pool {pool} may be started in {project}: {rule or 'the project rule'} in "
                       f"{RULES} leaves none")
    can, cannot = [], []
    for m in members:
        if m not in agents:
            node, why, access = None, f"{m} is not an active agent on this board", None
        else:
            got = eligible(m, agents[m])
            node, why, access = got[0], got[1], got[2] if len(got) > 2 else None
        if why is None:
            can.append((m, node, access))
        else:
            cannot.append(f"{m} cannot be started here ({_short(why)})")
    if not can:
        raise Conflict(f"no member of pool {pool} can be started in {project}: " + "; ".join(cannot))
    now, headroom = board.now(), cfg.pool_headroom
    policy = balance_of(cfg, pool)
    if policy is not None:      # the opt-in balancing policy; without one, everything below is main's
        pick, said, short = _balance(conn, cfg, pool, policy, can, agents, now, headroom)
        parts = ([f"by {rule}"] if rule else []) + cannot + said
        summary = (["by a project rule"] if rule else []) + ([f"{len(cannot)} member(s) could not be started"]
                                                             if cannot else []) + [short]
        why = f"{pick[0]} from pool {pool}: " + "; ".join(parts)
        why = why if len(why) <= WHY_MAX else why[:WHY_MAX - 3] + "..."
        return Choice(pool, pick[0], agents[pick[0]], pick[1], why, "; ".join(summary), pick[2])
    skipped, pick = [], None
    for m, node, access in can:
        state, seen = standing(_observations(conn, node, m, agents[m]), now, headroom)
        if state in ("room", "unknown"):
            pick = (m, node, access)
            break
        skipped.append(f"{m} was {seen}" if state == "over" else f"{m} {seen}")
    parts = [f"by {rule}"] if rule else []
    parts += cannot
    summary = (["by a project rule"] if rule else []) + ([f"{len(cannot)} member(s) could not be started"]
                                                         if cannot else [])
    if pick is None:
        pick = can[0]
        parts.append("every member that can be started is near its limit (" + "; ".join(skipped) + f"), so the "
                     f"first of them was taken anyway: headroom never refuses work")
        summary.append("every member near its limit, the first taken anyway")
    elif skipped:
        parts.append("overflow, because " + "; ".join(skipped)
                     + f" (skipped at {float(headroom['skip_at_percent']):g}% or when exhausted)")
        summary.append(f"overflow past {len(skipped)} member(s) near the limit")
    # Nothing to say (no rule changed the order, no member was passed over): the pool's own first member.
    why = f"{pick[0]} from pool {pool}: " + ("; ".join(parts) if parts else "first choice")
    if len(why) > WHY_MAX:
        why = why[:WHY_MAX - 3] + "..."
    return Choice(pool, pick[0], agents[pick[0]], pick[1], why, "; ".join(summary) or "first choice", pick[2])


# ---------------------------------------------------------------- what nodes report


_said: set[str] = set()


def _once(what: str) -> None:
    if what not in _said:
        _said.add(what)
        log.warning(what)


def clean_report(usage: Any, runners: list[str]) -> dict[str, list[dict]]:
    """A hello's `usage` as the hub takes it: runner key (one the node offers) -> its observations, each cleaned
    (`clean_usage` with its age: rule (b)). It never raises and never refuses the hello: what is not usable (an
    unknown runner, a value of the wrong kind, a number out of range, too many) is dropped, and said once in the log.
    The limits are a hello's own (nodes.MAX_ITEMS runners) and USAGE_WINDOWS_MAX observations per runner."""
    from .nodes import MAX_ITEMS

    out: dict[str, list[dict]] = {}
    dropped = False
    try:
        items = list(usage.items()) if isinstance(usage, dict) else []
        dropped = usage is not None and not isinstance(usage, dict)
        for key, observations in items[:MAX_ITEMS]:
            if not isinstance(key, str) or key not in runners or not isinstance(observations, list):
                dropped = True
                continue
            kept = [c for c in (clean_usage(o, age=True) for o in observations[:USAGE_WINDOWS_MAX]) if c is not None]
            dropped = dropped or len(kept) != len(observations)
            if kept:
                out[key] = kept
        dropped = dropped or len(items) > MAX_ITEMS
    except Exception:
        out, dropped = {}, True
    if dropped:
        _once("a node's usage report held values the hub cannot use; they were dropped (usage is advisory)")
    return out


def store_usage(c, node: str, usage: dict[str, list[dict]], runners: list[str], now: float,
                headroom: dict | None = None) -> None:
    """Inside EVERY hello's transaction while pools are configured (the caller asks; `usage` may be empty), by the usage
    record's rules (DESIGN_NOTES table): each window's newest reading per runner, keyed by the window's identity, in
    the hub's time (`observed_at`: now less the age the node gave, so the node's clock never matters); an older one
    than the hub has is ignored. Pruned each time: runners the node no longer offers, readings that have expired by
    their own rule (`expires`, on `headroom`: the hub's pool_headroom), and beyond USAGE_WINDOWS_MAX windows per
    runner, the newest kept. Nothing is written when there is nothing, and was nothing, to keep."""
    from .nodes import _get, _put

    stored = _get(c, USAGE_PREFIX + node)
    if not usage and not stored:
        return
    record = dict(stored) if isinstance(stored, dict) else {}
    side = record.pop(WEEKLY_FIELD, None)       # the policy's own field: never merged, capped or pruned with main's
    legacy = {k: number(w[WEEKLY].get("observed_at")) for k, w in record.items()   # main's weekly time, pre-merge
              if isinstance(w, dict) and isinstance(w.get(WEEKLY), dict)}
    for key, observations in usage.items():
        windows = dict(record.get(key)) if isinstance(record.get(key), dict) else {}
        for obs in observations:
            seen = now - obs["age"]
            old = windows.get(obs["window"])
            if isinstance(old, dict) and (number(old.get("observed_at")) or 0) > seen:
                continue
            windows[obs["window"]] = {k: obs[k] for k in ("window", "label", "percent", "resets_at", "exhausted")} | {
                "observed_at": seen}
        record[key] = windows

    rules = headroom if headroom is not None else HEADROOM_DEFAULTS

    def keep(o: Any) -> bool:
        """Until the reading has expired by its own rule (`expires`: stale, its reset passed, exhausted-until or the
        cool-down over), so a configured multi-day cool-down outlives any fixed age."""
        seen = number(o.get("observed_at")) if isinstance(o, dict) else None
        clean = clean_usage(o) if seen is not None else None
        return clean is not None and now < expires(clean | {"observed_at": seen}, rules)[0]
    pruned = {}
    for key, windows in record.items():
        if key not in runners or not isinstance(windows, dict):
            continue
        live = sorted(((s, o) for s, o in windows.items() if keep(o)), key=lambda x: -number(x[1]["observed_at"]))
        if live:
            pruned[key] = dict(live[:USAGE_WINDOWS_MAX])
    if rules.get("balance"):        # (opt-in) only while a policy is configured: else the record is main's, byte for byte
        weekly_side = _weekly_field(side, usage, runners, now, legacy)
        if weekly_side:
            pruned[WEEKLY_FIELD] = weekly_side
    _put(c, USAGE_PREFIX + node, pruned, node, now)


def _weekly_field(side: Any, usage: dict[str, list[dict]], runners: list[str], now: float,
                  legacy: dict | None = None) -> dict:
    """The balancing policy's OWN weekly observation per runner (DESIGN_NOTES "Account pools: the balancing policy"),
    kept beside main's windows and never merged, capped, ordered or pruned with them: the WHOLE newest `seven_day`
    observation (percent, None for the explicit clear; reset; exhausted; `observed_at`). Its rules, all here. ONE
    ordering rule, whatever the source: a report is taken only if it is not older than the newest weekly observation
    the hub already holds for the runner in EITHER place, this field's entry or main's windows as they stood before
    this hello's merge (`legacy`: runner key -> that time); an equal time is taken (main's tie rule); nothing is copied
    from main's windows. It is kept until RESET_HORIZON after it was seen (no older reading's reset is believed for
    longer, so none can come back) and while the node offers its runner. What it counts as (fresh within
    stale_minutes, then an estimate until its own reset, then unknown) is `weekly`'s, on `expires`'s rules."""
    old, out = side if isinstance(side, dict) else {}, {}
    for key in runners:
        cur = old.get(key) if isinstance(old.get(key), dict) else None
        if cur is None or clean_usage(cur) is None or number(cur.get("observed_at")) is None:
            cur = None
        floor = max((t for t in (cur and float(cur["observed_at"]), (legacy or {}).get(key)) if t is not None),
                    default=None)
        for obs in usage.get(key, ()):
            seen = now - obs["age"]
            if obs["window"] == WEEKLY and (floor is None or not floor > seen):
                cur = {k: obs[k] for k in ("window", "label", "percent", "resets_at", "exhausted")} | {"observed_at": seen}
                floor = seen
        if cur is not None and now < float(cur["observed_at"]) + RESET_HORIZON:
            out[key] = cur
    return out


def usage_view(conn, node: str) -> dict:
    from .nodes import _get
    record = _get(conn, USAGE_PREFIX + node)
    return record if isinstance(record, dict) else {}


class _Moment:
    """The board read at ONE moment: `now()` is fixed; everything else is the board's own."""

    def __init__(self, board: Any, at: float):
        self._board, self._at = board, at

    def now(self) -> float:
        return self._at

    def __getattr__(self, name: str) -> Any:
        return getattr(self._board, name)


def show(board: Any, name: str | None = None, project: Any = None, allowed: dict | None = None,
         spawn: Any = None, at: float | None = None) -> list[dict]:
    """`board pool show`: READ-ONLY. Per pool, its policy and per member and node the hub's record (weekly and
    five-hour readings, resets, age, fresh or estimate). With `project`, a ROOT start's preview: each member's own
    checks (`hosted._root_problem`, what `start` runs) and `choose` on them, on the hub's records now; nothing is
    written. A child's placement and an agent's spawn (their own checks, the grant) can choose differently. The rows
    and the preview are ONE reading: one read transaction (a hello committed meanwhile is not seen by either) at one
    moment (`_Moment`), so the preview never contradicts the rows above it."""
    cfg = spawn if spawn is not None else _spawn(board)
    conn = board.conn
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")       # deferred: the snapshot is taken at the first read and held to the end
    try:
        return _show(_Moment(board, board.now() if at is None else at), cfg, name, project, allowed)
    finally:
        if own and conn.in_transaction:
            conn.execute("ROLLBACK")        # nothing was written: the read snapshot ends


def _show(board: Any, cfg: Any, name: str | None, project: Any, allowed: dict | None) -> list[dict]:
    from . import hosted
    from .core import Conflict, NotFound

    conn, now = board.conn, board.now()
    if name is not None and name not in cfg.pools:
        raise NotFound(f"no pool named {name!r} in {POOLS}")
    project = hosted._project(project) if project is not None else None
    agents = _agents(conn)
    with_usage = [k[len(USAGE_PREFIX):] for (k,) in conn.execute(
        "SELECT key FROM board_state WHERE key LIKE ? ORDER BY key", (USAGE_PREFIX + "%",))]
    out = []
    for pool in ([name] if name is not None else list(cfg.pools)):
        policy = balance_of(cfg, pool)
        rows = []
        for m in cfg.pools[pool]:
            node = why = None
            if project is not None and m in agents:
                node, why = hosted._root_problem(board, project, m, agents[m], allowed)
            # A preview: the node the root start's own checks place it on. Usage only: every node with a record.
            for n in (([node] if node else []) if project is not None else with_usage):
                got = (_policy_observations if policy is not None else _observations)(conn, n, m, agents.get(m))
                if not got and project is None:
                    continue
                w = weekly(got, now, cfg.pool_headroom)
                five = next((o for o in got if o.get("window") == "five_hour"), None)
                rows.append({"agent": m, "node": n, "weekly": w, "standing": standing(got, now, cfg.pool_headroom),
                             "five_hour": five and {"percent": five.get("percent"), "resets_at": _reset(five),
                                                    "seen": five["observed_at"],
                                                    "fresh": now < expires(five, cfg.pool_headroom)[0]}})
            if project is not None and node is None:
                rows.append({"agent": m, "node": None, "cannot": why or f"{m} is not an active agent on this board"})
            elif project is None and not any(r["agent"] == m for r in rows):
                # an idle account no node has reported on: said, unknown, never left out
                rows.append({"agent": m, "node": None, "weekly": weekly([], now, cfg.pool_headroom),
                             "standing": standing([], now, cfg.pool_headroom), "five_hour": None})
        notes = [f"{x} in its reserve is not a member of pool {pool}" for x in (policy or {}).get("reserve", {})
                 if x not in cfg.pools[pool]]
        item = {"pool": pool, "members": list(cfg.pools[pool]), "policy": policy, "rows": rows, "notes": notes}
        if project is not None:
            try:
                c = choose(board, conn, pool, project, lambda a, rt: hosted._root_problem(board, project, a, rt,
                                                                                          allowed), cfg)
                item["preview"] = {"agent": c.agent, "node": c.node, "why": c.why, "summary": c.summary}
            except Conflict as e:
                item["preview"] = {"agent": None, "why": e.message}
        out.append(item)
    for pool in (cfg.pool_headroom.get("balance") or {}) if name is None else ():
        if pool not in cfg.pools:
            out.append({"pool": pool, "members": [], "policy": None, "rows": [], "notes": [
                f"{BALANCE} has a policy for {pool}, which is not a pool in {POOLS}: it does nothing"]})
    return out
