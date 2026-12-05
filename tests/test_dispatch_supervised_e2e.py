"""scripts/dispatch-supervised-e2e.py with the stand-in (C3-2c-c part 2): a real hub, dispatcher and node with
`[dispatch.runs] supervisor = true`, as subprocesses in a temp directory; P0-P4 (the script's text). Modelled on
tests/test_hosted_sessions.py's `test_the_end_to_end_script_passes_with_the_stand_in`: a run that takes too long is
stopped with SIGTERM, on which the script stops its hub, dispatcher and node; only if that does not end it is it
killed (by its handle)."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 600

if sys.platform != "darwin":
    pytest.skip("the supervisor is macOS-only (kqueue, libproc)", allow_module_level=True)


FAKE_CODEX = """#!{python}
import json, sys
args = sys.argv[1:]
off = {{a.split("=")[0][len("mcp_servers."):-len(".enabled")] for a in args if a.endswith(".enabled=false")}}
if args[:2] == ["mcp", "list"]:
    stuck = {stuck!r}
    print(json.dumps([{{"name": n, "enabled": n in stuck or n not in off}} for n in ("agent-comms", "other_one")]))
"""


def script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("dispatch_supervised_e2e", ROOT / "scripts" / "dispatch-supervised-e2e.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("stuck", [[], ["agent-comms"]], ids=["disabled", "one-stays-enabled"])
def test_the_real_codex_runner_disables_every_configured_mcp_server_before_anything_runs(tmp_path, stuck):
    """(Sol's review of fb13118, finding 1) With --codex-bin the runner carries plugins and apps off and one `-c`
    override per MCP server the user's Codex configuration names, checked with `codex mcp list` BEFORE anything is
    launched; a server still enabled stops the run. A fake `codex` here (it only answers `mcp list`)."""
    import shutil
    import types
    fake = tmp_path / "codex"
    fake.write_text(FAKE_CODEX.format(python=sys.executable, stuck=stuck))
    fake.chmod(0o700)
    mod = script()
    run = mod.Run(types.SimpleNamespace(claude_bin=None, codex_bin=str(fake), keep=False))
    try:
        if stuck:
            with pytest.raises(SystemExit, match=r"could not be disabled: \['agent-comms'\]"):
                run.agents()
            return
        runner = run.agents()["codex-ok"][1]
        assert ["--disable", "plugins", "--disable", "apps"] == runner[runner.index("--disable"):][:4]
        for name in ("agent-comms", "other_one"):
            assert f"mcp_servers.{name}.enabled=false" in runner
        assert runner[-1] == "{prompt}"
    finally:
        shutil.rmtree(run.tmp, ignore_errors=True)


FAKE_CODEX_HOMED = """#!{python}
import json, os, sys
args = sys.argv[1:]
open({where!r}, "a").write(json.dumps([os.getcwd(), os.environ.get("CODEX_HOME")]) + "\\n")
off = {{a.split("=")[0][len("mcp_servers."):-len(".enabled")] for a in args if a.endswith(".enabled=false")}}
if args[:2] == ["mcp", "list"]:
    # another configuration (CODEX_HOME) names no server; the default one, the one a dispatched child loads, names one
    names = [] if os.environ.get("CODEX_HOME") else ["agent-comms"]
    print(json.dumps([{{"name": n, "enabled": n not in off}} for n in names]))
"""


def test_the_codex_check_reads_the_configuration_the_dispatched_child_loads(tmp_path, monkeypatch):
    """(Sol's review of dcfe0d0, finding 1) An inherited CODEX_HOME names ANOTHER configuration. The node's child
    environment (`dispatch.child_env`) drops it, so the run loads the default one: the check is made in that same
    environment and in the run's checkout, and disables the default configuration's server."""
    import shutil
    import types
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other-codex-home"))
    where = tmp_path / "calls.jsonl"
    fake = tmp_path / "codex"
    fake.write_text(FAKE_CODEX_HOMED.format(python=sys.executable, where=str(where)))
    fake.chmod(0o700)
    mod = script()
    run = mod.Run(types.SimpleNamespace(claude_bin=None, codex_bin=str(fake), keep=False))
    try:
        assert run.env.get("CODEX_HOME"), "(the run's own environment inherits it)"
        runner = run.agents()["codex-ok"][1]
        assert "mcp_servers.agent-comms.enabled=false" in runner
        import json as _json
        calls = [_json.loads(x) for x in where.read_text().splitlines()]
        assert calls and all(c == [str(run.checkout), None] for c in calls), calls
    finally:
        shutil.rmtree(run.tmp, ignore_errors=True)


def test_the_supervised_dispatch_end_to_end_script_passes_with_the_stand_in(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_COMMS_", "BOARD_"))}
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "dispatch-supervised-e2e.py")],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path))
    try:
        out, err = proc.communicate(timeout=LIMIT)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        pytest.fail(f"the end-to-end script did not finish in {LIMIT} seconds and was stopped:\n" + out[-4000:]
                    + err[-2000:])
    assert proc.returncode == 0, out + err
    assert "PASS (stand-in)" in out
    for scenario in ("[P0]", "[P1]", "[P2]", "[P3]", "[P4]"):
        assert scenario in out, scenario
    assert "  FAIL " not in out
