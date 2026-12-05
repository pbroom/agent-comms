"""Ownership C3-2c-d: one routing decision per pending item per pass for a key-on dispatcher, and the revalidation at
both writes (the handoff's, the publication's). DESIGN_NOTES "Ownership C3-2c-d: one routing decision per pass" has
each decision, its pin here and its row (scripts/mutation_rows_c3_2c_c.py, keys ending 13, and the re-anchored DS12
rows). On the real hub's board and dispatcher (`nenv`), hellos said through `nodes.hello` as each node's process would."""
from __future__ import annotations

import pytest

from agent_comms import access, browser_readiness as br, dispatch, nodes
from agent_comms.config import create_agent

from conftest import PROJECT
from test_access_routing import ORIGIN, SIGNED_IN, signed_in_request
from test_c3_2c_c_2 import pending, ready, request_state
from test_dispatch import allow, human_post, runs
from test_nodes import nenv  # noqa: F401  (fixture)

GRANT = {"projects": [PROJECT], "agents": ["grok"]}


def node(env, name: str) -> None:
    env.p[name] = env.board.authenticate(create_agent(env.settings.agents_path, name, "node"))


def hi(env, name: str, runners=("grok",), cap=None, **kw) -> dict:
    return nodes.hello(env.board, env.p[name], [PROJECT], list(runners), 2, run_attempts=cap, **kw)


def left(env) -> int:
    return env.board.active_dispatch_rules(env.p["human"])[0]["launches_left"]


def assigned(env) -> list[dict]:
    """Every assignment on the hub (nodes.RUN_PREFIX): what any node could be handed."""
    return [nodes.run(env.board, k[len(nodes.RUN_PREFIX):]) for (k,) in env.board.conn.execute(
        "SELECT key FROM board_state WHERE key LIKE ?", (nodes.RUN_PREFIX + "%",))]


def routed(env) -> list:
    return env.board.conn.execute("SELECT key FROM board_state WHERE key LIKE ?",
                                  (access.ROUTED_PREFIX + "%",)).fetchall()


def bound(env, agent="grok") -> dict:
    """A request bound to a headless browser target (browser-bound work, not signed-in)."""
    from test_dispatch_headless_browser import URL
    post = human_post(env, [agent], body="Browser audit of the About dialog")
    br.bind_request(env.board, env.p["human"], env.sid["human"], post["id"], agent, URL)
    return post


def once(fn):
    """`fn` runs on the first call only: the change lands at one moment of one pass."""
    def go(*a, **k):
        if not go.done:
            go.done = True
            fn()
    go.done = False
    return go


def before(monkeypatch, obj, name, fn):
    real = getattr(obj, name)
    hook = once(fn)

    def racing(*a, **k):
        hook()
        return real(*a, **k)
    monkeypatch.setattr(obj, name, racing)


def after_reservation(monkeypatch, env, fn):
    real, hook = env.board.reserve_dispatch_launch, once(fn)

    def racing(*a, **k):
        res = real(*a, **k)
        if res.get("ok"):
            hook()
        return res
    monkeypatch.setattr(env.board, "reserve_dispatch_launch", racing)


def held(env, post, charged_before) -> None:
    """For each window: the original stays queued, its trigger pending; no successor, no assignment; nothing charged
    net."""
    assert request_state(env, post) == "queued" and [i["post_id"] for i in pending(env)] == [post["id"]]
    assert routed(env) == [] and assigned(env) == []
    assert left(env) == charged_before, "nothing charged net"


def one_launch(env, agent="grok", where="laptop") -> dict:
    [r] = [r for r in runs(env) if r["status"] not in ("unpublished",)]
    assert r["agent"] == agent and r["node"] == where and r.get("supervised") is True, r
    assert [a["node"] for a in assigned(env)] == [where] and pending(env) == []
    return r


# ---------------------------------------------------------------- window 1: the generic-node fallback


