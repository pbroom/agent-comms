"""Ownership C3-2c-b, the INERT foundations (DESIGN_NOTES "Ownership C3-2c-b: the hub owns a supervised run's attempt
(dark)"): the version-4 launch record (the hub's attempt beside the run), the node's durable disposition outbox
(run_outbox.py) and the hub's attempt decisions (run_attempts.py). Nothing here can publish or execute a supervised
assignment: no production code imports the two new modules, and nothing passes a hub attempt to a launch."""
from __future__ import annotations

import ast
import json
import os
import stat
from pathlib import Path

import pytest

from agent_comms import run_attempts, run_outbox, shimjournal, shimlaunch
from agent_comms.run_attempts import HELD, RELEASED, STALE, STOPPING
from agent_comms.run_outbox import PREPARED, REFUSED, SENDABLE, Disposition, Outbox
from agent_comms.shimjournal import Journal, Record

ROOT = Path(__file__).resolve().parents[1]
A1, A2 = "a" * 32, "b" * 32
L1 = "c" * 32
BOOT = "12345678-1234-1234-1234-123456789abc"


def record(lid: str = L1, version: int = shimjournal.HUB_RECORD_VERSION, hub: str | None = A1, run: str = "r1"):
    return Record(launch_id=lid, checkout_key=(1, 2), cwd="/tmp/checkout", boot=BOOT, marker="/tmp/marker",
                  shim_pid=None, shim_start=None, verifiers=None, session=None, version=version, run=run,
                  hub_attempt=hub)


# ---------------------------------------------------------------- inert


NODE_SIDE = {"node.py", "node_runs.py", "shimrestore.py"}   # (C3-2c-b-2) the only modules wired to the outbox
HUB_SIDE = {"nodes.py", "dispatch.py"}      # (C3-2c-b-3) the only modules wired to the hub's attempt decisions
# (C3-2c-c part 1) the read-only drain checks read both sides' state; they change none (tests/test_c3_2c_c_drain.py)
NODE_SIDE |= {"drain.py"}
HUB_SIDE |= {"drain.py"}


def test_c3_2c_b_the_foundations_are_inert_no_production_code_imports_them():
    """(Restated for C3-2c-b-2, ruling 2; and for C3-2c-b-3) run_outbox is imported only by the node-side modules
    (never by the hub's, the dispatcher's or the API's), run_attempts (the hub's decisions) only by the hub-side ones
    (never by the node's), and only node_runs.py passes a hub attempt to a launch (from an assignment the hub
    marked)."""
    found = []
    for path in (ROOT / "agent_comms").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for n in ast.walk(tree):
            names = []
            if isinstance(n, ast.ImportFrom):
                names = [a.name for a in n.names] + [(n.module or "").split(".")[-1]]
            elif isinstance(n, ast.Import):
                names = [a.name.split(".")[-1] for a in n.names]
            if (("run_attempts" in names and path.name not in HUB_SIDE)
                    or ("run_outbox" in names and path.name not in NODE_SIDE)):
                found.append((path.name, n.lineno))
            if (isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] == "launch"
                    and any(k.arg == "hub_attempt" for k in n.keywords) and path.name != "node_runs.py"):
                found.append((path.name, n.lineno, "launch(hub_attempt=)"))
            # (C3-2c-b-2, P0-8) widened: a module named by text (importlib), a launch given `**` keywords (which may
            # carry a hub attempt), and version 4 named outside the two modules that define and write it
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.split(".")[-1] in (
                    "run_outbox", "run_attempts") and not (
                    # (C3-2c-c part 2) "run_attempts" is also the WIRE name of the run-attempt capability and of the
                    # fetch's protocol: the node sends it (node.py), the hub keeps it (nodes.py); exactly that text
                    n.value == "run_attempts" and path.name in ("node.py", "nodes.py")):
                found.append((path.name, n.lineno, "by text"))
            if (isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] == "launch"
                    and any(k.arg is None for k in n.keywords)):
                found.append((path.name, n.lineno, "launch(**kw)"))
            if ((isinstance(n, ast.Name) and n.id == "HUB_RECORD_VERSION")
                    or (isinstance(n, ast.Attribute) and n.attr == "HUB_RECORD_VERSION")) \
                    and path.name not in ("shimjournal.py", "shimlaunch.py"):
                found.append((path.name, n.lineno, "HUB_RECORD_VERSION"))
    assert found == [], found


# ---------------------------------------------------------------- the version-4 record


def test_c3_2c_b_a_version_4_record_keeps_the_hubs_attempt_apart_from_the_launch(tmp_path):
    """(B4) The hub's attempt is kept beside the run, apart from the launch id (the local launch, its fence and its
    proof); it survives the journal's commit and load whole."""
    j = Journal(tmp_path / "shim-journal")
    rec = record()
    j.commit(rec)
    (got,) = j.load()
    assert got == rec and got.hub_attempt == A1 and got.launch_id == L1 and got.run == "r1"
    assert got.to_json()["run"] == {"run_id": "r1", "attempt": L1, "hub_attempt": A1}
    assert got.to_json()["v"] == 4


