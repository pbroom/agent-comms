"""Ownership C3-2c-b's mutation rows (DESIGN_NOTES "Ownership C3-2c-b: the hub owns a supervised run's attempt
(dark)"), in steering-mutation-check.py's style: (file key, name, the exact text, what replaces it), one row per
decision. The script loads them in its main(). Every row runs only its own pins (`ONLY`)."""

_RUNS = ["tests/test_supervised_runs.py"]
_FOUND = ["tests/test_c3_2c_b_foundations.py"]

FILES = {"N8": "agent_comms/node.py", "NR8": "agent_comms/node_runs.py",
         # the inert foundations: the version-4 record, the outbox, the hub's attempt decisions
         "SJ8": "agent_comms/shimjournal.py", "SL8": "agent_comms/shimlaunch.py", "RO8": "agent_comms/run_outbox.py",
         "RA8": "agent_comms/run_attempts.py"}

ONLY = {"N8": _RUNS, "NR8": _RUNS, "SJ8": _FOUND, "SL8": _FOUND + _RUNS, "RO8": _FOUND, "RA8": _FOUND}

# (C3-2c-b-2, Part 1) the node side wired: each row against the PR's node-side pins and 2c-a's
_NODE = ["tests/test_c3_2c_b_2_node.py", "tests/test_supervised_runs.py", "tests/test_c3_2c_b_foundations.py"]
FILES |= {"N9": "agent_comms/node.py", "NR9": "agent_comms/node_runs.py", "SR9": "agent_comms/shimrestore.py"}
ONLY |= {"N9": _NODE, "NR9": _NODE, "SR9": _NODE}

# (C3-2c-b-3, Part 1) the hub side wired: each row against the PR's hub-side pins and main's node protocol pins
_HUB = ["tests/test_c3_2c_b_3_hub.py", "tests/test_nodes.py", "tests/test_c3_2c_b_3_forward_db.py"]
FILES |= {"HN10": "agent_comms/nodes.py", "HA10": "agent_comms/api.py", "DS10": "agent_comms/dispatch.py"}
ONLY |= {"HN10": _HUB, "HA10": _HUB, "DS10": _HUB + ["tests/test_dispatch.py"]}

