"""Supervisor review fixes, R1 (area B, blocker B1; Sol's plan check, point 1): a session worktree the registry holds is
never removed, by the sweep or at a session's end, and nothing is made where the registry holds anything. Removal and
creation reserve the directory in the shared registry, in one step with admission; git runs outside the registry lock;
a held worktree is kept and asked again. A REAL git worktree, a REAL restore at the node's start (a journal record for
the worktree, as a supervised child's launch leaves it), then the node's first listing: the order area B reproduced."""
from __future__ import annotations

import json
import os
import threading

import pytest

from agent_comms import node_groups, session_worktrees
from agent_comms.node_sessions import WORKTREE_HELD, WORKTREE_TOKEN, WORKTREES_FILE

from test_hosted_sessions import make_node, show, tick
from test_hosted_tree import TREE, child, git, git_config, root  # noqa: F401
from test_hosted_sessions import session_env
from test_shim_restore import journal_of, record_for


@pytest.fixture
def wtenv(tmp_path):
    return session_env(tmp_path, dispatch=TREE, config=git_config)


def _child_with_worktree(env):
    sid = root(env)
    kid = child(env, sid, "w", isolation="worktree")["session_id"]
    tick(env)
    path = show(env, kid)["worktree"]
    assert os.path.isdir(path)
    return sid, kid, path


def _restart_holding(env, path):
    """The node restarts over a journal that holds a supervised launch in `path` (its CLI not proved gone)."""
    r = record_for(path)
    journal_of(env.tmp / "laptop-logs").commit(r)
    env.node = node = make_node(env, config=git_config(env), log_dir=env.tmp / "laptop-logs")
    assert node.groups.state(r.token) == node.groups.HELD
    return node, r


def _ended_at_the_hub_while_the_node_was_away(env, kid):
    """The child is ended at the HUB while its node is away (closed after the node went stale: ended at once), so the
    hub's listings no longer name it."""
    from agent_comms import nodes
    env.clock.advance(nodes.NODE_STALE_SECONDS + 1)
    assert env.human.post(f"/api/hosted-sessions/{kid}/close").status_code == 200
    assert show(env, kid)["state"] == "ended"


def test_r1_the_first_listing_after_a_restore_never_removes_a_held_worktree(wtenv, caplog, monkeypatch):
    """Area B's B1, end to end at its order (the independent reviewer's should 3: this order, really): the child ended at
    the hub while the node was down; the node restarts and the restore holds its worktree; the hub's FIRST listing
    after that does NOT list the child, so the sweep runs at that very listing, and the held worktree is kept, said
    once, kept on record. Once the launch is released on proof, the next sweep removes it."""
    import logging
    _, kid, path = _child_with_worktree(wtenv)
    _ended_at_the_hub_while_the_node_was_away(wtenv, kid)
    node, r = _restart_holding(wtenv, path)
    caplog.set_level(logging.INFO, logger="agent_comms.node_sessions")
    swept, real_drop = [], node.sessions._drop_worktree
    monkeypatch.setattr(node.sessions, "_drop_worktree", lambda sid: (swept.append(sid), real_drop(sid))[1])
    node.hello()
    tick(wtenv, node)                       # (the FIRST listing after the restore)
    assert swept == [kid], "the sweep ran at the first listing: the hub no longer lists the child"
    assert os.path.isdir(path) and path in git(wtenv.work, "worktree", "list"), "kept"
    assert node.groups.blocked(path), "and still held (the HELD entry is the directory's own identity)"
    assert kid in json.loads((wtenv.tmp / "laptop-logs" / WORKTREES_FILE).read_text()), "kept on record"
    said = [x for x in caplog.records if "its worktree" in x.getMessage() and "is kept for now" in x.getMessage()]
    assert len(said) == 1 and "supervised" not in said[0].getMessage(), [x.getMessage() for x in caplog.records]
    assert node.groups.release(r.token, lambda: True, lambda: None) is True     # (its proof, as the watch takes it)
    assert not node.groups.blocked(path)
    wtenv.clock.advance(3601)
    node.hello()
    tick(wtenv, node, times=2)
    assert not os.path.exists(path), "released on proof: removed by the next sweep"