def test_c3_2c_d_w1_the_only_capable_node_lost_at_the_reservation_never_falls_back_to_a_generic_one(nenv, monkeypatch):
    """Headless work; the laptop alone can attach the browser, the desk is a ready generic node. The laptop loses
    readiness just before the reservation: the pass's decision (the laptop) no longer holds, so the item defers; it is
    never taken to the desk (which cannot attach the browser) and never fails. Ready again: launched on the laptop."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT, "desk": GRANT}
    capable = lambda cap: hi(nenv, "laptop", cap=cap, headless_browser=["grok"])   # noqa: E731
    capable(ready())
    hi(nenv, "desk", cap=ready())          # (the most recently seen: ordinary routing's own pick)
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = bound(nenv)
    charged = left(nenv)
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: capable(ready(ready=False,
                                                                                     reason="journal_not_whole")))
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [], "no record: refused inside the reservation, before anything"
    nenv.d.tick()
    held(nenv, post, charged)
    capable(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["headless_browser"] and nodes.run(nenv.board, r["run_id"])["headless_browser"], "with its browser"


def test_c3_2c_d_the_reservation_launches_on_the_decisions_node_never_a_newer_answer(nenv, monkeypatch):
    """Later steps take the decision's route: a second ready node that becomes the most recently seen between the
    decision and the reservation is not chosen in its place (no replacement route in the same pass)."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT, "desk": GRANT}
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    human_post(nenv, ["grok"])
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: hi(nenv, "desk", cap=ready()))
    nenv.d.tick()
    one_launch(nenv, where="laptop")


def test_c3_2c_d_a_node_full_by_the_reservation_defers_the_item(nenv, monkeypatch):
    """Projected capacity: the decision counted room for one more on the laptop; it is full by the reservation (an
    ordinary run assigned meanwhile). Deferred, nothing charged, no record; launched once the room is back."""
    nenv.d.config.nodes = {"laptop": GRANT}
    nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1, run_attempts=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"])
    charged = left(nenv)
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: nodes.assign(
        nenv.board, "laptop", {"run_id": "busy", "agent": "grok", "thread_id": nenv.tid, "project": PROJECT,
                               "prompt": "x"}))
    nenv.d.tick()
    assert runs(nenv) == [] and request_state(nenv, post) == "queued" and left(nenv) == charged
    assert [i["post_id"] for i in pending(nenv)] == [post["id"]] and "ready_wait" not in pending(nenv)[0]
    nodes.report(nenv.board, nenv.p["laptop"], "busy", "ended", exit_code=0)
    nenv.clock.advance(1)
    nenv.d.tick()
    [r] = runs(nenv)
    assert r["node"] == "laptop" and r.get("supervised") is True


def test_c3_2c_d_a_route_gone_by_the_reservation_defers_and_is_no_readiness_wait(nenv, monkeypatch):
    """The laptop, still ready, stops offering the signed-in access the decision chose it for, just before the
    reservation: the item defers (nothing charged, no record, no assignment), and it is NOT said to wait for a ready
    node (the laptop is ready; its route is what changed). Restored: launched there once."""
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: hi(nenv, "laptop", cap=ready()))
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [] and "ready_wait" not in pending(nenv)[0]
    assert dispatch.waiting_runs(nenv.board, nenv.p["human"]) == []
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)


# ---------------------------------------------------------------- window 2: a browser blocker after the reservation


@pytest.mark.parametrize("change", ["signed-in-access-dropped", "headless-browser-dropped", "readiness-lost"])
def test_c3_2c_d_w2_eligibility_changing_after_the_reservation_defers_never_fails(nenv, monkeypatch, change):
    """After the reservation the laptop's hello drops what the route needs (its signed-in access, its headless
    browser) or its readiness. `_launch`'s blockers take their routing from the decision (they do not fail the run on
    a later read); the publication transaction checks the route again: nothing published, the launch refunded, the
    claim released, the trigger kept, the request queued. Restored: launched once on the laptop."""
    signed = change != "headless-browser-dropped"
    nenv.d.config.nodes = {"laptop": GRANT | ({"access": [access.browser(ORIGIN)]} if signed else {})}
    route = {"access": {"grok": SIGNED_IN}} if signed else {"headless_browser": ["grok"]}
    hi(nenv, "laptop", cap=ready(), **route)
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok") if signed else bound(nenv)
    charged = left(nenv)
    after_reservation(monkeypatch, nenv, {
        "signed-in-access-dropped": lambda: hi(nenv, "laptop", cap=ready()),
        "headless-browser-dropped": lambda: hi(nenv, "laptop", cap=ready()),
        "readiness-lost": lambda: hi(nenv, "laptop", cap=None, **route)}[change])
    nenv.d.tick()
    held(nenv, post, charged)
    [d] = runs(nenv)
    assert d["status"] == "unpublished" and not d.get("error"), d
    assert ("what its route needs no longer held" in d["note"]) is (change != "readiness-lost"), d["note"]
    assert nenv.board.conn.execute("SELECT COUNT(*) FROM board_state WHERE key LIKE ?",
                                   (dispatch.CLAIM_PREFIX + "%",)).fetchone()[0] == 0, "the claim released"
    hi(nenv, "laptop", cap=ready(), **route)
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)


# ---------------------------------------------------------------- window 3: a stale preflight error


