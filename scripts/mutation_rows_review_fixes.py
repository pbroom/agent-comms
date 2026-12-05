"""The supervisor review fixes' mutation rows (DESIGN_NOTES "Supervisor review fixes (before the switch)"), in
scripts/mutation_rows_c3_3.py's style: (file key, name, the exact text, what replaces it), one row per code decision.
steering-mutation-check.py loads them in its main(); tests/test_review_fixes_rows.py fails on a stale anchor. Every row
runs only the pins of its decision (`ONLY`)."""

_STORAGE = ["tests/test_review_fixes_storage.py"]
_WORKTREES = ["tests/test_review_fixes_worktrees.py"]
_STATUS = ["tests/test_review_fixes_status.py"]

FILES = {"SSRF": "agent_comms/supervisor_state.py", "NRF": "agent_comms/node.py", "TRF": "agent_comms/shimtrust.py",
         "SLRF": "agent_comms/shimlaunch.py", "ILRF": "scripts/install-launchagents.py",
         "NGRF": "agent_comms/node_groups.py", "NSRF": "agent_comms/node_sessions.py",
         "RSRF": "agent_comms/shimrestore.py", "NDRF": "agent_comms/nodes.py", "HSRF": "agent_comms/hosted.py",
         "DPRF": "agent_comms/dispatch.py", "NLRF": "agent_comms/node_release.py", "CLRF": "agent_comms/cli.py",
         "GSRF": "agent_comms/groupshim.py", "SHRF": "agent_comms/session_host.py",
         "SCRF": "agent_comms/shimchild.py", "SWRF": "agent_comms/session_worktrees.py"}

ONLY = {"SSRF": _STORAGE, "NRF": _STORAGE + _STATUS, "TRF": _STORAGE, "SLRF": _STORAGE,
        "ILRF": ["tests/test_launchagents_installer.py"], "NGRF": _WORKTREES + _STATUS,
        "NSRF": _WORKTREES + ["tests/test_review_fixes_turns.py"],
        "SHRF": ["tests/test_review_fixes_turns.py", "tests/test_supervised_facts.py",
                 "tests/test_claude_steering_enable.py"],
        "RSRF": _STORAGE + _STATUS + ["tests/test_shim_restart.py"], "NDRF": _STATUS, "HSRF": _STATUS, "DPRF": _STATUS,
        "NLRF": _STATUS, "CLRF": _STATUS, "GSRF": ["tests/test_review_fixes_signals.py"],
        "SCRF": ["tests/test_review_fixes_signals.py"], "SWRF": _WORKTREES}

