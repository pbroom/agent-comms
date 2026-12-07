"""Ownership C3-3: what a person sees of, and does about, a supervised launch the node restored and holds (R4, R7).
DESIGN_NOTES "Ownership C3-3: restore after restart (test-driven only)".

The real `Node`, its restore watch, the hub and `board node-held` / `board node-release` (cli `_node_held`, over the
node-local files of node_release.py), with the hosted-session tests' fake processes: no process is started. A record
with no restart evidence (a version-1-like record: no verifiers) is handed to a person at once, which is the case a
person's release is for; tests/test_shim_restart.py has the real supervisors."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agent_comms import cli, node_release, nodes, shimlaunch, shimrestore

from test_groupshim import wait_for
from test_hosted_sessions import make_node, msg, session_env, show, start, tick
from test_shim_restore import journal_of, record_for


def step(env, node, cond, timeout=10.0) -> bool:
    """The node's loop stepping its restore watch (the fake clock moved past each poll) until `cond`."""
    def once():
        env.clock.advance(shimrestore.POLL_SECONDS)
        node._restore_step()
        return cond()
    return wait_for(once, timeout, 0.02)


def held_node(tmp_path, with_session=True):
    """A hub, a session queued for the node's checkout, and the node RESTARTED over a journal holding a launch of that
    session in that checkout with no restart evidence."""
    env = session_env(tmp_path)
    sid = start(env, "first")["session_id"]     # (the first node never took a pass: no process for it)
    log_dir = env.tmp / "laptop-logs"
    r = record_for(env.work, session=sid if with_session else None)
    journal_of(log_dir).commit(r)
    env.node = node = make_node(env, log_dir=log_dir)
    assert step(env, node, lambda: node.restored.held() and node.restored.held()[0]["final"])
    return env, node, sid, r, log_dir


def published_final(log_dir, r) -> bool:
    """(C3-2c-b-2) The PUBLISHED view (what `board node-release` reads, written by a worker after the watch's own hold
    turns final) lists exactly this launch, for a person: what a person waits for before asking (as S5's pin waits)."""
    return [(h["launch"], h.get("final")) for h in node_release.held(log_dir) or []] == [(r.launch_id, True)]


def cmd(log_dir, name, **kw):
    return cli._node_held(SimpleNamespace(cmd=name, **kw), None, data_dir=log_dir)


def test_review_s5_from_the_nodes_construction_it_reads_release_requests(tmp_path):
    """(Independent review S5; the supervisor review fixes' check of its row) A node that restored launches holds the
    CONSUMER lock from its construction: before its first step, before any of its threads and before its first hello,
    `board node-release` already sees a node that reads requests (the retry of R8 N4 only covers a lock that could not
    be taken then). Without it, a person who asks at once would be told no node reads requests."""
    env = session_env(tmp_path)
    log_dir = env.tmp / "laptop-logs"
    journal_of(log_dir).commit(record_for(env.work))
    env.node = node = make_node(env, log_dir=log_dir)
    assert node.restored is not None and node.restored.deadline is None, "not one step taken yet"
    assert node_release.consuming(log_dir), "a node reads requests from its construction"


def test_r7_the_sessions_message_waits_the_hub_shows_why_and_only_the_persons_release_starts_a_process(
        tmp_path, capsys):
    env, node, sid, r, log_dir = held_node(tmp_path)
    node.hello()
    assert show(env, sid)["held_by_node"] == {"checkout": str(env.work), "reason": shimlaunch.RESTART_LEGACY,
                                              "final": True}, "the hub shows the session held, and why"
    tick(env, times=3)
    assert node.session_spawner.calls == [] and msg(env, sid, 1)["delivered_at"] is None, "the message waits"
    # (C3-2c-b-2) the PUBLISHED view lists it for a person (not merely a view, which can still say "being proved")
    assert step(env, node, lambda: published_final(log_dir, r)), node_release.held(log_dir)
    cmd(log_dir, "node-held")
    out = capsys.readouterr().out
    assert r.launch_id in out and str(env.work) in out and shimlaunch.RESTART_LEGACY in out and "for a person" in out
    with pytest.raises(SystemExit, match="--confirm-gone"):
        cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(env.work), confirm_gone=False)
    with pytest.raises(SystemExit, match="holds no such launch"):
        cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(tmp_path), confirm_gone=True)
    with pytest.raises(SystemExit, match="holds no such launch"):
        cmd(log_dir, "node-release", launch="e" * 32, checkout=str(env.work), confirm_gone=True)
    assert not (log_dir / node_release.REQUESTS).exists() or os.listdir(log_dir / node_release.REQUESTS) == [], \
        "nothing asked"
    for _ in range(3):
        env.clock.advance(shimrestore.POLL_SECONDS)
        node._restore_step()
    tick(env, times=2)
    assert node.session_spawner.calls == [] and node.groups.blocked(str(env.work)), "no timeout releases it"
    cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(env.work), confirm_gone=True)
    assert step(env, node, lambda: r.launch_id in node.restored.released)
    assert journal_of(log_dir).load() == [] and not node.groups.blocked(str(env.work))
    node.hello()
    assert "held_by_node" not in show(env, sid)
    tick(env, times=2)
    assert len(node.session_spawner.calls) == 1, "a new process only after the release"
    assert step(env, node, lambda: node_release.held(log_dir) == [])
    cmd(log_dir, "node-held")
    assert "no supervised launch is held" in capsys.readouterr().out


