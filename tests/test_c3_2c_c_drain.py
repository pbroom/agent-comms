"""Ownership C3-2c-c part 1: the fail-closed drain checks run before a downgrade (`board drain-check hub|node`,
agent_comms/drain.py). DESIGN_NOTES "Ownership C3-2c-c part 1". "yes" (exit 0) only when nothing of a supervised attempt
is left; "no" (exit 1) lists it by its ids; "unknown" (exit 3) for anything that cannot be read or parsed. Both read
only. Hub state is made by the real dispatcher through its seam; node state through the journal's and the outbox's own
writers, as a seam-set node writes them; main-made state by main's code paths (and main's database fixture)."""
from __future__ import annotations

import ast
import fcntl
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from agent_comms import cli, db, drain, nodes, run_outbox, shimjournal, supervisor_state
from agent_comms.run_outbox import Outbox

from test_c3_2c_b_3_hub import B, drec, published, release, request_state  # noqa: F401
from test_dispatch import new_dispatcher
from test_c3_2c_b_foundations import A1, L1, dispo, record
from test_nodes import nenv  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
MAIN_DB = ROOT / "tests" / "fixtures" / "c3_2c_b_3_forward" / "main.sqlite3"


def tree(d: Path) -> dict:
    """Every file and directory under `d`: its mode, size, modification time and bytes (what a write would change)."""
    out = {}
    for p in sorted(Path(d).rglob("*")):
        st = os.lstat(p)
        data = p.read_bytes() if p.is_file() and st.st_mode & 0o400 else None
        out[str(p.relative_to(d))] = (st.st_mode, st.st_size, st.st_mtime_ns, data)
    return out


def cli_answer(monkeypatch, capsys, *args: str) -> tuple[int, dict]:
    try:
        cli.main(["drain-check", *args, "--json"])
        code = 0
    except SystemExit as e:
        code = e.code
    return code, json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------- the hub


def test_c3_2c_c_drain_hub_an_unreleased_attempt_answers_no_until_released_and_settled(nenv):
    """Published supervised through the dispatcher's seam: "no" (its run and attempt) while it is assigned, held, or
    released and not yet settled; "yes" once the dispatcher has settled it."""
    rid, a, _ = published(nenv)
    path = nenv.settings.db_path
    got = drain.hub(path)
    assert got["drained"] == "no" and got["unknown"] == []
    assert got["pending"] == [{"run_id": rid, "attempt": a, "why": "not released (assigned)"}]
    nodes.report(nenv.board, nenv.p["laptop"], rid, "running", attempt=a, disposition="held", reason="a person's")
    assert drain.hub(path)["pending"] == [{"run_id": rid, "attempt": a, "why": "not released (held)"}]
    release(nenv, rid, a)
    assert drain.hub(path)["pending"] == [{"run_id": rid, "attempt": a, "why": "released, not settled"}]
    nenv.d.tick()
    assert drec(nenv, rid)["released_attempt"] == a
    assert drain.hub(path) == {"drained": "yes", "pending": [], "unknown": [], "floor": drain.FLOOR}


@pytest.mark.parametrize("case", ["active-its-hub-record-gone", "settled-without-taking-the-release"])
def test_c3_2c_c_drain_hub_a_supervised_dispatch_record_not_settled_answers_no(nenv, case):
    """A supervised dispatch record still active with the hub's record of the run gone, or one no longer active that
    never took its attempt's release (`released_attempt`: a dispatcher that died mid-settlement), answers no."""
    rid, a, _ = published(nenv)
    if case == "active-its-hub-record-gone":
        with db.write_tx(nenv.board.conn) as c:
            c.execute("DELETE FROM board_state WHERE key = ?", (nodes.RUN_PREFIX + rid,))
        why = "not settled"
    else:
        release(nenv, rid, a)
        nenv.d.running.pop(rid)
        nenv.d._record(drec(nenv, rid) | {"status": "exited"})
        why = "released, settled without its release taken"
    assert drain.hub(nenv.settings.db_path)["pending"] == [{"run_id": rid, "attempt": a, "why": why}]


class Death(BaseException):
    """A dispatcher process dying at that very point."""


