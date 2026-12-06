"""Account pools: the opt-in balancing policy (account_pools._balance, DESIGN_NOTES "Account pools: the balancing
policy") and `board pool show`. The owner's rule: the work account until it has 25% of its weekly usage left, then
whichever has the most left; one within 24 hours of its weekly reset first, always; a reserve left on the personal
account while work has weekly usage. Opt-in: without a policy everything is main's (pinned here too). Temp
directories and fakes only."""

import json

import pytest

from agent_comms import account_pools, cli, db, hosted_spawn as hs, nodes
from agent_comms.core import Conflict, NotFound
from agent_comms.dispatch import DispatchConfig

from conftest import PROJECT
from test_account_pools import HUB, POOL, WORK, a_parent, kept, penv, seen, spawn_cfg, stored  # noqa: F401
from test_hosted_sessions import P2, P3, start
from test_hosted_spawn import bound, grant
from test_hosted_tree import child

H = 3600
CODE = "claude"         # the second member (the agent `claude`, runner claude-code): the "personal" account here


def policy(env, pool=POOL, **kw) -> None:
    spawn_cfg(env, pool_headroom={"balance": {pool: kw}})


def wk(env, agent, used, resets_in=None, age=0.0, **kw) -> None:
    """A weekly ALL-MODELS reading (Claude's `seven_day` window) of `agent`'s account."""
    seen(env, agent, percent=used, window="seven_day", resets_in=resets_in, age=age, **kw)


def decide(env, project=PROJECT) -> account_pools.Choice:
    """What a root start would choose now, without making the session (so the one-root rule never interferes)."""
    from agent_comms import hosted
    allowed = env.board.s.dispatch["nodes"]
    return account_pools.choose(env.board, env.board.conn, POOL, project,
                                lambda a, rt: hosted._root_problem(env.board, project, a, rt, allowed),
                                account_pools._spawn(env.board))


def pick(env, project=PROJECT) -> dict:
    s = start(env, agent=POOL, project=project)
    return {"agent": s["agent"], "why": s["pool"]["why"], "summary": stored(env, s["session_id"])["pool"]["summary"]}


# ------------------------------------------------------------ settings


def cfg_of(spawn: dict) -> DispatchConfig:
    return DispatchConfig.from_dict({"sessions": {"spawn": spawn}})


def test_the_policy_is_a_validated_table_inside_pool_headroom_with_defaults():
    c = cfg_of({"pools": {POOL: [WORK, CODE]},
                "pool_headroom": {"balance": {POOL: {"reserve": {CODE: 10}}}}}).sessions.spawn
    assert account_pools.balance_of(c, POOL) == {"primary_until_left_percent": 25, "reset_window_hours": 24,
                                                 "reserve": {CODE: 10.0}}
    assert account_pools.balance_of(c, "other") is None
    off = cfg_of({"pools": {POOL: [WORK, CODE]}, "pool_headroom": {"balance": {}}}).sessions.spawn
    assert off.pool_headroom == account_pools.HEADROOM_DEFAULTS, "an empty table is no policy: main's settings"
    assert account_pools.balance_of(off, POOL) is None
    for bad, why in (
            ({"balance": []}, "must be a table"),
            ({"balance": {POOL: 1}}, "a pool's name = a table"),
            ({"balance": {POOL: {"primary_until_left_percent": 101}}}, "from 0 to 100"),
            ({"balance": {POOL: {"reset_window_hours": -1}}}, "from 0 to 168"),
            ({"balance": {POOL: {"reset_window_hours": True}}}, "from 0 to 168"),
            ({"balance": {POOL: {"reserve": {CODE: 100}}}}, "above 0 and below 100"),
            ({"balance": {POOL: {"reserve": {CODE: 0}}}}, "above 0 and below 100"),
            ({"balance": {POOL: {"reserve": [CODE]}}}, "above 0 and below 100"),
            ({"balance": {POOL: {"sometimes": 1}}}, "unknown setting")):
        with pytest.raises(ValueError, match=why):
            cfg_of({"pool_headroom": bad})


def test_the_readmes_policy_example_loads_as_it_says():
    import textwrap
    import tomllib
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    section = text.split("## Balancing accounts by weekly usage (opt-in)", 1)[1].split("\n## ", 1)[0]
    block = textwrap.dedent("\n".join(x for x in section.splitlines() if x.startswith("    ") or not x.strip())
                            .strip("\n") + "\n")
    spawn = tomllib.loads(textwrap.dedent(block))["dispatch"]["sessions"]["spawn"]
    c = cfg_of(spawn).sessions.spawn
    assert c.pools == {"claude": ["claude-work", "claude-code"]}
    assert account_pools.balance_of(c, "claude") == {"primary_until_left_percent": 25, "reset_window_hours": 24,
                                                     "reserve": {"claude-code": 10.0}}


# ------------------------------------------------------------ the primary, then the most left


def test_the_primary_keeps_the_work_while_it_has_more_than_25_percent_left(penv):
    policy(penv)
    wk(penv, CODE, 50)
    wk(penv, WORK, 74)
    got = pick(penv)
    assert got["agent"] == WORK and got["summary"] == "balance: the primary"
    assert got["why"] == (f"{WORK} from pool {POOL}: the primary: {WORK} has 26% of its weekly usage left, more than "
                          "25% left")
    wk(penv, WORK, 75)      # exactly 25% left: not MORE than 25%
    got = pick(penv, P2)
    assert got["agent"] == CODE and got["summary"] == "balance: most weekly usage left"
    assert got["why"] == f"{CODE} from pool {POOL}: most weekly usage left: {CODE} has 50% of its weekly usage left"


def test_the_threshold_is_a_setting(penv):
    policy(penv, primary_until_left_percent=40)
    wk(penv, CODE, 50)
    wk(penv, WORK, 61)
    assert pick(penv)["agent"] == CODE


