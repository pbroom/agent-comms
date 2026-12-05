"""Ownership C3-2c-c part 1's mutation rows (DESIGN_NOTES "Ownership C3-2c-c part 1"), in steering-mutation-check.py's
style: (file key, name, the exact text, what replaces it), one row per decision. The script loads them in its main().
Every row runs only its own pins (`ONLY`)."""

_RELEASE = ["tests/test_c3_2c_c_release.py", "tests/test_c3_2c_c_e2e.py"]
_DRAIN = ["tests/test_c3_2c_c_drain.py"]

FILES = {"HN11": "agent_comms/nodes.py", "RA11": "agent_comms/run_attempts.py", "CL11": "agent_comms/cli.py",
         "DR11": "agent_comms/drain.py", "DS11": "agent_comms/dispatch.py"}
ONLY = {"HN11": _RELEASE, "RA11": _RELEASE, "CL11": _RELEASE + _DRAIN, "DR11": _DRAIN, "DS11": _DRAIN}

# (C3-2c-c part 2) Part 0's hub steer refusal
FILES |= {"HS12": "agent_comms/hosted_steer.py"}
ONLY |= {"HS12": ["tests/test_c3_2c_c_2_part0.py"]}

ROWS = [
    # Part 1: a person's release of a supervised attempt whose node is gone
    ('HN11', 'C3-2c-c only the human may view an attempt for release',
     '    board._require_human(p, "release a supervised run\'s attempt")\n    r = run(board, run_id)',
     '    pass\n    r = run(board, run_id)'),
    ('HN11', 'C3-2c-c only the human may release an attempt',
     '    board._require_human(p, "release a supervised run\'s attempt")\n    if old_node_fenced',
     '    pass\n    if old_node_fenced'),
    ('HN11', 'C3-2c-c a release needs both statements',
     '    if old_node_fenced is not True or workload_safe is not True:', '    if False:'),     # (re-anchored: Sol 3)
    ('HN11', 'C3-2c-c a release needs a reason text',
     '    if not _text(reason, run_attempts.REASON_LIMIT) or not reason.strip():', '    if not reason:'),  # (re-anchored)
    ('HN11', 'Review 46d9e19 3a a reason of only whitespace is refused',
     '_text(reason, run_attempts.REASON_LIMIT) or not reason.strip():', '_text(reason, run_attempts.REASON_LIMIT):'),
    ('HN11', 'C3-2c-c a stale confirmation is refused',
     '        if seen != _seen_code(run_id, r, info, d):', '        if False:'),     # (re-anchored: Sol 630d2fc 4)
    ('HN11', "C3-2c-c the confirmation's facts include the node's hello",     # (re-anchored: Sol 630d2fc 4)
     'r.get("node_reported_at"), info.get("last_seen") if isinstance(info, dict) else None,',
     'r.get("node_reported_at"), None,'),
    ('HN11', 'C3-2c-c the confirmation is checked inside the write transaction',
     '    with db.write_tx(board.conn) as c:\n        r = _get(c, RUN_PREFIX + run_id)\n        if not isinstance(r, dict):\n'
     '            raise NotFound(f"run {run_id} is not on the hub")\n        info = _get(c, NODE_PREFIX + str(r.get("node")))',
     '    early = run(board, run_id)\n    early_info = _get(board.conn, NODE_PREFIX + str((early or {}).get("node")))\n'
     '    with db.write_tx(board.conn) as c:\n        r = early\n        if not isinstance(r, dict):\n'
     '            raise NotFound(f"run {run_id} is not on the hub")\n        info = early_info'),
    ('HN11', 'C3-2c-c recent contact is refused unless the person says so',
     '        if contact is not None and now - contact <= NODE_LOST_SECONDS and despite_recent_contact is not True:',
     '        if False:'),
    ('HN11', 'C3-2c-c the audit is merged into the active dispatch record',
     '        _stop_fields(c, (Dispatcher.RUN_PREFIX + run_id, {"released_by_person": new["person_release"]}), attempt, now)',
     '        pass'),
    ('HN11', "C3-2c-c after a person's release the run is no longer listed for its node",
     'if isinstance(r, dict) and r.get("node") == p.name and r.get("state") != "ended":\n            item = ',
     'if isinstance(r, dict) and r.get("node") == p.name and (r.get("state") != "ended" or run_attempts.by_person(r)):\n'
     '            item = '),
    ('RA11', "C3-2c-c a duplicate of a person's release is answered with the committed record",
     '        return r, (None if by_person(r) else BY_NODE)', '        return r, BY_NODE'),
    ('RA11', 'C3-2c-c an attempt its node released is refused',
     '        return r, (None if by_person(r) else BY_NODE)', '        return r, None'),
    ('RA11', "C3-2c-c a person's release names the record's own attempt",
     '    why = INVALID if not identity_ok(r) else STALE if attempt != r["attempt"] else None',
     '    why = INVALID if not identity_ok(r) else None'),
    ('RA11', "C3-2c-c a person's release refuses an ordinary run as one",
     '    if not supervised(r):\n        return r, NOT_SUPERVISED\n    # (identity before the duplicate',
     '    # (identity before the duplicate'),
    ('RA11', "C3-2c-c the node's last report is never the person's",
     '    out.pop("node_reported_at")\n    if "node_reported_at" in r:\n        out["node_reported_at"] = r["node_reported_at"]',
     '    pass'),
    ('RA11', "C3-2c-c who, when and why are kept on the attempt's record",
     '    out["person_release"] = dict(audit) | {"attempt": attempt}',
     '    out["person_release"] = {"attempt": attempt}'),
    ('RA11', "C3-2c-c a late report of the old node is answered with the person's committed release",
     '    if released(r):\n        return r, None          # (a duplicate terminal report',
     '    if released(r) and not by_person(r):\n        return r, None          # (a duplicate terminal report'),
    ('CL11', 'C3-2c-c the command releases nothing without everything given',     # (re-anchored: Sol 630d2fc 3)
     '("--i-confirm-its-workload-is-safe-to-release", a.workload_safe)) if not given]',
     '("--i-confirm-its-workload-is-safe-to-release", a.workload_safe)) if not given and False]'),
    # Sol's review of 630d2fc
    ('HN11', 'Sol 630d2fc 4 the confirmation binds the dispatch record',
     '             [d.get(k) for k in ("supervised", "attempt", "status", "request_ids", "stop_mode")],',     # (re-anchored)
     '             [],'),
    ('HN11', "Review 46d9e19 3b the code binds the node's held launches",
     '             _held_by_node(info, run_id)]', '             []]'),
    ('HN11', 'Review 46d9e19 3b a run its node holds needs the recent-contact statement',
     '        if held and despite_recent_contact is not True:', '        if False:'),
    ('HN11', 'Review 46d9e19 3b the stored release says its node held it',
     '"held_by_node": bool(held)}', '"held_by_node": False}'),
    ('HN11', "Review 46d9e19 3b the view names the node's held launches",
     '            "held_by_node": _held_by_node(info, run_id),', '            "held_by_node": [],'),
    ('CL11', 'Review 46d9e19 3b the command shows a held run on its own line',
     '"and holding it then"] if v["held_by_node"] else []),', '"and holding it then"] if False else []),'),
    ('HN11', "Review 46d9e19 4 a node is answered without the person's words",
     '            return _for_node(new)', '            return new'),
    ('DR11', 'Review 46d9e19 1 drain the root the pointer names is read too',
     '        roots.append(pointed)', '        pass'),
    ('DR11', 'Review 46d9e19 1 drain a missing pointed root is unknown',     # (re-anchored: C3-2c-c part 2, Part 0 c)
     '            unknown.append(f"the state root the pointer names, {pointed!r}, cannot be read (errno {e.errno})"\n'
     '                               + clears)',
     '            pass'),
    ('CL11', 'Review 46d9e19 7a a drain check that cannot run exits 3',
     '    except Exception as e:\n        # (The independent review of 46d9e19, nit 7a)',
     '    except ZeroDivisionError as e:\n        # (The independent review of 46d9e19, nit 7a)'),
    ('HN11', 'Sol 630d2fc 4 the dispatch record is read inside the write transaction',
     '    now = board.now()\n    with db.write_tx(board.conn) as c:\n        r = _get(c, RUN_PREFIX + run_id)\n'
     '        if not isinstance(r, dict):\n            raise NotFound(f"run {run_id} is not on the hub")\n'
     '        info = _get(c, NODE_PREFIX + str(r.get("node")))\n        from .dispatch import Dispatcher\n'
     '        d = _get(c, Dispatcher.RUN_PREFIX + run_id)',
     '    now = board.now()\n    from .dispatch import Dispatcher\n    early_d = _get(board.conn, Dispatcher.RUN_PREFIX + run_id)\n'
     '    with db.write_tx(board.conn) as c:\n        r = _get(c, RUN_PREFIX + run_id)\n'
     '        if not isinstance(r, dict):\n            raise NotFound(f"run {run_id} is not on the hub")\n'
     '        info = _get(c, NODE_PREFIX + str(r.get("node")))\n        d = early_d'),
    # Sol's review of f347dfc
    ('HN11', 'Sol f347dfc 2 a new release needs the active dispatch record of this attempt',
     '        if not _dispatch_owns(d, attempt):\n            raise Conflict(_NO_DISPATCH)',
     '        if False:\n            raise Conflict(_NO_DISPATCH)'),
    ('HN11', 'Sol f347dfc 2 the view says when no dispatcher would settle the release',
     '        if why is None and new is not r and not _dispatch_owns(d, attempt):', '        if False:'),
    ('HN11', "Sol f347dfc 2 the dispatch record is this attempt's",
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt and d.get("status") in ACTIVE',
     '    return run_attempts.identity_ok(d) and d.get("status") in ACTIVE'),
    ('HN11', 'Sol f347dfc 2 the dispatch record is still active',
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt and d.get("status") in ACTIVE',
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt'),
    ('HN11', 'Sol f347dfc 2 the dispatch record carries the mark',
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt and d.get("status") in ACTIVE',
     '    return isinstance(d, dict) and d.get("attempt") == attempt and d.get("status") in ACTIVE'),
    ('DR11', 'Sol f347dfc 1 drain an unmarked record is taken as ordinary only in its shape',
     '        if not run_attempts.supervised(rec) and not _ordinary(rec, rid, key.startswith(NODE_RUN)):',
     '        if False:'),
    ('DR11', "Sol f347dfc 1 drain an unmarked record carrying a supervised run's field is not ordinary",
     '    if rec.get("run_id") != rid or any(k in rec for k in _OWNED):', '    if rec.get("run_id") != rid:'),
    ('DR11', 'Sol f347dfc 1 drain an ordinary record has its own run id',
     '    if rec.get("run_id") != rid or any(k in rec for k in _OWNED):', '    if any(k in rec for k in _OWNED):'),
    ('DR11', 'Sol f347dfc 1 drain an ordinary hub record has its node and a state',
     '        return isinstance(rec.get("node"), str) and rec.get("state") in ("assigned", "running", "ended")',
     '        return True'),
    ('DR11', 'Sol f347dfc 1 drain an ordinary dispatch record has a status',     # (re-anchored: Sol 07e569d)
     '    return rec.get("status") in ORDINARY_STATUSES', '    return True'),
    ('DR11', "Sol 07e569d drain an ordinary dispatch record's status is one the dispatcher writes",
     '    return rec.get("status") in ORDINARY_STATUSES', '    return isinstance(rec.get("status"), str)'),
    ('DS11', "Sol 630d2fc 1 _finish marks a supervised run's requests settled",
     '        if run_attempts.supervised(rec):\n            self._requests_settled(run.run_id)',
     '        if False:\n            self._requests_settled(run.run_id)'),
    ('DS11', "Sol 630d2fc 1 the reconciliation marks a supervised run's requests settled",
     '                self._requests_settled(record["run_id"])    # (C3-2c-c part 1: the recovery marks it too)',
     '                pass'),
    ('CL11', "C3-2c-c the dispatch list shows a person's release",
     '    err += (f"\\n    released by a person ({pr.get(\'by\')}, {_iso(pr.get(\'at\'))}): {pr.get(\'reason\')}" if pr else "")',
     '    err += ""'),
    # Part 2: the drain checks
    ('DR11', 'C3-2c-c drain an unreleased attempt answers no, as unreleased',
     '        if not run_attempts.may_settle(r):', '        if False:'),
    ('DR11', 'C3-2c-c drain a released attempt answers no until settled',      # (re-anchored: Sol 630d2fc 2)
     '    if status in active:\n        why = "not settled"', '    if False:\n        why = "not settled"'),
    ('DR11', 'C3-2c-c drain settled means its release taken',      # (re-anchored: Sol 630d2fc 2)
     '    elif d.get("released_attempt") != attempt:\n        why = "settled without its release taken"',
     '    elif False:\n        why = "settled without its release taken"'),
    ('DR11', 'C3-2c-c drain an unsettled supervised dispatch record answers no',      # (re-anchored: Sol 630d2fc 2)
     '        _settled(rid, d["attempt"], d, pending, unknown, ACTIVE, "")', '        pass'),
    ('DR11', 'Sol 630d2fc 1 drain settled needs every request settled',
     '    elif d.get("requests_settled") != attempt:', '    elif False:'),
    ('DR11', 'Sol 630d2fc 2 drain a status neither active nor settled is unknown',
     '    elif status not in SETTLED:', '    elif False:'),
    ('DR11', "Sol 630d2fc 2 drain the dispatch record is this very attempt's supervised one",
     '    if not run_attempts.identity_ok(d) or d["attempt"] != attempt:', '    if False:'),
    ('DR11', 'Sol 630d2fc 2 drain a released attempt with no dispatch record is unknown',
     '        unknown.append(f"run {rid}: no dispatch record for its released attempt")', '        pass'),
    ('DR11', 'Sol 630d2fc 2 drain a marked dispatch record beside an unmarked hub record is unknown',
     '        if not run_attempts.identity_ok(d) or rid in node_runs:', '        if not run_attempts.identity_ok(d):'),
    ('DR11', 'C3-2c-c drain a record that cannot be parsed answers unknown',
     '            unknown.append(f"record {key} cannot be parsed")', '            pass'),
    ('DR11', 'C3-2c-c drain a supervised record whose attempt cannot be told answers unknown',
     '            unknown.append(f"run {rid}: a supervised record whose attempt cannot be told")', '            pass'),
    ('DR11', 'C3-2c-c drain an unreadable database answers unknown',
     '        return _answer([], [f"the hub\'s database cannot be read ({type(e).__name__})"])',
     '        return _answer([], [])'),
    ('DR11', 'C3-2c-c drain unknown is never yes',
     '    drained = UNKNOWN if unknown else NO if pending else YES', '    drained = NO if pending else YES'),
    ('DR11', 'C3-2c-c drain the database is opened read-only',
     '.as_uri() + "?mode=ro"', '.as_uri() + "?mode=rwc"'),
    ('DR11', "C3-2c-c drain a run's launch record answers no",
     '            if r.version > shimjournal.RECORD_VERSION or r.run is not None or r.hub_attempt is not None:',
     '            if False:'),
    ('DR11', 'C3-2c-c drain a version-3 record answers no too',
     '            if r.version > shimjournal.RECORD_VERSION or r.run is not None or r.hub_attempt is not None:',
     '            if r.hub_attempt is not None:'),
    ('DR11', 'C3-2c-c drain an outbox entry in any phase answers no',
     '        for d in entries:\n            pending.append(', '        for d in []:\n            pending.append('),
    ('DR11', 'C3-2c-c drain a temporary outbox file answers no',
     '        for name in sorted(n for n in names if _TMP.fullmatch(n)):', '        for name in []:'),
    ('DR11', 'C3-2c-c drain an unreadable journal answers unknown',
     '            unknown.append(e.reason)', '            pass'),
    ('DR11', 'C3-2c-c drain an unreadable outbox answers unknown',
     '            unknown.append(f"the run outbox {outbox.directory!r} cannot be read (errno {e.errno})")',
     '            pass'),
    ('DR11', 'C3-2c-c drain an unreadable outbox entry answers unknown',
     '        unknown += [str(p) for p in problems]', '        pass'),
    ('DR11', 'C3-2c-c drain a state with no single location answers unknown',
     '    if state.refusal is not None:', '    if False:'),
    ('DR11', 'C3-2c-c drain the node is read where it reads its state',
     '    roots = [state.root, state.data_dir]', '    roots = [state.data_dir]'),     # (re-anchored: review 46d9e19)
    ('DR11', 'C3-2c-c drain a check never sweeps or promotes the outbox',
     '            entries, problems = outbox.load()', '            entries, problems = outbox.reconcile(journal)'),
    ('CL11', 'C3-2c-c drain exit 0 only for yes',
     '    if code:\n        raise SystemExit(code)', '    if False:\n        raise SystemExit(code)'),  # (re-anchored: Sol 388f31c)
    ('CL11', 'Sol 388f31c a drain check that cannot import, format or print its answer exits 3',
     '    except Exception as e:\n        why = f"the check could not run ({type(e).__name__})"',
     '    except ZeroDivisionError as e:\n        why = f"the check could not run ({type(e).__name__})"'),
    ('DR11', 'Sol 388f31c drain every stored pointer is validated, also for the resolved root',
     '    if pointed is not None:',
     '    if pointed is not None and not any(os.path.realpath(pointed) == os.path.realpath(r) for r in roots):'),
    ('DR11', 'Sol 403c370 drain a pointer name that is there but unread is no absence',
     '    if pointed is None and named:', '    if False:'),
    ('DR11', 'Sol 388f31c drain a pointer whose root is relative is malformed',
     '        if not os.path.isabs(pointed):', '        if not pointed:'),
    ('DR11', 'C3-2c-c drain unknown exits apart from no',
     'EXIT = {YES: 0, NO: 1, UNKNOWN: 3}', 'EXIT = {YES: 0, NO: 1, UNKNOWN: 1}'),
    # C3-2c-c part 2, Part 0 a: a steer refused before the process said what it can is no "cannot"
    ('HS12', 'C3-2c-c-2 P0a a steer refused before the process said is said as not yet said',
     '        return None, REFUSED["cli"] if r.get("modes") else REFUSED["cli_unsaid"]',
     '        return None, REFUSED["cli"]'),
    # C3-2c-c part 2, Part 0 c: a stale pointer says what clears it
    ('DR11', 'C3-2c-c-2 P0c drain a pointed root that cannot be read says what clears it',
     'cannot be read (errno {e.errno})"\n                               + clears)',
     'cannot be read (errno {e.errno})")'),
    ('DR11', 'C3-2c-c-2 P0c drain a pointer that cannot be read says what clears it',
     'is unreadable, malformed or not absolute"\n                           + clears)',
     'is unreadable, malformed or not absolute")'),
]
