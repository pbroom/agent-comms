"""Delivery D2b, Part 0: the report journal's follow-ups from D2a's independent review and the Codex review bot
(DESIGN_NOTES_DELIVERY.md, "Delivery D2b", Part 0). Real files in a fresh temporary directory."""
from __future__ import annotations

import json
import os

import pytest

from agent_comms import report_journal as rj

from test_report_journal import A, B, applied, body, clock, ev, file_of, gates, opened, root, take  # noqa: F401


def rewrite(root, sid, change) -> None:
    """Change a session's committed file as damage would (its JSON edited, the line whole)."""
    rec = json.loads(open(file_of(root, sid)).read())
    change(rec)
    with open(file_of(root, sid), "w") as f:
        f.write(json.dumps(rec) + "\n")


# ------------------------------------------------------------ F3: the open never fails on one entry or a sync


def test_an_entry_that_cannot_be_removed_or_a_failed_sync_at_restore_never_fails_the_open(root, clock, monkeypatch):
    """(Part 0, F3) Restore finds two temporary entries a dead process left: one cannot be unlinked, and the
    directory sync after the other's removal fails. The open succeeds and restores the sessions; the entry left holds
    a slot, and both debts are shown by `view` until `repair` pays them."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    for sid in ("left-behind", "removable"):
        with open(os.path.join(root, f"{rj._name(sid)}.json.tmp"), "w") as f:
            f.write('{"v":1')
    real_unlink, real_sync = os.unlink, rj._sync_dir

    def unlink(path, *a, **kw):
        if str(path).endswith(f"{rj._name('left-behind')}.json.tmp"):
            raise OSError(1, "not permitted")
        return real_unlink(path, *a, **kw)

    def sync(path):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(rj.os, "unlink", unlink)
    monkeypatch.setattr(rj, "_sync_dir", sync)
    j2 = opened(root, clock)
    v = j2.view()
    assert [r["session_id"] for r in v["sessions"]] == [A]
    assert v["sync_owed"] is True and v["temporary_left"] == 1 and v["torn_dropped"] == 1
    assert j2.repair() is False
    monkeypatch.setattr(rj.os, "unlink", real_unlink)
    monkeypatch.setattr(rj, "_sync_dir", real_sync)
    assert j2.repair() is True
    v = j2.view()
    assert v["sync_owed"] is False and v["temporary_left"] == 0
    assert [f for f in os.listdir(root) if f.endswith(".tmp")] == []


def test_a_restored_file_open_to_others_is_made_private_again(root, clock):
    """(Part 0, F5) A session file found with group or other bits (a copy, a restore from backup) is read and made
    0600 again; the session is restored whole."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    os.chmod(file_of(root, A), 0o644)
    j2 = opened(root, clock)
    assert [r["session_id"] for r in j2.view()["sessions"]] == [A]
    assert os.stat(file_of(root, A)).st_mode & 0o777 == 0o600


def test_an_event_that_is_not_json_is_a_value_error_and_nothing_is_stored(root, clock):
    """(Part 0, F5) The commit contract names one error for a bad event: something not serialisable (a set, an
    object) or not finite is a ValueError, never a TypeError, and nothing of the call is stored."""
    j = opened(root, clock)
    for bad in (ev(1) | {"meta": {"s": {1, 2}}}, ev(1) | {"meta": {"o": object()}}, ev(1) | {"ok": float("nan")}):
        with pytest.raises(ValueError):
            j.commit(A, [(1, 1, ev(1)), (1, 2, bad)])
    assert j.view()["sessions"] == []


