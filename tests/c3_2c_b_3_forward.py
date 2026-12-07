"""(C3-2c-b-3) The forward and mixed-version scenario, run by BOTH versions of the code: given the code under test as
`m` (a namespace of its modules and test helpers), it never imports agent_comms itself. DESIGN_NOTES "Ownership
C3-2c-b-3", the forward database.

- `build`: a hub and an ordinary node (both seams unset) make one ordinary run that the node reports running; the
  hub's database is copied right then (the FIXTURE); the node then reports it ended and says hello again. Every request
  the node sent is recorded (method, path, body).
- `exercise`: a later hub process opens a COPY of the fixture: a new dispatcher takes over (the run is an orphan of
  the old one), the node's recorded `ended` report and hello are replayed, the dispatcher settles, a second request is
  assigned and listed, and stopped before its start. Every answer, and the stored records after, are recorded.

main's code (3d2d732) made the fixture and the golden recordings (tests/fixtures/c3_2c_b_3_forward/); this PR's code
must produce the SAME bytes, normalized only for the temporary directory and the dispatcher's random loop token."""
from __future__ import annotations

import json
import re
import shutil
import sqlite3

PROJECT = "/work/repo"


class Recording:
    """The node's client, recording each request it sends."""

    def __init__(self, client, sent: list):
        self.client, self.sent = client, sent

    def request(self, method, path, **kw):
        self.sent.append([method, path, kw.get("json")])
        return self.client.request(method, path, **kw)


def normal(value, base=None) -> object:
    """`value` as JSON, its temporary directories named by role (`<build>`: phase 1's, `<ex>`: phase 2's; callers
    run each phase in a directory named `build` or `ex`) and the dispatcher's random loop token blanked."""
    text = re.sub(r'/[^"\s]*?/(build|ex)(?=/)', r"<\1>", json.dumps(value, sort_keys=True))
    out = json.loads(text)
    if isinstance(out, dict) and "loop" in out:
        out["loop"] = "<LOOP>"
    return out


def _hub_config(m):
    return m.DispatchConfig.from_dict({
        "runners": {"codex": ["codex-cli-fake", "exec", "{prompt}"]},
        "nodes": {"laptop": {"projects": [PROJECT], "agents": ["grok"]}},
        "live_minutes": 2, "timeout_minutes": 30, "kill_grace_seconds": 10, "max_concurrent": 2})


def build(m, base, fixture_db) -> dict:
    """Phase 1. Writes the fixture database to `fixture_db`; returns the meta and the node's recorded requests."""
    env = m.make_env(base)
    env.config = _hub_config(m)
    env.spawner, env.rec = m.FakeSpawner(), m.Recorder()
    env.board.notifier = env.rec
    env.log_dir = base / "dispatch-logs"
    env.procs = m.FakeProcs(env.spawner)
    env.d = m.new_dispatcher(env)
    env.tid = env.thread("t")
    env.d.tick()
    env.clock.advance(5 * 60)
    node_dir = base / "laptop-checkout"
    node_dir.mkdir()
    token = m.create_agent(env.settings.agents_path, "laptop", "node")
    env.p["laptop"] = env.board.authenticate(token)
    sent: list = []
    client = Recording(m.TestClient(m.create_app(env.board), base_url="http://127.0.0.1:8787",
                                    headers={"Authorization": "Bearer " + token}), sent)
    node_config = m.DispatchConfig.from_dict({
        "runners": {"grok": ["grok-fake", "--prompt", "{prompt}", "--dir", "{project}"]},
        "worktrees": {PROJECT: str(node_dir)}, "max_concurrent": 1})
    spawner = m.FakeSpawner()
    procs = m.FakeProcs(spawner)
    node = m.Node(client, node_config, base / "node-logs", spawner=spawner, clock=lambda: env.clock(),
                  **m.fake_os(procs))
    node.hello()
    rule = m.allow(env, agents=["grok"])
    post = m.human_post(env, ["grok"])
    env.d.tick()
    node.tick()
    dst = sqlite3.connect(str(fixture_db))
    env.board.conn.backup(dst)      # (the FIXTURE: the run reported running, as main's hub stored it)
    dst.close()
    at = env.clock()
    spawner.children[0].code = 0
    node.tick()                     # (its `ended` report, recorded)
    node.last_hello = float("-inf")
    node.hello()                    # (and a hello, recorded)
    return {"meta": {"thread": env.tid, "rule": rule["id"], "human_session": env.sid["human"], "clock": at,
                     "run": f"s{post['seq']}-grok"},
            "node_sent": normal(sent, base)}


