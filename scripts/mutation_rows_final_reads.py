"""Final reads off the runner lock (DESIGN_NOTES_FINAL_READS.md): mutation rows in steering-mutation-check.py's
style, (file key, name, the exact text, what replaces it), one row per decision; loaded in that script's `main()`
beside mutation_rows_delivery. Every row runs tests/test_final_reads.py only."""

FILES = {"FRH": "agent_comms/session_host.py", "FRN": "agent_comms/node_sessions.py",
         "FRP": "agent_comms/providers/codex.py"}
ONLY = {"FRH": ["tests/test_final_reads.py"], "FRN": ["tests/test_final_reads.py"],
        "FRP": ["tests/test_final_reads.py"]}

ROWS = [
    # where the read is made, and from what the correction is applied
    ('FRH', 'PS2 a nodes stderr log is never read in place',
     '        if self.final_reads is None:\n            try:\n                with open(',
     '        if True:\n            try:\n                with open('),
    ('FRP', 'PS2 Codex decides from its protocol and reads no stderr',
     '    start_mode_reads_stderr = False',
     '    start_mode_reads_stderr = True'),
    ('FRH', 'PS2 the fresh starts record takes the provider ids from memory',
     'ids = (dict(self._ids_mem) if self.final_reads is not None and self._ids_mem is not None\n'
     '               else self._provider_ids())',
     'ids = self._provider_ids()'),
    ('FRH', 'PS2 a text is applied only to its own process',
     '        return (s.session_id, s.gen, s.child, s.stderr_from)',
     '        return (s.session_id,)'),
    # the look and the wait, before the pass's locked section
    ('FRN', 'PS2 the loop reads ended processes stderr before its locked section',
     '            prefetch()\n',
     '            pass\n'),
    ('FRH', 'PS2 the look submits the read of an ended process',
     '            if ended:\n                fr.submit(',
     '            if False:\n                fr.submit('),
    # the bound, and the fixed pool
    ('FRH', 'PS2 a read past its bound is given up',
     '                if now >= deadline:\n                    del self.outstanding[key]',
     '                if False:\n                    del self.outstanding[key]'),
    ('FRH', 'PS2 a full pool gives a new read up at once',
     '        if len(self.running) >= self.size or not self.pool.submit(',
     '        if not self.pool.submit('),
    ('FRH', 'PS2 a result for a read already given up is dropped',
     '            if sid_deadline is None:\n                continue',
     '            if False:\n                continue'),
    # a process that ended after the look waits, fenced
    ('FRH', 'PS2 a released process without its text takes no proof',
     'lambda: not (hold is not None and hold()) and self._proved_gone(child)',
     'lambda: self._proved_gone(child)'),
    ('FRH', 'PS2 a process with members left waits for its text',
     '                if self._stderr_wait(s):\n',
     '                if False:\n'),
    ('FRH', 'PS2 while it waits its group is registered as stopping',
     '                    self.groups.stopping(s.group_token)\n                    s.final_read_wait = True',
     '                    s.final_read_wait = True'),
    # supervised settlement (its proof, stop and release untouched): its pipes read once, its correction waits
    ('FRH', 'PS2 a supervised correction that waits is remembered for its process',
     '                    s.start_mode_due = self._stderr_key(s)\n',
     '                    pass\n'),
    ('FRH', 'PS2 a supervised settlement waits while its correction does',
     'if s.start_mode_due == self._stderr_key(s) and not self._correct_start_mode(s):\n                    return',
     'if s.start_mode_due == self._stderr_key(s) and not self._correct_start_mode(s):\n                    pass'),
    ('FRH', 'PS2 nothing after a waiting settlement runs before it',
     '            if not s.sup_settled:\n                # (Final reads off the lock)',
     '            if False:\n                # (Final reads off the lock)'),
    ('FRH', 'PS2 a waiting session takes no other step',
     '        if s.final_read_wait and s.child is not None and s.stopping_since is None:\n',
     '        if False:\n'),
]
