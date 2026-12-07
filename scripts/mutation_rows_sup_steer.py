"""Supervised steering's mutation rows (DESIGN_NOTES "Ownership C3-2b-6: supervised steering (test-driven only)"), in
scripts/mutation_rows_review_fixes.py's style: (file key, name, the exact text, what replaces it), one row per code
decision. steering-mutation-check.py loads them in its main(); tests/test_sup_steer_rows.py fails on a stale anchor.
Every row runs only the pins of its decision (`ONLY`). The keys are this module's own (never another module's)."""

_WORKTREES = ["tests/test_review_fixes_worktrees.py"]
_STORAGE = ["tests/test_review_fixes_storage.py"]

_STATUS = ["tests/test_review_fixes_status.py"]
_STEER = ["tests/test_sup_steering.py", "tests/test_supervised_facts.py"]

FILES = {"SSNG": "agent_comms/node_groups.py", "SSNS": "agent_comms/node_sessions.py",
         "SSST": "agent_comms/supervisor_state.py", "SSND": "agent_comms/node.py", "SSNH": "agent_comms/nodes.py",
         "SSAP": "agent_comms/api.py", "SSCL": "agent_comms/cli.py", "SSNR": "agent_comms/node_release.py",
         "SSSH": "agent_comms/session_host.py"}

ONLY = {"SSNG": _WORKTREES, "SSNS": _WORKTREES, "SSST": _STORAGE, "SSND": _STATUS, "SSNH": _STATUS, "SSAP": _STATUS,
        "SSCL": _STATUS, "SSNR": _STATUS, "SSSH": _STEER}

