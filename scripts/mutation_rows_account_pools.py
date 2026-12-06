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
    ('PB1', 'Pool balance the most weekly usage left wins',    # (re-anchored: Sol 961ba4c 3)
     '(used if used is not None and rank(names[i]) < 2 else 0), i',
     '(-used if used is not None and rank(names[i]) < 2 else 0), i'),
    ('PB1', "Pool balance ties go by the project's order",     # (re-anchored: Sol 961ba4c 3)
     '(used if used is not None and rank(names[i]) < 2 else 0), i',
     '(used if used is not None and rank(names[i]) < 2 else 0), -i'),
    ('PB1', "Pool balance an unverified reserve's figure is never compared",     # (Sol 961ba4c 3)
     'return 2 if doubt(x) else kinds[facts[x][1]["kind"]]', 'return kinds[facts[x][1]["kind"]]'),
    # the screen and the reserve
    ('PB1', 'Pool balance the screen skips a fresh window at the threshold',
     '        if state in ("over", "exhausted"):\n            skipped.append',
     '        if state == "exhausted":\n            skipped.append'),
    ('PB1', 'Pool balance the reserve holds at its line',
     'and used is not None and used >= 100 - reserve[m]', 'and used is not None and used > 100 - reserve[m]'),
    ('PB1', 'Pool balance a reserve holds only while another member has weekly usage',     # (re-anchored: 961ba4c)
     'used >= 100 - reserve[m]\n                and any(not facts[x][1]["out"] for x in facts if x != m))',
     'used >= 100 - reserve[m])'),
    ('PB1', 'Pool balance the reserve screens before every ranking step',
     '        elif held(m):\n', '        elif False:\n'),
    ('PB1', 'Pool balance the fallback takes the first member that keeps every reserve',     # (re-anchored: 961ba4c)
     'pick = keeps[0] if keeps else maybe[0] if maybe else can[0]', 'pick = can[0]'),
    ('PB1', 'Pool balance the fallback never counts an unverified reserve as kept',     # (Sol 961ba4c 2)
     'keeps = [e for e in can if not held(e[0]) and not doubt(e[0])]', 'keeps = [e for e in can if not held(e[0])]'),
    ('PB1', 'Pool balance a reserve is unverified only while another member has weekly usage',     # (Sol 961ba4c 2)
     'and not held(m)\n                and any(not facts[x][1]["out"] for x in facts if x != m))', 'and not held(m))'),
    ('PB1', 'Pool balance a broken reserve is said',
     '    if m in reserve and w["used"] is not None and w["used"] >= 100 - reserve[m]:', '    if False:'),
    ('PB1', 'Pool balance an unverified reserve is said',     # (re-anchored: Sol 961ba4c 2)
     'if x in reserve and facts[x][1]["kind"] != "fresh" and not held(x)]',
     'if x in reserve and facts[x][1]["kind"] == "unknown" and not held(x)]'),
    ('PB1', "Pool balance the fallback's own pick is said unverified",     # (Sol 961ba4c 2)
     'for x in dict.fromkeys(names + [m]) if', 'for x in dict.fromkeys(names) if'),
    # the weekly figure and what the hub keeps of it
    ('PB1', 'Pool balance the weekly figure is the all-models window',
     'obs = next((o for o in observations if o.get("window") == WEEKLY), None)',
     'obs = next((o for o in observations if str(o.get("window")).startswith(WEEKLY)), None)'),
    ('PB1', 'Pool balance a stale weekly reading is an estimate, not fresh',
     'fresh = now < (min(stale, reset) if reset is not None else stale)', 'fresh = True'),
    ('PB1', 'Pool balance a member at 100% weekly has none left',
     '"out": marked or (used is not None and used >= 100)}', '"out": marked}'),
    ('PB1', 'Pool balance the estimate is kept only under a policy',     # (re-anchored: Sol 97809cf 1)
     'return (bool(headroom.get("balance")) and obs.get("window") == WEEKLY\n', 'return (obs.get("window") == WEEKLY\n'),
    ('PB1', 'Pool balance an estimate counts only until its reset',     # (moved to `weekly`: Sol 97809cf 1)
     'reset = reset if reset is not None and reset > now else None', 'reset = reset'),
    # (Sol 961ba4c 4) the clear is kept as a marker, replacing the row "the explicit clear is never an estimate"
    # (Sol 97809cf 1) generalized: every weekly reading's time is kept, not only the clear's (re-anchored, renamed)
    ('PB1', "Pool balance a weekly reading's time is kept to turn away an older report",
     '            and now < float(obs["observed_at"]) + RESET_HORIZON)', '            and False)'),
    ('PB1', "Pool balance a weekly reading's time is kept no longer than an older reading could count",
     'float(obs["observed_at"]) + RESET_HORIZON)', 'float(obs["observed_at"]) + 2 * RESET_HORIZON)'),
    ('PB1', 'Pool balance the record keeps the weekly estimate',
     'or _kept_weekly(clean | {"observed_at": seen}, rules, now))', 'or False)'),     # (re-anchored: 97809cf 1)
    ('PB1', "Pool balance newer windows never push the weekly reading's time out of the cap",     # (Sol b8496ae 1)
     '        if rules.get("balance"):    # (opt-in) newer windows never push', '        if False:    # (opt-in) newer windows never push'),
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
    ('PB1', 'Pool show lists an idle member as unknown',     # (Sol 961ba4c 5)
     '            elif project is None and not any(r["agent"] == m for r in rows):',
     '            elif False:'),
    ('PB1', 'Pool show reads its rows and preview in one transaction',     # (Sol 97809cf 2)
     '    own = not conn.in_transaction', '    own = False'),
    ('PB1', 'Pool show reads its rows and preview at one moment',     # (Sol 97809cf 2)
     'return _show(_Moment(board, board.now()), cfg, name, project, allowed)',
     'return _show(board, cfg, name, project, allowed)'),
    ('PBC1', 'Pool show never builds a Board',     # (Sol 961ba4c 1)
     '        return _pool_cmd(a, out, settings)', '        return (Board(settings), _pool_cmd(a, out, settings))[1]'),
    ('PBC1', "Pool show is the human's",     # (Sol 961ba4c 1)
     '    if row is None or not row["is_human"]:', '    if row is None:'),
]
