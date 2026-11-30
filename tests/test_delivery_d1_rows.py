"""Delivery D1's mutation rows are current. Kept apart from tests/test_delivery_d1.py, the file the rows run against:
there it would fail under every mutant (the row's text is gone) and catch them all for nothing."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_d1_mutation_row_names_text_that_is_there_exactly_once():
    """scripts/mutation_rows_delivery.py: each row's text is in its file once (else the script calls it STALE), each
    name is unique, and the script loads the module in its main()."""
    spec = importlib.util.spec_from_file_location("mutation_rows_delivery", ROOT / "scripts" / "mutation_rows_delivery.py")
    rows = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rows)
    assert len({name for _, name, _, _ in rows.ROWS}) == len(rows.ROWS)
    for key, name, old, new in rows.ROWS:
        assert old != new and (ROOT / rows.FILES[key]).read_text().count(old) == 1, name
        # (D3) each key runs named test files that exist, never this one
        assert rows.ONLY[key] and all((ROOT / f).is_file() for f in rows.ONLY[key]), name
        assert "tests/test_delivery_d1_rows.py" not in rows.ONLY[key], name
    assert "import mutation_rows_delivery" in (ROOT / "scripts" / "steering-mutation-check.py").read_text()