def test_the_most_left_wins_and_ties_go_by_the_projects_order(penv):
    policy(penv)
    wk(penv, WORK, 80)
    wk(penv, CODE, 79.9)
    assert pick(penv)["agent"] == CODE
    wk(penv, CODE, 80)
    assert pick(penv, P2)["agent"] == WORK, "a tie: the pool's order"
    spawn_cfg(penv, pool_rules={P3: {"prefer": [CODE]}})
    assert pick(penv, P3)["agent"] == CODE, "a tie: the project's order (prefer is a tie-breaker)"


def test_prefer_no_longer_outranks_the_primary(penv):
    policy(penv)
    spawn_cfg(penv, pool_rules={PROJECT: {"prefer": [CODE]}})
    wk(penv, WORK, 10)
    wk(penv, CODE, 10)
    got = pick(penv)
    assert got["agent"] == WORK and "the primary" in got["why"]


def test_unknown_weekly_usage(penv):
    policy(penv)
    got = pick(penv)
    assert got["agent"] == WORK and "weekly usage not known, which counts as room" in got["why"]
    wk(penv, CODE, 5)
    assert pick(penv, P2)["agent"] == WORK, "an unknown primary is the primary: unknown counts as room"
    wk(penv, WORK, 80)
    seen(penv, CODE, percent=None, window="seven_day")      # the provider's explicit clear: unknown
    got = pick(penv, P3)
    assert got["agent"] == WORK, "a missing percentage cannot win a measured comparison"


def test_all_unknown_without_the_primary_takes_the_eligible_order(penv):
    policy(penv)
    spawn_cfg(penv, pool_rules={PROJECT: {"never": [WORK]}})
    got = pick(penv)
    assert got["agent"] == CODE and (f"no member that passed the screen has a weekly figure to compare, so {CODE}, the "
                                     "first in order, was taken") in got["why"]


# ------------------------------------------------------------ the reset override


def test_a_weekly_reset_within_24_hours_wins_even_against_a_full_primary(penv):
    policy(penv)
    wk(penv, WORK, 5, resets_in=6 * 86400)
    wk(penv, CODE, 70, resets_in=24 * H)        # exactly 24 hours: inside
    got = pick(penv)
    assert got["agent"] == CODE and got["summary"] == "balance: the reset override"
    assert got["why"].startswith(f"{CODE} from pool {POOL}: the reset override: {CODE}'s weekly usage resets at ")
    assert got["why"].endswith("the earliest within 24 hours")
    wk(penv, CODE, 70, resets_in=24 * H + 1)
    assert pick(penv, P2)["agent"] == WORK, "one second past 24 hours: the primary"


def test_the_window_is_a_setting(penv):
    policy(penv, reset_window_hours=2)
    wk(penv, WORK, 5)
    wk(penv, CODE, 70, resets_in=3 * H)
    assert pick(penv)["agent"] == WORK


def test_a_near_empty_sooner_reset_still_wins(penv):
    policy(penv)
    wk(penv, WORK, 10, resets_in=5 * 86400)
    wk(penv, CODE, 89, resets_in=2 * H)
    assert pick(penv)["agent"] == CODE


def test_both_inside_the_window_the_earlier_reset_wins_and_equal_resets_go_by_order(penv):
    policy(penv)
    wk(penv, WORK, 50, resets_in=10 * H)
    wk(penv, CODE, 10, resets_in=5 * H)
    assert pick(penv)["agent"] == CODE
    wk(penv, WORK, 50, resets_in=4 * H)
    assert pick(penv, P2)["agent"] == WORK
    wk(penv, CODE, 10, resets_in=4 * H)
    assert pick(penv, P3)["agent"] == WORK, "equal resets: the project's order"


def test_a_passed_reset_is_no_override_and_its_reading_is_unknown(penv):
    policy(penv)
    wk(penv, WORK, 80)
    wk(penv, CODE, 30, resets_in=60)
    penv.clock.advance(61)
    penv.node.hello()
    got = pick(penv)
    assert got["agent"] == WORK and "most weekly usage left" in got["why"], got
    assert kept(penv, "claude-code", "seven_day")["percent"] == 30, "kept as a marker (its time), never counted"
    assert code_weekly(penv) == {"used": None, "kind": "unknown", "reset": None,
                                 "seen": penv.board.now() - 61, "out": False}


def code_weekly(env) -> dict:
    """What the policy reads of the second member's weekly window now (`weekly`, on the hub's record)."""
    got = account_pools._observations(env.board.conn, "laptop", CODE, "claude-code")
    return account_pools.weekly(got, env.board.now(), account_pools._spawn(env.board).pool_headroom)


def test_a_missing_reset_cannot_win_the_override(penv):
    policy(penv)
    wk(penv, WORK, 50)
    wk(penv, CODE, 10)
    assert pick(penv)["agent"] == WORK


def test_the_weekly_figure_is_the_all_models_window_never_a_per_model_one(penv):
    policy(penv)
    wk(penv, WORK, 50)
    seen(penv, CODE, percent=10, window="seven_day_opus", resets_in=2 * H)
    got = pick(penv)
    assert got["agent"] == WORK and "the primary" in got["why"]
    wk(penv, WORK, 80)
    assert pick(penv, P2)["agent"] == WORK, "a per-model reading is no weekly remainder either"


# ------------------------------------------------------------ the screen: five-hour and exhaustion


def test_a_fresh_window_at_90_percent_is_skipped_as_before(penv):
    policy(penv)
    wk(penv, CODE, 50)
    seen(penv, WORK, percent=90, window="five_hour")
    got = pick(penv)
    assert got["agent"] == CODE and f"skipped: {WORK} was at 90% of its five_hour window" in got["why"]
    seen(penv, WORK, percent=89.9, window="five_hour")
    assert pick(penv, P2)["agent"] == WORK