def test_p6_node_held_with_nothing_held_says_whether_a_node_runs_here(tmp_path, capsys):
    """(C3-2b-5, Part 0, P6, from the deploy of 4d09c3a) Nothing held and no view published (a healthy node publishes
    none): while a node process runs on the data directory (its `node.lock`, taken here as `_run` takes it), `board
    node-held` says the node running here holds nothing; once it has stopped (the lock let go), it says no node runs
    here. Never "no running node" while one runs."""
    from agent_comms import supervisor_state
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _state, own = supervisor_state.take(log_dir)
    try:
        assert node_release.node_running(log_dir) and node_release.held(log_dir) is None
        cmd(log_dir, "node-held")
        out = capsys.readouterr().out
        assert out == "no supervised launch is held on this machine: the node running here holds nothing\n", out
    finally:
        for fd in own.fds:
            os.close(fd)
    assert not node_release.node_running(log_dir)
    cmd(log_dir, "node-held")
    out = capsys.readouterr().out
    assert out == "no supervised launch is held on this machine (no node runs here now)\n" + cli._where_read(log_dir) \
        + "\n", out


def _where(home, log_dir, source, state=None) -> str:
    """(F4) The two lines `_where_read` says, spelt out here so the wording itself is pinned."""
    shell = ("AGENT_COMMS_SUPERVISOR_STATE as set in this shell" if state else
             "AGENT_COMMS_SUPERVISOR_STATE is not set in this shell; the node's LaunchAgent may set it")
    return (f"  read here: board home {home} ({source}); node log directory {log_dir}; supervision state as "
            f"resolved for this invocation {state or os.path.realpath(log_dir)} ({shell})\n"
            "  a node of another installation is not seen from here: run this again with AGENT_COMMS_HOME set to "
            "that node's board home (the AGENT_COMMS_HOME its LaunchAgent sets)")


@pytest.mark.parametrize("home_set", [True, False, ""], ids=["home-set", "home-unset", "home-empty"])
def test_sw_f4_node_held_with_no_node_running_says_where_it_read_and_how_to_point_it(tmp_path, capsys, monkeypatch,
                                                                                    home_set):
    """(Switch follow-ups, F4) `board node-held` run without AGENT_COMMS_HOME from outside the node's checkout read
    another installation's location and said "(no node runs here now)" while a node ran. Which installation was meant is
    not guessed: whenever it finds no running node it says the location it read (the board home and where that came
    from, the node log directory, the supervision state directory as `supervisor_state.resolve` puts it) and how to
    point it at another. While a node runs there, nothing more is said (test_p6_...). (C3-2c-a, P0-2) Set but EMPTY,
    the home is the current directory (`config.home()`, unchanged): said so, never "is not set"."""
    from agent_comms import config, supervisor_state
    monkeypatch.delenv(supervisor_state.ENV, raising=False)
    if home_set == "":
        monkeypatch.setenv("AGENT_COMMS_HOME", "")
        home, source = Path("."), "AGENT_COMMS_HOME is set but empty: the current directory"
        assert config.home() == home
    elif home_set:
        monkeypatch.setenv("AGENT_COMMS_HOME", str(tmp_path / "home"))
        home, source = tmp_path / "home", "AGENT_COMMS_HOME"
    else:
        monkeypatch.delenv("AGENT_COMMS_HOME", raising=False)
        home, source = config.REPO_ROOT, "AGENT_COMMS_HOME is not set: this board command's own installation"
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    cmd(log_dir, "node-held")
    assert capsys.readouterr().out == ("no supervised launch is held on this machine (no node runs here now)\n"
                                       + _where(home, log_dir, source) + "\n")
    # an external supervision state, as the installer sets it: the location the resolver gives is said
    monkeypatch.setenv(supervisor_state.ENV, str(tmp_path / "state"))
    cmd(log_dir, "node-held")
    assert _where(home, log_dir, source, os.path.realpath(tmp_path / "state")) in capsys.readouterr().out
    monkeypatch.delenv(supervisor_state.ENV)
    # a stale view (its node stopped), closed-only and with a held launch: said with the location too
    node_release.publish(log_dir, [], closed="admission closed for a test")
    cmd(log_dir, "node-held")
    assert capsys.readouterr().out == (
        "admission closed: this node starts no session and no run: admission closed for a test\n"
        "(no running node reads release requests here now: this view is from a node that has stopped)\n"
        + _where(home, log_dir, source) + "\n")
    node_release.publish(log_dir, [{"launch": "e" * 32, "checkout": "/x", "session": None, "reason": "r",
                                    "final": True, "shim_pid": None}])
    cmd(log_dir, "node-held")
    out = capsys.readouterr().out
    assert out.endswith("(no running node reads release requests here now: this view is from a node that has "
                        "stopped)\n" + _where(home, log_dir, source) + "\n"), out


