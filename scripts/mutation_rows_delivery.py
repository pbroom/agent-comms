"""Delivery D1's mutation rows (DESIGN_NOTES_DELIVERY.md, "Delivery D1: hub receipts"), in steering-mutation-check.py's
style: (file key, name, the exact text, what replaces it), one row per decision. The script loads them in its main()
(FILES, ONLY and ROWS are extended there). The D1 and D3 Part 0 rows run tests/test_delivery_d1.py and
tests/test_delivery_d3_part0.py only."""

FILES = {"HD": "agent_comms/hosted.py", "AD": "agent_comms/api.py"}
ONLY = {"HD": ["tests/test_delivery_d1.py", "tests/test_delivery_d3_part0.py"],
        "AD": ["tests/test_delivery_d1.py", "tests/test_delivery_d3_part0.py"]}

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
     '{"report_id": body.report_id, "sent": sent}',
     '{"report_id": body.report_id}'),
    ('HD', 'D3 P1 an unversioned receipt is compared by the frozen D1 rule',
     '    return stored is not None and stored == _digest_d1(sent)',
     '    return stored is not None and stored == _digest_v2(sent)'),
    ('HD', 'D3 P1 the D1 rule keeps D1\'s defaults',
     '"delivered": True, "denials": [], "meta": {},',
     '"delivered": False, "denials": [], "meta": {},'),
    ('HD', 'D3 P1 the D1 rule never matches a field D1 did not know',
     'set(e) - {"kind", *D1_EVENT_DEFAULTS} for e in events',
     'False for e in events'),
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
     'extra = {} if body.report_id is None else {"report_id": body.report_id, "sent": sent}',
     'extra = {"report_id": body.report_id, "sent": sent}'),
    ('AD', 'D3 P2 a replay records the node loop\'s contact',
     '        if body.held is None:\n            # whatever path it took',
     '        if body.held is None and not (body.report_id is not None and out.get("outcome") == "replayed"):\n'
     '            # whatever path it took'),
    ('AD', 'D1 API the route passes the report id',
     'held=body.held, **extra)',
     'held=body.held)'),
]
