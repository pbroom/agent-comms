"""The supervisor review fixes' mutation rows are current (scripts/mutation_rows_review_fixes.py), in
tests/test_c3_3_rows.py's style. Kept apart from the files the rows run against."""
import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_review_fix_mutation_row_names_text_that_is_there_exactly_once():
    """Each row's text is in its file once (else the script calls it STALE), its mutant differs and parses, each name is
    unique, each key runs named test files that exist (never this one), and the script loads the module in its main()."""
    spec = importlib.util.spec_from_file_location("mutation_rows_review_fixes",
                                                  ROOT / "scripts" / "mutation_rows_review_fixes.py")
    rows = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rows)
    assert len({name for _, name, _, _ in rows.ROWS}) == len(rows.ROWS)
    stale = [(name, (ROOT / rows.FILES[key]).read_text().count(old)) for key, name, old, new in rows.ROWS
             if old == new or (ROOT / rows.FILES[key]).read_text().count(old) != 1]
    assert stale == [], stale
    for key, name, old, new in rows.ROWS:
        ast.parse((ROOT / rows.FILES[key]).read_text().replace(old, new, 1))
        assert rows.ONLY[key] and all((ROOT / f).is_file() for f in rows.ONLY[key]), name
        assert "tests/test_review_fixes_rows.py" not in rows.ONLY[key], name
    assert "import mutation_rows_review_fixes" in (ROOT / "scripts" / "steering-mutation-check.py").read_text()
