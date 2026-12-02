"""Ownership C3-2b-5, K6: the PRODUCTION LAYOUT and the supervisor's trust checks (DESIGN_NOTES "Ownership C3-2b-5: the
switch", "The production layout").

scripts/install-launchagents.py makes `<runtimes>/<commit>/` from `git archive --format=tar <commit>` extracted with
`tar -xf`, then `uv sync --frozen --no-dev --project <runtime>`; the LaunchAgent runs `<runtime>/.venv/bin/python
<runtime>/.venv/bin/board node ...`. This builds that layout the same way in a TEMPORARY directory (never a real
install, a LaunchAgent or anything under ~/Library) and asks the install's OWN interpreter, as the LaunchAgent starts
it, what the node would judge: where `agent_comms` is imported from (the package root the trust checks examine), the
interpreter's resolved target, the six B2 paths' modes and link counts, and `shimchild.preflight()`. Run under the
macOS default umask (022) and under a group-writable one (002), since `git archive` writes its entries 0664/0775
(its `tar.umask` default 002) and `tar -xf` (no `-p`) applies the installing process's umask. Skipped where `uv` is
missing or cannot build the environment from its cache (no network is assumed)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the supervisor is macOS-only", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[1]

PROBE = """
import json, os, stat, sys
from agent_comms import shimchild, shimtrust
root = shimchild._PACKAGE_ROOT
facts = {"package_file": shimchild.__file__, "package_root": root, "executable": sys.executable,
         "executable_target": os.path.realpath(sys.executable), "preflight": shimchild.preflight(), "paths": {}}
for what, path, kind in shimtrust.runtime_paths(root, sys.executable):
    st = os.stat(path)
    facts["paths"][what] = {"path": path, "mode": oct(stat.S_IMODE(st.st_mode)), "nlink": st.st_nlink}
print(json.dumps(facts))
"""


def _run(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, timeout=600, **kw)


def build_runtime(tmp: Path, umask: int, extract_umask: int | None = None) -> Path:
    """The installer's steps, in `tmp`, under the installing shell's `umask`. `extract_umask`: the umask the installer
    itself sets around `tar -xf` (this installer: 022, the orchestrator's decision on K6; None: an older installer,
    which inherited the shell's)."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    runtime = tmp / "runtimes" / "abc123"
    runtime.mkdir(parents=True, mode=0o700)
    archive = tmp / "source.tar"
    sha = _run(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).stdout.strip()
    assert _run(["git", "-C", str(ROOT), "archive", "--format=tar", f"--output={archive}", sha]).returncode == 0
    old = os.umask(umask)
    try:
        inner = os.umask(extract_umask) if extract_umask is not None else None
        try:
            assert _run(["tar", "-xf", str(archive), "-C", str(runtime)]).returncode == 0
        finally:
            if inner is not None:
                os.umask(inner)
        env = {**os.environ, "UV_OFFLINE": "1"}
        env.pop("VIRTUAL_ENV", None)
        r = _run([uv, "sync", "--frozen", "--no-dev", "--project", str(runtime)], env=env)
    finally:
        os.umask(old)
    if r.returncode != 0:
        pytest.skip(f"uv could not build the environment offline from its cache: {r.stderr[-300:]}")
    return runtime


def probe(runtime: Path, cwd: Path) -> dict:
    """The install's own interpreter, started as the LaunchAgent starts the node (its `.venv/bin/python`, not `-I`), from
    another directory (the LaunchAgent's working directory is the board's home, not the runtime)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "VIRTUAL_ENV", "UV_"))}
    r = _run([str(runtime / ".venv/bin/python"), "-c", PROBE], cwd=str(cwd), env=env)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_k6_the_installer_extracts_the_snapshot_under_umask_022():
    """(The orchestrator's decision on K6) scripts/install-launchagents.py sets umask 022 around its `tar -xf` (and puts
    the old one back), so the runtime's modes do not depend on the installing shell's umask."""
    import ast
    source = (ROOT / "scripts" / "install-launchagents.py").read_text()
    tree = ast.parse(source)
    tries = [n for n in ast.walk(tree) if isinstance(n, ast.Try)
             and any("tar" in ast.unparse(s) and "-xf" in ast.unparse(s) for s in n.body)]
    assert len(tries) == 1, "the one tar -xf, inside a try"
    [t] = tries
    lines = [x.strip() for x in source.splitlines()]
    i = next(n for n, x in enumerate(lines) if '"tar", "-xf"' in x)
    assert lines[i - 1] == "try:" and lines[i - 2] == "old_umask = os.umask(0o022)", \
        "umask 022 set just before the tar's try"
    assert any("os.umask(old_umask)" in ast.unparse(s) for s in t.finalbody), "the old umask put back after it"


@pytest.mark.parametrize("umask,extract_umask", [(0o022, None), (0o002, None), (0o002, 0o022), (0o077, 0o022)],
                         ids=["older-installer-umask-022", "older-installer-umask-002", "this-installer-umask-002",
                              "this-installer-umask-077"])
def test_k6_the_installers_layout_under_the_supervisors_trust_checks(tmp_path, umask, extract_umask):
    runtime = build_runtime(tmp_path, umask, extract_umask)
    home = tmp_path / "board-home"
    home.mkdir()
    facts = probe(runtime, home)
    print("\nK6 facts:", json.dumps({k: v for k, v in facts.items() if k != "paths"}),
          json.dumps({k: (v["mode"], v["nlink"]) for k, v in facts["paths"].items()}))
    real = os.path.realpath(runtime)
    assert os.path.realpath(facts["package_root"]) == real, ("agent_comms is imported from the snapshot", facts)
    assert facts["executable"] == str(runtime / ".venv/bin/python"), facts
    shim = facts["paths"]["shim source"]
    if umask == 0o022 or extract_umask == 0o022:
        assert facts["preflight"] is None, ("the install is ready", facts)
        assert shim["mode"] == "0o644" and shim["nlink"] == 1, facts
    else:
        # An OLDER installer under a group-writable umask left the package files 0664: refused by B2
        # (group-or-world-writable), so a node with the key on there refuses every hosted start and says so at its
        # start; reinstalling with this installer fixes it
        assert shim["mode"] == "0o664", facts
        assert facts["preflight"] == ("the supervisor's runtime is refused by its trust checks: "
                                      "group-or-world-writable (shim source)"), facts
