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
    ('PB1', "Pool balance an unverified reserve's figure is never compared",     # (re-anchored: 87c898d B1(c))
     'return 3 if doubt(x) else kinds[facts[x][1]["kind"]]', 'return kinds[facts[x][1]["kind"]]'),
    ('PB1', 'Pool balance an unverified reserve ranks below a plain unknown member',     # (review of 87c898d B1(c))
     'return 3 if doubt(x) else kinds[', 'return 2 if doubt(x) else kinds['),
    ('PB1', 'Pool balance an idle unverified member is taken over one skipped for a shorter window',     # (B1(a))
     'UNVERIFIED_FIRST = True', 'UNVERIFIED_FIRST = False'),
    ('PB1', 'Pool balance a shorter-window skip needs affirmative evidence',     # (re-anchored: ff05e92 3)
     'if blocking and all(_known_shorter(o) for o in blocking):',
     'if blocking and all(o.get("window") != WEEKLY for o in blocking):'),
    # (2319298 ruling) retired with its code: "a window's identity decides before its label" (the suffix and label
    # handling is gone); replaced by the exact allowlist:
    ('PB1', 'Pool balance only an identity on the exact allowlist is known shorter',
     '    return obs.get("window") in SHORTER_WINDOWS',
     '    return obs.get("window") in SHORTER_WINDOWS or obs.get("label") in SHORTER_WINDOWS'),
    ('PB1', "Pool balance the owner's rule says it checked the members that did not pass",     # (Sol ff05e92 2)
     '", and every member that did not pass it was skipped only for a window "',
     '", and every other member that can be started was skipped only for a window "'),
    ('PB1', "Pool balance the owner's rule needs every other member skipped for a shorter window",     # (579469b 1)
     'rule_a = owners_rule and UNVERIFIED_FIRST and others and len(shorter) == len(others)',
     'rule_a = owners_rule and UNVERIFIED_FIRST'),
    ('PB1', 'Pool balance the flip takes only a member skipped for a shorter window',     # (Sol 6d21164 3; re-anchored: #158)
     '        pick, used = shorter[0], set(names)     # the flip',
     '        pick, used = can[0], set(names)     # the flip'),
    ('PB1', 'Pool balance an unknown primary is never said to have more than its threshold left',     # (6d21164 4)
     'weekly usage is not known, which counts as room")',
     'weekly usage is not known, which counts as room, more than {until:g}% left")'),
    ('PB1', 'Pool balance the last fallback tier never says it took the first that can be started',     # (6d21164 4)
     '"the first at or past its reserve line (none with weekly usage left "\n                    "keeps every reserve)"',
     '"the first that can be started"'),
    ('PB1', 'Pool balance an unverified reserve taken is said as such, never as no figure known',     # (B1(b))
     '"order" + (" without a reserve at stake" if held_off else "") + ", was taken" if r == 2 else',
     '"order" + (" without a reserve at stake" if held_off else "") + ", was taken" if r >= 2 else'),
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
    ('PB1', 'Pool balance the fallback takes the first member that keeps every reserve',     # (re-anchored: 87c898d)
     'pick = min(can, key=lambda e: tier[e[0]])', 'pick = can[0]'),
    ('PB1', 'Pool balance the fallback never counts an unverified reserve as kept',     # (re-anchored: 87c898d)
     'else 1 if doubt(x) else 0) for x, _, _ in can}', 'else 0) for x, _, _ in can}'),
    ('PB1', 'Pool balance the fallback takes a member out of weekly usage last',     # (review of 87c898d S2)
     'tier = {x: (facts[x][1]["out"], 2 if', 'tier = {x: (False, 2 if'),
    ('PB1', 'Pool balance the fallback never says a member at its line keeps every reserve',     # (87c898d audit)
     '2 if x in reserve and (facts[x][1]["used"] or 0) >= 100 - reserve[x]\n', '2 if held(x)\n'),
    ('PB1', 'Pool balance a reserve is unverified only while another member has weekly usage',     # (Sol 961ba4c 2)
     'and not held(m)\n                and any(not facts[x][1]["out"] for x in facts if x != m))', 'and not held(m))'),
    ('PB1', 'Pool balance a broken reserve is said',
     '    if m in reserve and w["used"] is not None and w["used"] >= 100 - reserve[m]:', '    if False:'),
    ('PB1', 'Pool balance an unverified reserve is said',     # (re-anchored: Sol 961ba4c 2; follow-up to #158)
     'if doubt(x) and (x == m or x in used)]',
     'if doubt(x) and facts[x][1]["kind"] == "unknown" and (x == m or x in used)]'),
    ('PB1', "Pool balance the fallback's own pick is said unverified",     # (Sol 961ba4c 2; re-anchored: #158)
     '(x == m or x in used)]', 'x in used]'),
    # (follow-up to #158) the unverified note only where that reserve had a part in the choice
    ('PB1', 'Pool balance no unverified note for a member the choice did not use',
     'if doubt(x) and (x == m or x in used)]', 'if doubt(x)]'),
    ('PB1', 'Pool balance no unverified note while no other member has weekly usage',
     'if doubt(x) and (x == m or x in used)]',
     'if x in reserve and facts[x][1]["kind"] != "fresh" and not held(x) and (x == m or x in used)]'),
    ('PB1', 'Pool balance the fallback says a reserve it passed over for its doubt',
     'if tier[x] == (False, 1)}', 'if False}'),
    ('PB1', 'Pool balance the flip says the unverified reserves it passed over',
     'pick, used = shorter[0], set(names)', 'pick, used = shorter[0], set()'),
    ('PB1', 'Pool balance the measured ranking says the reserves it did not compare',
     'rank(names[i]), set(names)', 'rank(names[i]), {names[i]}'),
    # the weekly figure and what the hub keeps of it
    ('PB1', 'Pool balance the weekly figure is the all-models window',
     'obs = next((o for o in observations if o.get("window") == WEEKLY), None)',
     'obs = next((o for o in observations if str(o.get("window")).startswith(WEEKLY)), None)'),
    ('PB1', 'Pool balance a stale weekly reading is an estimate, not fresh',
     'fresh = now < (min(stale, reset) if reset is not None else stale)', 'fresh = True'),
    ('PB1', 'Pool balance a member at 100% weekly has none left',
     '"out": marked or (used is not None and used >= 100)}', '"out": marked}'),
    ('PB1', 'Pool balance an estimate counts only until its reset',     # (moved to `weekly`: Sol 97809cf 1)
     'reset = reset if reset is not None and reset > now else None', 'reset = reset'),
    # (6d21164 ruling) the policy's weekly observation lives in its OWN field beside main's windows. Retired with
    # the code they named: "the estimate is kept only under a policy", "a weekly reading's time is kept to turn away
    # an older report", "... kept no longer than an older reading could count", "the record keeps the weekly
    # estimate", "the weekly reading's time is kept beside main's order and selection", "a weekly reading the cap
    # cut while it counted is kept as its time only" (b8496ae's cap row went in 87c898d).
    ('PB1', 'Pool balance the weekly field is written only under a policy',
     '    if rules.get("balance"):        # (opt-in) only while a policy', '    if True:        # (opt-in) only while a policy'),
    ('PB1', 'Pool balance the weekly field keeps the newest observation time',     # (re-anchored: ff05e92 1)
     '(floor is None or not floor > seen)', '(floor is None or True)'),
    ('PB1', "Pool balance the weekly field's floor includes main's weekly time",     # (Sol ff05e92 1)
     '(cur and float(cur["observed_at"]), (legacy or {}).get(key))', '(cur and float(cur["observed_at"]), None)'),
    ('PB1', "Pool balance main's weekly time is read before this hello's merge",     # (Sol ff05e92 1)
     '        weekly_side = _weekly_field(side, usage, runners, now, legacy)',
     '        weekly_side = _weekly_field(side, usage, runners, now, {k: number(w[WEEKLY].get("observed_at")) '
     'for k, w in pruned.items() if isinstance(w, dict) and isinstance(w.get(WEEKLY), dict)})'),
    ('PB1', 'Pool balance the weekly field is kept until its horizon',
     'if cur is not None and now < float(cur["observed_at"]) + RESET_HORIZON:',
     'if cur is not None and now < float(cur["observed_at"]) + 2 * RESET_HORIZON:'),
    ('PB1', 'Pool balance the weekly field goes with its runner',
     '    for key in runners:\n        cur = old.get(key)', '    for key in set(runners) | set(old):\n        cur = old.get(key)'),
    ('PB1', 'Pool balance the weekly field holds only the all-models week',
     'if obs["window"] == WEEKLY and (floor is None', 'if obs["window"].startswith(WEEKLY) and (floor is None'),
    ('PB1', 'Pool balance the policy reads the weekly figure only from its field',     # (re-anchored: 579469b 2)
     'got = [o for o in every if o.get("window") != WEEKLY]', 'got = list(every)'),
    ('PB1', "Pool balance with no field entry the policy reads main's weekly window",     # (Sol 579469b 2)
     '            return got + [o for o in every if o.get("window") == WEEKLY]\n', '            return got\n'),
    ('PB1', "Pool balance an entry in the field wins over main's weekly window",     # (Sol 579469b 2)
     '        if not isinstance(side, dict) or key not in side:\n',
     '        if not isinstance(side, dict) or key not in side or any(o.get("window") == WEEKLY for o in every):\n'),
    ('PB1', 'Pool balance the policy reads the weekly field',     # (re-anchored: 579469b 2)
     '        obs = side[key]\n', '        obs = {}\n'),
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
    ('PBC1', "Pool show the preview uses the hub's nodes",     # (re-anchored: 87c898d nit)
     'config.nodes if project else None, config.sessions.spawn', 'None, config.sessions.spawn'),
    ('PBC1', 'Pool show reads one validated settings with or without a project',     # (87c898d nit)
     '        config = dispatch.DispatchConfig.from_dict(board.s.dispatch, settings=board.s)\n',
     '        config = type("C", (), {"nodes": None, "sessions": type("S", (), {"spawn": None})})()\n'),
    ('PBC1', 'Pool show never prints a negative age',     # (87c898d nit)
     'seen {max(0, int(now - w[\'seen\'])) // 60} min ago', 'seen {int(now - w[\'seen\']) // 60} min ago'),
    ('PB1', 'Pool show lists an idle member as unknown',     # (Sol 961ba4c 5)
     '            elif project is None and not any(r["agent"] == m for r in rows):',
     '            elif False:'),
    ('PB1', 'Pool show reads its rows and preview in one transaction',     # (Sol 97809cf 2)
     '    own = not conn.in_transaction', '    own = False'),
    ('PB1', 'Pool show reads its rows and preview at one moment',     # (Sol 97809cf 2)
     'return _show(_Moment(board, board.now() if at is None else at), cfg, name, project, allowed)',
     'return _show(board, cfg, name, project, allowed)'),
    ('PBC1', 'Pool show never builds a Board',     # (Sol 961ba4c 1)
     '        return _pool_cmd(a, out, settings)', '        return (Board(settings), _pool_cmd(a, out, settings))[1]'),
    ('PBC1', "Pool show is the human's",     # (Sol 961ba4c 1)
     '    if row is None or not row["is_human"]:', '    if row is None:'),
]
