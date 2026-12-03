"""Switch follow-ups (DESIGN_NOTES "Switch follow-ups (after the first real switch-on)"), F6: what the node says when
its supervisor's command channel is found closed. A REAL supervisor (tests/test_supervised_facts.py's `World`: a real
SessionHost through the seam, a real SessionRunner, the stand-in CLI under a real shim); every shim reaped by its own
handle (`Sup.cleanup`)."""
from __future__ import annotations

import logging
import sys

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import shimchild     # noqa: E402

from test_supervised_facts import World, _node_shutdown, attached    # noqa: E402
from test_supervised_launch import sup  # noqa: E402,F401  (the fixture)

CLOSED_LINE = "its supervisor's command channel is closed"


@pytest.fixture
def world(sup, tmp_path):      # noqa: F811
    return World(sup, tmp_path)


def _lines(caplog, level=None) -> list:
    return [r for r in caplog.records if CLOSED_LINE in r.getMessage() and (level is None or r.levelno == level)]


def test_sw_f6_a_clean_node_stop_with_an_idle_supervised_session_says_no_warning(world, caplog):
    """(Switch follow-ups, F6; found at the real switch-on) A clean node stop (SIGTERM: node.py `shut_down`'s order)
    with one IDLE supervised session: `signal` queues TERM to its supervisor, which stops its group and EXITS; the grace
    wait (`alive`) observes that exit off the lock (its handle reaps it) and ends; `kill` then owes KILL (the session's
    cached view has not been told the shim ended: the loop no longer runs), and the KILL write finds the channel
    closed (EPIPE). That is the expected order, the supervisor having ended on its own: said at INFO, never a
    WARNING. Everything is right afterwards: the launch released, no supervisor left."""
    w = world
    caplog.set_level(logging.INFO, logger="agent_comms.session_host")
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1)), "its turn answered: the session is idle"
    _node_shutdown(w.runner, w.host.kill_grace)
    assert la.handle.shim_poll() is not None, "its supervisor ended"
    assert _lines(caplog, logging.WARNING) == [], [r.getMessage() for r in _lines(caplog)]
    said = _lines(caplog, logging.INFO)
    assert len(said) == 1 and "had already ended" in said[0].getMessage(), [r.getMessage() for r in _lines(caplog)]


def test_sw_f6_a_channel_the_node_closed_itself_is_said_at_info(world, caplog):
    """(Switch follow-ups, F6) The node closed the command channel itself (`close_commands`, as its own stop: the
    supervisor takes it as the node letting go): a command owed then is answered CLOSED, said at INFO, before any exit
    of the supervisor is observed."""
    w = world
    caplog.set_level(logging.INFO, logger="agent_comms.session_host")
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    la.handle.close_commands()
    with w.runner.lock:
        w.s.sup_cmd = "TERM"
        w.host._sup_deliver(w.s, w.host.clock())
    assert _lines(caplog, logging.WARNING) == [], [r.getMessage() for r in _lines(caplog)]
    assert len(_lines(caplog, logging.INFO)) == 1


def test_sw_f6_a_channel_closed_that_the_node_did_not_close_is_still_a_warning(world, caplog):
    """(Switch follow-ups, F6) The WARNING is kept for a channel found closed that the node did not close, with its
    supervisor's end not observed: here the capability answers CLOSED while the shim still runs (and its handle has
    observed no exit). Said once, at WARNING."""
    w = world
    caplog.set_level(logging.INFO, logger="agent_comms.session_host")
    w.send("one")
    la = attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1))
    w.s.sup_commands = shimchild.ShimCommands(lambda word: shimchild.CLOSED, la.handle.let_go)
    with w.runner.lock:
        w.s.sup_cmd = "TERM"
        w.host._sup_deliver(w.s, w.host.clock())
    assert la.handle.shim_poll() is None, "its supervisor still runs"
    said = _lines(caplog, logging.WARNING)
    assert len(said) == 1 and "left to its proof" in said[0].getMessage(), [r.getMessage() for r in _lines(caplog)]
    assert _lines(caplog, logging.INFO) == []
