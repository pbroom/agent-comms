"""Delivery's mutation rows (DESIGN_NOTES_DELIVERY.md: "Delivery D1: hub receipts", "Delivery D3"), in
steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per decision. The
script loads them in its main() (FILES, ONLY and ROWS are extended there). The D1 and D3 Part 0 rows (HD, AD) run
tests/test_delivery_d1.py and tests/test_delivery_d3_part0.py only; D3's (RD) run tests/test_delivery_d3.py only."""

FILES = {"HD": "agent_comms/hosted.py", "AD": "agent_comms/api.py", "RD": "agent_comms/hosted_results.py",
         # (D3, round 3) D3's sites outside hosted_results.py, run against tests/test_delivery_d3.py
         "HDR": "agent_comms/hosted.py", "SDR": "agent_comms/hosted_spawn.py"}
ONLY = {"HD": ["tests/test_delivery_d1.py", "tests/test_delivery_d3_part0.py"],
        "AD": ["tests/test_delivery_d1.py", "tests/test_delivery_d3_part0.py"],
        "RD": ["tests/test_delivery_d3.py"], "HDR": ["tests/test_delivery_d3.py"], "SDR": ["tests/test_delivery_d3.py"]}

ROWS = [
    # R1: the receipt is looked up, under the write lock, after the node check, before anything is applied
    ('HD', 'D1 R1 an exact repeat finds its receipt',
     '            if isinstance(receipt, dict):\n                if not _same_report(receipt.get("digest"), sent):',
     '            if False:\n                if not _same_report(receipt.get("digest"), sent):'),
    ('HD', 'D1 R1 the receipt is read inside the write transaction',
     '    with db.write_tx(board.conn) as c:\n        now = board.now()       # read under the write lock\n'
     '        r = _get(c, SESSION_PREFIX + _sid(session_id))\n'
     '        if not isinstance(r, dict) or r.get("node") != p.name:\n'
     '            raise NotFound(f"session {session_id} is not hosted on this node")\n'
     '        if report_id is not None:\n'
     '            # (R1) Under the write lock, once the node is known to be the session\'s, before any event is applied.\n'
     '            receipt = _get(c, _report_key(p.name, r["session_id"], report_id))\n',
     '    early = None if report_id is None else _get(board.conn, _report_key(p.name, str(session_id), report_id))\n'
     '    with db.write_tx(board.conn) as c:\n        now = board.now()       # read under the write lock\n'
     '        r = _get(c, SESSION_PREFIX + _sid(session_id))\n'
     '        if not isinstance(r, dict) or r.get("node") != p.name:\n'
     '            raise NotFound(f"session {session_id} is not hosted on this node")\n'
     '        if report_id is not None:\n'
     '            # (R1) Under the write lock, once the node is known to be the session\'s, before any event is applied.\n'
     '            receipt = early\n'),
    ('HD', 'D1 R1 the node is checked before any receipt is read',
     '        r = _get(c, SESSION_PREFIX + _sid(session_id))\n'
     '        if not isinstance(r, dict) or r.get("node") != p.name:\n',
     '        r = _get(c, SESSION_PREFIX + _sid(session_id))\n'
     '        if report_id is not None and isinstance(r, dict) and isinstance(\n'
     '                _get(c, _report_key(r.get("node"), r["session_id"], report_id)), dict):\n'
     '            return _replayed(report_id, _get(c, _report_key(r.get("node"), r["session_id"], report_id)))\n'
     '        if not isinstance(r, dict) or r.get("node") != p.name:\n'),
    ('HD', 'D1 R1 a receipt is keyed by the node too',
     'hashlib.sha256(json.dumps([node, report_id]).encode())',
     'hashlib.sha256(json.dumps([report_id]).encode())'),
    ('HD', 'D1 R1 a report id has one spelling',
     'if isinstance(report_id, str) and str(uuid.UUID(report_id)) == report_id:',
     'if isinstance(report_id, str) and uuid.UUID(report_id):'),
    # R2: the receipt is committed with the effects, in the same transaction
    ('HD', 'D1 R2 the receipt is committed in the report\'s own transaction',
     '            answer = _report_answer(_node_view(r), report_id, outcome, ignored)\n'
     '            _commit_receipt(c, p.name, r["session_id"], report_id, digest, outcome, answer, now)   # (R2)\n',
     '            answer = _report_answer(_node_view(r), report_id, outcome, ignored)\n'
     '    if answer is not None:\n'
     '        with db.write_tx(board.conn) as c:\n'
     '            _commit_receipt(c, p.name, r["session_id"], report_id, digest, outcome, answer, now)   # (R2)\n'),
    # R3: an exact repeat changes nothing; a changed payload is a conflict
    ('HD', 'D1 R3 a replay writes nothing',
     '                return _replayed(report_id, receipt)    # (R3) nothing applied, nothing written',
     '                _put(c, SESSION_PREFIX + r["session_id"], r | {"node_reported_at": now}, p.name, now)\n'
     '                return _replayed(report_id, receipt)    # (R3) nothing applied, nothing written'),
    ('HD', 'D1 R3 a changed payload under the same id is a conflict',
     '                if not _same_report(receipt.get("digest"), sent):',
     '                if False:'),
    ('HD', 'D1 R3 the digest covers the seq',
     '_report_digest({k: v for k, v in sent.items() if k != "report_id"})',
     '_report_digest({k: v for k, v in sent.items() if k not in ("report_id", "seq")})'),
    # (Delivery D3, P1) the digest is of what the node sent; D1's receipts keep D1's frozen rule
    ('AD', 'D3 P1 the route passes what the node sent',
     '{"report_id": body.report_id, "sent": json.loads(raw)}',
     '{"report_id": body.report_id}'),
    ('AD', 'D3 P1 the body is parsed only for a report with an id',
     '        return await request.body()',
     '        return json.dumps(await request.json()).encode()'),
    ('HD', 'D3 P1 an unversioned receipt is compared by the frozen D1 rule',
     '    return stored is not None and stored == _digest_d1(sent)',
     '    return stored is not None and stored == _digest_v2(sent)'),
    ('HD', 'D3 P1 the D1 rule keeps D1\'s defaults',
     '"delivered": True, "denials": [], "meta": {},',
     '"delivered": False, "denials": [], "meta": {},'),
    ('HD', 'D3 P1 the D1 rule never matches a field D1 did not know',
     'set(e) - {"kind", *D1_EVENT_DEFAULTS} for e in events',
     'False for e in events'),
    # (Pre-merge review, the review bot) D1 took "held": null beside an id and left it out of the digest
    ('HD', 'D3 P1 the D1 rule takes an explicit null held',
     'if (set(sent) - {"events", "report_id", "held", *D1_TOP_FIELDS}',
     'if (set(sent) - {"events", "report_id", *D1_TOP_FIELDS}'),
    ('HD', 'D3 P1 the D1 rule never matches a non-null held',
     '    if "held" in sent and sent["held"] is not None:\n        return None\n',
     ''),
    # R4: the outcome, and a replay carries nothing of the session
    ('HD', 'D1 R4 a replay carries no session state',
     '    return {"report_id": report_id, "outcome": "replayed",',
     '    return {**(receipt.get("answer") or {}), "report_id": report_id, "outcome": "replayed",'),
    ('HD', 'D1 R4 a status not taken is stale',
     '        stale = not taken and r["state"] != "ended"',
     '        stale = False'),
    ('HD', 'D1 R4 a report into an ended session is stale',
     '                answer = _report_answer(_node_view(r), report_id, "stale", ignored)',
     '                answer = _report_answer(_node_view(r), report_id, "applied", ignored)'),
    # (Review round 1, finding 3) a turn end that settles nothing is said, in the answer, the receipt and a replay
    ('HD', 'D1 R4 a turn end on a settled or unknown message is said ignored',
     '        why = "unknown" if not isinstance(m, dict) else "settled" if m.get("state") in SETTLED else None',
     '        why = None'),
    ('HD', 'D1 R4 a turn end after an end in the same report is said ignored',
     '                    ignored += [x for j, e in enumerate(events) if j > i and (x := _ignored_end(c, r, j, e, "ended"))]',
     '                    pass'),
    ('HD', 'D1 R4 every turn end into an ended session is said ignored',
     '                ignored = [x for i, ev in enumerate(events) if (x := _ignored_end(c, r, i, ev, "ended"))]',
     '                ignored = []'),
    ('HD', 'D1 R4 a replay says what the receipt says was ignored',
     ',\n                        "ignored": (receipt.get("answer") or {}).get("ignored", [])}}',
     '}}'),
    # R5: retention and bounds
    ('HD', 'D1 R5 a session\'s old receipts go at its next report',
     'AND updated_at < ? LIMIT ?)""", (lo, hi, cutoff, REPORT_PRUNE_BATCH))',
     'AND updated_at < ? LIMIT ?)""", (lo, hi, 0, REPORT_PRUNE_BATCH))'),
    ('HD', 'D1 R5 a full quota refuses a new id',
     '(lo, hi, cutoff, REPORT_RECEIPTS_MAX - 1)).fetchone() is not None:',
     '(lo, hi, cutoff, REPORT_RECEIPTS_MAX - 1)).fetchone() is not None and False:'),
    # (D3, P4) the cheaper check: live receipts only, a bounded batch of deletions
    ('HD', 'D3 P4 the quota counts live receipts only',
     '(lo, hi, cutoff, REPORT_RECEIPTS_MAX - 1)).fetchone()',
     '(lo, hi, 0, REPORT_RECEIPTS_MAX - 1)).fetchone()'),
    ('HD', 'D3 P4 a report deletes a bounded batch of expired receipts',
     'AND updated_at < ? LIMIT ?)""", (lo, hi, cutoff, REPORT_PRUNE_BATCH))',
     'AND updated_at < ?)""", (lo, hi, cutoff))'),
    ('HD', 'D1 R5 the quota is checked for every new id',
     '            _receipt_room(c, r["session_id"], now)      # (R5) a new id: refused here when the session\'s quota is full',
     '            pass'),
    ('HD', 'D1 R5 the periodic pass drops every receipt past the retention',
     '              (*_range(REPORT_PREFIX), now - REPORT_RECEIPT_SECONDS))',
     '              (*_range(REPORT_PREFIX), 0))'),
    ('HD', 'D1 R5 a session holding a live receipt is not pruned',
     '                and not _holds_live_receipt(c, r["session_id"], now)):',
     '                and True):'),
    # R6: without an id, main's; the capability is named
    ('HD', 'D1 R6 without a report id the answer is main\'s',
     '    return _node_view(r) if answer is None else answer',
     '    return _node_view(r) | {"outcome": "applied"} if answer is None else answer'),
    ('HD', 'D1 R6 the listing names report_id',
     'NODE_REPORT_FEATURES = ("answered", "restart", "report_id", "held", "steer")',
     'NODE_REPORT_FEATURES = ("answered", "restart", "held", "steer")'),
    ('HD', 'D1 a checkpoint carries no report id',
     '    if held is not None and report_id is not None:',
     '    if False:'),
    ('AD', 'D1 API without a report id the route makes main\'s call',
     'extra = {} if body.report_id is None else {"report_id": body.report_id, "sent": json.loads(raw)}',
     'extra = {"report_id": body.report_id, "sent": json.loads(raw)}'),
    ('AD', 'D3 P2 a replay records the node loop\'s contact',
     '        if body.held is None:\n            # whatever path it took',
     '        if body.held is None and not (body.report_id is not None and out.get("outcome") == "replayed"):\n'
     '            # whatever path it took'),
    ('AD', 'D1 API the route passes the report id',
     'held=body.held, **extra)',
     'held=body.held)'),
    # (Delivery D3) each parent's delivery isolated, its failures backed off for it alone, bounded, visible
    ('RD', 'D3 a failed parent undoes its own writes',
     '            c.execute("ROLLBACK TO hosted_results_parent")\n            c.execute("RELEASE hosted_results_parent")\n'
     '            if _store_failed(e):',
     '            c.execute("RELEASE hosted_results_parent")\n'
     '            if _store_failed(e):'),
    ('RD', 'D3 a failed parent never ends the pass for the parents after it',
     '            _failed(c, pid, type(e).__name__, now)\n',
     '            _failed(c, pid, type(e).__name__, now)\n            return\n'),
    ('RD', 'D3 a failure is recorded for its parent',
     '            _failed(c, pid, type(e).__name__, now)\n',
     '            pass\n'),
    ('RD', 'D3 a backing-off parent is passed over',
     '            if not _cooling(c, pid, now) and _deliverable(c, pid):\n',
     '            if _deliverable(c, pid):\n'),
    # (Review round 1) finding 1: the backoff survives a new result; finding 2: the backoff's lookups are the
    # parent's own; finding 3: exhaustion is terminal apart from the rows
    ('RD', 'D3 every outbox writer keeps the backoff',
     '        out["failures"] = box["failures"]',
     '        pass'),
    ('RD', 'D3 the cooldown lookup is inside the parent\'s savepoint',
     '        c.execute("SAVEPOINT hosted_results_parent")\n        try:\n',
     '        if _cooling(c, pid, now):\n            continue\n'
     '        c.execute("SAVEPOINT hosted_results_parent")\n        try:\n'),
    ('RD', 'D3 clearing the failures is inside the parent\'s savepoint',
     '                if made is not None and _failures(c, pid) is not None:\n'
     '                    _recovered(c, pid, now)\n            c.execute("RELEASE hosted_results_parent")\n',
     '            c.execute("RELEASE hosted_results_parent")\n'
     '            if made is not None and _failures(c, pid) is not None:\n                _recovered(c, pid, now)\n'),
    ('RD', 'D3 an outbox that is not an object has no failures',
     'f = box.get("failures") if isinstance(box, dict) else None',
     'f = (box or {}).get("failures")'),
    # (Review round 4) finding 1: exhaustion stops results, never the parent; finding 2: stopped rows are retained
    # as undelivered ones (round 1's "a new result starts an exhausted count again", "exhaustion is terminal" and
    # "an exhausted parent is passed over" retired with the code they named)
    ('RD', 'D3 exhaustion suppresses no parent',
     '    return f is not None and isinstance(f.get("next_at"), (int, float)) and now < f["next_at"]',
     '    return bool(stopped(conn, pid)) or (f is not None and isinstance(f.get("next_at"), (int, float))\n'
     '                                        and now < f["next_at"])'),
    # (Review round 5) deliver, as due, looks only at a parent with something deliverable
    ('RD', 'D3 deliver never checks a parent with only stopped results',
     '            if not _cooling(c, pid, now) and _deliverable(c, pid):',
     '            if not _cooling(c, pid, now):'),
    # (Pre-merge review) S1: a shared failure costs no parent an attempt; S2: a new result starts a fresh cycle; N3
    ('RD', 'D3 an unreadable dispatcher record holds the parent as busy',
     '"checkout in use")\n            return True\n',
     '"checkout in use")\n            raise\n'),
    # (Pre-merge review round 2) finding 2: a parent's own path is its own; finding 1: only a store failure is shared
    ('RD', 'D3 a parent\'s own path is its own failure',
     '        if hosted_wake._occupied(board, r, dirs=dirs):     # (this parent\'s own path: its failure is its own)\n'
     '            return True\n',
     '        try:\n            if hosted_wake._occupied(board, r, dirs=dirs):\n                return True\n'
     '        except Exception:\n            return True\n'),
    ('RD', 'D3 show says a parent\'s checkout cannot be checked',
     '    try:\n        held = busy(parent)\n    except Exception:\n',
     '    held = busy(parent)\n    if False:\n'),
    ('RD', 'D3 only a store failure is shared',
     'return isinstance(e, sqlite3.Error) and type(code) is int and (code & 0xFF) in SHARED_SQLITE_CODES',
     'return isinstance(e, sqlite3.Error)'),
    ('RD', 'D3 show uses delivery\'s busy rule',
     '            return _held_by_a_run(board, p)',
     '            return (p.get("isolation") != "worktree" and __import__("agent_comms.hosted_wake", '
     'fromlist=["_occupied"])._occupied(board, p)) or hosted._checkout_busy(board, p)'),
    ('RD', 'D3 a store error counts against no parent',
     '            if _store_failed(e):',
     '            if False:'),
    ('RD', 'D3 a new result starts a fresh cycle when nothing else waits',
     '        box.pop("failures", None)\n    _put(c, _key(pid, k), res, HUB, now)',
     '        pass\n    _put(c, _key(pid, k), res, HUB, now)'),
    ('RD', 'D3 a backoff whose results still wait is kept',
     '    if res["state"] == "pending" and not any(x.get("state") == "pending" and x["n"] not in _stopped(box) for x in held):',
     '    if res["state"] == "pending":'),
    ('RD', 'D3 the carries line only for a turn that stands',
     '                if made is not None and _failures(c, pid) is not None:\n',
     '                if made is not None:\n                    log.info("session %s: message %s carries %d result(s) of '
     'its child sessions", pid, made["n"], len(made["results"]))\n'
     '                if made is not None and _failures(c, pid) is not None:\n'),
    ('RD', 'D3 the next cycle starts afresh',
     '            box.pop("failures", None)',
     '            box["failures"] = {"count": FAILURES_MAX - 1, "kind": kind, "at": now, "next_at": None}'),
    ('RD', 'D3 a stopped result is retained as an undelivered one',
     'lost = [x for x in kept if x.get("state") == "undelivered" or (x.get("state") == "pending" and x["n"] in ids)]',
     'lost = [x for x in kept if x.get("state") == "undelivered"]'),
    ('RD', 'D3 a dropped stopped result is counted',
     '        if x.get("state") == "undelivered" or x["n"] in ids:',
     '        if x.get("state") == "undelivered":'),
    ('RD', 'D3 a dropped stopped result leaves the boundary',
     '        box["stopped"] = box["stopped"] | {"results": sorted(ids - drop)}',
     '        pass'),
    ('RD', 'D3 an old stopped result is listed',
     '        return x.get("state") == "undelivered" or (x.get("state") == "pending" and x["n"] in ids)',
     '        return x.get("state") == "undelivered"'),
    ('RD', 'D3 the terminal state is recorded apart from the rows',
     '        _put(c, OUTBOX_PREFIX + pid, box, HUB, now)\n        c.execute("RELEASE hosted_results_failed")',
     '        if count >= FAILURES_MAX:\n            for x in _results(c, pid):\n'
     '                if x.get("state") == "pending":\n'
     '                    _put(c, _key(pid, x["n"]), x | _undelivered("kept", now), HUB, now)\n'
     '        _put(c, OUTBOX_PREFIX + pid, box, HUB, now)\n        c.execute("RELEASE hosted_results_failed")'),
    ('RD', 'D3 due passes over a backing-off parent',
     'if (not _cooling(conn, pid, board.now()) and _deliverable(',
     'if (_deliverable('),
    ('RD', 'D3 due counts a parent whose check raises as due',
     '            return True         # `deliver` records it, for this parent only',
     '            return False'),
    ('RD', 'D3 the backoff doubles to a cap',
     'wait = min(RETRY_BASE_SECONDS * 2 ** (count - 1), RETRY_MAX_SECONDS)',
     'wait = RETRY_BASE_SECONDS * 2 ** (count - 1)'),
    ('RD', 'D3 the failures are bounded and the results kept for the human',
     '        if count >= FAILURES_MAX:',
     '        if False:'),
    ('RD', 'D3 a made turn clears the count',
     '            _recovered(c, pid, now)\n',
     '            pass\n'),
    ('RD', 'D3 a person sees why a backing-off parent\'s result waits',
     '    f = _retry(box)\n',
     '    f = None\n'),
    ('RD', 'D3 a person sees that delivery to the parent stopped',
     '    if x["state"] == "pending" and x.get("n") in _stopped(box):',
     '    if False:'),
    # (Review round 2) finding 1: the exhausted boundary; finding 2: the retry state is read once
    ('RD', 'D3 the exhausted boundary is recorded',
     '            box["stopped"] = {"results": ids,',
     '            box["stopped"] = {"results": [],'),
    ('RD', 'D3 every outbox writer keeps the boundary',
     '        out["stopped"] = box["stopped"]',
     '        pass'),
    ('RD', 'D3 an exhausted result is never in a turn again',
     'if x.get("state") == "pending" and x["n"] not in ids):',
     'if x.get("state") == "pending"):'),
    # (Review round 3) one rule for "still waiting", at every site; the boundary is the ids pending at exhaustion
    ('RD', 'D3 the boundary is the results pending at exhaustion',
     'ids = sorted(x["n"] for x in _results(c, pid) if x.get("state") == "pending")',
     'ids = list(range(1, box["next"]))'),
    ('RD', 'D3 a stopped result is not waiting',
     '    return x.get("state") in WAITING and not (x.get("state") == "pending" and x.get("n") in stopped_ids)',
     '    return x.get("state") in WAITING'),
    ('RD', 'D3 a stopped result holds no place',
     'if _holds_a_place(x) and x.get("n") not in _stopped(box)) >= MAX_WAITING:',
     'if _holds_a_place(x)) >= MAX_WAITING:'),
    ('RD', 'D3 a stopped result keeps no wake back',
     '    return not stopped(conn, session_id) or _deliverable(conn, session_id)',
     '    return True'),
    ('RD', 'D3 a stopped result keeps no subtree open',
     '    return not ids or any(waits(x, ids) for x in _results(conn, session_id))',
     '    return True'),
    ('HDR', 'D3 a stopped result\'s reply is kept, not going to the parent',
     'return "waits" if any(hosted_results.waits(x, ids) for x in held) else "kept"',
     'return "waits" if any(x.get("state") in hosted_results.WAITING for x in held) else "kept"'),
    ('SDR', 'D3 a stopped result is not offered to the caller as coming',
     'if x.get("state") == "pending" and x["n"] not in stopped]',
     'if x.get("state") == "pending"]'),
    ('RD', 'D3 due needs a result above the boundary',
     'if (not _cooling(conn, pid, board.now()) and _deliverable(conn, pid)',
     'if (not _cooling(conn, pid, board.now()) and True'),
    ('RD', 'D3 the bookkeeping reads the outbox already read',
     'count = int((_retry(box) or {}).get("count") or 0) + 1',
     'count = int((_failures(c, pid) or {}).get("count") or 0) + 1'),
    ('RD', 'D3 the cooldown reads the retry state itself',
     '    f = _retry(_get(conn, OUTBOX_PREFIX + pid))\n    return f is not None and isinstance(',
     '    f = _failures(conn, pid)\n    return f is not None and isinstance('),
    ('RD', 'D3 complaints are throttled per parent',
     'key = what if parent is None else f"{what} [{parent}]"',
     'key = what'),
    ('RD', 'D3 a complaint carries the exception type, never its text',
     'kind = type(sys.exc_info()[1]).__name__ if sys.exc_info()[1] is not None else "no exception"',
     'kind = str(sys.exc_info()[1])'),
]
