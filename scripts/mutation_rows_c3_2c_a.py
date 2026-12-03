"""Ownership C3-2c-a's mutation rows (DESIGN_NOTES "Ownership C3-2c-a: a supervised dispatched run on the node
(dark)"), in steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per
decision. The script loads them in its main(). Every row runs only its own pins (`ONLY`)."""

_RUNS = ["tests/test_supervised_runs.py"]

FILES = {"SC7": "agent_comms/shimchild.py", "CL7": "agent_comms/cli.py", "ND7": "agent_comms/nodes.py",
         # Part 1: the supervised dispatched run, each row against the PR's own pins
         "N7": "agent_comms/node.py", "NR7": "agent_comms/node_runs.py", "SJ7": "agent_comms/shimjournal.py",
         "SL7": "agent_comms/shimlaunch.py", "SR7": "agent_comms/shimrestore.py", "NL7": "agent_comms/node_release.py"}

ONLY = {"SC7": ["tests/test_switch_followups.py"], "CL7": ["tests/test_shim_held.py"],
        "ND7": ["tests/test_supervisor_switch.py"], "N7": _RUNS, "NR7": _RUNS, "SJ7": _RUNS, "SL7": _RUNS,
        "SR7": _RUNS, "NL7": _RUNS}

ROWS = [
    # Part 0, from the review of #148
    ('SC7', 'C3-2c-a P0-1 the expected exits are exactly the proof-bearing ones',
     'EXPECTED_EXITS = frozenset(status for status, _outcome in PROOF_PAIRS)',
     'EXPECTED_EXITS = frozenset(status for status, _outcome in PROOF_PAIRS) | {1, 4, 5}'),
    ('CL7', 'C3-2c-a P0-2 an empty AGENT_COMMS_HOME is not said unset',
     '              else "AGENT_COMMS_HOME is set but empty: the current directory" if "AGENT_COMMS_HOME" in os.environ\n',
     ''),
    ('ND7', 'C3-2c-a P0-3 the cleaner stops once 300 are kept',
     '            if len(kept) == REFUSAL_LIMIT:\n                break\n    return "".join(kept)',
     '            pass\n    return "".join(kept)[:REFUSAL_LIMIT]'),
    ('ND7', 'C3-2c-a P0-3 the cleaner never looks past its budget',
     '    for c in text[:REFUSAL_SCAN]:', '    for c in text:'),
    # Part 1: the seam stays dark
    ('N7', 'C3-2c-a no production construction point sets the seam',
     '        node = Node(client, config, log_dir, state=state)\n',
     '        node = Node(client, config, log_dir, state=state, supervised_runs=node_runs.RunSupervision())\n'),
    ('N7', "C3-2c-a with the seam unset a run is main's spawn",
     '            if self.run_sup is not None:\n                # (C3-2c-a) THE seam',
     '            if True:\n                # (C3-2c-a) THE seam'),
    # identity
    ('SL7', "C3-2c-a the record names the run's attempt",
     '                            **({} if run is None else {"run": run, "version": shimjournal.RUN_RECORD_VERSION}))',
     '                            **{})'),
    ('SJ7', 'C3-2c-a a record never names both a session and a run',
     '        if session is not None:\n            raise bad("it names both a session and a run")',
     '        if False:\n            raise bad("it names both a session and a run")'),
    ('SR7', "C3-2c-a the restore view names a run's attempt",
     '                | ({"run": r.run} if r.run is not None else {})\n', ''),
    ('NL7', "C3-2c-a board node-held's view names the run",
     '                                                | ({"run": h["run"]} if isinstance(h.get("run"), str) else {})\n',
     ''),
    # no number
    ('N7', 'C3-2c-a a stop of a supervised run is only asked of its owner',
     '        if local.sup is not None:\n            # (C3-2c-a) a supervised attempt: only ASKED',
     '        if False:\n            # (C3-2c-a) a supervised attempt: only ASKED'),
    ('N7', "C3-2c-a a supervised run's pid never enters the legacy state",
     '                for rid, l in self.running.items() if l.sup is None}', '                for rid, l in self.running.items()}'),
    ('N7', 'C3-2c-a a held or owed attempt is never said ended for want of a local child',
     'and local is None and not self._sup_owns(rid):', 'and local is None:'),
    # clocks
    ('NR7', "C3-2c-a the timeout is the owner's, whatever the hub call does",
     '                if now - sr.started >= sr.timeout:', '                if False:'),
    ('NR7', "C3-2c-a lost hub contact is the owner's to act on",
     '                elif self.node.lost_contact(now):', '                elif False:'),
    ('NR7', "C3-2c-a TERM, then KILL asked once the node's grace has passed",
     '        if not sr.kill_queued and (sr.want == "kill" or now - sr.term_at >= sr.grace):',
     '        if not sr.kill_queued and sr.want == "kill":'),
    ('NR7', 'C3-2c-a backpressure is asked again, never taken as queued',
     '            if got == shimchild.QUEUED:\n                sr.term_queued, sr.term_at = True, now',
     '            if got in (shimchild.QUEUED, shimchild.PENDING):\n                sr.term_queued, sr.term_at = True, now'),
    # proof before release
    ('NR7', 'C3-2c-a a leader exit with a survivor starts cleanup by command',
     '                elif leader is not None and status is None:\n                    sr.ask(',
     '                elif False:\n                    sr.ask('),
    ('NR7', 'C3-2c-a the checkout is fenced before any command and until the proof',
     '                if self.node.groups.try_stopping(la.token) == node_groups.Groups.BUSY:',
     '                if self.node.groups.state(la.token) == node_groups.Groups.BUSY:'),
    ('NR7', "C3-2c-a the release (and so the report) waits for the fence's lift",
     '            sr.lift_owed = True     # (the record durably gone',
     '            self._released(sr)     # (the record durably gone'),
    ('NR7', 'C3-2c-a a failed record removal releases nothing',
     '        elif kind == "answer" and answer in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED):',
     '        elif kind == "answer" and answer in (shimlaunch.RELEASED, shimlaunch.ALREADY_RELEASED, shimlaunch.KEPT):'),
    ('NR7', 'C3-2c-a a launch withdrawn at the GO boundary starts no CLI',
     '            proceed=lambda _la: not node.lost_contact(node.clock()))', '            proceed=None)'),
    ('NR7', "C3-2c-a the run log is the CLI's merged output at main's path",
     '            stderr_log=str(node.log_dir / f"{rid}.log"),', '            stderr_log=str(node.log_dir / f"{rid}.out"),'),
    # shutdown and parked ownership
    ('N7', 'C3-2c-a the shutdown waits for a parked attempt too',
     '                rid for rid, sr in self.sup_parked.items() if sr.state != node_runs.RELEASED]    # (C3-2c-a)',
     '                rid for rid, sr in {}.items() if sr.state != node_runs.RELEASED]    # (C3-2c-a)'),
]
