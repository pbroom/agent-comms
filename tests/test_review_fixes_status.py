"""Supervisor review fixes, restore and status (R2, R5 S1, S2 and S4, R8; Sol's plan check, point 4). DESIGN_NOTES
"Supervisor review fixes (before the switch)".

- R2: a LIVE node's held and stopping checkouts reach the hub (an optional hello field, both mixed-version directions)
  with why, the session that held each and the work waiting on it; the waiting session and run show the reason at the
  hub; `board node-held` shows them.
- R5 S1: a closed admission is published: the hello, the held view, `board node-held`.
- R5 S2: a marker that does not verify is "no proof yet" until the deadline (a partial one that completes releases).
- R5 S4: the status owner steps the restore watch on its own schedule, never behind a hub call; readers take a
  memory-only snapshot without release tokens.
- R8: refused requests are logged and shown; the consumer lock is retried and nothing is taken without it; a release
  reads only its own launch's record; an unreadable boot identity is not a restart.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agent_comms import cli, hostlog, node_groups, node_release, shimjournal, shimrestore
from agent_comms.node_groups import SUPERVISED, key

from test_nodes import nenv  # noqa: F401
from test_shim_launch import kit  # noqa: F401 (the real supervisor's directories, for R5 S2)
from test_shim_restore import assign_a_run, fresh_node, journal_of, record_for

darwin = pytest.mark.skipif(sys.platform != "darwin", reason="the shim is macOS-only")
OTHER_BOOT = "00000000-0000-4000-8000-000000000001"     # (not this machine's boot: a person's at once)


def _bodies(node):
    bodies, real = [], node.client.request

    def request(method, path, **kw):
        if path == "/api/nodes/hello":
            bodies.append(dict(kw.get("json") or {}))
        return real(method, path, **kw)
    node.client = SimpleNamespace(request=request)
    return bodies


def _node_held(log_dir, capsys) -> str:
    cli._node_held(SimpleNamespace(cmd="node-held"), None, data_dir=log_dir)
    return capsys.readouterr().out


# ---------------------------------------------------------------- R5 S1: a closed admission is said everywhere


def test_r5_s1_a_closed_admission_is_in_the_hello_the_held_view_and_node_held(nenv, capsys):
    j = journal_of(nenv.node.log_dir)
    j.commit(record_for(nenv.node_dir))
    (Path(j.directory) / f"{shimjournal.new_launch_id()}.json").write_bytes(b"")    # (a commit killed mid-write)
    node = fresh_node(nenv)
    assert node.groups.closed is not None
    bodies = _bodies(node)
    node.hello()
    assert bodies[-1]["admission_closed"] == node.groups.closed
    info = node.client.request("GET", "/api/nodes/assignments")     # (the hub kept it)
    from agent_comms import nodes
    assert nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["admission_closed"] == node.groups.closed
    node.status_step()
    deadline = time.monotonic() + 10
    while (node_release.status(node.log_dir) or {}).get("closed") is None and time.monotonic() < deadline:
        node.status_step()
        time.sleep(0.05)
    assert node_release.status(node.log_dir)["closed"] == node.groups.closed
    out = _node_held(node.log_dir, capsys)
    assert "admission closed: this node starts no session and no run" in out and "journal entry" in out
    assert info is not None


def test_r5_s1_a_run_waiting_on_a_closed_node_says_why_at_the_hub(nenv):
    from agent_comms import dispatch
    j = journal_of(nenv.node.log_dir)
    (Path(j.directory)).mkdir(parents=True, mode=0o700)
    (Path(j.directory) / "stray").write_text("x")
    node = fresh_node(nenv)
    assign_a_run(nenv)
    node.tick()
    node.hello()
    runs = [r for r in dispatch.list_runs(nenv.board, nenv.p["human"]) if r.get("node") == "laptop"]
    assert runs and runs[0]["waiting_on_node"]["reason"].startswith("its node admits no work: ")


# ---------------------------------------------------------------- R2: live held checkouts at the hub


def _held_live(node, cwd):
    """A supervised session's group not proved gone in this LIVE node (LOST): HELD under a supervised token."""
    token = (SUPERVISED, "c" * 32)
    node.groups.restore_held(token, [key(cwd)], cwd)
    return token


