"""Ownership C3-2b-1: the mutation script's rows for this PR (scripts/steering-mutation-check.py) are well-formed on this
tree: each anchor occurs EXACTLY once in its file (the script reports a row STALE otherwise), each mutant differs from
the original and still parses (else the script reports it BROKEN), and every file key has its tests. The script itself
runs each mutant against its tests (the orchestrator runs it); this only checks the rows can run."""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("steering_mutation_check", ROOT / "scripts" / "steering-mutation-check.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

MINE = [r for r in check.ROWS if "C3-2b-1" in r[1]]
# (Ownership C3-2b-2, C3-2b-3) The later PRs' own rows: their Parts 0 ("P0.") and the wiring
NEXT = [r for r in check.ROWS if ("C3-2b-2" in r[1] or "C3-2b-3" in r[1] or "C3-2b-4" in r[1]) and r not in MINE]
# Rows anchored on text in the files these PRs change: they must not have gone stale with them
TOUCHED = [r for r in check.ROWS if r[0] in ("G", "N", "GS", "SC", "H", "NS", "D") and r not in MINE and r not in NEXT]
# (The supervisor's trust boundary) its rows: the cheap checks (TR), their one call (SLT), the bootstrap (SCT)
TRUST = [r for r in check.ROWS if r[1].startswith("TRUST ")]


def test_this_prs_rows_exist():
    names = {r[1] for r in MINE}
    # (19 new and 3 re-anchored at first; review round 1: 1 removed, 16 new, 6 re-anchored, one of them a C1 row;
    # review round 2: 6 new, 3 re-anchored; review round 3: 3 new, 2 re-anchored; C3-2b-3 Part 0.d: "an interrupt
    # after the hand-over is parked again" removed with the re-park it mutated)
    assert len(MINE) == len(names) == 46, sorted(names)
    assert len([r for r in MINE if "C3-2b-1 r1" in r[1]]) == 21, sorted(names)
    assert len([r for r in MINE if "C3-2b-1 r2" in r[1]]) == 9, sorted(names)
    assert len([r for r in MINE if "C3-2b-1 r3" in r[1]]) == 5, sorted(names)
    for key in ("SJ", "SL", "GR", "NR", "SH", "SHL"):
        assert key in check.FILES and key in check.ONLY and all((ROOT / t).exists() for t in check.ONLY[key])


def test_the_next_prs_rows_exist():
    """(C3-2b-2) Part 0's rows: one per decision (0.1 twice, 0.2 three times, 0.3, 0.4, 0.5 twice)."""
    names = {r[1] for r in NEXT}
    assert len(NEXT) == len(names), sorted(names)
    assert len([r for r in NEXT if "C3-2b-2 P0." in r[1]]) == 9, sorted(names)
    # (C3-2b-3) Part 0's rows: a, b twice; and B's (the two-phase start), each run against its own tests
    assert len([r for r in NEXT if "C3-2b-3 P0." in r[1]]) == 3, sorted(names)
    mine_b = [r for r in NEXT if r[1].startswith("C3-2b-3 ") and "P0." not in r[1]]
    # (21 in B; review round 1: R1 one, R2 two, R3 two; review round 2: R5 one; round 3: S1, S2 two, N1, N3;
    # C3-2b-4b-2: the two "fail closed" shutdown rows retired with the refusals they mutated)
    assert len(mine_b) == 30, sorted(r[1] for r in mine_b)


def test_c3_2b3b_rows_exist():
    """(C3-2b-3b) This PR's rows: Part 0 (N2, N4); the view, the proof phase and the three facts are added below them."""
    names = [r[1] for r in check.ROWS if r[1].startswith("C3-2b-3b ")]
    assert len(names) == len(set(names)) and len([n for n in names if "P0." in n]) == 2, names
    assert len([n for n in names if n.startswith(("C3-2b-3b A ", "C3-2b-3b B ", "C3-2b-3b C "))]) == 11, names
    # (review round 1: R1 three, R2 two, R3 four, D one; decision 1: four more under R2; review round 2: R5, R6;
    # review round 3: R7; its addendum: R8 three; C3-2b-4a review round 1: one retired, an equivalent mutant now;
    # C3-2b-4b-1: D's "refused only while the supervised CLI runs" retired with its dead clause; C3-2b-6: R8's "the
    # watchdog's steer deadlines serve every other session before a refusal" retired, no steering route refusing a
    # supervised session any more; and R8's "no steer slot for a supervised session" retired with its guard, Q4)
    assert len([n for n in names if n.startswith(("C3-2b-3b R", "C3-2b-3b D "))]) == 16, names
    assert len([n for n in names if n.startswith(("C3-2b-3b N5 ", "C3-2b-3b N6 "))]) == 3, names
    for key in ("HSF", "NSF", "SCV"):
        assert key in check.FILES and "tests/test_supervised_facts.py" in check.ONLY[key]
    for key in ("HSV", "NSV", "SLV"):
        assert key in check.FILES and check.ONLY[key] == ["tests/test_supervised_launch.py"]


def test_the_trust_boundary_rows_exist():
    """(The supervisor's trust boundary) 19 on the checks (B1 eleven: review round 1, R1, replaced the first three
    with nine; B2 eight: review round 3, R5, the eighth), 2 on their one call, 8 on the bootstrap and the launch
    command (B5; review round 2, R3: no bytecode cache; review round 3, R5: two replace the shim-origin row; review
    round 4, S2: the exact-loader clause); each file key runs exactly the one test file that pins them."""
    names = [r[1] for r in TRUST]
    # (review round 5, the independent review: V1 two, V2 one, V3 one)
    assert len(names) == len(set(names)) == 34, names
    assert sorted({r[0] for r in TRUST}) == ["SCT", "SLT", "TR"]
    assert [len([r for r in TRUST if r[0] == k]) for k in ("TR", "SLT", "SCT")] == [22, 2, 10]
    assert len([n for n in names if n.startswith("TRUST B1 R1 ")]) == 9, names
    for key in ("TR", "SLT", "SCT"):
        assert check.ONLY[key] == ["tests/test_shim_trust.py"] and (ROOT / check.ONLY[key][0]).exists()


def test_c3_2b4a_rows_exist():
    """(C3-2b-4a) This PR's rows: L1 three, L2 one, L3 one, L4 six, L5 three, L6 one; each on a key that runs the
    supervised facts tests."""
    rows = [r for r in check.ROWS if r[1].startswith("C3-2b-4a ")]
    names = [r[1] for r in rows]
    # (review round 1: 13 new, "r1 ": R1 three, R2 seven, R3 one, the expiry's lane one, the handshake expiry one;
    # 3 of the 15 re-anchored)
    # (review round 2: 2 new, "r2 ": R4, R5; 3 re-anchored)
    # (C3-2b-6, Q4: L2's one row retired with its filter: a supervised session advertises what its CLI says)
    assert len(names) == len(set(names)) == 29, names
    for prefix, n in (("L1 ", 3), ("L2 ", 0), ("L3 ", 1), ("L4 ", 6), ("L5 ", 3), ("L6 ", 1), ("r1 ", 13), ("r2 ", 2)):
        assert len([x for x in names if x.startswith("C3-2b-4a " + prefix)]) == n, (prefix, names)
    assert all("tests/test_supervised_facts.py" in check.ONLY[r[0]] for r in rows)
    for key in ("SLF", "GF"):
        assert check.FILES[key] in ("agent_comms/shimlaunch.py", "agent_comms/node_groups.py")
        assert check.ONLY[key] == ["tests/test_supervised_facts.py", "tests/test_supervised_launch.py"]


def test_c3_2b4b1_rows_exist():
    """(C3-2b-4b-1) This PR's rows: Part 0 (P1 one, P2 three, P3 four) and Part 1 (S1 five, S2 six, S3 two, S4 one, S5 two); each on a key that runs the supervised facts
    tests."""
    rows = [r for r in check.ROWS if r[1].startswith("C3-2b-4b-1 ")]
    names = [r[1] for r in rows]
    assert len(names) == len(set(names)), names
    # (C3-2b-4c, Q2: P2's "a proof taken but not yet applied counts as proved" retired, its clause defence in depth)
    for prefix, n in (("P1 ", 1), ("P2 ", 2), ("P3(a) ", 2), ("P3(b) ", 1), ("P3(d) ", 1),
                      ("S1 ", 5), ("S2 ", 6), ("S3 ", 2), ("S4 ", 1), ("S5 ", 2), ("rv", 12)):
        assert len([x for x in names if x.startswith("C3-2b-4b-1 " + prefix)]) == n, (prefix, names)
    assert all("tests/test_supervised_facts.py" in check.ONLY[r[0]] for r in rows)


def test_c3_2b4b2_rows_exist():
    """(C3-2b-4b-2) The node's shutdown with supervised sessions: 7 on the runner's steps (NSF), 10 on the host's (HSF);
    each runs the supervised facts tests. (`_going`'s supervised `return False` has no row: an equivalent mutant.)"""
    rows = [r for r in check.ROWS if r[1].startswith("C3-2b-4b-2 ")]
    names = [r[1] for r in rows]
    # (Sol's review, finding 1: three new rows, "r1 F1 ", and one re-anchored; finding 2: one, "r1 F2 "; finding 3:
    # two, "r1 F3 ", one of them on node.py's grace wait, key NF; review 2: finding 1 one, "r2 F1 ", finding 2 two,
    # "r2 F2 "; review 3: finding 1 three, "r3 F1 ", finding 2 one, "r3 F2 "; review 4: finding 1 one, "r4 F1 ",
    # finding 2 three, "r4 F2 "; the PR's review: two, "pr ", on node.py's post-KILL window, key NF; C3-2b-4c Q2: one
    # retired, "H3 a completed release is carried ...", with the carry it mutated)
    assert len(names) == len(set(names)) == 35, names
    assert [len([r for r in rows if r[0] == k]) for k in ("NSF", "HSF", "NF")] == [7, 25, 3], names
    assert len([n for n in names if n.startswith("C3-2b-4b-2 pr ")]) == 2, names
    for prefix, n in (("r1 F1 ", 3), ("r1 F2 ", 1), ("r1 F3 ", 2), ("r2 F1 ", 1), ("r2 F2 ", 2), ("r3 F1 ", 3),
                      ("r3 F2 ", 1), ("r4 F1 ", 1), ("r4 F2 ", 3)):
        assert len([x for x in names if x.startswith("C3-2b-4b-2 " + prefix)]) == n, (prefix, names)
    assert all("tests/test_supervised_facts.py" in check.ONLY[r[0]] for r in rows)


def test_c3_2b4c_rows_exist():
    """(C3-2b-4c) The supervisor-only items before the switch: Q1 two rows, Q2 nine; each on a key that runs the
    supervised facts tests. (PS1) Q1's "the natural exit is settled before the cleanup stop" is retired: its call order
    is now implied by `_sup_cleanup`'s `sup_settled` guard, which has its own row (DESIGN_NOTES, PS1)."""
    rows = [r for r in check.ROWS if r[1].startswith("C3-2b-4c ")]
    names = [r[1] for r in rows]
    assert len(names) == len(set(names)), names
    assert len([n for n in names if n.startswith("C3-2b-4c Q1 ")]) == 1, names
    assert not any("the natural exit is settled before the cleanup stop" in n for n in names)
    assert any(r[1] == "PS1 third review the Q1 cleanup stop waits for the settlement" for r in check.ROWS)
    assert len([n for n in names if n.startswith("C3-2b-4c Q2 ")]) == 9, names
    assert all("tests/test_supervised_facts.py" in check.ONLY[r[0]] for r in rows)


@pytest.mark.parametrize("row", MINE + NEXT + TOUCHED + TRUST, ids=[r[1] for r in MINE + NEXT + TOUCHED + TRUST])
def test_each_anchor_occurs_once_and_its_mutant_parses(row):
    key, name, old, new = row
    text = (ROOT / check.FILES[key]).read_text()
    assert text.count(old) == 1, (name, text.count(old))
    assert new != old
    ast.parse(text.replace(old, new, 1))
