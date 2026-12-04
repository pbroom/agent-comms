"""(C3-2c-b-3) Makes tests/fixtures/c3_2c_b_3_forward/ (main.sqlite3, golden.json) with MAIN's code: main's agent_comms
and main's test helpers are imported from a worktree of 3d2d732 at .tmp/main-3d2d732 (git-ignored), before anything
else; only the shared scenario (tests/c3_2c_b_3_forward.py) comes from this tree. Not a suite test. To remake:
    git worktree add -b codex/c3-2c-b-3-main-3d2d732 .tmp/main-3d2d732 3d2d732da64226366cc771d0f1d7b15aa3892559
    uv run pytest scripts/c3_2c_b_3_forward_fixture.py -q -p no:randomly"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
EXPORT = REPO / ".tmp" / "main-3d2d732"
OUT = REPO / "tests" / "fixtures" / "c3_2c_b_3_forward"
MAIN = "3d2d732da64226366cc771d0f1d7b15aa3892559"

for _name in list(sys.modules):
    if _name == "agent_comms" or _name.startswith("agent_comms.") or _name in ("conftest", "test_dispatch",
                                                                               "test_nodes"):
        del sys.modules[_name]
sys.path[:0] = [str(EXPORT), str(EXPORT / "tests"), str(REPO / "tests")]


def test_generate(tmp_path, monkeypatch):
    import agent_comms
    assert Path(agent_comms.__file__).resolve().is_relative_to(EXPORT.resolve()), agent_comms.__file__
    from fastapi.testclient import TestClient
    from agent_comms import dispatch, nodes
    from agent_comms.api import create_app
    from agent_comms.config import Settings, create_agent
    from agent_comms.core import Board
    from agent_comms.dispatch import DispatchConfig, Dispatcher
    from agent_comms.node import Node
    import conftest
    import test_dispatch
    import test_nodes
    assert Path(conftest.__file__).resolve().is_relative_to(EXPORT.resolve())
    import c3_2c_b_3_forward as fw
    monkeypatch.setattr(dispatch.shutil, "which", lambda executable, **kw: "/fake/" + executable)
    monkeypatch.setattr(dispatch, "git_run_directory_blocker", lambda cwd, env: None)
    m = SimpleNamespace(make_env=conftest.make_env, Env=conftest.Env, FakeClock=conftest.FakeClock,
                        DispatchConfig=DispatchConfig, Dispatcher=Dispatcher, FakeSpawner=test_dispatch.FakeSpawner,
                        FakeProcs=test_dispatch.FakeProcs, Recorder=test_dispatch.Recorder,
                        new_dispatcher=test_dispatch.new_dispatcher, allow=test_dispatch.allow,
                        human_post=test_dispatch.human_post, create_agent=create_agent, create_app=create_app,
                        TestClient=TestClient, Node=Node, fake_os=test_nodes.fake_os, Settings=Settings, Board=Board,
                        nodes=nodes)
    OUT.mkdir(parents=True, exist_ok=True)
    (tmp_path / "build").mkdir()
    (tmp_path / "ex").mkdir()
    built = fw.build(m, tmp_path / "build", OUT / "main.sqlite3")
    ex = fw.exercise(m, tmp_path / "ex", OUT / "main.sqlite3", built)
    (OUT / "golden.json").write_text(json.dumps({"made_by": MAIN, "build": built, "exercise": ex}, indent=1,
                                                sort_keys=True) + "\n")
