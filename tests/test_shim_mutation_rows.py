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
NEXT = [r for r in check.ROWS if ("C3-2b-2" in r[1] or "C3-2b-3" in r[1]) and r not in MINE]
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
    # (21 in B; review round 1: R1 one, R2 two, R3 two; review round 2: R5 one; round 3: S1, S2 two, N1, N3)
    assert len(mine_b) == 32, sorted(r[1] for r in mine_b)


def test_c3_2b3b_rows_exist():
    """(C3-2b-3b) This PR's rows: Part 0 (N2, N4); the view, the proof phase and the three facts are added below them."""
    names = [r[1] for r in check.ROWS if r[1].startswith("C3-2b-3b ")]
    assert len(names) == len(set(names)) and len([n for n in names if "P0." in n]) == 2, names
    assert len([n for n in names if n.startswith(("C3-2b-3b A ", "C3-2b-3b B ", "C3-2b-3b C "))]) == 11, names
    # (review round 1: R1 three, R2 two, R3 four, D one; decision 1: four more under R2; review round 2: R5, R6;
    # review round 3: R7; its addendum: R8 three)
    assert len([n for n in names if n.startswith(("C3-2b-3b R", "C3-2b-3b D "))]) == 20, names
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


@pytest.mark.parametrize("row", MINE + NEXT + TOUCHED + TRUST, ids=[r[1] for r in MINE + NEXT + TOUCHED + TRUST])
def test_each_anchor_occurs_once_and_its_mutant_parses(row):
    key, name, old, new = row
    text = (ROOT / check.FILES[key]).read_text()
    assert text.count(old) == 1, (name, text.count(old))
    assert new != old
    ast.parse(text.replace(old, new, 1))