def test_a_skipped_member_cannot_win_the_override(penv):
    policy(penv)
    wk(penv, WORK, 50)
    wk(penv, CODE, 50, resets_in=2 * H)
    seen(penv, CODE, exhausted=True, resets_in=H, window="five_hour")
    assert pick(penv)["agent"] == WORK


# ------------------------------------------------------------ the reserve, on every branch


def test_the_reserve_holds_a_member_out_of_the_override(penv):
    policy(penv, reserve={CODE: 20})
    wk(penv, WORK, 50)
    wk(penv, CODE, 80, resets_in=2 * H)        # at 100 - 20: held while work has weekly usage
    got = pick(penv)
    assert got["agent"] == WORK and f"{CODE} is held back by its 20% reserve (its weekly usage is at 80%)" in got["why"]
    wk(penv, CODE, 79.9, resets_in=2 * H)
    assert pick(penv, P2)["agent"] == CODE


def test_the_reserve_holds_the_primary_out_of_its_own_step(penv):
    policy(penv, reserve={WORK: 30})
    wk(penv, WORK, 70)
    wk(penv, CODE, 89.5)
    got = pick(penv)
    assert got["agent"] == CODE and f"{WORK} is held back by its 30% reserve" in got["why"]


def test_the_reserve_holds_a_member_out_of_the_most_left(penv):
    policy(penv, reserve={CODE: 20})
    wk(penv, WORK, 85)
    wk(penv, CODE, 81)
    got = pick(penv)
    assert got["agent"] == WORK and "most weekly usage left" in got["why"]


def test_ruling_4_a_primary_skipped_only_for_five_hours_goes_before_a_reserve_is_broken(penv):
    # skip_at_percent 95, so a weekly figure past the reserve's line (90) is not also skipped by the screen
    spawn_cfg(penv, pool_headroom={"skip_at_percent": 95, "balance": {POOL: {"reserve": {CODE: 10}}}})
    seen(penv, WORK, percent=96, window="five_hour", resets_in=H)
    wk(penv, WORK, 40)
    wk(penv, CODE, 89.9)
    assert pick(penv)["agent"] == CODE, "under its line: not held, a candidate"
    wk(penv, CODE, 90)
    got = pick(penv, P2)
    assert got["agent"] == WORK, "at its line: held, and the primary keeps it"
    wk(penv, CODE, 92)
    got = pick(penv, P3)
    assert got["agent"] == WORK and got["summary"] == "balance: none passed, the first keeping every reserve taken"
    assert f"{CODE} is held back by its 10% reserve (its weekly usage is at 92%)" in got["why"]
    assert "the first that keeps every reserve was taken anyway: headroom never refuses work" in got["why"]
    spawn_cfg(penv, pool_rules={PROJECT: {"prefer": [CODE]}})
    assert decide(penv).agent == WORK, "the reserved member first in the project's order is still not pushed past it"


def test_ruling_4_with_no_member_that_keeps_it_the_reserve_is_broken_and_says_why(penv):
    spawn_cfg(penv, pool_headroom={"skip_at_percent": 95, "balance": {POOL: {"reserve": {CODE: 10}}}},
              pool_rules={PROJECT: {"never": [WORK]}})
    wk(penv, CODE, 92)
    got = pick(penv)
    assert got["agent"] == CODE and got["summary"].endswith(", a reserve not kept")
    assert (f"{CODE}'s 10% reserve is not kept (its weekly usage is at 92%): no other member can be started here"
            in got["why"])
    # the primary cannot be started here (the opt-in list)
    penv.board.s.dispatch = {**penv.board.s.dispatch, "agent_projects": {WORK: [P3], CODE: [P2]}}
    spawn_cfg(penv, pool_rules={})
    got = pick(penv, P2)
    assert got["agent"] == CODE and "no other member can be started here" in got["why"]
    # the primary is out of weekly usage: the reserve does not hold, and the reason says so
    penv.board.s.dispatch = {**penv.board.s.dispatch, "agent_projects": {}}
    wk(penv, WORK, 100)
    got = pick(penv, P3)
    assert got["agent"] == CODE and "every other member that can be started is out of weekly usage" in got["why"]
    assert "held back" not in got["why"] and got["summary"] == "balance: most weekly usage left, a reserve not kept", \
        "not held at all (a candidate, ranked), never the fallback's leftover"


def test_ruling_4_an_unknown_or_estimated_reserve_is_unverified_and_loses_to_a_measured_member(penv):
    policy(penv, reserve={CODE: 10})
    wk(penv, WORK, 80)
    got = pick(penv)
    assert got["agent"] == WORK and f"{CODE}'s 10% reserve is unverified (its weekly usage is not known)" in got["why"]
    wk(penv, CODE, 5, resets_in=3 * 86400, age=2 * H)        # a stale low reading: an estimate, never headroom
    got = pick(penv, P2)
    assert got["agent"] == WORK and f"{CODE}'s 10% reserve is unverified (its weekly usage is an estimate)" in got["why"]
    wk(penv, CODE, 5)
    assert pick(penv, P3)["agent"] == CODE, "a fresh reading under its line: verified room"


def test_two_estimates_never_let_an_unverified_reserve_win_the_most_left(penv):
    """Sol 961ba4c 3: work's stale 80% against personal's stale 5%, no reset near: personal's figure is unverified and
    is not compared, so work, the only measured one, has the most left."""
    policy(penv, reserve={CODE: 10})
    wk(penv, WORK, 80, resets_in=5 * 86400, age=2 * H)
    wk(penv, CODE, 5, resets_in=5 * 86400, age=2 * H)
    got = pick(penv)
    assert got["agent"] == WORK and got["summary"] == "balance: most weekly usage left", got
    assert f"{CODE}'s 10% reserve is unverified (its weekly usage is an estimate)" in got["why"]
    policy(penv)        # no reserve: the two estimates are compared, and personal has the most left
    wk(penv, CODE, 5, resets_in=5 * 86400, age=2 * H)
    assert pick(penv, P2)["agent"] == CODE


