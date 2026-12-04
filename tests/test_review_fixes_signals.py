"""Supervisor review fixes, R4 (area A, S2; Sol's plan check, point 3): a SIGTERM or SIGHUP to the SHIM ITSELF stops its
group as EOF on its command pipe does (TERM now, KILL after the grace, then the proof), never orphaning its CLI. The
handler only records the stop; the loops consume it. Before GO nothing is launched. Real shims; each signal goes to
the test's own shim, by its handle's pid."""
from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import groupshim       # noqa: E402

from test_groupshim import (ENV, WAIT, diag_times, kit, read_json, shim_exit, wait_event, wait_for,  # noqa: E402,F401
                            _frame)

STOPS = [signal.SIGTERM, signal.SIGHUP]


def _ready(c) -> bool:
    """The shim's test-only `announce-ready` gate file: its stop signals are handled from here."""
    return wait_for(lambda: (c.gate_dir / "ready.at").exists())


@pytest.mark.parametrize("sig", STOPS, ids=["TERM", "HUP"])
def test_r4_a_stop_signal_to_the_shim_after_exec_stops_and_proves_its_group(kit, sig):
    hb = kit.path("hb")
    c = kit.run(kit.argv(heartbeat=hb), grace=1.0)
    assert wait_event(c, "STARTED") and wait_for(lambda: read_json(hb)), c.events
    os.kill(c.pid, sig)                     # (the test's own shim)
    assert shim_exit(c) == groupshim.EXIT_EMPTY, c.events
    assert c.empty() and not c.lost(), "proved, never orphaned"
    assert ("SENT", "TERM", "group") in c.events
    beat = read_json(hb)
    time.sleep(0.5)
    assert read_json(hb) == beat, "the CLI stopped beating"
    assert f"SIG{'TERM' if sig == signal.SIGTERM else 'HUP'} to the shim itself" in (c.dir / "shim.log").read_text()


def test_r4_a_repeated_signal_during_the_grace_never_interrupts_the_escalation(kit):
    term, hb = kit.path("term"), kit.path("hb")
    grace = 1.0
    c = kit.run(kit.argv(ignore_term=True, term_file=term, heartbeat=hb), grace=grace)
    assert wait_event(c, "STARTED") and wait_for(lambda: read_json(hb))
    os.kill(c.pid, signal.SIGTERM)
    assert wait_for(lambda: os.path.exists(term)), "the CLI got the TERM (and ignores it)"
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGTERM):
        os.kill(c.pid, s)                   # (again, inside the grace)
        time.sleep(0.1)
    assert shim_exit(c) == groupshim.EXIT_EMPTY, c.events
    assert c.poll() == -signal.SIGKILL and c.empty()
    log = c.dir / "shim.log"
    t_term = diag_times(log, f"killpg({c.cli_pid}, TERM)")
    t_kill = diag_times(log, f"killpg({c.cli_pid}, KILL)")
    assert len(t_term) == 1 and t_kill and t_kill[0] - t_term[0] >= grace, (t_term, t_kill)
    assert log.read_text().count("to the shim itself") == 1, "taken once"


@pytest.mark.parametrize("sig", STOPS, ids=["TERM", "HUP"])
def test_r4_a_stop_signal_before_go_launches_nothing_and_says_so(kit, sig):
    started = kit.path("started")
    # (C3-2c-b-2, P0-9 b) `ready.at` is written BEFORE the shim reads its secret, and nothing it says shows when it has
    # (no event; its log is written later): a signal in between ends it with NOSECRET (exit 7, no marker, nothing
    # launched), the other legitimate order. This pin is about the wait for GO: the signal is sent once the NONCE frame
    # has left the command pipe (on macOS a pipe's fstat size is the bytes in it), and a run that still lands before the
    # frame is parsed (microseconds) is checked for launching nothing and tried again, at most three times
    r_, w_ = os.pipe()      # (the platform fact the wait relies on: a pipe's writer reports the bytes unread)
    try:
        os.write(w_, b"x")
        assert os.fstat(w_).st_size == 1
    finally:
        os.close(r_)
        os.close(w_)
    for _ in range(3):
        c = kit.start(gate_files=("announce-ready",))
        assert _ready(c), "its handlers are installed"
        assert wait_for(lambda: os.fstat(c._cmd).st_size == 0), "the NONCE frame was taken from the pipe"
        os.kill(c.pid, sig)
        code = shim_exit(c)
        if code != groupshim.EXIT_NOSECRET:
            break
        assert c.events == [("NOSECRET", "signal")] and not os.path.exists(c.marker), c.events
    assert code == groupshim.EXIT_NOGO, c.events
    assert c.events == [("NOGO", "signal"), ("EMPTY",)] and c.empty() and not c.lost()
    assert read_json(c.marker)["outcome"] == "never_started"
    try:
        c.go(kit.argv(started=started), cwd=str(kit.work), env=ENV, kill_grace=1.0)
    except Exception:
        pass
    time.sleep(0.2)
    assert not os.path.exists(started), "the CLI never started"


def test_r8_the_proof_snapshot_and_its_read_never_show_the_launch_secret(tmp_path):
    """(Area A, N1) A future `log.debug("%r", read)` or a test failure message prints no key."""
    from agent_comms import shimchild
    key = b"\x5a" * groupshim.KEY_BYTES
    snap = shimchild.ProofSnapshot(str(tmp_path / "m"), key, "boot", 0)
    read = shimchild.ProofRead(snap, "lost", None)
    for text in (repr(snap), repr(read), str(read)):
        assert repr(key) not in text and key.hex() not in text and "key" not in text, text
    assert snap.key == key, "still there to authenticate the marker"
