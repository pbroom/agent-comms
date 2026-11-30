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


# ------------------------------------------------------------ F4: every part of a file validated at restore


@pytest.mark.parametrize("damage", ["a history entry that is not an object", "a history entry without its time",
                                    "an extra attempt key that is not a key", "more keys than events",
                                    "a diagnostic item that is not an object", "a diagnostic without its count"])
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
        elif damage == "an extra attempt key that is not a key":
            rec["attempt"]["keys"].append({"not": "a key"})
        elif damage == "more keys than events":
            rec["attempt"]["keys"].append([rec["events"][0]["key"][0], 1, 2])
        elif damage == "a diagnostic item that is not an object":
            rec["diag"][0]["ignored"].append("settled")
        else:
            rec["diag"][0].pop("more")
    rewrite(root, A if "diagnostic" not in damage else B, change)
    j2 = opened(root, clock)
    v = j2.view()
    bad, good = (A, B) if "diagnostic" not in damage else (B, A)
    assert [d["file"] for d in v["damaged"]] == [f"{rj._name(bad)}.json"]
    assert [r["session_id"] for r in v["sessions"]] == [good]
    with pytest.raises(rj.SessionBlocked):
        j2.commit(bad, [(2, 1, ev(2))])
