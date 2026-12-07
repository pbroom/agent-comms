"""Ownership C3-2b-5's mutation rows (DESIGN_NOTES "Ownership C3-2b-5: the switch"), in steering-mutation-check.py's
style: (file key, name, the exact text, what replaces it), one row per decision. The script loads them in its main().
Every row runs only the switch's own pins (`ONLY`); the end-to-end group is too slow for a row and is not among them."""

_SWITCH = ["tests/test_supervisor_switch.py", "tests/test_supervised_launch.py"]

FILES = {"DC5": "agent_comms/dispatch.py", "SH5": "agent_comms/session_host.py", "NS5": "agent_comms/node_sessions.py",
         "SC5": "agent_comms/shimchild.py", "N5": "agent_comms/node.py", "ND5": "agent_comms/nodes.py",
         "IL5": "scripts/install-launchagents.py", "HS5": "agent_comms/hosted.py", "AP5": "agent_comms/api.py",
         "SL5": "agent_comms/shimlaunch.py", "RD5": "agent_comms/report_delivery.py", "CL5": "agent_comms/cli.py",
         # (switch follow-ups, F6) run against their own small file only
         "SH6": "agent_comms/session_host.py", "SC6": "agent_comms/shimchild.py"}

ONLY = {"DC5": _SWITCH, "SH5": _SWITCH, "NS5": _SWITCH, "SC5": ["tests/test_supervisor_switch.py"],
        "N5": ["tests/test_supervisor_switch.py"], "ND5": ["tests/test_supervisor_switch.py"],
        "IL5": ["tests/test_supervisor_layout.py"], "HS5": ["tests/test_supervisor_switch.py"],
        "AP5": ["tests/test_supervisor_switch.py", "tests/test_delivery_d1.py"],
        "SL5": ["tests/test_supervisor_switch.py"], "RD5": ["tests/test_delivery_supervised.py"],
        "CL5": ["tests/test_supervisor_switch.py"], "SH6": ["tests/test_switch_followups.py"],
        "SC6": ["tests/test_switch_followups.py"]}