def test_the_fallback_never_counts_an_unverified_reserve_as_kept(penv):
    """Sol 961ba4c 2: both skipped on their five-hour windows, personal's weekly figure unknown, the project preferring
    personal: work, which has weekly room, is taken. Personal alone: taken (headroom never refuses work), said
    unverified."""
    spawn_cfg(penv, pool_headroom={"balance": {POOL: {"reserve": {CODE: 10}}}},
              pool_rules={PROJECT: {"prefer": [CODE]}, P2: {"never": [WORK]}})
    wk(penv, WORK, 40)
    seen(penv, WORK, percent=95, window="five_hour", resets_in=H)
    seen(penv, CODE, percent=95, window="five_hour", resets_in=H)
    got = decide(penv)
    assert got.agent == WORK and got.summary.endswith("balance: none passed, the first keeping every reserve taken")
    got = decide(penv, P2)
    assert got.agent == CODE and f"{CODE}'s 10% reserve is unverified (its weekly usage is not known)" in got.why
    spawn_cfg(penv, pool_rules={PROJECT: {"prefer": [CODE]}})      # work out of weekly usage: no reserve applies
    wk(penv, WORK, 100)
    got = decide(penv)
    assert got.agent == CODE and got.summary.endswith("the first keeping every reserve taken"), \
        "no other member has weekly usage: its reserve is not in play, so not unverified"
    spawn_cfg(penv, pool_headroom={"balance": {POOL: {"reserve": {CODE: 10, WORK: 70}}}})
    wk(penv, WORK, 40)      # work held by its own reserve (40 >= 30), personal unverified: personal, said so
    got = decide(penv)
    assert got.agent == CODE and got.summary.endswith("balance: none passed, the first with an unverified reserve taken")


def test_an_idle_unverified_member_is_taken_over_one_skipped_for_five_hours_and_the_reason_is_true(penv, monkeypatch):
    """Review of 87c898d B1(a)(b): work skipped ONLY for its five-hour window (weekly 40% known), personal's weekly
    figure unknown or only an estimate: the owner's ruling takes personal, and the reason says what happened."""
    policy(penv, reserve={CODE: 10})
    seen(penv, WORK, percent=95, window="five_hour", resets_in=H)
    wk(penv, WORK, 40)
    for case in ("unknown", "estimate"):
        if case == "estimate":
            wk(penv, CODE, 20, resets_in=3 * 86400, age=2 * H)
        got = decide(penv)
        assert got.agent == CODE and got.summary == "balance: an unverified reserve taken", (case, got)
        assert f"skipped: {WORK} was at 95% of its five_hour window" in got.why
        assert (f"{CODE} was taken with its reserve unverified: no member with a verified weekly figure passed the "
                f"screen; {CODE}'s 10% reserve is unverified (its weekly usage is {'not known' if case == 'unknown' else 'an estimate'})") in got.why
        assert "weekly usage is known" not in got.why
    monkeypatch.setattr(account_pools, "UNVERIFIED_FIRST", False)       # the one-line flip the owner may choose
    got = decide(penv)
    assert got.agent == WORK and got.summary == "balance: none passed, the first keeping every reserve taken", got
    wk(penv, WORK, 95)      # skipped for its WEEKLY window too: the flip has nothing shorter to prefer
    assert decide(penv).agent == CODE


def test_an_unverified_reserve_ranks_below_a_plain_unknown_member(penv):
    """Review of 87c898d B1(c): three members; the first skipped for five hours; the second has a reserve it cannot
    verify, the third nothing at stake. The third is taken, though the project's order puts the second first."""
    from agent_comms.config import create_agent
    create_agent(penv.settings.agents_path, "claude-three", "claude-code")
    penv.board.sync_agents(force=True)
    nodes_ = json.loads(json.dumps(penv.board.s.dispatch["nodes"]))
    nodes_["laptop"]["agents"].append("claude-three")
    penv.board.s.dispatch = {**penv.board.s.dispatch, "nodes": nodes_}
    spawn_cfg(penv, pools={POOL: [WORK, CODE, "claude-three"]},
              pool_headroom={"balance": {POOL: {"reserve": {CODE: 10}}}})
    seen(penv, WORK, percent=95, window="five_hour", resets_in=H)
    wk(penv, WORK, 40)
    got = decide(penv)
    assert got.agent == "claude-three" and got.summary == "balance: no figure to compare, the first in order", got
    assert ("no member that passed the screen has a weekly figure to compare, so claude-three, the first in order "
            "without a reserve at stake, was taken") in got.why


def test_the_fallback_takes_a_member_out_of_weekly_usage_last(penv):
    """Review of 87c898d S2: nothing passes; work is out of weekly usage (100%), personal at 91% (over the screen,
    its reserve not applying since work is out): personal, which can still run, not work, which will refuse."""
    policy(penv, reserve={CODE: 10})
    wk(penv, WORK, 100)
    wk(penv, CODE, 91)
    got = decide(penv)
    assert got.agent == CODE and got.summary == "balance: none passed, the first taken, a reserve not kept", got
    assert f"was taken anyway: headroom never refuses work; out of weekly usage, so taken last: {WORK}" in got.why
    assert (f"{CODE}'s 10% reserve is not kept (its weekly usage is at 91%): every other member that can be started "
            "is out of weekly usage") in got.why
    wk(penv, CODE, 100)
    got = decide(penv)
    assert got.agent == WORK and "every member that can be started is out of weekly usage" in got.why


def test_two_held_members_take_the_first_and_say_the_reserve_was_not_kept(penv):
    policy(penv, reserve={WORK: 20, CODE: 20})
    wk(penv, WORK, 85)
    wk(penv, CODE, 85)
    got = pick(penv)
    assert got["agent"] == WORK and got["summary"] == "balance: none passed, the first taken, a reserve not kept"
    assert "every other member was skipped or is held by its own reserve" in got["why"]


# ------------------------------------------------------------ usage data: estimates


