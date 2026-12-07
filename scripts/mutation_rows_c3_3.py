"""Ownership C3-3's mutation rows (DESIGN_NOTES "Ownership C3-3: restore after restart (test-driven only)"), in
steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per decision. The script
loads them in its main(). Every row runs only the C3-3 pins of its file (`ONLY`)."""

_SHIM = ["tests/test_groupshim.py", "tests/test_shim_launch.py", "tests/test_shim_restart.py"]
_RESTORE = ["tests/test_shim_restart.py", "tests/test_shim_held.py"]
_HELD = ["tests/test_shim_held.py"]

FILES = {"GS3": "agent_comms/groupshim.py", "SC3": "agent_comms/shimchild.py", "SL3": "agent_comms/shimlaunch.py",
         "SJ3": "agent_comms/shimjournal.py", "RS3": "agent_comms/shimrestore.py",
         "NRL": "agent_comms/node_release.py", "NDH": "agent_comms/nodes.py", "N3": "agent_comms/node.py",
         "HS3": "agent_comms/hosted.py", "CL3": "agent_comms/cli.py"}

ONLY = {"GS3": _SHIM, "SC3": _SHIM, "SL3": ["tests/test_shim_launch.py", "tests/test_shim_restart.py"],
        "SJ3": ["tests/test_shim_journal.py", "tests/test_shim_launch.py", "tests/test_shim_restart.py"],
        "RS3": _RESTORE, "NRL": _RESTORE, "NDH": _HELD, "N3": _HELD, "HS3": _HELD, "CL3": _RESTORE}
# (Independent review) NRL and CL3 also run tests/test_shim_restart.py: the real-supervisor pins of S1 (a release asked
# while the launch is proved; a CLI still running in the checkout) live there

