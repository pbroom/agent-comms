"""Account pools' balancing policy mutation rows are current (scripts/mutation_rows_account_pools.py), as
tests/test_c3_2c_c_rows.py checks C3-2c-c's. Kept apart from the files the rows run against."""
import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_account_pools_mutation_row_names_text_that_is_there_exactly_once():
    spec = importlib.util.spec_from_file_location("mutation_rows_account_pools",
                                                  ROOT / "scripts" / "mutation_rows_account_pools.py")
    rows = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rows)
    assert len({name for _, name, _, _ in rows.ROWS}) == len(rows.ROWS)
    stale = [(name, (ROOT / rows.FILES[key]).read_text().count(old)) for key, name, old, new in rows.ROWS
             if old == new or (ROOT / rows.FILES[key]).read_text().count(old) != 1]
    assert stale == [], stale
    for key, name, old, new in rows.ROWS:
        ast.parse((ROOT / rows.FILES[key]).read_text().replace(old, new, 1))
        assert rows.ONLY[key] and all((ROOT / f).is_file() for f in rows.ONLY[key]), name
        assert "tests/test_account_pools_rows.py" not in rows.ONLY[key], name
    assert "import mutation_rows_account_pools" in (ROOT / "scripts" / "steering-mutation-check.py").read_text()
