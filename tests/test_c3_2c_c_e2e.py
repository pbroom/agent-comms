"""Ownership C3-2c-c part 1, end to end: BOTH seams set (tests/test_c3_2c_b_3_e2e.py's harness: the real hub and its
dispatcher, a node with a real supervisor, the stand-in CLI). A person releases on the hub an attempt whose node went
silent; the dispatcher settles it once; then the old node comes back with its CLI still running, live or after a
restart that replays its release from its outbox: it stops its own attempt (the run is no longer listed for it), its
release is answered with the person's committed record and taken, and nothing is settled again. The drain checks read
the same state: "no" while the attempt is held, "yes" once all of it is gone. DESIGN_NOTES "Ownership C3-2c-c
part 1"."""
from __future__ import annotations

import json
import sys

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import drain, node_runs, nodes, run_outbox  # noqa: E402

from test_c3_2c_b_3_e2e import e2e  # noqa: E402,F401
from test_supervised_runs import wait_for  # noqa: E402


@pytest.mark.parametrize("how", ["the-node-returns", "its-release-replayed-after-a-restart"])
def test_c3_2c_c_e2e_a_persons_release_stands_when_the_old_node_comes_back(e2e, how):
    w = e2e("placeholder")
    go_on = w.tmp / "go-on"
    w.words = f"out up hold {go_on}"
    w.node = w.make_node()
    rid, a, _ = w.publish()
    assert w.tick_until(lambda: (w.hub_run(rid) or {}).get("state") == "running")
    sr = w.node.running[rid].sup
    assert wait_for(lambda: sr.launch.handle.cli_pid is not None)
    db_path, data = w.env.settings.db_path, w.node.log_dir
    assert drain.hub(db_path)["pending"] == [{"run_id": rid, "attempt": a, "why": "not released (running)"}]
    assert [p["attempt"] for p in drain.node(data, environ={})["pending"]] == [a]

    # The node goes silent (it is not ticked; its CLI runs on). The hub holds the run past NODE_LOST_SECONDS.
    w.env.clock.advance(nodes.NODE_LOST_SECONDS + 60)
    w.env.d.tick()
    assert rid in w.env.d.running and w.hub_run(rid)["state"] == "running"
    settled = []
    real = w.env.d._request_failure
    w.env.d._request_failure = lambda *x, **k: (settled.append(x), real(*x, **k))[1]
    human = w.env.p["human"]
    v = nodes.release_view(w.env.board, human, rid, a)
    assert v["refused"] is None and v["contact_recent"] is False
    nodes.release_attempt(w.env.board, human, rid, a, seen=v["seen"], reason="the laptop is gone",
                          old_node_fenced=True, workload_safe=True)
    committed = w.hub_run(rid)
    for _ in range(2):
        w.env.d.tick()
    rec = w.drec(rid)
    assert (rec["status"], rec["exit_code"], rec["released_attempt"]) == ("exited", -1, a) and len(settled) == 1
    assert drain.hub(db_path)["drained"] == "yes"
    assert drain.node(data, environ={})["drained"] == "no", "the node's own record of it is still there"

    if how == "its-release-replayed-after-a-restart":
        real_call = w.node._call

        def lost_answers(method, path, **kw):
            if method == "POST" and kw.get("json", {}).get("state") == "ended":
                raise ConnectionError("the answer is lost")
            return real_call(method, path, **kw)
        w.node._call = lost_answers

        def sealed() -> bool:
            entries, _ = w.node.outbox.load()
            return [(d.phase, d.sealed) for d in entries] == [(run_outbox.SENDABLE, True)]
        assert w.tick_until(sealed), "it stopped its attempt (not listed), proved it gone and kept its release"
        w.node.run_owner.end(5)                             # (the node dies; a new one starts on the same state)
        w.node = w.make_node()
    answers, everything = [], []
    node_call = w.node._call

    def heard(method, path, **kw):
        got = node_call(method, path, **kw)
        everything.append(json.dumps(got))      # (every answer this node gets: hello, listing, reports)
        if method == "POST" and kw.get("json", {}).get("state") == "ended":
            answers.append((kw["json"]["attempt"], kw["json"]["released_by"], got))
        return got
    w.node._call = heard
    # The node comes back: the run is not listed for it; its attempt is stopped, proved gone, released, and the release
    # (live, or replayed by the restarted node) is answered with the person's committed record and taken.
    assert w.tick_until(lambda: sr.state == node_runs.RELEASED and rid not in w.node.sup_unreported
                        and w.node.outbox.load() == ([], [])), "taken, never sent for ever"
    assert sr.launch.handle.shim_poll() is not None and rid not in w.node.running
    # (The independent review of 46d9e19, nit 4) answered with the committed disposition, never the person's words
    to_node = {k: v for k, v in committed.items() if k != "person_release"}
    assert answers == [(a, "proof", to_node)], "sent once, answered with the person's committed release"
    assert everything and not [x for x in everything if "the laptop is gone" in x or '"human"' in x]
    assert w.hub_run(rid) == committed and w.drec(rid) == rec and len(settled) == 1
    for _ in range(2):
        w.node.tick()
        w.env.d.tick()
    assert w.hub_run(rid) == committed and w.drec(rid) == rec and len(settled) == 1
    assert nodes.assignments(w.env.board, w.env.p["laptop"])["runs"] == []
    assert drain.node(data, environ={})["drained"] == "yes" and drain.hub(db_path)["drained"] == "yes"
