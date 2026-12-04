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
    ('N7', "C3-2c-a with the seam unset a run is main's spawn",     # (re-anchored for C3-2c-b-2: marked runs only)
     '            if hub_attempt is not None:\n                # (C3-2c-a) THE seam',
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
     # (re-anchored for C3-2c-b-2: a supervised run is also never said so for being marked; both guards dropped)
     'and local is None and not self._sup_owns(rid) and not marked:', 'and local is None:'),
    # clocks
    # (re-anchored for Sol's review of 859f45b: the deadlines' block and `_command`'s `want`; the same mutants)
    ('NR7', "C3-2c-a the timeout is the owner's, whatever the hub call does",
     '            if now - sr.started >= sr.timeout:', '            if False:'),
    ('NR7', "C3-2c-a lost hub contact is the owner's to act on",
     '            elif self.node.lost_contact(now):', '            elif False:'),
    ('NR7', "C3-2c-a TERM, then KILL asked once the node's grace has passed",
     '        if not sr.kill_queued and (want == "kill" or now - sr.term_at >= sr.grace):',
     '        if not sr.kill_queued and want == "kill":'),
    ('NR7', 'C3-2c-a backpressure is asked again, never taken as queued',
     '            if got == shimchild.QUEUED:\n                sr.term_queued, sr.term_at = True, now',
     '            if got in (shimchild.QUEUED, shimchild.PENDING):\n                sr.term_queued, sr.term_at = True, now'),
    # proof before release
    ('NR7', 'C3-2c-a a leader exit with a survivor starts cleanup by command',
     '            elif leader is not None and status is None:\n                sr.ask(',
     '            elif False:\n                sr.ask('),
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
     # (re-anchored for Sol's finding 3: the contact half of the GO boundary's check)
     # (re-anchored again for Sol's review of 6120165, finding 1: the uncertain answer is recorded)
     '        if node.lost_contact(node.clock()):\n            uncertain.append("no hub contact")\n            return False',
     '        if False:\n            uncertain.append("no hub contact")\n            return False'),
    ('NR7', "C3-2c-a the run log is the CLI's merged output at main's path",
     '            stderr_log=str(node.log_dir / f"{rid}.log"),', '            stderr_log=str(node.log_dir / f"{rid}.out"),'),
    # shutdown and parked ownership
    ('N7', 'C3-2c-a the shutdown waits for a parked attempt too',
     '                rid for rid, sr in self.sup_parked.items() if sr.state != node_runs.RELEASED]    # (C3-2c-a)',
     '                rid for rid, sr in {}.items() if sr.state != node_runs.RELEASED]    # (C3-2c-a)'),
    # Sol's review of 859f45b
    ('NR7', 'Sol 1 the run owner leaves an attempt alone until it is handed over',
     '        if sr.accepting or sr.state == RELEASED or sr.final:', '        if sr.state == RELEASED or sr.final:'),
    ('NR7', "Sol 2 a stop request is checked and written under the attempt's lock",
     '        with self._lock:\n            if how == "kill":', '        if True:\n            if how == "kill":'),
    ('NR7', 'Sol 3 the GO boundary reads the assignment again',     # (re-anchored for C3-2c-b-2: the exact attempt)
     '        return (len(mine) == 1 and mine[0].get("state") == "assigned" and not mine[0].get("stop")\n'
     '                and hub_attempt_of(mine[0]) == attempt)',
     '        return True'),
    ('N7', "Sol 3 an owned attempt's stopped assignment is reported at its release, not before",
     '                        if not self._sup_owns(rid):     # (C3-2c-a', '                        if True:     # (C3-2c-a'),
    ('NR7', 'Sol 4 an unproved stop is held, visibly, at its bound',
     '        if sr.state == STOPPING and sr.since is not None and now - sr.since >= sr.bound:', '        if False:'),
    ('NR7', 'Sol 4 a proof worker is outstanding only once started',
     '        try:\n            job.start()', '        sr.job = job\n        try:\n            job.start()'),
    ('NR7', 'Sol 5 an admission race after the commit waits, unreported',
     '            if sr.retry:\n                # (finding 5) no report', '            if False:\n                # (finding 5) no report'),
    ('NR7', "Sol 5 the refused attempt's empty run log is removed",
     '                _remove_empty_log(node.log_dir / f"{sr.run_id}.log")\n', ''),
    ('NR7', 'Sol 5 a genuine failure after the commit is parked and reported after its release',
     '        if left:        # (b): committed and fenced', '        if False:        # (b): committed and fenced'),
    ('NR7', 'Sol 6 the running report carries no pid',     # (re-anchored for Sol's review of 6120165, finding 5; C3-2c-b-2)
     '    ack = _post(node, rid, {"state": "running", "pid": None, "attempt": sr.hub_attempt})',
     '    ack = _post(node, rid, {"state": "running", "pid": la.handle.cli_pid, "attempt": sr.hub_attempt})'),
    ('NR7', "Sol 7 the step's log line carries the exception's facts only",
     '                            sr.run_id, hostlog.facts(e))', '                            sr.run_id, e)'),
    # Sol's review of 6120165
    ('NR7', 'Sol 6120165 1 GO kept closed without the hub\'s word waits, never reported',
     '    if la.outcome == shimlaunch.REFUSED_AFTER_COMMIT or (la.outcome == shimlaunch.WITHDRAWN and uncertain):',
     '    if la.outcome == shimlaunch.REFUSED_AFTER_COMMIT:'),
    ('NR7', 'Sol 6120165 2 an owner that cannot start is not kept, and its start never raises',
     '        except Exception as e:\n            log.warning("the run owner could not be started (%s); the next pass '
     'tries again", hostlog.facts(e))\n            return\n',
     '        except Exception as e:\n            self.thread = t\n            raise\n'),
    ('NR7', 'Sol 6120165 2 every pass starts the owner again while it owns attempts',
     '    if node.sup_snapshot:\n        node.run_owner.start()', '    if False:\n        node.run_owner.start()'),
    ('N7', 'Sol 6120165 3 the attempts are read from the one published snapshot',
     '        return list(self.sup_snapshot)',
     '        return [l.sup for l in list(self.running.values()) if l.sup is not None] + list(self.sup_parked.values())'),
    ('NR7', 'Sol 6120165 4 no proof work after a terminal transition',
     '            if sr.state == RELEASED or sr.final:\n                return      # (Sol\'s review of 6120165, finding 4',
     '            if False:\n                return      # (Sol\'s review of 6120165, finding 4'),
    ('NR7', 'Sol 6120165 5 the running report is said by type only',
     '    ack = _post(node, rid, {"state": "running", "pid": None, "attempt": sr.hub_attempt})',
     '    ack = node._report(rid, "running", pid=None, attempt=sr.hub_attempt)'),
    # Sol's review of b61c43c
    ('NR7', 'Sol b61c43c 1 no GO without a running run owner',    # (re-anchored for C3-2c-b P0-1: liveness)
     '        if not node.run_owner.alive():      # (C3-2c-b, P0-1: a thread that died is no owner)\n'
     '            uncertain.append("the run owner could not be started")',
     '        if False:      # (C3-2c-b, P0-1: a thread that died is no owner)\n'
     '            uncertain.append("the run owner could not be started")'),
    # (re-anchored for Sol's approval of ae066d3: the guard is now three, one row each)
    ('NR7', "Sol b61c43c 2 only a well-formed listing is the hub's word (this run's entry)",
     '        if len(mine) > 1 or (mine and not isinstance(mine[0].get("state"), str)):\n'
     '            uncertain.append("the hub\'s listing was not well-formed (this run\'s entry)")\n            return False',
     '        if False:\n'
     '            uncertain.append("the hub\'s listing was not well-formed (this run\'s entry)")\n            return False'),
    ('NR7', "Sol ae066d3 2 only a well-formed listing is the hub's word (its shape)",
     '        if not isinstance(runs, list):\n            uncertain.append(',
     '        if False:\n            uncertain.append('),
    ('NR7', "Sol ae066d3 1 only a well-formed listing is the hub's word (every entry's run id)",
     '        if not all(isinstance(x, dict) and isinstance(x.get("run_id"), str) for x in runs):',
     '        if False:'),
]
