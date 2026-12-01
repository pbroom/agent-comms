"""Delivery end to end: the report journal switch ON, with real processes killed (`session-host-e2e.py --only delivery`).

A hub, and a node whose `[dispatch.sessions] report_journal = true`, both real `board` processes started by the
script in its temp directory. The node reaches the hub ONLY through `FaultProxy`, a small threaded HTTP proxy in the
script's own process: it forwards everything (the listing's long poll, every other session's reports) and, per
session, can hold a report before forwarding it, forward it and withhold the hub's answer, answer a fixed status
(429, 500, 503, 409) without forwarding, drop the connection unanswered, or ("preempt") let the script send the hub
its own request under that report's id first and then forward the node's, so the hub's own answer (a real 409) comes
back. Every fault boundary is an event the scenario waits for and checks (`reached`): no scenario passes without reaching its boundary. Evidence is the HUB's
database (read-only: its message rows, results and report receipts, `host.msg.`, `host.result.`, `host.report.`)
and the node's journal directory (`<node home>/data/node-logs/report-journal`, its session files and the status file
`report-journal-status.json`), never log lines. The proxy also keeps every request's exact bytes and the hub's answer.

E1-E10 as DESIGN_NOTES_DELIVERY.md "Delivery end to end: the switch on" lists them. The node is killed with SIGKILL by
its own `subprocess.Popen` handle only, and every process this group starts is the script's own (`Run.spawn`)."""
from __future__ import annotations

import hashlib
import http.client
import http.server
import json
import os
import re
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

REPORT_PATH = re.compile(r"^/api/nodes/sessions/([0-9a-f-]{36})$")
# the hub's word for a turn whose result a person discarded on the node (report_journal._in_place_of), for a 409
DISCARDED_409 = "its result was discarded on the node by a person (the report was held: 409)"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ends_in(body: bytes) -> list[int]:
    """The message numbers whose `turn_ended` a report body carries, in order."""
    try:
        data = json.loads(body)
    except ValueError:
        return []
    return [e.get("message") for e in data.get("events", []) if isinstance(e, dict) and e.get("kind") == "turn_ended"]


def messages_in(body: bytes) -> list[int]:
    """The message numbers any event of a report body names, in order."""
    try:
        data = json.loads(body)
    except ValueError:
        return []
    return [e.get("message") for e in data.get("events", []) if isinstance(e, dict)]


def report_id_of(body: bytes) -> str | None:
    try:
        return json.loads(body).get("report_id")
    except (ValueError, AttributeError):
        return None


class Rule:
    """A fault for one session's ordinary report POSTs (never its checkpoints, never another session's).
    kind: "statuses" (answer each status in turn without forwarding, then pass; `repeat`: keep the last one),
    "drop" (close the connection unanswered, without forwarding), "hold_before" (the first matching request is held,
    not forwarded, until `release`; then dropped), "hold_after" (the first matching request is forwarded, the hub's
    answer recorded and withheld until `release`; then dropped). `reached` is set at the boundary."""

    def __init__(self, kind: str, statuses: list[int] | None = None, repeat: bool = False, match=None, hook=None):
        self.kind, self.statuses, self.repeat = kind, list(statuses or []), repeat
        self.match = match or (lambda body: True)
        self.hook = hook        # ("preempt") called with the request and its body before it is forwarded
        self.reached, self.release = threading.Event(), threading.Event()
        self.held: bytes | None = None
        self.answer: tuple[int, bytes] | None = None
        self.used = 0


class FaultProxy:
    def __init__(self, hub_port: int):
        self.hub_port, self.port = hub_port, _free_port()
        self.lock = threading.Lock()
        self.log: list[dict] = []
        self.rules: dict[str, Rule] = {}
        proxy = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                proxy.handle(self, body)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _any

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, name="fault-proxy", daemon=True).start()

    def close(self) -> None:
        with self.lock:
            for r in self.rules.values():
                r.release.set()
        self.server.shutdown()
        self.server.server_close()

    def set(self, sid: str, rule: Rule) -> Rule:
        with self.lock:
            self.rules[sid] = rule
        return rule

    def clear(self, sid: str) -> None:
        with self.lock:
            r = self.rules.pop(sid, None)
        if r is not None:
            r.release.set()

    def entries(self, sid: str | None = None, kind: str | None = None) -> list[dict]:
        with self.lock:
            return [e for e in self.log if (sid is None or e["sid"] == sid) and (kind is None or e["kind"] == kind)]

    def _forward(self, h, body: bytes) -> tuple[int, list, bytes] | None:
        conn = http.client.HTTPConnection("127.0.0.1", self.hub_port, timeout=120)
        try:
            headers = {k: v for k, v in h.headers.items() if k.lower() not in ("host", "connection", "keep-alive")}
            conn.request(h.command, h.path, body=body or None, headers=headers)
            r = conn.getresponse()
            return r.status, r.getheaders(), r.read()
        except OSError:
            return None         # the hub is not there: the client's connection is dropped, unanswered
        finally:
            conn.close()

    def _answer(self, h, status: int, headers: list, data: bytes) -> None:
        h.send_response(status)
        for k, v in headers:
            if k.lower() not in ("transfer-encoding", "connection", "content-length", "server", "date"):
                h.send_header(k, v)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def handle(self, h, body: bytes) -> None:
        m = REPORT_PATH.match(h.path.split("?", 1)[0]) if h.command == "POST" else None
        sid = m.group(1) if m else None
        held = sid is not None and b'"held"' in body
        kind = ("checkpoint" if held else "report") if sid else ("listing" if h.path.startswith("/api/nodes/sessions")
                                                               else "other")
        entry = {"t": time.monotonic(), "method": h.command, "path": h.path, "sid": sid, "kind": kind, "body": body,
                 "action": "forwarded", "status": None, "answer": None}
        with self.lock:
            self.log.append(entry)
            rule = self.rules.get(sid) if kind == "report" else None
        if rule is not None:
            if rule.kind == "statuses" and rule.statuses and rule.match(body):
                status = rule.statuses[0] if (rule.repeat and len(rule.statuses) == 1) else rule.statuses.pop(0)
                rule.used += 1
                rule.reached.set()
                data = json.dumps({"error": {429: "rate_limited", 409: "report_conflict"}.get(status, "unavailable"),
                                   "message": f"(fault proxy) {status}"}).encode()
                entry.update(action=f"answered {status}", status=status, answer=data)
                self._answer(h, status, [("Content-Type", "application/json")], data)
                return
            if rule.kind == "drop":
                rule.used += 1
                rule.reached.set()
                entry["action"] = "dropped"
                h.close_connection = True
                return
            if rule.kind == "hold_before" and rule.held is None and rule.match(body):
                rule.held = body
                entry["action"] = "held before forwarding"
                rule.reached.set()
                rule.release.wait(180)
                entry["action"] = "held before forwarding, then dropped"
                h.close_connection = True
                return
            if rule.kind == "preempt" and rule.held is None and rule.match(body):
                rule.held = body
                rule.hook(h, body)          # (the script's own request to the hub, first)
                got = self._forward(h, body)
                if got is None:
                    entry["action"] = "dropped (hub unreachable)"
                    h.close_connection = True
                    return
                rule.answer = (got[0], got[2])
                entry.update(action="forwarded after the script's own request", status=got[0], answer=got[2])
                rule.reached.set()
                self._answer(h, *got)
                return
            if rule.kind == "hold_after" and rule.held is None and rule.match(body):
                rule.held = body
                got = self._forward(h, body)
                if got is None:
                    entry["action"] = "dropped (hub unreachable)"
                    h.close_connection = True
                    return
                rule.answer = (got[0], got[2])
                entry.update(action="forwarded, answer withheld", status=got[0], answer=got[2])
                rule.reached.set()
                rule.release.wait(180)
                entry["action"] = "forwarded, answer withheld, then dropped"
                h.close_connection = True
                return
        got = self._forward(h, body)
        if got is None:
            entry["action"] = "dropped (hub unreachable)"
            h.close_connection = True
            return
        entry.update(status=got[0], answer=got[2])
        self._answer(h, *got)