def test_c3_2c_c_drain_hub_a_dispatcher_dying_before_its_requests_are_settled_answers_no(nenv, monkeypatch):
    """(Sol's review of 630d2fc, finding 1) The dispatcher writes the settled status with the release taken, then dies
    before settling the run's requests: "no" (its requests not settled), the request still open. The next dispatcher's
    reconciliation settles them and marks it (`requests_settled`): "yes"."""
    rid, a, post_ = published(nenv)
    release(nenv, rid, a)

    def die(*a_, **k):
        raise Death()
    monkeypatch.setattr(nenv.d, "_request_failure", die)
    with pytest.raises(Death):
        nenv.d.tick()
    rec = drec(nenv, rid)
    assert (rec["status"], rec["released_attempt"]) == ("exited", a) and "requests_settled" not in rec
    assert drain.hub(nenv.settings.db_path)["pending"] == [
        {"run_id": rid, "attempt": a, "why": "released, its requests not settled"}]
    nenv.d.release_loop()
    d2 = new_dispatcher(nenv)
    settled, real = [], d2._request_failure
    monkeypatch.setattr(d2, "_request_failure", lambda *a_, **k: settled.append(a_[3]) or real(*a_, **k))
    d2.tick()
    assert settled == [rid], "its request settled by the next dispatcher's reconciliation"
    assert request_state(nenv, post_) in ("blocked", "queued") and drec(nenv, rid)["requests_settled"] == a
    assert drain.hub(nenv.settings.db_path)["drained"] == "yes"


def test_c3_2c_c_drain_hub_a_run_settled_by_a_stopping_dispatcher_is_marked_settled(nenv):
    """A dispatcher stopping settles a released run through `_finish` with no reconciliation after it: `_finish` marks
    its requests settled itself, so the check says "yes" with the dispatcher gone."""
    rid, a, _ = published(nenv)
    release(nenv, rid, a)
    nenv.d.stop_children(sleep=lambda s: nenv.clock.advance(s))
    assert drec(nenv, rid)["requests_settled"] == a
    assert drain.hub(nenv.settings.db_path)["drained"] == "yes"


@pytest.mark.parametrize("case", ["status-missing", "status-unrecognized", "dispatch-names-another-attempt",
                                  "dispatch-record-unmarked", "dispatch-record-missing", "hub-record-unmarked"])
def test_c3_2c_c_drain_hub_contradictory_settlement_evidence_answers_unknown(nenv, case):
    """(Sol's review of 630d2fc, finding 2) A released and settled run (yes), then its evidence made malformed or
    contradictory: a dispatch status missing or not one a settled run has, a dispatch record of another attempt or
    without the mark or missing, a hub record without the mark beside a marked dispatch record. Each is "unknown"."""
    rid, a, _ = published(nenv)
    release(nenv, rid, a)
    nenv.d.tick()
    path = nenv.settings.db_path
    assert drain.hub(path)["drained"] == "yes"
    d, r = drec(nenv, rid), nodes.run(nenv.board, rid)
    with db.write_tx(nenv.board.conn) as c:
        if case == "status-missing":
            nodes._put(c, "dispatch.run." + rid, {k: v for k, v in d.items() if k != "status"}, "t", 0)
        elif case == "status-unrecognized":
            nodes._put(c, "dispatch.run." + rid, d | {"status": "weird"}, "t", 0)
        elif case == "dispatch-names-another-attempt":
            nodes._put(c, "dispatch.run." + rid, d | {"attempt": B, "released_attempt": B, "requests_settled": B},
                       "t", 0)
        elif case == "dispatch-record-unmarked":
            nodes._put(c, "dispatch.run." + rid, {k: v for k, v in d.items() if k != "supervised"}, "t", 0)
        elif case == "dispatch-record-missing":
            c.execute("DELETE FROM board_state WHERE key = ?", ("dispatch.run." + rid,))
        else:       # (the hub record stripped to an ordinary run's shape: the PAIRING is what is contradictory)
            nodes._put(c, nodes.RUN_PREFIX + rid, {k: v for k, v in r.items()
                                                   if k not in ("supervised", "attempt", "disposition")}, "t", 0)
    got = drain.hub(path)
    assert got["drained"] == "unknown" and got["unknown"] and all(rid in u for u in got["unknown"])


# (Sol's approval of 46d9e19) The expected set, written out HERE apart from drain.ORDINARY_STATUSES (whose comment
# names each one's writer), so a status dropped there fails its own case, and one added there fails the set pin below
EXPECTED_ORDINARY_STATUSES = ("starting", "running", "orphaned", "exited", "timeout", "stopped", "gone", "spawn_failed",
                              "preflight_failed", "routed",
                              "unpublished")    # (C3-2c-c part 2: `_launch`, a node no longer ready at publication)


def test_c3_2c_c_drain_the_ordinary_statuses_are_exactly_the_expected_ones():
    assert sorted(drain.ORDINARY_STATUSES) == sorted(EXPECTED_ORDINARY_STATUSES)


