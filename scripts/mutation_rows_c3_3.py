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
        "RS3": _RESTORE, "NRL": _HELD, "NDH": _HELD, "N3": _HELD, "HS3": _HELD, "CL3": _HELD}

ROWS = [
    # the evidence protocol: the shim's attestation, the handle's check of it, the record's verifiers, the proof
    ('GS3', 'C3-3 the restart attestation is bound to its outcome',
     'hmac.new(key, RESTART_DOMAIN + outcome.encode("ascii"), hashlib.sha256)',
     'hmac.new(key, RESTART_DOMAIN, hashlib.sha256)'),
    ('SC3', "C3-3 the living node's marker read checks the restart attestation",
     '                or not hmac.compare_digest(groupshim.restart_value(key, rec["outcome"]), restart)):',
     '                or False):'),
    ('SL3', 'C3-3 the record keeps the restart verifiers before GO',
     'verifiers=restart_verifiers(lid, out.handle), session=session)', 'verifiers=None, session=session)'),
    ('SL3', 'C3-3 the record keeps its owning session',
     'verifiers=restart_verifiers(lid, out.handle), session=session)',
     'verifiers=restart_verifiers(lid, out.handle), session=None)'),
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
    ('RS3', 'C3-3 no timeout releases: an expired watch holds for a person (re-anchored: Sol finding 2)',
     '                self.final[lid] = EXPIRED.format(seconds=self.watch_seconds)\n'
     '                self.waiting.discard(lid)',
     '                self.removing.add(lid)\n                self.waiting.discard(lid)'),
    ('RS3', 'C3-3 R5 another boot is handed over at once, even with a valid proof (re-anchored: Sol finding 1)',
     '            if boot is None or r.boot != boot:', '            if False:'),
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
    ('RS3', "Sol finding 3 a person's authorized removal is kept across a failed sync",
     '        # (_NO_PROOF: watched on, until the deadline; _RETRY: asked again on the next poll, the fence kept)',
     '        elif kind == _RETRY and lid in self.removing and lid in self.final:\n'
     '            self.removing.discard(lid)\n            self._asked[lid] = self.pending[lid].cwd'),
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
    ('RS3', 'C3-3 an empty journal builds no watch',
     '    if not records:\n        return None', '    if False:\n        return None'),
    ('RS3', 'C3-3 the inbox writes the held view for the person',
     '            node_release.publish(self.data_dir, snapshot)', '            pass'),
    # the person's files
    ('NRL', "C3-3 a request needs the person's confirmation that the group is gone",
     '                and body["v"] == REQUEST_VERSION and body["group_gone"] is True',
     '                and body["v"] == REQUEST_VERSION'),
    ('NRL', 'C3-3 a request is consumed when read',
     '        try:\n            os.unlink(path)\n        except OSError:\n            continue',
     '        try:\n            pass\n        except OSError:\n            continue'),
    ('CL3', 'C3-3 board node-release needs --confirm-gone', '    if not a.confirm_gone:', '    if False:'),
    ('CL3', 'C3-3 board node-release asks only for a launch the node holds for that checkout',
     '    if not any(h["launch"] == a.launch and os.path.realpath(h["checkout"]) == checkout for h in held or []):',
     '    if False:'),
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
     'optional = [k for k in ("held_launches", "usage", "homes") if k in body]',
     'optional = [k for k in ("usage", "homes") if k in body]'),
    ('HS3', "C3-3 the hub shows a session's held launch",
     '    if held is not None:    # (C3-3)', '    if False:    # (C3-3)'),
]
