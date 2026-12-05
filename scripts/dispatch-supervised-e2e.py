#!/usr/bin/env python3
"""End-to-end check of SUPERVISED dispatched runs through the key (Ownership C3-2c-c part 2): a real hub (`board
serve`), a real dispatcher (`board dispatch run`) and a real node (`board node`), each with `[dispatch.runs]
supervisor = true`, as subprocesses on free localhost ports in ONE temporary directory: the hub's board.toml,
agents.toml and database, the node's own board.toml, its logs, journal and run outbox, the project checkout and the
identities made for this run. Nothing here reads or writes the real board database, board.local.toml, agents.toml,
the real token files, ~/Library/LaunchAgents or ~/Library/Logs; every process it starts is stopped at the end.

    python scripts/dispatch-supervised-e2e.py                                   # the stand-in (tests/stand_in_run.py)
    python scripts/dispatch-supervised-e2e.py --claude-bin "$(command -v claude)" --codex-bin "$(command -v codex)"

With the stand-in:
P0. Both drain checks before anything ran: "yes" (exit 0).
P1. A supervised dispatched run that succeeds: published marked to the node (its hello said ready), started under
    its supervisor through the exact-attempt GO read, released through the node's outbox, settled from that
    attempt's release (exit 0).
P2. A run stopped live with `board dispatch stop`: its CLI and a member of its process group that ignores SIGTERM
    are running; the stop is bound to its attempt; the node's supervisor stops the whole group (the member is gone:
    the KILL after the grace); the attempt is released, by its supervisor's proof as the hub's own record says; the
    next dispatcher settles the run "stopped" from that attempt's release. While it ran, both drain checks answered
    "no" (exit 1).
P3. A run refused before GO: assigned while the node was ready; the node is restarted with its key OFF (it still owns
    run state, so it fetches marked work): it refuses the attempt before any launch with its typed reason; the hub
    keeps the reason; the dispatcher settles the run ONCE as a failed start (`refused_before_go`, its request
    blocked, never requeued); nothing launched it.
P4. Everything stopped: both drain checks "yes" (exit 0).
"Settled" is waited for as the dispatch record's status AND its `requests_settled`, which the dispatcher writes in a
later transaction than the status (`Run.settled`).
With --claude-bin and/or --codex-bin, for each CLI given: P1 (a successful run of the real CLI, which answers the
hub's prompt and exits) and P2 (a live stop of the real CLI while its turn runs a long `sleep`), with P0 and P4; the
stand-in's P3 is not repeated. Real CLIs run with no user settings or MCP servers (Claude: `--setting-sources=
--strict-mcp-config`, `--model haiku`; Codex: read-only sandbox), in the empty temp checkout.

Prints PASS at the end, or FAIL with what failed (exit 1)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_comms.config import create_agent  # noqa: E402

NODE = "laptop"
GRACE = 2
STAND_IN = ROOT / "tests" / "stand_in_run.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def toml_list(items) -> str:
    return "[" + ", ".join(json.dumps(str(x)) for x in items) + "]"


def alive(pid: int) -> bool:
    """Whether a pid THIS run's stand-in wrote is still there (a probe only, signal 0: nothing is signalled)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Run:
    def __init__(self, args):
        self.args = args
        self.tmp = Path(tempfile.mkdtemp(prefix="dispatch-supervised-e2e-")).resolve()
        self.hub_home, self.node_home, self.checkout = self.tmp / "hub", self.tmp / "node", self.tmp / "checkout"
        for d in (self.hub_home, self.node_home, self.checkout, self.tmp / "logs", self.tmp / "tokens"):
            d.mkdir()
        # The thread's project, as the HUB names it: a path that does not exist on this machine, so the hub (which runs
        # on the same machine here) has no run directory for it and the run goes to the node, which maps it to its own
        # checkout ([dispatch.worktrees]), as on two machines
        self.project = Path("/nonexistent-" + self.tmp.name)
        assert not self.project.exists()
        self.port = free_port()
        self.procs: dict[str, subprocess.Popen] = {}
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_COMMS_", "BOARD_"))}
        self.env |= {"PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1", "AGENT_COMMS_TOKEN_DIR": str(self.tmp / "tokens"),
                     "AGENT_COMMS_TOKEN_FILE": str(self.tmp / "tokens" / "human.token")}
        self.real = bool(args.claude_bin or args.codex_bin)
        if not self.real:
            (self.tmp / "home").mkdir()
            self.env["HOME"] = str(self.tmp / "home")       # the stand-in needs nothing of the user's
        self.failures: list[str] = []

    # ------------------------------------------------------------ set-up

    def agents(self) -> dict[str, tuple[str, list[str]]]:
        """agent name -> (its runtime, its runner on the node)."""
        py = [sys.executable, str(STAND_IN), "{prompt}"]
        if not self.real:
            self.hold = self.tmp / "p2-hold"
            self.member = self.tmp / "p2-member"
            return {"ok-agent": ("claude-code", py + ["out ok exit 0"]),
                    "long-agent": ("claude-code", py + [f"member {self.member} out up hold {self.hold}"]),
                    "refused-agent": ("claude-code", py + ["out never-run exit 0"])}
        out = {}
        if self.args.claude_bin:
            claude = [self.args.claude_bin, "-p", "{prompt}", "--permission-mode", "dontAsk", "--setting-sources=",
                      "--strict-mcp-config", "--model", "haiku"]
            out["claude-ok"] = ("claude-code", claude)
            out["claude-long"] = ("claude-code", claude + ["--allowedTools", "Bash(sleep:*)"])
        if self.args.codex_bin:
            # (Sol's review of fb13118, finding 1) as scripts/session-host-e2e.py isolates it: plugins and apps off, and
            # every MCP server the user's Codex configuration names disabled by a `-c` override for these processes
            # only, checked BEFORE anything is launched (one of them may be the user's real board)
            codex = [self.args.codex_bin, "exec", "--cd", "{project}", "--sandbox", "read-only", "--skip-git-repo-check",
                     "--disable", "plugins", "--disable", "apps", *self.codex_quiet(), "{prompt}"]
            out["codex-ok"] = ("codex-cli", codex)
            out["codex-long"] = ("codex-cli", codex)
        return out

    def child_environ(self) -> dict[str, str]:
        """The environment the node gives a dispatched Codex run: `dispatch.child_env` over the node process's own
        environment (this run's, with the node's AGENT_COMMS_HOME), as `Node._start` builds it."""
        from agent_comms.dispatch import DispatchConfig, child_env
        node_env = self.env | {"AGENT_COMMS_HOME": str(self.node_home)}
        return child_env("codex-ok", DispatchConfig(), environ=node_env, runtime="codex-cli")

    def codex_quiet(self) -> list[str]:
        """`-c` overrides that disable every MCP server the user's Codex configuration names, for this run's Codex
        processes only (scripts/session-host-e2e.py's `codex_quiet`): the names come from `codex mcp list --json`, and
        the list is asked again WITH the overrides; any server still enabled, or a name no override can carry, stops the
        run before anything is launched."""
        base = [self.args.codex_bin, "mcp", "list", "--json", "--disable", "plugins", "--disable", "apps"]
        env = self.child_environ()

        def listed(extra: list[str]) -> list[dict]:
            # (Sol's review of dcfe0d0, finding 1) in the environment and the directory the dispatched Codex itself
            # gets (the node's `child_env`, which keeps only its allowlist: an inherited CODEX_HOME is dropped), so the
            # configuration checked is the one the run loads
            r = subprocess.run(base + extra, cwd=str(self.checkout), capture_output=True, text=True, timeout=60,
                               env=env)
            if r.returncode != 0:
                raise SystemExit(f"FAIL: `codex mcp list` failed:\n{r.stderr[-800:]}")
            return [x for x in json.loads(r.stdout) if isinstance(x, dict)]

        names = [x.get("name") for x in listed([]) if x.get("enabled") is not False]
        odd = [n for n in names if not isinstance(n, str) or not n.replace("-", "").replace("_", "").isalnum()]
        if odd:
            raise SystemExit(f"FAIL: cannot disable these MCP servers with a -c override: {odd}")
        quiet = [x for n in names for x in ("-c", f"mcp_servers.{n}.enabled=false")]
        left = [x.get("name") for x in listed(quiet) if x.get("enabled") is not False]
        if left:
            raise SystemExit(f"FAIL: these MCP servers of the Codex configuration could not be disabled: {left}")
        print(f"codex: {len(names)} configured MCP server(s) disabled for this run's processes by -c override")
        return quiet

    def write_settings(self) -> None:
        agents_path = self.hub_home / "agents.toml"
        self.human_token = create_agent(agents_path, "human", "human", is_human=True)
        self.node_token = create_agent(agents_path, NODE, "node")
        self.roster = self.agents()
        for name, (runtime, _) in self.roster.items():
            create_agent(agents_path, name, runtime)
        (self.hub_home / "board.toml").write_text(f"""[server]
host = "127.0.0.1"
port = {self.port}
db_path = "data/board.db"
agents_path = "agents.toml"

[conversations]
enabled = false

# (no automatic retries here: a stand-in run never completes its request, and a retry would take the checkout the next
# scenario needs; that a typed refusal is never retried is pinned by tests/test_c3_2c_c_2.py with retries on)
[tasks]
auto_recover_stalled_work = false

[dispatch]
poll_seconds = 1
kill_grace_seconds = {GRACE}
live_minutes = 0.01

[dispatch.runs]
supervisor = true

[dispatch.nodes.{NODE}]
projects = {toml_list([self.project])}
agents = {toml_list(self.roster)}
""")
        self.write_node_settings(True)

    def write_node_settings(self, key: bool) -> None:
        runners = "\n".join(f"{json.dumps(n)} = {toml_list(r)}" for n, (_, r) in self.roster.items())
        (self.node_home / "board.toml").write_text(f"""[conversations]
enabled = false

[dispatch]
poll_seconds = 1
kill_grace_seconds = {GRACE}

[dispatch.runs]
supervisor = {"true" if key else "false"}

[dispatch.runners]
{runners}

[dispatch.worktrees]
{json.dumps(str(self.project))} = {json.dumps(str(self.checkout))}
""")

    def spawn(self, name: str, home: Path, *argv: str, **extra: str) -> None:
        log = open(self.tmp / "logs" / f"{name}.log", "a")
        self.procs[name] = subprocess.Popen([sys.executable, "-m", "agent_comms.cli", *argv], cwd=str(self.tmp),
                                            stdout=log, stderr=subprocess.STDOUT,
                                            env=self.env | {"AGENT_COMMS_HOME": str(home)} | extra)

    def stop(self, name: str) -> None:
        proc = self.procs.pop(name, None)
        if proc is None or proc.poll() is not None:
            return
        proc.send_signal(signal.SIGTERM)        # (its own child, by its handle)
        try:
            proc.wait(60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(10)
            self.fail(f"{name} did not stop on SIGTERM within 60 s and was killed")

    def log(self, name: str) -> str:
        try:
            return (self.tmp / "logs" / f"{name}.log").read_text()
        except OSError:
            return ""

    def wait_for(self, what: str, check, seconds: float = 90.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for name, proc in self.procs.items():
                if proc.poll() is not None:
                    raise SystemExit(f"FAIL: {name} exited early (code {proc.returncode}):\n{self.log(name)[-3000:]}")
            got = check()
            if got:
                return got
            time.sleep(0.2)
        raise SystemExit(f"FAIL: timed out waiting for {what}")

    def hub_up(self) -> bool:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/whoami",
                                     headers={"Authorization": "Bearer " + self.human_token})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=2) as r:
                return json.loads(r.read())["is_human"] is True
        except (OSError, ValueError, KeyError):
            return False

    def start_hub(self) -> None:
        self.spawn("hub", self.hub_home, "serve", "--port", str(self.port))
        self.wait_for("the hub to answer", self.hub_up)

    def start_node(self) -> None:
        before = self.log("node").count("connected to")
        self.spawn("node", self.node_home, "node", "--hub", f"http://127.0.0.1:{self.port}", "--name", NODE,
                   AGENT_COMMS_TOKEN=self.node_token)
        self.wait_for("the node to connect", lambda: self.log("node").count("connected to") > before)

    def start_dispatcher(self) -> None:
        self.spawn("dispatcher", self.hub_home, "dispatch", "run", BOARD_TOKEN=self.human_token)

    # ------------------------------------------------------------ the CLI

    def board(self, *argv: str, ok: bool = True) -> tuple[int, str, str]:
        r = subprocess.run([sys.executable, "-m", "agent_comms.cli", *argv], cwd=str(self.tmp), capture_output=True,
                           text=True, timeout=120,
                           env=self.env | {"AGENT_COMMS_HOME": str(self.hub_home), "BOARD_TOKEN": self.human_token})
        if ok and r.returncode != 0:
            raise SystemExit(f"FAIL: `board {' '.join(argv)}` exited {r.returncode}:\n{r.stdout}{r.stderr}")
        return r.returncode, r.stdout, r.stderr

    def jboard(self, *argv: str) -> dict:
        return json.loads(self.board("--json", *argv)[1])

    def drain(self, which: str) -> tuple[int, dict]:
        home = self.hub_home if which == "hub" else self.node_home
        r = subprocess.run([sys.executable, "-m", "agent_comms.cli", "drain-check", which, "--json"], cwd=str(self.tmp),
                           capture_output=True, text=True, timeout=120,
                           env=self.env | {"AGENT_COMMS_HOME": str(home)})
        try:
            return r.returncode, json.loads(r.stdout)
        except ValueError:
            return r.returncode, {"raw": r.stdout + r.stderr}

    def runs(self) -> dict[str, dict]:
        return {r["run_id"]: r for r in self.jboard("dispatch", "list", "--limit", "100")["runs"]}

    def run(self, rid: str) -> dict:
        return self.runs().get(rid) or {}

    def settled(self, rid: str, status: str) -> dict | None:
        """The run's dispatch record once its dispatcher has SETTLED it: `status` and `requests_settled` both there.
        `_finish` writes the status (with `released_attempt`) first and `requests_settled` in a LATER transaction, after
        each request is settled, so a record read on first sight of the status may not have it yet; the drain checks
        answer "yes" only once it is there."""
        x = self.run(rid)
        return x if x.get("status") == status and x.get("requests_settled") is not None else None

    def hub_record(self, rid: str) -> dict:
        """The hub's own record of a run (`node.run.<rid>` in THIS run's temporary hub database, opened read-only): its
        attempt and disposition as the hub keeps them, whatever the dispatch status view shows of a settled run."""
        import sqlite3
        conn = sqlite3.connect(f"file:{self.hub_home / 'data' / 'board.db'}?mode=ro", uri=True, timeout=30)
        try:
            row = conn.execute("SELECT value FROM board_state WHERE key = ?", ("node.run." + rid,)).fetchone()
        finally:
            conn.close()
        try:
            value = json.loads(row[0]) if row else None
        except ValueError:
            value = None
        return value if isinstance(value, dict) else {}

    def request(self, agent: str) -> str:
        p = self.jboard("post", f"please do the next step ({agent})", "--thread", str(self.thread), "--type", "request",
                        "--to", agent)
        return f"s{p['seq']}-{agent}"

    def check(self, ok: bool, what: str) -> None:
        print(("  ok   " if ok else "  FAIL ") + what, flush=True)
        if not ok:
            self.failures.append(what)

    def fail(self, what: str) -> None:
        self.check(False, what)

    # ------------------------------------------------------------ the scenarios

    def p0_drained(self, when: str) -> None:
        for which in ("hub", "node"):
            code, out = self.drain(which)
            self.check(code == 0 and out.get("drained") == "yes",
                       f"{when}: board drain-check {which} answers yes (exit {code}: {out.get('drained')})")

    def p1_success(self, agent: str) -> None:
        print(f"\n[P1] a supervised dispatched run that succeeds ({agent})", flush=True)
        rid = self.request(agent)
        self.wait_for(f"{rid} to be published marked", lambda: self.run(rid).get("supervised") is True)
        a = self.run(rid)["attempt"]
        r = self.wait_for(f"{rid} to be settled (status exited and requests_settled written)",
                          lambda: self.settled(rid, "exited"), 600 if self.real else 90)
        self.check(r.get("released_attempt") == a and r.get("requests_settled") == a,
                   f"{rid}: settled from this attempt's release (released_attempt and requests_settled both {a})")
        self.check(r.get("exit_code") == 0, f"{rid}: its CLI's exit code 0 (got {r.get('exit_code')})")
        self.check("refused_before_go" not in r, f"{rid}: not a refusal")

    def p2_live_stop(self, agent: str) -> None:
        print(f"\n[P2] a supervised run stopped live with board dispatch stop ({agent})", flush=True)
        rid = self.request(agent)
        self.wait_for(f"{rid} to run on the node", lambda: (self.run(rid).get("supervised_attempt") or {}).get(
            "disposition") is None and self.run(rid).get("status") == "running"
            and (self.member.with_suffix(".pid").exists() if not self.real else True), 90)
        if self.real:
            time.sleep(15)      # (its turn under way: the real CLI is given time to start its long `sleep`)
            if not self.turn_holds(rid, "after the 15 s wait"):
                return
        member = int(self.member.with_suffix(".pid").read_text()) if not self.real else None
        a = self.run(rid)["attempt"]
        for which in ("hub", "node"):
            code, out = self.drain(which)
            self.check(code == 1 and out.get("drained") == "no",
                       f"while it runs: board drain-check {which} answers no (exit {code})")
        if self.real and not self.turn_holds(rid, "after the drain checks, before the stop"):
            return
        self.board("dispatch", "stop")
        loop = self.procs.pop("dispatcher", None)
        if loop is not None:
            try:
                loop.wait(60)       # (it exits by itself on the stop flag)
            except subprocess.TimeoutExpired:
                self.procs["dispatcher"] = loop
                self.fail("the dispatcher did not exit within 60 s of board dispatch stop")
        self.wait_for(f"{rid}'s attempt to be released by its node", lambda: self.hub_released(rid), 120)
        if member is not None:
            self.check(not alive(member), "the group's member that ignores SIGTERM is gone (the supervisor's KILL)")
        self.start_dispatcher()
        r = self.wait_for(f"{rid} to be settled stopped (status stopped and requests_settled written)",
                          lambda: self.settled(rid, "stopped"), 60)
        self.check(r.get("released_attempt") == a and r.get("requests_settled") == a and r.get("stop_mode") == "halt",
                   f"{rid}: settled stopped (halt) from this attempt's release (released_attempt and "
                   f"requests_settled both {a})")
        # (C3-2c-d part 0 a) The proof is read from the HUB's record of the run, not from the settled dispatch record
        # (`list_runs` no longer adds `supervised_attempt` once `ended_at` is set, so that read could never fail): this
        # exact attempt, released, `by` "proof". A release by anything else (a person's, or none recorded) fails here.
        hub = self.hub_record(rid)
        disp = hub.get("disposition") or {}
        self.check(hub.get("attempt") == a and disp.get("state") == "released" and disp.get("by") == "proof",
                   f"{rid}: released by its supervisor's proof (the hub's record: attempt {hub.get('attempt')}, "
                   f"disposition {disp.get('state')}, by {disp.get('by')})")
        if not self.real:
            self.hold.touch()

    def turn_holds(self, rid: str, when: str) -> bool:
        """(A real CLI) P2 stops the run WHILE its turn runs: a turn that already ended (the CLI exited, or its attempt
        is released) leaves nothing to stop, and P2 FAILS, saying so, with the tail of the CLI's own output (what it did
        instead), never a pass or a skip."""
        r = self.run(rid)
        disp = (r.get("supervised_attempt") or {}).get("disposition")
        if r.get("status") == "running" and disp is None:
            return True
        self.fail(f"{rid}: the real CLI's turn ended early, {when} (status {r.get('status')}, disposition "
                  f"{(disp or {}).get('state')}): nothing left to stop live")
        log = self.tmp / "node" / "data" / "node-logs" / f"{rid}.log"
        try:
            tail = log.read_text(errors="replace")[-1500:]
        except OSError:
            tail = "(no run log)"
        print(f"  its run log, last lines:\n{tail}", flush=True)
        return False

    def hub_released(self, rid: str) -> bool:
        """The hub's record of the run's attempt says released (the dispatch status view shows it while unsettled), or
        the dispatch record has already taken that release (`released_attempt`: a stopping dispatcher settles a run
        whose node released it within its grace, as a real CLI that ends on TERM is; the view then no longer carries
        the attempt's disposition)."""
        r = self.run(rid)
        disp = (r.get("supervised_attempt") or {}).get("disposition") or {}
        return disp.get("state") == "released" or (r.get("attempt") is not None
                                                   and r.get("released_attempt") == r.get("attempt"))

    def p3_refused(self) -> None:
        print("\n[P3] a supervised run refused before GO (its node's key turned off after the assignment)", flush=True)
        self.wait_for("every earlier run settled", lambda: all(
            x.get("status") not in ("starting", "running", "orphaned") for x in self.runs().values()), 60)
        self.stop("node")
        rid = self.request("refused-agent")       # (the node's hello still fresh: ready)
        self.wait_for(f"{rid} to be published marked", lambda: self.run(rid).get("supervised") is True, 30)
        a = self.run(rid)["attempt"]
        self.write_node_settings(False)
        self.start_node()
        r = self.wait_for(f"{rid} to be settled (status exited and requests_settled written)",
                          lambda: self.settled(rid, "exited"), 60)
        self.check(r.get("refused_before_go") == "refused_key_off" and r.get("released_attempt") == a
                   and r.get("requests_settled") == a,
                   f"{rid}: settled once as a failed start, typed refused_key_off")
        self.check("never-run" not in (self.tmp / "node" / "data" / "node-logs" / f"{rid}.log").read_text()
                   if (self.tmp / "node" / "data" / "node-logs" / f"{rid}.log").exists() else True,
                   f"{rid}: nothing launched it")
        time.sleep(3)
        self.check(sum(1 for x in self.runs().values() if x.get("agent") == "refused-agent") == 1,
                   "no relaunch: one run of it, its request blocked")

    def setup_thread(self) -> None:
        p = self.jboard("post", "supervised dispatched runs, end to end", "--new", "e2e", "--project",
                        str(self.project))
        self.thread = p["thread_id"]
        self.board("dispatch", "allow", "--thread", str(self.thread), "--agents", ",".join(self.roster),
                   # (a real CLI's long turn: short sleeps, one call each, as scripts/session-host-e2e.py's real long
                   # turns run `sleep 12`; unconditional and first, so it never depends on what else the run can do)
                   "--purpose", "End-to-end check. If this request names a -long agent, FIRST, before anything else "
                   "and whatever else you can or cannot do: run the shell command `sleep 12` with your shell tool, "
                   "ten times, as ten separate tool calls one after another (never combined into one command, never "
                   "in the background). Then answer in one line.", "--max-launches", "50")

    def main(self) -> None:
        print(f"temp directory: {self.tmp}\nagent: " + ("stand-in (tests/stand_in_run.py)" if not self.real else
              ", ".join(x for x in (self.args.claude_bin, self.args.codex_bin) if x)), flush=True)
        self.write_settings()
        self.start_hub()
        print("\n[P0] both drain checks before anything ran (the hub's database just made)", flush=True)
        self.p0_drained("before")
        self.start_node()
        self.start_dispatcher()
        self.setup_thread()
        if not self.real:
            self.p1_success("ok-agent")
            self.p2_live_stop("long-agent")
            self.p3_refused()
        else:
            self.member = self.tmp / "unused"
            for cli in ("claude", "codex"):
                if f"{cli}-ok" in self.roster:
                    self.p1_success(f"{cli}-ok")
                    self.p2_live_stop(f"{cli}-long")
        print("\n[P4] everything stopped: both drain checks", flush=True)
        for name in ("dispatcher", "node", "hub"):
            self.stop(name)
        self.p0_drained("after")

    def cleanup(self) -> None:
        if self.failures and "hub" in self.procs:
            try:
                print("\n--- board dispatch list ---\n" + self.board("dispatch", "list", ok=False)[1][-3000:])
                print("--- board dispatch list --json (waiting) ---\n" + json.dumps(
                    self.jboard("dispatch", "list").get("waiting_for_ready_node")))
            except Exception as e:
                print(f"(board dispatch list failed: {type(e).__name__})")
        for name in ("dispatcher", "node", "hub"):
            self.stop(name)
        if self.failures:
            for name in ("dispatcher", "node", "hub"):
                print(f"\n--- the end of logs/{name}.log ---\n" + "\n".join(self.log(name).splitlines()[-40:]))
        if self.args.keep or self.failures:
            print(f"kept {self.tmp}")
        else:
            shutil.rmtree(self.tmp, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--claude-bin", metavar="PATH", help="the real Claude Code CLI (default: the stand-in)")
    ap.add_argument("--codex-bin", metavar="PATH", help="the real Codex CLI (default: the stand-in)")
    ap.add_argument("--keep", action="store_true", help="keep the temp directory")
    args = ap.parse_args()
    for flag in ("claude_bin", "codex_bin"):
        v = getattr(args, flag)
        if v is not None:
            v = os.path.abspath(os.path.expanduser(v))
            if not os.access(v, os.X_OK):
                ap.error(f"--{flag.replace('_', '-')} must be an executable")
            setattr(args, flag, v)
    run = Run(args)

    def terminated(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit("FAIL: terminated (SIGTERM) before the run was over")
    signal.signal(signal.SIGTERM, terminated)
    try:
        run.main()
    except SystemExit as e:
        if e.code not in (None, 0):
            print(str(e.code), flush=True)
            run.failures.append(str(e.code))
    finally:
        run.cleanup()
    if run.failures:
        print(f"\nFAIL: {len(run.failures)} check(s) failed")
        return 1
    print("\nPASS (" + ("stand-in" if not run.real else "real CLIs") + ")")
    return 0


if __name__ == "__main__":
    sys.exit(main())