def test_sw_f4_node_release_with_no_node_running_says_where_it_read(tmp_path, monkeypatch):
    """(Switch follow-ups, F4) `board node-release` had the same trap: with no node running at the location it read, its
    refusal ("no running node ... reads release requests") now says that location and how to point it at another; with
    a node running there that does not read requests (nothing restored), the refusal is as before."""
    from agent_comms import supervisor_state
    monkeypatch.delenv(supervisor_state.ENV, raising=False)
    monkeypatch.setenv("AGENT_COMMS_HOME", str(tmp_path / "home"))
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    with pytest.raises(SystemExit) as e:
        cmd(log_dir, "node-release", launch="e" * 32, checkout=str(tmp_path), confirm_gone=True)
    assert str(e.value).endswith("ask again once it lists one for a person)\n"
                                 + _where(tmp_path / "home", log_dir, "AGENT_COMMS_HOME")), str(e.value)
    _state, own = supervisor_state.take(log_dir)
    try:
        with pytest.raises(SystemExit) as e:
            cmd(log_dir, "node-release", launch="e" * 32, checkout=str(tmp_path), confirm_gone=True)
        assert str(e.value).endswith("ask again once it lists one for a person)"), str(e.value)
    finally:
        for fd in own.fds:
            os.close(fd)


def test_r6_a_request_for_a_launch_not_held_here_or_a_malformed_one_acts_on_nothing(tmp_path):
    env, node, sid, r, log_dir = held_node(tmp_path)
    node_release.ask(log_dir, "e" * 32, str(env.work), "1" * 32)    # (another launch: one this node does not hold)
    # A request that is valid in every way (this version, the current final entry's token, the right checkout) BUT the
    # asker's confirmation that the group is gone: dropped, never acted on (only that clause refuses it)
    bad = log_dir / node_release.REQUESTS / f"{r.launch_id}.json"
    bad.write_text(json.dumps({"v": node_release.REQUEST_VERSION, "launch": r.launch_id, "checkout": str(env.work),
                               "group_gone": False, "token": node.restored.token_of(r.launch_id)}) + "\n")
    assert step(env, node, lambda: os.listdir(log_dir / node_release.REQUESTS) == [])
    for _ in range(3):
        env.clock.advance(shimrestore.POLL_SECONDS)
        node._restore_step()
    assert node.restored.ignored == ["e" * 32] and node.restored.released == []
    w = node.restored
    assert not any(r.launch_id in s for s in (w._asked, w.removing, w._person_ok, w.lift_owed)), \
        "the unconfirmed request never reached the person's release"
    assert [x.launch_id for x in journal_of(log_dir).load()] == [r.launch_id] and node.groups.blocked(str(env.work))
    node_release.ask(log_dir, r.launch_id, str(tmp_path), node.restored.token_of(r.launch_id))  # (another checkout)
    assert step(env, node, lambda: "another checkout" in node.restored.held()[0]["reason"])
    assert node.restored.released == [] and node.groups.blocked(str(env.work)), "the record's identity rechecked"


def test_r5_a_launch_from_before_a_reboot_with_no_proof_is_held_for_a_person_at_once_not_watched(tmp_path):
    """(R5) A reboot is not proof: a record of another boot whose supervisor left nothing is handed to a person at
    once (REBOOTED), never watched to a deadline and never released by the reboot."""
    env = session_env(tmp_path)
    log_dir = env.tmp / "laptop-logs"
    other_boot = "00000000-0000-4000-8000-000000000000"
    r = record_for(env.work, boot=other_boot, verifiers={"empty": "0" * 64, "never_started": "0" * 64})
    journal_of(log_dir).commit(r)
    env.node = node = make_node(env, log_dir=log_dir)
    assert step(env, node, lambda: node.restored.held() and node.restored.held()[0]["final"])
    assert node.restored.held()[0]["reason"] == shimrestore.REBOOTED and node.groups.blocked(str(env.work))


