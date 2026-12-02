"""Ownership C3-2b-5, K5: scripts/session-host-e2e.py `--only supervised` with the stand-in CLIs (DESIGN_NOTES
"Ownership C3-2b-5: the switch", "The end-to-end scenarios"). A real hub and a real `board node` with
`[dispatch.sessions] supervisor = true`, as subprocesses in a temp directory; every scenario checks that the processes
it stopped are really gone (their identities taken from the OS before the stop), never from a report or a marker."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the supervisor is macOS-only", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[1]
# Measured: the group takes about 150 s before V5's stale offer that reaches the node (V9's deliberately unprovable
# launch waits out its watch window, 3 x the 3 s grace + 30 s, for about 45 s of it; V3's turn time limit 20 s; the
# rest a few seconds each, the script printing each scenario's time), and that case's partition (the hub stopped 82 s)
# adds about 95 s: about 245 s. Twice that, as tests/test_hosted_sessions.py's end-to-end limit is.
SUPERVISED_E2E_LIMIT = 490


def _script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("session_host_e2e", ROOT / "scripts" / "session-host-e2e.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sol_a_failed_process_probe_never_counts_as_gone(monkeypatch):
    """(Sol's review of the switch, finding 1) The group's gone-checks need a POSITIVE observation from the OS: `ps`
    saying there is no such process (exit 1, nothing listed), or a process of another start time under the pid. A
    probe that times out, fails or answers oddly proves nothing: `identity_gone` and `exited` stay False."""
    mod = _script()
    run = mod.Run
    ident = (4242, "Tue Dec 1 01:00:00 2026")

    def answers(rc=None, out="", raises=None, err=""):
        def fake(argv, **kw):
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(argv, rc, out, err)
        return fake
    for bad in (answers(raises=subprocess.TimeoutExpired("ps", 10)), answers(raises=OSError("no ps")),
                answers(rc=2), answers(rc=0, out=""), answers(rc=1, out="garbage"),
                # (Sol's review of cf7b718) exit 1 with an error on stderr is no answer about the pid; a row whose
                # start time does not parse, or with no state, or two rows, is no identity (never "another process")
                answers(rc=1, out="", err="ps: sysctl: Operation not permitted"),
                answers(rc=0, out="S    garbage"), answers(rc=0, out="S"), answers(rc=0, out="     Tue Dec  1 02:00:00 2026"),
                answers(rc=0, out="S    Tue Dec  1 02:00:00 2026\nS    Tue Dec  1 03:00:00 2026")):
        monkeypatch.setattr(mod.subprocess, "run", bad)
        assert run.os_process(4242)[0] == "unknown"
        assert run.identity_gone(ident, seconds=0.2) is False, "a failed probe never proves the process gone"
        assert run.exited(ident, seconds=0.2) is False
    monkeypatch.setattr(mod.subprocess, "run", answers(rc=1, out=""))
    assert run.identity_gone(ident, seconds=0.2) is True, "ps: no such process"
    monkeypatch.setattr(mod.subprocess, "run", answers(rc=0, out="S    Tue Dec  1 01:00:00 2026"))
    assert run.identity_gone(ident, seconds=0.2) is False and run.exited(ident, seconds=0.2) is False, "still there"
    monkeypatch.setattr(mod.subprocess, "run", answers(rc=0, out="Z    Tue Dec  1 01:00:00 2026"))
    assert run.exited(ident, seconds=0.2) is True and run.identity_gone(ident, seconds=0.2) is False, "a zombie"
    monkeypatch.setattr(mod.subprocess, "run", answers(rc=0, out="S    Tue Dec  1 02:00:00 2026"))
    assert run.identity_gone(ident, seconds=0.2) is True, "another process under the pid"


def test_sol_51e_the_supervised_group_never_reaches_the_numeric_cleanup(monkeypatch, tmp_path):
    """(Sol's review of 51e5b5c) In the supervised group a reported pid is never put in the legacy `pids` (whose
    cleanup probes and `killpg`s numeric groups): its identity is kept instead, from `ps`. At cleanup nothing numeric
    is probed or signalled; an identity not positively gone keeps the temp directory (the node's journal and markers)
    for a person, and one that is gone lets it be removed."""
    import json
    from types import SimpleNamespace
    mod = _script()
    numeric = []
    monkeypatch.setattr(mod.os, "killpg", lambda *a: numeric.append(("killpg", a)))
    monkeypatch.setattr(mod.os, "kill", lambda *a: numeric.append(("kill", a)))
    state = {"seen": "present"}
    monkeypatch.setattr(mod.Run, "os_process", staticmethod(
        lambda pid: (state["seen"], "Tue Dec  1 01:00:00 2026" if state["seen"] == "present" else None, "S")))
    for gone in (False, True):
        run = object.__new__(mod.Run)
        run.tmp = tmp_path / f"run-{gone}"
        run.tmp.mkdir()
        run.node_home, run.env = run.tmp / "node", {}      # (no journal there: nothing journalled)
        run.args = SimpleNamespace(keep=False)
        run.procs, run.pids, run.supervised_run, run.sup_idents = [], set(), True, []
        run.board = lambda *argv, ok=True: (json.dumps({"pid": 4242, "state": "running"}), "", 0.0)
        state["seen"] = "present"
        run.show("s")
        run.show("s")
        assert run.pids == set() and run.sup_idents == [(4242, "Tue Dec  1 01:00:00 2026")], (run.pids, run.sup_idents)
        if gone:
            state["seen"] = "absent"
        monkeypatch.setattr(mod.Run, "identity_gone", classmethod(lambda cls, ident, seconds=0.0: gone))
        run.cleanup()
        assert numeric == [], "no numeric probe or signal of a supervised group"
        assert run.tmp.exists() is (not gone), "kept (journal and markers) unless every identity is proved gone"


@pytest.mark.parametrize("journal", ["outstanding-record", "unreadable", "dangling-symlink", "empty", "absent"])
def test_sol_6aa_cleanup_keeps_the_state_while_a_launch_is_journalled_whatever_the_identities(monkeypatch, tmp_path,
                                                                                             journal, capsys):
    """(Sol's review of 6aaa824) No identity was ever captured (the node started a launch, the script never saw its
    status), so every captured identity is "gone": the temp directory, with the node's journal and markers, is still
    KEPT while the journal holds a launch record or cannot be read; removed only when it is empty or absent. Nothing
    numeric is probed or signalled."""
    import json
    from types import SimpleNamespace
    from agent_comms import shimjournal, supervisor_state
    mod = _script()
    numeric = []
    monkeypatch.setattr(mod.os, "killpg", lambda *a: numeric.append(("killpg", a)))
    monkeypatch.setattr(mod.os, "kill", lambda *a: numeric.append(("kill", a)))
    run = object.__new__(mod.Run)
    run.tmp = tmp_path / "run"
    run.node_home = run.tmp / "node"
    run.env = {}
    run.args = SimpleNamespace(keep=False)
    run.procs, run.pids, run.supervised_run, run.sup_idents = [], set(), True, []
    state = supervisor_state.resolve(run.node_home / "data" / "node-logs", run.env)
    if journal == "dangling-symlink":
        # (Sol's review of 2d6b5f8) the node refuses it as an unreadable journal; it is never "absent"
        os.makedirs(os.path.dirname(state.journal))
        os.symlink(str(tmp_path / "nowhere"), state.journal)
    elif journal != "absent":
        os.makedirs(state.journal, mode=0o700)
    if journal == "outstanding-record":
        # (a valid record, as the node commits it)
        from test_shim_restore import record_for
        shimjournal.journal_for(state.root).commit(record_for(tmp_path))
    if journal == "empty":
        (Path(state.journal) / shimjournal.FINDER_FILE).write_text("")
    if journal == "unreadable":
        os.chmod(state.journal, 0)
    run.tmp.mkdir(exist_ok=True)
    try:
        if journal in ("unreadable", "dangling-symlink"):
            with pytest.raises(SystemExit, match="FAIL: the node's journal cannot be read"):
                run.journal_ids()       # (a scenario's check fails too, never reads it as empty)
        else:
            assert len(run.journal_ids()) == (1 if journal == "outstanding-record" else 0), journal
        run.cleanup()
    finally:
        if os.path.isdir(state.journal) and not os.path.islink(state.journal):
            os.chmod(state.journal, 0o700)
    assert numeric == []
    said = capsys.readouterr().out
    assert run.tmp.exists() is (journal in ("outstanding-record", "unreadable", "dangling-symlink")), journal
    # (an unreadable directory would survive a removal anyway: what cleanup decided is read from what it said)
    expected = {"outstanding-record": "1 launch record(s) still in the node's journal: kept",
                "unreadable": "the node's journal cannot be read (JournalUnreadable): kept",
                "dangling-symlink": "the node's journal cannot be read (JournalUnreadable): kept"}.get(journal)
    assert (expected in said) if expected else ("kept" not in said), (journal, said)


def test_the_supervised_end_to_end_group_passes_with_the_stand_ins(tmp_path):
    """A run that takes too long is stopped with SIGTERM, on which the script stops its hub, its node and every
    session process and removes its temp directory (as tests/test_hosted_sessions.py's end-to-end test does)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_COMMS_", "BOARD_"))}
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "session-host-e2e.py"), "--only", "supervised",
                             "--max-latency", "10"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path))
    try:
        out, err = proc.communicate(timeout=SUPERVISED_E2E_LIMIT)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        pytest.fail(f"the supervised group did not finish in {SUPERVISED_E2E_LIMIT} seconds and was stopped:\n"
                    + out[-4000:] + err[-2000:])
    assert proc.returncode == 0, out + err
    assert "PASS" in out and "stand-in" in out and "[V1]" in out
    # (the takeover's K5) supervised steering SUCCEEDS for both providers, each settled once; a stale offer is refused
    assert "[V5]" in out and out.count("N settled once (done) and S settled once with it") == 2, out[-4000:]
    assert "in_turn: S was taken in N's own turn" in out and "Codex: in_turn" in out
    assert "refused up front: the session does not say it can steer" in out
    # (Sol's review of cf7b718) settlements counted from the reports the hub accepted; a stale offer reaching the node
    assert out.count("N's end was reported, and accepted, exactly once") == 3, out[-4000:]
    assert "N ended normally; S: not delivered, never written" in out
    # (Sol's review of 51e5b5c) the end's proof is by identity, with nothing numeric
    assert "no supervised process is left behind: each of the" in out and "NOT proved gone" not in out
    # (Sol's review of 6aaa824) and no launch left unproved in the node's journal, whatever was captured
    assert "no launch is left unproved: the node's journal is empty after its shutdown" in out
    assert "still in the node's journal: kept" not in out and "journal cannot be read" not in out