def test_r2_a_live_nodes_held_checkout_and_the_session_waiting_on_it_reach_the_hub(tmp_path, capsys):
    from test_hosted_sessions import make_node, session_env, show, start, tick
    env = session_env(tmp_path)
    log_dir = env.tmp / "laptop-logs"
    env.node = node = make_node(env, log_dir=log_dir)
    _held_live(node, str(env.work))
    node.hello()
    sid = start(env, "first")["session_id"]
    tick(env, times=2)
    assert node.session_spawner.calls == [], "it waits: the checkout is held"
    bodies = _bodies(node)
    node.hello()
    [held] = bodies[-1]["held_checkouts"]
    assert held["checkout"] == str(env.work) and "not proved gone" in held["reason"]
    assert held["waiting_sessions"] == [sid] and held["waiting_runs"] == []
    view = show(env, sid)
    assert view["waiting_on_node"] == {"checkout": str(env.work), "reason": held["reason"]}
    assert "waiting on node laptop: " in cli._fmt_hosted_detail(view)
    for _ in range(100):
        node.status_step()
        if (node_release.status(log_dir) or {}).get("checkouts"):
            break
        time.sleep(0.05)
    out = _node_held(log_dir, capsys)
    assert f"held in the live node: {env.work}" in out and f"(waiting: {sid})" in out


def test_r2_a_run_waiting_on_a_live_held_checkout_says_why_at_the_hub(nenv):
    from agent_comms import dispatch
    _held_live(nenv.node, nenv.node_dir)
    assign_a_run(nenv)
    nenv.node.tick()
    assert nenv.node_spawner.calls == []
    nenv.node.hello()
    [run] = [r for r in dispatch.list_runs(nenv.board, nenv.p["human"]) if r.get("node") == "laptop"]
    assert "not proved gone" in run["waiting_on_node"]["reason"]
    assert run["waiting_on_node"]["checkout"] == nenv.node_dir


def test_sol_f3_a_sibling_session_waiting_on_a_restored_checkout_through_an_alias_says_why(tmp_path, capsys):
    """(Sol's review of 3ef583c, finding 3) A launch restored at the node's start holds a checkout, its record naming it
    through a symlink; another session, started at the checkout's real path, waits there. The hub shows that session
    why (matched by the registry's identity, not the spelling); the launch's own view stays in `held_launches`."""
    from test_hosted_sessions import make_node, session_env, show, start, tick
    env = session_env(tmp_path)
    log_dir = env.tmp / "laptop-logs"
    alias = env.tmp / "alias-of-checkout"
    alias.symlink_to(env.work)
    r = record_for(str(alias))
    journal_of(log_dir).commit(r)
    env.node = node = make_node(env, log_dir=log_dir)
    node.hello()
    sid = start(env, "first")["session_id"]
    tick(env, times=2)
    assert node.session_spawner.calls == [], "it waits: the restored launch holds the checkout"
    bodies = _bodies(node)
    node.hello()
    [held] = bodies[-1]["held_checkouts"]
    assert held["checkout"] == str(alias) and "restored at this node's start" in held["reason"]
    assert held["waiting_sessions"] == [sid]
    assert [h["launch"] for h in bodies[-1]["held_launches"]] == [r.launch_id], "the launch's own view, kept"
    assert show(env, sid)["waiting_on_node"]["reason"] == held["reason"]


def test_sol_f3_a_run_waiting_on_a_restored_checkout_through_an_alias_says_why(nenv, tmp_path):
    from agent_comms import dispatch
    alias = tmp_path / "alias-of-node-checkout"
    alias.symlink_to(nenv.node_dir)
    journal_of(nenv.node.log_dir).commit(record_for(str(alias)))
    node = fresh_node(nenv)
    assign_a_run(nenv)
    node.tick()
    assert nenv.node_spawner.calls == []
    node.hello()
    [run] = [x for x in dispatch.list_runs(nenv.board, nenv.p["human"]) if x.get("node") == "laptop"]
    assert "restored at this node's start" in run["waiting_on_node"]["reason"]
    assert run["waiting_on_node"]["checkout"] == str(alias)