def exercise(m, base, fixture_db, recorded: dict) -> dict:
    """Phase 2, on a COPY of the fixture, by a later hub process. Returns every answer and the stored records."""
    db = base / "board.db"
    shutil.copyfile(fixture_db, db)
    settings = m.Settings(db_path=db, agents_path=base / "agents.toml")
    tokens = {"human": m.create_agent(settings.agents_path, "human", "human", is_human=True),
              "laptop": m.create_agent(settings.agents_path, "laptop", "node")}
    for name, rt in (("claude", "claude-code"), ("codex", "codex-cli"), ("grok", "grok")):
        tokens[name] = m.create_agent(settings.agents_path, name, rt)
    clock = m.FakeClock(recorded["meta"]["clock"] + 120)     # (the old dispatcher's heartbeat is stale)
    board = m.Board(settings, clock=clock)
    board.notifier = m.Recorder()
    env = m.Env(board, clock, settings, tokens)
    for name, tok in tokens.items():
        env.p[name] = board.authenticate(tok)
    env.sid["human"] = recorded["meta"]["human_session"]
    http = m.TestClient(m.create_app(board), base_url="http://127.0.0.1:8787",
                        headers={"Authorization": "Bearer " + tokens["laptop"]})
    spawner = m.FakeSpawner()
    procs = m.FakeProcs(spawner)
    d = m.Dispatcher(board, env.p["human"], _hub_config(m), spawner=spawner, log_dir=base / "dispatch-logs",
                     probe=procs.probe, process_start=procs.start)
    out: list = []

    def answer(method, path, body):
        r = http.request(method, path, json=body)
        out.append([method, path, r.status_code, normal(r.json(), base)])
    d.acquire_loop()                # E1: the run is an orphan of the old dispatcher
    run = recorded["meta"]["run"]
    [ended] = [s for s in recorded["node_sent"] if s[0] == "POST" and s[2] and s[2].get("state") == "ended"]
    answer("POST", ended[1], ended[2])      # E2: main's node's `ended` report
    d.tick()                        # E3: settled
    post2 = env.post("human", recorded["meta"]["thread"], "again", "request", to=["grok"])
    clock.advance(60)
    hello = [s for s in recorded["node_sent"] if s[1] == "/api/nodes/hello"][-1]
    answer("POST", hello[1], hello[2])      # E4: main's node's hello (the node live again)
    d.tick()                        # E5: a second run assigned to the node, and listed
    answer("GET", "/api/nodes/assignments", None)
    run2 = f"s{post2['seq']}-grok"
    m.nodes.request_stop(board, run2, "terminate")      # E6: stopped before its start
    answer("GET", "/api/nodes/assignments", None)
    clock.advance(10)
    d.tick()                        # E7: that stop settled
    rows = {k: normal(json.loads(v), base) for k, v in board.conn.execute(
        "SELECT key, value FROM board_state WHERE key LIKE 'node.run.%' OR key LIKE 'dispatch.run.%' "
        "OR key LIKE 'node.info.%' ORDER BY key")}
    requests = [[r["recipient"], r["state"]] for p in (run, run2) for r in
                board.get_post(env.p["human"], int(_post_of(board, p)))["requests"]]
    return {"answers": out, "rows": rows, "requests": requests}


def _post_of(board, run_id: str) -> int:
    rec = json.loads(board.conn.execute("SELECT value FROM board_state WHERE key = ?",
                                        ("dispatch.run." + run_id,)).fetchone()[0])
    return rec["request_ids"][0]