def test_c3_2c_b_a_version_3_record_still_loads_and_never_carries_a_hub_attempt(tmp_path):
    """(B4) A record written by 2c-a (version 3) loads as it did, and is never taken as carrying a hub attempt."""
    j = Journal(tmp_path / "shim-journal")
    rec = record(version=shimjournal.RUN_RECORD_VERSION, hub=None)
    j.commit(rec)
    (got,) = j.load()
    assert got.version == 3 and got.hub_attempt is None
    assert got.to_json()["run"] == {"run_id": "r1", "attempt": L1}


@pytest.mark.parametrize("change", ["v3-with-hub-attempt", "v4-without", "v4-malformed", "v4-uppercase"])
def test_c3_2c_b_a_malformed_hub_attempt_is_refused(change):
    rec = record().to_json()
    if change == "v3-with-hub-attempt":
        rec["v"] = 3
    elif change == "v4-without":
        del rec["run"]["hub_attempt"]
    elif change == "v4-malformed":
        rec["run"]["hub_attempt"] = "not-hex"
    else:
        rec["run"]["hub_attempt"] = A1.upper()
    with pytest.raises(ValueError):
        shimjournal._from_json(rec, f"{L1}.json")


@pytest.mark.parametrize("kw", [{"hub_attempt": A1}, {"hub_attempt": "x" * 32, "run": "r1"}])
def test_c3_2c_b_a_launch_refuses_a_hub_attempt_without_a_run_or_malformed(tmp_path, kw):
    """(B6, fail closed) A hub attempt is a run's and well-formed, else the launch refuses before anything is done."""
    (tmp_path / "work").mkdir()
    with pytest.raises(ValueError):
        shimlaunch.launch(groups=None, journal=Journal(tmp_path / "j"), owners=shimlaunch.Owners(),
                          marker_dir=str(tmp_path / "m"), cwd=str(tmp_path / "work"), argv=["true"], env={},
                          kill_grace=1, log=str(tmp_path / "l"), stderr_log=str(tmp_path / "e"), **kw)
    assert not (tmp_path / "j").exists() and not (tmp_path / "m").exists()


# ---------------------------------------------------------------- the outbox


def dispo(**kw) -> Disposition:
    return Disposition(**({"run_id": "r1", "hub_attempt": A1, "launch_id": L1, "exit_code": 3, "go": True} | kw))


def ready(box: Outbox, **kw) -> Disposition:
    """(C3-2c-b-2, P0-2: `sendable` is private) made sendable the one public way: `release` with the acknowledgment."""
    return box.release(dispo(**kw), lambda: run_outbox.RECORD_REMOVED)


def test_c3_2c_b_the_outbox_is_private_and_each_step_durable(tmp_path):
    """(B7) A private directory (0700), entries 0600; prepare, sendable, taken: each returns only once durable, and
    `taken` removes the entry."""
    box = Outbox(tmp_path / "run-outbox")
    d = box.prepare(dispo())
    assert d.phase == PREPARED
    assert stat.S_IMODE(os.stat(box.directory).st_mode) == 0o700
    path = Path(box.directory) / f"{A1}.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert json.loads(path.read_text())["phase"] == PREPARED
    assert Outbox(box.directory).get(A1) == d       # (another process sees it: on disk)
    s = ready(box)
    assert s.phase == SENDABLE and Outbox(box.directory).get(A1).phase == SENDABLE
    box.taken(A1)
    assert box.get(A1) is None and box.load() == ([], [])


def test_c3_2c_b_a_prepared_disposition_is_never_sent_nor_taken(tmp_path):
    """(B8) Prepared is not sendable: `taken` refuses it (it was never sent), and `sendable` is the only way on."""
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    with pytest.raises(ValueError):
        box.taken(A1)
    assert box.get(A1).phase == PREPARED


def test_c3_2c_b_prepare_is_idempotent_and_never_regresses(tmp_path):
    """(B9) Prepared again (the proof worker retried after a crash): the entry stays; a sendable one is never put back
    to prepared; another launch's disposition for the same hub attempt is refused."""
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    ready(box)
    assert box.prepare(dispo(exit_code=9)).phase == SENDABLE and box.get(A1).exit_code == 3
    with pytest.raises(run_outbox.Collision) as got:
        box.prepare(dispo(launch_id="d" * 32))
    # (The independent review of 6ba07fa, ruling 1d) a collision names both launches and the attempt, ids only
    assert (got.value.hub_attempt, got.value.kept_launch, got.value.launch) == (A1, L1, "d" * 32)
    assert box.get(A1).launch_id == L1 and box.get(A1).phase == SENDABLE