def test_a_weekly_reading_is_kept_as_an_estimate_until_its_reset_and_fresh_outranks_it(penv):
    policy(penv)
    wk(penv, WORK, 80, resets_in=3 * 86400)
    wk(penv, CODE, 10, resets_in=3 * 86400, age=2 * H)
    assert kept(penv, "claude-code", "seven_day")["observed_at"] == penv.board.now() - 2 * H, "its own time"
    got = pick(penv)
    assert got["agent"] == WORK, "a fresh reading outranks a stale estimate"
    penv.clock.advance(2 * H)
    penv.node.hello()
    got = pick(penv, P2)
    assert got["agent"] == CODE and "(an estimate: last seen " in got["why"], "both estimates: the most left"
    penv.clock.advance(3 * 86400 + 1)
    penv.node.hello()
    assert code_weekly(penv)["kind"] == "unknown" and code_weekly(penv)["used"] is None, "after its reset: unknown"
    assert kept(penv, "claude-code", "seven_day")["percent"] == 10, "... its time kept as a marker"
    penv.clock.advance(account_pools.RESET_HORIZON)
    penv.node.hello()
    assert kept(penv, "claude-code", "seven_day") == {}, "gone once no older reading could still count"


def test_without_a_credible_reset_a_stale_weekly_reading_is_unknown(penv):
    policy(penv)
    wk(penv, CODE, 10, age=2 * H)
    assert code_weekly(penv)["kind"] == "unknown" and code_weekly(penv)["used"] is None
    wk(penv, CODE, 10, age=H + 1, resets_in=30 * 86400)     # past the longest window: not believed
    assert code_weekly(penv) | {"seen": None} == {"used": None, "kind": "unknown", "reset": None, "seen": None,
                                                  "out": False}


def test_a_newer_reading_whose_reset_has_passed_still_turns_away_an_older_one(penv):
    """Sol 97809cf 1: a NEWER weekly reading reports a reset already past (the window has reset: unknown). A delayed
    OLDER reading with a later reset must not come back as an estimate, nor win the reset override."""
    policy(penv)
    wk(penv, WORK, 50)
    wk(penv, CODE, 40, resets_in=-60, age=H)       # newer: seen an hour ago, its reset already past then
    assert kept(penv, "claude-code", "seven_day")["percent"] == 40, "kept: its time is the newest"
    wk(penv, CODE, 5, resets_in=2 * H, age=2 * H)  # older and delayed, with a reset still ahead
    assert kept(penv, "claude-code", "seven_day")["percent"] == 40, "the older reading is turned away"
    assert code_weekly(penv)["kind"] == "unknown"
    got = pick(penv)
    assert got["agent"] == WORK and "the primary" in got["why"], "no override, no estimate from the older reading"


def test_only_the_weekly_window_is_kept_past_its_age(penv):
    policy(penv)
    seen(penv, CODE, percent=10, window="five_hour", resets_in=86400 * 2, age=2 * H)
    seen(penv, CODE, percent=10, window="seven_day_opus", resets_in=86400 * 2, age=2 * H)
    assert account_pools.usage_view(penv.board.conn, "laptop").get("claude-code") is None


def test_the_explicit_clear_replaces_the_estimate_and_an_older_report_never_brings_it_back(penv):
    policy(penv)
    wk(penv, WORK, 80)
    wk(penv, CODE, 10, resets_in=3 * 86400, age=2 * H)
    seen(penv, CODE, percent=None, window="seven_day", resets_in=3 * 86400, age=H + 1)
    clear = kept(penv, "claude-code", "seven_day")
    assert clear["percent"] is None and clear["observed_at"] == penv.board.now() - H - 1, "the clear, kept as a marker"
    assert pick(penv)["agent"] == WORK, "the clear reads as unknown: it never wins a measured comparison"
    penv.clock.advance(2 * H)
    penv.node.hello()
    assert kept(penv, "claude-code", "seven_day")["percent"] is None, "kept past stale_minutes"
    wk(penv, CODE, 10, resets_in=3 * 86400 - 2 * H, age=4 * H)      # a delayed report, older than the clear
    assert kept(penv, "claude-code", "seven_day")["percent"] is None, "an older report never replaces the clear"
    penv.clock.advance(account_pools.RESET_HORIZON)
    penv.node.hello()
    assert kept(penv, "claude-code", "seven_day") == {}, "gone once no older reading could still count"


def test_without_a_policy_a_stale_clear_is_pruned_as_before(penv):
    seen(penv, CODE, percent=None, window="seven_day", resets_in=3 * 86400, age=H + 1)
    assert kept(penv, "claude-code", "seven_day") == {}


def test_sixteen_newer_windows_never_push_the_weekly_readings_time_out(penv):
    """Sol b8496ae 1: a newer weekly reading (its reset already past: unknown), then sixteen newer windows of the same
    runner (the cap), which then expire; a delayed OLDER weekly reading with a reset ahead must still be turned away,
    never an estimate nor the override. Through `store_usage`, as a hello keeps them."""
    policy(penv)
    wk(penv, WORK, 50)
    wk(penv, CODE, 40, resets_in=-60, age=H)
    for i in range(account_pools.USAGE_WINDOWS_MAX):
        penv.clock.advance(1)       # each window strictly newer than the one before
        seen(penv, CODE, percent=10, window=f"w{i}")
    record = account_pools.usage_view(penv.board.conn, "laptop")["claude-code"]
    assert list(record) == [f"w{i}" for i in reversed(range(account_pools.USAGE_WINDOWS_MAX))] + ["seven_day"], \
        "main's sixteen, newest first, and the weekly reading's time IN ADDITION, last"
    assert record["seven_day"]["percent"] == 40, "expired by main's rule: kept whole (it reads unknown)"
    penv.clock.advance(61 * 60)
    penv.node.hello()
    assert set(account_pools.usage_view(penv.board.conn, "laptop")["claude-code"]) == {"seven_day"}, \
        "the newer windows expired; the weekly reading's time stays"
    wk(penv, CODE, 5, resets_in=2 * H, age=3 * H)      # delayed, older than the weekly reading kept
    assert kept(penv, "claude-code", "seven_day")["percent"] == 40, "the older report is turned away"
    assert code_weekly(penv)["kind"] == "unknown"
    got = pick(penv)
    assert got["agent"] == WORK and "the primary" in got["why"], got