ROWS = [
    # K1: the key and the one construction point
    ('DC5', 'C3-2b-5 K1 the key is off by default', '    supervisor: bool = False', '    supervisor: bool = True'),
    ('SH5', 'C3-2b-5 K1 off builds nothing',
     '    if getattr(getattr(config, "sessions", None), "supervisor", False) is not True:\n        return None',
     '    if False:\n        return None'),
    ('NS5', 'C3-2b-5 K1 the runner is the production construction point',
     # (re-anchored: the takeover's K1, the node's resolved state passed in)
     '            host_kw["supervision"] = node_supervision(config, supervision_state, self.log_dir)',
     '            host_kw["supervision"] = None'),
    # K1 (the takeover): the location is the one resolver's, never decided by the switch
    ('N5', "C3-2b-5 K1 the node hands its runner the state its start took",
     '            supervision_state=self.state,', '            supervision_state=None,'),
    ('SL5', 'C3-2b-5 K1 the journal is at the resolved root',
     '    journal, owners = shimjournal.journal_for(state.root), Owners()',
     '    journal, owners = shimjournal.journal_for(state.data_dir), Owners()'),
    ('SL5', 'C3-2b-5 K1 the marker directory is the resolved one',
     '            marker = shimchild.make_marker_dir(state.markers)',
     '            marker = shimchild.make_marker_dir(os.path.join(state.data_dir, "supervisor-markers"))'),
    ('SL5', "C3-2b-5 K1 a location the resolver refused refuses supervised starts",
     '    if state.refusal is not None:\n        refusal = f"the node', '    if False:\n        refusal = f"the node'),
    ('SL5', 'C3-2b-5 K1 a root this node does not own refuses supervised starts',
     '    elif not state.root_owned:', '    elif False:'),
    # K2: no half states
    ('SH5', 'C3-2b-5 K2 a refused machine refuses every supervised start, never unsupervised',
     '                if self.supervision.refusal is not None:', '                if False:'),
    ('NS5', 'C3-2b-5 K2 a refused machine says so at its start',
     '        if sup is not None and sup.refusal is not None:', '        if False:'),
    ('SC5', 'C3-2b-5 K2 the readiness check judges the platform',
     '        if sys.platform != "darwin":\n            return PREFLIGHT_PLATFORM',
     '        if False:\n            return PREFLIGHT_PLATFORM'),
    ('SC5', "C3-2b-5 K2 the readiness check judges this boot's identity",
     '        if groupshim.boot_id() is None:\n            return PREFLIGHT_BOOT',
     '        if False:\n            return PREFLIGHT_BOOT'),
    ('SC5', "C3-2b-5 K2 the readiness check judges the runtime (B2)",
     '        found = shimtrust.writable_runtime(_PACKAGE_ROOT, python or sys.executable)\n        if found is not None:',
     '        found = shimtrust.writable_runtime(_PACKAGE_ROOT, python or sys.executable)\n        if False:'),
    ('SC5', 'C3-2b-5 K2 a readiness check that cannot be made refuses',
     '        return f"the supervisor\'s readiness could not be checked: {type(e).__name__}"', '        return None'),
    ('SC5', "C3-2b-5 K2 a marker directory its owner cannot write is refused, at the start and before a launch",
     '    if stat.S_IMODE(st.st_mode) & 0o700 != 0o700 or not os.access(path, os.R_OK | os.W_OK | os.X_OK):',
     '    if False:'),
    ('SH5', 'C3-2b-5 K2 the known checkouts are checked for diagnostics',     # (re-anchored: switch follow-ups F5)
     '            overlaps, failed = shimlaunch.checkout_diagnostics(known, journal_dir=journal.directory, '
     'marker_dir=marker)',
     '            overlaps, failed = [], []'),
    # (switch follow-ups, F5) what a session can be started in, judged as its launch judges it (re-anchored: Sol's
    # review, the diagnostics contained)
    ('SH5', 'switch follow-ups F5 a checkout root itself is not judged',
     '                known |= shimlaunch.checkouts_in_roots(',
     '                known |= {f"checkout root {i + 1}": v for i, v in enumerate(config.checkout_roots)}\n'
     '                known |= shimlaunch.checkouts_in_roots('),
    ('SH5', 'switch follow-ups F5 the checkouts in the roots that hold a component are judged',
     '            if getattr(config, "checkout_roots", None) and discovered is not None:', '            if False:'),
    ('SH5', "switch follow-ups F5 (Sol) the advisory diagnostics never abort the start",
     '        except Exception as e:\n            unchecked = (f"the known checkouts:',
     '        except ZeroDivisionError as e:\n            unchecked = (f"the known checkouts:'),
    ('SL5', "switch follow-ups F5 only a directory a session can be started in is taken from a root",
     '                if discovered(here):', '                if os.path.isdir(here):'),
    ('SL5', "switch follow-ups F5 (Sol) each ancestor is looked at once",
     '        while here not in seen:', '        while True:'),
    ('SL5', "switch follow-ups F5 (Sol) a check that raised is said apart, never as an overlap",
     '            unchecked.append(f"{name}: {type(e).__name__}")\n            continue',
     '            overlaps.append(f"{name}: not checked ({type(e).__name__})")\n            continue'),
    # (Sol's approval of 58787f4) a discovery probe that raised is said, never skipped silently
    ('SL5', "switch follow-ups F5 (Sol) a discovery probe that raised is carried out",
     '                if failed is not None:\n                    failed.append(',
     '                if False:\n                    failed.append('),
    ('SH5', "switch follow-ups F5 (Sol) a discovery probe that raised is said as not checked",
     'unchecked = tuple(overlaps), tuple(probes) + tuple(failed)', 'unchecked = tuple(overlaps), tuple(failed)'),
    ('NS5', "switch follow-ups F5 (Sol) a known checkout not checked is said",
     '        for line in (getattr(sup, "unchecked", ()) if sup is not None else ()):', '        for line in ():'),
    ('SL5', "switch follow-ups F5 a checkout in a root holding the state is found",
     '             + shimtrust.state_components(journal_dir, marker_dir))', '             + [])'),
    ('SL5', "switch follow-ups F5 the diagnostics judge the state as the launch does",
     'python or sys.executable,\n                                              journal_dir=journal_dir, '
     'marker_dir=marker_dir)',
     'python or sys.executable)'),
    # K4: status
    ('N5', 'C3-2b-5 K4 the hello carries the capability only with the key on',
     '        if sup is not None and not self._supervisor_refused:', '        if False:'),
    ('N5', "C3-2b-5 K4 an older hub's 422 drops the capability first",
     # (re-anchored after the merge of main: the list spans two lines, the supervisor status still first)
     # (re-anchored for C3-2c-b-2: `held_runs` is newer still, before it)
     'optional = [k for k in ("held_runs", "supervisor", "held_checkouts_cut", "admission_closed", "held_checkouts",',
     'optional = [k for k in ("held_runs", "held_checkouts_cut", "admission_closed", "held_checkouts", "supervisor",'),
    ('N5', 'C3-2b-5 K4 the node cuts and cleans its refusal as the hub keeps it',
     # (re-anchored: review R4; switch follow-ups F2, the one shared cleaner)
     '            said = None if sup.refusal is None else clean_refusal(sup.refusal)',
     '            said = None if sup.refusal is None else sup.refusal'),
    ('ND5', 'C3-2b-5 review R4 the hub cleans a refusal itself, whatever the node sent',
     # (re-anchored: switch follow-ups F2 and F3)
     '    why = clean_refusal(why) if isinstance(why, str) else None',
     '    why = why[:300] if isinstance(why, str) else None'),
    # (switch follow-ups, F2) one cleaner for the log line, the hello and the hub
    ('ND5', 'switch follow-ups F2 the shared cleaner drops every C* character',
     # (re-anchored for C3-2c-a P0-3: the bounded scan; the same mutant, every character kept)
     '        if not unicodedata.category(c).startswith("C"):\n            kept.append(c)',
     '        if True:\n            kept.append(c)'),
    ('NS5', "switch follow-ups F2 the node's start-up line says the refusal cleaned",
     '            said = clean_refusal(sup.refusal)\n            log.error(',
     '            said = sup.refusal\n            log.error('),
    # (switch follow-ups, F3) a reason that is not text: the capability kept, the reason omitted
    ('ND5', 'switch follow-ups F3 the hub keeps a valid capability whose reason is not text',
     '    why = value.get("refused")\n    why = clean_refusal(why)',
     '    why = value.get("refused")\n    if why is not None and not isinstance(why, str):\n        return None\n'
     '    why = clean_refusal(why)'),
    ('ND5', 'C3-2b-5 K4 the hub drops a malformed capability',
     '    if not isinstance(value, dict) or value.get("on") is not True or not set(value) <= {"on", "refused"}:',
     '    if not isinstance(value, dict):'),
    # (Sol's review of e7420b5, finding 3) a refusal cleaned to nothing keeps the capability, as the node says it
    ('ND5', 'C3-2b-5 review a refusal cleaned to nothing keeps the capability on the hub too',
     '    return {"on": True} | ({"refused": why} if why else {})',
     '    return None if why == "" else {"on": True} | ({"refused": why} if why else {})'),
    ('ND5', 'C3-2b-5 K4 the hub keeps the capability only when given',
     '    if supervisor is not None:\n        info["supervisor"] = supervisor',
     '    if True:\n        info["supervisor"] = supervisor'),
    # (Sol's review, finding 2: re-anchored) the label comes from the session's own status, never the capability
    ('ND5', "C3-2b-5 K4 a session is labelled supervised only from its own live process's status",
     '    if r.get("supervised") is True and r.get("pid") is not None and r.get("state") not in (None, "ended"):',
     '    if r.get("pid") is not None and r.get("state") not in (None, "ended"):'),
    ('HS5', 'C3-2b-5 K4 the hub clears the flag with every status taken without it',
     '                else:\n                    r.pop("supervised", None)', '                else:\n                    pass'),
    ('HS5', 'C3-2b-5 K4 the hub keeps the flag only with a process',
     '                if supervised is True and pid is not None:', '                if supervised is True:'),
    ('NS5', 'C3-2b-5 K4 a report carries supervised only to a hub that took the hello',
     '        if takes and len(status) > 5 and status[5]:', '        if len(status) > 5 and status[5]:'),
    ('NS5', 'C3-2b-5 K4 a hub that refuses supervised in a report gets it no more, and the report goes again',
     # (re-anchored: Sol's reviews of e7420b5, finding 1, and of 32236f0)
     '                    if self.refused_supervised(sgen):', '                    if True:'),
    # (Sol's review of e7420b5, finding 1, the ordinary path) the clear scoped to the send's hello generation
    ('NS5', "C3-2b-5 review an ordinary refusal clears the flag only under the hello it was sent under",
     '                    if self.refused_supervised(sgen):',
     '                    if not setattr(self, "hub_takes_supervised", False):'),
    # (Sol's review of 32236f0, finding 2, the ordinary path) said as established
    ('NS5', "C3-2b-5 review an ordinary refusal after a newer hello is said so",
     '                    else:\n                        log.warning("the hub refused the report for session %s with its '
     'supervised status (422): a "',
     '                    elif False:\n                        log.warning("the hub refused the report for session %s with '
     'its supervised status (422): a "'),
    ('NS5', "C3-2b-5 review a refusal under an older hello leaves a newer hello's answer",
     '            if gen != self.supervised_gen:\n                return False', '            if False:\n                return False'),
    ('NS5', "C3-2b-5 review every hello is a new generation",
     '            self.supervised_gen += 1', '            pass'),
    ('N5', "C3-2b-5 K4 the hub takes supervised only after it took the hello's supervisor",
     # (re-anchored: Sol's review of e7420b5, finding 1, the hello's answer a new generation)
     '            self.sessions.hello_took_supervisor("supervisor" in body)',
     '            self.sessions.hello_took_supervisor(True)'),
    ('AP5', "C3-2b-5 K4 the route passes supervised only when sent (main's call otherwise)",
     # (re-anchored: the route's call is main's again, `supervised` added to `extra` only when sent)
     '        if body.supervised is not None:\n            extra["supervised"] = body.supervised',
     '        if True:\n            extra["supervised"] = body.supervised'),
    ('NS5', "C3-2b-5 review R7 a refused report carrying supervised is not said refused for its steering modes",
     '                elif "supervised" in payload:\n', '                elif False:\n'),
    ('NS5', "C3-2b-5 review R5 a supervised process's status says so",
     'self.host.modes(sid), bool(getattr(s, "supervised", False) and s.child is not None))',
     'self.host.modes(sid), False)'),
    ('NS5', "C3-2b-5 review R5 an ordinary process's status never says so",
     'self.host.modes(sid), bool(getattr(s, "supervised", False) and s.child is not None))',
     'self.host.modes(sid), s.child is not None)'),
    ('NS5', "C3-2b-5 K4 a supervised session reports its CLI's pid",
     '        if pid is None and getattr(s, "supervised", False):', '        if False:'),
    # (the PR's automated review, P2) the journal-backed report carries the flag by the same rule
    ('RD5', 'C3-2b-5 P2 a journalled report carries supervised with its status',
     '            body |= r._supervised_field(status, r.hub_takes_supervised)', '            pass'),
    ('RD5', 'C3-2b-5 P2 a journalled report carries it only to a hub that took the hello',
     'r._supervised_field(status, r.hub_takes_supervised)', 'r._supervised_field(status, True)'),
    # (re-anchored: Sol's review of e7420b5, findings 1 and 2) its last rung, after the mode rungs, within the
    # journal's own limits
    ('RD5', 'C3-2b-5 P2 a journalled report refused for it as its last mode rung goes again without it',
     '                if fallback is None and status_code == 422 and "supervised" in rungs[0]:',
     '                if False and "supervised" in rungs[0]:'),
    ('RD5', 'C3-2b-5 P2 a journalled refusal of it stops it for this hub',     # (re-anchored: review of 32236f0)
     '                    unsupervised = r.refused_supervised(sgen)', '                    unsupervised = False'),
    # (Sol's review of e7420b5, finding 1) the mode rungs first, `supervised` intact; the clear scoped to the hello
    ('RD5', "C3-2b-5 review a journalled report's mode rungs go first, the flag intact",
     '                fallback = rungs[1] if len(rungs) > 1 else None\n                if fallback is None and status_code',
     '                fallback = None\n                if fallback is None and status_code'),
    ('RD5', "C3-2b-5 review a journalled refusal clears the flag only under the hello it was sent under",
     # (re-anchored: review of 32236f0)
     'unsupervised = r.refused_supervised(sgen)', 'unsupervised = not setattr(r, "hub_takes_supervised", False)'),
    # (Sol's review of 32236f0, finding 1) the rung without `supervised` is the report as first built
    ('RD5', "C3-2b-5 review a journalled report's first form is kept from its begin",
     '                    self.origin[sid] = (body["seq"], body)', '                    pass'),
    # (Sol's approval of e638b42, its should) only a report carrying `supervised` keeps it
    ('RD5', "C3-2b-5 review only a report carrying supervised keeps its first form",
     '                    if "supervised" in body:    # (only such a report reaches `_unreduced`',
     '                    if True:    # (only such a report reaches `_unreduced`'),
    ('RD5', "C3-2b-5 review the rung without supervised is the report as first built",
     '        if first is not None and seq == sent.get("seq"):', '        if False:'),
    ('RD5', "C3-2b-5 review after a restart the rung without supervised takes the journal's own events",
     '        if held is None or len(held) < attempt.events or len(sent["events"]) != attempt.events:',
     '        if True:'),
    # (finding 2) said once the journal decided
    ('RD5', "C3-2b-5 review a journalled refusal of supervised is said as the journal decided",
     'self._said_unsupervised(sid, unsupervised, decision.kind == rj.FALLBACK)',
     'self._said_unsupervised(sid, unsupervised, True)'),
    # (switch follow-ups, F1) the rebuild after a restart drops the fields the hub does not take, as `_body` does
    ('RD5', "switch follow-ups F1 the rebuild after a restart drops a field the hub does not take",
     '{k: v for k, v in e.items() if k not in drop} for e in held[:attempt.events]]}',
     'e for e in held[:attempt.events]]}'),
    # (switch follow-ups, F6) a CLOSED command channel: INFO in the expected order, WARNING otherwise
    ('SH6', 'switch follow-ups F6 a channel closed in the expected order is not a warning',
     '            if let_go is not None and let_go():', '            if False:'),
    ('SH6', 'switch follow-ups F6 a channel closed otherwise is still a warning',
     '            if let_go is not None and let_go():', '            if True:'),
    ('SC6', "switch follow-ups F6 the capability carries the handle's fact",
     '        return ShimCommands(self.try_command, self.let_go)', '        return ShimCommands(self.try_command)'),
    # (re-done for Sol's review: the facts captured at the command, an abnormal exit not the expected order)
    ('SC6', "switch follow-ups F6 a supervisor seen to end with its marker is the expected order",
     '                self._closed_expected = type(status) is int and status in EXPECTED_EXITS',
     '                self._closed_expected = False'),
    ('SC6', "switch follow-ups F6 an abnormal observed exit is not the expected order",
     '                self._closed_expected = type(status) is int and status in EXPECTED_EXITS',
     '                self._closed_expected = type(status) is int'),
    ('SC6', "switch follow-ups F6 the facts are the command's, never recomputed after it",
     '        return self._closed_expected\n',
     '        return self._closed_expected or (type(self._status) is int and self._status in EXPECTED_EXITS)\n'),
    ('SC6', "switch follow-ups F6 the node's own close is the expected order",
     '                    self._closed_expected = self._cmd is None and self._went',
     '                    self._closed_expected = False'),
    # (review of #147, R9) `board session show` says supervision in one line
    ('CL5', 'C3-2b-5 review R9 session show says supervision in one plain line',
     '    if s.get("supervised") is True or isinstance(sup, dict):', '    if False:'),
    # K6: the layout
    ('IL5', 'C3-2b-5 K6 the installer extracts the snapshot under umask 022',
     '            old_umask = os.umask(0o022)', '            old_umask = os.umask(os.umask(0))'),
]
