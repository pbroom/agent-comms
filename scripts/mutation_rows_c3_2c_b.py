"""Ownership C3-2c-b's mutation rows (DESIGN_NOTES "Ownership C3-2c-b: the hub owns a supervised run's attempt
(dark)"), in steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per
decision. The script loads them in its main(). Every row runs only its own pins (`ONLY`)."""

_RUNS = ["tests/test_supervised_runs.py"]

FILES = {"N8": "agent_comms/node.py", "NR8": "agent_comms/node_runs.py"}

ONLY = {"N8": _RUNS, "NR8": _RUNS}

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
]
