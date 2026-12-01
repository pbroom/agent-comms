"""Supervisor review fixes, R6 (area B, S1 to S3; Sol's plan check, point 5): outcomes pinned at their boundaries, on
REAL supervised sessions (shims, the stand-in CLI).

- S1: a message a kept stop popped while the registry was BUSY, none of it staged, is never `delivered`.
- S2: a route's kept reason (a cancel, a timeout, a withdrawn turn) keeps its kind: after a REFUSED launch its message
  fails once, never retried; only a broken pipe's is retried (L5).
- S3: `max_live` parks the longest-idle supervised process by command, and its replacement starts only after its
  release.
"""
from __future__ import annotations

import signal
import sys
import time

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import session_host, shimlaunch      # noqa: E402
from agent_comms.session_host import TURN_WITHDRAWN    # noqa: E402

from test_supervised_facts import World, attached     # noqa: E402,F401
from test_supervised_launch import WAIT, sup, wait_for  # noqa: E402,F401


def _events(out, kind):
    return [e for e in out if e.kind == kind]


@pytest.mark.parametrize("busy", [True, False], ids=["registry-busy", "registry-free"])
def test_r6_s1_a_message_a_kept_stop_popped_is_never_delivered(sup, tmp_path, busy):
    """The CLI runs a turn of its own past the timeout (`holding`), so `_held` takes the next message to fail it; with
    the registry BUSY the stop is only kept. `_write` must then write nothing and publish no `delivered`."""
    w = World(sup, tmp_path)
    w.send("first")
    attached(w)
    assert w.until(lambda: w.reported("turn_ended", 1), timeout=WAIT)
    s, host = w.s, w.host
    host.holding = lambda s: True               # (a turn of the CLI's own, for the timeout)
    if busy:
        host._sup_stop = lambda s, now: False   # (the registry BUSY: the stop is kept, nothing settled)
    w.send("second")
    s.held_since = time.monotonic() - host.timeout_minutes * 60 - 1
    out: list = []
    with w.runner.lock:
        host._write(s, host.clock(), out)
    assert _events(out, "delivered") == [], [e.kind for e in out]
    if busy:
        assert s.writing is not None and s.writing.id == "2" and s.in_flight is None and not s.outbuf
        assert s.sup_stop_reason is not None and s.sup_stop_for == "2", "its failure is the kept stop's"
        with w.runner.lock:
            host._write(s, host.clock(), out)
        assert _events(out, "delivered") == [], "nor on a later pass"
    else:
        [end] = _events(out, "turn_ended")
        assert end.message_id == "2" and end.ok is False and end.delivered is False


def _refusing_world(sup, tmp_path):
    gate = tmp_path / "gate"
    gate.mkdir()
    (gate / "fail-boot").write_text("")
    w = World(sup, tmp_path, gate=str(gate))
    sup.at["started"] = lambda la: la.handle._kill_shim(signal.SIGSTOP)     # (held until the route has run)
    return w, gate


@pytest.mark.parametrize("route", ["cancel", "timeout", "withdrawn"])
def test_r6_s2_a_routes_kept_reason_fails_its_message_once_after_a_refused_launch(sup, tmp_path, route):
    """m1 is on a supervisor about to REFUSE; m2 waits. The route's stop meets a BUSY registry (its reason kept, bound
    to m1). When the refusal is settled, m1 fails ONCE with that reason, never delivered, and is never retried; m2 is
    the one the next start runs."""
    w, gate = _refusing_world(sup, tmp_path)
    w.send("one")
    w.send("two")
    w.step(tick=True)
    la = w.s.launch or (sup.seen[0] if sup.seen else None)
    assert la is not None and la.outcome == shimlaunch.STARTED
    assert w.until(lambda: w.s.launch is la, tick=False)
    assert w.until(lambda: w.s.in_flight is not None and w.s.in_flight.id == "1"), "m1 written into its pipe"
    s, host = w.s, w.host
    real_stop = host._sup_stop
    host._sup_stop = lambda s, now: False       # (the registry BUSY for the route's stop)
    try:
        with w.runner.lock:
            if route == "cancel":
                w.runner._emit(host.cancel(w.s.session_id, "1", "cancelled by its parent"))
            elif route == "timeout":
                assert host._sup_fence_first(s, host.clock(), reason="the turn timed out") is False
            else:
                assert host._sup_fence_first(s, host.clock(), reason=TURN_WITHDRAWN) is False
    finally:
        host._sup_stop = real_stop
    assert s.sup_stop_for == "1" and s.sup_stop_retry is False
    la.handle._kill_shim(signal.SIGCONT)        # (now it refuses: it never started a CLI)
    assert w.until(lambda: w.s.launch is not la and w.reported("turn_ended", 1), tick=False), \
        (w.s.sup_seen, w.s.inbox, w.reported("turn_ended"))
    (gate / "fail-boot").unlink()
    sup.at.clear()
    assert w.until(lambda: w.reported("turn_ended", 2)), "m2 runs next"
    ends = w.reported("turn_ended", 1)
    assert len(ends) == 1 and ends[0]["ok"] is False and ends[0]["delivered"] is False, ends
    for _ in range(5):
        w.step()
    assert len(w.reported("turn_ended", 1)) == 1, "m1 was never retried"