@pytest.mark.parametrize("where", ["before-the-removal", "after-the-removal", "unlink-then-failed-sync",
                                   "after-the-hubs-commit-before-its-ack"])
def test_c3_2c_b_a_restart_resumes_from_either_side_of_the_records_removal(tmp_path, monkeypatch, where):
    """(B8, item 4) The node dies at each point of the release and starts again (new objects over the same files):
    - before the record's removal: the record is still there, the disposition stays PREPARED (never sent);
    - after the removal: the disposition becomes SENDABLE at the restart;
    - after an unlink whose directory sync failed: the restart syncs the directory first, then SENDABLE; a sync that
      fails again leaves it PREPARED;
    - after the hub's commit but before its acknowledgement: still SENDABLE, its report the same bytes."""
    j = Journal(tmp_path / "shim-journal")
    j.commit(record())
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    if where == "after-the-removal":
        j.remove(L1)
    elif where == "unlink-then-failed-sync":
        real = shimjournal._sync_dir
        monkeypatch.setattr(shimjournal, "_sync_dir", lambda p: (_ for _ in ()).throw(OSError(5, "sync")))
        with pytest.raises(shimjournal.SyncFailed):
            j.remove(L1)
        assert Outbox(box.directory).reconcile(Journal(j.directory))[0][0].phase == PREPARED, "the sync failed again"
        monkeypatch.setattr(shimjournal, "_sync_dir", real)
    elif where == "after-the-hubs-commit-before-its-ack":
        j.remove(L1)
        sent = ready(box).report()
    (d,), problems = Outbox(box.directory).reconcile(Journal(j.directory))
    assert problems == []
    if where == "before-the-removal":
        assert d.phase == PREPARED and Journal(j.directory).get(L1) is not None
    else:
        assert d.phase == SENDABLE and Journal(j.directory).get(L1) is None
    if where == "after-the-hubs-commit-before-its-ack":
        assert d.report() == sent
    assert d.report() == {"state": "ended", "attempt": A1, "disposition": RELEASED, "exit_code": 3, "go": True,
                          "released_by": "proof"}


def test_c3_2c_b_a_skipped_attempt_stays_prepared_through_reconcile_and_resume(tmp_path):
    """(Sol's check of 72ec6de) An attempt the caller skips (another launch of it is restored and held) stays PREPARED
    though its own record is absent, at the start's reconcile and at any resume; unskipped, it is resumed."""
    j = Journal(tmp_path / "shim-journal")
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())        # (its own record absent)
    (d,), _ = box.reconcile(j, skip={A1})
    assert d.phase == PREPARED
    (d,), _ = box.resume(j, skip={A1})
    assert d.phase == PREPARED
    # (Sol's check of 0aa3bdf) an empty `only` at the start (the journal not restored whole) promotes nothing either
    (d,), _ = box.reconcile(j, only=frozenset())
    assert d.phase == PREPARED
    (d,), _ = box.resume(j)
    assert d.phase == SENDABLE


def test_c3_2c_b_a_permanently_refused_disposition_stays_visible(tmp_path):
    """(B9) The hub refuses a disposition for good: it is kept, REFUSED with the status, visible in `load`, and never
    sendable again; never dropped silently."""
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    ready(box)
    box.refused(A1, 404)
    (d,), problems = Outbox(box.directory).load()
    assert d.phase == REFUSED and d.refused_status == 404 and problems == []


def test_c3_2c_b_an_unreadable_entry_is_kept_and_said(tmp_path):
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    bad = Path(box.directory) / f"{A2}.json"
    bad.write_text("{not json\n")
    os.chmod(bad, 0o600)
    entries, problems = box.load()
    assert [d.hub_attempt for d in entries] == [A1] and len(problems) == 1 and str(bad) in problems[0]
    assert "not json" not in problems[0] and bad.exists()
    # (The independent review of 6ba07fa, ruling 1b) it still names its attempt, by its file name; a file whose name
    # is not an entry's names none
    assert problems[0].attempt == A2
    other = Path(box.directory) / "notes.json"
    other.write_text("x\n")
    assert sorted((p.attempt or "") for p in box.load()[1]) == ["", A2]


