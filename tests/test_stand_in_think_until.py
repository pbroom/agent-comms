"""The Claude stand-in's `think-until PATH` (C3-2c-c part 0, for scripts/session-host-e2e.py's Z5): a turn with no tool
that lasts until the file exists, so a line that comes meanwhile runs as its own next turn; `hold PATH`, a tool call,
takes such a line into the turn. Driven raw through real pipes, with the hub's task frame around the word. And the
two waits the e2e script's Z2 and Z5 use instead of fixed sleeps (`_z_steers`, `_z_queued`), on a bare run object."""
import importlib.util
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def line(text: str, uuid: str) -> bytes:
    return json.dumps({"type": "user", "uuid": uuid, "message": {"role": "user", "content": text}}).encode() + b"\n"


FRAME_SECONDS = 20


class Frames:
    """The stand-in's stdout lines, read on a thread of their own, so a frame that never comes fails its wait by a
    deadline (naming the frame) instead of blocking the test on an open pipe (Sol's review of 7dce88c)."""

    def __init__(self, proc):
        self.lines: queue.Queue = queue.Queue()
        self.arrived: dict[int, float] = {}     # (C3-2c-c part 2, Part 0 b) id of a returned frame -> when it was read

        def read():
            for raw in proc.stdout:
                self.lines.put((time.monotonic(), raw))
            self.lines.put(None)
        threading.Thread(target=read, daemon=True).start()

    def until(self, what: str, stop, seconds: float = FRAME_SECONDS) -> dict:
        deadline = time.monotonic() + seconds
        while True:
            # (Sol's approval of 004a233) the time left is checked before EVERY read: `get(timeout=0)` would still
            # hand over buffered frames, so a stream of other frames could carry the wait past its deadline
            left = deadline - time.monotonic()
            try:
                if left <= 0:
                    raise queue.Empty
                raw = self.lines.get(timeout=left)
            except queue.Empty:
                raise AssertionError(f"no {what} from the stand-in within {seconds} s") from None
            if raw is None:
                raise AssertionError(f"the stand-in exited before its {what}")
            at, raw = raw
            ev = json.loads(raw)
            if stop(ev):
                self.arrived[id(ev)] = at
                return ev

    def quiet(self, what: str, seconds: float) -> None:
        """(C3-2c-c part 2, Part 0 b) No `result` frame for `seconds`: the turn in flight is still running."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            try:
                got = self.lines.get(timeout=left)
            except queue.Empty:
                return
            assert got is not None, f"the stand-in exited while {what}"
            ev = json.loads(got[1])
            assert ev.get("type") != "result", f"a result came while {what}: {ev}"


def stand_in(tmp_path):
    return subprocess.Popen([sys.executable, str(ROOT / "tests" / "stand_in_claude.py"), "--session-id", "s1"],
                            cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


@pytest.mark.parametrize("word", ["think-until", "hold"])
def test_think_until_lasts_until_its_file_and_takes_no_queued_line_into_the_turn(tmp_path, word):
    release = tmp_path / "release"
    framed = f"<<<task 0a1b>>>\n{word} {release} n\n<<<end task 0a1b>>>"
    proc = stand_in(tmp_path)
    frames = Frames(proc)
    until = frames.until
    try:
        proc.stdin.write(line(framed, "u-n"))
        proc.stdin.flush()
        until("init of N's turn", lambda ev: ev.get("subtype") == "init")
        proc.stdin.write(line("s text", "u-s"))
        proc.stdin.flush()

        def queued(ev: dict) -> bool:
            # (C3-2c-c part 2, Part 0 b) N's turn must still be running: a result before the release fails here
            assert ev.get("type") != "result", f"N's turn ended before its file existed: {ev}"
            return (ev.get("type") == "command_lifecycle" and ev.get("command_uuid") == "u-s"
                    and ev.get("state") == "queued")
        until("command_lifecycle queued for S", queued)
        # the turn outlasts S's arrival: nothing ends it while its file does not exist (a turn that ignored the file
        # would have ended within milliseconds of its init)
        frames.quiet("N's file does not exist yet", 1.0)
        assert proc.poll() is None
        released = time.monotonic()
        release.touch()
        first = until("result of N's turn", lambda ev: ev.get("type") == "result")
        assert frames.arrived[id(first)] >= released, "N's result was read before its file existed"
        if word == "hold":
            assert first["user_message_uuids"] == ["u-n", "u-s"] and "; STEERED: S TEXT" in first["result"]
            return
        assert first["user_message_uuids"] == ["u-n"] and "STEERED" not in first["result"]
        assert f"{word.upper()} {str(release).upper()} N" in first["result"]
        second = until("init of S's own turn", lambda ev: ev.get("subtype") == "init")
        assert second["user_message_uuids"] == ["u-s"], "the queued line runs as its own next turn"
        assert until("result of S's own turn", lambda ev: ev.get("type") == "result")["result"] == "turn 2: S TEXT"
    finally:
        proc.kill()
        proc.wait()


def test_a_frame_that_never_comes_fails_its_wait_by_its_deadline_naming_it(tmp_path):
    """(Sol's review of 7dce88c) The stand-in writes nothing before its first stdin line and keeps its stdout open:
    the wait for an `init` that never comes fails by its deadline, naming the frame; and once the process is gone,
    a wait says it exited."""
    proc = stand_in(tmp_path)
    frames = Frames(proc)
    try:
        started = time.monotonic()
        with pytest.raises(AssertionError, match=r"no init of N's turn from the stand-in within 0.5 s"):
            frames.until("init of N's turn", lambda ev: ev.get("subtype") == "init", seconds=0.5)
        assert time.monotonic() - started < 10 and proc.poll() is None
    finally:
        proc.kill()
        proc.wait()
    with pytest.raises(AssertionError, match=r"the stand-in exited before its init of N's turn"):
        frames.until("init of N's turn", lambda ev: ev.get("subtype") == "init", seconds=10)


def test_buffered_frames_never_carry_a_wait_past_its_deadline():
    """(Sol's approval of 004a233) Frames already buffered when the deadline is reached are not read: 1000 other
    frames and then the matching one, all buffered, with no time left, fail the wait; a match is never taken late."""
    from types import SimpleNamespace
    other, match = b'{"type": "other"}\n', b'{"type": "result"}\n'
    frames = Frames(SimpleNamespace(stdout=[other] * 1000 + [match]))
    deadline = time.monotonic() + 10
    while frames.lines.qsize() < 1002 and time.monotonic() < deadline:     # every line and the end, buffered
        time.sleep(0.01)
    assert frames.lines.qsize() == 1002
    with pytest.raises(AssertionError, match=r"no result from the stand-in within 0 s"):
        frames.until("result", lambda ev: ev.get("type") == "result", seconds=0)
    assert frames.lines.qsize() == 1002, "nothing was read once no time was left"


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