def test_r6_s2_a_broken_pipes_kept_reason_is_retried_after_a_refused_launch(sup, tmp_path, monkeypatch):
    """(Ruling N8: deterministic) The turn's write into a supervisor that is about to REFUSE breaks (its pipe gone, as
    when the shim exits before the CLI ever ran). The broken pipe's kept reason is of the retry kind: when the refusal
    is settled the message is put back, never failed, and the next start runs it. (The earlier pin saw a broken pipe
    only when the write happened to land after the refusing shim exited: a race.)"""
    w, gate = _refusing_world(sup, tmp_path)
    w.send("one")
    w.step(tick=True)
    la = w.s.launch or (sup.seen[0] if sup.seen else None)
    assert la is not None and la.outcome == shimlaunch.STARTED
    assert w.until(lambda: w.s.launch is la, tick=False)

    def broken(data):
        raise BrokenPipeError(32, "the supervisor's pipe is gone")
    monkeypatch.setattr(w.s.child, "write", broken)
    assert w.until(lambda: w.s.sup_stop_reason is not None, timeout=WAIT), "the write broke, its reason kept"
    assert w.s.sup_stop_for == "1"
    la.handle._kill_shim(signal.SIGCONT)        # (now it refuses: it never started a CLI)
    assert w.until(lambda: w.s.launch is not la, tick=False), (w.s.sup_seen, w.reported("turn_ended"))
    assert w.reported("turn_ended", 1) == [], "put back, never failed"
    assert [m.id for m in w.s.inbox] == ["1"]
    (gate / "fail-boot").unlink()
    sup.at.clear()
    assert w.until(lambda: w.reported("turn_ended", 1)), "the next start runs it"
    assert w.reported("turn_ended", 1)[0]["ok"] is True


def test_r6_s3_max_live_parks_an_idle_supervised_process_by_command_and_waits_for_its_release(tmp_path,
                                                                                               monkeypatch):
    from test_dispatch import FakeSpawner
    from test_hosted_sessions import P2, msg, node_config, session_env, start
    from test_session_host import FakeSessionChild
    from test_supervised_launch import Sup, install_stand_in
    from agent_comms.node_sessions import SessionRunner
    senv = session_env(tmp_path)
    chosen: set = set()
    (tmp_path / "sup").mkdir()
    sup = Sup(tmp_path / "sup", select=lambda s: s.session_id in chosen)
    sup.record_hosts(monkeypatch)
    config = node_config(senv, runners={"claude-code": install_stand_in(tmp_path / "bin")}, kill_grace_seconds=1,
                         sessions={"enabled": True, "max_live": 1})
    spawner = FakeSpawner(child=FakeSessionChild)
    runner = SessionRunner(senv.laptop, config, tmp_path / "real-logs", long_poll=0, sync_seconds=0, spawner=spawner,
                           supervision=sup.supervision, group_alive=lambda pid: False,
                           signal_group=lambda pid, sig: None, probe=lambda pid, start: "gone",
                           start_of=lambda pid: None)
    try:
        a = start(senv, "first")["session_id"]
        chosen.add(a)
        assert wait_for(lambda: (runner.pass_once(), msg(senv, a, 1)["state"] == "done")[1]), msg(senv, a, 1)
        sa = runner.host.sessions[a]
        la = sa.launch
        assert sa.supervised and la is not None and not sa.busy
        b = start(senv, "second", project=P2)["session_id"]
        assert wait_for(lambda: (runner.pass_once(), la.handle.shim_poll() is not None)[1]), \
            "the idle supervised process was parked, by command"
        assert spawner.calls == [] or la.lifecycle == shimlaunch.Launch.RELEASED, \
            "its replacement started only after its release"
        assert wait_for(lambda: (runner.pass_once(), len(spawner.calls) == 1)[1]), "then the replacement starts"
        assert la.lifecycle == shimlaunch.Launch.RELEASED
        assert runner.host.sessions[b].child is not None
    finally:
        sup.cleanup()