def test_bot_one_more_run_than_the_limit_waiting_on_one_held_checkout_keeps_it_held_at_the_hub(nenv):
    """(The Codex review bot's finding, node side) The node cuts each waiter list to the protocol's limit
    (`nodes.MAX_ITEMS`: 200, not the 50 the finding named; the fault is the same one item past it), in its own order
    (runs in the order they were assigned, sessions in the order it opened them): the held checkout stays at the hub
    with the first MAX_ITEMS waiters; the rest show no reason there."""
    from agent_comms import node as node_mod, nodes
    assert node_mod.MAX_WAITERS == nodes.MAX_ITEMS, "the node's limit is the hub's"
    _held_live(nenv.node, nenv.node_dir)
    rids = [f"run-{i:03d}" for i in range(nodes.MAX_ITEMS + 1)]
    nenv.node.waiting_runs = {rid: nenv.node_dir for rid in rids}
    [held] = nenv.node._held_checkouts()
    assert held["waiting_runs"] == rids[:nodes.MAX_ITEMS]
    nenv.node.hello()
    [kept] = nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["held_checkouts"]
    assert kept["waiting_runs"] == rids[:nodes.MAX_ITEMS] and "not proved gone" in kept["reason"]


def test_bot_the_hub_cuts_an_oversized_waiter_list_and_still_drops_a_malformed_one(nenv):
    """(The bot's finding, hub side) Through the hub's real hello route: a node of another version that sends one
    waiter past the limit keeps its held checkout, cut to the limit; a malformed waiter (not a string id) still drops
    the entry."""
    from agent_comms import nodes
    body = {"projects": ["/work/repo"], "runners": ["grok"], "max_concurrent": 1}
    sids = [f"s{i:03d}" for i in range(nodes.MAX_ITEMS + 1)]
    entry = {"checkout": "/x", "reason": "r", "session": None, "waiting_sessions": sids, "waiting_runs": []}
    r = nenv.node.client.request("POST", "/api/nodes/hello", json=body | {"held_checkouts": [entry]})
    assert r.status_code == 200, r.text
    [kept] = nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["held_checkouts"]
    assert kept["waiting_sessions"] == sids[:nodes.MAX_ITEMS]
    bad = dict(entry, waiting_sessions=sids[:3] + [7])
    r = nenv.node.client.request("POST", "/api/nodes/hello", json=body | {"held_checkouts": [bad]})
    assert r.status_code == 200 and "held_checkouts" not in nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")


def _cut_by_one(nenv):
    from agent_comms import nodes
    _held_live(nenv.node, nenv.node_dir)
    rids = [f"run-{i:03d}" for i in range(nodes.MAX_ITEMS + 1)]
    nenv.node.waiting_runs = {rid: nenv.node_dir for rid in rids}
    return rids


def test_p4_a_cut_waiter_list_says_how_many_were_left_out_at_the_hub_and_in_node_held(nenv, tmp_path, capsys):
    """(C3-2b-6, Part 0, P4) One run more than the limit waits on a held checkout. The node's entry keeps the first
    MAX_ITEMS waiters and says how many it left out (1). The hello sends that count apart from the entry (whose keys
    stay exactly the five every hub requires); the hub keeps it on the held checkout; `board node-held` says it."""
    from agent_comms import nodes
    rids = _cut_by_one(nenv)
    [held] = nenv.node._held_checkouts()
    assert held["waiting_runs"] == rids[:nodes.MAX_ITEMS] and held["waiting_cut"] == 1
    bodies = _bodies(nenv.node)
    nenv.node.hello()
    [sent] = bodies[-1]["held_checkouts"]
    assert set(sent) == nodes._CHECKOUT_KEYS, "the entry's keys are exactly the ones every hub requires"
    assert bodies[-1]["held_checkouts_cut"] == [{"checkout": held["checkout"], "waiting_cut": 1}]
    [kept] = nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["held_checkouts"]
    assert kept["waiting_cut"] == 1 and kept["waiting_runs"] == rids[:nodes.MAX_ITEMS]
    d = tmp_path / "view"
    node_release.publish(d, [], checkouts=nenv.node._held_checkouts())
    assert "(and 1 more waiting, not listed)" in _node_held(d, capsys)


def test_p4_an_older_hub_refuses_the_count_once_and_keeps_the_held_checkout(nenv, caplog):
    """(Part 0, P4) New node, older hub: the hub answers 422 to the unknown field. The node sends the held checkout
    again without it, said once in its log, and never sends the count to that hub again; the hub keeps the checkout."""
    from agent_comms import nodes
    _cut_by_one(nenv)
    node = nenv.node
    real, seen = node.client.request, []

    def older(method, path, **kw):
        body = kw.get("json") or {}
        if path == "/api/nodes/hello":
            seen.append(("held_checkouts_cut" in body, "held_checkouts" in body))
            if "held_checkouts_cut" in body:
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    node.client = SimpleNamespace(request=older)
    caplog.set_level(logging.WARNING, logger="agent_comms.node")
    node.hello()
    node.hello()
    assert seen == [(True, True), (False, True), (False, True)], seen
    said = [r for r in caplog.records if "count of waiters cut" in r.getMessage()]
    assert len(said) == 1
    [kept] = nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["held_checkouts"]
    assert "waiting_cut" not in kept and "not proved gone" in kept["reason"]