def test_review_s4_a_persons_release_is_logged_as_a_persons_with_its_identity(tmp_path, caplog, monkeypatch):
    """(Independent review, S4) The node's log is where a release is audited: a person's release is logged as a
    person's (never as its supervisor's proof), with the launch and checkout and nothing else."""
    import logging
    monkeypatch.setattr(node_release, "processes_in", lambda checkout: [])
    env, node, sid, r, log_dir = held_node(tmp_path)
    # (C3-2c-b-2) the PUBLISHED view lists it for a person (not merely a view, which can still say "being proved")
    assert step(env, node, lambda: published_final(log_dir, r)), node_release.held(log_dir)
    caplog.set_level(logging.INFO, logger="agent_comms.node")
    cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(env.work), confirm_gone=True)
    assert step(env, node, lambda: r.launch_id in node.restored.released)
    said = [rec.getMessage() for rec in caplog.records if r.launch_id in rec.getMessage() and "released" in
            rec.getMessage()]
    assert said == [f"a supervised launch restored from the journal was released by a person's request: launch "
                    f"{r.launch_id}, checkout {env.work}"], said
    assert not any("supervisor's proof" in rec.getMessage() for rec in caplog.records)


def test_review_s5_the_node_clears_a_stale_view_and_the_cli_says_when_no_node_reads(tmp_path, capsys):
    """(Independent review, S5) An earlier node process left its held view and an unread request, then stopped. A node
    that starts with an empty journal clears both (and creates nothing); `board node-release` then asks nothing and
    says no running node reads requests; `board node-held` lists nothing."""
    env = session_env(tmp_path)
    log_dir = env.tmp / "laptop-logs"
    node_release.publish(log_dir, [{"launch": "e" * 32, "checkout": str(env.work), "session": None,
                                     "reason": "waiting for its supervisor's proof", "final": False, "shim_pid": None}])
    node_release.ask(log_dir, "e" * 32, str(env.work), "1" * 32)
    env.node = make_node(env, log_dir=log_dir)
    assert env.node.restored is None
    assert not (log_dir / node_release.STATUS).exists() and os.listdir(log_dir / node_release.REQUESTS) == []
    with pytest.raises(SystemExit, match="no running node on this machine reads release requests"):
        cmd(log_dir, "node-release", launch="e" * 32, checkout=str(env.work), confirm_gone=True)
    assert os.listdir(log_dir / node_release.REQUESTS) == [], "nothing left for nobody to read"
    cmd(log_dir, "node-held")
    assert "no supervised launch is held" in capsys.readouterr().out


def test_review_s5_the_node_lets_go_of_requests_once_nothing_is_held(tmp_path, monkeypatch):
    """(Independent review, S5) While the node holds a launch it reads requests (its consumer lock); once nothing is
    held any more it writes the empty view and lets go, so `board node-release` refuses rather than leave a request
    nothing will read."""
    monkeypatch.setattr(node_release, "processes_in", lambda checkout: [])
    env, node, sid, r, log_dir = held_node(tmp_path)
    assert node_release.consuming(log_dir), "a node reads requests while it holds a launch"
    # (the PUBLISHED view, which `board node-release` reads, is written by a worker after the watch's own hold turns
    # final: wait for it to say so, as a person waits for `board node-held` to list it "for a person")
    assert step(env, node, lambda: [(h["launch"], h.get("final")) for h in node_release.held(log_dir) or []]
                == [(r.launch_id, True)]), node_release.held(log_dir)
    cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(env.work), confirm_gone=True)
    assert step(env, node, lambda: r.launch_id in node.restored.released and not node_release.consuming(log_dir))
    assert node_release.held(log_dir) == []
    with pytest.raises(SystemExit, match="no running node on this machine reads release requests"):
        cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(env.work), confirm_gone=True)