def other_pool_balanced(env) -> None:
    """A policy for ANOTHER pool only: POOL itself has none and must choose, store and say what main does."""
    spawn_cfg(env, pools={POOL: [WORK, CODE], "other": ["codex"]}, pool_headroom={"balance": {"other": {}}})


def test_a_pool_without_a_policy_keeps_mains_tie_order_beside_a_balanced_pool(penv):
    """Review of 87c898d S1: two windows over the line; main's record is newest first, so the newer five-hour
    reading is the one its reason names."""
    other_pool_balanced(penv)
    wk(penv, WORK, 95, age=600)
    seen(penv, WORK, percent=92, window="five_hour")
    got = pick(penv)
    assert got["agent"] == CODE and f"overflow, because {WORK} was at 92% of its five_hour window" in got["why"], got
    assert list(kept_all(penv, WORK)) == ["five_hour", "seven_day"], "main's order"


def kept_all(env, key) -> dict:
    return account_pools.usage_view(env.board.conn, "laptop").get(key, {})


def test_a_pool_without_a_policy_keeps_mains_newest_sixteen_under_cap_pressure(penv):
    """Review of 87c898d S1: a fresh weekly 95% (over the line) is the oldest of seventeen windows. Main keeps the
    newest sixteen, so the weekly reading is out of what any read sees; beside a balanced pool it is kept only as its
    TIME (a null percent, unknown to everyone), so this pool still chooses and says what main does."""
    other_pool_balanced(penv)
    wk(penv, WORK, 95, resets_in=3 * 86400)
    for i in range(account_pools.USAGE_WINDOWS_MAX):
        penv.clock.advance(1)
        seen(penv, WORK, percent=10, window=f"w{i}")
    record = kept_all(penv, WORK)
    assert list(record)[:-1] == [f"w{i}" for i in reversed(range(account_pools.USAGE_WINDOWS_MAX))], "main's sixteen"
    assert record["seven_day"]["percent"] is None and record["seven_day"]["exhausted"] is False, "its time only"
    got = pick(penv)
    assert got["agent"] == WORK and got["why"] == f"{WORK} from pool {POOL}: first choice", got


def test_without_a_policy_the_cap_keeps_the_newest_windows_as_before(penv):
    wk(penv, CODE, 40, resets_in=3 * 86400)
    for i in range(account_pools.USAGE_WINDOWS_MAX):
        penv.clock.advance(1)
        seen(penv, CODE, percent=10, window=f"w{i}")
    assert set(account_pools.usage_view(penv.board.conn, "laptop")["claude-code"]) == {
        f"w{i}" for i in range(account_pools.USAGE_WINDOWS_MAX)}, "main's: the newest sixteen"


def test_an_exhausted_weekly_mark_keeps_its_own_expiry(penv):
    policy(penv)
    seen(penv, CODE, exhausted=True, window="seven_day", resets_in=2 * H)
    assert code_weekly(penv)["out"] is True
    penv.clock.advance(2 * H + 1)
    penv.node.hello()
    assert code_weekly(penv)["out"] is False, "past its reset the mark counts for nothing"
    got = account_pools._observations(penv.board.conn, "laptop", CODE, "claude-code")
    assert account_pools.standing(got, penv.board.now(), account_pools._spawn(penv.board).pool_headroom)[0] == \
        "unknown", "... kept only as a marker"


def test_without_a_policy_every_expired_weekly_reading_is_pruned_as_before(penv):
    """The legacy pruning, untouched when balancing is off: a newer reading whose reset has passed, a stale one, an
    exhausted mark past its reset."""
    wk(penv, CODE, 40, resets_in=-60, age=H)
    assert kept(penv, "claude-code", "seven_day") == {}
    wk(penv, CODE, 40, resets_in=3 * 86400, age=2 * H)
    assert kept(penv, "claude-code", "seven_day") == {}
    seen(penv, CODE, exhausted=True, window="seven_day", resets_in=2 * H)
    penv.clock.advance(2 * H + 1)
    penv.node.hello()
    assert kept(penv, "claude-code", "seven_day") == {}


# ------------------------------------------------------------ opt-in: without a policy, main's


PARITY = [
    ("first", []),
    ("overflow", [(WORK, 95, "five_hour")]),
    ("weekly", [(WORK, 93, "seven_day")]),
    ("all near", [(WORK, 97, "five_hour"), (CODE, 99, "five_hour")]),
]


@pytest.mark.parametrize("case, readings", PARITY, ids=[c for c, _ in PARITY])
def test_without_a_policy_for_the_pool_the_choice_and_its_reasons_are_mains(penv, case, readings):
    for agent, pct, window in readings:
        seen(penv, agent, percent=pct, window=window)
    main = pick(penv)
    spawn_cfg(penv, pools={POOL: [WORK, CODE], "other": ["codex"]},
              pool_headroom={"balance": {"other": {"reserve": {"codex": 10}}}})
    for agent, pct, window in readings:
        seen(penv, agent, percent=pct, window=window)
    assert pick(penv, P2) == main, "a policy for another pool changes nothing for this one"
    expected = {"first": (WORK, f"{WORK} from pool {POOL}: first choice", "first choice"),
                "overflow": (CODE, None, "overflow past 1 member(s) near the limit"),
                "weekly": (CODE, None, "overflow past 1 member(s) near the limit"),
                "all near": (WORK, None, "every member near its limit, the first taken anyway")}[case]
    assert main["agent"] == expected[0] and main["summary"] == expected[2]
    assert expected[1] is None or main["why"] == expected[1]


