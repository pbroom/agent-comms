"""The Claude stand-in's `think-until PATH` (C3-2c-c part 0, for scripts/session-host-e2e.py's Z5): a turn with no tool
that lasts until the file exists, so a line that comes meanwhile runs as its own next turn; `hold PATH`, a tool call,
takes such a line into the turn. Driven raw through real pipes, with the hub's task frame around the word. And the
two waits the e2e script's Z2 and Z5 use instead of fixed sleeps (`_z_steers`, `_z_queued`), on a bare run object."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def line(text: str, uuid: str) -> bytes:
    return json.dumps({"type": "user", "uuid": uuid, "message": {"role": "user", "content": text}}).encode() + b"\n"


@pytest.mark.parametrize("word", ["think-until", "hold"])
def test_think_until_lasts_until_its_file_and_takes_no_queued_line_into_the_turn(tmp_path, word):
    release = tmp_path / "release"
    framed = f"<<<task 0a1b>>>\n{word} {release} n\n<<<end task 0a1b>>>"
    proc = subprocess.Popen([sys.executable, str(ROOT / "tests" / "stand_in_claude.py"), "--session-id", "s1"],
                            cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def until(stop) -> dict:
        for raw in proc.stdout:
            ev = json.loads(raw)
            if stop(ev):
                return ev
        raise AssertionError("the stand-in exited")
    try:
        proc.stdin.write(line(framed, "u-n"))
        proc.stdin.flush()
        until(lambda ev: ev.get("subtype") == "init")
        proc.stdin.write(line("s text", "u-s"))
        proc.stdin.flush()
        until(lambda ev: ev.get("type") == "command_lifecycle" and ev.get("command_uuid") == "u-s"
              and ev.get("state") == "queued")
        assert proc.poll() is None
        release.touch()
        first = until(lambda ev: ev.get("type") == "result")
        if word == "hold":
            assert first["user_message_uuids"] == ["u-n", "u-s"] and "; STEERED: S TEXT" in first["result"]
            return
        assert first["user_message_uuids"] == ["u-n"] and "STEERED" not in first["result"]
        assert f"{word.upper()} {str(release).upper()} N" in first["result"]
        second = until(lambda ev: ev.get("subtype") == "init")
        assert second["user_message_uuids"] == ["u-s"], "the queued line runs as its own next turn"
        assert until(lambda ev: ev.get("type") == "result")["result"] == "turn 2: S TEXT"
    finally:
        proc.kill()
        proc.wait()


def bare_run():
    spec = importlib.util.spec_from_file_location("e2e_c3_2c_c_0", ROOT / "scripts" / "session-host-e2e.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    run = object.__new__(mod.Run)
    run.procs = []
    return run


def test_z_steers_waits_for_the_steer_mode_on_the_hubs_record_and_says_what_it_waited_for():
    run = bare_run()
    seen = iter([[], ["restart"], ["restart", "steer", "held"]])
    run.hub_modes = lambda sid: next(seen)
    run._z_steers("s1", "Z2", 5)
    assert next(seen, None) is None, "it waited until the third read"
    run.hub_modes = lambda sid: ["restart"]
    with pytest.raises(SystemExit, match="timed out waiting for Z2: the hub's record of session s1 to say its "
                                         "process steers"):
        run._z_steers("s1", "Z2", 0.3)


def test_z_queued_is_the_processs_queued_word_for_the_written_line_only():
    run = bare_run()
    run.written_lines = lambda: [{"type": "user", "uuid": "u-s", "message": {"content": "frame: plum please z5"}},
                                 {"type": "user", "uuid": "u-n", "message": {"content": "think-until /x z5"}}]
    frames: list = []
    run.transcript = lambda sid: frames
    assert not run._z_queued("k", "plum please z5")
    frames += [{"type": "command_lifecycle", "command_uuid": "u-n", "state": "queued"},
               {"type": "command_lifecycle", "command_uuid": "u-s", "state": "started"}]
    assert not run._z_queued("k", "plum please z5"), "another line's word, or another word"
    frames.append({"type": "command_lifecycle", "command_uuid": "u-s", "state": "queued"})
    assert run._z_queued("k", "plum please z5")

    def unreadable(sid):
        raise OSError("not there yet")
    run.transcript = unreadable
    assert not run._z_queued("k", "plum please z5")