ROWS = [
    # the evidence protocol: the shim's attestation, the handle's check of it, the record's verifiers, the proof
    ('GS3', 'C3-3 the restart attestation is bound to its outcome',
     'hmac.new(key, RESTART_DOMAIN + outcome.encode("ascii"), hashlib.sha256)',
     'hmac.new(key, RESTART_DOMAIN, hashlib.sha256)'),
    ('SC3', "C3-3 the living node's marker read checks the restart attestation",
     '                or not hmac.compare_digest(groupshim.restart_value(key, rec["outcome"]), restart)):',
     '                or False):'),
    ('SL3', 'C3-3 the record keeps the restart verifiers before GO',
     # (re-anchored for C3-2c-a: the record's call goes on with the run's owner; the same mutants)
     'verifiers=restart_verifiers(lid, out.handle), session=session,', 'verifiers=None, session=session,'),
    ('SL3', 'C3-3 the record keeps its owning session',
     'verifiers=restart_verifiers(lid, out.handle), session=session,',
     'verifiers=restart_verifiers(lid, out.handle), session=None,'),
    ('SL3', 'C3-3 a record with no verifier is never proved (legacy stays held)',
     '    if record.verifiers is None:\n        return None, RESTART_LEGACY',
     '    if record.verifiers is None:\n        return "empty", ""'),
    ('SL3', 'C3-3 no marker yet is no proof yet (watched, not handed over)',
     '    if state == shimchild.MARKER_ABSENT:\n        return None, RESTART_NO_PROOF',
     '    if state == shimchild.MARKER_ABSENT:\n        return None, RESTART_BAD_PROOF'),
    ('SL3', "C3-3 the attestation must match the record's verifier",
     '    if not _hmac.compare_digest(want, got):', '    if False:'),
    ('SJ3', "C3-3 a version-2 record's verifiers are checked on load",
     '        if verifiers is not None and (type(verifiers) is not dict',
     '        if False and (type(verifiers) is not dict'),
    ('SJ3', "C3-3 a version-2 record's session is checked on load",
     '        if not (session is None or _uuid_shaped(session)):', '        if False:'),
    # the restore watch
    ('RS3', 'C3-3 no timeout releases: an expired watch holds for a person (re-anchored: Sol finding 2, fifth review)',
     # (re-anchored again, Supervisor review fixes R5 S2: a launch whose proof never verified keeps its diagnostic)
     '                self._finalize(lid, self._last_bad.get(lid) or (\n                    EXPIRED if lid in self._last_read else UNREAD).format(seconds=self.watch_seconds))',
     '                self.removing.add(lid)\n                self.waiting.discard(lid)'),
    ('RS3', 'Sol fifth review a launch never read says so at the deadline (held all the same)',
     '                    EXPIRED if lid in self._last_read else UNREAD).format(',
     '                    EXPIRED).format('),
    ('RS3', 'Sol fifth review each final entry gets a FRESH release token',
     '        self._tokens[lid] = secrets.token_hex(16)', '        self._tokens.setdefault(lid, secrets.token_hex(16))'),
    ('RS3', "Sol fifth review a person's request must carry the current final entry's token",
     '                or not isinstance(token, str) or not hmac.compare_digest(token, current)):',
     '                ):'),
    ('CL3', "Sol fifth review board node-release carries the final entry's token",
     '        node_release.ask(d, a.launch, checkout, entry.get("release_token"))', '        node_release.ask(d, a.launch, checkout, "0" * 32)'),
    ('NRL', 'Sol fifth review a private file is written whole before it replaces the destination',
     '            while view:\n                n = os.write(fd, view)', '            if view:\n                n = os.write(fd, view)'),
    ('RS3', 'C3-3 R5 another boot is handed over at once, even with a valid proof (re-anchored: Sol finding 1)',
     # (re-anchored, review fixes R8: an unreadable boot identity is said as itself, not as a restart)
     '            elif r.boot != boot:', '            elif False:'),
    # (Retired after Sol's review: "a stale completion acts on nothing" is now an equivalent mutant. Each kind in
    # `_apply` acts only while its launch is in `removing`, `waiting` or `_asked`, so dropping the `pending` check
    # changes nothing observable; the check is kept as defence. The pin stays: test_a_stale_completion_...)
    ('RS3', "C3-3 a worker's failure keeps the fence (re-anchored: Sol finding 2)",
     '            except Exception:\n                kind, why = _RETRY, None',
     '            except Exception:\n                kind, why = _REMOVED, None'),
    ('RS3', "C3-3 a person's release checks the checkout (re-anchored: Sol finding 3)",
     '        if os.path.realpath(checkout) != os.path.realpath(r.cwd):', '        if False:'),
    ('RS3', "Sol finding 3 a person's release checks the WHOLE restored record",
     '        if current != r:\n            return _REFUSED, REPLACED', '        if False:\n            return _REFUSED, REPLACED'),
    # (Retired, the orchestrator's serial run on ccf6504: "Sol finding 3 a person's authorized removal is kept across a
    # failed sync" is an equivalent mutant now. Since Sol's third review an unlink whose sync failed comes back
    # _UNLINKED, never _RETRY, and its retry only syncs: that is what keeps the authorization, pinned by the rows "Sol
    # second review 1 an unlink whose sync failed is remembered", "Sol third review unlinked is recorded only from this
    # call's own unlink" and "Sol third review the sync-only retry never unlinks". On any other _RETRY the mutant's fresh
    # person's check ends where the kept authorization does: the record unchanged, allowed again and removed; replaced or
    # gone, refused by the check (REPLACED, GONE) exactly as the removal's own exact-record check voids it ("Sol second
    # review 1 the removal checks the exact record at its own boundary", "... a missing record is no removal unless this
    # removal unlinked it"). Hand-applied on this head: not caught, as that predicts.)
    ('RS3', "Sol finding 2 the deadline is the loop's own",
     '        if self.clock() >= self.deadline:\n            for lid in list(self.waiting):',
     '        if False:\n            for lid in list(self.waiting):'),
    ('RS3', 'Sol finding 2 a proof taken after the deadline authorizes nothing',
     '            if lid in self.waiting and self.clock() < self.deadline:', '            if lid in self.waiting:'),
    ('RS3', 'Sol finding 2 a removal authorized in time completes after the deadline',
     '        elif kind == _REMOVED:\n            if lid in self.removing:',
     '        elif kind == _REMOVED:\n            if lid in self.removing and self.clock() < self.deadline:'),
    ('RS3', 'Sol finding 2 reads and actions have their own pools',
     '            if sum(1 for _, p in self._jobs if p == pool) >= JOBS_MAX:',
     '            if len(self._jobs) >= JOBS_MAX:'),
    ('RS3', "Sol finding 2 a launch's stalled read never holds its own action",
     '            if (lid, _ACT) in self._jobs or lid in self.lift_owed:',
     '            if any(j == lid for j, _ in self._jobs) or lid in self.lift_owed:'),
    ('RS3', "Sol second review 1 the removal checks the exact record at its own boundary",
     '        if current != r:\n            return _VOID, REPLACED',      # (re-anchored: the third review split it)
     '        if False:\n            return _VOID, REPLACED'),
    ('RS3', 'Sol second review 1 a missing record is no removal unless this removal unlinked it (re-anchored: third)',
     '        if current is None:\n            return _VOID, GONE', '        if False:\n            return _VOID, GONE'),
    ('RS3', 'Sol third review the sync-only retry refuses a record that reappeared',
     '            if current is not None:\n                return _VOID, REAPPEARED',
     '            if False:\n                return _VOID, REAPPEARED'),
    ('RS3', 'Sol third review the sync-only retry never unlinks',
     '            self.journal.remove(r.launch_id, unlink=False)      # (the directory\'s sync only)',
     '            self.journal.remove(r.launch_id)      # (the directory\'s sync only)'),
    ('RS3', "Sol third review unlinked is recorded only from this call's own unlink",
     '            if e.unlinked:\n                return _UNLINKED, None', '            if True:\n                return _UNLINKED, None'),
    ('RS3', "Sol third review a record gone before this call's unlink is not this removal",
     '        if not did:\n            return _VOID, GONE', '        if False:\n            return _VOID, GONE'),
    ('RS3', 'Sol fourth review a record back after the sync is no removal',
     '        if self.journal.exists(r.launch_id):\n            return _VOID, REAPPEARED',
     '        if False:\n            return _VOID, REAPPEARED'),
    ('RS3', 'Sol fourth review the sync-only retry checks again after its sync',
     "            self.journal.remove(r.launch_id, unlink=False)      # (the directory's sync only)\n"
     '            return self._durable(r)',
     "            self.journal.remove(r.launch_id, unlink=False)      # (the directory's sync only)\n"
     '            return _REMOVED, None'),
    ('RS3', 'Sol fourth review the unlink-and-sync checks again after its sync',
     '            return _VOID, GONE      # (gone between the read and the unlink, by someone else: nothing lifted)\n'
     '        return self._durable(r)',
     '            return _VOID, GONE      # (gone between the read and the unlink, by someone else: nothing lifted)\n'
     '        return _REMOVED, None'),
    ('SJ3', "Sol third review the journal's sync-only call never unlinks",
     '        if unlink:\n            try:\n                os.unlink(path)', '        if True:\n            try:\n                os.unlink(path)'),
    ('RS3', 'Sol second review 1 an unlink whose sync failed is remembered',
     '                self._unlinked.add(lid)     # (this removal unlinked it: its retry only syncs)',
     '                pass     # (this removal unlinked it: its retry only syncs)'),
    ('RS3', "Sol second review 2 an action whose thread cannot start frees its slot",
     '            if pool is not None:\n                self._jobs.discard((lid, pool))',
     '            if False:\n                self._jobs.discard((lid, pool))'),
    ('RS3', "Sol second review 2 an inbox whose thread cannot start is not left busy (re-anchored: the inbox's take)",
     '            elif lid == _TAKE:\n                self._take_busy = False',
     '            elif lid == _TAKE:\n                pass'),
    ('RS3', "Independent review nit the inbox's publish whose thread cannot start is not left busy",
     '                self._publish_busy, self._published = False, None', '                pass'),
    ('RS3', 'C3-3 an empty journal builds no watch',
     '    if not records:\n        return None', '    if False:\n        return None'),
    ('RS3', 'C3-3 the inbox writes the held view for the person (re-anchored: its publish job)',
     # (re-anchored, review fixes R2: the view carries the live checkouts and a closed admission too)
     '        node_release.publish(self.data_dir, view["held"], checkouts=view["checkouts"], closed=view["closed"])\n'
     '        return _PUBLISHED, None',
     '        return _PUBLISHED, None'),
    # (Independent review and the Codex review) S1, S4, S5, the fair reads and the nits
    ('RS3', "Independent review S1 the watch refuses a person's release while the launch is proved (re-anchored: fifth)",
     '        if (launch_id not in self.pending or launch_id not in self.final or current is None\n'
     '                or not isinstance(token, str) or not hmac.compare_digest(token, current)):',
     '        if launch_id not in self.pending:'),
    ('RS3', "Independent review S4 the watch remembers a person's release",
     '            if lid in self._person_ok:\n                self.by_person[lid] = r.cwd',
     '            if False:\n                self.by_person[lid] = r.cwd'),
    ('N3', "Independent review S4 the node logs a person's release as one",
     '                if lid in self.restored.by_person:', '                if False:'),
    ('RS3', 'Independent review S5 the start clears what an earlier node left',
     '    node_release.reset(data_dir)\n    if not records:', '    if not records:'),
    ('RS3', 'Independent review S5 the node takes the consumer lock',
     # (re-anchored: Sol's review of 07fb81c takes it only at a root the node owns)
     'consumer=node_release.hold(data_dir) if owned else None, owned=owned)', 'consumer=None, owned=owned)'),
    ('RS3', 'Independent review S5 the node lets go of requests once nothing is held',
     '            node_release.let_go(self._consumer)\n            self._consumer = None',
     '            self._consumer = None'),
    ('RS3', 'Codex review reads are scheduled least recently read first',
     '        for lid in sorted(due, key=lambda x: self._last_read.get(x, float("-inf"))):', '        for lid in due:'),
    ('RS3', 'Independent review nit the deadline starts at the first step',
     '        self.deadline: float | None = None', '        self.deadline: float | None = clock() + self.watch_seconds'),
    ('RS3', "Independent review nit a stalled publish never stops the requests' reads",
     '        if self.owned and not self._take_busy and self.pending:',     # (re-anchored: Sol's review of 07fb81c)
     '        if self.owned and not self._take_busy and not self._publish_busy and self.pending:'),
    ('NRL', "Independent review S1 the liveness hint finds a process in the checkout",
     '            if path == root or path.startswith(root.rstrip("/") + "/"):', '            if False:'),
    # the person's files
    ('NRL', "C3-3 a request needs the person's confirmation that the group is gone",
     '                and body["v"] == REQUEST_VERSION and body["group_gone"] is True',
     '                and body["v"] == REQUEST_VERSION'),
    ('NRL', 'C3-3 a request is consumed when read',
     '        try:\n            os.unlink(path)\n        except OSError:\n            continue',
     '        try:\n            pass\n        except OSError:\n            continue'),
    ('CL3', 'C3-3 board node-release needs --confirm-gone', '    if not a.confirm_gone:', '    if False:'),
    ('CL3', 'C3-3 board node-release asks only for a launch the node holds for that checkout (re-anchored: review)',
     '    entry = next((h for h in held or [] if h["launch"] == a.launch and os.path.realpath(h["checkout"]) == checkout),',
     '    entry = next((h for h in held or [] if h["launch"] == a.launch),'),
    ('CL3', 'Independent review S1 board node-release refuses while the launch is still being proved',
     '    if entry.get("final") is not True:', '    if False:'),
    ('CL3', 'Independent review S1 board node-release refuses while a process runs in the checkout',
     '    if pids:\n        raise SystemExit(f"not asked: processes still run',
     '    if False:\n        raise SystemExit(f"not asked: processes still run'),
    ('CL3', 'Independent review S5 board node-release asks nothing when no node reads requests',
     '    if not reading:\n        raise SystemExit("not asked: no running node',
     '    if False:\n        raise SystemExit("not asked: no running node'),
    # the hub
    ('NDH', 'C3-3 the hub drops a malformed held launch',
     '    return [dict(h) for h in value[:MAX_ITEMS] if good(h)]',
     '    return [dict(h) for h in value[:MAX_ITEMS] if isinstance(h, dict)]'),
    ('NDH', 'C3-3 the hub stores held launches only when there are any',
     '    if held_launches:\n        info["held_launches"] = held_launches',
     '    if True:\n        info["held_launches"] = held_launches'),
    ('N3', 'C3-3 the hello carries held launches only while there are any',
     '        if held:\n            body["held_launches"]', '        if True:\n            body["held_launches"]'),
    ('N3', "C3-3 an older hub's 422 drops the held launches first",
     # (re-anchored, review fixes R2 and R5 S1: two newer optional fields come before it; again, C3-2b-6 P4: a third;
     # again, C3-2b-5: the supervisor status comes first)
     '"held_launches", "usage", "homes") if k in body]',
     '"usage", "homes") if k in body]'),
    # (C3-2b-5, Part 0, P6, from the deploy of 4d09c3a) with nothing held, node-held says whether a node runs here
    ('CL3', 'C3-2b-5 P6 node-held with nothing held asks whether a node runs here',
     '                running = reading or node_release.node_running(d)', '                running = reading'),
    # (switch follow-ups, F4) with no node running, node-held and node-release say the location they read
    ('CL3', 'switch follow-ups F4 node-held with nothing held and no node says where it read',
     '                if not running:\n                    print(_where_read(d))',
     '                if False:\n                    print(_where_read(d))'),
    ('CL3', "switch follow-ups F4 node-held's stale view says where it read",
     '            print("(no running node reads release requests here now: this view is from a node that has stopped)")'
     '\n            print(_where_read(d))',
     '            print("(no running node reads release requests here now: this view is from a node that has stopped)")'),
    ('CL3', "switch follow-ups F4 node-held's stale closed-only view says where it read",
     '                      "stopped)")\n                print(_where_read(d))', '                      "stopped)")'),
    ('CL3', 'switch follow-ups F4 node-release with no node running says where it read',
     '+ ("" if node_release.node_running(d) else "\\n" + _where_read(d)))', ')'),
    ('CL3', "switch follow-ups F4 (Sol) the state is labelled with this invocation's setting",
     '    state_source = (f"{supervisor_state.ENV} as set in this shell" if os.environ.get(supervisor_state.ENV) is not '
     'None', '    state_source = (f"{supervisor_state.ENV} as set in this shell" if False'),
    ('CL3', 'switch follow-ups F4 the location said is the board home, the log directory and the resolved state',
     '        state = supervisor_state.resolve(d).root', '        state = os.fspath(d)'),
    ('HS3', "C3-3 the hub shows a session's held launch",
     '    if held is not None:    # (C3-3)', '    if False:    # (C3-3)'),
]