@pytest.mark.parametrize("regained", ["before-the-reservation", "after-the-pass"])
def test_c3_2c_d_w3_readiness_lost_and_regained_around_the_preflight_never_fails_the_run(nenv, monkeypatch, regained):
    """The laptop's readiness is lost while the preflight runs. The preflight takes where the run goes from the pass's
    decision, so no error is made from that read: never `preflight_failed`, never blocked. Regained before the
    reservation: launched in this pass, once. Regained only after the pass: the reservation finds the decision no
    longer holds and the item defers (queued, nothing charged, no assignment); launched once on the next pass."""
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"])
    charged = left(nenv)
    real = nenv.d._preflight

    def racing(*a, **k):
        hi(nenv, "laptop", cap=None)
        out = real(*a, **k)
        if regained == "before-the-reservation":
            hi(nenv, "laptop", cap=ready())
        return out
    monkeypatch.setattr(nenv.d, "_preflight", racing)
    nenv.d.tick()
    assert not [r for r in runs(nenv) if r["status"] == "preflight_failed"]
    if regained == "before-the-reservation":
        one_launch(nenv)
        return
    held(nenv, post, charged)
    monkeypatch.setattr(nenv.d, "_preflight", real)
    hi(nenv, "laptop", cap=ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)


# ---------------------------------------------------------------- window 4: the access handoff after its guard


def handoff_world(nenv):
    """grok's runner is on the laptop, codex's on the desk; the desk's codex holds the tenant's sign-in."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]},
                           "desk": {"projects": [PROJECT], "agents": ["codex"], "access": [access.browser(ORIGIN)]}}
    nenv.d.supervised_runs = True
    allow(nenv, agents=["codex", "grok"])
    grok = lambda cap, held=True: hi(nenv, "laptop", cap=cap, **({"access": {"grok": SIGNED_IN}} if held else {}))  # noqa
    codex = lambda cap: hi(nenv, "desk", ["codex"], cap=cap, access={"codex": SIGNED_IN})   # noqa: E731
    return grok, codex


@pytest.mark.parametrize("restored", ["ready", "unready"])
def test_c3_2c_d_w4_the_originals_route_restored_just_before_the_handoff_commits_nothing(nenv, monkeypatch, restored):
    """grok holds no sign-in at the decision (a HANDOFF to codex); just before the handoff's transaction the laptop
    says it holds it again (ready, or not ready: a WAIT, never a handoff). Inside its own transaction the handoff finds
    the original no longer qualifies: no successor, the original not blocked, its trigger kept, this item's pass ended.
    Then grok's run on the laptop, once."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    before(monkeypatch, access, "route_successor", lambda: grok(ready() if restored == "ready" else None))
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [], "no record: deferred before the preflight"
    if restored == "unready":
        nenv.d.tick()
        held(nenv, post, charged)
        assert dispatch.waiting_runs(nenv.board, nenv.p["human"])[0]["nodes"] == {"laptop": nodes.NOT_ADVERTISED}
        grok(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)
    assert routed(nenv) == []


def test_c3_2c_d_w4_the_successor_invalidated_just_before_the_handoff_commits_nothing(nenv, monkeypatch):
    """The decision hands grok's request to codex on the desk; just before the handoff's transaction the desk stops
    being ready. Inside the transaction the successor's route no longer holds: nothing written, the original queued and
    pending. The desk ready again: the handoff commits once and codex's run is launched there, once."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    before(monkeypatch, access, "route_successor", lambda: codex(None))
    nenv.d.tick()
    held(nenv, post, charged)
    codex(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked"
    for _ in range(2):
        nenv.clock.advance(1)
        nenv.d.tick()
    [r] = [r for r in runs(nenv) if r["status"] != "routed"]
    assert r["agent"] == "codex" and r["node"] == "desk" and r.get("supervised") is True
    assert [a["node"] for a in assigned(nenv)] == ["desk"]


def test_c3_2c_d_w4_the_original_request_changed_just_before_the_handoff_commits_nothing(nenv, monkeypatch):
    """The original request changes between the decision and the handoff's transaction (the human blocks it: a new
    version). The handoff, deciding on the request as the decision read it, writes nothing: no successor; the block is
    the human's (its reason kept), and the trigger is then dropped as for any request no longer due."""
    from agent_comms import requests
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")

    def human_blocks():
        [row] = nenv.board.get_post(nenv.p["human"], post["id"])["requests"]
        requests.progress(nenv.board, nenv.p["human"], nenv.sid["human"], post["id"], "grok", "blocked",
                          reason="held by the human", expected_version=row["version"])
    before(monkeypatch, access, "route_successor", human_blocks)
    nenv.d.tick()
    assert routed(nenv) == [] and assigned(nenv) == [] and runs(nenv) == []
    [row] = nenv.board.get_post(nenv.p["human"], post["id"])["requests"]
    assert row["state"] == "blocked" and row["reason"] == "held by the human"
    nenv.d.tick()
    assert routed(nenv) == [] and pending(nenv) == []


