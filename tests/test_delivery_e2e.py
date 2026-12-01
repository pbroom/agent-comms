"""Delivery end to end, the report journal switch ON (DESIGN_NOTES_DELIVERY.md "Delivery end to end: the switch on"):
scripts/session-host-e2e.py `--only delivery` with the stand-in CLIs, as a subprocess, with a time limit.

Every check of E1-E10 passes and the script says PASS (exit 0), with each provider's stand-in; E6 includes a
person's path for a held report (board report-held, the close waiting, board report-discard, the close through)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DELIVERY_LIMIT = 180    # the group measured 59-65 s on an idle machine (E1-E10 about 60 s); three times that, for a
                        # loaded parallel run. Its waits are bounded inside the script (each 30-90 s) too.


def run_group(tmp_path, *extra: str) -> tuple[int, str]:
    """E1-E10 against a real hub, a real `board node` with `report_journal = true` (killed with SIGKILL by its handle
    in E3, E4 and E8), the script's fault proxy between them, and a stand-in CLI. A run that takes too long is stopped
    with SIGTERM (the script then stops its hub, its node and every session process and removes its temp
    directory), and only killed if that does not end it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_COMMS_", "BOARD_"))}
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "session-host-e2e.py"), "--only", "delivery",
                             *extra], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                            cwd=str(tmp_path))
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
    if proc.returncode == 0:
        print(out)      # each check and each scenario's time (shown with -rP or -s)
    return proc.returncode, out + err[-3000:]


def check_verdict(code: int, out: str) -> None:
    failed = "\n".join(line for line in out.splitlines() if line.startswith("FAIL"))
    assert code == 0 and "\nPASS" in out and not failed, failed + "\n" + out[-3000:]
    for name in ("E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9", "E10"):
        assert f"({name} took " in out, f"{name} did not run:\n" + out[-8000:]
    assert "no session process is left behind" in out
    # E6, the person's path: seen, the close waiting, discarded, the close through, a new session
    for step in ("the HUB refused report", "is FAILED at the hub for its true reason",
                 "board report-held lists it", "cannot start another session in this checkout",
                 "board report-discard --confirm-loss asked the running node", "the close went through",
                 "then starts a new session in this checkout"):
        assert step in out, step


def test_the_delivery_group_passes_with_the_claude_stand_in(tmp_path):
    code, out = run_group(tmp_path)
    check_verdict(code, out)
    assert "agent: stand-in (tests/stand_in_claude.py)" in out and "delivery provider: claude" in out
    assert "codex agent:" not in out
    assert "every session of the group ran on claude (" in out and "runtime ['claude-code']" in out


def test_the_delivery_group_passes_with_the_codex_stand_in(tmp_path):
    """The same scenarios with every session a Codex one (three Codex agents on the stand-in Codex runner); the hub's
    record of each session must name the Codex runtime, so nothing of it can pass on Claude."""
    code, out = run_group(tmp_path, "--delivery-provider", "codex")
    check_verdict(code, out)
    assert "codex agent: stand-in (tests/stand_in_codex.py)" in out and "delivery provider: codex" in out
    assert "\nagent: " not in out
    assert "every session of the group ran on codex (" in out and "runtime ['codex-cli']" in out
    assert "the parent's codex process was given it once" in out


@pytest.mark.parametrize("provider, flag, other", [("claude", "--codex-bin", "codex"),
                                                   ("codex", "--claude-bin", "claude")])
def test_a_binary_for_the_other_provider_is_refused_before_anything_runs(tmp_path, provider, flag, other):
    exe = tmp_path / other
    exe.write_text("#!/bin/sh\nexit 1\n")
    exe.chmod(0o700)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_COMMS_", "BOARD_"))}
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "session-host-e2e.py"), "--only", "delivery",
                        "--delivery-provider", provider, flag, str(exe)], capture_output=True, text=True, env=env,
                       cwd=str(tmp_path), timeout=60)
    assert r.returncode == 2 and f"{flag} with --only delivery needs --delivery-provider {other}" in r.stderr
    assert "temp directory" not in r.stdout