@pytest.mark.parametrize("status", EXPECTED_ORDINARY_STATUSES)
def test_c3_2c_c_drain_hub_every_status_an_ordinary_dispatch_record_can_carry_answers_yes(tmp_path, status):
    """(Sol's approval of 07e569d) Each status this build, main and the deployed build write for an ordinary run
    (an independent list: Sol's approval of 46d9e19) leaves an ordinary record ordinary: "yes"."""
    shutil.copyfile(MAIN_DB, tmp_path / "main.sqlite3")
    conn = sqlite3.connect(tmp_path / "main.sqlite3")
    with conn:
        conn.execute("INSERT INTO board_state(key, value, updated_by, updated_at) VALUES (?, ?, 't', 0)",
                     ("dispatch.run.x1", json.dumps({"run_id": "x1", "agent": "grok", "status": status})))
    conn.close()
    assert drain.hub(tmp_path / "main.sqlite3")["drained"] == "yes"


@pytest.mark.parametrize("case", ["node-run-empty", "node-run-without-a-state", "node-run-of-another-key",
                                  "node-run-unmarked-with-an-attempt", "node-run-marked-false-with-an-attempt",
                                  "dispatch-run-empty", "dispatch-run-without-a-status", "dispatch-run-status-empty",
                                  "dispatch-run-status-unrecognized",
                                  "dispatch-run-unmarked-with-an-attempt", "dispatch-run-unmarked-with-a-release"])
def test_c3_2c_c_drain_hub_a_damaged_or_unmarked_owned_record_answers_unknown(nenv, case):
    """(Sol's review of f347dfc, finding 1) An unmarked record is ordinary only in an ordinary run's shape (its own run
    id; on the hub its node and state, at the dispatcher its status) and without a field only a supervised run's records
    carry. A damaged one (`{}`, no state or status, another run's id), or an unmarked one carrying an attempt or a
    release, with no counterpart: "unknown". Ordinary records beside them are untouched."""
    published(nenv, supervised=False)
    nenv.d.tick()
    assert drain.hub(nenv.settings.db_path)["drained"] == "yes"
    ordinary = {"run_id": "x1", "node": "laptop", "state": "ended"}
    key, value = {
        "node-run-empty": ("node.run.x1", {}),
        "node-run-without-a-state": ("node.run.x1", {"run_id": "x1", "node": "laptop"}),
        "node-run-of-another-key": ("node.run.x1", ordinary | {"run_id": "x2"}),
        "node-run-unmarked-with-an-attempt": ("node.run.x1", ordinary | {"attempt": A1}),
        "node-run-marked-false-with-an-attempt": ("node.run.x1", ordinary | {"supervised": False, "attempt": A1}),
        "dispatch-run-empty": ("dispatch.run.x1", {}),
        "dispatch-run-without-a-status": ("dispatch.run.x1", {"run_id": "x1", "agent": "grok"}),
        "dispatch-run-status-empty": ("dispatch.run.x1", {"run_id": "x1", "status": ""}),
        "dispatch-run-status-unrecognized": ("dispatch.run.x1", {"run_id": "x1", "status": "finished-somehow"}),
        "dispatch-run-unmarked-with-an-attempt": ("dispatch.run.x1", {"run_id": "x1", "status": "exited",
                                                                      "attempt": A1}),
        "dispatch-run-unmarked-with-a-release": ("dispatch.run.x1", {"run_id": "x1", "status": "exited",
                                                                     "released_attempt": A1})}[case]
    with db.write_tx(nenv.board.conn) as c:
        nodes._put(c, key, value, "t", 0)
    got = drain.hub(nenv.settings.db_path)
    assert got["drained"] == "unknown" and got["unknown"] == [
        f"record {key} is neither an ordinary run's nor marked supervised"]
    with db.write_tx(nenv.board.conn) as c:
        nodes._put(c, key, ordinary if key.startswith("node.") else {"run_id": "x1", "status": "exited"}, "t", 0)
    assert drain.hub(nenv.settings.db_path)["drained"] == "yes", "(the same record, ordinary: yes)"


def test_c3_2c_c_drain_hub_ordinary_runs_and_a_main_made_database_answer_yes(nenv, tmp_path):
    published(nenv, supervised=False)
    nenv.d.tick()
    assert drain.hub(nenv.settings.db_path)["drained"] == "yes"
    copy = tmp_path / "main.sqlite3"
    shutil.copyfile(MAIN_DB, copy)
    assert drain.hub(copy) == {"drained": "yes", "pending": [], "unknown": [], "floor": drain.FLOOR}


@pytest.mark.parametrize("case", ["node-run-not-json", "node-run-not-an-object", "dispatch-run-not-json",
                                  "supervised-with-an-unusable-attempt", "supervised-dispatch-record-unusable"])
