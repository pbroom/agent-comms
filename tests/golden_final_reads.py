"""(Final reads off the lock) Two scripted runs of a node whose session's start-mode correction is made, recorded:
every request the node's session loop makes and the hub's answer, every hosted row the hub stores, the session's view,
each process's start mode (`--resume` or `--session-id`; Codex: `thread/resume` or `thread/start`), the host's saved
state file and the provider ids' file. tests/fixtures/final_reads_main.json is these runs against main's own code
(0d7a8df, an untouched checkout); tests/test_final_reads.py runs them on this branch and compares. Only what cannot
repeat is masked, as tests/golden_d2b_switch_off.py masks it.

- Claude: a session's first turn ends; its process exits by itself (code 0). The next message starts a process with
  `--resume`; Claude writes "No conversation found with session ID: <id>" to its stderr log (a real file) and exits
  (code 1) before it was ever ready: the message fails, and the third message's process starts with `--session-id`.
- Codex: a session's first turn ends; its process exits. The next process is told `thread/resume`, which Codex
  refuses (no rollout): `start_failed`, the message fails, the fresh start is put on record (the provider ids'
  file), and the third message's process is told `thread/start`."""
from __future__ import annotations

import json
import re

import test_providers_codex as cx
from golden_d2b_switch_off import Recorder, _masked
from test_hosted_sessions import (CODEX_GRANT, children, codex_config, codex_handshake, codex_turn, init, result,
                                  send, session_env, show, start, tick, written)


def _record(env, sid, rec, tmp_path, flags) -> dict:
    logs = env.tmp / "laptop-logs"
    rows = {k: json.loads(v) for k, v in env.board.conn.execute(
        "SELECT key, value FROM board_state WHERE key LIKE 'host.%' ORDER BY key")}

    def file(name):
        try:
            return json.loads((logs / name).read_text())
        except (OSError, ValueError):
            return None
    out = {"requests": rec.log, "rows": rows, "show": show(env, sid), "starts": flags,
           "state": file("node-sessions.json"), "providers": file("node-session-providers.json")}
    text = json.dumps(_masked(out), sort_keys=True)
    text = text.replace(sid, "<SESSION>").replace(str(tmp_path), "<TMP>")
    text = re.sub(r'"report_id": "[0-9a-f-]{36}"', '"report_id": "<ID>"', text)
    return json.loads(text)


def run_claude(tmp_path, hook=None) -> dict:
    env = session_env(tmp_path)
    if hook is not None:
        hook(env)                                   # (a test's spy; the recording on main takes none)
    rec = Recorder(env.node.sessions.client)
    env.node.sessions.client = rec
    sid = start(env, "first")["session_id"]
    tick(env)
    [one] = children(env)
    one.emit(init(sid), result(sid, text="one"))
    tick(env)
    one.code = 0                                    # (it exits by itself, its turn done)
    tick(env)
    send(env, sid, "second")
    tick(env)
    two = children(env)[-1]
    stderr = env.node.sessions.host.sessions_dir / f"{sid}.stderr.log"
    with open(stderr, "a") as f:                    # (what Claude writes when told to resume what it does not have)
        f.write(f"No conversation found with session ID: {sid}\n")
    two.code = 1
    tick(env, times=2)
    send(env, sid, "third")
    tick(env)
    three = children(env)[-1]
    three.emit(init(sid), result(sid, text="three"))
    tick(env, times=2)
    flags = ["--resume" if "--resume" in c["argv"] else "--session-id" for c in env.node.session_spawner.calls]
    return _record(env, sid, rec, tmp_path, flags)


def run_codex(tmp_path, hook=None) -> dict:
    env = session_env(tmp_path, dispatch=CODEX_GRANT, config=codex_config)
    if hook is not None:
        hook(env)
    rec = Recorder(env.node.sessions.client)
    env.node.sessions.client = rec
    sid = start(env, "first", agent="codex")["session_id"]
    tick(env)
    [one] = children(env)
    codex_handshake(env, one)
    codex_turn(env, one, "one")
    one.code = 0
    tick(env)
    send(env, sid, "second")
    tick(env)
    gone = children(env)[-1]
    gone.emit(cx.reply(1, cx.INIT_RESULT))
    tick(env)
    gone.emit(cx.reply(2, error=cx.NO_ROLLOUT))
    tick(env, times=2)
    send(env, sid, "third")
    tick(env)
    fresh = children(env)[-1]
    fresh.emit(cx.reply(1, cx.INIT_RESULT))
    tick(env)
    codex_handshake(env, fresh, thread=cx.CHILD)
    flags = [next((m["method"] for m in written(c) if m.get("method") in ("thread/resume", "thread/start")), None)
             for c in children(env)]
    return _record(env, sid, rec, tmp_path, flags)
