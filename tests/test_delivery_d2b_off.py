"""Delivery D2b: with `[dispatch.sessions] report_journal` off (its default) the node is main's: the same requests,
answers and stored rows as main for a scripted run, no journal directory, no report id, and neither report_delivery
nor report_journal imported."""
from __future__ import annotations

import ast
import json
import pathlib
import subprocess
import sys
import textwrap

import golden_d2b_switch_off as golden

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "agent_comms"
FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "d2b_switch_off_main.json"


def test_with_the_switch_off_every_request_answer_and_stored_row_is_mains(tmp_path):
    """tests/fixtures/d2b_switch_off_main.json is golden_d2b_switch_off's run recorded against main (88c8156, an
    untouched checkout, main's own agent_comms imported): this branch's run equals it, request for request (method,
    path, query, body), answer for answer, and row for row; no report carries an id and no journal is made."""
    expected = json.loads(FIXTURE.read_text())
    got = golden.run(tmp_path)
    assert got["journal"] is False
    assert not any(isinstance(r["body"], dict) and "report_id" in r["body"] for r in got["requests"])
    assert len(got["requests"]) == len(expected["requests"])
    for i, (g, e) in enumerate(zip(got["requests"], expected["requests"])):
        assert g == e, i
    assert got["rows"] == expected["rows"]
    assert got["show"] == expected["show"]


def test_with_the_switch_off_neither_module_is_imported_and_no_journal_is_made(tmp_path):
    """A fresh interpreter: a session runner built with the switch off (the default) runs a pass, and neither
    report_delivery nor report_journal is ever imported; nothing is made under the log directory for a journal."""
    code = textwrap.dedent(f"""
        import sys, httpx
        from agent_comms.dispatch import DispatchConfig
        from agent_comms.node_sessions import SessionRunner

        class Down:
            def request(self, *a, **kw):
                raise httpx.ConnectError("connection refused")

        config = DispatchConfig.from_dict({{"sessions": {{"enabled": True}}}})
        runner = SessionRunner(Down(), config, {str(tmp_path / 'logs')!r})
        runner.pass_once()
        print(sorted(m for m in sys.modules if m.split(".")[-1] in ("report_delivery", "report_journal")))
    """)
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "[]"
    assert not (tmp_path / "logs" / "report-journal").exists()


def _imports(path: pathlib.Path) -> list[tuple[str, ast.AST, list]]:
    """(module imported, the node, the chain of enclosing functions)"""
    tree = ast.parse(path.read_text())
    out = []

    def walk(node, chain):
        for child in ast.iter_child_nodes(node):
            c = chain + [child] if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else chain
            if isinstance(child, ast.Import):
                out.extend((a.name, child, chain) for a in child.names)
            elif isinstance(child, ast.ImportFrom):
                out.extend((f"{child.module or ''}.{a.name}".lstrip("."), child, chain) for a in child.names)
                out.append((child.module or "", child, chain))
            walk(child, c)
    walk(tree, [])
    return out


def test_only_the_switch_imports_the_journal_path():
    """(Replaces D2a's J7 "nothing imports it", by design: D2b wires it.) report_journal is imported by
    report_delivery alone; report_delivery by node_sessions alone, and only inside SessionRunner.__init__, under its
    `report_journal` switch."""
    by: dict[str, list] = {}
    for path in sorted(PKG.rglob("*.py")):
        for name, node, chain in _imports(path):
            for mod in ("report_journal", "report_delivery"):
                if mod in name.split("."):
                    by.setdefault(mod, []).append((path.name, node, chain))
    assert {p for p, _, _ in by["report_journal"]} == {"report_delivery.py"}
    users = by["report_delivery"]
    assert {p for p, _, _ in users} == {"node_sessions.py"}
    for _, node, chain in users:
        assert [getattr(c, "name", None) for c in chain] == ["SessionRunner", "__init__"]
    source = (PKG / "node_sessions.py").read_text()
    guard = 'if getattr(config.sessions, "report_journal", False):\n            from .report_delivery import Delivery'
    assert source.count(guard) == 1 and source.count("report_delivery import") == 1
