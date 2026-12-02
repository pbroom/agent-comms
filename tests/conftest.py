from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from agent_comms.config import Settings, create_agent
from agent_comms import notify
from agent_comms.core import Board, Principal

PROJECT = "/work/repo"


def pytest_addoption(parser):
    # (PS1b, A2) A golden recording is written ONLY with this explicit opt-in (`uv run pytest --record-goldens ...`),
    # run against main's own code; without it a missing fixture or key FAILS and no fixture is touched.
    parser.addoption("--record-goldens", action="store_true", default=False,
                     help="write a missing golden recording (run only against main's code) instead of failing")


def golden_compare(request, path, key: str, got, base: str | None = None) -> None:
    """(PS1b, A2) Compare `got` with the recording `key` in the JSON file `path`. A missing file or key FAILS, unless
    the run opted in (`--record-goldens`): then it is written and the test is skipped as a recording run. (A3) With
    `base`, a recording run must be made with main's package: the imported `agent_comms` resolves to ANOTHER checkout
    than these tests', and that checkout's HEAD is `base`; anything else fails and writes nothing."""
    import json
    golden = json.loads(path.read_text()) if path.exists() else {}
    if key not in golden:
        if not request.config.getoption("--record-goldens"):
            pytest.fail(f"no golden recording {key!r} in {path.name}: record it against main with --record-goldens")
        if base is not None:
            import subprocess
            from pathlib import Path
            import agent_comms
            package_root = Path(agent_comms.__file__).resolve().parents[1]
            tests_root = Path(__file__).resolve().parents[1]
            head = subprocess.run(["git", "-C", str(package_root), "rev-parse", "HEAD"], capture_output=True,
                                  text=True).stdout.strip()
            if package_root == tests_root or head != base:
                pytest.fail(f"a recording must run against main's package at {base}: imported from {package_root} "
                            f"at {head or 'no commit'}")
        golden[key] = got
        path.write_text(json.dumps(golden, indent=1, sort_keys=True) + "\n")
        pytest.skip(f"recorded the {key} golden (--record-goldens; run against main)")
    assert got == golden[key]

# Every agent post that asks the human (needs_response=true, to nobody or to the human) must carry a decision_question
# (core.Board._check_asks_human_format). Tests that only need such a post use ASK: two options that only answer (no
# approval, no mechanical action).
ASK = {"question": "Which way?", "context": "",
       "options": [{"id": "yes", "label": "Go ahead", "description": "Proceed as described", "outcome": "answered"},
                   {"id": "no", "label": "Hold off", "description": "Do nothing for now", "outcome": "answered"}],
       "recommended_option_id": "yes"}


def legacy_plain(env, post_id: int, type: str | None = None) -> None:
    """Make a post look like one stored before the format was enforced: no decision_question (and optionally
    another type), as live boards still hold."""
    env.board.conn.execute("UPDATE posts SET decision_question = NULL, type = COALESCE(?, type) WHERE id = ?",
                           (type, post_id))


# A parallel run (`pytest -n auto --dist worksteal`, README "Tests") starts this test first. It runs
# scripts/session-host-e2e.py, which takes about 300 s (measured by C3-3 T3), mostly waiting: longer than the rest of
# the suite on 18 workers (about 45 s), so started late it decides the wall time. Started first, with worksteal handing what
# was queued behind it to idle workers, the run ends soon after it does. Only one test goes first: a worker
# holds the test after the one it is running (pytest's `nextitem`), so a second long test placed next would wait
# out the first. Order only: every test still runs, and a serial `pytest` keeps its usual order. If the node id
# changes, nothing breaks; the test is simply not moved.
START_FIRST_IN_PARALLEL = "tests/test_hosted_sessions.py::test_the_end_to_end_script_passes_with_the_stand_in"


def pytest_collection_modifyitems(config, items):
    if not hasattr(config, "workerinput"):     # only an xdist worker has it: a serial run keeps its order
        return
    items.sort(key=lambda item: item.nodeid != START_FIRST_IN_PARALLEL)     # stable: the rest keep their order


@pytest.fixture(autouse=True)
def _hostlog_fresh(monkeypatch):
    """Host-side logging's one writer (agent_comms.hostlog), between tests: before and after each, the writer idle
    (bounded) and the queue empty, so no record crosses into the next test's handlers (`caplog`); a generous
    acknowledgement bound for the suite, so machine load never turns a late handoff into a failed `caplog` assertion
    (tests of blocked handlers set it small themselves)."""
    from agent_comms import hostlog
    monkeypatch.setattr(hostlog, "ACK_SECONDS", 30.0)
    hostlog._reset()
    yield
    hostlog._reset()


SUPERVISOR_LEFT_SECONDS = 15.0     # (P7) how long a supervisor still running at a test's end gets to stop its group
_SHIM_INIT: list = []              # (review of #147, R2) `ShimChild.__init__` as the module defines it, taken once