def test_c3_2c_c_drain_hub_a_malformed_record_answers_unknown(nenv, case):
    rid, a, _ = published(nenv, supervised=False)
    nenv.d.tick()
    key, value = {
        "node-run-not-json": ("node.run.x1", "{not json"),
        "node-run-not-an-object": ("node.run.x1", "[1, 2]"),
        "dispatch-run-not-json": ("dispatch.run.x1", "{"),
        "supervised-with-an-unusable-attempt": ("node.run.x1", json.dumps({"supervised": True, "attempt": "XYZ",
                                                                           "state": "ended"})),
        "supervised-dispatch-record-unusable": ("dispatch.run.x1", json.dumps({"supervised": "yes", "attempt": a,
                                                                               "status": "exited"}))}[case]
    with db.write_tx(nenv.board.conn) as c:
        c.execute("INSERT INTO board_state(key, value, updated_by, updated_at) VALUES (?, ?, 't', 0)", (key, value))
    got = drain.hub(nenv.settings.db_path)
    assert got["drained"] == "unknown" and len(got["unknown"]) == 1 and "x1" in got["unknown"][0]


@pytest.mark.parametrize("case", ["missing", "not-a-database", "no-board-state", "a-directory"])
def test_c3_2c_c_drain_hub_an_unreadable_database_answers_unknown(tmp_path, case):
    path = tmp_path / "board.db"
    if case == "not-a-database":
        path.write_bytes(b"this is not sqlite" * 100)
    elif case == "no-board-state":
        sqlite3.connect(path).close()
    elif case == "a-directory":
        path.mkdir()
    before = tree(tmp_path)
    got = drain.hub(path)
    assert got["drained"] == "unknown" and got["pending"] == [] and len(got["unknown"]) == 1
    assert tree(tmp_path) == before, "nothing is created, even for a database that is not there"


@pytest.mark.parametrize("hub_open", [False, True])
def test_c3_2c_c_drain_hub_writes_nothing(nenv, hub_open):
    """The database's files are byte for byte as they were (and no file is created): the hub's connection closed (no
    -wal or -shm left), or open (its -wal unchanged; the -shm is shared memory a reader's read mark lives in)."""
    rid, a, _ = published(nenv)
    if not hub_open:
        nenv.board.conn.close()
    d = nenv.settings.db_path.parent
    before = tree(d)
    for _ in range(2):
        assert drain.hub(nenv.settings.db_path)["drained"] == "no"
    after = tree(d)
    if hub_open:
        before = {k: v for k, v in before.items() if not k.endswith("-shm")}
        after = {k: v for k, v in after.items() if not k.endswith("-shm")}
    assert after == before


def test_c3_2c_c_drain_hub_exit_codes(nenv, monkeypatch, capsys, tmp_path):
    rid, a, _ = published(nenv)
    path = str(nenv.settings.db_path)
    assert cli_answer(monkeypatch, capsys, "hub", "--db", path)[0] == 1
    release(nenv, rid, a)
    nenv.d.tick()
    code, body = cli_answer(monkeypatch, capsys, "hub", "--db", path)
    assert (code, body["drained"]) == (0, "yes")
    assert cli_answer(monkeypatch, capsys, "hub", "--db", str(tmp_path / "nothing-here.db"))[0] == 3
    with pytest.raises(SystemExit) as e:
        cli.main(["drain-check", "hub", "--db", str(tmp_path / "nothing-here.db")])
    assert e.value.code == 3 and "drained: unknown" in capsys.readouterr().out


@pytest.mark.parametrize("side", ["hub-settings", "hub-check", "node-location", "node-check"])
def test_c3_2c_c_drain_a_check_that_cannot_run_exits_3_unknown(monkeypatch, capsys, side):
    """(The independent review of 46d9e19, nit 7a) An exception anywhere in either command, outside drain.* (settings
    that cannot be loaded, the node's default location) or inside it, is "unknown" and exit 3: never 1, never 0. Its
    type is said, never its message."""
    def boom(*a, **k):
        raise ValueError("SECRET-BOOM-TEXT")
    if side == "hub-settings":
        monkeypatch.setattr(cli, "Settings", type("S", (), {"load": staticmethod(boom)}))
    elif side == "hub-check":
        monkeypatch.setattr(drain, "hub", boom)
    elif side == "node-location":
        from agent_comms import node_release
        monkeypatch.setattr(node_release, "log_dir", boom)
    else:
        monkeypatch.setattr(drain, "node", boom)
    with pytest.raises(SystemExit) as e:
        cli.main(["drain-check", side.split("-")[0]])
    out = capsys.readouterr().out
    assert e.value.code == 3 and "drained: unknown" in out and "ValueError" in out and "SECRET-BOOM-TEXT" not in out
    # (C3-2c-c part 2: the full mutation run found this pin could not tell the two handlers apart) a failure INSIDE the
    # check is answered by `_drain_answer`'s own handler, through its ordinary formatting: the text says the floor, and
    # the JSON answer carries it; `_drain_check`'s outer handler (failures importing, formatting or printing) does not
    assert f"keep the installed version at or after {drain.FLOOR[:12]} (the floor)" in out, out
    with pytest.raises(SystemExit) as e:
        cli.main(["drain-check", side.split("-")[0], "--json"])
    got = json.loads(capsys.readouterr().out)
    assert e.value.code == 3 and got["drained"] == "unknown" and got["floor"] == drain.FLOOR, got
    assert got["unknown"] == ["the check could not run (ValueError)"]


