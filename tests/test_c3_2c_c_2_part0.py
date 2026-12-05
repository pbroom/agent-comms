"""C3-2c-c part 2, Part 0 (a): a steer refused for want of the `steer` mode says what is true in each state. Before a
Claude process's turn has begun (its first `init`), its node has not said what the process can do with a turn in
flight (no mode reported at all): the refusal says so, and that a retry may be taken. Once it has said (its modes, here
`restart` alone), the refusal is main's sentence. Fake processes, through the real routes (test_session_restart_hub's
helpers)."""
from agent_comms import hosted_steer

from test_hosted_sessions import show, start, tick  # noqa: F401
from test_hosted_tree import senv, stored  # noqa: F401
from test_session_restart_hub import begin, post_send


def test_c3_2c_c_2_p0_a_a_steer_before_the_process_said_is_refused_as_not_yet_said_then_as_cannot(senv):
    sid = start(senv, "first")["session_id"]
    tick(senv)
    assert show(senv, sid)["in_flight"] == 1 and not stored(senv, sid).get("modes"), "delivered, no init yet"
    r = post_send(senv, sid, "x", expect=409, mode="steer")
    assert r["message"] == f"cannot steer into session {sid}: {hosted_steer.REFUSED['cli_unsaid']}"
    assert "try again shortly" in r["message"] and "(its node says so)" not in r["message"]
    begin(senv, sid)        # its `init`: it says what it can (`restart`; this CLI version does not steer)
    assert stored(senv, sid)["modes"] == ["restart"]
    r = post_send(senv, sid, "x", expect=409, mode="steer")
    assert r["message"] == f"cannot steer into session {sid}: {hosted_steer.REFUSED['cli']}"
