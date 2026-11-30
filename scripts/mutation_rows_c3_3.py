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
    ('RS3', 'C3-3 no timeout releases: an expired watch holds for a person',
     '                    self.final[lid] = EXPIRED.format(seconds=self.watch_seconds)\n'
     '                    self.waiting.discard(lid)',
     '                    self.lift_owed.add(lid)'),
    ('RS3', 'C3-3 R5 a launch of another boot with no proof is handed over at once',
     '                if self.boot is None or r.boot != self.boot:', '                if False:'),
    ('RS3', 'C3-3 a stale completion acts on nothing',
     '            if lid not in self.pending:\n                continue        # (a stale completion',
     '            if False:\n                continue        # (a stale completion'),
    ('RS3', "C3-3 a worker's failure keeps the fence",
     '            except Exception:\n                kind, why = _RETRY, NOT_REMOVED',
     '            except Exception:\n                kind, why = _REMOVED, ""'),
    ('RS3', "C3-3 a person's release rechecks the record's identity",
     '        if current is None or current.cwd != r.cwd or os.path.realpath(checkout) != os.path.realpath(r.cwd):',
     '        if current is None:'),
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