def test_p4_an_older_node_sends_no_count_and_a_malformed_one_is_dropped(nenv):
    """(Part 0, P4) Older node, new hub: a hello with no count keeps the held checkout as before (no `waiting_cut`). A
    count that is not one, or that names no held checkout, is dropped, never a refusal."""
    from agent_comms import nodes
    body = {"projects": ["/work/repo"], "runners": ["grok"], "max_concurrent": 1}
    entry = {"checkout": "/x", "reason": "r", "session": None, "waiting_sessions": [], "waiting_runs": ["a"]}
    for cut in (None, [{"checkout": "/x", "waiting_cut": 0}], [{"checkout": "/x", "waiting_cut": "3"}],
                [{"checkout": "/y", "waiting_cut": 3}], [{"checkout": "/x", "waiting_cut": 3, "extra": 1}], "s"):
        extra = {} if cut is None else {"held_checkouts_cut": cut}
        r = nenv.node.client.request("POST", "/api/nodes/hello", json=body | {"held_checkouts": [entry]} | extra)
        assert r.status_code == 200, r.text
        [kept] = nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["held_checkouts"]
        assert kept == entry, (cut, kept)


@pytest.mark.parametrize("left", ["checkouts only", "closed only"])
def test_n6_a_view_left_by_a_node_that_has_stopped_says_so_whatever_it_holds(tmp_path, capsys, left):
    """(The independent reviewer's nit 6) A status file left by a node that has exited (no consumer lock held) with
    only live checkouts, or only a closed admission, says it is a stopped node's view."""
    d = tmp_path / "logs"
    if left == "checkouts only":
        node_release.publish(d, [], checkouts=[{"checkout": "/x", "reason": "r", "session": None,
                                                "waiting_sessions": [], "waiting_runs": []}])
    else:
        node_release.publish(d, [], closed="the journal cannot be read")
    assert not node_release.consuming(d)
    out = _node_held(d, capsys)
    assert "this view is from a node that has stopped" in out, out
    from agent_comms import supervisor_state
    _, own = supervisor_state.take(d, environ={})       # (a node running on it: its data-directory lock held)
    try:
        assert node_release.node_running(d)
        assert "this view is from a node that has stopped" not in _node_held(d, capsys), "a live node's view"
    finally:
        for fd in own.fds:
            os.close(fd)


def test_r2_nothing_held_sends_the_hello_it_sent_before(nenv):
    bodies = _bodies(nenv.node)
    nenv.node.hello()
    assert "held_checkouts" not in bodies[-1] and "admission_closed" not in bodies[-1]


def test_r2_an_older_hub_refuses_the_new_fields_once_and_never_gets_them_again(nenv, caplog):
    node = nenv.node
    _held_live(node, nenv.node_dir)
    node.groups.close_admission("x")
    real, seen = node.client.request, []

    def older(method, path, **kw):
        body = kw.get("json") or {}
        if path == "/api/nodes/hello":
            seen.append(sorted(k for k in ("admission_closed", "held_checkouts") if k in body))
            if "admission_closed" in body or "held_checkouts" in body:
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    node.client = SimpleNamespace(request=older)
    caplog.set_level(logging.WARNING, logger="agent_comms.node")
    node.hello()
    node.hello()
    assert seen == [["admission_closed", "held_checkouts"], ["held_checkouts"], [], []]
    said = [r for r in caplog.records if "it runs an older version" in r.getMessage()]
    assert len(said) == 2


