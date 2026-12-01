"""The supervisor review fixes' mutation rows (DESIGN_NOTES "Supervisor review fixes (before the switch)"), in
scripts/mutation_rows_c3_3.py's style: (file key, name, the exact text, what replaces it), one row per code decision.
steering-mutation-check.py loads them in its main(); tests/test_review_fixes_rows.py fails on a stale anchor. Every row
runs only the pins of its decision (`ONLY`)."""

_STORAGE = ["tests/test_review_fixes_storage.py"]
_WORKTREES = ["tests/test_review_fixes_worktrees.py"]

FILES = {"SSRF": "agent_comms/supervisor_state.py", "NRF": "agent_comms/node.py", "TRF": "agent_comms/shimtrust.py",
         "SLRF": "agent_comms/shimlaunch.py", "ILRF": "scripts/install-launchagents.py",
         "NGRF": "agent_comms/node_groups.py", "NSRF": "agent_comms/node_sessions.py"}

ONLY = {"SSRF": _STORAGE, "NRF": _STORAGE, "TRF": _STORAGE, "SLRF": _STORAGE,
        "ILRF": ["tests/test_launchagents_installer.py"], "NGRF": _WORKTREES, "NSRF": _WORKTREES}

ROWS = [
    # R3 (ii): one location, never silently abandoned
    ('SSRF', 'R3 the variable places the supervision state', '        root = os.path.realpath(raw)',
     '        root = data'),
    ('SSRF', 'R3 an unusable value closes admission, never the default',
     '    elif not raw or not os.path.isabs(raw):', '    elif False:'),
    ('SSRF', "R3 records at the data directory's journal are not abandoned",
     '        if external and _has_records(here):', '        if False:'),
    ('SSRF', 'R3 records at the last external root are not abandoned',
     '        if refusal is None and last is not None and last != root:', '        if False:'),
    ('SSRF', 'R3 the external root is recorded for a later change',
     '    if state.external and state.refusal is None:\n        tmp =', '    if False:\n        tmp ='),
    ('NRF', 'R3 the restore reads the resolved root',
     '        closed = shimjournal.restore(self.groups, self.state.root, restored)',
     '        closed = shimjournal.restore(self.groups, log_dir, restored)'),
    ('NRF', 'R3 the restore watch reads the resolved journal',
     '                                                     journal_dir=self.state.root)',
     '                                                     journal_dir=None)'),
    ('NRF', 'R3 a refused location closes admission for the whole node',
     '            self.groups.close_admission(self.state.refusal)', '            pass'),
    # R3 (i): the checkout and the node's own state never overlap
    ('TRF', 'R3 the journal and marker directories are B1 components',
     '+ state_components(journal_dir, marker_dir)):', '+ state_components(None, None)):'),
    ('TRF', 'R3 a checkout inside the journal is refused',
     '(JOURNAL, resolved(journal_dir), HOLDS_JOURNAL, INSIDE_JOURNAL)',
     '(JOURNAL, resolved(journal_dir), HOLDS_JOURNAL, None)'),
    ('TRF', 'R3 a checkout inside the marker directory is refused',
     '(MARKERS, resolved(marker_dir), HOLDS_MARKERS, INSIDE_MARKERS)',
     '(MARKERS, resolved(marker_dir), HOLDS_MARKERS, None)'),
    ('SLRF', "R3 the launch judges its own journal",
     'journal_dir=journal.directory,\n                      marker_dir=marker_dir)',
     'journal_dir=None,\n                      marker_dir=marker_dir)'),
    # R5 S3: one node process per data directory, one data directory per external root
    ('SSRF', 'R5 S3 the lock is exclusive', 'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)',
     'fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)'),
    ('SSRF', 'R5 S3 an external root is locked too', '        if state.external:\n            fds.append(',
     '        if False:\n            fds.append('),
    ('NRF', 'R5 S3 the node takes ownership before it builds anything',
     '        ownership = supervisor_state.own(state)', '        ownership = None'),
    # R3: the installer
    ('ILRF', "R3 the node's LaunchAgent sets the state directory",
     'extra_env={SUPERVISOR_STATE_ENV: str(state_dir)})]', 'extra_env=None)]'),
    # R1: a worktree the registry holds is never removed or made over
    ('NGRF', 'R1 maintenance is refused with any entry at the directory',
     '            if self.closed is not None or self.entries.get(k):\n                return False',
     '            if self.closed is not None:\n                return False'),
    ('NGRF', "R1 maintenance is refused with an entry's directory at, in or around it",
     '                        if (theirs == mine or theirs.startswith(',
     '                        if False and (theirs == mine or theirs.startswith('),
    ('NGRF', 'R1 the reservation fences admission',
     '            self.entries.setdefault(k, {})[token] = [self.PROVISIONAL, path]', '            pass'),
    ('NSRF', 'R1 a drop reserves the worktree first (both drop sites)',
     '        if not self.host.groups.reserve_maintenance(w["path"], token):\n            if sid not in',
     '        if False:\n            if sid not in'),
    ('NSRF', "R1 a drop's reservation ends in finally",
     '        finally:\n            self.host.groups.end_maintenance(token)\n        if outcome == "kept":',
     '        finally:\n            pass\n        if outcome == "kept":'),
    ('NSRF', 'R1 a worktree is made only where nothing is held',
     '        if not self.host.groups.reserve_maintenance(path, token):\n            raise Conflict(WORKTREE_HELD)',
     '        if False:\n            raise Conflict(WORKTREE_HELD)'),
]
