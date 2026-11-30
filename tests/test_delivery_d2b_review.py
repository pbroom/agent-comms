"""Delivery D2b, Sol's review of 3b47f47: pins for each finding, on the same real hub and node as
tests/test_delivery_d2b.py."""
from __future__ import annotations

import json
import threading

import pytest

from agent_comms import report_delivery
from agent_comms.node_sessions import SEQ_FILE

from test_delivery_d2b import jenv, jtick, later, sends, turn_ends, wire  # noqa: F401
from test_hosted_sessions import msg, show, start

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


# ------------------------------------------------------------ finding 3: a session's completions, in order


def test_an_older_completion_stalled_after_its_receipt_never_overwrites_a_newer_ones(jenv):
    """(Finding 3) Report 1 of A is answered (its receipt durable, its claim ended) and its worker stalls before the
    runner's updates. A newer report of A is claimed by another worker: it waits for the first to finish, so the
    runner's acknowledgement for A is the NEWER report's, never overwritten by the older one."""
    import time
    runner = jenv.node.sessions
    d = runner.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)
    turn_ends(jenv, sid)
    tick_only(jenv)
    real_after = d._after
    stalled, go, calls = threading.Event(), threading.Event(), []

    def after(*a):
        calls.append(a[4])                  # (its send time)
        if len(calls) == 1:
            stalled.set()
            go.wait(10)
        real_after(*a)
    d._after = after
    first = threading.Thread(target=lambda: d.send_once(limit=1))
    first.start()
    assert stalled.wait(5), "report 1 answered; its runner updates stalled"
    jenv.clock.advance(5)
    runner.reported.pop(sid, None)          # (a newer status to report: report 2)
    second = threading.Thread(target=lambda: d.send_once(limit=1))
    second.start()
    time.sleep(0.3)
    assert second.is_alive() and len(calls) == 1, "report 2 waits for report 1's completion"
    go.set()
    first.join(10)
    second.join(10)
    assert len(calls) == 2 and calls[1] > calls[0]
    assert runner.report_ack[sid][0] == calls[1], "the newer report's acknowledgement stands"


def tick_only(env):
    from test_hosted_sessions import tick
    tick(env)


# ------------------------------------------------------------ finding 5: a 422 waits for a newer listing


def test_a_report_refused_422_waits_for_a_newer_listing_while_its_siblings_go_on(jenv):
    """(Finding 5) A's keyed report is refused 422 and the listing stalls (no pass runs). However often the workers
    look, A's report is not sent again (no try is spent, so it is due at once: it is held back until a NEWER listing
    is applied); B's report goes. Once a newer listing is applied, A's report goes once more."""
    from test_delivery_d2b import two_sessions
    from test_hosted_sessions import init, result
    a, b, by = two_sessions(jenv)
    w = wire(jenv, lambda m, path, body: 422 if path.endswith(a) and body and "report_id" in body else None)
    by[a].emit(init(a), result(a, text="for a"))
    by[b].emit(init(b), result(b, text="for b"))
    tick_only(jenv)                         # (one listing applied, the ends committed; then the listing stalls)
    for _ in range(5):
        later(jenv.node, 70)
        sends(jenv)
    posts_a = [1 for path, _, _ in w.posts if path.endswith(a)]
    assert len(posts_a) == 1, "sent once, then held back while no newer listing came"
    assert msg(jenv, b, 1)["state"] == "done", "B was not held back"
    tick_only(jenv)                         # (a newer listing: A may go once more)
    sends(jenv)
    assert len([1 for path, _, _ in w.posts if path.endswith(a)]) == 2


# ------------------------------------------------------------ finding 4: stamps and the status file, one at a time


def test_concurrent_workers_take_distinct_stamps_and_the_saved_stamp_is_the_highest(jenv):
    """(Finding 4) Eight workers take report stamps at once: every stamp is distinct, and the stamp saved on disk is
    the highest one taken (never an older one written last, never a temporary file lost to another writer)."""
    d = jenv.node.sessions.delivery
    got, errors = [], []

    def take():
        try:
            for _ in range(100):
                got.append(d.stamp())
        except Exception as e:      # (a race on the fixed temporary path shows as FileNotFoundError)
            errors.append(type(e).__name__)
    threads = [threading.Thread(target=take) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == [] and len(got) == 800 and len(set(got)) == 800
    saved = json.loads((jenv.tmp / "laptop-logs" / SEQ_FILE).read_text())["seq"]
    assert saved == max(got)


def test_concurrent_status_writes_never_collide(jenv):
    """(Finding 4) The status file written by several workers at once: never a failed write, always whole JSON."""
    d = jenv.node.sessions.delivery
    sid = start(jenv)["session_id"]
    jtick(jenv)

    def write():
        for _ in range(50):
            d._last_view = None         # (each call writes)
            d._write_status()
    threads = [threading.Thread(target=write) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(w[0] == "status" for _, w in d._said), "no status write failed"
    json.loads((jenv.tmp / "laptop-logs" / report_delivery.STATUS_FILE).read_text())
    assert show(jenv, sid)