def test_r1_a_session_end_drop_of_a_held_worktree_removes_nothing(wtenv):
    """(Kept apart, the reviewer's should 3) The other drop site, a session's end (`_drop_worktree` called directly):
    the held worktree is kept and stays on record."""
    _, kid, path = _child_with_worktree(wtenv)
    node, r = _restart_holding(wtenv, path)
    node.sessions._drop_worktree(kid)
    assert os.path.isdir(path) and path in git(wtenv.work, "worktree", "list")
    assert kid in json.loads((wtenv.tmp / "laptop-logs" / WORKTREES_FILE).read_text())


def test_r1_admission_is_fenced_while_git_removes_and_the_registry_lock_is_free(wtenv, monkeypatch):
    """Sol 1: the reservation fences the directory for the whole removal; git runs OUTSIDE the registry lock, so a
    concurrent same-checkout admission (another thread) is answered at once, refused; the reservation goes in
    `finally`."""
    _, kid, path = _child_with_worktree(wtenv)
    groups = wtenv.node.groups
    seen = []
    real = session_worktrees.remove_if_safe

    def during(checkout, p):
        out = {}
        t = threading.Thread(target=lambda: out.update(
            start=groups.start(p, ("run", "r9"), lambda: object()),
            provisional=groups.admit_provisional(p, ("supervised", "x" * 32))))
        t.start()
        t.join(5)
        assert not t.is_alive(), "the registry lock is free while git runs"
        seen.append((out, groups.state((WORKTREE_TOKEN, kid))))
        return real(checkout, p)
    monkeypatch.setattr(session_worktrees, "remove_if_safe", during)
    assert wtenv.human.post(f"/api/hosted-sessions/{kid}/close").status_code == 200
    tick(wtenv, times=3)
    assert seen == [({"start": (False, None), "provisional": False}, groups.PROVISIONAL)], seen
    assert not os.path.exists(path) and groups.state((WORKTREE_TOKEN, kid)) is None, "removed; reservation gone"
    assert node_groups.key(path) not in groups.entries


def _admitted_from_another_thread(groups, path) -> dict:
    out = {}
    t = threading.Thread(target=lambda: out.update(
        start=groups.start(path, ("run", "late"), lambda: object()),
        provisional=groups.admit_provisional(path, ("supervised", "f" * 32)), blocked=groups.blocked(path)))
    t.start()
    t.join(5)
    assert not t.is_alive(), "the registry lock is free while git runs"
    return out


def test_sol_f1_admission_stays_fenced_after_git_makes_the_directory_and_before_maintenance_returns(wtenv,
                                                                                                    monkeypatch):
    """(Sol's review of 3ef583c, finding 1) While the worktree is MADE, the directory's identity changes from a path key
    to an inode key as soon as git creates it. An admission between that moment and the end of maintenance is still
    refused: the reservation holds by path too."""
    root(wtenv)
    runner, groups = wtenv.node.sessions, wtenv.node.groups
    sid = "0b3e3f0e-2a3c-4f4a-9d4e-111111111111"
    checkout = str(wtenv.work)
    path = session_worktrees.path_for(wtenv.node.config, checkout, sid)
    seen, real = [], session_worktrees.ensure

    def made(config, co, s):
        out = real(config, co, s)
        assert os.path.isdir(path), "git made it"
        seen.append(_admitted_from_another_thread(groups, path))
        return out
    monkeypatch.setattr(session_worktrees, "ensure", made)
    assert runner._ensure_worktree(checkout, sid, path) == path
    assert seen == [{"start": (False, None), "provisional": False, "blocked": True}], seen
    assert groups.maintaining == {} and not groups.blocked(path), "and free once maintenance returned"


def test_sol_65f_f1_admission_through_a_symlinked_parent_stays_fenced_while_the_worktree_is_made(wtenv,
                                                                                                 monkeypatch):
    """(Sol's review of 65ffc8a, finding 1) While the worktree is MADE, a start and a supervised admission that name it
    through a symlink to its parent directory (another spelling, and once git made it, its new inode key) are refused
    until maintenance returns: both sides are resolved."""
    _child_with_worktree(wtenv)                 # (the worktrees' parent directory exists from here)
    runner, groups = wtenv.node.sessions, wtenv.node.groups
    sid = "0b3e3f0e-2a3c-4f4a-9d4e-222222222222"
    checkout = str(wtenv.work)
    path = session_worktrees.path_for(wtenv.node.config, checkout, sid)
    alias = wtenv.tmp / "alias-of-the-worktrees"
    alias.symlink_to(os.path.dirname(path))
    through = str(alias / os.path.basename(path))
    seen, real = [], session_worktrees.ensure

    def made(config, co, s):
        out = real(config, co, s)
        assert os.path.isdir(through), "git made it; the alias names it"
        seen.append(_admitted_from_another_thread(groups, through))
        return out
    monkeypatch.setattr(session_worktrees, "ensure", made)
    assert runner._ensure_worktree(checkout, sid, path) == path
    assert seen == [{"start": (False, None), "provisional": False, "blocked": True}], seen
    assert groups.maintaining == {} and not groups.blocked(through)


