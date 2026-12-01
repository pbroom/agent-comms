"""Supervised steering's mutation rows (DESIGN_NOTES "Ownership C3-2b-6: supervised steering (test-driven only)"), in
scripts/mutation_rows_review_fixes.py's style: (file key, name, the exact text, what replaces it), one row per code
decision. steering-mutation-check.py loads them in its main(); tests/test_sup_steer_rows.py fails on a stale anchor.
Every row runs only the pins of its decision (`ONLY`). The keys are this module's own (never another module's)."""

_WORKTREES = ["tests/test_review_fixes_worktrees.py"]
_STORAGE = ["tests/test_review_fixes_storage.py"]

FILES = {"SSNG": "agent_comms/node_groups.py", "SSNS": "agent_comms/node_sessions.py",
         "SSST": "agent_comms/supervisor_state.py"}

ONLY = {"SSNG": _WORKTREES, "SSNS": _WORKTREES, "SSST": _STORAGE}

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
]