class DeliveryGroup:
    def __init__(self, run):
        self.run = run
        self.e2e = run.e2e          # the main script's module (its constants)
        self.journal_dir = run.node_home / "data" / "node-logs" / "report-journal"
        self.status_file = run.node_home / "data" / "node-logs" / "report-journal-status.json"
        self.db = run.hub_home / "data" / "board.db"
        self.times: list[tuple[str, float]] = []
        self.sids: list[str] = []
        self.left_open: set[str] = set()     # sessions a scenario closes itself (E6)
        self.preempted: tuple = (None, b"")  # (E6) the hub's answer to the script's own request
        # The provider every session of the group runs on, chosen explicitly (`--delivery-provider`): three agents
        # of it (one ROOT session each per checkout at the hub): plain, one whose turns may `sleep`, and a second.
        self.provider = run.args.delivery_provider
        e2e = self.e2e
        if self.provider == "codex":
            self.agents = (e2e.CODEX_AGENT, "codex-host-b", "codex-host-c")
            self.runtime, self.real_cli = "codex-cli", run.real_codex
            self.model = ["--model", run.args.codex_model]
        else:
            self.agents = (e2e.AGENT, e2e.STEER_AGENT, e2e.CORR_AGENT)
            self.runtime, self.real_cli = "claude-code", run.real
            self.model = ["--model", "haiku"]

    # ------------------------------------------------------------ set-up

    def settings(self) -> None:
        """The run's own settings (Run.write_settings), and for this group: child sessions on at the hub; the
        checkout a git repository with a commit; on the node a worktree directory and `report_journal = true`."""
        run, e2e = self.run, self.e2e
        hub = (run.hub_home / "board.toml").read_text()
        if self.provider == "codex":
            # Two more Codex agents beside the run's own, on the same Codex runner (the stand-in, or --codex-bin)
            for name in self.agents[1:]:
                e2e.create_agent(run.hub_home / "agents.toml", name, "codex-cli")
            base = [e2e.AGENT, e2e.CODEX_AGENT, e2e.STEER_AGENT, e2e.CORR_AGENT]
            assert f"agents = {e2e.toml_list(base)}" in hub
            hub = hub.replace(f"agents = {e2e.toml_list(base)}", f"agents = {e2e.toml_list(base + list(self.agents[1:]))}")
            node = (run.node_home / "board.toml").read_text()
            line = f"{e2e.CODEX_AGENT} = {e2e.toml_list(run.codex_runner())}\n"
            assert line in node
            node = node.replace(line, line + "".join(f"{a} = {e2e.toml_list(run.codex_runner())}\n"
                                                     for a in self.agents[1:]))
            (run.node_home / "board.toml").write_text(node)
        (run.hub_home / "board.toml").write_text(hub + "\n[dispatch.sessions.spawn]\nenabled = true\nmax_children = 4\n")
        run.git("init", "-q") if not (run.project / ".git").exists() else None
        (run.project / "README").write_text("the e2e checkout\n")
        run.git("add", "README")
        run.git("commit", "-q", "-m", "init")
        self.worktrees = run.tmp / "worktrees"
        self.node_toml = (run.node_home / "board.toml").read_text().replace(
            "kill_grace_seconds = 5\n", f"kill_grace_seconds = 5\nworktree_dir = {json.dumps(str(self.worktrees))}\n")
        (run.node_home / "board.toml").write_text(self.node_toml + "report_journal = true\n")

    def start_hub(self) -> None:
        run = self.run
        self.hub = run.spawn("hub", run.hub_home, "serve", "--port", str(run.port))
        run.wait_for("the hub to answer", run.hub_up)

    def stop_hub(self) -> None:
        run = self.run
        self.hub.send_signal(signal.SIGTERM)
        self.hub.wait(30)
        run.procs = [(n, p) for n, p in run.procs if p is not self.hub]

    def start_node(self, home: Path | None = None) -> None:
        run = self.run
        home = home or run.node_home
        before = run.log_text("node").count("connected to")
        self.node = run.spawn("node", home, "node", "--hub", f"http://127.0.0.1:{self.proxy.port}", "--name",
                              self.e2e.NODE, AGENT_COMMS_TOKEN=run.node_token)
        run.wait_for("the node to connect", lambda: run.log_text("node").count("connected to") > before)

    def kill_node(self) -> int:
        """SIGKILL, by the node's own handle (never by name or pattern). Returns its exit status."""
        self.node.send_signal(signal.SIGKILL)
        code = self.node.wait(30)
        self.run.procs = [(n, p) for n, p in self.run.procs if p is not self.node]
        return code

    def stop_node(self) -> int:
        """SIGTERM (the node's graceful shutdown), by its own handle. Returns its exit status."""
        self.node.send_signal(signal.SIGTERM)
        code = self.node.wait(60)
        self.run.procs = [(n, p) for n, p in self.run.procs if p is not self.node]
        return code

    # ------------------------------------------------------------ evidence

    def rows(self, prefix: str) -> dict[str, dict]:
        """The hub's stored rows under `prefix`, read-only from its database file."""
        hi = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
        try:
            return {k: json.loads(v) for k, v in con.execute(
                "SELECT key, value FROM board_state WHERE key >= ? AND key < ?", (prefix, hi))}
        finally:
            con.close()

    def session(self, sid: str) -> dict:
        return self.rows(f"host.session.{sid}")[f"host.session.{sid}"]

    def msg(self, sid: str, n: int) -> dict | None:
        return self.rows(f"host.msg.{sid}.{n}").get(f"host.msg.{sid}.{n}")

    def receipts(self, sid: str) -> list[dict]:
        return sorted(self.rows(f"host.report.{sid}.").values(), key=lambda r: r.get("at", 0))

    def journal_file(self, sid: str) -> Path:
        return self.journal_dir / (hashlib.sha256(sid.encode()).hexdigest()[:32] + ".json")

    def journal(self, sid: str) -> dict | None:
        try:
            return json.loads(self.journal_file(sid).read_text())
        except (OSError, ValueError):
            return None

    def settled(self, sid: str) -> bool:
        """The session's journal holds no pending, in-flight or quarantined work (diagnostics may stay)."""
        j = self.journal(sid)
        return j is None or (not j["events"] and j["attempt"] is None)

    def status(self) -> dict:
        try:
            return json.loads(self.status_file.read_text())
        except (OSError, ValueError):
            return {}

    def status_row(self, sid: str) -> dict | None:
        return next((r for r in self.status().get("sessions", []) if r.get("session_id") == sid), None)

    def until(self, what: str, check, seconds: float = 60.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            got = check()
            if got:
                return got
            time.sleep(0.1)
        raise SystemExit(f"FAIL: timed out ({seconds:g}s) waiting for {what}")

    def conflict_first(self, h, body: bytes) -> None:
        """(E6, a real hub 409) Before the node's report reaches the hub, the script sends the hub a report of its own
        under the SAME report id with OTHER bytes (the node's, its turn ends left out), as the node, with the node's
        own credentials from that request: the hub applies it and keeps a receipt for that id. `preempted`: its
        status and answer."""
        data = json.loads(body)
        data["events"] = [e for e in data.get("events", []) if e.get("kind") != "turn_ended"]
        conn = http.client.HTTPConnection("127.0.0.1", self.run.port, timeout=30)
        try:
            conn.request("POST", h.path, body=json.dumps(data).encode(),
                         headers={"Authorization": h.headers.get("Authorization", ""),
                                  "Content-Type": "application/json"})
            r = conn.getresponse()
            self.preempted = (r.status, r.read())
        finally:
            conn.close()

    def until_or_none(self, check, seconds: float):
        """`until`, without failing: the first true value, or None when the time is up (the caller checks it)."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            got = check()
            if got:
                return got
            time.sleep(0.2)
        return None

    def node_board(self, *argv: str, ok: bool = True) -> tuple[int, str, str]:
        """`board ...` as a person on the NODE's machine: its home (`AGENT_COMMS_HOME`, so its log directory), no
        token (the node-local commands read and write files there only). (exit status, stdout, stderr)"""
        r = subprocess.run([sys.executable, "-m", "agent_comms.cli", *argv], cwd=str(self.run.tmp),
                           capture_output=True, text=True, timeout=60,
                           env=self.run.env | {"AGENT_COMMS_HOME": str(self.run.node_home)})
        if ok and r.returncode != 0:
            raise SystemExit(f"FAIL: `board {' '.join(argv)}` on the node exited {r.returncode}:\n{r.stdout}{r.stderr}")
        return r.returncode, r.stdout, r.stderr

    def done(self, sid: str, n: int, seconds: float = 90.0) -> dict:
        return self.until(f"session {sid}'s message {n} to be done at the hub",
                          lambda: (m := self.msg(sid, n)) is not None and m.get("state") in ("done", "failed") and m,
                          seconds)

    # ------------------------------------------------------------ sessions

    def text(self, word: str, sleep: float = 0.0) -> str:
        if self.real_cli:
            return (f"Run the shell command `sleep {sleep:g}`, then reply with exactly the word: {word}" if sleep
                    else f"Reply with exactly the word: {word}")
        return f"sleep {sleep:g} {word}" if sleep else word

    def start(self, word: str, sleep: float = 0.0, parent: str | None = None, other: bool = False) -> str:
        """A session of the group's provider (one open root per agent and checkout at the hub: plain, `sleep` the
        agent whose turns may sleep, `other` the third). The hub's record must name that provider's agent and
        runtime, so a run asked for one provider can never pass on another."""
        plain, sleepy, third = self.agents
        agent = third if other else sleepy if sleep else plain
        if parent is None:
            out, _, _ = self.run.board("session", "start", str(self.run.project), self.text(word, sleep), "--agent",
                                       agent, *self.model, "--json")
        else:
            out, _, _ = self.run.board("session", "start", "--parent", parent, "--agent", agent, "--access",
                                       "read-only", *self.model, self.text(word, sleep), "--json")
        sid = json.loads(out)["session"]["session_id"]
        rec = self.session(sid)
        if rec.get("agent") != agent or rec.get("runtime") != self.runtime:
            raise SystemExit(f"FAIL: session {sid} is {rec.get('agent')!r} on {rec.get('runtime')!r}, not {agent!r} "
                             f"on {self.runtime!r} ({self.provider} was asked for)")
        self.sids.append(sid)
        return sid

    def send(self, sid: str, word: str, sleep: float = 0.0) -> None:
        self.run.board("session", "send", sid, self.text(word, sleep), "--json")

    def note_pid(self, sid: str) -> int | None:
        return self.run.show(sid).get("pid")

    def reports(self, sid: str) -> list[dict]:
        return self.proxy.entries(sid, "report")

    def no_duplicate(self, sid: str) -> list:
        """Every item any receipt of the session says the hub ignored as already settled (none expected)."""
        return [i for r in self.receipts(sid) for i in (r.get("answer") or {}).get("ignored", [])
                if i.get("why") == "settled"]

    def timed(self, name: str, fn) -> None:
        t0 = time.monotonic()
        print(f"\n[{name}]")
        first = len(self.sids)
        fn()
        for sid in self.sids[first:]:       # each scenario's sessions closed: one open per agent and checkout ...
            if sid not in self.left_open:
                self.run.board("session", "close", sid, ok=False)
        for sid in self.sids[first:]:       # ... and ended at the hub (the node stops it and reports `ended`)
            if sid not in self.left_open:
                self.until(f"session {sid} to end at the hub after its close",
                           lambda: self.session(sid).get("state") == "ended", 60)
        took = time.monotonic() - t0
        self.times.append((name, took))
        print(f"  ({name} took {took:.1f} s)", flush=True)

    # ------------------------------------------------------------ the group

    def run_group(self) -> None:
        run = self.run
        self.settings()
        self.start_hub()
        self.proxy = FaultProxy(run.port)
        print(f"hub on 127.0.0.1:{run.port}; fault proxy on 127.0.0.1:{self.proxy.port} (the node's only way to it)")
        self.start_node()
        try:
            for name, fn in (("E1", self.e1), ("E2", self.e2), ("E3", self.e3), ("E4", self.e4), ("E5", self.e5),
                             ("E6", self.e6), ("E7", self.e7), ("E8", self.e8), ("E9", self.e9), ("E10", self.e10)):
                self.timed(name, fn)
        finally:
            self.proxy.close()
        runtimes = {self.session(s).get("runtime") for s in self.sids}
        run.check(runtimes == {self.runtime},
                  f"every session of the group ran on {self.provider} ({len(self.sids)} sessions, runtime "
                  f"{sorted(runtimes)}; E10's switch-off session included)")
        print("\ndelivery scenario times: " + ", ".join(f"{n} {t:.1f}s" for n, t in self.times))

    # E1 ------------------------------------------------------------------------------------------------------------

    def e1(self) -> None:
        run = self.run
        print("  two turns of a session: each result stored once, the journal empty after, every report keyed")
        sid = self.start("one")
        m1 = self.done(sid, 1)
        r1 = self.session(sid)
        self.send(sid, "two")
        m2 = self.done(sid, 2)
        r2 = self.session(sid)
        run.check(m1["state"] == m2["state"] == "done" and m1["ok"] is m2["ok"] is True
                  and (r1["reply_for"], r2["reply_for"]) == (1, 2) and bool(r1["reply"]) and bool(r2["reply"]),
                  "both turns are stored at the hub as done, each with its reply (the session's record)")
        if not self.real_cli:
            run.check((r1["reply"], r2["reply"]) == ("turn 1: ONE", "turn 2: TWO"),
                      f"the {self.provider} stand-in's replies, unchanged")
        self.until("its journal to settle", lambda: self.settled(sid), 30)
        run.check(self.settled(sid), "its journal holds no pending, in-flight or quarantined work")
        posts, checkpoints = self.reports(sid), self.proxy.entries(sid, "checkpoint")
        ids = [report_id_of(e["body"]) for e in posts]
        run.check(bool(posts) and all(ids), f"every ordinary report POST of the session carried a report id "
                                            f"({len(posts)} POSTs; {len(checkpoints)} `held` checkpoints, unkeyed)")
        receipts = self.receipts(sid)
        run.check({r["report_id"] for r in receipts} == set(ids) and len(receipts) == len(set(ids)),
                  f"one hub receipt per report id ({len(receipts)}), each one the node sent")
        run.check(sorted(n for e in posts for n in ends_in(e["body"])) == [1, 2] and self.no_duplicate(sid) == [],
                  "each turn's end was reported once, and the hub ignored nothing as already settled")
        st = os.stat(self.journal_dir)
        files = [os.stat(p) for p in self.journal_dir.iterdir()]
        run.check(stat.S_IMODE(st.st_mode) == 0o700 and st.st_uid == os.geteuid()
                  and all(stat.S_IMODE(f.st_mode) == 0o600 and f.st_uid == os.geteuid() for f in files),
                  "the journal directory is 0700 and its files 0600, owned by the node's user "
                  f"({self.journal_dir.relative_to(run.tmp)})")
        self.e1_sid = sid

    # E2 ------------------------------------------------------------------------------------------------------------

    def e2(self) -> None:
        run = self.run
        print("  the hub stopped while a turn ends, then started again")
        # A report that SPANS the outage, made deterministic: message 2's first report (its delivery, no end) is held
        # at the proxy before forwarding; the hub is stopped; the hold let go (dropped), the node's retries meet a hub
        # that is down; turn 2 ends meanwhile.
        sid = self.start("early", sleep=0.1)
        self.done(sid, 1)
        rule = self.proxy.set(sid, Rule("hold_before", match=lambda b: 2 in messages_in(b) and 2 not in ends_in(b)))
        self.send(sid, "late", sleep=4)
        self.until("message 2's first report to reach the proxy (held, not forwarded)", rule.reached.is_set, 30)
        held, rid = rule.held, report_id_of(rule.held)
        j = self.journal(sid)
        run.check(rid is not None and j is not None and (j.get("attempt") or {}).get("id") == rid
                  and j["attempt"]["data"].encode() == held,
                  f"the report out before the outage ({rid and rid[:8]}) is the journal's attempt, byte for byte")
        self.stop_hub()
        run.check(not self.e2e.listening(run.port), "the hub's process exited (SIGTERM, by its handle): its port is "
                                                    "closed")
        self.proxy.clear(sid)
        j = self.until("turn 2's end to be committed to the journal while the hub is down",
                       lambda: (j := self.journal(sid)) and 2 in [e["event"].get("message") for e in j["events"]
                                                                  if e["event"].get("kind") == "turn_ended"] and j, 40)
        # (Independent review N3) "in no report yet" from what was SENT: no request the proxy saw so far carries it
        run.check(self.hub.poll() is not None and (j.get("attempt") or {}).get("id") == rid
                  and j["attempt"]["data"].encode() == held
                  and not any(2 in ends_in(e["body"]) for e in self.reports(sid)),
                  "while the hub is down the end is durable in the journal BEHIND the report out, which is still "
                  f"{rid[:8]} with the same bytes; the end is in no report yet (it gets its id at its first claim)")
        before = self.reports(sid)
        pre_ids = {report_id_of(e["body"]) for e in before}
        self.start_hub()
        m = self.done(sid, 2)
        spans = [e for e in self.reports(sid) if report_id_of(e["body"]) == rid]
        landed = [e for e in spans[len([e for e in before if report_id_of(e["body"]) == rid]):] if e["status"] == 200]
        [rec] = [r for r in self.receipts(sid) if r["report_id"] == rid]
        run.check(bool(landed) and all(e["body"] == held for e in spans) and rec["outcome"] == "applied",
                  f"after the restart the report that spanned the outage reached the hub under the SAME id "
                  f"({rid[:8]}) with the SAME bytes ({len(spans)} sends, all identical; its receipt `applied`)")
        end_ids = {report_id_of(e["body"]) for e in self.reports(sid) if 2 in ends_in(e["body"])}
        recs = [r for r in self.receipts(sid) if r["report_id"] in end_ids]
        run.check(m["state"] == "done" and len(end_ids) == 1 and not (end_ids & pre_ids) and len(recs) == 1
                  and recs[0]["outcome"] == "applied",
                  f"turn 2's end went under one id ({next(iter(end_ids))[:8]}), first claimed after the restart, "
                  "and was stored once")
        sent = {}
        for e in self.reports(sid):
            sent.setdefault(report_id_of(e["body"]), set()).add(e["body"])
        run.check(all(len(v) == 1 for v in sent.values()) and len(self.receipts(sid)) == len(sent)
                  and self.no_duplicate(sid) == [],
                  "nothing duplicated: every id's sends identical, one receipt per id, nothing ignored")

    # E3 ------------------------------------------------------------------------------------------------------------

    def e3(self) -> None:
        run = self.run
        print("  the node SIGKILLed after a turn's end is in the journal and before it is sent")
        sid = self.start("killed", sleep=2)
        rule = self.proxy.set(sid, Rule("hold_before", match=lambda b: 1 in ends_in(b)))
        pid = self.until("the session's process", lambda: self.note_pid(sid), 30)
        self.until("the terminal report to reach the proxy (held, not forwarded)", rule.reached.is_set, 40)
        rid = report_id_of(rule.held)
        j = self.journal(sid)
        run.check(j is not None and j["attempt"] is not None and j["attempt"]["id"] == rid
                  and j["attempt"]["data"].encode() == rule.held,
                  f"the held report {rid[:8]} is the journal's attempt on disk, byte for byte")
        run.check(not [r for r in self.receipts(sid) if r["report_id"] == rid], "the hub has no receipt for it")
        code = self.kill_node()
        run.check(code == -signal.SIGKILL, "the node process was killed (SIGKILL, by its handle)")
        self.proxy.clear(sid)
        self.send(sid, "second")        # queued at the hub while no node runs
        self.start_node()
        m1, m2 = self.done(sid, 1), self.done(sid, 2)
        [rec] = [r for r in self.receipts(sid) if r["report_id"] == rid]
        run.check(m1["state"] == "done" and "lost" not in (m1.get("detail") or "").lower() and rec["outcome"] == "applied",
                  "the new node delivered the end under the same id, once: done, no LOST")
        run.check(m2["state"] == "done", "the queued second message then ran")
        run.check(self.e2e.gone(pid, 20), f"the killed node's session process (pid {pid}) was stopped by the new "
                                          "node's recovery")
        run.check([n for e in self.reports(sid) if report_id_of(e["body"]) != rid for n in ends_in(e["body"])
                   ].count(1) == 0 and self.no_duplicate(sid) == [], "turn 1's end was never sent under another id")

    # E4 ------------------------------------------------------------------------------------------------------------

    def e4(self) -> None:
        run = self.run
        print("  the node SIGKILLed after the hub committed the report and before the node recorded the answer")
        sid = self.start("committed", sleep=2)
        rule = self.proxy.set(sid, Rule("hold_after", match=lambda b: 1 in ends_in(b)))
        self.until("the terminal report to be forwarded and its answer withheld", rule.reached.is_set, 40)
        rid, first = report_id_of(rule.held), rule.held
        answer = json.loads(rule.answer[1])
        recs = [r for r in self.receipts(sid) if r["report_id"] == rid]
        run.check(rule.answer[0] == 200 and answer.get("outcome") == "applied" and len(recs) == 1,
                  f"the hub committed report {rid[:8]} (its receipt stored, `applied`); the answer never reached the "
                  "node")
        code = self.kill_node()
        run.check(code == -signal.SIGKILL, "the node process was killed (SIGKILL, by its handle)")
        self.proxy.clear(sid)
        self.start_node()
        again = self.until("the new node to resend it", lambda: [e for e in self.reports(sid)
                                                                  if report_id_of(e["body"]) == rid
                                                                  and e["action"] == "forwarded"
                                                                  and e["answer"] is not None], 60)
        run.check(again[0]["body"] == first, "the new node resent the SAME bytes")
        run.check(json.loads(again[0]["answer"]).get("outcome") == "replayed", "the hub answered `replayed`")
        m = self.done(sid, 1)
        run.check(m["state"] == "done" and len([r for r in self.receipts(sid) if r["report_id"] == rid]) == 1
                  and len({report_id_of(e["body"]) for e in self.reports(sid) if 1 in ends_in(e["body"])}) == 1,
                  "one result row, one receipt: turn 1's end was sent under one id only")
        self.until("its journal to settle", lambda: self.settled(sid), 30)

    # E5 ------------------------------------------------------------------------------------------------------------

    def e5(self) -> None:
        run = self.run
        print("  429 then 500 for one session's reports, while another's and the listing go on")
        # A is refused 429, then 500 for as long as the rule stands (`repeat` keeps the last status): it is lifted
        # only after B's result and a successful listing were seen, so both happened while A was refused.
        a = self.start("alpha", sleep=1)
        rule = self.proxy.set(a, Rule("statuses", statuses=[429, 500], repeat=True))
        self.until("the faulted session to have met 429 and then 500", lambda: rule.used >= 2, 40)
        t_fault = self.reports(a)[0]["t"]
        b = self.start("beta", sleep=1, other=True)
        mb = self.done(b, 1)
        ok_listings = self.until("a listing answered 200 since A's first refusal", lambda: [
            e for e in self.proxy.entries(kind="listing") if e["t"] >= t_fault and e["status"] == 200], 40)
        a_now = self.reports(a)
        run.check(mb["state"] == "done" and bool(ok_listings) and (self.msg(a, 1) or {}).get("state") != "done"
                  and all(e["status"] in (429, 500) for e in a_now) and not self.receipts(a),
                  f"while A was still refused ({len(a_now)} refusals, no receipt, not done) B's result was stored and "
                  f"{len(ok_listings)} listing(s) were answered 200")
        self.proxy.clear(a)
        ma = self.done(a, 1)
        statuses = [e["status"] for e in self.reports(a)]
        rid = report_id_of(self.reports(a)[0]["body"])
        sent = [e["body"] for e in self.reports(a) if report_id_of(e["body"]) == rid]
        run.check(ma["state"] == "done" and statuses[:2] == [429, 500] and 200 in statuses[len(a_now):]
                  and len(set(sent)) == 1,
                  f"once the fault was lifted A's result was stored, its refused report sent again under the same id "
                  f"with the same bytes ({statuses[:len(a_now)]} then {statuses[len(a_now):]})")
        run.check(len(self.receipts(a)) == len({report_id_of(e["body"]) for e in self.reports(a)})
                  and self.no_duplicate(a) == [], "one receipt per report id; nothing duplicated")

    # E6 ------------------------------------------------------------------------------------------------------------

    def e6(self) -> None:
        run = self.run
        print("  a REAL hub 409 for one session (the hub holds a receipt for that id with other bytes): held for a person")
        # (Independent review S3) The report carrying turn 1's end is caught at the proxy; the SCRIPT first sends the
        # hub its own report under that same id with other bytes (turn 1's end left out), which the hub applies and
        # keeps a receipt for; then the node's own request is forwarded, and the HUB itself refuses it: 409,
        # report_conflict. (The earlier proxy-made 409 adds nothing this does not: it is not kept.)
        c = self.start("gamma", other=True)
        rule = self.proxy.set(c, Rule("preempt", match=lambda b: 1 in ends_in(b), hook=self.conflict_first))
        d = self.start("delta")
        self.until("the node's report carrying turn 1's end to reach the hub after the script's own", rule.reached.is_set,
                   40)
        row = self.until("the conflicted report to be quarantined in the node's status",
                         lambda: (r := self.status_row(c)) and (r.get("report") or {}).get("quarantined") and r, 40)
        rid = row["report"]["report_id"]
        md = self.done(d, 1)
        run.check(md["state"] == "done", "the other session is unaffected: its result stored")
        held_bytes = self.journal(c)["attempt"]["data"]
        mine = [r for r in self.receipts(c) if r["report_id"] == rid]
        run.check(rule.answer is not None and rule.answer[0] == 409
                  and json.loads(rule.answer[1]).get("error") == "report_conflict"
                  and self.preempted[0] == 200 and len(mine) == 1 and report_id_of(rule.held) == rid
                  and held_bytes.encode() == rule.held and 1 in ends_in(rule.held),
                  f"the HUB refused report {rid[:8]} itself (409 report_conflict): it holds a receipt for that id, "
                  "applied from the script's own request with other bytes; the node's report carries turn 1's end")
        run.check((self.msg(c, 1) or {}).get("state") != "done",
                  "turn 1's result is not at the hub (the bytes the hub applied under that id had no end)")
        tries = len(self.reports(c))
        code = self.stop_node()
        self.start_node()
        time.sleep(3)
        row2 = self.status_row(c)
        j = self.journal(c)
        run.check(code == 0 and row2 is not None and (row2.get("report") or {}).get("report_id") == rid
                  and row2["report"].get("quarantined") and j["attempt"]["data"] == held_bytes,
                  "after a node restart it is still quarantined, the rejected attempt kept whole on disk")
        run.check(len(self.reports(c)) == tries, "nothing of it is sent again automatically")
        # SEEN by a person: `board report-held` on the node's machine (the view the running node publishes)
        out = self.until("board report-held to list it", lambda: (o := self.node_board("report-held")[1])
                         and rid in o and o, 20)
        run.check(c in out and "held: 409 (refused by the hub)" in out and "turn_ended #1" in out
                  and "GAMMA" not in out.upper(),
                  f"board report-held lists it: session, report {rid[:8]}, why (409), its events by kind and message "
                  "number, no reply text")
        self.proxy.clear(c)     # (the hub would take a NEW id; the held one is never sent again by itself)
        # A CLOSE MEANWHILE waits behind it: the order within a session is strict, the close never passes it
        self.left_open.add(c)
        run.board("session", "close", c)
        self.until("the session's `ended` to be committed behind the held report",
                   lambda: any(e["event"].get("kind") == "ended" for e in (self.journal(c) or {}).get("events", [])),
                   30)
        out = self.until("board report-held to show the close waiting behind it",
                         lambda: (o := self.node_board("report-held")[1]) and "ended" in o.split("waiting behind it:")[-1]
                         and o, 20)
        time.sleep(3)
        rec = self.session(c)
        code, _, err = self.run.board_rc("session", "start", str(run.project), self.text("again"), "--agent",
                                         self.agents[2], *self.model, "--json")
        run.check(rec.get("state") != "ended" and code != 0 and "already has a hosted session" in err,
                  f"while it is held the close waits (the hub's record: state={rec.get('state')!r}, "
                  f"stop={rec.get('stop')!r}) and {self.agents[2]} cannot start another session in this checkout")
        # DISCARDED by a person: refused without --confirm-loss, then asked; the running node applies it
        code, _, err = self.node_board("report-discard", c, rid, ok=False)
        run.check(code != 0 and "--confirm-loss" in err, "board report-discard asks nothing without --confirm-loss")
        _, out, _ = self.node_board("report-discard", c, rid, "--confirm-loss")
        run.check(out.startswith("asked:"), "board report-discard --confirm-loss asked the running node")
        rec = self.until("the hub to end the session once the held report is given up",
                         lambda: (r := self.session(c)).get("state") == "ended" and r, 30)

        def discarded():
            st = self.status_row(c) or {}
            return [d for d in st.get("ignored", []) if d.get("outcome") == "discarded" and d.get("report_id") == rid]
        gone = self.until_or_none(discarded, 15) or []
        listed = self.until_or_none(lambda: rid not in self.node_board("report-held")[1], 15)
        run.check(bool(gone) and {"kind": "turn_ended", "message": 1, "why": "discarded by a person (held: 409)"}
                  in gone[0]["items"] and bool(listed),
                  "the person's discard: the close went through and the hub ended the session; the loss is visible "
                  "in the node's status (a `discarded` diagnostic naming turn 1's end and why it was held); "
                  "board report-held no longer lists it")
        m1 = self.msg(c, 1) or {}
        run.check(m1.get("state") == "failed" and m1.get("detail") == DISCARDED_409 and self.no_duplicate(c) == [],
                  f"turn 1, whose result was given up, is FAILED at the hub for its true reason ({m1.get('detail')!r}), "
                  "not for the close; nothing ignored as settled")
        e = self.start("again", other=True)
        me = self.done(e, 1)
        run.check(me["state"] == "done", f"{self.agents[2]} then starts a new session in this checkout, and it runs")
        self.until("the discarded session's journal to settle", lambda: self.settled(c), 30)

    # E7 ------------------------------------------------------------------------------------------------------------

    def e7(self) -> None:
        run = self.run
        print("  a short outage for one session's reports (dropped unanswered): retried, byte for byte")
        s = self.start("epsilon")
        t0 = time.monotonic()
        rule = self.proxy.set(s, Rule("drop"))
        self.until("three tries during the outage", lambda: rule.used >= 3, 60)
        t1 = time.monotonic()
        short = [e for e in self.proxy.entries(kind="listing") if t0 <= e["t"] <= t1 and "wait=0" in e["path"]]
        print(f"  observed: during the {t1 - t0:.1f}s outage the node fetched the listing without waiting "
              f"{len(short)} times (its short cadence while a status is unreported; the same with the switch off)")
        row = self.status_row(s)
        run.check(row is not None and row["report"]["tries"] >= 2 and row["report"]["waiting_seconds"] > 0,
                  f"the node's status shows it waiting ({row and row['report']['tries']} tries, "
                  f"{row and row['report']['waiting_seconds']:.1f}s)")
        self.proxy.clear(s)
        m = self.done(s, 1)
        self.until("its journal to settle", lambda: self.settled(s), 30)
        posts = self.reports(s)
        dropped = {report_id_of(e["body"]) for e in posts if e["action"] == "dropped"}
        by_id: dict[str, set] = {}
        for e in posts:
            by_id.setdefault(report_id_of(e["body"]), set()).add(e["body"])
        receipts = self.receipts(s)
        run.check(m["state"] == "done" and len(dropped) == 1 and all(len(v) == 1 for v in by_id.values())
                  and {r["report_id"] for r in receipts} == set(by_id) and len(receipts) == len(by_id)
                  and self.no_duplicate(s) == [],
                  f"delivered once after it: the report dropped {rule.used} times was one id, resent byte for byte; "
                  f"{len(posts)} sends under {len(by_id)} ids, one receipt each, nothing ignored")

    # E8 ------------------------------------------------------------------------------------------------------------

    def e8(self) -> None:
        run = self.run
        print("  a child session's result reaching its parent once across a node kill")
        parent = self.start("parent")
        self.done(parent, 1)
        kid = self.start("apple", sleep=2, parent=parent)
        rule = self.proxy.set(kid, Rule("hold_before", match=lambda b: 1 in ends_in(b)))
        self.until("the child's terminal report to reach the proxy (held)", rule.reached.is_set, 60)
        rid = report_id_of(rule.held)
        run.check((self.journal(kid) or {}).get("attempt", {}).get("id") == rid and not self.rows(
            f"host.result.{parent}."), "the child's end is durable in the journal; no result yet at the hub")
        self.kill_node()
        self.proxy.clear(kid)
        self.start_node()
        mk = self.done(kid, 1)
        res = self.until("the result delivered to the parent", lambda: (r := [x for x in self.rows(
            f"host.result.{parent}.").values() if x.get("child") == kid]) and r[0].get("state") == "delivered" and r,
            90)
        carrier = self.done(parent, res[0]["carrier"])
        run.check(mk["state"] == "done" and len(res) == 1 and carrier["state"] == "done",
                  f"the child's result is stored once and delivered to its parent once (carrier message "
                  f"{res[0]['carrier']}, done)")
        given = self.carriers(kid)
        run.check(len(given) == 1, f"the parent's {self.provider} process was given it once (its wrapper's stdin log)")

    def carriers(self, kid: str) -> list[str]:
        """The turns written to the provider's processes that carry a result of this child (from the wrapper's stdin
        log, as the run's own `carriers`; for Codex its JSON-RPC lines, a `turn/start` whose input names the child)."""
        if self.provider == "claude":
            return self.run.carriers(kid)
        lines = self.run.codex_stdin_log.read_text().splitlines()
        return [t for t in lines if '"turn/start"' in t and "Results from" in t and f"(id {kid}," in t]

    # E9 ------------------------------------------------------------------------------------------------------------

    def e9(self) -> None:
        run = self.run
        print("  the node's graceful shutdown with unsent work, then a restart: delivered in order")
        # Only the report carrying turn 1's end is refused (503): message 1's `delivered` reaches the hub, so the hub
        # hands message 2 over while turn 1's end, and everything after it, waits in the journal.
        s = self.start("first", sleep=2)
        rule = self.proxy.set(s, Rule("statuses", statuses=[503], repeat=True, match=lambda b: 1 in ends_in(b)))
        self.send(s, "second")
        self.until("turn 1's end refused", rule.reached.is_set, 40)
        self.until("turn 2's end staged behind it", lambda: [e["event"].get("message") for e in
                                                             (self.journal(s) or {}).get("events", [])
                                                             if e["event"].get("kind") == "turn_ended"] == [1, 2], 40)
        self.until("turn 2's end staged behind it", lambda: [e["event"].get("message") for e in
                                                             (self.journal(s) or {}).get("events", [])
                                                             if e["event"].get("kind") == "turn_ended"] == [1, 2], 40)
        code = self.stop_node()
        run.check(code == 0, "the node stopped on SIGTERM (graceful, exit 0), not killed")
        run.check([e["event"].get("message") for e in self.journal(s)["events"]
                   if e["event"].get("kind") == "turn_ended"] == [1, 2]
                  and all((self.msg(s, n) or {}).get("state") != "done" for n in (1, 2)),
                  "both ends kept in the journal, in order; neither turn done at the hub")
        self.proxy.clear(s)
        self.start_node()
        m1, m2 = self.done(s, 1), self.done(s, 2)
        order = [n for e in self.reports(s) if e["action"] == "forwarded" for n in ends_in(e["body"])]
        run.check(m1["state"] == m2["state"] == "done" and order == [1, 2] and m1["ended_at"] <= m2["ended_at"],
                  f"both delivered after the restart, in order ({order})")

    # E10 -----------------------------------------------------------------------------------------------------------

    def e10(self) -> None:
        run = self.run
        print("  the switch OFF, on a fresh node directory: no journal, no report id on the wire")
        self.stop_node()
        off = run.tmp / "node-off"
        off.mkdir()
        (off / "board.toml").write_text(self.node_toml)
        self.start_node(off)
        sid = self.start("zeta")
        m = self.done(sid, 1)
        posts = self.reports(sid)
        run.check(m["state"] == "done" and posts and not any(report_id_of(e["body"]) for e in posts),
                  f"the result stored; none of its {len(posts)} report POSTs carried a report id")
        run.check(not (off / "data" / "node-logs" / "report-journal").exists()
                  and not (off / "data" / "node-logs" / "report-journal-status.json").exists(),
                  "no journal directory and no journal status file in the fresh node directory")
        run.check(not self.receipts(sid), "no receipt at the hub")
        logs = off / "data" / "node-logs"
        made = [n for n in ("report-held.json", "report-discard", "report-discard.lock") if (logs / n).exists()]
        r = subprocess.run([sys.executable, "-m", "agent_comms.cli", "report-held"], cwd=str(run.tmp),
                           capture_output=True, text=True, timeout=60, env=run.env | {"AGENT_COMMS_HOME": str(off)})
        run.check(made == [] and r.returncode == 0 and "no running node with [dispatch.sessions] report_journal on"
                  in r.stdout,
                  "no held-report view, request directory or consumer lock either; board report-held there says no "
                  "node with the journal on publishes")


def run_group(run, e2e) -> None:
    """E1-E10."""
    run.e2e = e2e
    DeliveryGroup(run).run_group()
