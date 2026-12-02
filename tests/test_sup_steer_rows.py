"""Supervised steering's mutation rows are current (scripts/mutation_rows_sup_steer.py), in
tests/test_review_fixes_rows.py's style. Kept apart from the files the rows run against."""
import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_sup_steer_mutation_row_names_text_that_is_there_exactly_once():
    """Each row's text is in its file once (else the script calls it STALE), its mutant differs and parses, each name is
    unique (here and against every other row module the script loads), each key is this module's own and runs named
    test files that exist (never this one), and the script loads the module in its main()."""
    rows = _load("mutation_rows_sup_steer")
    names = [name for _, name, _, _ in rows.ROWS]
    assert len(set(names)) == len(names)
    stale = [(name, (ROOT / rows.FILES[key]).read_text().count(old)) for key, name, old, new in rows.ROWS
             if old == new or (ROOT / rows.FILES[key]).read_text().count(old) != 1]
    assert stale == [], stale
    for key, name, old, new in rows.ROWS:
        ast.parse((ROOT / rows.FILES[key]).read_text().replace(old, new, 1))
        assert rows.ONLY[key] and all((ROOT / f).is_file() for f in rows.ONLY[key]), name
        assert "tests/test_sup_steer_rows.py" not in rows.ONLY[key], name
    for other in ("mutation_rows_review_fixes", "mutation_rows_c3_3", "mutation_rows_final_reads",
                  "mutation_rows_delivery"):
        module = _load(other)
        assert not set(module.FILES) & set(rows.FILES), (other, "a key is shared")
        assert not {n for _, n, _, _ in module.ROWS} & set(names), (other, "a name is shared")
    assert "import mutation_rows_sup_steer" in (ROOT / "scripts" / "steering-mutation-check.py").read_text()