def test_without_a_policy_a_stale_weekly_reading_is_pruned_as_before(penv):
    wk(penv, CODE, 10, resets_in=3 * 86400, age=2 * H)
    assert kept(penv, "claude-code", "seven_day") == {}
    spawn_cfg(penv, pool_headroom={"balance": {}})
    wk(penv, CODE, 10, resets_in=3 * 86400, age=2 * H)
    assert kept(penv, "claude-code", "seven_day") == {}


def test_capabilities_describe_a_balanced_pool_without_promising_first_then_overflow(penv):
    parent = a_parent(penv)
    grant(penv, agents=("claude",))
    policy(penv)
    caps = hs.capabilities(penv.board, penv.p["claude"], bound(penv, parent))
    about = caps["pools"][0]["about"]
    assert about.startswith(f"{POOL}: {WORK}, {CODE}, balanced by the hub") and "near its limit" not in about


# ------------------------------------------------------------ every creation path, with its own checks


def test_a_human_child_start_follows_the_policy_with_its_own_checks(penv):
    parent = a_parent(penv)
    policy(penv)
    wk(penv, WORK, 10)
    wk(penv, CODE, 50, resets_in=2 * H)
    out = child(penv, parent, agent=POOL, access="read-only")
    assert out["agent"] == CODE and "the reset override" in out["pool"]["why"]
    info = nodes._get(penv.board.conn, nodes.NODE_PREFIX + "laptop")
    info["session_host"]["runners"]["claude-code"] = ["read-only"]
    with db.write_tx(penv.board.conn) as c:
        nodes._put(c, nodes.NODE_PREFIX + "laptop", info, "laptop", penv.board.now())
    out = child(penv, parent, agent=POOL, access="workspace")
    assert out["agent"] == WORK and f"{CODE} cannot be started here" in out["pool"]["why"], \
        "the policy never makes a member eligible"


def test_an_agents_spawn_follows_the_policy_with_its_own_checks(penv):
    parent = a_parent(penv)
    grant(penv, agents=("claude",))
    policy(penv)
    wk(penv, WORK, 10)
    wk(penv, CODE, 50, resets_in=2 * H)
    out = hs.spawn(penv.board, penv.p["claude"], bound(penv, parent), task="t", agent=POOL, access="read-only")
    assert out["child"]["agent"] == CODE
    assert "the reset override" in stored(penv, out["child"]["id"])["pool"]["why"]
    spawn_cfg(penv, targets=[WORK])
    out = hs.spawn(penv.board, penv.p["claude"], bound(penv, parent), task="t", agent=POOL, access="read-only")
    assert out["child"]["agent"] == WORK and f"{CODE} is not among the targets" in stored(
        penv, out["child"]["id"])["pool"]["why"]


def test_a_root_start_follows_the_policy_with_its_own_checks(penv):
    policy(penv)
    wk(penv, WORK, 10)
    wk(penv, CODE, 50, resets_in=2 * H)
    penv.board.s.dispatch = {**penv.board.s.dispatch, "agent_projects": {CODE: [P2]}}
    got = pick(penv)
    assert got["agent"] == WORK and f"{CODE} cannot be started here ({CODE} is not opted in" in got["why"]


# ------------------------------------------------------------ board pool show


def _cli(env, monkeypatch) -> None:
    """The REAL entry point on the env's on-disk database: only the settings and the clock are the env's (never its
    Board: the command must build none)."""
    monkeypatch.setattr(cli, "Settings", type("S", (), {"load": staticmethod(lambda: env.settings)}))
    monkeypatch.setattr(cli._ReadOnlyBoard, "clock", staticmethod(env.board.clock))
    monkeypatch.setenv("BOARD_TOKEN", env.tokens["human"])


def _version(env) -> int:
    """SQLite's data_version, read on the env's own connection: it changes whenever ANOTHER connection commits."""
    return env.board.conn.execute("PRAGMA data_version").fetchone()[0]


def test_pool_show_writes_nothing_and_shows_usage_age_and_node(penv, monkeypatch, capsys):
    policy(penv, reserve={CODE: 10})
    wk(penv, WORK, 40, resets_in=3 * 86400)
    wk(penv, CODE, 20, resets_in=3 * 86400, age=2 * H)
    seen(penv, WORK, percent=30, window="five_hour", resets_in=H)
    _cli(penv, monkeypatch)
    assert penv.settings.db_path.is_file()
    before = _version(penv)
    cli.main(["pool", "show"])
    text = capsys.readouterr().out
    assert _version(penv) == before, "read-only: no commit by any other connection"
    assert f"pool {POOL}: {WORK}, {CODE}; balanced: primary {WORK} until 25% weekly left" in text
    assert f"  {WORK} on node laptop: weekly 40% used (fresh, seen 0 min ago), resets " in text
    assert f"  {CODE} on node laptop: weekly 20% used (estimate, seen 120 min ago)" in text
    assert "five-hour 30% (fresh, seen 0 min ago, resets " in text
    assert "PREVIEW" not in text and "a reserve is a selection rule, not a guarantee" in text
    cli.main(["pool", "show", POOL, "--project", P2])
    text = capsys.readouterr().out
    assert _version(penv) == before, "read-only, the preview too"
    assert f"PREVIEW of a root start in {P2} now: {WORK} on node laptop: {WORK} from pool {POOL}: the primary" in text
    assert "A child's placement and an agent's spawn (their own checks, the grant) can choose differently." in text
    penv.board.sync_agents(force=True)      # the probe works: a Board's start-up sync is a commit it sees
    assert _version(penv) == before, "(a commit on the env's own connection is not another's)"
    from agent_comms.core import Board
    Board(penv.settings)
    assert _version(penv) != before, "a Board built here would have been seen"


