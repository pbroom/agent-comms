"""(Delivery end to end, round 2, nit b) The final-reads mutation rows are current: scripts/mutation_rows_final_reads.py,
in the style of tests/test_delivery_d1_rows.py and tests/test_c3_3_rows.py. Each row's anchor occurs EXACTLY once in
its file (the mutation script reports a row STALE otherwise; text added elsewhere can make an older anchor match
twice), each mutant differs and still parses, each name is unique, each key runs test files that exist, and the
mutation script loads the module. The script itself runs the mutants (the orchestrator runs it)."""
import ast
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("mutation_rows_final_reads",
                                               ROOT / "scripts" / "mutation_rows_final_reads.py")
rows = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rows)


def test_the_final_reads_rows_are_named_once_and_loaded():
    assert rows.ROWS and len({name for _, name, _, _ in rows.ROWS}) == len(rows.ROWS)
    assert "import mutation_rows_final_reads" in (ROOT / "scripts" / "steering-mutation-check.py").read_text()
    for key in {r[0] for r in rows.ROWS}:
        assert rows.ONLY[key] and all((ROOT / f).is_file() for f in rows.ONLY[key]), key
        assert "tests/test_final_reads_rows.py" not in rows.ONLY[key], key


@pytest.mark.parametrize("row", rows.ROWS, ids=[r[1] for r in rows.ROWS])
def test_each_final_reads_anchor_occurs_once_and_its_mutant_parses(row):
    key, name, old, new = row
    text = (ROOT / rows.FILES[key]).read_text()
    assert text.count(old) == 1, (name, text.count(old))
    assert new != old
    ast.parse(text.replace(old, new, 1))