ROWS = [
    # Part 0, P2: creating a worktree under a checkout whose group is being stopped or held is made, as on main
    ('SSNG', 'P2 a creation skips only the ancestor rule',
     '                        if not creating and state in self._FENCE and any(mine.startswith(theirs.rstrip("/") + "/")',
     '                        if state in self._FENCE and any(mine.startswith(theirs.rstrip("/") + "/")'),
    ('SSNS', 'P2 a worktree is reserved as a creation',
     'self.host.groups.reserve_maintenance(path, token, why, creating=True)',
     'self.host.groups.reserve_maintenance(path, token, why)'),
    # Part 0, P3: a node starting in a reader's instant on its lock is not refused
    ('SSST', 'P3 a contended lock is asked for again for a moment',
     'if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES) or time.monotonic() >= give_up:',
     'if True:'),
    # Part 0, P4: how many waiters a held checkout's lists left out, carried both ways and shown
    ('SSND', 'P4 the node counts the waiters it cut',
     '            if cut:\n                e["waiting_cut"] = cut', '            if False:\n                e["waiting_cut"] = cut'),
    ('SSND', 'P4 the count is sent apart from the entry',
     '"waiting_cut": h.pop("waiting_cut")} for h in checkouts', '"waiting_cut": h.get("waiting_cut")} for h in checkouts'),
    ('SSND', 'P4 the count is the newest optional field',     # (re-anchored: C3-2b-5's supervisor status is newer)
     # (re-anchored again for C3-2c-b-2: `held_runs` is newest of all)
     '("held_runs", "supervisor", "held_checkouts_cut", "admission_closed", "held_checkouts",',
     '("held_runs", "supervisor", "admission_closed", "held_checkouts", "held_checkouts_cut",'),
    ('SSND', 'P4 a count the hub refused is not sent again',
     '            if cut and not self._cut_refused:', '            if cut:'),
    ('SSAP', 'P4 the hub route takes the count',
     # (re-anchored: C3-2b-5's supervisor follows it)
     'held_checkouts_cut=body.held_checkouts_cut,\n', '\n'),
    ('SSNH', 'P4 the hub keeps the count on its held checkout',
     '    held_checkouts = _with_cut(_held_checkouts(held_checkouts), held_checkouts_cut)',
     '    held_checkouts = _held_checkouts(held_checkouts)'),
    ('SSNH', 'P4 a malformed count is dropped',
     '                and type(c["waiting_cut"]) is int and 0 < c["waiting_cut"] <= 1_000_000):', '                ):'),
    ('SSNR', "P4 the person's view keeps the count",
     '\n                             | ({"waiting_cut": c["waiting_cut"]} if c.get("waiting_cut") else {}) for c in checkouts]',
     ' for c in checkouts]'),
    ('SSCL', 'P4 node-held says the count',
     '                  + (f"  (and {cut} more waiting, not listed)" if cut else ""))', '                  )'),
    # Q1 and Q2: the supervised steering stop, and each route that takes it
    ('SSSH', 'Q2 a supervised steering route stops by command before it decides',     # (re-anchored: Sol's cf4b4a5)
     '            if s.stopping_since is None and not self._sup_stop(s, now):\n                if s.sup_steer is None',
     '            if False:\n                if s.sup_steer is None'),
    ('SSSH', 'Q2 busy keeps the decision keyed to the launch, N and S',     # (re-anchored: Sol's review, finding 3)
     '                    s.sup_steer = key + (kind, why)', '                    s.sup_steer = None'),
    # (C3-2b-5, Part 0, P1; the independent review of #146) the route's reason is kept for the exit's settlement
    ('SSSH', "P1 a kept steering route's reason is bound to N for the exit's settlement",
     '                    s.sup_steer = key + (kind, why)\n                self._sup_keep_reason(s, why)',
     '                    s.sup_steer = key + (kind, why)\n                pass'),
    # (C3-2b-5, Part 0, P2 and P3; the independent review of #146)
    ('SSSH', 'P2 a kept decision for another N is dropped',
     '        if (launch is not s.launch or n is None or current != n\n                or (uuid',
     '        if (launch is not s.launch or n is None\n                or (uuid'),
    ('SSSH', 'P2 a kept decision for another S is dropped',
     '                or (uuid is not None and s.held is None and (s.steer is None or s.steer.uuid != uuid))):',
     '                or False):'),
    ('SSSH', "P3 a supervised cut's commit lets the slot go",
     '                self._fail(s, STEER_CUT, out)\n            s.steer = None\n            return',
     '                self._fail(s, STEER_CUT, out)\n            pass\n            return'),
    ('SSSH', 'Sol 1a2 f3 the first kept decision for a launch, N and S stands',
     '                if s.sup_steer is None or s.sup_steer[:3] != key:', '                if True:'),
    ('SSSH', "Sol cf4 the kept decision is made when a later route's call commits the stop",
     '            if kept is not None and kept[:3] == key:', '            if False:'),
    ('SSSH', 'Q2 the kept decision is made once the kept stop commits',
     '                    self._sup_steer_kept(s)     # (C3-2b-6, Q2', '                    pass     # (C3-2b-6, Q2'),
    ('SSSH', 'Q2 a kept decision keyed to another launch is dropped',
     '        if (launch is not s.launch or n is None or current != n', '        if (n is None or current != n'),
    ('SSSH', 'Q2 a kept decision is not made after the latch',
     '            if self.steer_stopped or (s.steer is not None and s.steer.stopping):\n                return\n'
     '            self._claimer = threading.get_ident()\n            try:\n                self._sup_steer_commit(s, kind',
     '            if False:\n                return\n'
     '            self._claimer = threading.get_ident()\n            try:\n                self._sup_steer_commit(s, kind'),
    ('SSSH', 'Q2 a supervised steering route is not taken after the latch',     # (re-anchored: Sol's cf4b4a5)
     '            if self.steer_stopped or (slot is not None and slot.stopping):\n                return False\n'
     '            n = s.held.end',
     '            if False:\n                return False\n'
     '            n = s.held.end'),
    ('SSSH', 'Q1 the steer cut of a supervised session is by command',
     '        if self._supervised(s):\n            # (C3-2b-6, Q1 and Q2) the supervised steering stop: what',
     '        if False:\n            # (C3-2b-6, Q1 and Q2) the supervised steering stop: what'),
    ('SSSH', 'Q1 the cutoff stop of a supervised session is by command',
     '        if self._supervised(s):\n            # (C3-2b-6, Q2) before `_reserves`',
     '        if False:\n            # (C3-2b-6, Q2) before `_reserves`'),
    ('SSSH', 'Q1 a cancel of a steering turn stops by command first',
     '            if self._supervised(s) and (drained or self._steering(s)):', '            if False:'),
    ('SSSH', "Q1 a failed steer write stops by command, N failed at the commit",
     '            if self._supervised(s) and steered is not None:', '            if False:'),
    ('SSSH', 'Q1 a supervised stop dated at the signal is not refused',
     "            if reserved or shutdown:\n                # (the reserved stop is C1's",
     "            if reserved or shutdown or at_signal:\n                # (the reserved stop is C1's"),
    ('SSSH', "Q1 the cut's decision fails N with STEER_CUT",
     '                self._fail(s, STEER_CUT, out)\n            s.steer = None\n            return',
     '                pass\n            s.steer = None\n            return'),
    # (Sol's review of 1a256be, finding 1) a supervised partial frame, Claude's included, is cut on the watchdog, no drain
    ('SSSH', "Sol 1a2 f1 the watchdog cuts a supervised session's Claude partial frame",
     '                            and not (watchdog and slot.holds and not self._supervised(s))\n',
     '                            and not (watchdog and slot.holds)\n'),
    ('SSSH', "Sol 1a2 f1 the watchdog's supervised cut reads nothing first",
     '                        self._steer_cut(s, self.clock(), out, drain=not watchdog)',
     '                        self._steer_cut(s, self.clock(), out, drain=True)'),
    ('SSSH', "Sol 1a2 f1 a supervised cut drains only when asked",
     '            if drain:       # (finding 1: never on the watchdog\'s thread)', '            if True:       # (finding 1'),
    # (Sol's review of 1a256be, finding 2) a stop intent whose shim never reports an end is bounded, ended HELD
    ('SSSH', 'Sol 1a2 f2 a stop intent with no terminal status is bounded',
     '        if s.stopping_since is not None and s.child is not None and s.child.shim_status is None:\n'
     '            return s.stopping_since + self.kill_grace',
     '        if False:\n            return s.stopping_since + self.kill_grace'),
    ('SSSH', "Sol 1a2 f2 the stop intent's bound runs from the end of the grace",
     '            return s.stopping_since + self.kill_grace', '            return s.stopping_since'),
    ('SSSH', "Sol 1a2 f2 the stop intent's expiry says so",
     '            reason = self.STOP_EXPIRED if stuck else self.PROOF_EXPIRED', '            reason = self.PROOF_EXPIRED'),
    ('SSSH', "Sol 1a2 f2 an ended session's stop intent is bounded too",
     '                        if (s.sup_expired is None and since is not None\n'
     '                                and now - since >= self.proof_deadline):',
     '                        if (s.sup_expired is None and s.sup_over_since is not None\n'
     '                                and now - s.sup_over_since >= self.proof_deadline):'),
    # Q4 and Q5: offers and modes, last; a stale offer refused where the capability is absent
    ('SSSH', 'Q4 a supervised session advertises what its CLI says',
     '        return providers.modes(s.provider)',
     '        return tuple(m for m in providers.modes(s.provider) if not s.supervised or m not in ("steer", "held"))'),
    ('SSSH', "Q4 a supervised session's offer takes a slot",
     '        if "steer" not in providers.modes(s.provider) or not isinstance(text, str):\n            # (C3-2b-6, Q5)',
     '        if "steer" not in providers.modes(s.provider) or not isinstance(text, str) or s.supervised:\n'
     '            # (C3-2b-6, Q5)'),
    ('SSSH', 'Q5 an offer whose capability is absent takes no slot',
     '        if "steer" not in providers.modes(s.provider) or not isinstance(text, str):\n            # (C3-2b-6, Q5)',
     '        if not isinstance(text, str):\n            # (C3-2b-6, Q5)'),
]