def test_review_s1_when_the_liveness_hint_cannot_be_told_the_cli_says_so_and_asks(tmp_path, capsys, monkeypatch):
    """(Independent review, S1) The liveness hint is a hint: when lsof gives no answer the CLI says it could not check
    and asks (the person's word and the node's checks stand); when it finds processes, it refuses (the real-supervisor
    pin in tests/test_shim_restart.py)."""
    monkeypatch.setattr(node_release, "processes_in", lambda checkout: None)
    env, node, sid, r, log_dir = held_node(tmp_path)
    # (C3-2c-b-2) the PUBLISHED view lists it for a person (not merely a view, which can still say "being proved")
    assert step(env, node, lambda: published_final(log_dir, r)), node_release.held(log_dir)
    cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(env.work), confirm_gone=True)
    out = capsys.readouterr().out
    assert "could not check for processes" in out and "asked:" in out
    monkeypatch.setattr(node_release, "processes_in", lambda checkout: [4242])
    with pytest.raises(SystemExit, match=r"processes still run in this checkout \(pids 4242\)"):
        cmd(log_dir, "node-release", launch=r.launch_id, checkout=str(env.work), confirm_gone=True)


def test_sol_r5_a_private_file_is_written_whole_or_not_at_all(tmp_path, monkeypatch):
    """(Sol's fifth review) The held view and a request are written whole: a write that takes one byte at a time is
    continued to the end; one that takes nothing raises, leaves the destination as it was, and leaves no temporary
    file behind."""
    real_write = os.write
    view = [{"launch": "a" * 32, "checkout": str(tmp_path), "session": None, "reason": "why " * 200, "final": True,
             "shim_pid": None, "release_token": "b" * 32}]
    monkeypatch.setattr(node_release.os, "write", lambda fd, data: real_write(fd, bytes(data[:1])))
    node_release.publish(tmp_path, view)
    node_release.ask(tmp_path, "a" * 32, str(tmp_path), "b" * 32)
    monkeypatch.setattr(node_release.os, "write", real_write)
    # (review fixes, R8: a held launch also carries its last refused request, none here)
    assert node_release.held(tmp_path) == [dict(h, request=None) for h in view], "every byte written"
    assert node_release.take(tmp_path) == [("a" * 32, str(tmp_path), "b" * 32)]
    monkeypatch.setattr(node_release.os, "write", lambda fd, data: 0)
    with pytest.raises(OSError):
        node_release.publish(tmp_path, [])
    monkeypatch.setattr(node_release.os, "write", real_write)
    assert node_release.held(tmp_path) == [dict(h, request=None) for h in view], "the destination as it was"
    assert [n for n in os.listdir(tmp_path) if n.endswith(".tmp")] == [], "no temporary file left"


def test_a_node_with_an_empty_journal_sends_the_hello_it_sent_before(tmp_path):
    env = session_env(tmp_path)
    bodies, real = [], env.node.client.request

    def request(method, path, **kw):
        if path == "/api/nodes/hello":
            bodies.append(dict(kw.get("json") or {}))
        return real(method, path, **kw)
    env.node.client = SimpleNamespace(request=request)
    assert env.node.restored is None
    env.node.hello()
    assert bodies and "held_launches" not in bodies[-1]
    assert "held_launches" not in nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")


def test_the_hub_keeps_only_well_formed_held_launches_and_never_refuses_the_hello_for_them(tmp_path):
    env = session_env(tmp_path)
    good = {"launch": "a" * 32, "checkout": "/work/x", "session": None, "reason": "why", "final": True}
    body = {"projects": ["/work/second"], "runners": ["claude-code"],
            "held_launches": [good, good | {"launch": "A" * 32}, good | {"checkout": "rel"},
                              good | {"reason": "a\nb"}, good | {"extra": 1}, "nope"]}
    r = env.laptop.post("/api/nodes/hello", json=body)
    assert r.status_code == 200, r.text
    assert nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")["held_launches"] == [good]
    r = env.laptop.post("/api/nodes/hello", json=body | {"held_launches": "nope"})
    assert r.status_code == 200 and "held_launches" not in nodes._get(env.board.conn, nodes.NODE_PREFIX + "laptop")


def test_a_hub_from_before_c3_3_gets_the_hello_without_the_held_launches_and_not_again(tmp_path, caplog):
    env, node, sid, r, log_dir = held_node(tmp_path)
    real, bodies = node.client.request, []

    def request(method, path, **kw):
        body = kw.get("json") or {}
        if path == "/api/nodes/hello":
            bodies.append("held_launches" in body)
            # (restated by the supervisor review fixes, Sol's finding 3: a restored launch's checkout is also in the
            # newer `held_checkouts`, which a hub from before C3-3 refuses too; it is dropped first, then this one)
            if "held_launches" in body or "held_checkouts" in body:
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    node.client = SimpleNamespace(request=request)
    assert node.hello()["node"] == "laptop"
    node.hello()
    assert bodies == [True, True, False, False]
    assert "refused this node's held supervised launches" in caplog.text
    assert node.groups.blocked(str(env.work)), "still held here"