@pytest.mark.parametrize("where", ["import", "format", "print-json"])
def test_c3_2c_c_drain_a_failure_importing_formatting_or_printing_the_answer_exits_3(monkeypatch, capsys, where):
    """(Sol's review of 388f31c) A failure outside the check itself: drain.py that cannot be imported, an answer that
    cannot be formatted, or one that cannot be printed as JSON. Each is "unknown", exit 3, said if it still can be
    (the exception's type only); never "yes" or "no"."""
    import sys
    import agent_comms
    args = ["drain-check", "hub", "--db", "/nonexistent/board.db"]
    if where == "import":
        monkeypatch.delattr(agent_comms, "drain")
        monkeypatch.setitem(sys.modules, "agent_comms.drain", None)
    elif where == "format":
        monkeypatch.setattr(drain, "hub", lambda path: {"drained": "no", "pending": [{"run_id": "r1"}], "unknown": [],
                                                        "floor": drain.FLOOR})
    else:
        monkeypatch.setattr(drain, "hub", lambda path: {"drained": "no", "pending": [], "unknown": [],
                                                        "floor": drain.FLOOR, "odd": {1, 2}})
        args.append("--json")
    with pytest.raises(SystemExit) as e:
        cli.main(args)
    out = capsys.readouterr().out
    assert e.value.code == 3, out
    said = json.loads(out)["drained"] if where == "print-json" else out.split("\n")[0]
    assert said in ("unknown", "drained: unknown"), out


def test_c3_2c_c_drain_hub_a_wal_without_its_shm_changes_only_the_shm(tmp_path):
    """(The independent review of 46d9e19, nit 2) A `-wal` left without its `-shm` (a hub that crashed, a copied
    database): the check reads the WAL (the unreleased attempt only it holds answers "no"), and the database and the
    `-wal` are byte for byte as they were. SQLite may create the `-shm`: that file, and only it, may change."""
    src = tmp_path / "live"
    src.mkdir()
    live = sqlite3.connect(src / "board.db", isolation_level=None)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("CREATE TABLE board_state(key TEXT PRIMARY KEY, value TEXT, updated_by TEXT, updated_at REAL)")
    live.execute("INSERT INTO board_state VALUES (?, ?, 't', 0)",
                 ("node.run.r1", json.dumps({"run_id": "r1", "node": "laptop", "state": "running",
                                             "supervised": True, "attempt": A1})))
    copy = tmp_path / "copy"
    copy.mkdir()
    shutil.copyfile(src / "board.db", copy / "board.db")
    shutil.copyfile(src / "board.db-wal", copy / "board.db-wal")         # (the -shm is not copied)
    live.close()
    before = {k: v for k, v in tree(copy).items()}
    assert set(before) == {"board.db", "board.db-wal"}
    got = drain.hub(copy / "board.db")
    assert got["pending"] == [{"run_id": "r1", "attempt": A1, "why": "not released (running)"}], "the WAL was read"
    after = tree(copy)
    assert {k: after[k] for k in before} == before
    assert set(after) - set(before) <= {"board.db-shm"}


# ---------------------------------------------------------------- the node


def journal(data: Path) -> shimjournal.Journal:
    return shimjournal.journal_for(data)


def outbox(data: Path) -> Outbox:
    return run_outbox.outbox_for(data)


def test_c3_2c_c_drain_node_an_absent_or_session_only_state_answers_yes(tmp_path):
    data = tmp_path / "node-logs"
    assert drain.node(data, environ={})["drained"] == "yes"
    data.mkdir()
    journal(data).commit(record(version=shimjournal.RECORD_VERSION, hub=None, run=None))     # a session's (v2)
    assert drain.node(data, environ={}) == {"drained": "yes", "pending": [], "unknown": [], "floor": drain.FLOOR,
                                            "node_running": False, "read": [os.path.realpath(data)]}