def test_r2_the_hub_drops_a_malformed_entry_and_an_older_nodes_session_shows_nothing(nenv):
    from agent_comms import nodes
    good = {"checkout": "/x", "reason": "r", "session": None, "waiting_sessions": [], "waiting_runs": ["a"]}
    for bad in ({"checkout": "x"}, dict(good, checkout="rel"), dict(good, extra=1), dict(good, waiting_runs="a"), "s"):
        assert nodes._held_checkouts([bad, good]) == [good], bad
    assert nodes.waiting_on_node({"held_checkouts": [good]}, run_id="a") == {"checkout": "/x", "reason": "r"}
    assert nodes.waiting_on_node({}, session_id="s", waiting=True) is None, "an older node says nothing"
    body = {"projects": ["/work/repo"], "runners": ["grok"], "max_concurrent": 1}
    for bad in ({"admission_closed": "a\nb"}, {"admission_closed": 3}, {"held_checkouts": [{"checkout": "x"}]}):
        r = nenv.node.client.request("POST", "/api/nodes/hello", json=body | bad)
        assert r.status_code == 200, r.text
        info = nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")
        assert "admission_closed" not in info and "held_checkouts" not in info, bad


# ---------------------------------------------------------------- R5 S4: the status owner on its own schedule


def test_r5_s4_the_watch_steps_on_its_own_thread_while_a_hub_call_hangs(nenv):
    r = record_for(nenv.node_dir)
    journal_of(nenv.node.log_dir).commit(r)
    node = fresh_node(nenv)
    steps, real_step = [], node.restored.step
    node.restored.step = lambda: (steps.append(time.monotonic()), real_step())[1]
    gate, entered = threading.Event(), threading.Event()
    real_call = node._call

    def hanging(method, path, **kw):
        if path == "/api/nodes/assignments":
            entered.set()
            assert gate.wait(30)
        return real_call(method, path, **kw)
    node._call = hanging
    node.start_status()
    try:
        t = threading.Thread(target=node.tick, daemon=True)
        t.start()
        assert entered.wait(10)
        before = len(steps)
        time.sleep(2.5)
        assert len(steps) - before >= 2, "stepped while the hub call hung"
        gate.set()
        t.join(30)
        node.stop_status()
        node._status_thread.join(10)
        n = len(steps)
        node.tick()     # (with its own thread, the tick no longer steps it)
        assert len(steps) == n
    finally:
        gate.set()
        node.stop_status()


def test_r5_s4_the_status_threads_stop_within_their_bound_at_shutdown_while_a_hub_call_hangs(nenv, monkeypatch):
    """(The lifecycle of the `node-status` and `node-status-publish` threads) While the node's loop is stuck in a hub
    call and the view's writer is stuck on disk, `shut_down` still stops: the status owner is joined, the stuck writer
    is waited for no longer than its bound, both are daemons (neither keeps the process alive), and the owner is
    started once only."""
    import time as _time
    from agent_comms import node as node_mod
    node = nenv.node
    _held_live(node, nenv.node_dir)                    # (something to publish: a writer will be started)
    hub, disk = threading.Event(), threading.Event()
    real_call = node._call
    monkeypatch.setattr(node, "_call", lambda method, path, **kw: hub.wait(60) and real_call(method, path, **kw))
    monkeypatch.setattr(node_release, "publish", lambda *a, **k: disk.wait(60))
    monkeypatch.setattr(node_mod, "STATUS_JOIN_SECONDS", 0.5)
    try:
        node.start_status()
        assert node._status_thread.daemon and node._status_thread.is_alive()
        first = node._status_thread
        node.start_status()
        assert node._status_thread is first, "started once"
        stuck = threading.Thread(target=node.tick, daemon=True)
        stuck.start()                                   # (the loop, stuck in a hub call)
        deadline = _time.monotonic() + 10
        while node._status_writer is None and _time.monotonic() < deadline:
            _time.sleep(0.02)
        assert node._status_writer is not None and node._status_writer.daemon, "a writer stuck on disk"
        began = _time.monotonic()
        node.stop_status(0.5)
        took = _time.monotonic() - began
        assert not first.is_alive(), "the owner joined"
        assert took < 0.5 + 0.5 + 1.5, f"within its bound, whatever the hub and the disk do ({took:.2f} s)"
        node.start_status()
        assert node._status_thread is first, "never started again once stopped"
        assert stuck.is_alive(), "(the hub call still hangs: nothing waited for it)"
    finally:
        hub.set()
        disk.set()