def test_pool_show_takes_its_rows_and_preview_in_one_reading(penv, monkeypatch, capsys):
    """Sol 97809cf 2: a hello committed (on the hub's own connection) and time passing between the rows and the
    preview: the preview is of the same reading as the rows above it, never contradicting them."""
    policy(penv)
    wk(penv, WORK, 10)
    wk(penv, CODE, 50, resets_in=25 * H)
    _cli(penv, monkeypatch)
    real = account_pools.choose

    def meanwhile(*a, **kw):
        penv.clock.advance(2 * H)       # CODE's reset is now within 24 hours ...
        wk(penv, WORK, 95)              # ... and a hello says WORK is at 95% of its week
        return real(*a, **kw)
    monkeypatch.setattr(account_pools, "choose", meanwhile)
    cli.main(["--json", "pool", "show", POOL, "--project", P2])
    [item] = json.loads(capsys.readouterr().out)
    [work] = [r for r in item["rows"] if r["agent"] == WORK]
    assert work["weekly"]["used"] == 10 and item["preview"]["agent"] == WORK, item["preview"]
    assert "the primary: claude-work has 90% of its weekly usage left" in item["preview"]["why"]
    monkeypatch.setattr(account_pools, "choose", real)
    penv.node.hello()       # (the node, two hours on, says it is still there)
    cli.main(["--json", "pool", "show", POOL, "--project", P2])
    [item] = json.loads(capsys.readouterr().out)
    assert item["preview"]["agent"] == CODE, "the next reading sees both changes"


def test_pool_show_is_the_humans_and_needs_the_hubs_database(penv, monkeypatch, tmp_path):
    _cli(penv, monkeypatch)
    monkeypatch.setenv("BOARD_TOKEN", penv.tokens[WORK])
    before = _version(penv)
    with pytest.raises(SystemExit, match="board pool show is the human's"):
        cli.main(["pool", "show"])
    assert _version(penv) == before
    import dataclasses
    monkeypatch.setattr(cli, "Settings", type("S", (), {"load": staticmethod(
        lambda: dataclasses.replace(penv.settings, db_path=tmp_path / "none.db"))}))
    with pytest.raises(SystemExit, match="no board database at"):
        cli.main(["pool", "show"])
    assert not (tmp_path / "none.db").exists(), "never created"


def test_pool_show_refuses_a_malformed_policy_the_same_with_and_without_a_project(penv, monkeypatch):
    _cli(penv, monkeypatch)
    spawn_cfg(penv, pool_headroom={"balance": {POOL: {"reserve": {CODE: 100}}}})
    for args in (["pool", "show"], ["pool", "show", POOL, "--project", P2]):
        with pytest.raises(SystemExit, match="reserve must be a table of agent = a percent above 0 and below 100"):
            cli.main(args)


def test_pool_show_never_prints_a_negative_age(penv, monkeypatch, capsys):
    policy(penv)
    wk(penv, WORK, 40)
    seen(penv, WORK, percent=30, window="five_hour")
    _cli(penv, monkeypatch)
    penv.clock.advance(-600)        # the hub's clock stepped back: the readings are "from the future"
    cli.main(["pool", "show", POOL])
    text = capsys.readouterr().out
    assert "seen 0 min ago" in text and "seen -" not in text


def test_pool_show_lists_an_idle_member_as_unknown(penv, monkeypatch, capsys):
    """Sol 961ba4c 5: a member no node has reported on is shown, unknown, never left out."""
    policy(penv)
    wk(penv, WORK, 40)
    [item] = account_pools.show(penv.board, POOL)
    idle = [r for r in item["rows"] if r["agent"] == CODE]
    assert idle == [{"agent": CODE, "node": None, "weekly": {"used": None, "kind": "unknown", "reset": None,
                                                           "seen": None, "out": False},
                     "standing": ("unknown", "no usage seen"), "five_hour": None}]
    _cli(penv, monkeypatch)
    cli.main(["pool", "show", POOL])
    text = capsys.readouterr().out
    assert f"  {CODE} (no node has reported its usage): weekly unknown; five-hour unknown; standing unknown" in text


def test_pool_show_previews_what_the_root_start_then_chooses(penv, monkeypatch, capsys):
    policy(penv)
    wk(penv, WORK, 10)
    wk(penv, CODE, 50, resets_in=2 * H)
    penv.board.s.dispatch = {**penv.board.s.dispatch, "agent_projects": {CODE: [P2]}}
    _cli(penv, monkeypatch)
    for project in (PROJECT, P2):
        cli.main(["--json", "pool", "show", POOL, "--project", project])
        [item] = json.loads(capsys.readouterr().out)
        got = pick(penv, project)
        assert item["preview"]["agent"] == got["agent"] and item["preview"]["why"] == got["why"]
    assert any(r.get("cannot", "").startswith(f"{CODE} is not opted in") for r in item["rows"]) is False
    cli.main(["--json", "pool", "show", POOL, "--project", P3])
    [item] = json.loads(capsys.readouterr().out)
    assert [r["agent"] for r in item["rows"] if r.get("node") is None] == [CODE]


def test_pool_show_names_what_does_nothing_and_refuses_an_unknown_pool(penv):
    spawn_cfg(penv, pool_headroom={"balance": {"ghost": {}, POOL: {"reserve": {"codex": 10}}}})
    shown = account_pools.show(penv.board)
    assert shown[0]["notes"] == [f"codex in its reserve is not a member of pool {POOL}"]
    assert "ghost, which is not a pool" in shown[-1]["notes"][0]
    with pytest.raises(NotFound):
        account_pools.show(penv.board, "nope")


def test_pool_show_says_when_no_member_can_start(penv):
    penv.board.s.dispatch = {**penv.board.s.dispatch, "agent_projects": {WORK: [P2], CODE: [P2]}}
    [item] = account_pools.show(penv.board, POOL, P3, HUB["nodes"])
    assert item["preview"]["agent"] is None and "no member of pool" in item["preview"]["why"]
    assert not isinstance(item["preview"], Conflict)