def test_c3_2c_c_drain_node_a_main_made_node_directory_answers_yes(nenv):
    """A node without the seam (main's) that ran an ordinary run: its data directory answers yes."""
    rid, _, _ = published(nenv, supervised=False)
    for _ in range(2):
        nenv.node.tick()
    assert nenv.node_spawner.calls, "the ordinary run started on the node"
    assert drain.node(nenv.node.log_dir, environ={})["drained"] == "yes"


@pytest.mark.parametrize("version", [shimjournal.RUN_RECORD_VERSION, shimjournal.RECORD_VERSION + 2])
def test_c3_2c_c_drain_node_a_runs_launch_record_answers_no(tmp_path, version):
    data = tmp_path / "node-logs"
    hub = A1 if version > shimjournal.RUN_RECORD_VERSION else None
    journal(data).commit(record(version=version, hub=hub))
    got = drain.node(data, environ={})
    assert got["drained"] == "no" and got["unknown"] == []
    assert [(p["launch"], p["run_id"], p["attempt"]) for p in got["pending"]] == [(L1, "r1", hub)]


@pytest.mark.parametrize("phase", ["prepared", "sendable", "sealed", "refused", "voided", "temporary"])
def test_c3_2c_c_drain_node_a_run_outbox_entry_in_any_phase_answers_no(tmp_path, phase):
    data = tmp_path / "node-logs"
    box = outbox(data)
    if phase == "temporary":
        box._make()
        (Path(box.directory) / f"{A1}.json.{'0' * 16}.tmp").write_text("partial")
    else:
        box.prepare(dispo())
        if phase in ("sendable", "sealed", "refused"):
            box._sendable(A1)
        if phase == "sealed":
            box.seal(A1, None, None)
        if phase == "refused":
            box.refused(A1, 409)
        if phase == "voided":
            box.void(A1)
    got = drain.node(data, environ={})
    assert got["drained"] == "no" and got["unknown"] == [] and len(got["pending"]) == 1
    assert got["pending"][0]["attempt"] == A1


@pytest.mark.parametrize("case", ["journal-entry-garbage", "journal-entry-future-version", "journal-open-to-others",
                                  "journal-unreadable", "outbox-entry-garbage", "outbox-unreadable",
                                  "outbox-open-to-others"])
def test_c3_2c_c_drain_node_unreadable_state_answers_unknown(tmp_path, case):
    data = tmp_path / "node-logs"
    j, box = journal(data), outbox(data)
    j.make()
    box._make()
    if case == "journal-entry-garbage":
        (Path(j.directory) / f"{L1}.json").write_text("{\n")
    elif case == "journal-entry-future-version":
        rec = record().to_json() | {"v": 9}
        (Path(j.directory) / f"{L1}.json").write_text(json.dumps(rec) + "\n")
    elif case == "journal-open-to-others":
        os.chmod(j.directory, 0o755)
    elif case == "journal-unreadable":
        os.chmod(j.directory, 0o000)
    elif case == "outbox-entry-garbage":
        (Path(box.directory) / f"{A1}.json").write_text("nope\n")
    elif case == "outbox-unreadable":
        os.chmod(box.directory, 0o000)
    else:
        os.chmod(box.directory, 0o755)
    try:
        got = drain.node(data, environ={})
    finally:
        os.chmod(j.directory, 0o700)
        os.chmod(box.directory, 0o700)
    assert got["drained"] == "unknown" and got["unknown"]


@pytest.mark.parametrize("case", ["relative-location", "records-left-at-the-data-directory"])
def test_c3_2c_c_drain_node_a_state_with_no_single_location_answers_unknown(tmp_path, case):
    data = tmp_path / "node-logs"
    if case == "relative-location":
        environ = {supervisor_state.ENV: "relative/place"}
    else:
        journal(data).commit(record())
        environ = {supervisor_state.ENV: str(tmp_path / "elsewhere")}
    got = drain.node(data, environ=environ)
    assert got["drained"] == "unknown" and "no single location" in got["unknown"][0]


