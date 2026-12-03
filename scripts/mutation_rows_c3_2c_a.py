"""Ownership C3-2c-a's mutation rows (DESIGN_NOTES "Ownership C3-2c-a: a supervised dispatched run on the node
(dark)"), in steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per
decision. The script loads them in its main(). Every row runs only its own pins (`ONLY`)."""

FILES = {"SC7": "agent_comms/shimchild.py", "CL7": "agent_comms/cli.py", "ND7": "agent_comms/nodes.py"}

ONLY = {"SC7": ["tests/test_switch_followups.py"], "CL7": ["tests/test_shim_held.py"],
        "ND7": ["tests/test_supervisor_switch.py"]}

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
]