@pytest.fixture(autouse=True)
def _no_supervisor_left(request, monkeypatch):
    """(C3-2b-5, Part 0, P7, from the deploy of 4d09c3a: supervisors left behind by suite runs, parent pid 1) Every
    process-group supervisor a test starts (each `shimchild.ShimChild` made in it: this test process's own child) is
    GONE when the test ends. Torn down after the test's own fixtures (an autouse fixture of the conftest), it looks at
    each one through its own handle only: still running, it is continued (a test may have paused it with SIGSTOP, and
    a stopped process never reads its command pipe's end), its command pipe is closed (it then stops its own group,
    TERM, the grace, KILL, and exits) and it is waited for, up to SUPERVISOR_LEFT_SECONDS, then killed through its handle
    if it still runs. (Review of #147, R3) EITHER WAY the test ERRORS, naming it: a test must leave no supervisor
    running, whether or not this guard's own stop then worked. Nothing is listed or signalled that this test did not
    start.
    (Review of #147, R2) The recorder is set through the SHARED `monkeypatch`, so its undo is in order with a test's
    own patch of `ShimChild.__init__` (the test's first, then this one's): the class always gets its original back, and
    each setup checks it has it (a leaked wrapper errors the next test). A test that calls `monkeypatch.undo()` itself
    stops the recording from then on (its later supervisors are its own fixtures' to reap)."""
    import signal as _signal
    import time as _time
    try:
        from agent_comms import shimchild
    except Exception:       # (a module that cannot import it starts no supervisor)
        yield
        return
    if not _SHIM_INIT:
        _SHIM_INIT.append(shimchild.ShimChild.__init__)
    assert shimchild.ShimChild.__init__ is _SHIM_INIT[0], "ShimChild.__init__ was left patched by an earlier test"
    made: dict = {}         # shim pid -> the LAST handle made for it (a test may cut one's making and make another)
    real = shimchild.ShimChild.__init__

    def init(self, *args, **kw):
        real(self, *args, **kw)
        made[self.pid] = self
    monkeypatch.setattr(shimchild.ShimChild, "__init__", init)
    yield
    left, stopped = [], []
    for h in made.values():
        try:
            if h.shim_poll() is not None:
                continue
            stopped.append(h.pid)
            h._kill_shim(_signal.SIGCONT)
            h.close_commands()
            deadline = _time.monotonic() + SUPERVISOR_LEFT_SECONDS
            while h.shim_poll() is None and _time.monotonic() < deadline:
                _time.sleep(0.05)
            if h.shim_poll() is None:
                left.append(h.pid)
                h._kill_shim()
                h.shim_poll()
        except Exception as e:      # (a handle a test made with a fake process, or closed: said, never hidden)
            left.append(f"{getattr(h, 'pid', '?')} ({type(e).__name__})")
    assert not stopped and not left, (f"{request.node.nodeid}: supervisors still running at the test's end: "
                                      f"{stopped} (stopped by the conftest), of which not stopped in "
                                      f"{SUPERVISOR_LEFT_SECONDS:g} s and killed through their handles: {left}")


@pytest.fixture(autouse=True)
def _no_real_notifications(monkeypatch):
    """Tests never spawn osascript; tests that exercise delivery inject their own deliverer."""
    monkeypatch.setattr(notify.MacOSDeliverer, "available", lambda self: False)


@pytest.fixture(autouse=True)
def _no_real_conversation_homes(monkeypatch, tmp_path_factory):
    """Tests never read the machine's real ~/.claude or ~/.codex: the defaults point at empty directories."""
    empty = tmp_path_factory.mktemp("no-client-homes")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(empty / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(empty / "codex"))


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@dataclass
class Env:
    board: Board
    clock: FakeClock
    settings: Settings
    tokens: dict[str, str]
    p: dict[str, Principal] = field(default_factory=dict)
    sid: dict[str, int] = field(default_factory=dict)

    def session(self, name: str, project: str = PROJECT, worktree: str | None = None) -> int:
        return self.board.register_session(self.p[name], project, worktree)["session_id"]

    def thread(self, title: str = "t", as_: str = "human") -> int:
        return self.board.create_thread(self.p[as_], self.sid[as_], title, PROJECT)["id"]

    def post(self, as_: str, thread_id: int, body: str = "hi", type: str = "status", **kw) -> dict:
        return self.board.create_post(self.p[as_], kw.pop("session_id", self.sid[as_]), body=body, type=type,
                                      thread_id=thread_id, **kw)

    def accepted_task(self, thread_id: int, **fields) -> int:
        fields.setdefault("title", "task")
        return self.board.create_task(self.p["human"], self.sid["human"], thread_id, **fields)["id"]


def make_env(tmp_path, **overrides) -> Env:
    s = Settings(db_path=tmp_path / "board.db", agents_path=tmp_path / "agents.toml")
    for k, v in overrides.items():
        setattr(s, k, v)
    tokens = {"human": create_agent(s.agents_path, "human", "human", is_human=True)}
    for name, rt in (("claude", "claude-code"), ("codex", "codex-cli"), ("grok", "grok")):
        tokens[name] = create_agent(s.agents_path, name, rt)
    clock = FakeClock()
    board = Board(s, clock=clock)
    env = Env(board, clock, s, tokens)
    for name, tok in tokens.items():
        env.p[name] = board.authenticate(tok)
        env.sid[name] = env.session(name)
    return env


@pytest.fixture
def env(tmp_path) -> Env:
    return make_env(tmp_path)
