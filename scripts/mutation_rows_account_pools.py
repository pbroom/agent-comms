"""Account pools: the balancing policy's mutation rows (DESIGN_NOTES "Account pools: the balancing policy"), in
steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per decision. The
script loads them in its main(). Every row runs only its own pins (`ONLY`)."""

_PINS = ["tests/test_account_pools_balance.py", "tests/test_account_pools.py"]

FILES = {"PB1": "agent_comms/account_pools.py", "PBC1": "agent_comms/cli.py"}
ONLY = {"PB1": _PINS, "PBC1": _PINS}

ROWS = [
    # the ranking: (a) the reset override, (b) the primary, (c) the most left
    ('PB1', 'Pool balance a reset exactly at the window end is inside it',
     'w["reset"] <= now + hours * 3600)', 'w["reset"] < now + hours * 3600)'),
    ('PB1', 'Pool balance the reset override ranks first',
     '    elif soon:\n        pick = cands[soon[0][1]]', '    elif False:\n        pick = cands[soon[0][1]]'),
    ('PB1', 'Pool balance the earlier of two resets wins',
     'pick = cands[soon[0][1]]', 'pick = cands[soon[-1][1]]'),
    ('PB1', 'Pool balance the primary needs more than the threshold left',
     '(u is None or 100 - u > until)', '(u is None or 100 - u >= until)'),
    ('PB1', 'Pool balance an unknown primary counts as room',
     '(u is None or 100 - u > until)', '(u is not None and 100 - u > until)'),
    ('PB1', "Pool balance the primary is the pool's own first member",
     'primary, hours = cfg.pools[pool][0],', 'primary, hours = can[0][0],'),
    ('PB1', 'Pool balance a fresh reading outranks an estimate',
     'kinds = {"fresh": 0, "estimate": 1, "unknown": 2}', 'kinds = {"fresh": 0, "estimate": 0, "unknown": 2}'),
    ('PB1', 'Pool balance a missing percentage cannot win a measured comparison',
     'kinds = {"fresh": 0, "estimate": 1, "unknown": 2}', 'kinds = {"fresh": 0, "estimate": 1, "unknown": 0}'),
    ('PB1', 'Pool balance the most weekly usage left wins',
     'w["used"] if w["used"] is not None else 0, i))', '-w["used"] if w["used"] is not None else 0, i))'),
    ('PB1', "Pool balance ties go by the project's order",
     'w["used"] if w["used"] is not None else 0, i))', 'w["used"] if w["used"] is not None else 0, -i))'),
    # the screen and the reserve
    ('PB1', 'Pool balance the screen skips a fresh window at the threshold',
     '        if state in ("over", "exhausted"):\n            skipped.append',
     '        if state == "exhausted":\n            skipped.append'),
    ('PB1', 'Pool balance the reserve holds at its line',
     'and used is not None and used >= 100 - reserve[m]', 'and used is not None and used > 100 - reserve[m]'),
    ('PB1', 'Pool balance a reserve holds only while another member has weekly usage',
     '\n                and any(not facts[x][1]["out"] for x in facts if x != m))', ')'),
    ('PB1', 'Pool balance the reserve screens before every ranking step',
     '        elif held(m):\n', '        elif False:\n'),
    ('PB1', 'Pool balance the fallback takes the first member that keeps every reserve',
     'pick = keeps[0] if keeps else can[0]', 'pick = can[0]'),
    ('PB1', 'Pool balance a broken reserve is said',
     '    if m in reserve and w["used"] is not None and w["used"] >= 100 - reserve[m]:', '    if False:'),
    ('PB1', 'Pool balance an unverified reserve is said',
     'for x in names if x in reserve and facts[x][1]["kind"] != "fresh"]',
     'for x in names if x in reserve and facts[x][1]["kind"] == "unknown"]'),
    # the weekly figure and what the hub keeps of it
    ('PB1', 'Pool balance the weekly figure is the all-models window',
     'obs = next((o for o in observations if o.get("window") == WEEKLY), None)',
     'obs = next((o for o in observations if str(o.get("window")).startswith(WEEKLY)), None)'),
    ('PB1', 'Pool balance a stale weekly reading is an estimate, not fresh',
     'fresh = now < (min(stale, reset) if reset is not None else stale)', 'fresh = True'),
    ('PB1', 'Pool balance a member at 100% weekly has none left',
     '"out": marked or (used is not None and used >= 100)}', '"out": marked}'),
    ('PB1', 'Pool balance the estimate is kept only under a policy',
     'return (bool(headroom.get("balance")) and obs.get("window") == WEEKLY', 'return (obs.get("window") == WEEKLY'),
    ('PB1', 'Pool balance an estimate is kept only until its reset',
     'and reset is not None and now < reset)', 'and reset is not None)'),
    ('PB1', 'Pool balance the explicit clear is never an estimate',
     'and obs.get("percent") is not None and reset is not None', 'and reset is not None'),
    ('PB1', 'Pool balance the record keeps the weekly estimate',
     'or _estimate(clean | {"observed_at": seen}, rules, now))', 'or False)'),
    # opt-in, and what is said of a balanced pool
    ('PB1', "Pool balance a policy is only its own pool's",
     'return b.get(pool) if isinstance(b, dict) else None',
     'return next(iter(b.values()), None) if isinstance(b, dict) else None'),
    ('PB1', 'Pool balance an empty table is no policy',
     '            if balance:         # an empty table', '            if True:         # an empty table'),
    ('PB1', 'Pool balance capabilities describe a balanced pool',
     'describe(pool, members, True) if balanced else describe(pool, members)', 'describe(pool, members)'),
    # board pool show
    ('PB1', "Pool show the preview runs the root start's own checks",
     'lambda a, rt: hosted._root_problem(board, project, a, rt,\n',
     'lambda a, rt: (next(iter(allowed or {}), None), None) or hosted._root_problem(board, project, a, rt,\n'),
    ('PBC1', "Pool show the preview uses the hub's nodes",
     'settings=board.s).nodes if project else None', 'settings=board.s).nodes if False else None'),
]
