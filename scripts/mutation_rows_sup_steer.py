"""Supervised steering's mutation rows (DESIGN_NOTES "Ownership C3-2b-6: supervised steering (test-driven only)"), in
scripts/mutation_rows_review_fixes.py's style: (file key, name, the exact text, what replaces it), one row per code
decision. steering-mutation-check.py loads them in its main(); tests/test_sup_steer_rows.py fails on a stale anchor.
Every row runs only the pins of its decision (`ONLY`). The keys are this module's own (never another module's)."""

_WORKTREES = ["tests/test_review_fixes_worktrees.py"]
_STORAGE = ["tests/test_review_fixes_storage.py"]

_STATUS = ["tests/test_review_fixes_status.py"]

FILES = {"SSNG": "agent_comms/node_groups.py", "SSNS": "agent_comms/node_sessions.py",
         "SSST": "agent_comms/supervisor_state.py", "SSND": "agent_comms/node.py", "SSNH": "agent_comms/nodes.py",
         "SSAP": "agent_comms/api.py", "SSCL": "agent_comms/cli.py", "SSNR": "agent_comms/node_release.py"}

ONLY = {"SSNG": _WORKTREES, "SSNS": _WORKTREES, "SSST": _STORAGE, "SSND": _STATUS, "SSNH": _STATUS, "SSAP": _STATUS,
        "SSCL": _STATUS, "SSNR": _STATUS}

ROWS = [
    # Part 0, P2: creating a worktree under a checkout whose group is being stopped or held is made, as on main
    ('SSNG', 'P2 a creation skips only the ancestor rule',
     '                        if not creating and state in self._FENCE and any(mine.startswith(theirs.rstrip("/") + "/")',
     '                        if state in self._FENCE and any(mine.startswith(theirs.rstrip("/") + "/")'),
    ('SSNS', 'P2 a worktree is reserved as a creation',
     'self.host.groups.reserve_maintenance(path, token, why, creating=True)',
     'self.host.groups.reserve_maintenance(path, token, why)'),
    # Part 0, P3: a node starting in a reader's instant on its lock is not refused
    ('SSST', 'P3 a contended lock is asked for again for a moment',
     'if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES) or time.monotonic() >= give_up:',
     'if True:'),
    # Part 0, P4: how many waiters a held checkout's lists left out, carried both ways and shown
    ('SSND', 'P4 the node counts the waiters it cut',
     '            if cut:\n                e["waiting_cut"] = cut', '            if False:\n                e["waiting_cut"] = cut'),
    ('SSND', 'P4 the count is sent apart from the entry',
     '"waiting_cut": h.pop("waiting_cut")} for h in checkouts', '"waiting_cut": h.get("waiting_cut")} for h in checkouts'),
    ('SSND', 'P4 the count is the newest optional field',
     '("held_checkouts_cut", "admission_closed", "held_checkouts", "held_launches", "usage",',
     '("admission_closed", "held_checkouts", "held_checkouts_cut", "held_launches", "usage",'),
    ('SSND', 'P4 a count the hub refused is not sent again',
     '            if cut and not self._cut_refused:', '            if cut:'),
    ('SSAP', 'P4 the hub route takes the count',
     'admission_closed=body.admission_closed, held_checkouts_cut=body.held_checkouts_cut)',
     'admission_closed=body.admission_closed)'),
    ('SSNH', 'P4 the hub keeps the count on its held checkout',
     '    held_checkouts = _with_cut(_held_checkouts(held_checkouts), held_checkouts_cut)',
     '    held_checkouts = _held_checkouts(held_checkouts)'),
    ('SSNH', 'P4 a malformed count is dropped',
     '                and type(c["waiting_cut"]) is int and 0 < c["waiting_cut"] <= 1_000_000):', '                ):'),
    ('SSNR', "P4 the person's view keeps the count",
     '\n                             | ({"waiting_cut": c["waiting_cut"]} if c.get("waiting_cut") else {}) for c in checkouts]',
     ' for c in checkouts]'),
    ('SSCL', 'P4 node-held says the count',
     '                  + (f"  (and {cut} more waiting, not listed)" if cut else ""))', '                  )'),
]