def test_r5_s4_shut_down_asks_the_status_threads_to_stop_first_and_joins_them_last(nenv, monkeypatch):
    """(Sol's review of 16d6c16, finding 1: restated) the status threads are only ASKED to stop before the first TERM
    (never a wait there); they are joined at the very end, within what is left of the shutdown's grace."""
    from agent_comms import node as node_mod
    order = []
    monkeypatch.setattr(nenv.node, "request_status_stop", lambda: order.append("ask"))
    monkeypatch.setattr(nenv.node, "join_status", lambda timeout: order.append(("join", timeout)))
    monkeypatch.setattr(nenv.node, "signal_runs", lambda: order.append("TERM"))
    node_mod.shut_down(nenv.node)
    assert order[:2] == ["ask", "TERM"] and order[-1][0] == "join", order
    assert 0 <= order[-1][1] <= node_mod.STATUS_JOIN_SECONDS


def test_r5_s4_a_blocked_status_writer_never_delays_the_first_term(nenv, monkeypatch):
    """(Sol's review of 16d6c16, finding 1) With the status owner running and its writer stuck on disk, the shutdown's
    first TERM goes at once, and the whole shutdown is longer by at most the status threads' bound."""
    import time as _time
    from agent_comms import node as node_mod
    node = nenv.node
    _held_live(node, nenv.node_dir)
    disk = threading.Event()
    monkeypatch.setattr(node_release, "publish", lambda *a, **k: disk.wait(60))
    try:
        node.start_status()
        deadline = _time.monotonic() + 10
        while not (node._status_writer is not None and node._status_writer.is_alive()) and \
                _time.monotonic() < deadline:
            _time.sleep(0.02)
        assert node._status_writer is not None and node._status_writer.is_alive(), "a writer stuck on disk"
        term = []
        real_signal = node.signal_runs
        monkeypatch.setattr(node, "signal_runs", lambda: (term.append(_time.monotonic()), real_signal())[1])
        began = _time.monotonic()
        node_mod.shut_down(node)
        took = _time.monotonic() - began
        assert term and term[0] - began < 0.3, f"the first TERM went at once ({term[0] - began:.2f} s)"
        assert took < node_mod.STATUS_JOIN_SECONDS + 2.0, f"longer by at most the bound ({took:.2f} s)"
        assert not node._status_thread.is_alive(), "the owner joined"
    finally:
        disk.set()


def test_r5_s4_a_failed_first_hello_stops_the_status_threads(tmp_path, monkeypatch):
    """(Sol's review of 16d6c16, finding 2) The status thread starts before the first hello; a hello that fails stops
    and joins it (bounded) before the exception goes on, as it went before."""
    from agent_comms import config as config_mod
    from agent_comms import node as node_mod
    calls = []

    class Fake:
        sessions = None

        def __init__(self, *a, **k):
            pass

        def recover(self):
            calls.append("recover")

        def status_step(self):
            calls.append("step")

        def start_status(self):
            calls.append("start")

        def hello(self):
            raise httpx.ConnectError("hub unreachable")

        def stop_status(self, timeout=None):
            calls.append("stop")
    monkeypatch.setattr(config_mod, "home", lambda: tmp_path)
    monkeypatch.setattr(config_mod.Settings, "load", classmethod(lambda cls: type("S", (), {"dispatch": {}})()))
    monkeypatch.setattr(node_mod.DispatchConfig, "from_dict", staticmethod(lambda d, settings=None: object()))
    monkeypatch.setattr(node_mod, "log_to_stderr", lambda: None)
    monkeypatch.setattr(node_mod.signal, "signal", lambda *a: None)     # (no handler installed in the test process)
    from agent_comms import supervisor_state
    monkeypatch.setattr(supervisor_state, "take", lambda d, environ=None: (supervisor_state.resolve(d, environ={}),
                                                                          supervisor_state.Ownership(())))
    monkeypatch.setattr(node_mod, "Node", Fake)
    with pytest.raises(httpx.ConnectError):
        node_mod._run("http://hub", "t", latch=node_mod.ShutdownLatch())
    assert calls == ["recover", "step", "start", "stop"], calls


def test_r5_s4_readers_get_a_snapshot_without_release_tokens(nenv):
    r = record_for(nenv.node_dir, boot=OTHER_BOOT)      # (a person's at once: it has a release token)
    journal_of(nenv.node.log_dir).commit(r)
    node = fresh_node(nenv)
    node.status_step()
    assert node.restored.token_of(r.launch_id) is not None
    [h] = node.status_snapshot["held_launches"]
    assert set(h) == {"launch", "checkout", "session", "reason", "final"} and h["final"] is True


# ---------------------------------------------------------------- R8: the boot identity, refused requests, the lock