def test_c3_2c_b_a_scan_never_removes_a_temporary_file_and_only_the_start_up_sweep_does(tmp_path, monkeypatch):
    """(Sol's review of 2079517, finding 4) A write in flight (its temporary file present) while the outbox is scanned:
    `load` leaves it alone and does not take it for an entry. Each write has a temporary name of its own. Only the
    start-up reconciliation (`sweep_temporaries`, before any worker) removes a left one."""
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    names = []
    real = os.replace

    def replace(src, dst):
        names.append(os.path.basename(src))
        return real(src, dst)
    monkeypatch.setattr(run_outbox.os, "replace", replace)
    box.prepare(dispo(hub_attempt=A2))
    ready(box, hub_attempt=A2)
    assert len(names) == 2 and len(set(names)) == 2 and all(run_outbox._TMP.fullmatch(n) for n in names)
    in_flight = Path(box.directory) / names[0]
    in_flight.write_text("a write in flight")
    entries, problems = box.load()
    assert in_flight.exists() and problems == [] and {d.hub_attempt for d in entries} == {A1, A2}
    box.reconcile(Journal(tmp_path / "shim-journal"))
    assert not in_flight.exists()


def test_c3_2c_b_a_failed_sync_after_the_rename_blocks_the_records_removal_until_a_sync_succeeds(tmp_path, monkeypatch):
    """(Sol's review of 2079517, finding 1; B8) The prepared entry's rename returns and the directory's sync then fails:
    its existence is not durable. A retry finds the entry and must re-establish durability before it answers: while the
    sync keeps failing, `release` raises and the launch record's removal is never asked; once a sync succeeds, the
    removal runs and the disposition becomes sendable."""
    box = Outbox(tmp_path / "run-outbox")
    box._make()
    failing = [True]
    real = run_outbox._sync_dir

    def sync(path):
        if failing and os.path.abspath(path) == box.directory:
            raise OSError(5, "sync")
        return real(path)
    monkeypatch.setattr(run_outbox, "_sync_dir", sync)
    removals = []

    def remove():
        removals.append(1)
        return run_outbox.RECORD_REMOVED
    for _ in range(2):
        with pytest.raises(OSError):
            box.release(dispo(), remove)
        assert (Path(box.directory) / f"{A1}.json").exists() and removals == []
    failing.clear()
    d = box.release(dispo(), remove)
    assert removals == [1] and d is not None and d.phase == SENDABLE


def test_c3_2c_b_release_keeps_the_order_prepare_remove_sendable(tmp_path):
    """(B8) A removal that does not complete leaves the disposition prepared (never sendable); one that does makes it
    sendable; the entry was prepared and durable before the removal was asked."""
    box = Outbox(tmp_path / "run-outbox")
    seen = []
    assert box.release(dispo(), lambda: seen.append(box.get(A1).phase) or False) is None
    assert seen == [PREPARED] and box.get(A1).phase == PREPARED
    assert box.release(dispo(), lambda: run_outbox.RECORD_REMOVED).phase == SENDABLE


class _Str(str):
    """(C3-2c-b-2, P0-8) A str subclass equal to the acknowledgment: only the exact type is taken."""


@pytest.mark.parametrize("answer", [shimlaunch.KEPT, shimlaunch.REMOVED, shimlaunch.RELEASED, True, 1, "removed",
                                    run_outbox.RECORD_REMOVED.encode(), _Str(run_outbox.RECORD_REMOVED)],
                         ids=["kept", "removed", "released", "true", "one", "text", "bytes", "str-subclass"])
def test_c3_2c_b_only_the_explicit_acknowledgment_of_a_durable_removal_makes_a_disposition_sendable(tmp_path, answer):
    """(Sol's approval of b4136c0, finding 1) `release` takes exactly RECORD_REMOVED as the removal's acknowledgment: any
    other answer, truthy ones included (shimlaunch's KEPT above all: no evidence yet, or the removal failed), leaves the
    disposition PREPARED and never sendable. The caller maps its own outcomes to the acknowledgment (PR 2)."""
    box = Outbox(tmp_path / "run-outbox")
    assert box.release(dispo(), lambda: answer) is None
    assert box.get(A1).phase == PREPARED


def test_c3_2c_b_a_prepared_disposition_is_resumed_after_a_failed_start_up_sync_without_a_restart(tmp_path, monkeypatch):
    """(Sol's approval of b4136c0, finding 3) The start-up reconciliation finds a prepared disposition whose record is
    gone, and the journal directory's sync fails: it stays prepared. Later, in the same process (no restart, no restored
    launch), `resume` retries once the sync works: SENDABLE. It sweeps nothing: a write in flight then is left alone;
    `only` limits it to the attempts the caller names."""
    j = Journal(tmp_path / "shim-journal")
    j.commit(record())
    j.remove(L1)
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    real = shimjournal._sync_dir
    monkeypatch.setattr(shimjournal, "_sync_dir", lambda p: (_ for _ in ()).throw(OSError(5, "sync")))
    (d,), _ = box.reconcile(j)
    assert d.phase == PREPARED
    monkeypatch.setattr(shimjournal, "_sync_dir", real)
    in_flight = Path(box.directory) / f"{A2}.json.{'0' * 16}.tmp"
    in_flight.write_text("a write in flight")
    (d,), _ = box.resume(j, only={A2})
    assert d.phase == PREPARED, "not named: left to its owner"
    (d,), _ = box.resume(j)
    assert d.phase == SENDABLE and box.get(A1).phase == SENDABLE and in_flight.exists()


