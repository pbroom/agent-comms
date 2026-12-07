"""Delivery D2a, J7 (as D2b wired it): only report_delivery imports the report journal, and the module itself logs
nothing."""
from __future__ import annotations

import ast
import pathlib

PKG = pathlib.Path(__file__).resolve().parent.parent / "agent_comms"
MODULE = "report_journal"


def _imports(tree: ast.AST) -> list[str]:
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            out += [f"{n.module or ''}.{a.name}" for a in n.names] + [n.module or ""]
        elif isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) in (
                "import_module", "__import__"):
            out += [a.value for a in n.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    return out


def test_only_report_delivery_imports_the_report_journal():
    """(J7, as Delivery D2b wired it: tests/test_delivery_d2b_off.py pins where report_delivery is imported, under
    the switch) No other file of the package imports the journal, by any form: a statement, or `import_module` /
    `__import__` by name."""
    seen = []
    for path in sorted(PKG.rglob("*.py")):
        if path.name in (f"{MODULE}.py", "report_delivery.py"):
            continue
        names = _imports(ast.parse(path.read_text()))
        if any(MODULE in name.split(".") for name in names):
            seen.append(str(path.relative_to(PKG)))
    assert seen == [], seen
    delivery = _imports(ast.parse((PKG / "report_delivery.py").read_text()))
    assert any(MODULE in name.split(".") for name in delivery)


def test_the_module_logs_and_prints_nothing():
    """(J5, Sol's blocker) No payload or exception text in a log line: the module has no logger and prints
    nothing; its errors are raised, with reasons that carry no payload."""
    tree = ast.parse((PKG / f"{MODULE}.py").read_text())
    names = _imports(tree)
    assert not any(n.split(".")[0] in ("logging", "hostlog") or n.endswith(".hostlog") for n in names), names
    calls = {getattr(n.func, "id", getattr(n.func, "attr", None)) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not calls & {"print", "warning", "error", "info", "debug", "exception", "log", "getLogger"}
