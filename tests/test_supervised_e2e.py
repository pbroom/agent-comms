"""Ownership C3-2b-5, K5: scripts/session-host-e2e.py `--only supervised` with the stand-in CLIs (DESIGN_NOTES
"Ownership C3-2b-5: the switch", "The end-to-end scenarios"). A real hub and a real `board node` with
`[dispatch.sessions] supervisor = true`, as subprocesses in a temp directory; every scenario checks that the processes
it stopped are really gone (their identities taken from the OS before the stop), never from a report or a marker."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the supervisor is macOS-only", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[1]
# Measured with nothing else running: the group takes about 150 s (V9's deliberately unprovable launch waits out its
# watch window, 3 x the 3 s grace + 30 s, for about 45 s of it; V3's turn time limit 20 s; the rest a few seconds each,
# the script printing each scenario's time). Twice that, as tests/test_hosted_sessions.py's end-to-end limit is.
SUPERVISED_E2E_LIMIT = 300


def test_the_supervised_end_to_end_group_passes_with_the_stand_ins(tmp_path):
    """A run that takes too long is stopped with SIGTERM, on which the script stops its hub, its node and every
    session process and removes its temp directory (as tests/test_hosted_sessions.py's end-to-end test does)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_COMMS_", "BOARD_"))}
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "session-host-e2e.py"), "--only", "supervised",
                             "--max-latency", "10"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path))
    try:
        out, err = proc.communicate(timeout=SUPERVISED_E2E_LIMIT)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        pytest.fail(f"the supervised group did not finish in {SUPERVISED_E2E_LIMIT} seconds and was stopped:\n"
                    + out[-4000:] + err[-2000:])
    assert proc.returncode == 0, out + err
    assert "PASS" in out and "stand-in" in out and "[V1]" in out