def _inside_config(env, **over):
    config = git_config(env, **over)
    config.worktree_dir = os.path.realpath(env.work / ".worktrees")    # (inside the checkout: config allows it)
    return config


def test_b1_a_worktree_dir_inside_the_checkout_makes_and_removes_child_worktrees_as_main_did(tmp_path):
    """(The independent reviewer's blocker 1; the orchestrator's ruling B1) With `[dispatch] worktree_dir` INSIDE the
    checkout, the parent session is LIVE in an ancestor of the child's worktree: a live ancestor never refuses. The
    child starts and its worktree is made; when the child finishes while the parent lives, its worktree is removed."""
    from test_hosted_tree import close
    env = session_env(tmp_path, dispatch=TREE, config=_inside_config)
    sid = root(env)
    kid = child(env, sid, "w", isolation="worktree")["session_id"]
    tick(env)
    view = show(env, kid)
    assert view["state"] != "ended", view.get("error")
    path = view["worktree"]
    assert path.startswith(os.path.realpath(env.work / ".worktrees") + os.sep) and os.path.isdir(path)
    assert env.node.groups.state(("session", sid, 1)) is not None or show(env, sid)["state"] != "ended"
    view = close(env, kid)
    assert view["worktree_removed_at"] is not None and not os.path.exists(path), "removed while the parent lives"
    assert show(env, sid)["state"] != "ended"


def test_p2_a_child_worktree_under_a_checkout_whose_sibling_is_being_stopped_is_made_as_on_main(tmp_path):
    """(Supervised steering, Part 0, P2; the independent review of #145) `worktree_dir` INSIDE the checkout, a root
    session, and a sibling in the same checkout in its kill grace (a STOPPING entry at the checkout). A worktree child
    opened then is NOT ended: its worktree is made, as on main 5c10797 (which made it with no reservation). Creating a
    new path under an ancestor that is being stopped removes nothing. Then the child's process starts in its own
    directory, and the sibling's stop is untouched."""
    from agent_comms.node_groups import Groups
    env = session_env(tmp_path, dispatch=TREE, config=_inside_config)
    sid = root(env)
    groups, work = env.node.groups, str(env.work)
    sibling = ("run", "in-its-kill-grace")
    assert groups.try_stopping(sibling, barrier=(node_groups.key(work), work),
                               resolved=node_groups.resolve_dir(work)) == Groups.RESERVED
    kid = child(env, sid, "w", isolation="worktree")["session_id"]
    tick(env)
    view = show(env, kid)
    # main 5c10797's outcome for this shape (measured on a check worktree at that commit): "starting", with its
    # worktree made at once
    assert view["state"] == "starting", (view["state"], view.get("error"))
    path = view["worktree"]
    assert path.startswith(os.path.realpath(env.work / ".worktrees") + os.sep) and os.path.isdir(path)
    assert groups.state(sibling) == Groups.STOPPING, "the sibling's stop is untouched"
    assert groups.blocked(work) and not groups.blocked(path)
    # REMOVAL under that same stopping ancestor is still refused (B1, unchanged): a directory with nothing at it
    other = env.work / ".worktrees" / "nothing-runs-here"
    other.mkdir()
    why: list = []
    assert not groups.reserve_maintenance(str(other), ("worktree", "removal"), why), "removal refused"
    assert why == [Groups.MAINTENANCE_BLOCKED], why
    assert groups.reserve_maintenance(str(other / "new"), ("worktree", "made"), creating=True), "creation is not"


