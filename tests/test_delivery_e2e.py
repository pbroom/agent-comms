"""Delivery end to end, the report journal switch ON (DESIGN_NOTES_DELIVERY.md "Delivery end to end: the switch on"):
scripts/session-host-e2e.py `--only delivery` with the stand-in CLIs, as a subprocess, with a time limit."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DELIVERY_LIMIT = 180    # the group measured 59-60 s on an idle machine (E1-E10 about 57 s); three times that, for a
                        # loaded parallel run. Its waits are bounded inside the script (each 30-90 s) too.


def test_the_delivery_group_passes_end_to_end_with_the_stand_ins(tmp_path):
    """E1-E10 against a real hub, a real `board node` with `report_journal = true` (killed with SIGKILL by its handle
    in E3, E4 and E8), the script's fault proxy between them, and the stand-in Claude CLI. A run that takes too long
    is stopped with SIGTERM (the script then stops its hub, its node and every session process and removes its temp
    directory), and only killed if that does not end it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_COMMS_", "BOARD_"))}
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "session-host-e2e.py"), "--only", "delivery"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path))
    try:
        out, err = proc.communicate(timeout=DELIVERY_LIMIT)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        pytest.fail(f"the delivery group did not finish in {DELIVERY_LIMIT} seconds and was stopped:\n" + out[-6000:]
                    + err[-2000:])
    print(out)      # each check and each scenario's time (shown with -rP or -s)
    assert proc.returncode == 0, out[-8000:] + err[-3000:]
    assert "PASS" in out and "stand-in" in out
    for name in ("E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9", "E10"):
        assert f"({name} took " in out, f"{name} did not run"
    assert "no session process is left behind" in out