def test_next_due_says_nothing_is_due_while_the_hub_takes_no_ids(root, clock):
    """(Part 0, F5) `next_due` follows `claim`: while the hub takes no report ids, nothing is claimed, so nothing is
    due (the sender is not woken for nothing)."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    assert j.next_due() == clock.t and j.next_due(status_due=[B]) == clock.t
    assert j.next_due(takes_ids=False) is None and j.claim(10, takes_ids=False) == []


def test_the_view_counts_the_diagnostics_eviction_dropped(root, clock, monkeypatch):
    """(Part 0, F5) A session holding diagnostics only, evicted to make room, leaves a count behind in the view."""
    monkeypatch.setattr(rj, "SESSIONS_MAX", 1)
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    j.record(a, 200, applied(a, [{"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}]))
    assert j.view()["diagnostics_evicted"] == 0
    j.commit(B, [(1, 1, ev(1))])
    v = j.view()
    assert [r["session_id"] for r in v["sessions"]] == [B] and v["diagnostics_evicted"] == 1


# ------------------------------------------------------------ F1: forgetting, on authoritative evidence only


def test_a_session_the_hub_does_not_know_is_forgotten_keeping_what_was_dropped_for_a_person(root, clock,
                                                                                            monkeypatch):
    """(Part 0, F1; Sol's plan check, item 3) A's report is answered 404 (the hub does not know the session) and
    quarantined; a later event waits behind it. `forget` with that evidence drops the work and keeps one diagnostic
    naming the report and each dropped event (kind, message) with the disposition; the session then holds
    diagnostics only, and at the cap it is the one evicted for a new session (counted)."""
    monkeypatch.setattr(rj, "SESSIONS_MAX", 2)
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    assert j.record(a, 404).kind == rj.QUARANTINED
    j.commit(A, [(1, 2, ev(2) | {"kind": "ended"})])
    assert j.forget(A, rj.UNKNOWN_SESSION) == 2, "the number of events dropped (second review, finding 3)"
    [row] = opened(root, clock).view()["sessions"]
    assert row["events"] == 0 and "report" not in row
    [d] = row["ignored"]
    assert d["outcome"] == "forgotten" and d["report_id"] == a.report_id
    assert [(i["kind"], i["message"]) for i in d["items"]] == [("turn_ended", 1), ("ended", 2)]
    assert {i["why"] for i in d["items"]} == {rj.FORGOTTEN_WHY}
    j.commit(B, [(1, 1, ev(1))])
    j.commit("sess-c", [(1, 1, ev(1))])
    v = j.view()
    assert sorted(r["session_id"] for r in v["sessions"]) == [B, "sess-c"] and v["diagnostics_evicted"] == 1


@pytest.mark.parametrize("state", ["waiting", "quarantined for 409", "expired", "claimed", "unknown"])
def test_nothing_is_forgotten_without_the_hubs_404(root, clock, state):
    """(Part 0, F1; Sol's plan check, item 3) Without the hub's 404 for the session there is no forgetting: not for
    work still waiting (an omission from a listing is no evidence), not for another refusal, not for expired work,
    not while the session is claimed (serialised with the sender), and not for a session the journal does not
    hold. Nothing changes."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    if state != "waiting" and state != "unknown":
        a = take(j, A)
        if state == "quarantined for 409":
            j.record(a, 409)
        elif state == "expired":
            j.record(a, None)
            clock.advance(rj.RETRY_FOR_SECONDS)
        elif state == "claimed":
            j.record(a, 404)                        # (the evidence is there, but a sender holds the session)
            j._claims[rj._name(A)] = [999, None]
    before = open(file_of(root, A)).read()
    assert j.forget("sess-zz" if state == "unknown" else A, rj.UNKNOWN_SESSION) is None
    assert open(file_of(root, A)).read() == before
    with pytest.raises(ValueError):
        j.forget(A, "the listing omits it")


def test_a_refusal_the_caller_says_is_not_the_hubs_is_retried_never_quarantined(root, clock):
    """(D2b review, finding 6) `record(..., transient=True)`: a 404 that is not the hub's word is a failed call
    (retried, in doubt), never a quarantine, so nothing can be forgotten on it; its history keeps the status."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    d = j.record(a, 404, None, transient=True)
    assert d.kind == rj.RETRY
    [row] = j.view()["sessions"]
    assert row["report"]["quarantined"] is None and row["report"]["history"][-1]["what"] == "404"
    assert j.forget(A, rj.UNKNOWN_SESSION) is None


# ------------------------------------------------------------ F2: the 24-hour cutoff, retention apart from retry


def test_an_outage_stops_automatic_sending_at_24_hours_by_age_never_by_the_try_count(root, clock, monkeypatch):
    """(Part 0, F2; Sol's plan check, item 1) The hub is unreachable for a weekend. The report is sent at every due
    time (every send fails), the waits capped at RETRY_MAX_SECONDS with their jitter: by 24 hours it has made fewer
    than RETRY_TRIES_MAX tries, so it is the AGE that stops automatic sending, never the count. It is then expired,
    not refused: kept whole (its events and bytes), shown, never offered again, and a person can discard it."""
    monkeypatch.setattr(rj, "_fullsync", lambda fd: None)       # (thousands of writes: their syncs are not the pin)
    monkeypatch.setattr(rj, "_sync_dir", lambda path: None)
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    a = take(j, A)
    start = clock.t
    while True:
        assert j.record(a, None).kind == rj.RETRY
        due = j.next_due()
        if due is None:
            break
        clock.t = due
        [c] = j.claim(10)
        a = j.resend(c)
        if a is None:
            break
    clock.t = start + 3 * 24 * 3600                                 # (the weekend)
    [row] = j.view()["sessions"]
    assert row["report"]["tries"] < rj.RETRY_TRIES_MAX
    assert "24 hours" in row["report"]["expired"]["reason"] and row["report"]["quarantined"] is None
    assert row["events"] == 1 and j.claim(10) == [] and j.next_due() is None
    assert j.discard(A, row["report"]["report_id"])


# ------------------------------------------------------------ F4: every part of a file validated at restore


@pytest.mark.parametrize("damage", ["a history entry that is not an object", "a history entry without its time",
                                    "a key that is not a key, with no event behind it", "more keys than events",
                                    "a diagnostic item that is not an object", "a diagnostic with a field it never has"])
def test_a_malformed_part_of_a_file_damages_only_its_session_and_the_view_never_raises(root, clock, damage):
    """(Part 0, F4; the Codex review bot on #136) Each part `view` and the sender read is validated when the file
    is restored: a malformed one marks only ITS session damaged (refused, listed), the other session is restored
    whole, and `view` returns."""
    j = opened(root, clock)
    j.commit(A, [(1, 1, ev(1))])
    j.commit(B, [(1, 1, ev(1))])
    a = take(j, A)
    j.record(a, None)
    b = take(j, B)
    j.record(b, 200, applied(b, [{"index": 0, "kind": "turn_ended", "message": 1, "why": "settled"}]))

    def change(rec):
        if damage == "a history entry that is not an object":
            rec["attempt"]["history"].append(["no answer"])
        elif damage == "a history entry without its time":
            rec["attempt"]["history"][0].pop("at")
        elif damage == "a key that is not a key, with no event behind it":
            # (the one shape the earlier checks let through: the bytes still name one event, so only the key's own
            # validation sees it)
            rec["attempt"]["keys"], rec["events"] = [{"not": "a key"}], []
        elif damage == "more keys than events":
            rec["attempt"]["keys"].append([rec["events"][0]["key"][0], 1, 2])
        elif damage == "a diagnostic item that is not an object":
            rec["diag"][0]["ignored"].append("settled")
        else:
            rec["diag"][0]["extra"] = 1
    rewrite(root, A if "diagnostic" not in damage else B, change)
    j2 = opened(root, clock)
    v = j2.view()
    bad, good = (A, B) if "diagnostic" not in damage else (B, A)
    assert [d["file"] for d in v["damaged"]] == [f"{rj._name(bad)}.json"]
    assert [r["session_id"] for r in v["sessions"]] == [good]
    with pytest.raises(rj.SessionBlocked):
        j2.commit(bad, [(2, 1, ev(2))])