def test_r8_an_unreadable_boot_identity_is_not_reported_as_a_restart(tmp_path):
    r = record_for(tmp_path)
    w = shimrestore.Restored(node_groups.Groups(), journal_of(tmp_path / "logs"), [r], None, time.monotonic, 1.0)
    assert w.final[r.launch_id] == shimrestore.BOOT_UNKNOWN != shimrestore.REBOOTED


def _final_watch(tmp_path, consumer=0):
    from test_shim_restart import step_until  # noqa: F401
    r = record_for(tmp_path, boot=OTHER_BOOT)
    journal_of(tmp_path / "logs").commit(r)
    groups = node_groups.Groups()
    groups.restore_held(r.token, [r.checkout_key], r.cwd)
    w = shimrestore.Restored(groups, journal_of(tmp_path / "logs"), [r], "this-boot", time.monotonic, 1.0,
                             data_dir=tmp_path / "logs", consumer=consumer)
    return r, w


def _step_until(w, cond, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        w._next_poll = float("-inf")
        w.step()
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_r8_a_refused_request_is_shown_and_left_for_the_node_to_log(tmp_path):
    r, w = _final_watch(tmp_path, consumer=node_release.hold(tmp_path / "logs"))
    node_release.ask(tmp_path / "logs", r.launch_id, r.cwd, "f" * 32)          # (a stale token)
    node_release.ask(tmp_path / "logs", "e" * 32, r.cwd, "f" * 32)             # (a launch not held here)
    assert _step_until(w, lambda: len(w.refusals) == 2)
    assert dict(w.refusals) == {r.launch_id: shimrestore.STALE_TOKEN, "e" * 32: shimrestore.NOT_HELD_HERE}
    assert w.held()[0]["request"] == shimrestore.STALE_TOKEN
    assert w.released == [] and w.groups.blocked(r.cwd)


def test_r8_a_watch_without_the_consumer_lock_takes_nothing_and_takes_the_lock_again(tmp_path, monkeypatch):
    r, w = _final_watch(tmp_path, consumer=None)
    tries, real, allow = [], node_release.hold, threading.Event()
    monkeypatch.setattr(node_release, "hold", lambda d: tries.append(1) or (real(d) if allow.is_set() else None))
    asked = node_release.ask(tmp_path / "logs", r.launch_id, r.cwd, w.token_of(r.launch_id))
    assert _step_until(w, lambda: len(tries) >= 2)
    time.sleep(0.5)                             # (no step meanwhile: the last take job, without the lock, finishes)
    assert asked.exists() and w._consumer is None, "nothing taken without the lock"
    allow.set()                                 # (the lock can be taken now)
    assert _step_until(w, lambda: r.launch_id in w.released)
    assert w._consumer is not None or w.pending == {}


def test_r8_another_launchs_partial_record_never_stalls_a_release(tmp_path):
    r, w = _final_watch(tmp_path, consumer=node_release.hold(tmp_path / "logs"))
    (Path(w.journal.directory) / f"{shimjournal.new_launch_id()}.json").write_bytes(b"{cut")
    assert w.release_by_person(r.launch_id, r.cwd, w.token_of(r.launch_id))
    assert _step_until(w, lambda: r.launch_id in w.released), w.held()


# ---------------------------------------------------------------- R5 S2: a partial marker that completes


@darwin
def test_r5_s2_a_marker_read_half_written_is_no_proof_yet_and_releases_once_whole(kit):
    from test_groupshim import shim_exit, WAIT
    from test_shim_launch import Env
    from test_shim_restart import restart, step_until
    env = Env(kit)
    launch = env.launch(["/bin/sh", "-c", "exit 0"])
    from agent_comms import groupshim
    assert shim_exit(launch.handle) == groupshim.EXIT_EMPTY
    [rec] = env.journal.load()
    marker = Path(rec.marker)
    whole = marker.read_bytes()
    marker.write_bytes(whole[: len(whole) // 2])        # (read while its supervisor writes it)
    groups, watch = restart(env)
    assert step_until(watch, lambda: "its last read" in watch.held()[0]["reason"]), watch.held()
    assert not watch.held()[0]["final"] and groups.blocked(env.cwd)
    marker.write_bytes(whole)                           # (the supervisor finished writing)
    assert step_until(watch, lambda: launch.launch_id in watch.released, timeout=WAIT), watch.held()
    assert not groups.blocked(env.cwd)