ROWS = [
    # Part 0, from the independent review of #149
    ('NR8', 'C3-2c-b P0-1 a run owner thread that died is replaced (liveness, not existence)',
     '        if self.alive() or self.ended:\n            return\n        self.thread = None\n',
     '        if self.thread is not None or self.ended:\n            return\n        self.thread = None\n'),
    ('NR8', "C3-2c-b P0-1 no GO while the run owner's thread is not alive",
     '        if not node.run_owner.alive():      # (C3-2c-b, P0-1',
     '        if node.run_owner.thread is None:      # (C3-2c-b, P0-1'),
    ('NR8', "C3-2c-b P0-2 a step after the launch's return never reaches main's failure handler",
     '    try:\n        step()\n        return\n    except Exception as e:',
     '    try:\n        step()\n        return\n    except ZeroDivisionError as e:'),
    ('N8', "C3-2c-b P0-3 the shutdown's grace waits for a supervised attempt",
     '        return (any((l.sup.state != node_runs.RELEASED) if l.sup is not None else l.child.poll() is None',
     '        return (any((False) if l.sup is not None else l.child.poll() is None'),
    # the version-4 record (B4)
    ('SJ8', 'C3-2c-b a version-3 record never carries a hub attempt',
     '        want = {"run_id", "attempt"} | ({"hub_attempt"} if version == HUB_RECORD_VERSION else set())',
     '        want = {"run_id", "attempt"} | ({"hub_attempt"} if "hub_attempt" in owner else set())'),
    ('SJ8', "C3-2c-b a version-4 record's hub attempt is well-formed",
     '            if not is_attempt_id(owner["hub_attempt"]):', '            if False:'),
    ('SL8', "C3-2c-b a hub attempt is a run's and well-formed, or the launch refuses",
     '    if hub_attempt is not None and (run is None or not shimjournal.is_attempt_id(hub_attempt)):',
     '    if False:'),
    ('SL8', 'C3-2c-b a launch given a hub attempt commits it in a version-4 record',
     '        if hub_attempt is not None:     # (C3-2c-b: the hub\'s attempt beside the run, version 4)',
     '        if False:     # (C3-2c-b: the hub\'s attempt beside the run, version 4)'),
    # the outbox (B7, B8, B9)
    ('RO8', 'C3-2c-b a prepared disposition is never taken as sent',
     '        if old is not None and old.phase == PREPARED:\n            raise ValueError("a prepared disposition was never sent")',
     '        if False:\n            raise ValueError("a prepared disposition was never sent")'),
    ('RO8', 'C3-2c-b prepare is idempotent and never regresses a sendable disposition',
     '        if old is not None:\n            if old.launch_id != d.launch_id',
     '        if False:\n            if old.launch_id != d.launch_id'),
    ('RO8', 'C3-2c-b a restart keeps a disposition prepared while its record is in the journal',   # (re-anchored: b-2)
     '                    gone = _absent(journal.directory) or journal.get(d.launch_id) is None',
     '                    gone = True'),
    ('RO8', "C3-2c-b a restart syncs the journal's directory before a disposition is sendable",
     '                        journal.remove(d.launch_id, unlink=False)\n', ''),
    ('RO8', 'C3-2c-b a refused disposition stays visible',
     '        new = Disposition(**(asdict(old) | {"phase": REFUSED, "refused_status": int(status)}))\n'
     '        self._store(new)',
     '        new = Disposition(**(asdict(old) | {"phase": REFUSED, "refused_status": int(status)}))\n'
     '        os.unlink(self._path(hub_attempt))'),
    ('RO8', 'C3-2c-b an unreadable outbox entry is kept and said',
     '            except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:\n                what',
     '            except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:\n'
     '                os.unlink(os.path.join(self.directory, name))\n                what'),
    # the hub's attempt decisions (B2, B9, item 3)
    ('RA8', 'C3-2c-b a report naming another attempt is stale, before the terminal shortcut',     # (re-anchored: b-2)
     '    if attempt != r["attempt"]:\n        return r, STALE\n', ''),
    ('RA8', 'C3-2c-b a duplicate terminal report or a late hold never regresses a release',     # (re-anchored: b-2)
     '    if released(r):\n        return r, None          # (a duplicate',
     '    if False:\n        return r, None          # (a duplicate'),
    ('RA8', 'C3-2c-b silence never ends a supervised run',
     '    return isinstance(r, dict) and not supervised(r)', '    return isinstance(r, dict)'),
    ('RA8', 'C3-2c-b a supervised run settles only once its attempt is released',   # (re-anchored: finding 3)
     '        return identity_ok(r) and released(r) and r.get("state") == "ended"',
     '        return identity_ok(r) and r.get("state") == "ended"'),
    ('RA8', 'C3-2c-b a stop of a supervised run is an intent, never an end',
     '    return dict(r) | {"stop": how, "updated_at": now}, None',
     '    return dict(r) | {"stop": how, "state": "ended", "updated_at": now}, None'),
    ('RA8', 'C3-2c-b a stop naming another attempt is stale',
     '    if attempt is not None and attempt != r.get("attempt"):\n        return None, STALE',
     '    if False:\n        return None, STALE'),
    ('RA8', 'C3-2c-b a confirmed no-GO is released as stopped before start',
     '"stopped before start" if go is False else None', 'None'),
    # Sol's review of 2079517
    ('NR8', 'Sol 2079517 2 the P0-2 recovery is guarded too',     # (re-anchored: review of 06af4bf, the attempt passed)
     '        _recover(node, rid, la, why, grace, timeout, bound, browser_out, cwd, hub_attempt)\n    except Exception as e:',
     '        _recover(node, rid, la, why, grace, timeout, bound, browser_out, cwd, hub_attempt)\n'
     '    except ZeroDivisionError as e:'),
    ('RO8', 'Sol 2079517 1 an existing entry is made durable before it is answered as success',   # (re-anchored: 164459f)
     '            self._durable()\n            return old\n        d = Disposition(',
     '            return old\n        d = Disposition('),
    ('RO8', 'Sol 2079517 1 the record removal is asked only after the prepare returned',
     # (re-anchored for Sol's approval of b4136c0, finding 1: the acknowledgment is read into `ack`)
     '        self.prepare(d)\n        ack = remove()\n', '        ack = remove()\n        self.prepare(d)\n'),
    ('RO8', 'Sol 2079517 4 a scan never removes a temporary file',
     '            if name == FINDER_FILE or _TMP.fullmatch(name):\n                continue',
     '            if _TMP.fullmatch(name):\n                os.unlink(os.path.join(self.directory, name))\n'
     '                continue\n            if name == FINDER_FILE:\n                continue'),
    ('RO8', 'Sol 2079517 4 the start-up sweep removes a left temporary file',
     '                    os.unlink(os.path.join(self.directory, name))\n                except OSError:\n'
     '                    pass\n\n    def reconcile',
     '                    pass\n                except OSError:\n                    pass\n\n    def reconcile'),
    ('RO8', 'Sol 2079517 4 each write has a temporary name of its own',
     'f".{secrets.token_hex(8)}.tmp"', '".0000000000000000.tmp"'),
    ('RA8', 'Sol 2079517 3 the supervised marker is ownership, whatever its identity',     # (re-anchored: b4136c0 2)
     '    return isinstance(r, dict) and marker is not None and marker is not False', '    return identity_ok(r)'),
    ('RA8', 'Sol 2079517 3 an invalid identity takes no report',
     '    if not identity_ok(r):\n        return r, INVALID', '    if False:\n        return r, INVALID'),
    ('RA8', 'Sol 2079517 3 an invalid identity never settles',
     '        return identity_ok(r) and released(r) and r.get("state") == "ended"',
     '        return released(r) and r.get("state") == "ended"'),
    # the lost report at shutdown (2c-a's code; Option A ruled)
    ('NR8', 'C3-2c-b a released attempt is queued for the loop before it is seen RELEASED',
     '        sr.settle(exit_code=code)\n        self.done.put(sr)\n        sr.settle(state=RELEASED, reason=None)\n'
     '        try:\n            if h is not None:\n                h.close()       # (its supervisor is over: its pipes)\n'
     '        except Exception:\n            pass',
     '        sr.settle(exit_code=code)\n        sr.settle(state=RELEASED, reason=None)\n'
     '        try:\n            if h is not None:\n                h.close()       # (its supervisor is over: its pipes)\n'
     '        except Exception:\n            pass\n        self.done.put(sr)'),
    # Sol's approval of b4136c0
    ('RO8', 'Sol b4136c0 1 only the explicit acknowledgment of a durable removal makes a disposition sendable',
     '        if not (type(ack) is str and ack == RECORD_REMOVED):', '        if not ack:'),
    ('RA8', 'Sol b4136c0 2 the ownership marker is checked by identity, never equality',
     '    return isinstance(r, dict) and marker is not None and marker is not False',
     '    return isinstance(r, dict) and marker not in (None, False)'),
    ('RO8', 'Sol b4136c0 3 the retry path sweeps nothing (only the start-up reconciliation does)',
     # (re-anchored for C3-2c-b-2, P0-8: the problems are kept)
     '        entries, problems = self.load()', '        self.sweep_temporaries()\n        entries, problems = self.load()'),
    ('RO8', 'Sol b4136c0 3 the retry path resumes only the attempts it is given',
     # (re-anchored: Sol's check of 72ec6de, `skip` after it)
     '            if d.phase == PREPARED and (only is None or d.hub_attempt in only) and',
     '            if d.phase == PREPARED and'),
    # C3-2c-b-2, Part 0 (the independent review of #150 and Sol's notes)
    ('RO8', 'C3-2c-b-2 P0-1 a missing journal directory holds no record',
     '                    gone = _absent(journal.directory) or journal.get(d.launch_id) is None',
     '                    gone = journal.get(d.launch_id) is None'),
    ('RO8', 'C3-2c-b-2 P0-2 no public way to make a disposition sendable',
     '    def release(self, d: Disposition', '    sendable = _sendable\n\n    def release(self, d: Disposition'),
    ('RA8', 'C3-2c-b-2 P0-3 an ended record without its release refuses the release',
     '        return r, INVALID\n    out = dict(r)', '        return r, None\n    out = dict(r)'),
    ('RA8', 'C3-2c-b-2 P0-4 apply checks its own report',
     '    if check_report(state, attempt, disposition, reason, go, released_by, exit_code) is not None:\n'
     '        return r, MALFORMED',
     '    if False:\n        return r, MALFORMED'),
    ('RA8', 'C3-2c-b-2 P0-8 a report\'s go is a boolean by identity',
     '    return v is None or v is True or v is False', '    return v in (None, True, False)'),
    ('RA8', 'C3-2c-b-2 P0-8 a report\'s exit code is a 32-bit integer',
     '    if exit_code is not None and (type(exit_code) is not int or not -(2 ** 31) <= exit_code < 2 ** 31):',
     '    if False:'),
    ('RO8', 'C3-2c-b-2 P0-8 an outbox entry\'s go is a boolean by identity',
     '    if not (go is None or go is True or go is False) or rec["by"]', '    if go not in (None, True, False) or rec["by"]'),
    ('RO8', 'C3-2c-b-2 P0-8 an existing sendable entry is made durable before it is answered',
     '        if old.phase != PREPARED:\n            self._durable()\n            return old',
     '        if old.phase != PREPARED:\n            return old'),
    ('RO8', 'C3-2c-b-2 P0-8 only the acknowledgment\'s exact type is taken',
     '        if not (type(ack) is str and ack == RECORD_REMOVED):', '        if not (ack == RECORD_REMOVED):'),
    ('SJ8', 'C3-2c-b-2 P0-8 a hub attempt on a record before version 4 is refused',
     '        if self.hub_attempt is not None and self.version != HUB_RECORD_VERSION:', '        if False:'),
    ('NR8', 'C3-2c-b-2 P0-5 handed over is decided on attached and the launch\'s lifecycle',
     '    if sr is not None and not sr.accepting and (not sr.attached or la.lifecycle != shimlaunch.Launch.ABANDONED):',
     '    if sr is not None and not sr.accepting:'),
    ('NR8', 'C3-2c-b-2 P0-5 the writer is let go of apart from the abandon',
     '    except Exception as e:\n        log.warning("run %s: abandoning its supervised launch raised (%s)", rid, '
     'hostlog.facts(e))\n    try:\n        shimlaunch.let_go(la)',
     '        shimlaunch.let_go(la)\n    except Exception as e:\n        log.warning("run %s: abandoning its supervised '
     'launch raised (%s)", rid, hostlog.facts(e))\n    try:\n        pass'),
    ('N8', 'C3-2c-b-2 P0-6 the run owner is ended and its last steps taken before the final read',
     '            self.run_owner.finish(node_runs.OWNER_JOIN_SECONDS)\n', ''),
    # C3-2c-b-2, Part 1: (a) which assignments run supervised (ruling 1)
    ('N9', "C3-2c-b-2 an unmarked assignment is main's, seam or not",
     '            if hub_attempt is not None:\n                # (C3-2c-a) THE seam',
     '            if self.run_sup is not None:\n                # (C3-2c-a) THE seam'),
    ('N9', 'C3-2c-b-2 a marked assignment without one valid attempt fails closed',
     '        if r.get("supervised") is not None and (hub_attempt is None or self.run_sup is None):', '        if False:'),
    ('N9', 'C3-2c-b-2 a marked assignment on a node without the seam fails closed',
     '        if r.get("supervised") is not None and (hub_attempt is None or self.run_sup is None):',
     '        if r.get("supervised") is not None and hub_attempt is None:'),
    # (b) the attempt through GO, stops and reports
    ('NR9', 'C3-2c-b-2 the GO read requires this very attempt',
     '                and hub_attempt_of(mine[0]) == attempt)', '                )'),
    ('NR9', 'C3-2c-b-2 a malformed mark at GO is no word',
     '        if mine and mine[0].get("supervised") is not None and hub_attempt_of(mine[0]) is None:', '        if False:'),
    ('NR9', "C3-2c-b-2 a stop in the running report's answer is asked at once",
     '    elif isinstance(ack, dict) and ack.get("stop") in ("terminate", "kill") and ack.get("attempt") == sr.hub_attempt:',
     '    elif False:'),
    ('N9', 'C3-2c-b-2 a stop naming another attempt is ignored',
     '                    if local.sup is None or node_runs.hub_attempt_of(r) == local.sup.hub_attempt:',
     '                    if True:'),
    ('N9', 'C3-2c-b-2 a stop before any start is a no-GO release naming the attempt',
     '                                node_runs.no_go(self, rid, node_runs.hub_attempt_of(r), "stopped before start")',
     '                                self._report(rid, "ended", error="stopped before start")'),
    # (c) prepare, durable removal, sendable
    ('NR9', 'C3-2c-b-2 a live or parked release goes through the outbox',
     '                if sr.hub_attempt is None or sr.retry or outbox is None:', '                if True:'),
    ('NR9', 'C3-2c-b-2 only a confirmed durable removal is the acknowledgment',
     '                    return run_outbox.RECORD_REMOVED if got in DURABLY_REMOVED else got',
     '                    return run_outbox.RECORD_REMOVED'),
    ('SR9', 'C3-2c-b-2 a restored release goes through the outbox',
     '        if self.outbox is not None and r.hub_attempt is not None and r.run is not None:', '        if False:'),
    ('SR9', 'C3-2c-b-2 a restored disposition is sendable only on a confirmed removal',
     '        if d is not None and kind == _REMOVED:', '        if d is not None:'),
    # (d) restart reconciliation, resume, replay
    ('N9', 'C3-2c-b-2 the outbox is reconciled at the start, before any worker',
     # (re-anchored: Sol's check of 72ec6de, the restored attempts skipped)
     '                entries, problems = self.outbox.reconcile(\n                    self.run_sup.journal, skip=',
     '                entries, problems = self.outbox.resume(\n                    self.run_sup.journal, skip='),
    ('NR9', 'C3-2c-b-2 the loop resumes no attempt a live owner holds',
     '        only = {d.hub_attempt for d in loaded if d.phase == run_outbox.PREPARED and d.hub_attempt not in live}',
     '        only = {d.hub_attempt for d in loaded if d.phase == run_outbox.PREPARED}'),
    ('NR9', 'C3-2c-b-2 the loop sends no attempt a live owner holds',
     '        if d.phase != run_outbox.SENDABLE or d.hub_attempt in live:', '        if d.phase != run_outbox.SENDABLE:'),
    ('NR9', 'C3-2c-b-2 a release is taken only on its exact acknowledgment',
     '    return (isinstance(ack, dict) and ack.get("attempt") == d.hub_attempt and isinstance(disp, dict)\n'
     '            and disp.get("state") == RELEASED)',
     '    return isinstance(ack, dict)'),
    ('NR9', 'C3-2c-b-2 a release the hub refuses for good is kept, refused',     # (re-anchored: review of 06af4bf)
     '            if _outbox_step(lambda: outbox.refused(d.hub_attempt, status)):',
     '            if _outbox_step(lambda: outbox.taken(d.hub_attempt)):'),
    # item 5 and B12: restore and the hello
    ('NR9', 'C3-2c-b-2 a restored attempt is reported stopping or held once per change',
     '        if node._held_said.get(rid) != f"{state}:{reason}":', '        if True:'),
    ('N9', 'C3-2c-b-2 the hello names held runs apart',
     '            if runs and not self._held_runs_refused:', '            if False:'),
    ('N9', 'C3-2c-b-2 a hub that refused the held runs is not sent them again',
     '                self._held_runs_refused = True\n            elif field == "supervisor":',
     '                pass\n            elif field == "supervisor":'),
    # Sol's review of 7dc7ffd
    ('N9', 'Sol 7dc7ffd 1 a supervised failure before its launch is a no-GO release',
     '            if hub_attempt is not None:\n                # (C3-2c-b-2, Sol\'s review of 7dc7ffd, finding 1)',
     '            if False:\n                # (C3-2c-b-2, Sol\'s review of 7dc7ffd, finding 1)'),
    ('SR9', 'Sol 7dc7ffd 2 a version-4 record is kept where its release cannot be recorded',
     '        if r.hub_attempt is not None and self.outbox is None:', '        if False:'),
    ('NR9', "Sol 7dc7ffd 3 the exit code from the verified marker before the disposition is prepared",
     '    if code is None and getattr(evidence, "kind", None) == "empty" and isinstance(record, dict) \\',
     '    if False and getattr(evidence, "kind", None) == "empty" and isinstance(record, dict) \\'),
    ('RO8', 'Sol 7dc7ffd 4 only FileNotFoundError is absence',
     '    except FileNotFoundError:\n        return True\n    return False\n\n\ndef outbox_for',
     '    except OSError:\n        return True\n    return False\n\n\ndef outbox_for'),
    ('NR9', 'Sol 7dc7ffd 5 the last fields are sealed before the first send',     # (re-anchored: Sol 5c52fcf)
     '                d = outbox.seal(d.hub_attempt, error, checkout_state(d.cwd) if d.cwd is not None else None) or d\n'
     '        except Exception as e:\n'
     '            log.warning("the run outbox could not be written (%s); asked again on the next pass", '
     'hostlog.facts(e))\n'
     '            continue\n'
     '        if not d.sealed:\n'
     '            continue',
     '                pass\n'
     '        except Exception as e:\n'
     '            log.warning("the run outbox could not be written (%s); asked again on the next pass", '
     'hostlog.facts(e))\n'
     '            continue'),
    # the PR bot's finding on 06af4bf
    ('RO8', 'PR bot 06af4bf the entry limit is sized from the accepted fields\' bounds',
     'ENTRY_MAX = ESCAPED * (ERROR_LIMIT + DETAIL_LIMIT + 2 * PATH_LIMIT) + RUN_ID_LIMIT + FIXED_MAX',
     'ENTRY_MAX = 4096'),
    ('RO8', 'PR bot 06af4bf seal cuts the error before it is sealed',
     '            new = Disposition(**(asdict(new) | {"error": new.error[:ERROR_LIMIT]}))', '            pass'),
    ('RO8', 'PR bot 06af4bf seal never keeps a checkout it cannot store',
     '"checkout": checkout if _checkout_ok(checkout) else None}))', '"checkout": checkout}))'),
    ('NR9', 'PR bot 06af4bf a live cwd no entry can hold is left out, the outcome still written',
     'cwd=run_outbox.storable_cwd(sr.cwd) if sr.attached else None)', 'cwd=sr.cwd if sr.attached else None)'),
    ('SR9', 'PR bot 06af4bf a restored cwd no entry can hold is left out, the outcome still written',
     'cwd=run_outbox.storable_cwd(r.cwd))', 'cwd=r.cwd)'),
    ('RO8', 'Sol dd7d687 the refusal status is None outside REFUSED and a 4xx int in it',
     '    if not ((type(st) is int and 400 <= st < 500) if rec["phase"] == REFUSED else st is None):',
     '    if (rec["phase"] == REFUSED) != (type(st) is int and 400 <= st < 500):'),
    # the independent review of 06af4bf
    ('NR9', 'Review 06af4bf 1 start gives the assignment\'s attempt to the owner of a launch that raised',
     '                error=f"{type(e).__name__}: {e}"[:300], proof_seconds=bound, hub_attempt=attempt)),',
     '                error=f"{type(e).__name__}: {e}"[:300], proof_seconds=bound)),'),
    ('NR9', 'Review 06af4bf 1 a launch with no record never got GO',
     '    if getattr(sr.launch, "record", None) is None:\n        go = False',
     '    if False:\n        go = False'),
    ('NR9', 'Review 06af4bf 1 a note no entry will ever take owns no run',     # (re-anchored: review of 6ba07fa, nit 4)
     '            if extra.get("attempt") not in owed:\n'
     '                node.sup_unreported.pop(rid, None)',
     '            if False:\n                node.sup_unreported.pop(rid, None)'),
    ('N9', 'Review 06af4bf 2 a marked run listed running with no local owner gets no unscoped report',
     'and local is None and not self._sup_owns(rid) and not marked:', 'and local is None and not self._sup_owns(rid):'),
    ('NR9', 'Review 06af4bf 3 a restored attempt handed to a person is reported held',
     '        state = HELD if h["final"] else STOPPING', '        state = STOPPING'),
    ('NR9', 'Review 06af4bf 4 a parked attempt that got GO says so',
     '    go = True if sr.attached or outcome == shimlaunch.STARTED else False if outcome == shimlaunch.WITHDRAWN else None',
     '    go = True if sr.attached else False if outcome == shimlaunch.WITHDRAWN else None'),
    ('NR9', 'Review 06af4bf 5 a refused or taken release owns its run no more, at once',
     '                owed.pop(d.hub_attempt, None)\n            continue', '                pass\n            continue'),
    # (re-anchored for the review of 6ba07fa: the start's view and each pass's are ONE function, `node_runs._view`)
    ('NR9', 'Review 06af4bf 5 a refused entry owns no run (each read, the start\'s included)',
     '    owed = {d.hub_attempt: d.run_id for d in entries if d.phase in (run_outbox.PREPARED, run_outbox.SENDABLE)}',
     '    owed = {d.hub_attempt: d.run_id for d in entries}'),
    ('NR9', 'Review 06af4bf 5 a refused entry is said',
     '            if d.phase == run_outbox.REFUSED:\n                log.warning(',
     '            if False:\n                log.warning('),
    ('NR9', 'Review 06af4bf 5 a refused or voided entry is said once per node start',
     '            node.evidence_said.add((d.hub_attempt, d.phase))', '            pass'),
    ('NR9', 'Review 06af4bf 5 a refusal said when it is refused is not said again in this process',
     '            node.evidence_said.add((d.hub_attempt, run_outbox.REFUSED))', '            pass'),
    ('NR9', 'Review 6ba07fa 2 a voided entry is said',
     '        if d.phase in (run_outbox.REFUSED, run_outbox.VOIDED) and', '        if d.phase in (run_outbox.REFUSED,) and'),
    ('N9', 'Review 6ba07fa 2 refused and voided entries are said at the node\'s start',
     '                node_runs._view(self, entries, problems, start_restored)',     # (re-anchored: Sol 72ec6de)
     '                (lambda *a: None)(self, entries, problems, start_restored)'),
    # Sol's check of 17814fa
    ('N9', 'Sol 17814fa 1 an attempt released here is never started again',     # (re-anchored: review of 6ba07fa)
     '        if hub_attempt is not None and self.run_sup is not None and node_runs.fenced(self, hub_attempt):',
     '        if False:'),
    ('N9', 'Sol 17814fa 1 an attempt released here is never no-GO reported',     # (re-anchored: review of 6ba07fa)
     '                                  and not node_runs.fenced(self, node_runs.hub_attempt_of(r))):',
     '                                  ):'),
    ('NR9', 'Sol 17814fa 1 the attempt fence grows with every read',     # (re-anchored: review of 6ba07fa)
     '    node.sup_done_attempts |= {d.hub_attempt for d in entries}', '    pass'),
    ('SR9', 'Sol 17814fa 2 a restored disposition is prepared only right before the worker\'s own unlink',
     # (re-anchored for Sol's check of 164459f: the re-armed prepare; and for the review of 6ba07fa: inside its `try`)
     '            kind, why = self._remove_record(r, unlinked,\n'
     '                                            (lambda: self.outbox.prepare(d, rearm=True)) if d is not None else None)',
     '            if d is not None:\n                self.outbox.prepare(d)\n'
     '            kind, why = self._remove_record(r, unlinked, None)'),
    # Sol's check of 164459f
    ('SR9', 'Sol 164459f 1 the worker\'s fresh read re-arms a voided disposition',
     '(lambda: self.outbox.prepare(d, rearm=True))', '(lambda: self.outbox.prepare(d))'),
    ('RO8', 'Sol 164459f 1 only a fresh authorization replaces a voided entry',
     '            if old.phase == VOIDED and rearm:', '            if old.phase == VOIDED:'),
    ('SR9', 'Sol 164459f 2 the record is read again after the disposition\'s write',
     '            current = self.journal.get(r.launch_id)\n            if current is None:\n'
     '                return _VOID, GONE\n            if current != r:\n                return _VOID, REPLACED\n'
     '        try:',
     '        try:'),
    ('SR9', 'Sol 17814fa 2 a refused removal voids its prepared disposition',
     '        elif d is not None and kind == _VOID:', '        elif False:'),
    ('NR9', 'Sol 5c52fcf a sealed entry is made durable again before every send',
     '            if d.sealed:\n                d = outbox.seal(d.hub_attempt, None, None) or d',
     '            if d.sealed:\n                pass'),
    ('RO8', 'Sol 7dc7ffd 5 a sealed entry is never changed',
     '        if old.phase != SENDABLE or old.sealed:', '        if old.phase != SENDABLE:'),
    # the independent review of 6ba07fa
    ('N9', 'Review 6ba07fa 1a the outbox is read at the start of each pass, before any assignment',
     '                node_runs.read_outbox(self)', '                pass'),
    # (these two re-anchored for Sol's check of 72ec6de: the read and the whole journal, `knows_all`)
    ('N9', 'Review 6ba07fa 1a no marked start without this pass\'s read',
     '        if hub_attempt is not None and self.run_sup is not None and not node_runs.knows_all(self):',
     '        if False:'),
    ('N9', 'Review 6ba07fa 1a no no-GO report without this pass\'s read',
     '                                  and node_runs.knows_all(self)\n', ''),
    ('NR9', 'Review 6ba07fa 1a a read that raises leaves no earlier view trusted',
     '    node.outbox_read = False\n    try:\n        live = _live_attempts(node)',
     '    try:\n        live = _live_attempts(node)'),
    ('NR9', 'Review 6ba07fa 1a a read that raises is said once',
     '        if not node.outbox_unread_said:', '        if True:'),
    ('NR9', 'Review 6ba07fa 1a ... and said again once reads fail again after one succeeded',
     '    node.outbox_unread_said = False\n    owed = _view(', '    owed = _view('),
    ('NR9', 'Review 6ba07fa 1b an unreadable entry fences the attempt its file name names',
     '    node.sup_unreadable_attempts = {p.attempt for p in problems if getattr(p, "attempt", None) is not None}',
     '    node.sup_unreadable_attempts = set()'),
    ('NR9', 'Review 6ba07fa 1b the fence includes the unreadable entries\' attempts',
     '    return attempt in node.sup_done_attempts or attempt in node.sup_unreadable_attempts',
     '    return attempt in node.sup_done_attempts'),
    ('RO8', 'Review 6ba07fa 1b an unreadable entry names its attempt by its file name',
     'named.group(1) if named is not None else None))', 'None))'),
    ('NR9', 'Review 6ba07fa 1c the runs restored when the read began are owned on that pass',
     '    node.sup_outbox_runs = set(owed.values()) | {rid for _, rid in restored if rid is not None}\n    return owed',
     '    node.sup_outbox_runs = set(owed.values())\n    return owed'),
    ('NR9', 'Review 6ba07fa 1c the restored runs are taken before the entries are read',
     '        restored = [] if node.restored is None else [\n'
     '            (r.hub_attempt, r.run) for r in list(node.restored.pending.values())]\n'
     '        loaded, _ = node.outbox.load()',
     '        loaded, _ = node.outbox.load()\n'
     '        restored = [] if node.restored is None else [\n'
     '            (r.hub_attempt, r.run) for r in list(node.restored.pending.values())]'),
    ('RO8', 'Review 6ba07fa 1d a collision is its own error, naming both launches',
     '                raise Collision(d.hub_attempt, old.launch_id, d.launch_id)',
     '                raise ValueError("another launch\'s disposition is kept for this hub attempt")'),
    ('NR9', 'Review 6ba07fa 1d a live collision is taken as one',
     '            except run_outbox.Collision as e:\n                sr.result = ("collision", e.kept_launch)',
     '            except ZeroDivisionError as e:\n                sr.result = ("collision", e)'),
    ('NR9', 'Review 6ba07fa 1d a live collision is held for a person, not retried',
     '        elif kind == "collision":', '        elif False:'),
    ('SR9', 'Review 6ba07fa 1d a restored collision is a person\'s, the other entry untouched',
     '        except run_outbox.Collision as e:', '        except ZeroDivisionError as e:'),
    # Sol's check of 72ec6de
    ('NR9', 'Sol 72ec6de 1 deciding from absence needs this pass\'s read',
     '    return node.outbox_read and node.journal_whole', '    return node.journal_whole'),
    ('NR9', 'Sol 72ec6de 1 deciding from absence needs the whole journal restored',
     '    return node.outbox_read and node.journal_whole', '    return node.outbox_read'),
    ('N9', 'Sol 72ec6de 1 an unreadable journal is not whole',
     '        self.journal_whole = closed is None and self.state.refusal is None',
     '        self.journal_whole = self.state.refusal is None'),
    ('N9', 'Sol 72ec6de 1 records at another location are not a whole journal',
     '        self.journal_whole = closed is None and self.state.refusal is None',
     '        self.journal_whole = closed is None'),
    ('N9', 'Sol 72ec6de 1 said once',     # (re-anchored: C3-2c-b-3 P0-2, one helper for both paths)
     '        if not self.journal_whole and not self._journal_wait_said:', '        if not self.journal_whole:'),
    ('N9', 'Sol 72ec6de 2 the start leaves the restored attempts prepared',
     'skip={a for a, _ in start_restored if a is not None},', 'skip=set(),'),     # (re-anchored: Sol 0aa3bdf)
    ('RO8', 'Sol 72ec6de 2 resume leaves a skipped attempt prepared',
     ' and d.hub_attempt not in skip:', ':'),
    # Sol's check of 0aa3bdf
    ('N9', 'Sol 0aa3bdf the start promotes nothing without the whole journal',
     'only=None if self.journal_whole else frozenset())', 'only=None)'),
    ('NR9', 'Sol 0aa3bdf a pass promotes nothing without the whole journal',
     '        if not node.journal_whole:\n            only = set()', '        if False:\n            only = set()'),
    ('RO8', 'Sol 0aa3bdf reconcile passes its only to resume',
     '        return self.resume(journal, only=only, skip=skip)', '        return self.resume(journal, skip=skip)'),
    # C3-2c-b-3, Part 0 (the independent review of #151)
    ('NR9', 'C3-2c-b-3 P0-1 the attempt fence is never forgotten in a process',
     '    node.sup_done_attempts |= {d.hub_attempt for d in entries}',
     '    node.sup_done_attempts = {d.hub_attempt for d in entries}'),
    ('N9', 'C3-2c-b-3 P0-2 a stopped marked assignment without the whole journal is said',
     '                                self._say_journal_wait()', '                                pass'),
    # C3-2c-b-3, Part 1 (a): the wire contract
    ('HN10', 'C3-2c-b-3 a only a marked run is listed supervised',
     '            if run_attempts.supervised(r):\n                # (C3-2c-b-3) only a marked run',
     '            if False:\n                # (C3-2c-b-3) only a marked run'),
    ('HN10', 'C3-2c-b-3 a a malformed attempt-scoped report is refused before anything is read',
     '        if why is not None:\n            raise Invalid(why)', '        pass'),
    ('HN10', 'C3-2c-b-3 a a marked run takes no unscoped report',
     '        if scoped or run_attempts.supervised(r):', '        if scoped:'),
    ('HN10', 'C3-2c-b-3 a an unmarked run takes no attempt-scoped report',
     '        if scoped or run_attempts.supervised(r):', '        if run_attempts.supervised(r):'),
    ('HN10', 'C3-2c-b-3 a a report that does not fit the attempt is refused',
     '            if refused is not None:\n                raise Conflict(', '            if False:\n                raise Conflict('),
    ('HN10', 'C3-2c-b-3 a a marked run\'s stop is intent, never an end',     # (re-anchored: Sol ee36dc1 4)
     '        if run_attempts.supervised(r) or attempt is not None:\n',
     '        if False:\n'),
    ('HN10', 'C3-2c-b-3 a malformed held runs are dropped',
     '    held_runs = _held_runs(held_runs)', '    held_runs = held_runs if isinstance(held_runs, list) else []'),
    ('HA10', 'C3-2c-b-3 a no coercion of a malformed attempt by validation',
     '    attempt: Any = None\n    disposition: Any = None', '    attempt: str | None = None\n    disposition: Any = None'),
    ('HA10', 'C3-2c-b-3 a the route passes the attempt-scoped fields',
     '                            attempt=body.attempt, disposition=body.disposition,',
     '                            disposition=body.disposition,'),
    # C3-2c-b-3, Part 1 (b): the dispatcher's guards
    ('HN10', 'C3-2c-b-3 b silence never ends a supervised run',
     ' and run_attempts.lost_ends(r):', ':'),
    ('HN10', 'C3-2c-b-3 b only the captured attempt\'s release is evidence',
     # (re-anchored: Sol 1bfbb6d 3)
     '    if (not run_attempts.identity_ok(r) or r.get("attempt") != attempt  # (Sol 1bfbb6d 3',
     '    if (not run_attempts.identity_ok(r)  # (Sol 1bfbb6d 3'),
    ('HN10', 'C3-2c-b-3 b a supervised child ends only on its release',
     '        if self.attempt is not None or run_attempts.supervised(r):\n            return released_code(',
     '        if False:\n            return released_code('),
    ('HN10', 'C3-2c-b-3 b the orphan probe of a supervised run waits for its release',
     '    if attempt is not None or run_attempts.supervised(r):\n        return "dead" if',
     '    if False:\n        return "dead" if'),
    ('HN10', 'C3-2c-b-3 b a child\'s stop is bound to its attempt',
     'request_stop(self.board, self.run_id, "terminate", attempt=self.attempt)',
     'request_stop(self.board, self.run_id, "terminate")'),
    # (Removed for the mutation rows on b9ee38f: "a stop is bound to the captured attempt" (`run_attempts.stop`'s own
    # attempt, redundant once request_stop checks identity both ways first): the argument is gone, see DESIGN_NOTES)
    ('DS10', 'C3-2c-b-3 b the orphan check probes the captured attempt',     # (restored: Sol's check of 7bbc7a5)
     'nodes.probe(board, d["run_id"], d.get("attempt"))', 'nodes.probe(board, d["run_id"])'),
    ('DS10', 'C3-2c-b-3 b the settlement boundary re-checks the release',
     '        if self._unreleased(self._get(self.RUN_PREFIX + run.run_id)):\n            return',
     '        if False:\n            return'),
    ('DS10', 'C3-2c-b-3 b reconciliation settles nothing before the release',
     '            if record.get("status") in ACTIVE or self._unreleased(record):',
     '            if record.get("status") in ACTIVE:'),
    ('DS10', 'C3-2c-b-3 b the orphan timeout\'s stop is bound to the captured attempt',
     'nodes.request_stop(self.board, rid, "terminate", attempt=d.get("attempt"))',
     'nodes.request_stop(self.board, rid, "terminate")'),
    ('DS10', 'C3-2c-b-3 b a stopping dispatcher\'s stop is bound to the captured attempt',     # (re-anchored: Sol ee36dc1)
     '    nodes.request_stop(board, d["run_id"], "terminate", attempt=d.get("attempt"),\n',
     '    nodes.request_stop(board, d["run_id"], "terminate", attempt=None,\n'),
    ('DS10', 'C3-2c-b-3 b the status shows the attempt',
     '            if run_attempts.supervised(d):\n                # (C3-2c-b-3) a supervised run\'s attempt',
     '            if False:\n                # (C3-2c-b-3) a supervised run\'s attempt'),
    # (c) retention
    ('HN10', 'C3-2c-b-3 c a supervised release outlives the one-day prune',
     "AND (COALESCE(json_type(value, '$.supervised'), 'null') IN ('null', 'false')",
     "AND (1"),
    ('HN10', 'C3-2c-b-3 c pruned only once settled',
     'OR (updated_at < ? AND EXISTS (', 'OR (updated_at < ? OR EXISTS ('),
    ('HN10', 'C3-2c-b-3 c kept for its replay window',
     '                   now - RELEASED_RETAIN_SECONDS, Dispatcher.RUN_PREFIX))',
     '                   now - 86400, Dispatcher.RUN_PREFIX))'),
    # (d) publication
    ('HN10', 'C3-2c-b-3 d both ownership records commit in one transaction',     # (re-anchored: Sol ee36dc1 2)
     '    if also is not None:\n        _put(c, also[0], also[1], "dispatcher", now)',
     '    if False:\n        _put(c, also[0], also[1], "dispatcher", now)'),
    ('DS10', 'C3-2c-b-3 d the seam publishes marked',
     '                if self.supervised_runs:', '                if False:'),
    ('DS10', 'C3-2c-b-3 d a failure after publication keeps the reservation',
     '            if published:\n                # (C3-2c-b-3) failed AFTER',
     '            if False:\n                # (C3-2c-b-3) failed AFTER'),
    ('DS10', 'C3-2c-b-3 d a launch never published is recorded unmarked',
     '                record.pop(k, None)', '                pass'),
    # Sol's review of ee36dc1
    ('HN10', 'Sol ee36dc1 1 a release is pruned only once its dispatch record took it',
     "AND json_extract(d.value, '$.released_attempt')\n                                  = json_extract("
     "board_state.value, '$.attempt'))))",
     "AND 1)))"),
    ('DS10', 'Sol ee36dc1 1 the settlement boundary takes the release durably',
     '            rec["released_attempt"] = rec.get("attempt")', '            pass'),
    ('DS10', 'Sol ee36dc1 1 a durably taken release needs no hub record',
     '        if run_attempts.is_attempt(rec.get("attempt")) and rec.get("released_attempt") == rec.get("attempt"):\n'
     '            return False',
     '        if False:\n            return False'),
    ('DS10', 'Sol ee36dc1 1 and 5 an orphan\'s release is taken with its exit code',     # (re-anchored: Sol 6df4900)
     '    ended = cur | {"status": status, "ended_at": cur.get("ended_at") or board.now(), "exit_code": code,\n'
     '                   "released_attempt": cur.get("attempt"),',
     '    ended = cur | {"status": status, "ended_at": cur.get("ended_at") or board.now(),'),
    ('DS10', 'Sol ee36dc1 2 a tracked child\'s stop and its mode commit together',
     '            if run_attempts.supervised(rec):\n                stop_supervised(self.board, rec, mode)',
     '            if False:\n                stop_supervised(self.board, rec, mode)'),
    ('DS10', 'Sol ee36dc1 2 an earlier dispatcher\'s run\'s stop and its mode commit together',
     '            if run_attempts.supervised(d):\n                # (Sol\'s review of ee36dc1, finding 2)',
     '            if False:\n                # (Sol\'s review of ee36dc1, finding 2)'),
    ('DS10', 'Sol ee36dc1 2 the stop mode is carried with the stop',     # (re-anchored: Sol 1bfbb6d 1)
     '                       also=(Dispatcher.RUN_PREFIX + d["run_id"],',
     '                       also=None and (Dispatcher.RUN_PREFIX + d["run_id"],'),
    ('DS10', 'Sol ee36dc1 3 with no loop, a supervised run is stopped through its node',
     '        for d in supervised:\n            stop_supervised(board, d, mode)',
     '        for d in supervised:\n            pass'),
    ('HN10', 'Sol ee36dc1 4 a stop naming an attempt changes no ordinary run',
     '            if not run_attempts.supervised(r) or attempt is None or attempt != r.get("attempt"):',
     '            if attempt is None or attempt != r.get("attempt"):'),
    ('HN10', 'Sol ee36dc1 4 a marked run takes no stop that names none',
     '            if not run_attempts.supervised(r) or attempt is None or attempt != r.get("attempt"):',
     '            if not run_attempts.supervised(r) or (attempt is not None and attempt != r.get("attempt")):'),
    # Sol's review of 1bfbb6d
    ('HN10', 'Sol 1bfbb6d 1 the stop fields go only into an active record',
     '            and cur.get("status") in ACTIVE):', '            ):'),
    ('HN10', 'Sol 1bfbb6d 1 the stop fields go only into a record of this attempt',
     'run_attempts.supervised(cur) and cur.get("attempt") == attempt', 'run_attempts.supervised(cur)'),
    ('HN10', 'Sol 1bfbb6d 1 the stop fields are merged into the record as it is then',
     '_put(c, also[0], cur | also[1], "dispatcher", now)', '_put(c, also[0], also[1], "dispatcher", now)'),
    # Sol's review of 6df4900
    ('DS10', 'Sol 6df4900 the orphan write reads the record in its own transaction',
     '        cur = json.loads(row[0]) if row is not None else None',
     '        cur = {k: v for k, v in scanned.items() if k != "_supervised"}'),
    ('DS10', 'Sol 6df4900 a record settled meanwhile is left as it is',
     'cur.get("status") not in ACTIVE or cur.get("attempt") != scanned.get("attempt")',
     'cur.get("attempt") != scanned.get("attempt")'),
    ('DS10', 'Sol 6df4900 a record of another attempt meanwhile is left as it is',
     ' or cur.get("attempt") != scanned.get("attempt"):', ':'),
    ('DS10', 'Sol f5512cf a supervised orphan is returned alive only as its write decides',
     '                    d, still = _supervised_orphan(c, board, d, note, ended_as, stop_mode)',
     '                    scanned_, (d, still) = d, _supervised_orphan(c, board, d, note, ended_as, stop_mode)\n'
     '                    still = scanned_ if scanned_["_state"] != "dead" else None'),
    ('DS10', 'Sol 6df4900 a released orphan settles in the stop mode committed with its stop',
     '("stopped" if cur.get("stop_mode") else "gone")', '"gone"'),
    ('HN10', 'Sol 1bfbb6d 3 an unmarked row is never release evidence',
     '    if (not run_attempts.identity_ok(r) or r.get("attempt") != attempt  # (Sol 1bfbb6d 3',
     '    if (not isinstance(r, dict) or r.get("attempt") != attempt  # (Sol 1bfbb6d 3'),
    # C3-2c-c part 0: the stop calls that had a pin and no row (the independent review of #153). A marked run refuses
    # a stop naming no attempt, so each mutant's stop is LOST. The two dispatcher call sites carry the attempt through
    # their tracked child: the mutant sends that one stop past the child, unbound (a local child keeps main's call).
    ('HN10', 'C3-2c-c-0 the child\'s kill is bound to its attempt',
     'request_stop(self.board, self.run_id, "kill", attempt=self.attempt)',
     'request_stop(self.board, self.run_id, "kill")'),
    ('DS10', 'C3-2c-c-0 the dispatcher\'s own timeout stops through its bound child',
     '                    run.timed_out, run.terminated_at = True, now\n                    run.child.terminate()',
     '                    run.timed_out, run.terminated_at = True, now\n'
     '                    (nodes.request_stop(self.board, run.run_id, "terminate") if isinstance(run.child, '
     'nodes.RemoteChild) else run.child.terminate())'),
    ('DS10', 'C3-2c-c-0 a stopping dispatcher\'s kill escalation goes through its bound child',
     '            for run in self.running.values():\n                run.child.kill()\n            sleep(0.2)',
     '            for run in self.running.values():\n'
     '                (nodes.request_stop(self.board, run.run_id, "kill") if isinstance(run.child, nodes.RemoteChild) '
     'else run.child.kill())\n            sleep(0.2)'),
    # (found while adding those: `_reap`'s own kill after the grace had no pin either; the dispatcher-timeout pin now
    # takes it to the kill)
    ('DS10', 'C3-2c-c-0 the dispatcher\'s own kill after the grace goes through its bound child',
     '                    run.killed = True\n                    run.child.kill()',
     '                    run.killed = True\n'
     '                    (nodes.request_stop(self.board, run.run_id, "kill") if isinstance(run.child, nodes.RemoteChild) '
     'else run.child.kill())'),
]