# ---------------------------------------------------------------- C3-2c-b-2, Part 0 (the review of #150)


def test_c3_2c_b_2_p0_1_a_missing_journal_directory_lets_a_prepared_disposition_become_sendable(tmp_path):
    """(P0-1) The journal's directory does not exist: it holds no record (the node's restore reads it as an empty
    journal; `Journal.remove` as already gone), so `reconcile` and `resume` agree with it: SENDABLE, not prepared for
    good."""
    j = Journal(tmp_path / "shim-journal")
    assert not os.path.lexists(j.directory)
    for call in ("reconcile", "resume"):
        box = Outbox(tmp_path / call / "run-outbox")
        box.prepare(dispo())
        (d,), problems = getattr(box, call)(j)
        assert d.phase == SENDABLE and problems == [], call


def test_c3_2c_b_2_a_journal_directory_that_cannot_be_looked_at_keeps_the_disposition_prepared(tmp_path, monkeypatch):
    """(Sol's review of 7dc7ffd, finding 4) Only a look that says "nothing there" (FileNotFoundError) is absence: a
    lookup that fails otherwise (here: permission) keeps the disposition prepared, never sendable."""
    j = Journal(tmp_path / "shim-journal")
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    real = run_outbox.os.lstat

    def lstat(path, *a, **kw):
        if os.fspath(path) == j.directory:
            raise PermissionError(13, "denied", path)
        return real(path, *a, **kw)
    monkeypatch.setattr(run_outbox.os, "lstat", lstat)
    (d,), _ = box.resume(j)
    assert d.phase == PREPARED


def test_c3_2c_b_2_a_sealed_entry_is_never_changed_and_its_report_is_its_own(tmp_path):
    """(Sol's review of 7dc7ffd, finding 5) Sealing makes a sendable entry's last fields durable once; a second seal
    changes nothing; the report is built from the entry alone (its error and checkout included)."""
    box = Outbox(tmp_path / "run-outbox")
    ready(box)
    c = {"clean": True, "detail": "", "path": "/x"}
    first = box.seal(A1, "node shut down", c)
    again = box.seal(A1, "another", {"clean": False, "detail": "dirty", "path": "/y"})
    assert first.sealed and again == first and Outbox(box.directory).get(A1) == first
    assert first.report()["error"] == "node shut down" and first.report()["checkout"] == c


BOT_PATH = "/" + "/".join(["é" * 55] * 6)       # (the PR bot's: 666 bytes of UTF-8, 6 bytes each escaped)
BIG = "\U0001F600"      # (a character outside the BMP: 12 bytes once escaped, `😀`)


def test_c3_2c_b_2_the_bots_non_ascii_path_is_sealed_sent_and_read_back(tmp_path):
    """(The PR bot's finding on 06af4bf) A 666-byte non-ASCII checkout path: released, then sealed with the checkout
    that repeats it and the final error, read back whole, its report naming that very checkout."""
    box = Outbox(tmp_path / "run-outbox")
    assert box.release(dispo(cwd=BOT_PATH), lambda: run_outbox.RECORD_REMOVED).phase == SENDABLE
    c = {"clean": True, "detail": "", "path": BOT_PATH}
    sealed = box.seal(A1, "node shut down", c)
    assert sealed.sealed and Outbox(box.directory).get(A1) == sealed
    assert sealed.report()["checkout"] == c and sealed.report()["error"] == "node shut down"