@pytest.mark.parametrize("where", ["at", "inside", "around", "around through an alias"])
@pytest.mark.parametrize("state", ["held", "stopping", "fenced", "provisional", "restored-held"])
def test_p2_the_reviewers_matrix_stays_refused_for_removal_and_creation_skips_only_the_ancestor(tmp_path, state,
                                                                                                where):
    """(Part 0, P2) The independent reviewer's matrix: an entry in every blocking state, at, inside, around and around
    through a symlink alias of the worktree path. REMOVAL is refused in every cell, as before. CREATION (`creating`)
    is refused at and inside the path too, and only an ancestor no longer refuses it (main made it there)."""
    from agent_comms.node_groups import SUPERVISED, Groups
    home = tmp_path / "checkout"
    wt = home / ".worktrees" / "session-x"
    wt.mkdir(parents=True)
    (wt / "deep").mkdir()
    alias = tmp_path / "alias-of-the-checkout"
    alias.symlink_to(home)
    cwd = {"at": str(wt), "inside": str(wt / "deep"), "around": str(home), "around through an alias": str(alias)}[where]
    g = Groups()
    token = (SUPERVISED, "a" * 32) if state in ("provisional", "restored-held") else ("run", "r")
    seen: dict = {}

    def check() -> None:
        why: list = []
        seen["removal"] = (g.reserve_maintenance(str(wt), ("worktree", "rm"), why), why)
        made = g.reserve_maintenance(str(wt), ("worktree", "mk"), creating=True)
        if made:
            g.end_maintenance(("worktree", "mk"))
        seen["creation"] = made
    if state == "restored-held":
        g.restore_held(token, [node_groups.key(cwd)], cwd)
    elif state == "provisional":
        assert g.admit_provisional(cwd, token)
    else:
        assert g.start(cwd, token, lambda: 1)[0]
        if state == "stopping":
            g.stopping(token)
        elif state == "held":
            assert not g.release(token, lambda: False, lambda: None)
    if state == "fenced":
        # FENCED lasts only while the release's proof runs: looked at from inside it
        assert not g.release(token, lambda: (check(), g.state(token) == Groups.FENCED)[1] and False, lambda: None)
    else:
        assert g.state(token) == {"held": Groups.HELD, "stopping": Groups.STOPPING, "provisional": Groups.PROVISIONAL,
                                  "restored-held": Groups.HELD}[state]
        check()
    removed, why = seen["removal"]
    assert not removed and why == [Groups.MAINTENANCE_BLOCKED], (state, where, why)
    assert seen["creation"] is (where.startswith("around")), (state, where, seen)


def test_b1_a_live_session_in_an_ancestor_never_refuses_maintenance_and_a_blocking_one_does(tmp_path):
    """(Ruling B1) An entry counts against maintenance of P when it is AT or INSIDE P (any state), or an ANCESTOR of P
    in a blocking state (held, stopping, fenced, provisional). A LIVE ancestor (a session in the home folder above the
    default worktree directory) never refuses. The refusal says what was found."""
    from agent_comms.node_groups import SUPERVISED
    home = tmp_path / "home"
    wt = home / "agent-comms-worktrees" / "repo" / "session-x"
    wt.mkdir(parents=True)
    g = node_groups.Groups()
    assert g.start(str(home), ("session", "root", 1), lambda: 1)[0]           # (LIVE, in an ancestor)
    assert g.reserve_maintenance(str(wt), ("worktree", "a")), "a live ancestor never refuses"
    assert g.start(str(home), ("run", "r"), lambda: 1)[0], "nor is a start in the ancestor refused DURING it"
    assert not g.blocked(str(home)) and g.blocked(str(wt / "x")), "only at or inside the path under maintenance"
    g.end_maintenance(("worktree", "a"))
    held = node_groups.Groups()
    held.restore_held((SUPERVISED, "d" * 32), [node_groups.key(str(home))], str(home))
    why: list = []
    assert not held.reserve_maintenance(str(wt), ("worktree", "b"), why), "a blocking ancestor refuses"
    assert why == [node_groups.Groups.MAINTENANCE_BLOCKED], why
    inside = node_groups.Groups()
    assert inside.start(str(wt), ("run", "in"), lambda: 1)[0]                # (LIVE, AT the path)
    why = []
    assert not inside.reserve_maintenance(str(wt), ("worktree", "c"), why), "any entry at the path refuses"
    assert why == [node_groups.Groups.MAINTENANCE_PROCESS], why
    sub = node_groups.Groups()
    (wt / "deep").mkdir()
    assert sub.start(str(wt / "deep"), ("run", "deep"), lambda: 1)[0]        # (LIVE, INSIDE the path)
    assert not sub.reserve_maintenance(str(wt), ("worktree", "d"), why := []) and why == [
        node_groups.Groups.MAINTENANCE_PROCESS]