@pytest.mark.parametrize("reader_says", ["absent-but-the-name-is-there", "a-relative-root"])
def test_c3_2c_c_drain_node_keeps_its_own_pointer_checks_whatever_the_reader_says(tmp_path, monkeypatch, reader_says):
    """(Defense in depth, kept after C3-2c-c part 2's f13b081 made `supervisor_state._pointer` answer "" for a link and
    for a relative root, which left the drain check's own two pointer guards unreachable through the real reader) The
    drain check judges what the reader gives it: a reader that says "no pointer" while something is at the pointer's
    name (Sol's review of 403c370), or one that returns a relative root (Sol's review of 388f31c), is "unknown", never
    "yes"; each guard decides it, stubbed reader or not."""
    data = tmp_path / "node-logs"
    data.mkdir()
    pointer = data / supervisor_state.POINTER_FILE
    if reader_says == "absent-but-the-name-is-there":
        pointer.write_text("{}")
        monkeypatch.setattr(supervisor_state, "_pointer", lambda d: None)
    else:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "rel" / "x").mkdir(parents=True)        # (there and empty: only the absolute-path rule refuses it)
        pointer.write_text(json.dumps({"root": "rel/x"}))
        monkeypatch.setattr(supervisor_state, "_pointer", lambda d: "rel/x")
    got = drain.node(data, environ={})
    assert got["drained"] == "unknown", got
    assert any("unreadable, malformed or not absolute" in u for u in got["unknown"]), got


@pytest.mark.parametrize("case", ["outbox-entry-only-there", "root-there-and-empty", "root-missing", "root-unreadable",
                                  "pointer-not-json", "pointer-root-not-text",
                                  "root-missing-with-the-variable-set-to-it", "pointer-relative",
                                  "pointer-a-dangling-link"])
def test_c3_2c_c_drain_node_the_root_its_pointer_names_is_read_too(tmp_path, monkeypatch, case):
    """(The independent review of 46d9e19, should 1; the orchestrator's ruling) A node last ran with an external root X
    (its data directory's pointer names X), and the check runs WITHOUT the variable: X is read too and said.
    - X holds a run outbox entry and no journal record (the reviewer's case): "no".
    - X there and empty: "yes" (a node that never ran supervised there).
    - X missing or unreadable, or the pointer unreadable or malformed: "unknown" (X cannot be shown empty).
    (Sol's review of 388f31c) Every pointer is validated, also when the variable names the same root: X missing then
    (an unmounted volume) is "unknown"; and a pointer whose root is relative is malformed, "unknown", even where a
    directory of that relative name exists and is empty."""
    data, ext = tmp_path / "node-logs", tmp_path / "ext"
    data.mkdir()
    pointer = data / supervisor_state.POINTER_FILE
    pointer.write_text(json.dumps({"root": str(ext)}))
    environ = {}
    if case == "root-missing-with-the-variable-set-to-it":
        environ = {supervisor_state.ENV: str(ext)}
    elif case == "pointer-relative":
        monkeypatch.chdir(tmp_path)
        (tmp_path / "rel" / "x").mkdir(parents=True)
        pointer.write_text(json.dumps({"root": "rel/x"}))
    elif case == "pointer-a-dangling-link":
        # (Sol's review of 403c370) the pointer's name is a link to nothing: a pointer that cannot be read, not absence
        pointer.unlink()
        pointer.symlink_to(tmp_path / "gone.json")
    if case == "outbox-entry-only-there":
        outbox(ext).prepare(dispo())
    elif case in ("root-there-and-empty", "root-unreadable"):
        ext.mkdir()
    elif case == "pointer-not-json":
        pointer.write_text("{not json")
    elif case == "pointer-root-not-text":
        pointer.write_text(json.dumps({"root": 5}))
    if case == "root-unreadable":
        os.chmod(ext, 0o000)
    try:
        got = drain.node(data, environ=environ)
    finally:
        if ext.exists():
            os.chmod(ext, 0o700)
    # (Restated by C3-2c-c part 2, Sol's review of 39ea92c) the reviewer's case, a release left at X with no journal
    # record, is now a move the resolver refuses ("no single location", naming X's run outbox), as a journal record
    # left there always was: "unknown", never "yes"
    want = {"root-there-and-empty": "yes"}.get(case, "unknown")
    assert got["drained"] == want, got
    if case in ("outbox-entry-only-there", "root-there-and-empty", "root-missing", "root-unreadable"):
        assert got["read"] == [os.path.realpath(data), os.path.realpath(ext)]
    if case == "root-missing-with-the-variable-set-to-it":
        # (Sol's review of 9861f0a) also the resolver's refusal now (the same missing root, named by the variable too)
        assert got["read"] == [os.path.realpath(ext), os.path.realpath(data)] and len(got["unknown"]) == 2
        assert any("first check" in u for u in got["unknown"]) and any("no single location" in u
                                                                        for u in got["unknown"])
    if case == "outbox-entry-only-there":
        assert "no single location" in got["unknown"][0] and "run-outbox" in got["unknown"][0], got