def test_c3_2c_b_2_the_largest_accepted_entry_is_stored_and_read_back_in_every_state(tmp_path):
    """(The PR bot's finding) Every field at its accepted bound, each character the most expensive one once escaped:
    prepared, sendable, sealed (the largest error and checkout), refused; each written whole and read back equal,
    within ENTRY_MAX."""
    import json as _json
    box = Outbox(tmp_path / "run-outbox")
    cwd = "/" + BIG * (run_outbox.PATH_LIMIT - 1)
    error = BIG * run_outbox.ERROR_LIMIT
    d = dispo(run_id="r" * 200, exit_code=-(2 ** 31), cwd=cwd, error=error)
    assert box.prepare(d).phase == PREPARED and Outbox(box.directory).get(A1).cwd == cwd
    assert box.release(d, lambda: run_outbox.RECORD_REMOVED).phase == SENDABLE
    c = {"clean": False, "detail": BIG * run_outbox.DETAIL_LIMIT, "path": cwd}
    sealed = box.seal(A1, error, c)
    assert Outbox(box.directory).get(A1) == sealed and sealed.checkout == c and sealed.error == error
    refused = box.refused(A1, 409)
    (got,), problems = Outbox(box.directory).load()
    assert got == refused and problems == []
    size = len((_json.dumps(refused.to_json(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                + "\n").encode())
    assert size <= run_outbox.ENTRY_MAX, (size, run_outbox.ENTRY_MAX)


@pytest.mark.parametrize("extra", [0, 1], ids=["at-the-bound", "past-the-bound"])
def test_c3_2c_b_2_a_disposition_is_preparable_whatever_its_checkout_path(tmp_path, extra):
    """(The PR bot's finding) The proof worker's disposition for a checkout path at the bound (its most expensive
    characters) keeps it and is prepared; one past the bound (no entry could hold it) names NO checkout, and is
    prepared all the same: an outcome is never kept from being written by its path."""
    import types
    from agent_comms import node_runs
    cwd = "/" + BIG * (run_outbox.PATH_LIMIT - 1 + extra)
    launch = types.SimpleNamespace(handle=None, outcome=shimlaunch.STARTED)
    sr = types.SimpleNamespace(launch=launch, exit_code=0, attached=True, error=None, cwd=cwd, run_id="r1",
                               hub_attempt=A1, attempt=L1)
    d = node_runs.disposition(sr)
    assert d.cwd == (cwd if not extra else None)
    box = Outbox(tmp_path / "run-outbox")
    assert box.prepare(d).phase == PREPARED and Outbox(box.directory).get(A1) == box.get(A1)


def test_c3_2c_b_2_a_seal_cuts_the_error_and_never_keeps_a_checkout_it_cannot_store(tmp_path):
    """(The PR bot's finding) Whatever the loop hands `seal`: an error past its bound is CUT before it is sealed (every
    send carries the same cut), and a checkout outside the schema is sealed as none; it never fails to seal."""
    box = Outbox(tmp_path / "run-outbox")
    ready(box)
    sealed = box.seal(A1, "x" * 400, {"clean": True, "detail": "d" * 301, "path": "/p"})
    assert sealed.error == "x" * run_outbox.ERROR_LIMIT and sealed.checkout is None
    assert Outbox(box.directory).get(A1) == sealed


@pytest.mark.parametrize("status", ["x" * 1000, 404, True, 0], ids=["text", "a-status", "bool", "zero"])
def test_c3_2c_b_2_a_malformed_existing_prepared_entry_is_refused_before_the_removal(tmp_path, status):
    """(Sol's check of dd7d687) An existing PREPARED entry whose refusal status is anything but None (a long text
    above all, which could make its next state unstorable): unreadable, so `release` raises at its `prepare` and the
    launch record's removal is never asked."""
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    path = Path(box.directory) / f"{A1}.json"
    rec = json.loads(path.read_text()) | {"refused_status": status}
    path.write_text(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")
    removals = []
    with pytest.raises(ValueError):
        box.release(dispo(), lambda: removals.append(1) or run_outbox.RECORD_REMOVED)
    assert removals == []
    with pytest.raises(ValueError):
        run_outbox._from_json(dispo().to_json() | {"phase": REFUSED, "refused_status": True}, f"{A1}.json")


def test_c3_2c_b_2_a_voided_entry_is_prepared_again_only_with_a_fresh_authorization(tmp_path):
    """(Sol's check of 164459f) A VOIDED entry stays VOIDED through an ordinary prepare (a `release`'s own); only a
    prepare with `rearm` (the worker's fresh read of the very record) makes it PREPARED again."""
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    box.void(A1)
    assert box.prepare(dispo()).phase == run_outbox.VOIDED
    assert box.release(dispo(), lambda: run_outbox.RECORD_REMOVED).phase == run_outbox.VOIDED
    assert box.prepare(dispo(), rearm=True).phase == PREPARED and Outbox(box.directory).get(A1).phase == PREPARED


def test_c3_2c_b_2_p0_2_sendable_is_private_and_the_retry_needs_the_record_gone(tmp_path):
    """(P0-2) No public way to make an entry sendable while its launch record is committed: `sendable` is private; the
    retry (`resume`) leaves it prepared while the record is in the journal, and only `release` with the acknowledgment
    or `resume` after the record is gone makes it sendable."""
    assert not hasattr(Outbox, "sendable")
    j = Journal(tmp_path / "shim-journal")
    j.commit(record())
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    (d,), _ = box.resume(j)
    assert d.phase == PREPARED
    j.remove(L1)
    (d,), _ = box.resume(j)
    assert d.phase == SENDABLE


def test_c3_2c_b_2_p0_3_an_ended_record_without_its_release_refuses_the_release(tmp_path):
    """(P0-3) A supervised record ended but not released (a damaged record: nothing of this PR writes one) takes the
    node's real release as INVALID, never as a duplicate, and never settles."""
    r = sup(state="ended")
    out, why = run_attempts.apply(r, "ended", 9.0, attempt=A1, disposition=RELEASED, exit_code=0, go=True)
    assert why == run_attempts.INVALID and out is r and not run_attempts.may_settle(r)


@pytest.mark.parametrize("state,dispo_,kw", [
    ("failed", HELD, {}), ("ended", HELD, {}), ("ended", None, {}), ("running", RELEASED, {}),
    ("ended", RELEASED, {"go": 0}), ("ended", RELEASED, {"go": 1}), ("ended", RELEASED, {"go": 1.0}),
    ("ended", RELEASED, {"exit_code": True}), ("ended", RELEASED, {"exit_code": "3"}),
    ("ended", RELEASED, {"exit_code": 2 ** 40})],
    ids=["unknown-state", "ended-held", "ended-without", "running-released", "go-zero", "go-one", "go-float",
         "exit-bool", "exit-text", "exit-huge"])
def test_c3_2c_b_2_p0_4_apply_checks_its_own_report(state, dispo_, kw):
    """(P0-4, P0-8) `apply` refuses a report whose fields do not fit, whoever called it: a state other than running or
    ended, a disposition that does not fit the state, a `go` that is not a boolean BY IDENTITY (0, 1, 1.0), an exit
    code that is not an integer of 32 bits. Nothing is applied."""
    r = sup(state="running")
    out, why = run_attempts.apply(r, state, 9.0, attempt=A1, disposition=dispo_, **kw)
    assert why == run_attempts.MALFORMED and out is r


@pytest.mark.parametrize("go", [0, 1, 1.0], ids=["zero", "one", "float"])
def test_c3_2c_b_2_p0_8_an_outbox_entry_whose_go_is_no_boolean_is_refused(go):
    rec = dispo().to_json() | {"go": go}
    with pytest.raises(ValueError):
        run_outbox._from_json(rec, f"{A1}.json")


def test_c3_2c_b_2_p0_8_resume_and_reconcile_return_the_unreadable_entries(tmp_path):
    box = Outbox(tmp_path / "run-outbox")
    box.prepare(dispo())
    bad = Path(box.directory) / f"{A2}.json"
    bad.write_text("{not json\n")
    os.chmod(bad, 0o600)
    j = Journal(tmp_path / "shim-journal")
    for call in (box.reconcile, box.resume):
        _entries, problems = call(j)
        assert len(problems) == 1 and str(bad) in problems[0]


def test_c3_2c_b_2_p0_8_a_hub_attempt_on_a_record_before_version_4_is_refused():
    with pytest.raises(ValueError):
        record(version=shimjournal.RUN_RECORD_VERSION, hub=A1).check()
    record().check()


def test_c3_2c_b_2_p0_8_an_existing_sendable_entry_is_made_durable_before_it_is_answered(tmp_path, monkeypatch):
    """(P0-8) `_sendable` on an entry already sendable answers it only once its directory is synced again (an entry
    whose rename returned and whose sync failed is not yet durable): a failing sync raises."""
    box = Outbox(tmp_path / "run-outbox")
    ready(box)
    monkeypatch.setattr(run_outbox, "_sync_dir", lambda p: (_ for _ in ()).throw(OSError(5, "sync")))
    with pytest.raises(OSError):
        box._sendable(A1)


# ---------------------------------------------------------------- the hub's attempt decisions


def sup(**kw) -> dict:
    return {"run_id": "r1", "node": "laptop", "state": "assigned", "pid": None, "exit_code": None, "stop": None,
            "error": None, "created_at": 1.0, "updated_at": 1.0, "supervised": True, "attempt": A1,
            "disposition": None} | kw


def test_c3_2c_b_a_report_naming_another_attempt_is_stale_before_the_terminal_shortcut():
    """(B2) Identity first: a report naming an earlier attempt is refused as stale and changes nothing, even when the
    record is already ended (main's shortcut would have returned it as taken)."""
    for r in (sup(), sup(state="running"), sup(state="ended", disposition={"state": RELEASED})):
        out, why = run_attempts.apply(r, "ended", 9.0, attempt=A2, disposition=RELEASED, exit_code=0)
        assert why == STALE and out is r
    assert run_attempts.apply(sup(), "ended", 9.0)[1] == run_attempts.MISSING
    assert run_attempts.apply(sup(supervised=None), "ended", 9.0, attempt=A1)[1] == run_attempts.NOT_SUPERVISED


def test_c3_2c_b_a_duplicate_terminal_report_is_idempotent_and_a_late_hold_never_regresses_a_release():
    r, why = run_attempts.apply(sup(state="running"), "ended", 9.0, attempt=A1, disposition=RELEASED, exit_code=3,
                                go=True, released_by="proof")
    assert why is None and r["state"] == "ended" and r["exit_code"] == 3
    assert r["disposition"] == {"state": RELEASED, "reason": None, "exit_code": 3, "go": True, "by": "proof"}
    again, why = run_attempts.apply(r, "ended", 10.0, attempt=A1, disposition=RELEASED, exit_code=7)
    assert why is None and again == r
    late, why = run_attempts.apply(r, "running", 11.0, attempt=A1, disposition=HELD, reason="late")
    assert why is None and late == r


def test_c3_2c_b_a_confirmed_no_go_releases_as_stopped_before_start():
    r, _ = run_attempts.apply(sup(stop="terminate"), "ended", 9.0, attempt=A1, disposition=RELEASED, go=False)
    assert r["state"] == "ended" and r["error"] == "stopped before start" and r["exit_code"] is None
    assert run_attempts.may_settle(r)


def test_c3_2c_b_stopping_and_held_are_kept_and_settle_nothing():
    r, _ = run_attempts.apply(sup(state="running"), "running", 9.0, attempt=A1, disposition=STOPPING)
    r, _ = run_attempts.apply(r, "running", 10.0, attempt=A1, disposition=HELD, reason="not proved gone")
    assert r["state"] == "running" and r["disposition"]["state"] == HELD
    assert r["disposition"]["reason"] == "not proved gone"
    assert not run_attempts.may_settle(r) and not run_attempts.lost_ends(r)


def test_c3_2c_b_silence_never_settles_a_supervised_run_and_an_ordinary_one_is_mains():
    ordinary = {k: v for k, v in sup().items() if k not in ("supervised", "attempt", "disposition")}
    assert run_attempts.lost_ends(ordinary) and not run_attempts.may_settle(ordinary)
    assert run_attempts.may_settle(ordinary | {"state": "ended"})
    assert not run_attempts.lost_ends(sup()) and not run_attempts.may_settle(sup(state="ended"))


@pytest.mark.parametrize("bad", [{"attempt": None}, {"attempt": "not-hex"}, {"attempt": 7}, {"attempt": A1.upper()},
                                 {"supervised": "yes"}, {"supervised": 1}, {"supervised": 0}, {"supervised": 0.0}],
                         ids=["attempt-missing", "attempt-not-hex", "attempt-not-text", "attempt-uppercase",
                              "marker-text", "marker-number", "marker-zero", "marker-zero-float"])
def test_c3_2c_b_a_malformed_persisted_supervised_record_stays_owned_and_takes_no_report(bad):
    """(Sol's review of 2079517, finding 3) A record that carries the supervised marker but whose own identity is
    malformed (as persisted, whatever the publisher did): still OWNED (silence never ends it; nothing settles it, even
    ended and released) and no report is applied to it, whatever attempt it names."""
    for r in (sup(**bad), sup(**bad, state="ended", disposition={"state": RELEASED})):
        assert run_attempts.supervised(r) and not run_attempts.identity_ok(r)
        assert not run_attempts.lost_ends(r) and not run_attempts.may_settle(r)
        for named in (r.get("attempt"), A1):
            out, why = run_attempts.apply(r, "ended", 9.0, attempt=named, disposition=RELEASED, exit_code=0)
            assert why == run_attempts.INVALID and out is r


def test_c3_2c_b_a_stop_of_a_supervised_run_is_an_intent_never_an_end():
    """(B2) Even `assigned` (it may have passed GO with its running report lost): the stop is kept, escalating only, and
    the run is not ended; a stop naming another attempt is stale; a released run takes no stop."""
    r, why = run_attempts.stop(sup(), "terminate", 5.0)
    assert why is None and r["state"] == "assigned" and r["stop"] == "terminate"
    assert run_attempts.stop(r, "terminate", 6.0) == (None, None)
    k, _ = run_attempts.stop(r, "kill", 6.0)
    assert k["stop"] == "kill" and run_attempts.stop(k, "terminate", 7.0) == (None, None)
    assert run_attempts.stop(sup(), "kill", 5.0, attempt=A2) == (None, STALE)
    assert run_attempts.stop(sup(state="ended", disposition={"state": RELEASED}), "kill", 5.0) == (None, None)


@pytest.mark.parametrize("args,ok", [
    (("running",), True), (("running", A1), True), (("running", A1, STOPPING), True), (("ended", A1, RELEASED), True),
    (("running", None, HELD), False), (("running", "x"), False), (("ended", A1), False), (("ended", A1, HELD), False),
    (("running", A1, RELEASED), False)])
def test_c3_2c_b_the_attempt_scoped_report_fields_are_checked(args, ok):
    assert (run_attempts.check_report(*args) is None) == ok
    assert run_attempts.check_report("running", A1, HELD, reason="a\nb") is not None