def test_nit5_a_launch_restored_under_an_alias_whose_directory_was_deleted_still_refuses(tmp_path):
    """(The independent reviewer's nit 5) A restored launch's record names its checkout through a symlink; the
    directory has since been deleted. Maintenance by the canonical path is still refused: the restore kept the
    directory as it resolved then."""
    from agent_comms.node_groups import SUPERVISED
    real = tmp_path / "real-checkout"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    g = node_groups.Groups()
    g.restore_held((SUPERVISED, "e" * 32), [node_groups.key(str(alias))], str(alias))
    real.rmdir()
    assert not g.reserve_maintenance(str(real), ("worktree", "z"))


def test_sol_07f_a_blocking_ancestor_reached_through_a_symlink_refuses_and_a_live_one_does_not(tmp_path):
    """(Sol's review of 07fb81c, finding 2) A live node's entry recorded through a symlinked spelling of an ANCESTOR of
    a worktree named by its canonical path: once it fences (stopping, provisional, held, fenced, or a barrier or fence
    installed for a registry miss), maintenance of the worktree is refused, as for the canonical spelling; while it is
    LIVE, maintenance goes ahead (ruling B1). The identity lookup cannot catch this: it compares the worktree's inode
    with the ancestor's."""
    from agent_comms.node_groups import SUPERVISED, Groups
    home = tmp_path / "real-home"
    wt = home / "agent-comms-worktrees" / "repo" / "session-x"
    wt.mkdir(parents=True)
    alias = tmp_path / "alias-home"
    alias.symlink_to(home)
    a = str(alias)

    def refused(g: Groups, name: str) -> None:
        why: list = []
        assert not g.reserve_maintenance(str(wt), ("worktree", name), why), name
        assert why == [Groups.MAINTENANCE_BLOCKED], (name, why)

    g = Groups()
    assert g.start(a, ("session", "s", 1), lambda: 1)[0]
    assert g.reserve_maintenance(str(wt), ("worktree", "live")), "a LIVE ancestor through the alias never refuses"
    g.end_maintenance(("worktree", "live"))
    g.stopping(("session", "s", 1))
    refused(g, "stopping")
    sup = (SUPERVISED, "f" * 32)
    p = Groups()
    assert p.admit_provisional(a, sup)
    refused(p, "provisional")
    assert p.hold_if_provisional(sup)
    refused(p, "held")
    b = Groups()
    # (Sol's review of 1d25b8e) the barrier's resolved directory is the caller's cached one: no lookup in try_stopping
    assert b.try_stopping(("run", "b"), barrier=(node_groups.key(a), a),
                          resolved=node_groups.resolve_dir(a)) == Groups.RESERVED
    refused(b, "a barrier")
    f = Groups()
    assert not f.release(("run", "f"), lambda: False, lambda: None, fence=(node_groups.key(a), a))
    refused(f, "a fence")
    assert f.release(("run", "f"), lambda: True, lambda: None)
    assert f.reserve_maintenance(str(wt), ("worktree", "after")), "nothing is kept once the group is proved gone"
    # the HELD fence a refused proof installs when the token's entry went meanwhile (here: during the proof)
    h = Groups()
    assert not h.prove_gone(("run", "h"), lambda: h._gone(("run", "h")) or False, fence=(node_groups.key(a), a))
    assert h.state(("run", "h")) == Groups.HELD
    refused(h, "a refused proof's fence")


def test_r1_an_entry_whose_directory_was_moved_since_still_refuses_by_identity(tmp_path):
    """(R1, re-pinned after Sol's review of 07fb81c) An entry AT the directory's identity refuses maintenance even when
    neither its recorded spelling nor its resolved one names the path any more: the directory was moved after the
    entry was made (a LIVE process there, in any state). Only the identity check sees it; the path comparisons, which
    now also catch every alias, cannot."""
    from agent_comms.node_groups import Groups
    old, new = tmp_path / "checkout-before", tmp_path / "checkout-after"
    old.mkdir()
    g = Groups()
    assert g.start(str(old), ("run", "moved"), lambda: 1)[0]
    old.rename(new)
    why: list = []
    assert not g.reserve_maintenance(str(new), ("worktree", "x"), why), "refused by the directory's identity"
    assert why == [Groups.MAINTENANCE_PROCESS], why


