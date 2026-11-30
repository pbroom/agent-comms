"""Delivery D2a, J7: nothing uses the report journal yet (D2b wires it), and the module itself logs nothing."""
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


def test_no_file_under_agent_comms_imports_the_report_journal():
    """(J7) As the supervisor PRs pinned their unwired modules: no import of it, by any form, from any file of the
    package (its own file aside), and no file names it in a string either (no lazy import by name)."""
    seen = []
    for path in sorted(PKG.rglob("*.py")):
        if path.name == f"{MODULE}.py":
            continue
        text = path.read_text()
        names = _imports(ast.parse(text))
        if any(MODULE in name.split(".") for name in names) or MODULE in text:
            seen.append(str(path.relative_to(PKG)))
    assert seen == [], seen


def test_the_module_logs_and_prints_nothing():
    """(J5, Sol's blocker) No payload or exception text in a log line: the module has no logger and prints
    nothing; its errors are raised, with reasons that carry no payload."""
    tree = ast.parse((PKG / f"{MODULE}.py").read_text())
    names = _imports(tree)
    assert not any(n.split(".")[0] in ("logging", "hostlog") or n.endswith(".hostlog") for n in names), names
    calls = {getattr(n.func, "id", getattr(n.func, "attr", None)) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not calls & {"print", "warning", "error", "info", "debug", "exception", "log", "getLogger"}
