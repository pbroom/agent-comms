"""Ownership C3-2c-b's mutation rows (DESIGN_NOTES "Ownership C3-2c-b: the hub owns a supervised run's attempt
(dark)"), in steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per
decision. The script loads them in its main(). Every row runs only its own pins (`ONLY`)."""

_RUNS = ["tests/test_supervised_runs.py"]
_FOUND = ["tests/test_c3_2c_b_foundations.py"]

FILES = {"N8": "agent_comms/node.py", "NR8": "agent_comms/node_runs.py",
         # the inert foundations: the version-4 record, the outbox, the hub's attempt decisions
         "SJ8": "agent_comms/shimjournal.py", "SL8": "agent_comms/shimlaunch.py", "RO8": "agent_comms/run_outbox.py",
         "RA8": "agent_comms/run_attempts.py"}

ONLY = {"N8": _RUNS, "NR8": _RUNS, "SJ8": _FOUND, "SL8": _FOUND + _RUNS, "RO8": _FOUND, "RA8": _FOUND}

ROWS = [
    # Part 0, from the independent review of #149
    ('NR8', 'C3-2c-b P0-1 a run owner thread that died is replaced (liveness, not existence)',
     '        if self.alive() or self.ended:\n            return\n        self.thread = None\n',
     '        if self.thread is not None or self.ended:\n            return\n        self.thread = None\n'),
    ('NR8', "C3-2c-b P0-1 no GO while the run owner's thread is not alive",
     '        if not node.run_owner.alive():      # (C3-2c-b, P0-1',
     '        if node.run_owner.thread is None:      # (C3-2c-b, P0-1'),
    ('NR8', "C3-2c-b P0-2 a step after the launch's return never reaches main's failure handler",
     '    try:\n        step()\n        return\n    except Exception as e:',
     '    try:\n        step()\n        return\n    except ZeroDivisionError as e:'),
    ('N8', "C3-2c-b P0-3 the shutdown's grace waits for a supervised attempt",
     '        return (any((l.sup.state != node_runs.RELEASED) if l.sup is not None else l.child.poll() is None',
     '        return (any((False) if l.sup is not None else l.child.poll() is None'),
    # the version-4 record (B4)
    ('SJ8', 'C3-2c-b a version-3 record never carries a hub attempt',
     '        want = {"run_id", "attempt"} | ({"hub_attempt"} if version == HUB_RECORD_VERSION else set())',
     '        want = {"run_id", "attempt"} | ({"hub_attempt"} if "hub_attempt" in owner else set())'),
    ('SJ8', "C3-2c-b a version-4 record's hub attempt is well-formed",
     '            if not is_attempt_id(owner["hub_attempt"]):', '            if False:'),
    ('SL8', "C3-2c-b a hub attempt is a run's and well-formed, or the launch refuses",
     '    if hub_attempt is not None and (run is None or not shimjournal.is_attempt_id(hub_attempt)):',
     '    if False:'),
    ('SL8', 'C3-2c-b a launch given a hub attempt commits it in a version-4 record',
     '        if hub_attempt is not None:     # (C3-2c-b: the hub\'s attempt beside the run, version 4)',
     '        if False:     # (C3-2c-b: the hub\'s attempt beside the run, version 4)'),
    # the outbox (B7, B8, B9)
    ('RO8', 'C3-2c-b a prepared disposition is never taken as sent',
     '        if old is not None and old.phase == PREPARED:\n            raise ValueError("a prepared disposition was never sent")',
     '        if False:\n            raise ValueError("a prepared disposition was never sent")'),
    ('RO8', 'C3-2c-b prepare is idempotent and never regresses a sendable disposition',
     '        if old is not None:\n            if old.launch_id != d.launch_id',
     '        if False:\n            if old.launch_id != d.launch_id'),
    ('RO8', 'C3-2c-b a restart keeps a disposition prepared while its record is in the journal',
     '                    gone = journal.get(d.launch_id) is None', '                    gone = True'),
    ('RO8', "C3-2c-b a restart syncs the journal's directory before a disposition is sendable",
     '                        journal.remove(d.launch_id, unlink=False)\n', ''),
    ('RO8', 'C3-2c-b a refused disposition stays visible',
     '        new = Disposition(**(asdict(old) | {"phase": REFUSED, "refused_status": int(status)}))\n'
     '        self._store(new)',
     '        new = Disposition(**(asdict(old) | {"phase": REFUSED, "refused_status": int(status)}))\n'
     '        os.unlink(self._path(hub_attempt))'),
    ('RO8', 'C3-2c-b an unreadable outbox entry is kept and said',
     '            except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:\n                what',
     '            except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:\n'
     '                os.unlink(os.path.join(self.directory, name))\n                what'),
    # the hub's attempt decisions (B2, B9, item 3)
    ('RA8', 'C3-2c-b a report naming another attempt is stale, before the terminal shortcut',
     '    if attempt != r["attempt"]:\n        return r, STALE\n    if released(r) or r.get("state") == "ended":\n'
     '        return r, None',
     '    if released(r) or r.get("state") == "ended":\n        return r, None\n    if attempt != r["attempt"]:\n'
     '        return r, STALE'),
    ('RA8', 'C3-2c-b a duplicate terminal report or a late hold never regresses a release',
     '    if released(r) or r.get("state") == "ended":\n        return r, None          # (a duplicate',
     '    if False:\n        return r, None          # (a duplicate'),
    ('RA8', 'C3-2c-b silence never ends a supervised run',
     '    return isinstance(r, dict) and not supervised(r)', '    return isinstance(r, dict)'),
    ('RA8', 'C3-2c-b a supervised run settles only once its attempt is released',
     '        return released(r) and r.get("state") == "ended"', '        return r.get("state") == "ended"'),
    ('RA8', 'C3-2c-b a stop of a supervised run is an intent, never an end',
     '    return dict(r) | {"stop": how, "updated_at": now}, None',
     '    return dict(r) | {"stop": how, "state": "ended", "updated_at": now}, None'),
    ('RA8', 'C3-2c-b a stop naming another attempt is stale',
     '    if attempt is not None and attempt != r.get("attempt"):\n        return None, STALE',
     '    if False:\n        return None, STALE'),
    ('RA8', 'C3-2c-b a confirmed no-GO is released as stopped before start',
     '"stopped before start" if go is False else None', 'None'),
]