def test_sol_1d2_try_stopping_makes_no_filesystem_call_and_keeps_the_given_resolved_directory(tmp_path, monkeypatch):
    """(Sol's review of 1d25b8e) The steering watchdog calls `try_stopping` under the runner and steering-stop locks:
    it resolves nothing (a resolver or `realpath` that would stall raises here instead), and a barrier inserted on a
    miss keeps the resolved directory its caller gave."""
    from agent_comms.node_groups import Groups
    d = str(tmp_path)
    k, real = node_groups.key(d), node_groups.resolve_dir(d)
    g = Groups()

    def stalls(*a, **kw):
        raise AssertionError("a filesystem lookup in try_stopping")
    with monkeypatch.context() as m:
        m.setattr(node_groups, "resolve_dir", stalls)
        m.setattr(node_groups.os.path, "realpath", stalls)
        m.setattr(node_groups.os, "stat", stalls)
        assert g.try_stopping(("session", "s", 1), barrier=(k, d), resolved=real) == Groups.RESERVED
        assert g.try_stopping(("session", "s", 1), barrier=(k, d), resolved=real) == Groups.ALREADY
    assert g.resolved_dirs == {("session", "s", 1): real}


def test_sol_07f_an_entry_whose_directory_could_not_be_resolved_is_compared_by_its_folded_spelling(tmp_path,
                                                                                                   monkeypatch):
    """(Sol's review of 07fb81c, finding 2; Sol's third review) With no resolved directory kept (its resolution failed
    at the install), an entry is still compared by its RECORDED spelling, folded: a stopping one recorded in other
    casing at an ANCESTOR (so not at the worktree's identity) still refuses maintenance of the worktree."""
    from agent_comms.node_groups import Groups
    home = (tmp_path / "home").resolve()
    wt = home / "worktrees" / "session-x"
    wt.mkdir(parents=True)
    g = Groups()

    def unresolvable(p, *a, **k):
        raise OSError("cannot resolve")
    with monkeypatch.context() as m:
        m.setattr(node_groups.os.path, "realpath", unresolvable)
        assert g.start(str(home).upper(), ("run", "u"), lambda: 1)[0]
    assert g.resolved_dirs == {}
    g.stopping(("run", "u"))
    why: list = []
    assert not g.reserve_maintenance(str(wt), ("worktree", "x"), why), "refused by the folded recorded directory"
    assert why == [Groups.MAINTENANCE_BLOCKED], why


