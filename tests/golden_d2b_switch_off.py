"""(Delivery D2b) A scripted run of a node that hosts sessions with `report_journal` OFF (its default), recorded:
every request the node's session loop makes (method, path, query, body) and the hub's answer to it, and every hosted
row the hub stores at the end. tests/fixtures/d2b_switch_off_main.json is this run against main's own code (88c8156,
an untouched checkout); tests/test_delivery_d2b_off.py runs it on this branch and compares. Only what cannot repeat is
masked: session ids, the temporary directory, report stamps (the wall clock) and listing versions (hashes of them).

The script: a session's first turn ends with a reply; a second message is sent and its turn is in flight when the
node process dies; the next node process recovers (the turn LOST); a third message's turn ends; the human closes the
session and the node closes it."""
from __future__ import annotations

import json
import re

from test_hosted_sessions import children, init, make_node, result, send, session_env, show, start, tick

MASK = {"seq", "status_seq", "version", "applied", "seen", "versions"}


class Recorder:
    def __init__(self, hub):
        self.hub, self.log = hub, []

    def request(self, method, path, **kw):
        resp = self.hub.request(method, path, **kw)
        body = kw.get("json")
        if body is None and kw.get("content") is not None:
            body = json.loads(kw["content"])
        try:
            answer = resp.json()
        except ValueError:
            answer = None
        self.log.append({"method": method, "path": path, "params": dict(kw.get("params") or {}), "body": body,
                         "status": resp.status_code, "answer": answer})
        return resp


def _masked(v):
    if isinstance(v, dict):
        return {k: ("<masked>" if k in MASK else _masked(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [_masked(x) for x in v]
    return v


def run(tmp_path) -> dict:
    env = session_env(tmp_path)
    rec = Recorder(env.node.sessions.client)
    env.node.sessions.client = rec
    sid = start(env, "first")["session_id"]
    tick(env)
    [child] = children(env)
    child.emit(init(sid), result(sid, text="one"))
    tick(env)
    send(env, sid, "second")
    tick(env)
    child.emit(init(sid))
    tick(env)
    node = make_node(env, log_dir=env.tmp / "laptop-logs")       # (the node process died; a new one starts)
    node.procs.external[child.pid] = f"start-{child.pid}"
    node.sessions.recover()
    rec2 = Recorder(node.sessions.client)
    node.sessions.client = rec2
    tick(env, node, times=2)
    send(env, sid, "third")
    tick(env, node)
    [fresh] = children(env, node)
    fresh.emit(init(sid), result(sid, text="three"))
    tick(env, node)
    env.human.post(f"/api/hosted-sessions/{sid}/close")
    tick(env, node, times=2)
    rows = {k: json.loads(v) for k, v in env.board.conn.execute(
        "SELECT key, value FROM board_state WHERE key LIKE 'host.%' ORDER BY key")}
    out = {"requests": rec.log + rec2.log, "rows": rows, "show": show(env, sid),
           "journal": (env.tmp / "laptop-logs" / "report-journal").exists()}
    text = json.dumps(_masked(out), sort_keys=True)
    text = text.replace(sid, "<SESSION>").replace(str(tmp_path), "<TMP>")
    text = re.sub(r'"report_id": "[0-9a-f-]{36}"', '"report_id": "<ID>"', text)
    return json.loads(text)