ROWS = [
    # R3 (ii): one location, never silently abandoned
    ('SSRF', 'R3 the variable places the supervision state', '        root = os.path.realpath(raw)',
     '        root = data'),
    ('SSRF', 'R3 an unusable value closes admission, never the default',
     '    elif not raw or not os.path.isabs(raw):', '    elif False:'),
    ('SSRF', "R3 records at the data directory's journal are not abandoned",
     '        if external and _has_records(here):', '        if False:'),
    ('SSRF', 'R3 records at the last external root are not abandoned',
     '        if refusal is None and last is not None and last != root and not (last and _same_dir(last, root)):',
     '        if False:'),
    ('SSRF', 'R3 the external root is recorded for a later change',
     '        if state.external and state.refusal is None:\n            tmp =', '        if False:\n            tmp ='),
    # (Sol's review of 3ef583c, finding 2) the data directory's lock before any migration state is read
    ('SSRF', 'Sol f2 the data directory is locked before the state is resolved',
     # (re-anchored, ruling S2: the data directory's lock has its own refusal now) the state read before the lock too
     '    data = os.path.realpath(os.fspath(data_dir))\n    try:\n        fds = [_lock(data, "data directory")]',
     '    data = os.path.realpath(os.fspath(data_dir))\n    resolve(data_dir, environ)\n    try:\n'
     '        fds = [_lock(data, "data directory")]'),
    ('SSRF', "Sol f2 the pointer's directory is synced before a launch can be admitted",
     '            _sync_dir(state.data_dir)', '            pass'),
    ('NRF', 'R3 the restore reads the resolved root',
     '        closed = shimjournal.restore(self.groups, self.state.root, restored)',
     '        closed = shimjournal.restore(self.groups, log_dir, restored)'),
    ('NRF', 'R3 the restore watch reads the resolved journal',
     '                                                     journal_dir=self.state.root, owned=',   # (re-anchored)
     '                                                     journal_dir=None, owned='),
    ('NRF', 'R3 a refused location closes admission for the whole node',     # (re-anchored, ruling S2)
     '            self.groups.close_admission(self.state.refusal, prefer=True)', '            pass'),
    ('NRF', "S2 an unusable location's reason is the one the node gives",
     '            self.groups.close_admission(self.state.refusal, prefer=True)',
     '            self.groups.close_admission(self.state.refusal)'),
    # R3 (i): the checkout and the node's own state never overlap
    ('TRF', 'R3 the journal and marker directories are B1 components',
     '+ state_components(journal_dir, marker_dir)):', '+ state_components(None, None)):'),
    ('TRF', 'R3 a checkout inside the journal is refused',
     '(JOURNAL, resolved(journal_dir), HOLDS_JOURNAL, INSIDE_JOURNAL)',
     '(JOURNAL, resolved(journal_dir), HOLDS_JOURNAL, None)'),
    ('TRF', 'R3 a checkout inside the marker directory is refused',
     '(MARKERS, resolved(marker_dir), HOLDS_MARKERS, INSIDE_MARKERS)',
     '(MARKERS, resolved(marker_dir), HOLDS_MARKERS, None)'),
    ('SLRF', "R3 the launch judges its own journal",
     'journal_dir=journal.directory,\n                      marker_dir=marker_dir)',
     'journal_dir=None,\n                      marker_dir=marker_dir)'),
    # R5 S3: one node process per data directory, one data directory per external root
    ('SSRF', 'R5 S3 the lock is exclusive', 'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)',
     'fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)'),
    ('SSRF', 'R5 S3 an external root is locked too',      # (re-anchored, ruling S2; again, C3-2c-c part 2: Sol 874c511 3)
     # (re-anchored again: Sol c6eea71 1, the lock's expected identity and its baseline)
     '            try:\n                fds.append(_lock(state.root, "supervisor state directory",\n'
     '                                 create=state.refusal is None and not state.recorded, expect=state.root_identity,\n'
     '                                 seen=seen))\n                state = dataclasses.replace(state, root_identity=seen[0])',
     '            try:\n                pass'),
    ('NRF', 'R5 S3 the node takes ownership before it builds anything',
     '        state, ownership = supervisor_state.take(log_dir)',
     '        state, ownership = supervisor_state.resolve(log_dir), None'),
    # R3: the installer
    ('ILRF', "R3 the node's LaunchAgent sets the state directory",
     'extra_env={SUPERVISOR_STATE_ENV: str(state_dir)})]', 'extra_env=None)]'),
    # R1: a worktree the registry holds is never removed or made over
    ('NGRF', 'R1 maintenance is refused with any entry at the directory',
     '            if self.entries.get(k):\n                # an entry AT',
     '            if False:\n                # an entry AT'),
    ('NGRF', "R1 maintenance is refused with an entry's directory at or inside it, in any state",
     '                        if any(theirs == mine or theirs.startswith(mine.rstrip("/") + "/") for mine in spellings):',
     '                        if False:'),
    # (The independent reviewer's blocker 1; ruling B1) a LIVE ancestor never refuses; a blocking one does
    ('NGRF', 'B1 only a blocking ancestor refuses maintenance',
     # (both re-anchored: Part 0, P2 of supervised steering made creation skip the ancestor rule)
     '                        if not creating and state in self._FENCE and any(mine.startswith(theirs.rstrip("/") + "/")',
     '                        if not creating and any(mine.startswith(theirs.rstrip("/") + "/")'),
    ('NGRF', 'B1 a blocking ancestor refuses maintenance',
     '                        if not creating and state in self._FENCE and any(mine.startswith(theirs.rstrip("/") + "/")',
     '                        if False and any(mine.startswith(theirs.rstrip("/") + "/")'),
    ('NGRF', 'B1 an admission around a path under maintenance is not refused',
     '        return any(m == mine or mine.startswith(m.rstrip("/") + "/") for m in self.maintaining.values())',
     '        return any(m == mine or mine.startswith(m.rstrip("/") + "/") or m.startswith(mine.rstrip("/") + "/")\n'
     '                   for m in self.maintaining.values())'),
    ('NGRF', "B1 a refusal says what was found",
     '            return refused(self.MAINTENANCE_BLOCKED if state in self._FENCE\n'
     '                                           else self.MAINTENANCE_PROCESS)',
     '            return refused(self.MAINTENANCE_BLOCKED)'),
    ('NGRF', "Nit 5 a restored launch's resolved directory is compared too",
     '                    for theirs in {fold(os.path.normpath(os.path.abspath(cwd))), self.resolved_dirs.get(token_)}:',
     '                    for theirs in {fold(os.path.normpath(os.path.abspath(cwd)))}:'),      # (re-anchored)
    ('NGRF', 'R1 the reservation fences admission',
     '            self.entries.setdefault(k, {})[token] = [self.PROVISIONAL, path]', '            pass'),
    ('NSRF', 'R1 a drop reserves the worktree first (both drop sites)',
     '        if not self.host.groups.reserve_maintenance(w["path"], token, why):\n            if sid not in',
     '        if False:\n            if sid not in'),
    ('NSRF', 'R1 a refused drop removes nothing',
     '                             "later", sid, w["path"])\n            return',
     '                             "later", sid, w["path"])\n            pass'),
    ('NSRF', "R1 a drop's reservation ends in finally",
     '        finally:\n            self.host.groups.end_maintenance(token)\n        if outcome == "kept":',
     '        finally:\n            pass\n        if outcome == "kept":'),
    ('NSRF', 'R1 a worktree is made only where nothing is held',
     # (re-anchored: Part 0, P2)
     '        if not self.host.groups.reserve_maintenance(path, token, why, creating=True):\n            raise Conflict(',
     '        if False:\n            raise Conflict('),
    # (Sol's review of 65ffc8a, finding 2) reuse is validation only: every creation under the reservation
    ('NSRF', 'Sol 65f f2 reuse never creates',
     '        reused = session_worktrees.reuse(self.config, checkout, sid)\n        if reused is not None:\n'
     '            return reused',
     '        if os.path.lexists(path):\n            return session_worktrees.ensure(self.config, checkout, sid)'),
    ('SWRF', 'Sol 65f f2 reuse refuses a path that is not its registered worktree',
     '    if not registered(checkout, path):\n        raise Conflict(NOT_OURS)\n    return path\n\n\ndef holds_nothing',
     '    return path\n\n\ndef holds_nothing'),
    # (Sol's review of 3ef583c, finding 1) the reservation also holds by path, at every admission
    ('NGRF', 'Sol f1 the reservation is kept by path', '            self.maintaining[token] = fold(real)',
     '            pass'),
    # (Sol's third review, on 87a5b96) the fence compares as macOS volumes do: case-folded, Unicode-decomposed
    ('NGRF', 'Sol 87a an admission is compared folded', '        mine = fold(real)       #',
     '        mine = real       #'),
    ('NGRF', 'Sol 87a the reservation is stored folded', '            self.maintaining[token] = fold(real)',
     '            self.maintaining[token] = real'),
    ('NGRF', "Sol 87a the reservation's recorded directories are compared folded",
     '                    for theirs in {fold(os.path.normpath(os.path.abspath(cwd))), self.resolved_dirs',  # (re-anchored)
     '                    for theirs in {os.path.normpath(os.path.abspath(cwd)), self.resolved_dirs'),
    # (The independent reviewer's should 2; ruling S2) an unusable root or data directory never crashes the start
    ('SSRF', 'S2 an external root that cannot be used closes admission and the node starts',
     '            except LockUnusable as e:\n                # (Ruling S2 (i))',
     '            except NodeLocked as e:\n                # (Ruling S2 (i))'),
    ('SSRF', 'S2 a data directory that cannot be locked ends the start with one line',
     '    except LockUnusable as e:\n        # (Ruling S2 (ii))', '    except NodeLocked as e:\n        # (Ruling S2 (ii))'),
    ('SSRF', "S2 an unusable directory is said by the error's type and errno name only",
     '    return f"{type(e).__name__} {name}"', '    return f"{type(e).__name__} {e}"'),
    ('SSRF', 'Sol 89c differently spelled roots are one only by identity',
     '        return os.path.samefile(a, b)\n    except OSError:\n        return False',
     '        return os.path.samefile(a, b)\n    except OSError:\n        return a.casefold() == b.casefold()'),
    ('SSRF', 'Sol 87a another spelling of the data directory is not external',
     '    if root != data and _same_dir(root, data):', '    if False:'),
    ('SSRF', 'Sol 87a another spelling of the last root is not a move',
     ' and last != root and not (last and _same_dir(last, root)):', ' and last != root:'),
    ('ILRF', "Sol 87a the installer's board-home check folds",
     '    fa, fb = (unicodedata.normalize("NFD", str(p)).casefold().rstrip("/") for p in (a, b))',
     '    fa, fb = (str(p).rstrip("/") for p in (a, b))'),
    ('NGRF', 'Sol f1 a start honours the path reservation',
     '            if self._maintained(cwd, real):     # (R1: a worktree being made or removed, by resolved path)\n'
     '                return False, None',
     '            if False:\n                return False, None'),
    ('NGRF', 'Sol f1 a supervised admission honours the path reservation',
     '            if self._maintained(cwd, real):     # (R1: a worktree being made or removed, by resolved path)\n'
     '                return False\n            self.entries.setdefault(k, {})[token] = [self.PROVISIONAL, cwd]',
     '            if False:\n                return False\n'
     '            self.entries.setdefault(k, {})[token] = [self.PROVISIONAL, cwd]'),
    ('NGRF', "Sol f1 blocked() honours the path reservation",
     '            if self._maintained(cwd, real):     # (R1: a worktree being made or removed, by resolved path)\n'
     '                return True',
     '            if False:\n                return True'),
    # (Sol's review of 65ffc8a, finding 1) admissions compare RESOLVED paths, so an alias matches
    ('NGRF', 'Sol 65f f1 an admission resolves its path before comparing',
     '            return os.path.realpath(cwd)', '            return os.path.normpath(os.path.abspath(cwd))'),
    ('NGRF', 'Sol 65f f1 a maintenance begun after the look refuses the admission once',
     '        if not real:\n            return True', '        if not real:\n            return False'),
    # R2: a live node's held checkouts, and the work waiting on them, at the hub and in board node-held
    ('NGRF', 'R2 the registry lists every fencing entry',
     '                    for token, (state, cwd) in groups.items() if state in self._FENCE]',
     '                    for token, (state, cwd) in groups.items() if state == "stopping"]'),
    ('NRF', 'R2 the hello carries the live held checkouts',
     '            body["held_checkouts"] = checkouts', '            pass'),      # (re-anchored: C3-2b-6 P4)
    ('NRF', "Sol f3 a restored launch's fence is matched for the work waiting on it",
     '            if isinstance(token, tuple) and token[:1] == (WORKTREE_TOKEN,):\n'
     '                continue        # (a worktree\'s maintenance lasts one git call)',
     '            if token in restored or (isinstance(token, tuple) and token[:1] == (WORKTREE_TOKEN,)):\n'
     '                continue        # (a worktree\'s maintenance lasts one git call)'),
    ('NRF', 'R2 the sessions waiting on a held checkout are named',
     '                    by_key[k]["waiting_sessions"].append(sid)', '                    pass'),
    ('NRF', 'R2 the runs waiting on a held checkout are named',
     '                by_key[k]["waiting_runs"].append(rid)', '                pass'),
    ('NRF', 'R2 a run that waits on a fenced checkout is recorded',
     '                self.waiting_runs[rid] = cwd        # (R2: the hub is told why it waits)', '                pass'),
    ('NRF', "R2 an older hub's refusal of the field is kept",
     '                    self._checkouts_refused = True', '                    pass'),
    ('NDRF', 'R2 the hub keeps only well-formed held checkouts',     # (re-anchored: the waiter cut)
     '    return [cut(c) for c in value[:MAX_ITEMS] if good(c)]',
     '    return [dict(c) for c in value[:MAX_ITEMS] if isinstance(c, dict)]'),
    # (The Codex review bot's finding) an oversized waiter list never makes a held checkout disappear
    ('NDRF', 'Bot the hub cuts an oversized waiter list instead of dropping the checkout',
     '    return [cut(c) for c in value[:MAX_ITEMS] if good(c)]',
     '    return [dict(c) for c in value[:MAX_ITEMS] if good(c) and len(c["waiting_sessions"]) <= MAX_ITEMS\n'
     '            and len(c["waiting_runs"]) <= MAX_ITEMS]'),
    ('NRF', 'Bot the node cuts each waiter list to the protocol limit',
     '            e["waiting_runs"] = e["waiting_runs"][:MAX_WAITERS]', '            pass'),
    ('NDRF', 'R2 a run is matched by the node\'s own list of waiting work',
     '                run_id is not None and run_id in (h.get("waiting_runs") or ())):', '                False):'),
    ('HSRF', "R2 a waiting session's view says why", '        out["waiting_on_node"] = waiting', '        pass'),
    ('DPRF', "R2 a waiting run's listing says why", '                d["waiting_on_node"] = waiting', '                pass'),
    ('NLRF', 'R2 the held view carries the live checkouts',
     '    if checkouts:\n        # (C3-2b-6, Part 0, P4)', '    if False:\n        # (C3-2b-6, Part 0, P4)'),    # (re-anchored)
    # R5 S1: a closed admission is said
    ('NRF', 'R5 S1 the hello carries a closed admission',
     '            body["admission_closed"] = snap["admission_closed"]', '            pass'),
    ('NDRF', 'R5 S1 the hub drops a malformed closed reason',
     '    admission_closed = admission_closed if _text(admission_closed, 600) else None',
     '    admission_closed = admission_closed'),
    ('NLRF', 'R5 S1 the held view carries a closed admission',
     '    if closed is not None:\n        body["closed"] = closed', '    if False:\n        body["closed"] = closed'),
    # (The independent reviewer's nit 6) a stale view says so, whatever it shows
    ('CLRF', 'N6 a view whose node no longer runs says so, whatever it shows',
     '        if not node_release.node_running(d) and not reading:\n            print(',
     '        if False:\n            print('),
    ('NLRF', "N6 a node is running while its data-directory lock is held",
     '    except BlockingIOError:\n        return True\n    except OSError:\n        return False\n    finally:\n'
     '        os.close(fd)\n    return False\n\n\ndef consuming',
     '    except BlockingIOError:\n        return False\n    except OSError:\n        return False\n    finally:\n'
     '        os.close(fd)\n    return False\n\n\ndef consuming'),
    ('CLRF', 'R5 S1 board node-held prints a closed admission',
     '            print(f"admission closed: this node starts no session and no run: {status[\'closed\']}")',
     '            pass'),
    # R5 S2: an invalid marker is no proof yet until the deadline
    ('RSRF', 'R5 S2 a marker that does not verify is watched on',
     '            if lid in self.waiting:\n                self._last_bad[lid] = why',
     '            if lid in self.waiting:\n                self._finalize(lid, why)'),
    ('RSRF', 'R5 S2 its last diagnostic is kept for the deadline',
     '                self._finalize(lid, self._last_bad.get(lid) or (', '                self._finalize(lid, None or ('),
    ('RSRF', "R5 S2 a record without a verifier is a person's at once",
     '            return _LEGACY, why', '            return _BAD, why'),
    # R5 S4: the status owner on its own schedule
    ('NRF', 'R5 S4 the status thread steps the watch',
     '                self.status_step()\n                self._status_stop.wait(',
     '                pass\n                self._status_stop.wait('),
    # (Retired: 'R5 S4 with its own thread the tick no longer steps it'. The mutation script found it an equivalent
    # mutant: `status_step` itself does nothing off its owner's thread, so the tick's own check decided nothing. The
    # tick now always calls `status_step`, and the ONE decision is the owner check, rowed here instead.)
    ('NRF', "R5 S4 only the status owner's thread steps the watch once it runs",
     '        if self._status_thread is not None and threading.current_thread() is not self._status_thread:\n'
     '            return',
     '        if False:\n            return'),
    # R8 (area C): the boot identity, refused requests, the consumer lock, one record per release
    ('RSRF', 'R8 an unreadable boot identity is not a restart',
     '            elif boot is None:\n                self._finalize(lid, BOOT_UNKNOWN)',     # (re-anchored)
     '            elif False:\n                self._finalize(lid, BOOT_UNKNOWN)'),
    ('RSRF', 'R8 a refused request is kept for the node to log',
     '                        self.refusals.append((launch, refused))', '                        pass'),
    ('RSRF', 'R8 a refused request is shown in the held view',
     '"request": self._refusal.get(lid)}', '"request": None}'),
    ('RSRF', 'R8 nothing is taken without the consumer lock',
     '            if fd is None:\n                return _ASKED, ((), None)',
     '            if False:\n                return _ASKED, ((), None)'),
    ('RSRF', 'R8 the consumer lock is taken again', '            need = self._consumer is None',
     '            need = False'),
    ('RSRF', "R8 a release reads only its own launch's record",
     '        current = self.journal.get(r.launch_id)     # (review fixes, R8: this launch\'s record alone)\n'
     '        if unlinked:',
     '        current = {x.launch_id: x for x in self.journal.load()}.get(r.launch_id)\n        if unlinked:'),
    ('RSRF', "R8 a person's check reads only its own launch's record",
     '    def _person(self, r: Record, checkout: str) -> tuple[str, Any]:\n'
     '        current = self.journal.get(r.launch_id)',
     '    def _person(self, r: Record, checkout: str) -> tuple[str, Any]:\n'
     '        current = {x.launch_id: x for x in self.journal.load()}.get(r.launch_id)'),
    # R4: a stop signal to the shim itself is EOF's stop, latched
    ('GSRF', 'R4 SIGTERM and SIGHUP to the shim are handled',
     '            for s in STOP_SIGNALS:\n                signal.signal(s, on_stop)',
     '            for s in ():\n                signal.signal(s, on_stop)'),
    ('GSRF', "R4 after the fork a stop signal is EOF's stop",
     '        if not self.eof:\n            self._on_eof()', '        if False:\n            self._on_eof()'),
    ('GSRF', 'R4 a stop signal is taken once',
     '        if self.stop_signal is None or self.stop_taken:\n            return',
     '        if self.stop_signal is None:\n            return'),
    ('GSRF', 'R4 before GO a stop signal launches nothing',
     '                if self.stop_signal is not None:\n                    raise fail("signal")',
     '                if False:\n                    raise fail("signal")'),
    ('GSRF', 'R4 a stop signal wakes the wait for GO',
     '                kq.control([select.kevent(self.wake_r, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0)\n'
     '            while True:',
     '                pass\n            while True:'),
    # R8 (area A N1): no secret in a repr
    ('SCRF', "R8 the proof snapshot's repr never shows the launch secret",
     '    key: bytes = field(repr=False)', '    key: bytes'),
    # R6: outcomes at their boundaries
    ('SHRF', 'R6 S1 a message popped with none of it staged is never delivered',
     '        if s.writing is not None and s.busy_since is None:\n            # (Supervisor review fixes, R6; area B S1)',
     '        if False:\n            # (Supervisor review fixes, R6; area B S1)'),
    ('SHRF', "R6 S2 a broken pipe's kept reason is retried after a refusal",
     'self._sup_keep_reason(s, detail, retry=True)', 'self._sup_keep_reason(s, detail)'),
    ('SHRF', "R6 S2 a route's kept reason fails its message once after a refusal",
     '            if s.sup_stop_reason is not None and not s.sup_stop_retry:', '            if False:'),
    ('SHRF', "R6 S2 a kept reason keeps its kind", '            s.sup_stop_retry = retry',
     '            s.sup_stop_retry = True'),
    ('NSRF', 'R6 S3 max_live parks an idle supervised process too',
     '                    and not self.host.holding(x) and x.session_id != own',
     '                    and not self.host._supervised(x) and not self.host.holding(x) and x.session_id != own'),
    ('GSRF', "R4 a stop signal wakes the loop's wait",
     '            if self.wake_r is not None:     # (R4: a stop signal wakes the loop\'s wait)\n'
     '                self.kq.control(',
     '            if False:\n                self.kq.control('),
    # (Sol's review of 07fb81c, finding 1) records at an external root this node could not lock are held, never acted on
    ('SSRF', 'Sol 07f a root whose lock cannot be taken is not owned',
     'state = dataclasses.replace(state, root_owned=False, refusal=',
     'state = dataclasses.replace(state, root_owned=True, refusal='),
    ('NRF', 'Sol 07f the restore watch is told whether the node owns the root',
     'journal_dir=self.state.root, owned=self.state.root_owned)', 'journal_dir=self.state.root)'),
    ('RSRF', "Sol 07f a record at a root not owned is a person's at once",
     '            if not owned:\n                self._finalize(lid, NOT_OWNED)',
     '            if False:\n                self._finalize(lid, NOT_OWNED)'),
    ('RSRF', 'Sol 07f no release token at a root not owned',
     '        if (self.owned and launch_id in self.final', '        if (launch_id in self.final'),
    ('RSRF', 'Sol 07f no request is taken at a root not owned',
     '        if self.owned and not self._take_busy and self.pending:',
     '        if not self._take_busy and self.pending:'),
    ('RSRF', 'Sol 07f no consumer lock at a root not owned',
     'consumer=node_release.hold(data_dir) if owned else None', 'consumer=node_release.hold(data_dir)'),
    # (Sol's review of 07fb81c, finding 2) every entry keeps its directory as resolved, not only a restored launch's
    ('NGRF', "Sol 07f a start keeps its entry's resolved directory",
     '            self.entries.setdefault(k, {})[token] = [self.LIVE, cwd]\n            self._keep_resolved(token, resolved)',
     '            self.entries.setdefault(k, {})[token] = [self.LIVE, cwd]'),
    ('NGRF', "Sol 07f a supervised admission keeps its entry's resolved directory",
     '            self.entries.setdefault(k, {})[token] = [self.PROVISIONAL, cwd]\n'
     '            self._keep_resolved(token, resolved)',
     '            self.entries.setdefault(k, {})[token] = [self.PROVISIONAL, cwd]'),
    ('NGRF', "Sol 07f a barrier keeps its entry's resolved directory",
     '                    self.entries.setdefault(k, {})[token] = [self.STOPPING, cwd]\n'
     '                    self._keep_resolved(token, resolved)',
     '                    self.entries.setdefault(k, {})[token] = [self.STOPPING, cwd]'),
    ('NGRF', "Sol 07f a release's fence keeps its entry's resolved directory",
     '            self.entries.setdefault(k, {})[token] = [self.FENCED, cwd]\n            self._keep_resolved(token, resolved)',
     '            self.entries.setdefault(k, {})[token] = [self.FENCED, cwd]'),
    ('NGRF', "Sol 07f a refused release's HELD fence keeps its entry's resolved directory",
     '            self.entries.setdefault(k, {})[token] = [self.HELD, cwd]\n            self._keep_resolved(token, resolved)',
     '            self.entries.setdefault(k, {})[token] = [self.HELD, cwd]'),
    # (Sol's review of 1d25b8e) the reserved stop's barrier makes no filesystem call: its resolved directory is cached
    ('NGRF', 'Sol 1d2 try_stopping makes no filesystem call',
     "        with hostlog.BOUNDARY:      # (R18.2: the native acquire and release, in main's own shape, inside a boundary)",
     "        resolved = resolve_dir(barrier[1]) if barrier is not None else resolved\n"
     "        with hostlog.BOUNDARY:      # (R18.2: the native acquire and release, in main's own shape, inside a boundary)"),
    ('SHRF', 'Sol 1d2 the spawn caches its resolved checkout',
     '            s.group_token, s.group_key, s.group_dir = token, k, real',
     '            s.group_token, s.group_key, s.group_dir = token, k, None'),
    ('SHRF', "Sol 1d2 the reserved stop's barrier keeps the cached resolved directory",
     'got = self.groups.try_stopping(token, barrier, resolved=s.group_dir)', 'got = self.groups.try_stopping(token, barrier)'),
]