def test_b1_the_refusal_text_says_what_was_found(wtenv):
    """(Ruling B1) Never "a supervised launch" when none is involved: a process at or inside the path is said as such;
    a blocking entry as a held or stopping group."""
    from agent_comms.node_sessions import WORKTREE_PROCESS, WORKTREE_BLOCKED
    root(wtenv)
    runner, groups = wtenv.node.sessions, wtenv.node.groups
    checkout = str(wtenv.work)
    sid = "0b3e3f0e-2a3c-4f4a-9d4e-555555555555"
    path = session_worktrees.path_for(wtenv.node.config, checkout, sid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    groups.start(os.path.dirname(path), ("run", "around"), lambda: 1)       # (a LIVE ancestor: not a refusal)
    assert runner._ensure_worktree(checkout, sid, path) == path
    assert "supervised" not in WORKTREE_PROCESS and "process" in WORKTREE_PROCESS
    assert "held" in WORKTREE_BLOCKED or "stopp" in WORKTREE_BLOCKED


def _case_insensitive(d) -> bool:
    probe = d / "case-probe"
    probe.mkdir(exist_ok=True)
    return (d / "CASE-PROBE").exists()


def test_sol_87a_admission_with_other_casing_stays_fenced_while_the_worktree_is_made(wtenv, monkeypatch):
    """(Sol's third review, on 87a5b96) On a case-insensitive volume (macOS's default), a start and a supervised
    admission that name the worktree being made with OTHER CASING (`SESSION-...` for `session-...`: realpath keeps the
    casing it is given) are refused until maintenance returns."""
    if not _case_insensitive(wtenv.tmp):
        pytest.skip("this volume is case-sensitive: the case cannot arise")
    _child_with_worktree(wtenv)
    runner, groups = wtenv.node.sessions, wtenv.node.groups
    sid = "0b3e3f0e-2a3c-4f4a-9d4e-444444444444"
    checkout = str(wtenv.work)
    path = session_worktrees.path_for(wtenv.node.config, checkout, sid)
    other = os.path.join(os.path.dirname(path), os.path.basename(path).upper())
    seen, real = [], session_worktrees.ensure

    def made(config, co, s):
        out = real(config, co, s)
        assert os.path.isdir(other), "git made it; the other casing names the same directory"
        seen.append(_admitted_from_another_thread(groups, other))
        return out
    monkeypatch.setattr(session_worktrees, "ensure", made)
    assert runner._ensure_worktree(checkout, sid, path) == path
    assert seen == [{"start": (False, None), "provisional": False, "blocked": True}], seen
    assert groups.maintaining == {}


def test_sol_87a_the_fence_folds_case_and_unicode_normalization(tmp_path):
    """(Sol's third review) The comparison, by itself: a reserved path matches another casing of itself and another
    Unicode normalization of itself (macOS volumes ignore both by default), and still nothing unrelated."""
    import unicodedata
    g = node_groups.Groups()
    wt = tmp_path / "Wt-café"
    wt.mkdir()
    assert g.reserve_maintenance(str(wt), ("worktree", "a"))
    for spelling in (str(wt).upper(), unicodedata.normalize("NFD", str(wt)), str(wt / "SUB")):
        assert g._maintained(spelling, spelling), spelling
    assert not g._maintained(str(tmp_path / "other"), str(tmp_path / "other"))
    # a held launch recorded with OTHER casing of a directory since deleted: nothing is made there, in any casing
    h = node_groups.Groups()
    gone = tmp_path / "gone-checkout"
    h.restore_held(("supervised", "c" * 32), [("path", str(gone).upper())], str(gone).upper())
    assert not h.reserve_maintenance(str(gone), ("worktree", "b")), "refused by the folded recorded directory"


def test_sol_65f_f2_every_creation_runs_under_the_reservation_and_reuse_never_creates(wtenv, monkeypatch):
    """(Sol's review of 65ffc8a, finding 2) The one call that makes a worktree (`ensure_run_worktree`) only ever runs
    under the session's maintenance reservation. Reuse is validation only: a worktree that disappears between the look
    and the check is a Conflict, and nothing is made for it."""
    top, kid, path = _child_with_worktree(wtenv)
    kid2 = child(wtenv, top, "w2", isolation="worktree")["session_id"]
    tick(wtenv)
    path2 = show(wtenv, kid2)["worktree"]
    assert os.path.isdir(path2)
    runner, groups = wtenv.node.sessions, wtenv.node.groups
    checkout = str(wtenv.work)
    made, real_make = [], session_worktrees.ensure_run_worktree

    def make(co, p):
        made.append(dict(groups.maintaining))
        return real_make(co, p)
    monkeypatch.setattr(session_worktrees, "ensure_run_worktree", make)
    assert runner._ensure_worktree(checkout, kid, path) == path, "its own worktree, reused"
    assert made == [], "reuse made nothing"
    real_registered = session_worktrees.registered

    def gone_meanwhile(co, p):          # (the worktree vanishes between reuse's look and its check)
        git(wtenv.work, "worktree", "remove", "--force", p)
        return real_registered(co, p)
    monkeypatch.setattr(session_worktrees, "registered", gone_meanwhile)
    with pytest.raises(Exception) as e:
        runner._ensure_worktree(checkout, kid, path)
    assert session_worktrees.NOT_OURS in str(e.value) and not os.path.exists(path) and made == []
    monkeypatch.setattr(session_worktrees, "registered", real_registered)
    assert session_worktrees.reuse(wtenv.node.config, checkout, kid) is None and made == [], "absent: None, no creation"
    # the race as Sol named it: the worktree is there at the FIRST look, and gone right after it
    real_lexists, looked = os.path.lexists, []

    def vanishes_after_the_look(p):
        out = real_lexists(p)
        if p == path2 and out and not looked:
            looked.append(p)
            git(wtenv.work, "worktree", "remove", "--force", p)
        return out
    monkeypatch.setattr(os.path, "lexists", vanishes_after_the_look)
    with pytest.raises(Exception):
        runner._ensure_worktree(checkout, kid2, path2)
    monkeypatch.setattr(os.path, "lexists", real_lexists)
    assert looked == [path2] and made == [] and not os.path.exists(path2), "nothing made without the reservation"
    # (its own session's process is still recorded there, so that path is not made again: a fresh session's is)
    sid = "0b3e3f0e-2a3c-4f4a-9d4e-333333333333"
    fresh = session_worktrees.path_for(wtenv.node.config, checkout, sid)
    assert runner._ensure_worktree(checkout, sid, fresh) == fresh, "made, under the reservation"
    assert len(made) == 1 and set(made[0].values()) == {node_groups.fold(os.path.realpath(fresh))}, made


def test_sol_f1_admission_stays_fenced_after_git_removes_the_directory_and_before_maintenance_returns(wtenv,
                                                                                                     monkeypatch):
    """(Sol's review of 3ef583c, finding 1) The inverse: once git has REMOVED the directory, its identity is a path key
    again; an admission before the end of maintenance is still refused."""
    _, kid, path = _child_with_worktree(wtenv)
    groups = wtenv.node.groups
    seen, real = [], session_worktrees.remove_if_safe

    def removed(checkout, p):
        out = real(checkout, p)
        assert not os.path.exists(p), "git removed it"
        seen.append(_admitted_from_another_thread(groups, p))
        return out
    monkeypatch.setattr(session_worktrees, "remove_if_safe", removed)
    assert wtenv.human.post(f"/api/hosted-sessions/{kid}/close").status_code == 200
    tick(wtenv, times=3)
    assert seen == [{"start": (False, None), "provisional": False, "blocked": True}], seen
    assert groups.maintaining == {}


def test_r1_a_failing_removal_ends_its_reservation(wtenv, monkeypatch):
    _, kid, path = _child_with_worktree(wtenv)

    def broken(checkout, p):
        raise OSError("disk")
    monkeypatch.setattr(session_worktrees, "remove_if_safe", broken)
    assert wtenv.human.post(f"/api/hosted-sessions/{kid}/close").status_code == 200
    tick(wtenv, times=3)
    assert os.path.isdir(path) and wtenv.node.groups.state((WORKTREE_TOKEN, kid)) is None


def test_r1_nothing_is_made_where_the_registry_holds_a_launch_whose_checkout_was_deleted(wtenv):
    """Creation is maintenance too: a worktree path whose directory is gone but whose launch is still held (recorded at
    that path) is refused, never made again under the held launch."""
    _, kid, path = _child_with_worktree(wtenv)
    node, r = _restart_holding(wtenv, path)
    git(wtenv.work, "worktree", "remove", "--force", path)        # (deleted behind the node's back)
    assert not os.path.exists(path)
    with pytest.raises(Exception) as e:
        node.sessions._ensure_worktree(str(wtenv.work), kid, path)
    assert WORKTREE_HELD in str(e.value) and not os.path.exists(path)
    assert node.groups.state((WORKTREE_TOKEN, kid)) is None


def test_r1_the_reservation_refuses_any_entry_at_or_around_the_directory(tmp_path):
    g = node_groups.Groups()
    wt = tmp_path / "wt"
    (wt / "sub").mkdir(parents=True)
    assert g.reserve_maintenance(str(wt), ("worktree", "a"))
    assert g.start(str(wt), ("run", "1"), lambda: 1) == (False, None), "fenced while reserved"
    assert not g.reserve_maintenance(str(wt), ("worktree", "b"))
    g.end_maintenance(("worktree", "a"))
    assert g.entries == {}
    assert g.start(str(wt / "sub"), ("run", "2"), lambda: 1)[0]     # a live process INSIDE the worktree
    assert not g.reserve_maintenance(str(wt), ("worktree", "c"))
    g2 = node_groups.Groups()
    assert g2.start(str(wt), ("run", "3"), lambda: 1)[0]            # a live one AT it
    assert not g2.reserve_maintenance(str(wt), ("worktree", "d"))
    g3 = node_groups.Groups()
    g3.close_admission("x")
    assert not g3.reserve_maintenance(str(wt), ("worktree", "e"))
    # the same directory under another spelling (a symlink to it): only its identity says it is the same one
    alias = tmp_path / "alias"
    alias.symlink_to(wt)
    g4 = node_groups.Groups()
    assert g4.start(str(alias), ("run", "4"), lambda: 1)[0]
    assert not g4.reserve_maintenance(str(wt), ("worktree", "f")), "refused by the directory's identity"
    # (Sol's review of 65ffc8a, finding 1) an admission that looked before a maintenance began (its path not resolved:
    # None), or whose path could not be resolved (""), is refused this once, never let past it unseen
    g5 = node_groups.Groups()
    other = tmp_path / "unrelated"
    other.mkdir()
    assert g5.reserve_maintenance(str(wt), ("worktree", "g"))
    for unseen in (None, ""):
        g5._resolved = lambda cwd, v=unseen: v
        assert g5.start(str(other), ("run", "5"), lambda: 1) == (False, None), unseen
        assert g5.blocked(str(other)), unseen
    del g5._resolved
    assert g5.start(str(other), ("run", "6"), lambda: 1)[0], "resolved, and not under the maintenance: admitted"