@pytest.mark.parametrize("case", ["root-deleted", "pointer-a-dangling-link"])
def test_c3_2c_c_2_p0_c_a_stale_pointer_says_what_clears_it_and_removing_it_does(tmp_path, case):
    """(C3-2c-c part 2, Part 0 c) A pointer left naming a root that was deleted (or a pointer that cannot be read)
    answers "unknown" for good: the answer says what to check first and that removing the pointer file clears it; the
    check itself writes nothing; once the pointer is removed (a person's act) it answers "yes"."""
    data, ext = tmp_path / "node-logs", tmp_path / "ext"
    data.mkdir()
    pointer = data / supervisor_state.POINTER_FILE
    if case == "root-deleted":
        pointer.write_text(json.dumps({"root": str(ext)}))
    else:
        pointer.symlink_to(tmp_path / "gone.json")
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    got = drain.node(data, environ={})
    # (Sol's review of e245485) a pointed root that is gone is also the resolver's refusal (a second line, naming the
    # same pointer file); the check's own line says what to check first and what clears it
    assert got["drained"] == "unknown" and got["unknown"]
    [said] = [u for u in got["unknown"] if "first check" in u]
    assert "first check that root is not merely unmounted, moved or unreadable" in said
    assert f"removing the pointer file {str(pointer)!r} clears this (this check writes nothing)" in said
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before, "the check wrote nothing"
    pointer.unlink()
    assert drain.node(data, environ={})["drained"] == "yes"


def test_c3_2c_c_drain_node_an_external_root_is_read_where_the_node_reads_it(tmp_path):
    data, ext = tmp_path / "node-logs", tmp_path / "ext"
    data.mkdir()
    outbox(ext).prepare(dispo())
    environ = {supervisor_state.ENV: str(ext)}
    got = drain.node(data, environ=environ)
    assert got["drained"] == "no" and got["read"] == [os.path.realpath(ext), os.path.realpath(data)]
    assert drain.node(data, environ={})["drained"] == "yes", "(at the data directory alone, nothing)"


def test_c3_2c_c_drain_node_writes_nothing_and_says_when_a_node_runs(tmp_path):
    """Records, outbox entries, a temporary file and an unreadable entry: the whole tree is as it was after the check
    (nothing written, swept, repaired or created). A node holding its data directory's lock is said; the answer is
    the same."""
    data = tmp_path / "node-logs"
    journal(data).commit(record())
    box = outbox(data)
    box.prepare(dispo())
    (Path(box.directory) / f"{A1}.json.{'1' * 16}.tmp").write_text("partial")
    before = tree(tmp_path)
    assert drain.node(data, environ={})["drained"] == "no"
    assert tree(tmp_path) == before
    (Path(box.directory) / f"{'e' * 32}.json").write_text("bad\n")
    before = tree(tmp_path)
    got = drain.node(data, environ={})
    assert got["drained"] == "unknown" and got["node_running"] is False
    assert tree(tmp_path) == before
    fd = os.open(data / supervisor_state.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = tree(tmp_path)
        again = drain.node(data, environ={})
        assert again["node_running"] is True and again["drained"] == "unknown" and tree(tmp_path) == before
    finally:
        os.close(fd)


def test_c3_2c_c_drain_node_exit_codes(tmp_path, monkeypatch, capsys):
    data = tmp_path / "node-logs"
    monkeypatch.delenv(supervisor_state.ENV, raising=False)
    assert cli_answer(monkeypatch, capsys, "node", "--data-dir", str(data)) == (0, drain.node(data))
    journal(data).commit(record())
    assert cli_answer(monkeypatch, capsys, "node", "--data-dir", str(data))[0] == 1
    (Path(journal(data).directory) / f"{'d' * 32}.json").write_text("{\n")
    code, body = cli_answer(monkeypatch, capsys, "node", "--data-dir", str(data))
    assert (code, body["drained"]) == (3, "unknown")


def test_c3_2c_c_drain_module_never_writes():
    """Static: drain.py calls no writer (no open for writing, no unlink, rename, mkdir, chmod, sync, and none of the
    outbox's or the journal's mutators), and opens the database read-only only."""
    src = (ROOT / "agent_comms" / "drain.py").read_text()
    called = {ast.unparse(n.func).split(".")[-1] for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)}
    writers = {"open", "unlink", "remove", "replace", "rename", "mkdir", "makedirs", "chmod", "write", "write_text",
               "commit", "prepare", "release", "taken", "seal", "void", "refused", "resume", "reconcile",
               "sweep_temporaries", "_make", "_store", "_sendable", "make", "fsync", "_sync_dir", "take", "publish"}
    assert called & writers == set()
    assert "?mode=ro" in src and src.count("sqlite3.connect(") == 1