def test_c3_2c_d_the_preflight_retry_with_the_key_on_never_hands_off_a_request_whose_node_waits(nenv):
    """A request the dispatcher blocked at preflight (grok held no sign-in anywhere, nor did anyone else). Then the
    laptop says grok holds it but is not ready, and codex on the desk holds it, ready. The preflight retry decides
    with the key on: it waits for the laptop (stays blocked, no handoff); the laptop ready, it is queued again and
    launched there once."""
    grok, codex = handoff_world(nenv)
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert request_state(nenv, post) == "blocked"
    grok(None)
    codex(ready())
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    grok(None)
    codex(ready())
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "blocked"
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    grok(ready())
    codex(ready())
    nenv.d.tick()
    nenv.d.tick()
    assert routed(nenv) == []
    [r] = [r for r in runs(nenv) if r["status"] != "preflight_failed"]
    assert r["agent"] == "grok" and r["node"] == "laptop" and r.get("supervised") is True


# ---------------------------------------------------------------- the waiting reason on the first refused pass


def test_c3_2c_d_the_waiting_reason_shows_on_the_first_refused_pass(nenv, monkeypatch, capsys):
    """(Carried item c) The reservation refuses because the decision's node is no longer ready: `waiting_runs` and
    `board dispatch list` say so after THAT pass, not one pass late."""
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"])
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: hi(nenv, "laptop", cap=None))
    nenv.d.tick()
    [w] = dispatch.waiting_runs(nenv.board, nenv.p["human"])
    assert w["post_id"] == post["id"] and w["nodes"] == {"laptop": nodes.NOT_ADVERTISED}
    from agent_comms import cli
    from test_c3_2c_c_release import _cli
    _cli(nenv, monkeypatch, nenv.tokens["human"])
    cli.main(["dispatch", "list"])
    assert f"node laptop {nodes.NOT_ADVERTISED}" in capsys.readouterr().out


# ---------------------------------------------------------------- key-off parity


def test_c3_2c_d_key_off_every_touched_path_is_called_and_writes_as_on_main(nenv, monkeypatch):
    """With the dispatcher's key off: no decision is made; every routing step is called exactly as on c648b33 (no
    `decision` keyword reaches any of them), the handoff without a revalidation, the publication without a check; a
    node run and a signed-in request handed to codex go as before (an ordinary, unmarked run; one successor)."""
    called: dict[str, int] = {}
    for name in ("_preflight", "_browser_blocker", "_headless_blocker", "_route_by_access", "_launch_check",
                 "_destination", "_launch"):
        real = getattr(nenv.d, name)

        def strict(*a, _r=real, _n=name, **k):
            assert "decision" not in k, _n
            called[_n] = called.get(_n, 0) + 1
            return _r(*a, **k)
        monkeypatch.setattr(nenv.d, name, strict)
    monkeypatch.setattr(nenv.d, "_decide", lambda *a, **k: pytest.fail("a decision with the key off"))
    real_assign, real_route = nodes.assign, access.route_successor

    def assign(*a, **k):
        assert "check" not in k
        return real_assign(*a, **k)

    def route(*a, **k):
        assert "revalidate" not in k
        return real_route(*a, **k)
    monkeypatch.setattr(nodes, "assign", assign)
    monkeypatch.setattr(access, "route_successor", route)
    grok, codex = handoff_world(nenv)
    nenv.d.supervised_runs = False
    grok(ready(), held=False)       # (a node that states readiness: ignored with the key off)
    codex(None)
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked", (runs(nenv), pending(nenv))
    assert [r["routed_to"] for r in runs(nenv) if r["status"] == "routed"] == ["codex"]
    # (the successor's run, on the desk, as main's: an ordinary, unmarked node run)
    nenv.d.tick()
    [r] = [r for r in runs(nenv) if r["status"] != "routed"]
    assert r["agent"] == "codex" and r["node"] == "desk" and "supervised" not in r
    assert nodes.run(nenv.board, r["run_id"]).get("supervised") is None
    assert {"_preflight", "_browser_blocker", "_headless_blocker", "_route_by_access", "_launch_check",
            "_destination", "_launch"} <= set(called), called
