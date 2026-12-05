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
