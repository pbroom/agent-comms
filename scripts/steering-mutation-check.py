"""The mutation check of Claude steering (step 3): one change per row, applied alone to an EXPORT of the branch
(never a working tree), the steering tests run first and, only if they did not catch it, the wider tests; the file
restored after each. The rows are review rounds 2 to 10's (DESIGN_NOTES "Mid-turn steering, step 3", each round's
"Mutation check") and the enabling PR's ("Enabling Claude steering"): each is (file, name, the exact text, what replaces it); a row whose text is no longer there once
is reported STALE. (Ownership C3-1) Rows on the shim (GS, SC) run only tests/test_groupshim.py (`ONLY`).

    git archive HEAD | tar -x -C /tmp/export
    python scripts/steering-mutation-check.py /tmp/export [ROW|ROW...] > results.txt

scripts/steering-mutation-results.txt is the last run's output (and which commit it ran on)."""
import re
import subprocess
import sys
from pathlib import Path

FILES = {"A": "agent_comms/providers/claude.py", "H": "agent_comms/session_host.py", "ST": "agent_comms/hosted_steer.py",
         "HS": "agent_comms/hosted.py", "NS": "agent_comms/node_sessions.py", "API": "agent_comms/api.py",
         "G": "agent_comms/node_groups.py", "D": "agent_comms/dispatch.py",
         "L": "agent_comms/hostlog.py", "N": "agent_comms/node.py",
         "GS": "agent_comms/groupshim.py", "SC": "agent_comms/shimchild.py",
         # (Ownership C3-2b-1) the journal, the launch helpers, and rows on existing files that run only the new tests
         "SJ": "agent_comms/shimjournal.py", "SL": "agent_comms/shimlaunch.py", "GR": "agent_comms/node_groups.py",
         "NR": "agent_comms/node.py", "SH": "agent_comms/shimchild.py",
         # (Ownership C3-2b-1, review round 1) the handle's spawn hand-off, run against the launch tests
         "SHL": "agent_comms/shimchild.py",
         # (Ownership C3-2b-3) the two-phase supervised start, run against its own tests
         "HSV": "agent_comms/session_host.py", "NSV": "agent_comms/node_sessions.py", "SLV": "agent_comms/shimlaunch.py",
         # (Ownership C3-2b-3b) the view, the proof phase and the three facts, run against their own tests
         "HSF": "agent_comms/session_host.py", "NSF": "agent_comms/node_sessions.py",
         # (Ownership C3-2b-3b, review round 3, N5) the handle's I/O-only pipe object, run against the view's tests
         "SCV": "agent_comms/shimchild.py",
         # (Ownership C3-2b-4a, review round 1, R2) the release's evidence and the readers' registry operation, run
         # against the supervised facts tests
         "SLF": "agent_comms/shimlaunch.py", "GF": "agent_comms/node_groups.py",
         # (Ownership C3-2b-4b-2, review finding 3) the node's grace wait, run against the supervised facts tests
         "NF": "agent_comms/node.py",
         # (The supervisor's trust boundary) the cheap checks, their one call, and the bootstrap's origin check
         "TR": "agent_comms/shimtrust.py", "SLT": "agent_comms/shimlaunch.py", "SCT": "agent_comms/shimchild.py",
         # (PS1) the shared read path keeps a batch's unprocessed frames, run against its own tests
         "HRP": "agent_comms/session_host.py"}
ROWS = [('A', "F init naming S in N's bracket is a contradiction", '                if names_s:\n                    self._contradict("an init naming the steer inside the turn\'s own bracket")', '                if False:\n                    self._contradict("an init naming the steer inside the turn\'s own bracket")'),
    ('A', "F S's init: no origin", 'exact = shaped and listed == [s_] and scalar is None and quiet', 'exact = shaped and listed == [s_] and scalar is None'),
    ('A', "F S's init: no scalar", 'exact = shaped and listed == [s_] and scalar is None and quiet', 'exact = shaped and listed == [s_] and quiet'),
    ('A', 'F rule 10: no echo field at all', '            if (ev.get("is_error") is True and "user_message_uuid" not in ev and "user_message_uuids" not in ev', '            if (ev.get("is_error") is True and not _named(ev)'),
    ('A', 'F a result naming N in the hold is a contradiction', '        if names_n:\n            self._contradict("a result naming the turn whose end is held")\n            return True, "other"', '        if False:\n            return True, "other"'),
    ('A', 'F consumed: the measured origin', '            measured = quiet if self._s_named else (isinstance(origin, dict)\n                                                     and origin.get("kind") == "task-notification")', '            measured = True'),
    ('A', 'F echo shape: the scalar is the first', '        ok = bool(listed) and listed[0] == scalar\n', '        ok = True\n'),
    ('A', 'F echo shape: strings only', 'isinstance(listed, list) and all(isinstance(u, str) for u in listed))) and (', 'isinstance(listed, list))) and ('),
    ('H', 'G expiry not masked by an omission', '            self._expire(now)\n            return self.expired', '            self._expire(now)\n            return self.revoked == "contact"'),
    ('H', "G the watchdog's boundary cuts a full hold (re-anchored: C3-2b-3b review round 3, R8)", '                    elif s.held is not None:\n                        # (Review round 2, ruling G)', '                    elif False:\n                        # (Review round 2, ruling G)'),
    ('H', 'H the adjudicator publishes outside the lock', '                retired = self._retire_hold(s, {"outcome": "next_turn", "why": "own_turn", "result": {', '                retired = self._publish_hold(s, out, {"outcome": "next_turn", "why": "own_turn", "result": {'),
    ('H', 'H stop_all saves after every SIGTERM', "        self._at_once = self._defer_save = True     # a held end is published here, at main's point (shutdown simplified)\n        try:\n            for s in live:", '        self._at_once = True\n        try:\n            for s in live:'),
    ('H', "H the retirement inside _steer_end's lock", '            done = getattr(s.provider, "steer_done", None)\n            if done is not None:\n                done()      # (Claude: the attempt is retired before any further frame is read; ruling H: atomically)\n        if slot.mark is None or s.child is None:', '        if slot.mark is None or s.child is None:'),
    ('H', 'I the outbox survives an exception', '            self._tick(self.clock(), self._outbox)\n        finally:\n            self._in_tick = False', '            self._tick(self.clock(), self._outbox)\n        finally:\n            self._in_tick = False\n            self._outbox = []'),
    ('H', 'I a deadline error publishes at once', '            log.exception("session %s: could not publish a held end at its deadline", s.session_id)\n            self._publish_now(s, out)', '            log.exception("session %s: could not publish a held end at its deadline", s.session_id)'),
    ('H', "I a host error's end is at once", '                self._at_once = True\n                try:\n                    self._end(s, f"host error', '                try:\n                    self._end(s, f"host error'),
    ('H', 'I a host error publishes in its finally', '        finally:\n            self._publish_now(s, out)\n', '        finally:\n            pass\n'),
    ('H', 'I the deadline first in every tick', '            for s in list(self.sessions.values()):\n                if s.held is not None:\n                    self._hold_deadline(s, now, out)', '            for s in []:\n                if s.held is not None:\n                    self._hold_deadline(s, now, out)'),
    ('ST', 'J the attempt records its capability', '         "holds": "held" in (r.get("modes") or [])}', '         "holds": True}'),
    ('ST', 'J a checkpoint needs the capability', '    if s is not None and not holds(s):\n        raise Conflict', '    if False:\n        raise Conflict'),
    ('ST', 'J next_turn needs the capability', '    if ext is not None and ext.get("outcome") == "next_turn" and not holds(s):', '    if False:'),
    ('H', 'J the write gate asks the capability', 'and (not fence or (not slot.fenced and (self.steer_capable is None or self.steer_capable(s))))', 'and (not fence or not slot.fenced)'),
    ('NS', "J the capability is never the attempt's authority", '        return not self._silent() and not self.stopping.is_set()\n\n    def _steer_capable', '        return not self._silent() and not self.stopping.is_set() and self._steer_capable(s)\n\n    def _steer_capable'),
    ('NS', "J the listing's offer needs held", '            self._steer_listed(sid, view, fetch_sent, steer_aware and (held_aware or not self.host.holds(sid)))', '            self._steer_listed(sid, view, fetch_sent, steer_aware)'),
    ('A', 'J the adapter says held', '    holds = _Steers()', '    holds = False'),
    ('NS', 'K checkpoints go to the sender', '            if self.checkpoint_thread is not None:\n                with self.checkpoint_cond:', '            if False:\n                with self.checkpoint_cond:'),
    ('API', 'K a checkpoint is no contact', '        if body.held is None:\n            # whatever path', '        if True:\n            # whatever path'),
    ('HS', 'S a mixed checkpoint report is refused', '    if held is not None and (events or any(x is not None for x in (', '    if False and (events or any(x is not None for x in ('),
    ('ST', 'S impossible next_turn shapes', '        if result is None or "message" in ev["result"] or not possible_next_turn(ev["why"], result):', '        if result is None:'),
    ('NS', 'S valid Unicode', '        return v.encode("utf-8", "replace").decode("utf-8") if not v.isascii() else v', '        return v'),
    ('ST', 'S a stale checkpoint after both settled', '        else:\n            _clear_held(c, r["session_id"], s.get("into"), now)     # (shoulds) both settled by an older hub', ''),
    ('H', 'S the grace from the SIGTERM', '                if s.held is not None and s.held.fenced_at is not None:\n                    s.held.fenced_at = self.clock()     # (shoulds) the bounded publication counts from the SIGTERM', ''),
    ('H', "S S's clock from its read", '                held.s_turn, s.busy_since = True, self.clock()', '                held.s_turn, s.busy_since = True, now'),
    ('A', 'L n_unproved downgrades S', '                        self._evidence = "n_unproved"      # N\'s result stands; S `unconfirmed`', '                        pass'),
    ('A', 'L s_end needs the measured terminal', '                if (shaped and quiet and listed == [s_] and scalar == s_ and _terminal(ev)\n                        and self._verified is True):', '                if (shaped and quiet and listed == [s_] and scalar == s_\n                        and self._verified is True):'),
    ('A', 'L consumed needs the measured terminal', '                    and _terminal(ev) and self._verified is True):\n                self._evidence = "s_consumed"', '                    and self._verified is True):\n                self._evidence = "s_consumed"'),
    ('A', 'L terminal: one turn or more', 'and isinstance(turns, int) and not isinstance(turns, bool) and turns >= 1)', 'and isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0)'),
    ('A', 'L no origin key, not a null one', '        quiet = "origin" not in ev          # the measured origin of the host\'s lines: no `origin` key at all', '        quiet = ev.get("origin") is None'),
    ('A', 'L no eviction: the bound refuses', '        if len(self._retired) >= RETIRED_MAX:\n', '        if False:\n'),
    ('A', 'L the whole echo list is read', 'v if isinstance(v, list) else []):     # (whole: ruling L)', 'v[:MAX_ECHO] if isinstance(v, list) else []):'),
    ('A', "L an init naming neither in S's turn is no loss", '                if names_s or names_n:\n                    self._contradict("an init naming the steer or the held turn inside the steer\'s own turn")', '                if True:\n                    self._contradict("an init naming the steer or the held turn inside the steer\'s own turn")'),
    ('A', 'L the live attempt first', '        if not live and named & self._retired and', '        if named & self._retired and'),
    ('A', 'L the three-outcome rule per bracket', '        if self._bracket != UNATTRIBUTED:\n            self._s_named = False', '        if False:\n            self._s_named = False'),
    ('A', 'L retired S checked first', '        if not live and named & self._retired and (self._current is None or self._current not in named):', '        if False:'),
    ('A', 'L retired kept at retirement', '            self._retired.add(a["s"])       # (never evicted', '            pass       # (never evicted'),
    ('A', 'L n_with_s needs the verified incarnation', '                    measured = shaped and quiet and _terminal(ev) and self._verified is True', '                    measured = shaped and quiet and _terminal(ev)'),
    ('A', 'L n_with_s needs no origin', '                    measured = shaped and quiet and _terminal(ev) and self._verified is True', '                    measured = shaped and _terminal(ev) and self._verified is True'),
    ('A', 'L s_end needs no origin', '                if (shaped and quiet and listed == [s_] and scalar == s_ and _terminal(ev)\n                        and self._verified is True):', '                if (shaped and listed == [s_] and scalar == s_ and _terminal(ev)\n                        and self._verified is True):'),
    ('A', 'L N named without its identity is a contradiction', '                self._contradict("a result naming the turn in flight without its identity")\n                return True, "other"', '                return False, None'),
    ('H', 'M forget purges', '        self._outbox.purge(session_id)      # (ruling M) nothing of it is delivered once it is forgotten', '        pass'),
    ('H', 'M the incarnation tag', '        return [e for e, g in zip(self, self._gens) if g is None or g == self._gen(e)]', '        return [e for e, g in zip(self, self._gens)]'),
    ('H', 'M the held end before its log line', '        out.append(dataclasses.replace(held.end, steer=dict(steer)))\n        out.extend(held.after)      # (ruling M', '        log.info("session %s: the steer into message %s: %s (%s)", s.session_id, held.end.message_id,\n                 steer["outcome"], steer["why"])\n        out.append(dataclasses.replace(held.end, steer=dict(steer)))\n        out.extend(held.after)      # (ruling M'),
    ('H', 'N stop_turns per session', '                    try:        # (ruling N) one session\'s fault never skips the others\n                        self._fail(s, detail[:300], out)\n                        self._stop(s, now)\n                    except Exception:\n                        log.exception("session %s: could not stop its turn", s.session_id)', '                    self._fail(s, detail[:300], out)\n                    self._stop(s, now)'),
    ('H', 'N the watchdog publishes a due fence (re-anchored: C3-2b-3b review round 3, R8)', '                        if s.held is not None:\n                            self._hold_deadline(s, self.clock(), out)', '                        if False:\n                            self._hold_deadline(s, self.clock(), out)'),
    ('NS', "O held's change resends the modes", '              or (("held" in features) != ("held" in self.hub_features))):', '              ):'),
    ('HS', "O next_turn only with N's answered end", '                and ev.get("answered") is not True):\n            # (Review round 3, ruling O)', '                and False):\n            # (Review round 3, ruling O)'),
    ('NS', 'P the sender before the driving thread', '        self.start_checkpoint_sender()      # (round 3, ruling P) before the driving thread: no inline window\n', ''),
    ('NS', 'P never once shutdown began', '        if self.stopping.is_set():\n            return False        # (ruling P) never once shutdown began', '        if False:\n            return False        # (ruling P) never once shutdown began'),
    ('H', "parity a revoked Codex attempt's contact", ' or (self.revoked is not None and not self.holds)', ''),
    ('H', 'parity a Claude slot holds', '            slot.holds = getattr(s.provider, "steer_named", None) is not None', '            slot.holds = False'),
    ('A', 'Q the terminal check is total', '    return (isinstance(sub, str) and sub in MEASURED_TERMINALS and', '    return (sub in MEASURED_TERMINALS and'),
    ('A', "Q N's identity before the cap", '                and self._current == a["n"] and _identifies(ev, a["n"])):', '                and False):'),
    ('A', "Q rule 10 only while S's init is the last", 'and _terminal(ev) and self._s_init_last):', 'and _terminal(ev)):'),
    ('A', 'Q no steering advertised at RETIRED_MAX', ' and len(obj._retired) < RETIRED_MAX', ''),
    ('NS', 'R a rejection forgets no feature', '                                    spare=not last)', '                                    spare=False)'),
    ('NS', 'R a fallback asks for a fresh listing', '                self.last_sync = float("-inf")      # (ruling R) a fresh listing says what the hub takes now', '                pass'),
    ('NS', 'R the write gate asks the pair', '        return not self.host.holds(s.session_id) or (self._pair(self.hub_features) and self.features_known)', '        return not self.host.holds(s.session_id) or ("held" in self.hub_features and self.features_known)'),
    ('NS', 'R the checkpoint gate asks the pair', '        if not (self._pair(self.hub_features) and self.features_known):\n            # (Review round 1, ruling C)', '        if not ("held" in self.hub_features and self.features_known):\n            # (Review round 1, ruling C)'),
    ('H', "S a self-stop's own events kept on a fault", '                self._outbox.extend(mine.current())\n', '                pass\n'),
    ('H', "T a Claude steering session is the bulk stop's after the latch", '        return s.held is not None or (s.steer is not None and s.steer.outcome is None and s.steer.holds)', '        return False'),
    ('H', 'T the claim checks the latch (re-anchored)', '            if self.steer_stopped or (s.steer is not None and s.steer.stopping):\n                return False\n            self._claimer = threading.get_ident()\n            try:\n                decide()', '            self._claimer = threading.get_ident()\n            try:\n                decide()'),
    ('H', 'T no log handler under the cutoff lock (R18: a native lock)', '        self._steer_stop_lock = threading.RLock()', '        self._steer_stop_lock = threading.Condition(threading.RLock())'),
    ('H', 'T nothing saved under the cutoff lock (re-anchored)', '            if self._claimer == threading.get_ident():\n                self._save_due = True', '            if False:\n                self._save_due = True'),
    ('H', 'T a host error decides nothing new after the latch', '        if held.decided is None and self.steer_stopped and not self._at_once:', '        if False:'),
    ('H', 'T the under-lock latch check in the hold cut', '            if self.steer_stopped or (slot is not None and slot.stopping):\n                return\n            why = None', '            why = None'),
    ('H', "T stop_all's steps apart", '                for step in steps:\n                    try:\n                        step()\n                    except Exception:', '                for step in steps:\n                    if True:\n                        step()\n                    if False:'),
    ('NS', "T the watchdog's steps apart", '            except Exception:\n                log.exception("hosted sessions: the self-stop failed")', '            except ZeroDivisionError:\n                log.exception("hosted sessions: the self-stop failed")'),
    ('H', "T no save on the watchdog's boundary", "        self._defer_save = True     # (ruling T) the watchdog's path persists nothing", "        self._defer_save = False     # (ruling T) the watchdog's path persists nothing"),
    ('NS', "U the entry's own generation", ' and s.gen == entry.gen\n', '\n'),
    ('H', 'T a reap with survivors claimed', '                if self._steering(s):\n                    if not self._claim(s, lambda: self._went_by_itself', '                if False:\n                    if not self._claim(s, lambda: self._went_by_itself'),
    ('H', "T no save on the watchdog's cut", "        if self._defer_save:\n            self._save_due = True       # (ruling T) the watchdog's boundary persists nothing", "        if False:\n            self._save_due = True       # (ruling T) the watchdog's boundary persists nothing"),
    ('A', "Q7 any init clears rule 10's marker first", '            self._s_init_last = False\n        named = _named(ev)', '            pass\n        named = _named(ev)'),
    ('NS', "Y the acknowledged modes are the accepted rung's", '                    self.acked_modes[sid] = list(taken["modes"])    # (ruling Y) what the hub acknowledged', '                    self.acked_modes[sid] = list(body["modes"])    # (ruling Y) what the hub acknowledged'),
    ('NS', 'Y an explicit report corrects modes acknowledged with less', '                    set(self.acked_modes[sid]) < set(self._modes_for(st[4], features))):', '                    False):'),
    ('NS', "Y rung (iii) is main's plain retry of rung (ii)", '        three = {k: v for k, v in two.items() if k != "events"} | {', '        three = {k: v for k, v in two.items() if k not in ("events", "modes")} | {"modes": [m for m in two.get("modes", []) if m != "steer"]} | {'),
    ('NS', 'X a second put of one identity is a no-op', '        if e.ident is not None and e.ident in self.receipts:\n            return\n        if e.kind == "held":', '        if False:\n            return\n        if e.kind == "held":'),
    ('NS', "X the receipt is forgotten only after the source's removal", '            if e.ident is not None:\n                self.receipts.discard(e.ident)\n\n    def _dispatch', '            if e.ident is not None:\n                pass\n\n    def _dispatch'),
    ('NS', 'X publication order across lanes', '            _, src, e = min(heads, key=lambda h: (h[0], h[1]))', '            _, src, e = min(heads, key=lambda h: h[1])'),
    ('NS', 'X the host keeps what it published until the node took it', '        self.host.keep_outbox = True', '        self.host.keep_outbox = False'),
    ('H', 'X the self-stop puts its own events first, also when it raises', '                if into is not None:\n                    into.extend(mine.current())\n                elif not done:\n                    self._outbox.extend(mine.current())     # (raised: kept behind what the outbox held)', '                if into is not None and done:\n                    into.extend(mine.current())\n                elif not done and into is None:\n                    self._outbox.extend(mine.current())     # (raised: kept behind what the outbox held)'),
    ('H', 'X the boundary puts its own events into watched_steer', '                if into is not None:\n                    into.extend(mine.current())\n                else:\n                    self._outbox.extend(mine.current())\n        return mine.current() if into is not None else self._take_outbox()', '                if into is not None:\n                    self._outbox.extend(mine.current())\n                else:\n                    self._outbox.extend(mine.current())\n        return mine.current() if into is not None else self._take_outbox()'),
    ('H', "W no save on the watchdog's thread", "        if on_watch():\n            # (Review round 5, ruling W) never on the watchdog's thread", "        if False:\n            # (Review round 5, ruling W) never on the watchdog's thread"),
    ('H', "W no transcript write on the watchdog's thread", '        if on_watch():\n            s.tee_pending.append(line)', '        if False:\n            s.tee_pending.append(line)'),
    ('H', 'W no Claude partial cut on the watchdog (re-anchored: C3-2b-6, Sol\'s review of 1a256be, finding 1)', '                            and not (watchdog and slot.holds and not self._supervised(s))\n', '                            and True\n'),
    ('H', "W no drain in the watchdog's hold cut", '                    self._hold_cut(s, self.clock(), out, drain=not watchdog)', '                    self._hold_cut(s, self.clock(), out, drain=True)'),
    ('H', 'W the self-stop never saves', '                if mine:\n                    self._save_due = True\n            elif out:', '                if mine:\n                    self._save_state()\n            elif out:'),
    ('H', "Z a survivor's registration is no SIGTERM", '                s.parked = True\n                self.groups.stopping(s.group_token)\n                return', '                s.parked = True\n                s.stopping_since = now\n                self.groups.stopping(s.group_token)\n                return'),
    ('H', "Z a parked session stays the bulk stop's", 'and self.steer_stopped and (s.parked or self._steering(s)):', 'and self.steer_stopped and self._steering(s):'),
    ('NS', 'S the self-stop takes only its own', 'self.host.stop_turns(self._self_stop_detail(), own=True, into=self.watched)', 'self.host.stop_turns(self._self_stop_detail(), own=False, into=self.watched)'),
    ('NS', "N1 the self-stop and kills under main's unbounded lock", '        with hostlog.BOUNDARY, self.lock:\n            if self.stopping.is_set():\n                return          # shutdown stops everything itself', '        if True:\n            if self.stopping.is_set():\n                return          # shutdown stops everything itself'),
    ('H', 'N2 the bulk signal pass before any transcript (re-anchored: C1)', '            for s in live:\n                try:\n                    if going(s) and self.groups.may_signal(s.group_token):', '            for s in live:\n                self._flush_tee(s)\n                try:\n                    if going(s) and self.groups.may_signal(s.group_token):'),
    ('L', 'W2 a lifecycle thread never waits (the predicate)', '    return getattr(_local, "depth", 0) == 0 and threading.get_ident() not in ENQUEUE_ONLY', '    return getattr(_local, "depth", 0) == 0'),
    ('NS', "Y main's literal legacy rung", '                if mains and last and refused is not None and refused[1] == 422', '                if refused is not None and refused[1] == 422'),
    ('NS', 'X the receipt with its entry, undone together', '        try:\n            self.receipts.add(ident)        # (the receipt and the queue entry, together)\n        except BaseException:\n            undo()\n            raise', '        pass'),
    ('NS', 'X a checkpoint commits with its receipt', '            self._checkpoint(e, e.ident)    # (Claude steering', '            self._checkpoint(e)    # (Claude steering'),
    ('NS', 'X the final handoff tried once more', '            for attempt in (1, 2):\n', '            for attempt in (2,):\n'),
    ('NS', 'R rung (ii) keeps a Codex extension', '                                                              and v.get("outcome") == "next_turn")}', '                                                              )}'),
    ('NS', 'R rung (ii) removes the Claude pair', '            out["modes"] = [m for m in body["modes"] if not (m == "held" or (claude and m == "steer"))]', '            out["modes"] = list(body["modes"])'),
    ('NS', "Y main's forget only after a 422", 'refused is not None and refused[1] == 422 and gen == self.features_gen:', 'refused is not None and gen == self.features_gen:'),
    ('NS', 'R7-1 the steer deadlines inside the one section', '            try:\n                self._steer_watch(now)\n                self.host.steer_deadlines(into=self.watched_steer, watchdog=True)\n            except Exception:\n                log.exception("hosted sessions: the steer deadlines failed")\n', '        if not self.lock.acquire(timeout=self.watch_seconds):\n            return\n        try:\n            self._steer_watch(now)\n            self.host.steer_deadlines(into=self.watched_steer, watchdog=True)\n        except Exception:\n            log.exception("hosted sessions: the steer deadlines failed")\n        finally:\n            self.lock.release()\n'),
    ('L', 'R7-2 stop_all is an entry point (successor)', '        if not name.startswith("_") and type(value) is type(entries)', '        if not name.startswith("_") and name != "stop_all" and type(value) is type(entries)'),
    ('L', "A3 the exception's type only (successor: the chain)", '        chain.append((_type_name(e), tuple(frames), link if nxt is not None else None))', '        chain.append((f"{_type_name(e)}: {e}", tuple(frames), link if nxt is not None else None))'),
    ('H', "T stop_all's final save in a finally (re-anchored; again: C3-2b-3; again: C3-2b-4b-2)", '            for s in self.sessions.values():\n                s.sealed_by = s.confirmed_by = None     # this host is done: what its processes said goes with it\n        finally:\n            self._save_state()\n', '            for s in self.sessions.values():\n                s.sealed_by = s.confirmed_by = None     # this host is done: what its processes said goes with it\n        finally:\n            pass\n        self._save_state()\n'),
    ('H', "D1 a raising SIGTERM keeps main's clock", '                s.child.terminate()\n\n    def _release_steer', '                try:\n                    s.child.terminate()\n                except BaseException:\n                    s.stopping_since = None\n                    raise\n\n    def _release_steer'),
    ('H', 'E2 a registry miss is not a refusal (re-anchored)', '            if got == self.groups.BUSY:\n', '            if got in (self.groups.BUSY, self.groups.MISSING):\n'),
    ('G', 'D3 a barrier there before is ALREADY (re-anchored: C1)', '                        if groups[token][0] in (self.STOPPING, self.HELD):     # (C1: a HELD one too, unchanged)\n                            return self.ALREADY', '                        if False:\n                            return self.ALREADY'),
    ('A', 'F the adapter steers only with the switch on', '        return (obj.steering_on and obj.verified', '        return (obj.verified'),
    ('H', 'F the host sets the switch on each adapter', '            s.provider.steering_on = self.claude_steer()', '            s.provider.steering_on = True'),
    ('H', 'F the one place a hold is made asks the switch', '            if steer is HOLD and not self.claude_steer():', '            if False:'),
    ('H', 'C1 registry busy: no stop committed (re-anchored)', '            if got == self.groups.BUSY:\n                return False', '            if got == self.groups.BUSY:\n                pass'),
    ('H', "S1 the hold's causes reserve only with a held end", '        if cause in (CAUSE_HOLD_CUT, CAUSE_TIMEOUT, CAUSE_CANCEL):\n            return s.held is not None', '        if cause in (CAUSE_HOLD_CUT, CAUSE_TIMEOUT, CAUSE_CANCEL):\n            return True'),
    ('H', 'S1 steer bytes reserve only for a Claude attempt', '        if cause == CAUSE_STEER_BYTES:\n            return s.steer is not None and s.steer.holds', '        if cause == CAUSE_STEER_BYTES:\n            return s.steer is not None'),
    ('H', "S1 any other cause is main's", '            return s.steer is not None and s.steer.holds\n        return False', '            return s.steer is not None and s.steer.holds\n        return True'),
    ('H', 'S1 a held cancel reserves', '            if self._reserves(s, CAUSE_CANCEL):', '            if False:'),
    ('H', "S1 a steer frame's broken pipe reserves", '            if steered is not None and self._reserves(s, CAUSE_STEER_BYTES):', '            if False:'),
    ('H', "S1 a partial frame's cut reserves", "        if self._reserves(s, CAUSE_STEER_BYTES):\n            # (Enabling PR, rulings S1 and S2) A Claude attempt's frame", "        if False:\n            # (Enabling PR, rulings S1 and S2) A Claude attempt's frame"),
    ('H', "S1 the held timeout's cause", '            self._cutoff_stop(s, detail, now, out, live=live, cause=CAUSE_TIMEOUT)', '            self._cutoff_stop(s, detail, now, out, live=live, cause=CAUSE_WRITE)'),
    ('H', "S1 the hold cut's cause", 'cause=CAUSE_HOLD_CUT)', 'cause=CAUSE_WRITE)'),
    ('H', 'S2 busy commits nothing (re-anchored)', '            if got == self.groups.BUSY:\n                return False\n            if fresh', '            if fresh'),
    ('H', 'S2 escalation armed before the commit (re-anchored)', '            try:\n                self._stop(s, now, at_signal=True, reserved=True)\n            finally:\n                self._claimer = threading.get_ident()\n                try:\n                    commit()\n                finally:\n                    self._claimer = None', '            self._claimer = threading.get_ident()\n            try:\n                commit()\n            finally:\n                self._claimer = None\n            self._stop(s, now, at_signal=True, reserved=True)'),
    ('H', 'S2 the partial cut clears the buffer only after the reservation', '            if self.steer_stopped:\n                return\n            now = self._drain_before_stop(s, now, out)\n\n            def commit() -> None:', '            if self.steer_stopped:\n                return\n            s.outbuf.clear()\n            now = self._drain_before_stop(s, now, out)\n\n            def commit() -> None:'),
    ('H', 'S2 the steer pipe clears the buffer only after the reservation', '                if self.live_attempt(s):\n                    now = self._drain_before_stop(s, now, out)\n                self._reserved_stop(', '                s.outbuf.clear()\n                if self.live_attempt(s):\n                    now = self._drain_before_stop(s, now, out)\n                self._reserved_stop('),
    ('H', 'S3 a live child with no token gets one (re-anchored)', '            if fresh and got == self.groups.RESERVED:\n                s.group_token = token', '            if False:\n                s.group_token = token'),
    ('G', 'S3 the registry inserts the barrier on a miss', '                if barrier is not None:\n                    k, cwd = barrier', '                if False:\n                    k, cwd = barrier'),
    ('D', 'S4 on by default', '    claude_steer: bool = True', '    claude_steer: bool = False'),
    ('NS', "S5c the watchdog's lane waits during reconciliation", '        self._deliver(late=not self.reconciling)', '        self._deliver(late=True)'),
    ('NS', 'S5c the phase is marked', '        self.reconciling = True\n        try:\n            self._reconcile_listing', '        self.reconciling = False\n        try:\n            self._reconcile_listing'),
    ('H', "R1 the claim runs the route's own stop", '        try:\n            stop()\n        except BaseException:\n            if first is None:', '        try:\n            pass\n        except BaseException:\n            if first is None:'),
    ('H', 'A1 the stop runs whatever the decision raised', '            except BaseException as e:      # (A1: the claim is made; its stop still runs)\n                first = e', '            except BaseException as e:      # (A1: the claim is made; its stop still runs)\n                raise'),
    ('H', 'A1 the first exception propagates (re-anchored)', '        except BaseException:\n            if first is None:\n                raise\n        if first is not None:', '        except BaseException:\n            raise\n        if first is not None:'),
    ('NS', 'A2 the runner lock is a host lock (R18: a native Lock)', '        self.lock = threading.Lock()', '        self.lock = threading.Condition(threading.Lock())'),
    ('G', 'A2 the registry lock is a host lock (R18: a native RLock)', '        self.lock = threading.RLock()', '        self.lock = threading.Condition(threading.RLock())'),
    ('H', "A2 the host's public methods are entry points (successor)", '@hostlog.entries       # (host-side logging)', '#hostlog.entries       # (host-side logging)'),
    ('H', 'A3 the key cached at spawn',     # (re-anchored: Sol's review of 1d25b8e cached the resolved checkout beside it)
     '            s.group_token, s.group_key, s.group_dir = token, k, real',
     '            s.group_token, s.group_dir = token, real'),
    ('H', "A3 a live child with no key is main's", '        if s.group_key is None:\n            # (Review round 1, A3)', '        if False:\n            # (Review round 1, A3)'),
    ('H', 'R2 the barrier is under the cached key', '        barrier = (s.group_key, s.cwd) if alive else None', '        barrier = (node_groups.key(s.cwd), s.cwd) if alive else None'),
    ('H', 'S3 a verified exit needs no entry (re-anchored)', '        barrier = (s.group_key, s.cwd) if alive else None', '        barrier = (s.group_key, s.cwd)'),
    ('H', 'S3 a live miss gets a barrier (re-anchored)', '        barrier = (s.group_key, s.cwd) if alive else None', '        barrier = None'),
    ('H', "S1 main's route of a steering session is claimed (re-anchored)", '        if self._steering(s):\n            return self._claim(s, lambda: self._fail(s, why, out), lambda: self._stop_from(s, now, live))\n        self._fail(s, why, out)', '        self._fail(s, why, out)'),
    ('H', 'S1 the switch (re-anchored; again: C3-2b-3b)', '        if not (self.claude_steer() and getattr(s.provider, "steering_on", False) is True):\n            return False\n        if self._supervised(s):', '        if not (getattr(s.provider, "steering_on", False) is True):\n            return False\n        if self._supervised(s):'),
    ('NS', "A1 a close's session's earlier watched events go first", '            if not late and e.kind == "ended" and e.ident is not None:', '            if False:'),
    ('NS', "A1 only that session incarnation's", '                           and w.ident[:2] == e.ident[:2] and w.ident[2] < e.ident[2]), None)', '                           and w.ident[2] < e.ident[2]), None)'),
    ('H', 'A3 the reap settles an armed hold whose decision never ran (re-anchored: C3-2b-3b)', '        was_ready, was_checking = seen["ready"], seen["checking"]\n        if s.held is not None and (s.held.fenced_at is not None or s.stopping_since is not None):', '        was_ready, was_checking = seen["ready"], seen["checking"]\n        if s.held is not None and s.held.fenced_at is not None:'),
    ('H', 'A3 an undecided hold is finalized at the reap', '            if s.held.decided is None:\n                self._finalize_hold(s, "the process was stopped", out)', '            if False:\n                self._finalize_hold(s, "the process was stopped", out)'),
    ('NS', 'A1 only earlier watched events', '                           and w.ident[:2] == e.ident[:2] and w.ident[2] < e.ident[2]), None)', '                           and w.ident[:2] == e.ident[:2]), None)'),
    ('NS', 'A1 the generation counts', '                           and w.ident[:2] == e.ident[:2] and w.ident[2] < e.ident[2]), None)', '                           and w.ident[0] == e.ident[0] and w.ident[2] < e.ident[2]), None)'),
    ('L', 'W3 nobody waits inside a boundary (the predicate)', '    return getattr(_local, "depth", 0) == 0 and threading.get_ident() not in ENQUEUE_ONLY', '    return threading.get_ident() not in ENQUEUE_ONLY'),
    ('L', 'L the level is checked at the call', '        if self.logger.isEnabledFor(level):\n            with BOUNDARY:', '        if True:\n            with BOUNDARY:'),
    ('L', 'L the arguments are reduced at the call', '        r.args = _reduce_args(args)', '        r.args = args'),
    ('L', "L the record's caller is the call's", '    fn, ln, func = r.caller\n', '    fn, ln, func = "(hostlog)", 0, "drain"\n'),
    ('L', "L the record's time is the call's", '    rec.created = r.created\n', ''),
    ('NS', 'L a host lock enters a boundary (R18: first, at the call site)', '                with hostlog.BOUNDARY, self.ack_lock:\n                    received = self.clock()', '                with self.ack_lock:\n                    received = self.clock()'),
    ('NS', 'B8 the promoted event is taken from where it is', '                self.watched.pop(at)', '                self.watched.pop(0)'),
    ('NS', 'B8 only an ended promotes', '            if not late and e.kind == "ended" and e.ident is not None:', '            if not late and e.ident is not None:'),
    ('NS', 'R1 the report lock is a boundary (R18: a native Lock)', '        self.report_lock = threading.Lock()', '        self.report_lock = threading.Condition(threading.Lock())'),
    ('NS', 'R1 the ack lock is a boundary (R18: a native RLock)', '        self.ack_lock = threading.RLock()', '        self.ack_lock = threading.Condition(threading.RLock())'),
    ('H', "R1 a steer attempt's record lock is a boundary (R18: a native RLock)", 'field(default_factory=lambda: threading.RLock()', 'field(default_factory=lambda: threading.Condition(threading.RLock())'),
    ('NS', 'R2 the checkpoint sender is enqueue-only', '        with hostlog.enqueue_only():\n            self._checkpoint_loop()', '        if True:\n            self._checkpoint_loop()'),
    ('NS', 'R2 the watchdog is enqueue-only', '            with hostlog.enqueue_only():        # (review round 1, R2)', '            with __import__("contextlib").nullcontext():        # (review round 1, R2)'),
    ('L', 'R3 facts are rendered by the writer', '    return _Later(_render_facts, (_type_name(exc), status, errno, returncode), _MINT)', '    return _render_facts(_type_name(exc), status, errno, returncode)'),
    ('L', "R3 an errno is read with no code of the exception's", '            errno = _int(OSError.__dict__["errno"].__get__(exc))', '            errno = _int(exc.errno)'),
    ('A', 'R4 the version is rendered by the writer', 'hostlog.later(_shown, version[:VERSION_SHOWN], len(version)) if isinstance(version, str)', 'shown_version(version) if isinstance(version, str)'),
    ('L', 'R7 a CalledProcessError subclass runs no code', '        if t is subprocess.CalledProcessError:', '        if issubclass(t, subprocess.CalledProcessError):'),
    ('L', 'R7 an HTTPStatusError subclass runs no code', '        if t is httpx.HTTPStatusError:', '        if issubclass(t, httpx.HTTPStatusError):'),
    ('G', 'R6 no lock through an import alias (re-anchored: C1)', 'import sys\nimport threading\n', 'import sys\nimport threading\nfrom threading import Lock as _Lock\n'),
    ('L', 'W1 the writer is a lifecycle thread (a handler that logs never waits)', '    ENQUEUE_ONLY.add(threading.get_ident())\n    try:\n        if not _register(token):', '    try:\n        if not _register(token):'),
    ('L', 'W1 a dead writer is replaced (re-anchored)', '    return w is not None and w.is_alive()', '    return w is not None'),
    ('L', 'W1 a handler raising anything is skipped per handler', "                except BaseException:   # (one handler's failure never stops the others", "                except Exception:   # (one handler's failure never stops the others"),
    ('L', 'C3 a waiter on an evicted record is released', '        if _state["done"] >= target or _state["evicted"] >= target:\n            return True', '        if _state["done"] >= target:\n            return True'),
    ('L', 'C3 the stall latch', '        if _state["stalled_at"] is not None:\n            return False        # (the latch', '        if False:\n            return False        # (the latch'),
    ('L', 'C3 the latch clears on a later completion', '                    if _state["stalled_at"] is not None and _state["done"] > _state["stalled_at"]:', '                    if False:'),
    ('L', "W5 flush is bounded (the main thread's poll)", '            if remaining <= 0:\n                return None\n            time.sleep(min(step, remaining))', '            if False:\n                return None\n            time.sleep(min(step, max(remaining, 0.05)))'),
    ('N', 'C4 a stalled writer does not hold the exit', '    if not idle:\n        os._exit(status)', '    if False:\n        os._exit(status)'),
    ('N', "C1 the node's main thread is a lifecycle thread (re-anchored)", '    with hostlog.enqueue_only():\n        hostlog.start_writer()      # (eagerly', '    with __import__("contextlib").nullcontext():\n        hostlog.start_writer()      # (eagerly'),
    ('NS', 'W2 the session loop is a lifecycle thread', '        with hostlog.enqueue_only():    # (host-side logging: the session loop never waits for the log writer)', '        with __import__("contextlib").nullcontext():    # (host-side logging: the session loop never waits for the log writer)'),
    ('L', 'R11 the final wait seals first', '        _state["sealed"] = True     # (first: from here on nothing is accepted and nothing starts)\n        _state["exit_deadline"] = deadline\n        _cond.notify_all()\n    return _wait_for(_settled(writerless_ok=True), deadline) is True     # (A3: on the main thread, a poll)', '        _state["exit_deadline"] = deadline\n    ok = _wait_for(_settled(writerless_ok=True), deadline) is True     # (A3: on the main thread, a poll)\n    with _LOCK:\n        _state["sealed"] = True     # (first: from here on nothing is accepted and nothing starts)\n        _cond.notify_all()\n    return ok'),
    ('L', 'R11 a record after the seal is rejected', '        if _state["sealed"]:\n            return      # (R11', '        if False:\n            return      # (R11'),
    ('L', 'R12 a failed start is contained (the making and the start)', '    except Exception:\n        pass        # (the OS refused the thread', '    except ZeroDivisionError:\n        pass        # (the OS refused the thread'),
    ('L', 'R12 nobody waits for a writer that is not running', '        if not _writer_alive() and not (own is not None and _state["token"] is own and _pending()):\n            return False', '        if False:\n            return False'),
    ('N', 'A4 the writer is started eagerly by node.run', '        hostlog.start_writer()      # (eagerly', '        pass      # (eagerly'),
    ('L', 'A4 an enqueue never starts the writer', '    # (A4) An enqueue never starts the writer', '    _lazy_start()\n    # (A4) An enqueue never starts the writer'),
    ('L', 'R14 a failed or interrupted start cancels its token', '        if token is not None and not started:\n            with _LOCK:', '        if False:\n            with _LOCK:'),
    ('L', 'R12 the final wait does not wait for a writer that cannot start', '        if writerless_ok and not _can_dequeue():\n            return True', '        if False:\n            return True'),
    ('L', 'A5 an interrupt in the snapshot propagates', '    except Exception as e:      # (a snapshot that fails keeps a line', '    except BaseException as e:      # (a snapshot that fails keeps a line'),
    ('L', 'R14 the worker registers itself', '        _state["token"] = None\n        _writer[0] = threading.current_thread()\n        _cond.notify_all()\n        return True', '        _state["token"] = None\n        _cond.notify_all()\n        return True'),
    ('L', 'R14 a worker never registers after the seal', '        if _state["sealed"] or _state["token"] is not token:\n            return False', '        if _state["token"] is not token:\n            return False'),
    ('L', 'R14 a worker whose token was cancelled never registers', '        if _state["sealed"] or _state["token"] is not token:\n            return False', '        if _state["sealed"]:\n            return False'),
    ('L', 'R14 registration consumes the token', '        _state["token"] = None\n        _writer[0] = threading.current_thread()', '        _writer[0] = threading.current_thread()'),
    ('L', 'R14 the cancellation never undoes a registration', '                if _state["token"] is token:\n                    _state["token"] = None      # (cancelled', '                if True:\n                    _writer[0] = _state["token"] = None      # (cancelled'),
    ('L', 'A3 concurrent claimants return while a start is pending', '    return _state["token"] is not None and not _state["sealed"]', '    return False'),
    ('L', 'A3 the seal cancels every pending start', '    return _state["token"] is not None and not _state["sealed"]', '    return _state["token"] is not None'),
    ('L', 'A3 a dead writer deregisters', '            if _writer[0] is me:        # (registered → dead)\n                _writer[0] = None', '            if _writer[0] is me:        # (registered → dead)\n                pass'),
    ('L', 'A3 a dead writer wakes every waiter', '            _cond.notify_all()          # (every waiter re-checks: no writer, so no wait)', '            pass          # (every waiter re-checks: no writer, so no wait)'),
    ('L', 'R15 the final wait starts nothing', '    deadline = time.monotonic() + budget        # (first: before anything that can block)', '    start_writer()\n    deadline = time.monotonic() + budget        # (first: before anything that can block)'),
    ('L', 'R15 no start claim after the seal', '            if not _state["sealed"] and not _can_dequeue() and (not lazy', '            if not _can_dequeue() and (not lazy'),
    ('L', 'PR a mapping is handed to makeRecord as logging does (a one-element tuple)', '    if type(args) is dict:\n        args = (args,)      # (as', '    if False:\n        args = (args,)      # (as'),
    ('L', 'PR a record lost before any handler is counted and said', '                        if lost:\n                            _state["dropped"] += 1', '                        if False:\n                            _state["dropped"] += 1'),
    ('L', "R18 hostlog's own lock is a raw lock entered by C code", '_LOCK = threading.Lock()\n_cond = threading.Condition(_LOCK)', '_LOCK = threading.Condition(threading.Lock())\n_cond = threading.Condition(_LOCK)'),
    ('G', 'R18 an explicit acquire is inside a boundary', '        with hostlog.BOUNDARY:      # (R18.2: the native acquire and release', '        if True:      # (R18.2: the native acquire and release'),
    ('N', 'R19 the node hands its hostlog logger to with_managed_env', '                                        logger=DISPATCH_LOG)', '                                        logger=None)'),
    ('D', 'R19 with_managed_env logs through the logger it is given', '        (logger if logger is not None else log).warning(', '        log.warning('),
    ('L', 'R20 the chain follows the cause', '        cause = _CAUSE.__get__(e)\n        if cause is not None:', '        cause = None\n        if cause is not None:'),
    ('L', "R20 the chain is read through BaseException's own descriptors", '        cause = _CAUSE.__get__(e)\n        if cause is not None:', '        cause = e.__cause__\n        if cause is not None:'),
    ('L', 'R20 a cycle is cut by identity', '        if id(e) in seen:\n            cut.append(CUT_CYCLE)', '        if False:\n            cut.append(CUT_CYCLE)'),
    ('L', "R20 the chain's depth is capped", '        if len(chain) == CHAIN_MAX:', '        if False:'),
    ('L', "R20 the chain's frames are capped", '    while tb is not None and len(frames) < room:', '    while tb is not None:'),
    ('N', 'R21 an interrupt during the final wait counts as stalled', '    except KeyboardInterrupt:\n        idle = False', '    except ZeroDivisionError:\n        idle = False'),
    ('L', 'A3 the main thread polls outside the lock', '    if threading.current_thread() is threading.main_thread():\n        step = 0.0005', '    if False:\n        step = 0.0005'),
    ('L', 'A4 the reset clears a stale registration', '    ENQUEUE_ONLY.discard(threading.get_ident())     # (A4', '    pass     # (A4'),
    ('L', 'R22 only later() and facts() make a rendered value', '        return v if v.minted is True else _type_name(v)', '        return v'),
    ('G', 'C1 only a complete empty listing is absence', '    return members is not None and not members', '    return not members'),
    ('H', 'C1 shutdown keeps what is not proved gone', '                if not released:\n                    # (Review round 5, ruling Z; C1)', '                if False:\n                    # (Review round 5, ruling Z; C1)'),
    ('N', "C1 the run's reap keeps what is not proved gone", '                if not self._release(rid, local):\n                    continue    # (C1)', '                if False:\n                    continue    # (C1)'),
    ('G', 'R1 start refuses a HELD checkout', '            if any(state in self._FENCE for state, _ in self.entries.get(k, {}).values()):\n                return False, None', '            if any(state == self.STOPPING for state, _ in self.entries.get(k, {}).values()):\n                return False, None'),
    ('G', 'R1 blocked sees a HELD checkout', '            return any(state in self._FENCE for state, _ in self.entries.get(key(cwd), {}).values())', '            return any(state == self.STOPPING for state, _ in self.entries.get(key(cwd), {}).values())'),
    ('G', 'R2 HELD never goes back to STOPPING', '                if token in groups and groups[token][0] != self.HELD:      # (C1: HELD never goes back)', '                if token in groups:      # (C1: HELD never goes back)'),
    ('G', 'R2 the one predicate reads HELD', '        return token not in self.held', '        return True'),
    ('H', 'R2 the kill scan skips a HELD record', '                and now - s.stopping_since >= self.kill_grace and self.groups.may_signal(s.group_token):', '                and now - s.stopping_since >= self.kill_grace:'),
    ('H', "R2 shutdown's KILL pass skips a HELD record", '                    if going(s) and self.groups.may_signal(s.group_token):     # (C1, R2: never a HELD one)', '                    if going(s):     # (C1, R2: never a HELD one)'),
    ('H', "A3 the session's fence", '        fence = (s.group_key if s.group_key is not None else node_groups.key(s.cwd), s.cwd)', '        fence = None'),
    ('NS', "R2 the runner's TERM step skips a HELD session", '                if s.child is not None and self.host.groups.may_signal(s.group_token):     # (C1: never a HELD one)', '                if s.child is not None:     # (C1: never a HELD one)'),
    ('NS', "R2 the runner's KILL step skips a HELD session", '                if self._going(s) and self.host.groups.may_signal(s.group_token):     # (C1: never a HELD one)', '                if self._going(s):     # (C1: never a HELD one)'),
    ('N', "R2 the run's reap survivor stop only while it may be signalled", '            if code is not None and self.group_alive(local.child.pid) and self.groups.may_signal(("run", rid)):', '            if code is not None and self.group_alive(local.child.pid):'),
    ('N', "A3 the run's fence", '        fence = (getattr(local, "key", None) or key(local.cwd), local.cwd)', '        fence = None'),
    ('G', 'C1 the rule releases only on proof (re-anchored)', '            proved = proof() is True', '            proved = True'),
    ('H', 'R5 the kill scan vetoes at its attempt', '            s.killed = True\n            self.groups.veto(s.group_token)     # (C1, R5: from this attempt on, sent or raised, proof-only)', '            s.killed = True'),
    ('H', "R5 shutdown's KILL pass vetoes at its attempt", '                        self.groups.veto(s.group_token)     # (C1, R5: from this attempt on, proof-only)\n                        s.child.kill()', '                        s.child.kill()'),
    ('NS', "R5 the runner's KILL step vetoes at its attempt", '                    self.host.groups.veto(s.group_token)     # (C1, R5: from this attempt on, proof-only)\n', ''),
    ('N', "R5 the run's KILL vetoes at its attempt", '            self.groups.veto(("run", local.run_id))     # (C1, R5: from this attempt on, sent or raised, proof-only)\n', ''),
    ('H', "A3 the reap's last reads come after the fence", '        if not self._release(s, child, last_reads, hold=lambda: seen.get("wait", False)):', '        last_reads()\n        if not self._release(s, child, lambda: None, hold=lambda: seen.get("wait", False)):'),
    ('H', "A1 a stopping HELD session keeps main's steps (re-anchored: C3-2b-3b)", 's.stopping_since is None and not self._supervised(s)\n                    and not self.groups.may_signal(s.group_token)):', 'not self._supervised(s)\n                    and not self.groups.may_signal(s.group_token)):'),
    ('H', "A1 the reap keeps main's survivor branch for a stopping session", '        if self.group_alive(s.child.pid) and (s.stopping_since is not None or self.groups.may_signal(s.group_token)):', '        if self.group_alive(s.child.pid) and self.groups.may_signal(s.group_token):'),
    ('H', 'C1 the reap keeps what is not proved gone (re-anchored)', '        if not self._release(s, child, last_reads, hold=lambda: seen.get("wait", False)):\n            # (C1)', '        if not (self._release(s, child, last_reads, hold=lambda: seen.get("wait", False)) or True):\n            # (C1)'),
    ('H', "R2 the reap's survivor stop only while it may be signalled (re-anchored)", '        if self.group_alive(s.child.pid) and (s.stopping_since is not None or self.groups.may_signal(s.group_token)):', '        if self.group_alive(s.child.pid):'),
    ('H', 'R2 a HELD session takes no further step (re-anchored; again: C3-2b-3b)', '            if (s.child is not None and s.stopping_since is None and not self._supervised(s)\n                    and not self.groups.may_signal(s.group_token)):', '            if False:'),
    ('G', 'R4 errno is cleared before each call', '    ctypes.set_errno(0)\n    n = lib.proc_listpids(PROC_PGRP_ONLY, pgid, buf, size)', '    n = lib.proc_listpids(PROC_PGRP_ONLY, pgid, buf, size)'),
    ('G', 'R4 a zero with errno set is a failure', '    if n < 0 or (n <= 0 and err != 0):', '    if n < 0:'),
    ('G', 'R4 a negative result is a failure', '    if n < 0 or (n <= 0 and err != 0):', '    if n <= 0 and err != 0:'),
    ('G', "R4 the estimate's failure is no proof", '        if need is None:\n            return None', '        if need is None:\n            need = 0'),
    ('G', 'C1R5A1 a count that is no whole number of pids is no proof', '        if got is None or got % size_of or got > size:', '        if got is None or got > size:'),
    ('G', 'C1R5A1 a count beyond the buffer is no proof', '        if got is None or got % size_of or got > size:', '        if got is None or got % size_of:'),
    ('G', 'C1R5A1 a slot with no pid is no proof', '            if any(p <= 0 for p in members):\n                return None', '            if False:\n                return None'),
    ('G', "C1R5 the listing's failure is no proof (A1's form)", '        if got is None or got % size_of or got > size:', '        if got is None:\n            got = 0\n        if got % size_of or got > size:'),
    ('H', 'C1R5 S2 a failed final read still says the hold (past the bound) (re-anchored: PS1 third review; PS1b A4)', '        released = False\n        try:\n            released = self.groups.release(token, proof, forget, fence, prepare)\n        finally:', '        released = self.groups.release(token, proof, forget, fence, prepare)\n        if True:'),
    ('G', 'C1R5 a filled buffer is not a complete listing (re-anchored)', '        if got < size:          # (room was left: the kernel listed every member it found)', '        if got <= size:          # (room was left: the kernel listed every member it found)'),
    ('H', "C1R5 the session's proof needs the leader's exit observed (re-anchored)", '            return child.poll() is not None and self.group_absent(child.pid) is True', '            return self.group_absent(child.pid) is True'),
    ('H', "C1R5 the session's proof needs the group's absence (re-anchored)", '            return child.poll() is not None and self.group_absent(child.pid) is True', '            return child.poll() is not None'),
    ('N', "C1R5 the run's proof needs the leader's exit observed", '            return local.child.poll() is not None and self.group_absent(local.child.pid) is True', '            return self.group_absent(local.child.pid) is True'),
    ('N', "C1R5 the run's proof needs the group's absence (re-anchored)", '            return local.child.poll() is not None and self.group_absent(local.child.pid) is True', '            return local.child.poll() is not None'),
    ('G', 'C1R5 a proof that raises retains (re-anchored)', '            except Exception:\n                proved = False\n            if proved:', '            except ZeroDivisionError:\n                proved = False\n            if proved:'),
    ('G', 'C1R5 the veto writes the HELD index (re-anchored)', '        self.held.add(token)\n\n    def _admit_fence', '        pass\n\n    def _admit_fence'),
    ('H', 'C1R5 N stop_all per session (re-anchored)', '                try:        # (ruling N) one session\'s fault never skips the others\n                    self._fail(s, "the session host shut down", out)\n                    self._stop(s, now, shutdown=True)\n                except Exception:\n                    log.exception("session %s: could not stop it at shutdown", s.session_id)', '                self._fail(s, "the session host shut down", out)\n                self._stop(s, now, shutdown=True)'),
    ('G', 'C1R5 R2 try_stopping leaves a HELD entry as it is (re-anchored)', '                    if groups[token][0] in (self.STOPPING, self.HELD):     # (C1: a HELD one too, unchanged)', '                    if groups[token][0] == self.STOPPING:     # (C1: a HELD one too, unchanged)'),
    ('H', 'C1R5 R2 _stop sends nothing to a HELD record (re-anchored)', '        if s.child is not None and not self.groups.may_signal(s.group_token):\n            if shutdown and', '        if False:\n            if shutdown and'),
    ('N', "C1R5 R2 the run's _stop sends nothing to a HELD run (re-anchored)", '        if not self.groups.may_signal(("run", local.run_id)):\n            # (C1, R2) HELD (or vetoed)', '        if False:\n            # (C1, R2) HELD (or vetoed)'),
    ('N', 'C1R5 report_stopped keeps what is not proved gone (re-anchored)', '            if not self._release(rid, local, final=True):', '            if not self._release(rid, local, final=True) and False:'),
    ('G', 'C1R5R10 a LIVE entry is fenced', '                if groups[token][0] == self.LIVE:\n                    groups[token][0] = self.FENCED', '                if groups[token][0] == self.LIVE:\n                    pass'),
    ('G', 'C1R5R10 a missing entry is fenced', '        if not found and fence is not None:\n            k, cwd = fence\n            self.entries.setdefault(k, {})[token] = [self.FENCED, cwd]', '        if False:\n            k, cwd = fence\n            self.entries.setdefault(k, {})[token] = [self.FENCED, cwd]'),
    ('G', 'C1R5R10 a FENCED entry refuses admission (re-anchored: C3-2b-1 r1)', '    _FENCE = ("stopping", "held", "fenced", "provisional")', '    _FENCE = ("stopping", "held", "provisional")'),
    ('G', 'C1R5R10 a FENCED entry is reserved as the LIVE one it was', '                    if groups[token][0] in (self.STOPPING, self.HELD):     # (C1: a HELD one too, unchanged)', '                    if groups[token][0] in self._FENCE:     # (C1: a HELD one too, unchanged)'),
    ('H', "C1R5R10 the shutdown's stop of a vetoed group keeps main's bookkeeping", '            if shutdown and s.stopping_since is None and self.groups.state(s.group_token) != self.groups.HELD:', '            if False:'),
    ('H', 'C1R5R10 a HELD group gets no shutdown clock', '            if shutdown and s.stopping_since is None and self.groups.state(s.group_token) != self.groups.HELD:', '            if shutdown and s.stopping_since is None:'),
    ('G', 'C1R5R11 the line waits for the bound', '            if rec[1] or not (final or now - rec[0] >= after):', '            if rec[1]:'),
    ('G', 'C1R5R11 the line is written once', '            rec[1] = True\n            return True', '            return True'),
    ('G', 'C1R5R11 the shutdown says what it keeps', '            if rec[1] or not (final or now - rec[0] >= after):', '            if rec[1] or not (now - rec[0] >= after):'),
    ('N', 'C1R5R11 report_stopped is final', '            if not self._release(rid, local, final=True):', '            if not self._release(rid, local):'),
    ('G', "C1R5R12 off macOS, main's liveness probe", '    if sys.platform != "darwin":\n        from .session_host import group_alive', '    if False:\n        from .session_host import group_alive'),
    ('G', 'C1R5A5 a libproc load failure is no proof (re-anchored: hostlog)', '                "stops is kept and its checkout stays held")\n        return False', '                "stops is kept and its checkout stays held")\n        from .session_host import group_alive\n        return not group_alive(pgid)'),
    ('G', 'C1R5A5 a load failure is said once (re-anchored: hostlog)', '            _LOAD_FAILED_SAID.append(True)\n            log.warning(', '            log.warning('),
    ('N', 'C1R6 R13 the node watches every run not yet proved gone (not only the killed ones)', '            waiting = [rid for rid, local in self.running.items() if not self._proved_gone(local)]', '            waiting = [rid for rid, local in self.running.items() if local.killed and not self._proved_gone(local)]'),
    ('N', 'C1R6 R13 the node watches a run whose leader is already reaped', '            waiting = [rid for rid, local in self.running.items() if not self._proved_gone(local)]', '            waiting = [rid for rid, local in self.running.items() if local.child.poll() is None]'),
    ('NS', "C1R6 R13 the sessions' watch selects every session with a handle (re-anchored: C3-2b-3b; again: C3-2b-4b-2)", '                            and not self.host._proved_gone(s.child) for s in self.host.sessions.values())', '                            and s.child.poll() is None and not self.host._proved_gone(s.child) for s in self.host.sessions.values())'),
    ('H', "C1R6 R13 the host's watch selects every live session, not only this pass's kills", '                if left <= 0 or all(self._proved_gone(s.child) for s in live):', '                if left <= 0 or all(self._proved_gone(s.child) for s in attempted):'),
    ('N', 'C1R6 R13 shut_down watches (re-anchored: C3-2b-4b-2, PR review)', '                watched.append(quietly(lambda: node.await_kills(others, supervised)))', '                watched.append(None)'),
    ('N', 'C1R6 R13 Node.stop_all watches', '        self.kill_runs()\n        self.await_kills()\n        self.report_stopped()', '        self.kill_runs()\n        self.report_stopped()'),
    ('H', 'C1R6 R13 the host watches', '                if left <= 0 or all(self._proved_gone(s.child) for s in live):', '                if True:'),
    ('H', "C1R6 R13 the host shares the node's deadline", '            else:\n                kill_seen = watched_until', '            else:\n                kill_seen = self.clock() + node_groups.POST_KILL_SECONDS'),
    ('N', 'C1R6 R13 the node hands its deadline to the host', '                sessions.shutdown(watched_until=watched[0] if watched else None)', '                sessions.shutdown(watched_until=None)'),
    ('NS', "C1R6 R14 the runner lock is taken with the watch's budget", '        got = self.lock.acquire(timeout=budget) if budget > 0 else self.lock.acquire(blocking=False)', '        got = self.lock.acquire()'),
    ('NS', 'C1R6 R14 no budget left: one non-blocking attempt', '        got = self.lock.acquire(timeout=budget) if budget > 0 else self.lock.acquire(blocking=False)', '        got = self.lock.acquire(timeout=budget) if budget > 0 else self.lock.acquire(timeout=0.5)'),
    ('NS', 'C1R6 R14 contention counts as still unproved (re-anchored: R18)', '            if not got:\n                return True', '            if not got:\n                return False'),
    ('N', 'C1R6 R14 the sessions are given what is left of the window', '            if not waiting and not (others is not None and others(max(left, 0.0))):', '            if not waiting and not (others is not None and others(POST_KILL_SECONDS)):'),
    # (The five C1R6 rows below re-anchored again: Sol's review of 07fb81c gave the fence its resolved directory)
    ('G', 'C1R6 R15 the installation is inside the protected region (re-anchored: R18)', '        proved = begun = False\n        try:\n            with hostlog.BOUNDARY, self.lock:\n                self._admit_fence(token, fence, resolved)\n            begun = True', '        proved = begun = False\n        with hostlog.BOUNDARY, self.lock:\n            self._admit_fence(token, fence, resolved)\n        try:\n            begun = True'),
    ('G', 'C1R6 R15 a cut installation leaves no FENCED entry', '                    else:\n                        self._held_if_fenced(token)', '                    else:\n                        pass'),
    ('G', 'C1R6 R15 an interrupt before the installation leaves the token as it was', '                    if begun:\n                        self._fence(token, fence, resolved)', '                    if True:\n                        self._fence(token, fence, resolved)'),
    ('G', 'C1R6 R15 a proved release completes its cleanup', '                forget()\n        finally:', '                forget()\n        except BaseException:\n            proved = False\n            raise\n        finally:'),
    ('G', 'C1R6 the release fence is not HELD (re-anchored: R18)', '            with hostlog.BOUNDARY, self.lock:\n                self._admit_fence(token, fence, resolved)\n            begun = True', '            with hostlog.BOUNDARY, self.lock:\n                self._fence(token, fence, resolved)\n            begun = True'),
    ('G', 'C1R6 the rule fences admission before the final reads (re-anchored: R18)', '            with hostlog.BOUNDARY, self.lock:\n                self._admit_fence(token, fence, resolved)\n            begun = True', '            begun = True'),
    ('G', 'C1R6 a refused proof makes it HELD (re-anchored)', '                    if begun:\n                        self._fence(token, fence, resolved)', '                    if begun:\n                        pass'),
    ('G', 'C1R6 the rule releases only on proof (re-anchored)', '                proved = proof() is True', '                proved = True'),
    ('N', 'C1R6 the deadline ends the watch (re-anchored)', '            left = deadline - self.clock()\n            if left <= 0:\n                break\n            self.sleep(min(POST_KILL_STEP, left))', '            left = deadline - self.clock()\n            self.sleep(min(POST_KILL_STEP, max(left, POST_KILL_STEP)))'),
    ('N', "C1R6 the node's watch covers the sessions (re-anchored)", '            if not waiting and not (others is not None and others(max(left, 0.0))):', '            if not waiting:'),
    ('L', 'R20 the cut is said only when something was left out', '    return frames, tb is not None', '    return frames, len(frames) >= room'),
    ('L', "R20 the cut's label is rendered by the writer, not at the call", '            cut.append(CUT_FRAMES)', '            cut.append(f"more than {FRAMES_MAX} frames")'),
    ('GS', 'C3-1 the latch comes before the reap', '        self.latched = True             # signalling OFF, for good, BEFORE the anchor goes\n        self._reap()', '        self._reap()\n        self.latched = True'),
    ('GS', 'C3-1 every signal asks the anchor first', '        if not self.anchored():\n            self.emit(f"REFUSED {name}")\n            return False', '        if False:\n            self.emit(f"REFUSED {name}")\n            return False'),
    ('GS', 'C3-1 the anchor needs the CLI unreaped', '        return self.pgid is not None and not self.reaped and not self.latched', '        return self.pgid is not None and not self.latched'),
    ('GS', 'C3-1 the anchor needs signalling not latched off', '        return self.pgid is not None and not self.reaped and not self.latched', '        return self.pgid is not None and not self.reaped'),
    ('GS', 'C3-1 a KILL request waits for the first TERM attempt + the grace', '        if self.clock() >= due:\n            self._kill_now()', '        if True:\n            self._kill_now()'),
    ('GS', 'C3-1 the one KILL sender refuses before the grace', '        if self.first_term_at is None or now < self.first_term_at + self.grace:', '        if self.first_term_at is None:'),
    ('GS', 'C3-1 an early KILL is remembered', '            self.kill_due = due if self.kill_due is None else min(self.kill_due, due)', '            pass'),
    ('GS', 'C3-1 KILL repeated every grace after EOF (re-anchored: C3-2b-1)', '        if self._signal(signal.SIGKILL):\n            self.kill_due = self.clock() + self.grace', '        if self._signal(signal.SIGKILL) and False:\n            self.kill_due = self.clock() + self.grace'),
    ('GS', 'C3-1 absence is required after the reap', '        if after is None or after != ():', '        if False:'),
    ('GS', 'C3-1 a failed post-reap listing is unproved', '        if after is None or after != ():', '        if after is not None and after != ():'),
    ('GS', "C3-1 the marker is bound to this launch (re-anchored: C3-2a, its MAC under the launch secret)", '        record["mac"] = marker_mac(self.key, record)', '        record["mac"] = marker_mac(bytes(KEY_BYTES), record)'),
    ('GS', 'C3-1 the marker carries this boot (re-anchored: C3-2a)', '"leader_exit": self.leader_code,\n                  "boot": self.boot, "restart": restart_value(self.key, outcome)}', '"leader_exit": self.leader_code,\n                  "boot": "00000000-0000-4000-8000-000000000000", "restart": restart_value(self.key, outcome)}'),   # (re-anchored again: C3-3 added `restart` after `boot`)
    ('GS', 'C3-1 a partial GO never starts (re-anchored: C3-2a, the one frame reader)', '                    raise fail("partial" if self.buf else "eof")', '                    if self.buf:\n                        line, self.buf = self.buf, b""\n                        return line\n                    raise fail("eof")'),
    ('GS', 'C3-1 the event pipe is non-blocking', '        for fd in (shim.cmd_fd, shim.event_fd):\n            os.fstat(fd)\n            os.set_inheritable(fd, False)\n            os.set_blocking(fd, False)', '        for fd in (shim.cmd_fd, shim.event_fd):\n            os.fstat(fd)\n            os.set_inheritable(fd, False)\n            os.set_blocking(fd, fd == shim.event_fd)'),
    ('GS', 'C3-1 the CLI leads its own session', '        os.setsid()\n        os.write(hs_w, b"S")', '        os.write(hs_w, b"S")'),
    ('GS', "C3-1 a direct child's SIGPIPE and SIGXFSZ", '        for s in (signal.SIGPIPE, signal.SIGXFSZ):      # what', '        for s in ():      # what'),
    ('GS', "C3-1 the node's ignored signals, ignored for the CLI", '        for s in ignored:                               # ignored', '        for s in ():                               # ignored'),
    # (Retired, the trust-boundary PR's addendum) 'C3-1 the shim keeps SIGCHLD at its default': equivalent on macOS
    # only (on Linux the reset is load-bearing and needs a real test before any use there).
    # The shim's SIGCHLD can only be inherited ignored, and an ignore inherited across exec never auto-reaps;
    # tests/test_groupshim.py's `test_c3_1_an_ignored_sigchld_inherited_across_exec_...` pins that kernel behaviour.
    ('SC', "C3-1 the events are drained before the shim's exit is said", '        for _ in range(1024):\n            if self._pump():', '        for _ in range(0):\n            if self._pump():'),
    ('SC', 'C3-1 lost only once the shim has exited', '        if self._drained_exit() is None:\n            return False', '        if self._drained_exit() is None and False:\n            return False'),
    ('SC', 'C3-1 a stop before GO is never-start', '            if not self._went:\n                self._close_cmd()', '            if False:\n                self._close_cmd()'),
    ('SC', 'C3-1 the command write is pinned under the lock (re-anchored: C3-2b-1)', '    def _command(self, word: bytes) -> None:\n        with hostlog.BOUNDARY, self._wlock:', '    def _command(self, word: bytes) -> None:\n        if True:'),
    ('SC', 'C3-1 GO waits with poll, not select (FD_SETSIZE)', '    p = select.poll()\n    p.register(fd, select.POLLOUT)\n    p.poll(max(0, int(timeout * 1000)))', '    select.select([], [fd], [], timeout)'),
    ('GS', 'C3-1 the grace runs from the TERM attempt, sent or failed (re-anchored twice)', '        at = self.clock()\n        if sig == signal.SIGTERM and self.first_term_at is None:\n            self.first_term_at = at     # the ATTEMPT starts the grace, whatever it answers\n        scope = "group" if group else "pid"\n        call = f"{\'killpg\' if group else \'kill\'}({self.pgid}, {name})"\n        try:\n            if group:\n                self.killpg(self.pgid, sig)\n            else:\n                self.kill(self.pgid, sig)\n', '        at = self.clock()\n        scope = "group" if group else "pid"\n        call = f"{\'killpg\' if group else \'kill\'}({self.pgid}, {name})"\n        try:\n            if group:\n                self.killpg(self.pgid, sig)\n            else:\n                self.kill(self.pgid, sig)\n            if sig == signal.SIGTERM and self.first_term_at is None:\n                self.first_term_at = at\n'),
    ('GS', 'C3-1 EOF stops the group (re-anchored)', '        self._kill_request()            # (the signal first; its diagnostic after)\n        self.diag("EOF on the command pipe', '        self.diag("EOF on the command pipe'),
    ('GS', 'C3-1 never started publishes the bound marker (re-anchored)', '        failed = self.publish("never_started")\n        if failed == EXIT_MARKER_FAILED:\n            return failed\n        self.emit("EMPTY")\n        return EXIT_NOGO if failed is None else failed', '        self.emit("EMPTY")\n        return EXIT_NOGO'),
    ('SC', 'C3-1 the proof checks the boot (re-anchored)', ' or rec["boot"] != boot:\n', ':\n'),
    ('SC', 'C3-1 the EMPTY event is no proof (re-anchored: C3-2a)', '        return self._release_pair() is not None', '        return ("EMPTY",) in self.events or self._release_pair() is not None'),
    ('GS', 'C3-1R1 the command pipe is watched during the launch', '                elif ev.filter == select.KQ_FILTER_READ and ev.ident == self.cmd_fd:\n', '                elif ev.filter == select.KQ_FILTER_READ and ev.ident == self.cmd_fd and self.start_said:\n'),
    ('GS', 'C3-1R1 no group signal before establishment is observed', '        group = self.established\n', '        group = True\n'),
    ('GS', 'C3-1R1 the group, not the pid, once established', '        group = self.established\n', '        group = False\n'),
    ('GS', 'C3-1R1 a pid-only signal is replayed to the group', '        for sig in list(self.pid_only):\n            self._signal(sig)', '        for sig in []:\n            self._signal(sig)'),
    ('GS', 'C3-1R1 a pid-only signal is remembered', '        if not group and sig not in self.pid_only:\n            self.pid_only.append(sig)', '        if False:\n            self.pid_only.append(sig)'),
    ('SC', 'C3-1R2 the reader opens without waiting (and looks before it opens)', '        if not stat.S_ISREG(st.st_mode) or st.st_size > MARKER_MAX:\n            return None\n        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)', '        if st.st_size > MARKER_MAX:\n            return None\n        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)'),
    ('SC', 'C3-1R2 the reader takes a regular file only', '        if not stat.S_ISREG(st.st_mode) or st.st_size > MARKER_MAX:\n            return None\n        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)\n        try:\n            got = os.fstat(fd)\n            if not stat.S_ISREG(got.st_mode) or (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):', '        if st.st_size > MARKER_MAX:\n            return None\n        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)\n        try:\n            got = os.fstat(fd)\n            if False:'),
    ('SC', 'C3-1R2 the strict version (re-anchored: C3-2a)', '        if type(rec["v"]) is not int or rec["v"] != groupshim.MARKER_VERSION:', '        if rec["v"] != groupshim.MARKER_VERSION:'),
    ('SC', 'C3-1R3 poll() reads the marker by itself (re-anchored: C3-2a)', '        if self.leader_code is None:\n            rec = self._release_pair()', '        if self.leader_code is None and self.proc.returncode is not None:\n            rec = self._release_pair()'),
    ('GS', 'C3-1R4 a directory-sync failure is said, and exits non-zero', '        if result == UNSYNCED:\n            self.emit(f"UNSYNCED {err}")', '        if False:\n            self.emit(f"UNSYNCED {err}")'),
    ('GS', 'C3-1R4 the diagnostics never write in the loop', '            self.lines.append(line)\n            self.cond.notify()\n', '            self.lines.append(line)\n            self.cond.notify()\n        if self.path is not None:\n            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)\n            os.write(fd, line.encode())\n            os.close(fd)\n'),
    ('GS', 'C3-1R4 a failing sink cannot raise into the loop', '        try:\n            self.sink.put(msg)\n        except Exception:\n            pass', '        self.sink.put(msg)'),
    ('GS', 'C3-1 a failed listing is never empty (re-anchored)', '        if members is None or not set(members) <= {self.pgid} or self._exited() is None:', '        if members is not None and (not set(members) <= {self.pgid} or self._exited() is None):'),
    ('GS', 'C3-1 a listed member is never empty (re-anchored)', '        if members is None or not set(members) <= {self.pgid} or self._exited() is None:', '        if members is None or self._exited() is None:'),
    ('GS', 'C3-1 the leader is a confirmed zombie (re-anchored)', '        if members is None or not set(members) <= {self.pgid} or self._exited() is None:', '        if members is None or not set(members) <= {self.pgid}:'),
    ('GS', "C3-1 the shim drops its copies of the CLI's stdio (re-anchored twice)", '        for fd in (hs_w, rel_r, *stdio):\n            _close(fd)                # the CLI', '        for fd in (hs_w, rel_r):\n            _close(fd)                # the CLI'),
    ('GS', 'C3-1R1 the child execs only once released (re-anchored)', '        if os.read(rel_r, 1) != b"G":\n            raise OSError(0, "not released")\n', ''),
    ('GS', 'C3-1R5 the diagnostics start is best-effort', '        except Exception:\n            self.failed = True', '        except ZeroDivisionError:\n            self.failed = True'),
    ('GS', 'C3-1R5 RELEASE is read before chdir', '        stage = "release"\n        # RELEASE, before any checkout work', '        os.chdir(spec["cwd"])\n        stage = "release"\n        # RELEASE, before any checkout work'),
    ('GS', "C3-1R5 the child closes the shim's ends first (re-anchored: C3-2a)", '        for fd in shims_ends:\n            _close(fd)', '        for fd in ():\n            _close(fd)'),
    ('GS', 'C3-1R5 the kqueue wait is contained', '            except OSError as e:\n                if not self.degraded:', '            except ZeroDivisionError as e:\n                if not self.degraded:'),
    ('GS', 'C3-1R6 the watch is installed before RELEASE is written', '        self.gate("register", str(pid))\n        try:\n            self.kq.control([select.kevent(pid,', '        os.write(rel_w, b"G")\n        self.gate("register", str(pid))\n        try:\n            self.kq.control([select.kevent(pid,'),
    ('GS', 'C3-1 an unobserved exec is unknown, not failed', '        elif self.hs_eof and self.leader_exited and not self.released:\n', '        elif self.hs_eof and self.leader_exited:\n'),
    ('SC', "C3-2a the secret is not on the shim's argv (re-anchored: C3-2b-1)", '            argv = [python or sys.executable, "-I", "-S", "-c", _BOOT, _PACKAGE_ROOT,', '            argv = [python or sys.executable, "-I", "-S", "-X", "k=" + key.hex(), "-c", _BOOT, _PACKAGE_ROOT,'),
    ('GS', 'C3-2a the secret is in no diagnostic', '            shim.diag("the launch secret is received")', '            shim.diag(f"the launch secret is received: {shim.key.hex()}")'),
    ('SC', 'C3-2a the HMAC check', '        if not hmac.compare_digest(groupshim.marker_mac(key, rec), mac):\n            return None', '        if False:\n            return None'),
    ('SC', "C3-2a the release needs the shim's own terminal status (the pair's first half; re-anchored: review round 1)", '        if type(status) is not int or rec is None or (status, rec["outcome"]) not in PROOF_PAIRS:\n            return None', '        if rec is None:\n            return None'),
    ('SC', "C3-2a the release needs the authenticated marker (the pair's second half; re-anchored: review round 1)", '        rec = read_marker(self.marker, self._key, self.boot)\n        if type(status) is not int', '        rec = read_marker(self.marker, self._key, self.boot) or {"outcome": "empty", "leader_exit": None}\n        if type(status) is not int'),
    ('SC', "C3-2a the marker's outcome must belong with the status", ' or (status, rec["outcome"]) not in PROOF_PAIRS:', ' or status not in {s for s, _ in PROOF_PAIRS}:'),
    ('SC', 'C3-2a R3 a status nobody observed is UNKNOWN, never a status', '            except ChildProcessError:\n                self._status = STATUS_UNKNOWN', '            except ChildProcessError:\n                self._status = 0'),
    ('SC', 'C3-2a R3 Popen never reaps the shim behind the handle', '        proc.returncode = _OWNED        # (R3', '        pass        # (R3'),
    ('SC', 'C3-2a a refused launch is not lost', '        return not self.refused() and not self.empty()', '        return not self.empty()'),
    ('SC', 'C3-2a start() refuses an existing marker path', '        else:\n            raise FileExistsError(errno.EEXIST, "the marker path exists: refused, and left as it is", marker)', '        else:\n            pass'),
    ('SC', 'C3-2a the marker directory must be private', '    if stat.S_IMODE(st.st_mode) & 0o077:', '    if False:'),
    ('GS', 'C3-2a the boot identity is kern.bootsessionuuid', 'BOOT_SYSCTL = b"kern.bootsessionuuid"', 'BOOT_SYSCTL = b"kern.uuid"'),
    ('GS', 'C3-2a no valid NONCE frame, nothing starts', '        self.key = parse_nonce(self._read_frame(MAX_NONCE, NoSecret))', '        try:\n            self.key = parse_nonce(self._read_frame(MAX_NONCE, NoSecret))\n        except NoSecret:\n            self.key = bytes(KEY_BYTES)'),
    ('GS', 'C3-2a a second NONCE frame is refused', '        if line.split(b" ", 1)[0] == b"NONCE":\n            raise NoSecret("duplicate")', '        if False:\n            raise NoSecret("duplicate")'),
    ('GS', "C3-2a the degraded loop's KILL gate", '            if self.kill_due is not None and self.clock() >= self.kill_due:\n                if not self._anchor_confirmed():\n                    return self._unanchored()\n                self._kill_now()', '            if True:\n                if not self._anchor_confirmed():\n                    return self._unanchored()\n                self._signal(signal.SIGKILL)'),
    ('GS', 'C3-2a the degraded loop keeps the ORIGINAL first TERM time', '        self.kill_due = self.first_term_at + self.grace     # the ORIGINAL', '        self.kill_due = self.clock() + self.grace     # the ORIGINAL'),
    ('GS', 'C3-2a a crash after the fork goes to the degraded stop (re-anchored: review round 1)', '        code = shim.stop_after_crash(e)', '        return EXIT_CRASH'),
    ('GS', 'C3-2a R5 the marker is created exclusively', '        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)', '        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)'),
    ('GS', 'C3-2a R5 the shim never unlinks', '        return NOT_PUBLISHED, e.errno or -1     # the file is left as it is, possibly partial: never unlinked', '        os.unlink(path)\n        return NOT_PUBLISHED, e.errno or -1     # the file is left as it is, possibly partial: never unlinked'),
    ('GS', 'C3-2a R5 a file-sync failure is not a proof-bearing exit', '        return NOT_PUBLISHED, e.errno or -1     # the file is left as it is, possibly partial: never unlinked', '        return UNSYNCED, e.errno or -1     # the file is left as it is, possibly partial: never unlinked'),
    ('GS', 'C3-2a R2 nothing runs between a post-fork crash and the degraded stop', '        code = shim.stop_after_crash(e)', '        shim.diag(render_crash("crashed", *crash_frames(e)))\n        code = shim.stop_after_crash(e)'),
    # (Ownership C3-2b-1) DESIGN_NOTES "Ownership C3-2b-1", its mutation check
    ('GS', 'C3-2b-1 the shim repeats KILL after a command', '        if self._signal(signal.SIGKILL):\n            self.kill_due = self.clock() + self.grace', '        if self._signal(signal.SIGKILL) and self.eof:\n            self.kill_due = self.clock() + self.grace'),
    ('SC', 'C3-2b-1 E the package root comes after the standard library', 'sys.path.append(sys.argv.pop(1))', 'sys.path.insert(0, sys.argv.pop(1))'),
    ('SC', 'C3-2b-1 E the shim runs without site', '"-I", "-S", "-c", _BOOT', '"-I", "-c", _BOOT'),
    ('SH', "C3-2b-1 D the handle's locks are host locks", '        with hostlog.BOUNDARY, self._wait_lock:\n            if self._status is not None:\n                return self._status', '        with self._wait_lock:\n            if self._status is not None:\n                return self._status'),
    ('SJ', 'C3-2b-1 a commit never replaces a record', '        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)', '        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)'),
    ('SJ', 'C3-2b-1 one bad journal entry is never skipped (re-anchored: C3-2b-1 r1)', '                what = f"errno {e.errno}" if isinstance(e, OSError) else str(e)\n', '                continue\n'),
    ('SJ', 'C3-2b-1 an unreadable journal closes admission', '        groups.close_admission(e.reason)\n        return e.reason', '        return e.reason'),
    ('GR', 'C3-2b-1 closed admission refuses every start', '            if self.closed is not None:     # (C3-2b-1: admission closed for the whole node)\n                return False, None', '            if False:     # (C3-2b-1: admission closed for the whole node)\n                return False, None'),
    ('GR', 'C3-2b-1 closed admission blocks every directory', '            if self.closed is not None:     # (C3-2b-1: admission closed: every directory)\n                return True', '            if False:     # (C3-2b-1: admission closed: every directory)\n                return True'),
    ('GR', 'C3-2b-1 a restored reservation is HELD', '                self.entries.setdefault(k, {})[token] = [self.HELD, cwd]\n            self.held.add(token)', '                self.entries.setdefault(k, {})[token] = [self.LIVE, cwd]'),
    ('NR', 'C3-2b-1 restore precedes admission (the restore at node start)', '        closed = shimjournal.restore(self.groups, self.state.root, restored)\n', '        closed = None\n'),   # (re-anchored: C3-3 passes the restored records out for the restore watch; the review fixes' R3 restores from the resolved root)
    ('SL', 'C3-2b-1 the record is committed before GO (re-anchored: C3-2b-1 r1, C3-2b-2)', '        journal.commit(out.record)\n        out.committed = True', '        pass\n        out.committed = True'),
    ('SL', 'C3-2b-1 no registry entry before the commit (re-anchored: C3-2b-1 r2)', '    if groups.blocked(cwd):\n        out.outcome = NOT_ADMITTED\n', '    if not groups.start(cwd, out.token, lambda: None, k=k)[0]:\n        out.outcome = NOT_ADMITTED\n'),
    ('SL', 'C3-2b-1 a failure before the commit reaps the shim (re-anchored: C3-2b-1 r1)', '        if handle is None or handle.abandon_before_go(ABANDON_SECONDS) is not None:\n            owners.unpark(out)', '        if True:\n            owners.unpark(out)'),
    ('SL', 'C3-2b-1 a failed or ambiguous GO keeps the reservation, fenced (re-anchored: C3-2b-1 r1)', '            out.handle.close_commands()\n            groups.stopping(out.token)', '            out.handle.close_commands()'),
    ('SL', 'C3-2b-1 the record is removed before the reservation is lifted (re-anchored: C3-2b-1 r1)', '            journal.remove(launch.launch_id)\n            return True\n\n        def forget() -> None:\n            _pause(pause, "record-removed", launch)\n        if not groups.release(launch.token, proof, forget, fence=(launch.key, launch.cwd)):\n            return KEPT\n', '            return True\n\n        def forget() -> None:\n            _pause(pause, "record-removed", launch)\n        if not groups.release(launch.token, proof, forget, fence=(launch.key, launch.cwd)):\n            return KEPT\n        journal.remove(launch.launch_id)\n'),
    ('SL', 'C3-2b-1 release only on evidence: lost() is none (re-anchored: C3-2b-4a review round 1, R2)', '                proved = handle.empty() or handle.refused()\n', '                proved = handle.empty() or handle.refused() or handle.lost()\n'),
    ('SL', 'C3-2b-1 release only on evidence: an exit alone is none (re-anchored: C3-2b-4a review round 1, R2)', '                proved = handle.empty() or handle.refused()\n', '                proved = handle.shim_poll() is not None\n'),
    # (Ownership C3-2b-1, review round 1) DESIGN_NOTES "Ownership C3-2b-1: review round 1", its mutation rows
    ('GR', 'C3-2b-1 r1 R1 the entry is provisional before GO', '            self.entries.setdefault(k, {})[token] = [self.PROVISIONAL, cwd]', '            self.entries.setdefault(k, {})[token] = [self.LIVE, cwd]'),
    ('GR', 'C3-2b-1 r1 R1 a PROVISIONAL entry fences admission', '    _FENCE = ("stopping", "held", "fenced", "provisional")', '    _FENCE = ("stopping", "held", "fenced")'),
    ('GR', 'C3-2b-1 r1 R1 only a PROVISIONAL entry is made LIVE', '                if token in groups and groups[token][0] == self.PROVISIONAL:\n                    groups[token][0], done = self.LIVE, True', '                if token in groups:\n                    groups[token][0], done = self.LIVE, True'),
    ('SL', 'C3-2b-1 r1 R1 LIVE only on a confirmed GO', '        try:\n            out.handle.go(argv, cwd=cwd, env=env, kill_grace=kill_grace, timeout=go_timeout)', '        groups.confirm_live(out.token)\n        try:\n            out.handle.go(argv, cwd=cwd, env=env, kill_grace=kill_grace, timeout=go_timeout)'),
    ('SL', 'C3-2b-1 r1 R1 GO is written outside the registry lock', '            out.handle.go(argv, cwd=cwd, env=env, kill_grace=kill_grace, timeout=go_timeout)\n', '            with groups.lock:\n                out.handle.go(argv, cwd=cwd, env=env, kill_grace=kill_grace, timeout=go_timeout)\n'),
    ('SL', 'C3-2b-1 r1 R1 the entry survives an interrupt', '    groups.restore_held(out.token, [out.key], out.cwd)\n    if handle is not None:\n        handle.close_commands()', '    groups._gone(out.token)\n    if handle is not None:\n        handle.close_commands()'),
    ('SJ', 'C3-2b-1 r1 R2 the parent sync is recorded only after it returned', '            _sync_dir(parent)\n            self._parent_synced = True', '            self._parent_synced = True\n            _sync_dir(parent)'),
    ('SJ', 'C3-2b-1 r1 R3 a failed commit removes nothing', '        finally:\n            os.close(fd)\n        _sync_dir(self.directory)', '        finally:\n            os.close(fd)\n        try:\n            _sync_dir(self.directory)\n        except BaseException:\n            os.unlink(path)\n            raise'),
    ('SJ', "C3-2b-1 r1 R3 an unreadable entry is named by its path", '{os.path.join(self.directory, name)!r}', '{name!r}'),
    ('SL', 'C3-2b-1 r1 R3 a commit that raised with its file left is fenced', '    if step == _BEFORE_COMMIT or (step == _COMMITTING and not journal.exists(out.launch_id)):', '    if step <= _COMMITTING:'),
    ('SL', 'C3-2b-1 r1 R4 the owner is parked before its shim exists', '    owners.park(out)        # (R4: the owner is findable before its shim can exist)\n', '    pass\n'),
    ('SL', 'C3-2b-1 r1 R4 a release is reported once (re-anchored: C3-2b-1 r2)', '        if launch.lifecycle == Launch.RELEASED:\n            return ALREADY_RELEASED', '        if False:\n            return ALREADY_RELEASED'),
    ('SL', "C3-2b-1 r1 R4 a release holds the launch's own lock (re-anchored: C3-2b-1 r2)", '    with hostlog.BOUNDARY, launch.state_lock:\n        if launch.lifecycle == Launch.RELEASED:', '    with hostlog.BOUNDARY:\n        if launch.lifecycle == Launch.RELEASED:'),
    ('SHL', 'C3-2b-1 r1 R4 a spawn with no handle gets one and is reaped', '            if child is None and proc is not None:      # (spawned, but its handle was never made: make one now)\n                child = cls(proc, cmd_w, evt_r, key=key, boot=boot, marker=marker)\n', ''),
    ('SHL', 'C3-2b-1 r1 R4 an interrupt while the secret is sent abandons the shim', '            child._send_secret()\n        except BaseException:\n            child.abandon_before_go(ABANDON_SECONDS)\n            raise', '            child._send_secret()\n        except BaseException:\n            raise'),
    # (Ownership C3-2b-1, review round 2) DESIGN_NOTES "Ownership C3-2b-1: review round 2"
    ('SL', 'C3-2b-1 r2 R5 launch never makes the entry LIVE', '        _pause(pause, "went", out)\n', '        _pause(pause, "went", out)\n        groups.confirm_live(out.token)\n'),
    ('SL', "C3-2b-1 r2 R5 accept checks confirm_live's result (re-anchored: C3-2b-1 r3)", '                done = groups.confirm_live(self.token)', '                groups.confirm_live(self.token)\n                done = True'),
    ('SL', 'C3-2b-1 r2 R5 an interrupt inside accept fences again (re-anchored: C3-2b-1 r3)', '                groups.hold_if_provisional(self.token)\n                raise', '                raise'),
    ('SL', 'C3-2b-1 r2 R6 an ACTIVE launch is not eligible for release', '        if launch.lifecycle == Launch.ACTIVE:\n            return KEPT', '        if False:\n            return KEPT'),
    ('SL', 'C3-2b-1 r2 R6 RELEASED only by the caller that retired the record', '        if not groups.release(launch.token, proof, forget, fence=(launch.key, launch.cwd)):\n            return KEPT\n        launch.lifecycle = Launch.RELEASED', '        launch.lifecycle = Launch.RELEASED\n        if not groups.release(launch.token, proof, forget, fence=(launch.key, launch.cwd)):\n            return KEPT'),
    ('SL', 'C3-2b-1 r2 R6 a failed launch becomes ABANDONED', '        _move(out, Launch.ABANDONED, (Launch.ACTIVE, Launch.HANDED_OFF))', '        pass'),
    # (Ownership C3-2b-1, review round 3) DESIGN_NOTES "Ownership C3-2b-1: review round 3"
    ('GR', 'C3-2b-1 r3 R7 accept never fences after LIVE is committed', '                if token in groups and groups[token][0] == self.PROVISIONAL:\n                    groups[token][0], done = self.HELD, True', '                if token in groups:\n                    groups[token][0], done = self.HELD, True'),
    ('SL', "C3-2b-1 r3 R7 accept decides from the registry's state", '                groups.hold_if_provisional(self.token)\n', '                if "done" not in locals():\n                    groups.restore_held(self.token, [self.key], self.cwd)\n'),
    ('SL', 'C3-2b-1 r3 R8 the sweep takes ABANDONED launches only', '        if launch.lifecycle == Launch.ABANDONED:\n            return release(', '        if True:\n            return release('),
    ('N', 'LATCH the first signal latches before it raises', '        self.latched = True\n        raise KeyboardInterrupt', '        raise KeyboardInterrupt\n        self.latched = True'),
    ('N', 'LATCH a later signal only counts: it does not raise', '            self.further += 1\n            return\n', '            self.further += 1\n'),
    # (re-anchored, supervisor review fixes: the start's own cleanup boundary repeats the bare two lines)
    ('N', 'LATCH the exception route out of the loop latches', '        except BaseException:\n            latch.latch()       # (an ordinary exception out of the loop', '        except BaseException:\n            pass       # (an ordinary exception out of the loop'),
    ('N', 'LATCH an interrupt raised directly latches', '        except KeyboardInterrupt:\n            latch.latch()', '        except KeyboardInterrupt:\n            pass'),
    ('N', "LATCH run's exception exit latches", '        except BaseException as e:\n            latch.latch()', '        except BaseException as e:\n            pass'),
    ('N', 'LATCH the latch is not cleared before the final wait', '        latch.latch()\n        latch.say()\n        _exit_if_stalled(0)', '        latch.latched = False\n        latch.say()\n        _exit_if_stalled(0)'),
    ('N', 'LATCH SIGINT is covered (re-anchored: R1)', '        signal.signal(signal.SIGINT, latch.on_signal)', '        pass'),
    ('N', 'an inherited ignored SIGINT stays ignored', '    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:\n', '    if True:\n'),
    ('N', 'LATCH the further signals are said', '            if self.further:\n', '            if False:\n'),
    # (Ownership C3-2b-2, Part 0: the independent review's findings on the helpers)
    ('SL', 'C3-2b-2 P0.1 a STARTED launch stays parked until accept', '        _move(out, Launch.HANDED_OFF, (Launch.ACTIVE,))\n        _pause(pause, "handed", out)', '        owners.unpark(out)\n        _move(out, Launch.HANDED_OFF, (Launch.ACTIVE,))\n        _pause(pause, "handed", out)'),
    ('SL', 'C3-2b-2 P0.1 accept unparks (re-anchored: C3-2b-3 Part 0.c, only when it answers True)', '            if done is True and self.owners is not None:\n                self.owners.unpark(self)', '            if self.owners is not None:\n                self.owners.unpark(self)'),
    ('SL', 'C3-2b-2 P0.2 release decides "has a record" from committed (re-anchored: C3-2b-3)', '        if not launch.committed and not journal.exists(launch.launch_id):', '        if launch.record is None:'),
    ('SL', 'C3-2b-3 P0.a the no-record path also needs nothing at the record path', '        if not launch.committed and not journal.exists(launch.launch_id):', '        if not launch.committed:'),
    ('SL', 'C3-2b-3 P0.b an ended CLI whose shim runs is fenced STOPPING', '            if handle.leader_code is not None:\n                groups.stopping(launch.token)', '            if False:\n                groups.stopping(launch.token)'),
    ('SL', 'C3-2b-3 P0.b a running CLI is left alone', '            if handle.leader_code is not None:\n                groups.stopping(launch.token)', '            if True:\n                groups.stopping(launch.token)'),
    # (Ownership C3-2b-3, B: the two-phase supervised start; each runs tests/test_supervised_launch.py)
    ('HSV', 'C3-2b-3 B.1 a pending start blocks a second start and any write', '            if s.attempt is not None:\n                return      # (C3-2b-3, B.1) its supervised start is pending', '            if False:\n                return      # (C3-2b-3, B.1) its supervised start is pending'),
    ('NSV', 'C3-2b-3 B.1 a pending start holds its slot', '                if x.child is not None or x.attempt is not None\n', '                if x.child is not None\n'),
    ('NSV', 'C3-2b-3 B.1 the watchdog cancels pending starts', '                    self.host.withdraw_starts("self-stop")\n                    # (rulings S and X)', '                    pass\n                    # (rulings S and X)'),
    ('NSV', 'C3-2b-3 B.2 the launch runs with the runner lock let go (re-anchored: review round 1)', '        for a in todo:\n            host.run_attempt(a)\n        with hostlog.BOUNDARY, self.lock:\n', '        with hostlog.BOUNDARY, self.lock:\n            for a in todo:\n                host.run_attempt(a)\n'),
    ('HSV', 'C3-2b-3 B.3 an ended session withdraws its start', '        self._withdraw(s, "ended")      # (C3-2b-3, B.3', '        pass      # (C3-2b-3, B.3'),
    ('HSV', 'C3-2b-3 B.3 a cancel of its turn withdraws the start', '                        self._withdraw(s, "cancelled")', '                        pass'),
    ('HSV', 'C3-2b-3 B.3 the shutdown withdraws the starts', '        self.withdraw_starts("shutdown")    # (C3-2b-3, B.3', '        pass    # (C3-2b-3, B.3'),
    ('HSV', 'C3-2b-3 B.3 the GO boundary honours a withdrawal', '            if self.invalid is not None:\n                return False\n            self.go_begun = True', '            self.go_begun = True'),
    ('SLV', 'C3-2b-3 B.3 the GO boundary is asked before GO', '        if proceed is not None and not proceed(out):', '        if False:'),
    ('HSV', 'C3-2b-3 B.3 a withdrawn start is never attached (re-anchored: review round 3)', 'valid = (mine and not stopping and a.withdrawn() is None and s.child is None and not s.ended\n', 'valid = (mine and not stopping and s.child is None and not s.ended\n'),
    # (Ownership C3-2b-3, review round 3)
    ('HSV', "C3-2b-3 S1 the process's binding is the reserve-time one (re-anchored: C3-2b-3b)", '        self._started(s, view, getattr(la.record, "shim_start", None), now, bind)', '        self._started(s, view, getattr(la.record, "shim_start", None), now, s.bind)'),
    ('HSV', 'C3-2b-3 S2 the GO boundary asks the start gate', '            allowed = self.gate is None or bool(self.gate())', '            allowed = True'),
    ('HSV', 'C3-2b-3 S2 nothing is attached past the start gate', 'not s.ended\n                         and (self.may_start is None or self.may_start()))', 'not s.ended)'),
    ('NSV', "C3-2b-3 N1 the launch phase's exception waits for the pass's reports", '        launch_error = None\n        try:\n            self._launch_phase()', '        launch_error = None\n        self._launch_phase()\n        try:\n            pass'),
    ('NSV', "C3-2b-3 N3 the pass's self-stop call keeps a refusal for the end of the pass", 'self._emit(self._served(lambda: self.host.stop_turns(self._self_stop_detail())))', 'self._emit(self.host.stop_turns(self._self_stop_detail()))'),
    # (Ownership C3-2b-3b, Part 0)
    ('NSV', "C3-2b-3b P0.e N2 a failed start's ended goes out in the same pass", "handoff takes it.\n                self._emit([])", "handoff takes it.\n                pass"),
    ('HSV', 'C3-2b-3b P0.e N4 a withdrawn pending start is not starting', 'self.child is None and self.attempt.withdrawn() is None:', 'self.child is None:'),
    # (Ownership C3-2b-3b: the view, the proof phase and the three facts; each runs its own tests)
    ('HSF', 'C3-2b-3b A the predicate is the narrow view', '        return isinstance(self.child, SupervisedView)', '        return isinstance(self.child, ShimChild)'),
    ('HSF', 'C3-2b-3b A a session holds the view, never the full handle', '        view = SupervisedView(la.handle.piped_io)', '        view = la.handle'),
    ('HSF', 'C3-2b-3b A the view has no process identity', '    pid = None\n\n    def __init__(self, io: Any):', '    pid = 1\n\n    def __init__(self, io: Any):'),
    ('NSF', 'C3-2b-3b B the proof is read with the runner lock let go (re-anchored: review round 1, decision 1)', '                results = host.prove([target])\n                with hostlog.BOUNDARY, self.lock:\n                    released += host.apply_proofs(results)', '                with hostlog.BOUNDARY, self.lock:\n                    results = host.prove([target])\n                    released += host.apply_proofs(results)'),
    ('HSF', 'C3-2b-3b B a result is applied only to its own session, incarnation and launch', '            if s is None or s.gen != gen or s.launch is not la or not self._supervised(s):', '            if s is None or not self._supervised(s):'),
    ('HSF', 'C3-2b-3b B a release only once its bookkeeping is done (re-anchored: review round 1, and decision 1)', '        targets = [(s.session_id, s.gen, s.launch, s.sup_settled and s.sup_seen in ("exit", "refused"),', '        targets = [(s.session_id, s.gen, s.launch, True,'),
    ('HSF', 'C3-2b-3b C an exit fences first (re-anchored: review round 1)', '            self.groups.stopping(s.group_token)     # (FIRST: the fence, at the observation)\n', ''),
    ('HSF', "C3-2b-3b C the exit's final output is read before it is settled (re-anchored: review round 1, PS2 merge)", '                corrected = self._final_reads(s, now, out)          # (THEN: what arrived with the exit)\n', '                corrected = True\n'),
    ('HSF', 'C3-2b-3b C LOST holds the checkout (re-anchored: review round 1)', '                self.groups.restore_held(s.group_token, [s.group_key], s.cwd)      # (fenced, proof-only, first)\n', ''),
    ('HSF', 'C3-2b-3b C REFUSED is released as never started (re-anchored: review round 1)', '        if v.proof == "refused":\n            return "refused"', '        if v.proof == "refused":\n            return None'),
    # (Ownership C3-2b-3b, review round 1)
    ('HSF', 'C3-2b-3b R1 the bookkeeping is complete only once the turn is settled', '        out = self._outbox\n        if s.sup_seen == "refused":', '        out = self._outbox\n        s.sup_settled = True\n        if s.sup_seen == "refused":'),
    ('HSF', 'C3-2b-3b R1 the final reads are made once (re-anchored: C3-2b-4b-2 review finding 1)', '            if not s.sup_read and io:\n', '            if io:\n'),
    ('HSF', "C3-2b-3b R1 one session's apply that raises skips no other and keeps its fence (re-anchored: review round 2)", '            try:\n                if self.finish_observation(s, rel, now):\n                    released.append(la)\n            except Exception:', '            try:\n                if self.finish_observation(s, rel, now):\n                    released.append(la)\n            except ZeroDivisionError:'),
    # (Ownership C3-2b-3b, review round 2)
    ('HSF', 'C3-2b-3b R5 every observation of a batch is fenced before any bookkeeping starts', '                self.apply_observation(s, obs, rel, now)\n            except Exception:', '                self.apply_observation(s, obs, rel, now)\n                self.finish_observation(s, rel, now)\n            except Exception:'),
    # (Ownership C3-2b-3b, review round 4)
    ('HSF', "C3-2b-3b round 4 a launch the sweep released has its pipes closed (re-anchored: C3-2b-4a L6; again: C3-2b-4c Q2, and its review F2)", '            if la.lifecycle == shimlaunch.Launch.RELEASED and la.handle is not None:', '            if False:'),
    # (Ownership C3-2b-3b, review round 3 addendum: R8, N5, N6)
    # (C3-2b-6, supervised steering) R8's rows: "no steer slot for a supervised session" RETIRED with its guard (Q4:
    # a supervised session's offer takes a slot as any session's; a stale offer whose capability is absent is refused
    # by the guard every session has, pinned by the Q5 pins); "the watchdog's steer deadlines serve every other
    # session before a refusal" RETIRED: no steering route refuses a supervised session any more (the supervised
    # steering stop), so its catch has no reachable refusal, and its pin became
    # test_c3_2b_6_the_watchdog_cuts_a_supervised_held_end_by_command_...; "a held end's cut refuses only once a cut
    # is due" KEPT, its meaning now "never refuses" (its mutant inserts a refusal, which the R8.3 pin and the C3-2b-6
    # watchdog pin catch)
    ('HSF', "C3-2b-3b R8 a held end's cut refuses only once a cut is due", '        if self.steer_stopped or (slot is not None and slot.stopping):\n            return\n        with hostlog.BOUNDARY, self._steer_stop_lock:', '        if self.steer_stopped or (slot is not None and slot.stopping):\n            return\n        self._unfinished(s, "a held end\'s cut")\n        with hostlog.BOUNDARY, self._steer_stop_lock:'),
    ('SCV', "C3-2b-3b N5 the view's pipe object is I/O only", '        self._io = PipedIO(proc.stdin, proc.stdout) if proc.stdin is not None else None', '        self._io = PipedChild(proc) if proc.stdin is not None else None'),
    ('HSF', 'C3-2b-3b N6 a settled LOST launch is no longer a proof target', '                if s.launch is not None and self._supervised(s) and not self.held_for_good(s)]', '                if s.launch is not None and self._supervised(s)]'),
    ('NSF', 'C3-2b-3b N6 a settled LOST launch does not keep the node active', '                    or any(not (s.supervised and s.sup_seen == "lost" and s.sup_settled) and (', '                    or any(True and ('),
    # (Ownership C3-2b-3b, review round 3)
    ('HSF', 'C3-2b-3b R7 a handshake message is failed once when the supervisor is lost (re-anchored: C3-2b-4a L1)', '                elif not s.sup_start_failed and s.inbox and ((s.provider.waits_for_ready and not s.ready) or s.checking):', '                elif False:'),
    # (Ownership C3-2b-4a)
    ('HSF', 'C3-2b-4a L6 a release that raises still has its launch closed (re-anchored: review round 1, R3; again: C3-2b-4c Q2, the application, and its review F1)', '                    closed.append(la)       # (C3-2b-4a, L6(a): its handle closed whatever applying it does)\n                    if io:', '                    if io:\n                        self._released_io(s, *io[0])\n                    closed.append(la)\n                    if False:'),
    ('HSF', "C3-2b-4a L1 a failed start's lost settlement takes no handshake branch", '                elif not s.sup_start_failed and s.inbox and ((s.provider.waits_for_ready and not s.ready) or s.checking):', '                elif s.inbox and ((s.provider.waits_for_ready and not s.ready) or s.checking):'),
    ('HSF', "C3-2b-4a L1 a failed start's exit settlement takes no handshake branch", '                handshake = not s.sup_start_failed\n', '                handshake = True\n'),
    # (C3-2b-6, Q4) "C3-2b-4a L2 a supervised session advertises no steering" RETIRED with its filter: a supervised
    # session advertises what its CLI says (pinned by test_q4_a_supervised_session_advertises_what_its_cli_says_...)
    ('HSF', 'C3-2b-4a L3 a settled LOST session is ended, its checkout held', '        if s.sup_seen == "lost" and s.sup_settled and not s.ended:\n            self._end_held(s, self.LOST_ENDED, now)', '        if False:\n            self._end_held(s, self.LOST_ENDED, now)'),
    ('NSF', 'C3-2b-4a L4 the watchdog enforces the proof-pending deadline (re-anchored: review round 1)', '                self.host.proof_deadlines(into=self.watched_steer)', '                pass'),
    ('NSF', 'C3-2b-4a r1 the expiry is reported ahead of a reconciliation', '                self.host.proof_deadlines(into=self.watched_steer)', '                self.host.proof_deadlines(into=self.watched)'),
    ('NSF', 'C3-2b-4a L4 the deadline is the shutdown budget', '        self.host.proof_deadline = self.shutdown_bound', '        self.host.proof_deadline = None'),
    ('HSF', 'C3-2b-4a L4 the deadline counts from the first observation, never reset', '            if s.sup_over_since is None:\n                s.sup_over_since = now', '            if True:\n                s.sup_over_since = now'),
    ('HSF', 'C3-2b-4a L4 an expired launch is HELD (re-anchored: review rounds 1, R1, and 2, R5; C3-2b-4b-1, P3(b))', '        promoted = self.groups.try_hold(s.group_token)      # (fenced, proof-only; promote only, never install)\n', '        promoted = node_groups.Groups.RESERVED\n'),
    ('HSF', "C3-2b-4a L4 an expired launch's unsettled turn is failed (re-anchored: C3-2b-6, Sol's review of 1a256be, finding 2)", '                self._fail(s, failed, out)', '                pass'),
    ('HSF', 'C3-2b-4a L4 an expired session is ended (re-anchored: review round 2, R5)', '        self._end_held(s, reason, now, out)', '        pass'),
    ('HSF', 'C3-2b-4a L5 a refused start is counted', '            self._refused_start(s, now, out)\n        else:', '            pass\n        else:'),
    ('HSF', 'C3-2b-4a L5 refused starts are bounded per starting message', '        if n >= REFUSED_STARTS_MAX:', '        if False:'),
    ('HSF', 'C3-2b-4a L5 the next start after a refusal waits its backoff', '                and now < s.refused_starts[2]):', '                and False):'),
    ('HSF', 'C3-2b-4a L1 a supervised start that failed is recorded', '                s.sup_start_failed = True       # (C3-2b-4a, L1', '                pass       # (C3-2b-4a, L1'),
    # (C3-2b-4a, review round 1)
    ('HSF', 'C3-2b-4a r1 R1(a) the expiry never installs a reservation (re-anchored: review round 2, R5; C3-2b-4b-1, P3(b))', '        promoted = self.groups.try_hold(s.group_token)      # (fenced', '        promoted = self.groups.restore_held(s.group_token, [s.group_key], s.cwd) or node_groups.Groups.RESERVED      # (fenced'),
    # (C3-2b-4a, review round 2)
    # (Ownership C3-2b-4b-1, Part 0)
    ('HSF', 'C3-2b-4b-1 P1 an authorized release not yet applied has its own expiry reason', '        elif authorized:\n            reason = self.PROOF_EXPIRED_SETTLED', '        elif False:\n            reason = self.PROOF_EXPIRED_SETTLED'),
    ('HSF', "C3-2b-4b-1 P2 the proof deadline runs until the release is applied (re-anchored: C3-2b-6, Sol's review of 1a256be, finding 2)", '                    elif since is not None and now - since >= self.proof_deadline:', '                    elif since is not None and s.child.proof is None and now - since >= self.proof_deadline:'),
    ('HSF', 'C3-2b-4b-1 P2 a proved exit whose record was not removed says so', '        elif proved:\n            reason = self.PROOF_EXPIRED_UNREMOVED', '        elif False:\n            reason = self.PROOF_EXPIRED_UNREMOVED'),
    # (C3-2b-4c, Q2: "C3-2b-4b-1 P2 a proof taken but not yet applied counts as proved" retired; its clause is kept as
    # stated defence in depth. A proof the loop takes is now applied in the same pass (`prove` returns it, and no
    # synchronous release can hang before its application), so the view's proof is set whenever the handle holds it;
    # the clause covers only an application that raised before setting it, which no pin reaches)
    ('HSF', 'C3-2b-4b-1 P3(a) each session is bounded on its own', '                except Exception:\n                    log.exception("session %s: its proof deadline could not be enforced', '                except ZeroDivisionError:\n                    log.exception("session %s: its proof deadline could not be enforced'),
    ('HSF', 'C3-2b-4b-1 P3(a) a session held for good and not ended is ended', '                    if s.sup_expired is not None or self.held_for_good(s):', '                    if False:'),
    ('HSF', 'C3-2b-4b-1 P3(b) the expiry never waits for the registry', '        if promoted == node_groups.Groups.BUSY:\n            return', '        if False:\n            return'),
    ('HSF', 'C3-2b-4b-1 P3(d) a failing proof read backs off', '        if key in self.failed and self.clock() < self.failed[key][1]:\n            return None', '        if False:\n            return None'),
    # (Ownership C3-2b-4b-1, Part 1: stops by command)
    ('SCV', 'C3-2b-4b-1 S1 the command lock is only tried', '            if not self._wlock.acquire(blocking=False):\n                return PENDING', '            if not self._wlock.acquire():\n                return PENDING'),
    ('SCV', 'C3-2b-4b-1 S1 a full command pipe is pending', '                except BlockingIOError:\n                    return PENDING\n                except OSError:\n                    return CLOSED', '                except BlockingIOError:\n                    raise\n                except OSError:\n                    return CLOSED'),
    ('SCV', 'C3-2b-4b-1 S1 a closed command channel raises nothing', '                except BlockingIOError:\n                    return PENDING\n                except OSError:\n                    return CLOSED', '                except BlockingIOError:\n                    return PENDING\n                except OSError:\n                    raise'),
    ('HSF', 'C3-2b-4b-1 S2 a committed stop fences the checkout (re-anchored: review, finding 2)', '        if self.groups.try_stopping(s.group_token) == node_groups.Groups.BUSY:\n            s.child.cut_writes()        # (nothing committed', '        if False:\n            s.child.cut_writes()        # (nothing committed'),
    ('HSF', 'C3-2b-4b-1 S2 a busy registry commits nothing (re-anchored: review, finding 2)', '            s.sup_stop_wanted = True\n            return False', '            s.sup_stop_wanted = True'),
    ('HSF', 'C3-2b-4b-1 S2 the stop never waits for the registry, on the loop or the watchdog (re-anchored: review, finding 2)', '        if self.groups.try_stopping(s.group_token) == node_groups.Groups.BUSY:\n            s.child.cut_writes()        # (nothing committed', '        if self.groups.stopping(s.group_token) == node_groups.Groups.BUSY:\n            s.child.cut_writes()        # (nothing committed'),
    ('HSF', 'C3-2b-4b-1 S2 a committed stop cuts its stdin off', '        s.stopping_since = now\n        s.child.cut_writes()\n        s.sup_cmd = "TERM"', '        s.stopping_since = now\n        s.sup_cmd = "TERM"'),
    ('HSF', 'C3-2b-4b-1 S2 a cut view writes nothing', '        if self.cut:\n            return 0', '        if False:\n            return 0'),
    ('HSF', 'C3-2b-4b-1 S1 a pending command advances nothing', '        if answer == shimchild.PENDING:\n            return', '        if False:\n            return'),
    ('HSF', "C3-2b-4b-1 S3 a queued KILL ends the node's part", '        s.sup_cmd = None\n        if word == "KILL":\n            s.killed = True', '        s.sup_cmd = None\n        if False:\n            s.killed = True'),
    ('HSF', 'C3-2b-4b-1 S1 a closed channel starts the proof deadline', '            s.sup_over_since = now if s.sup_over_since is None else s.sup_over_since   # (L4 runs from here)', '            pass'),
    ('HSF', "C3-2b-4b-1 S3 KILL is owed once the grace after the stop intent is over", '            if now - s.stopping_since >= self.kill_grace:\n                s.sup_cmd = "KILL"', '            if False:\n                s.sup_cmd = "KILL"'),
    ('HSF', 'C3-2b-4b-1 S4 a supervised KILL never takes the numeric path', '        if self._supervised(s):\n            # (C3-2b-4b-1, S1, S3, S4)', '        if False:\n            # (C3-2b-4b-1, S1, S3, S4)'),
    # (re-anchored again, Supervisor review fixes R6: the broken pipe's kept reason carries its kind)
    ('HSF', "C3-2b-4b-1 S2 a broken pipe commits the stop at once (re-anchored: reviews 1 and 3)", '                self._sup_keep_reason(s, detail, retry=True)    # (R6: a broken pipe\'s kind: retried if refused)\n                self._sup_stop(s, now)\n                return', '                self._sup_keep_reason(s, detail, retry=True)    # (R6: a broken pipe\'s kind: retried if refused)\n                return'),
    ('HSF', "C3-2b-4b-1 S5 a broken pipe's turn fails with its route's reason (re-anchored: reviews 1 and 3)", '            if s.sup_stop_reason is not None and target is not None and target.id == s.sup_stop_for:', '            if False:'),
    ('HSF', 'C3-2b-4b-1 rv3 a kept stop is retried whatever the hub contact', '                self._sup_stop(s, now)      # (review, findings 2 and 3: a stop kept on a busy registry, retried)', '                pass'),
    ('HSF', "C3-2b-4b-1 rv3 a busy self-stop keeps its turn's reason (re-anchored: review 3)", '                                    self._sup_keep_reason(s, detail)', '                                    pass'),
    # (C3-2b-4b-1, review 2)
    ('HSF', 'C3-2b-4b-1 rv7 a cancel settles nothing before its stop is fenced', '            if not self._sup_fence_first(s, now, reason=detail):\n                return self._take_outbox()      # (review 2, finding 1', '            if False:\n                return self._take_outbox()      # (review 2, finding 1'),
    ('HSF', "C3-2b-4b-1 rv7 a session's end is decided only once its stop is fenced", '        if not self._sup_fence_first(s, now, end=detail):\n            return      # (C3-2b-4b-1, review 2, finding 1', '        if False:\n            return      # (C3-2b-4b-1, review 2, finding 1'),
    ('HSF', 'C3-2b-4b-1 rv7 a kept end is made once the kept stop commits', '                    self._end(s, end, now, self._outbox)    # (review 2, finding 1: the kept end, now fenced)', '                    pass'),
    # (C3-2b-4b-1, the PR's review bot)
    ('HSF', 'C3-2b-4b-1 rv11 a kept end is made when the launch is refused', '            if s.sup_end_wanted is not None and not s.ended:\n                # (C3-2b-4b-1, PR review)', '            if False:\n                # (C3-2b-4b-1, PR review)'),
    # (C3-2b-4b-1, review 3)
    ('HSF', 'C3-2b-4b-1 rv9 a pending stop stages no new turn', '        if s.sup_stop_wanted:\n            # (C3-2b-4b-1, review 3, finding 1)', '        if False:\n            # (C3-2b-4b-1, review 3, finding 1)'),
    ('HSF', "C3-2b-4b-1 rv10 the handshake limit's failure answers the start", '            if self._supervised(s):\n                s.sup_start_failed = True   # (review 3, finding 2', '            if False:\n                s.sup_start_failed = True   # (review 3, finding 2'),
    ('HSF', "C3-2b-4b-1 rv8 a deferred handshake failure is answered once", '                        # takes the next message for it\n                        s.sup_start_failed = True', '                        # takes the next message for it\n                        pass'),
    ('HSF', "C3-2b-4b-1 rv1 escalation waits for the shim's end, not the CLI's exit", '            if s.child is None or s.stopping_since is None or s.killed or s.child.shim_status is not None:', '            if s.child is None or s.stopping_since is None or s.killed or s.child.over:'),
    ('HSF', "C3-2b-4b-1 rv4 an ended session's attached launch is still bounded (re-anchored: C3-2b-6, Sol's review of 1a256be, finding 2)", '                            self._expire_proof(s, now, own, stuck=s.sup_over_since is None)\n                        continue', '                            pass\n                        continue'),
    ('HSF', 'C3-2b-4b-1 rv4 an ended session is promoted without a second end', '        if s.ended:\n            s.sup_read = s.sup_settled = True   # (review, finding 4', '        if False:\n            s.sup_read = s.sup_settled = True   # (review, finding 4'),
    ('HSF', 'C3-2b-4b-1 S5 a committed stop is the stop mark', '                if s.stopping_since is None:\n                    self._went_by_itself(s, s.child.leader_code', '                if True:\n                    self._went_by_itself(s, s.child.leader_code'),
    # (Ownership C3-2b-4b-2) the node's shutdown with supervised sessions: by command, watched in the existing window
    ('NSF', "C3-2b-4b-2 H2 the shutdown's TERM of a supervised CLI is a command, in signal", '            self.host.sup_shutdown_stops()\n            self._sup_watch = self.host.sup_shutdown_watch()    # (H2', '            self._sup_watch = self.host.sup_shutdown_watch()    # (H2'),
    ('NSF', "C3-2b-4b-2 H6 the shutdown's TERM never takes the numeric path", '                    continue        # (C3-2b-4b-2: by command, below; never `may_signal` or a number)', '                    pass'),
    # (No row for `_going`'s supervised `return False`: removed, the mutant is equivalent. The view has no number (row
    # "C3-2b-3b A the view has no process identity"), so the fall-through asks `poll()`, memory only, and, once the CLI
    # is over, `group_alive(None)`, which answers False with no system call; `alive` counts the shim off the lock anyway)
    ('NSF', 'C3-2b-4b-2 H1 the grace wait counts a running supervisor', '        return ordinary or any(h.shim_poll() is None for h in handles)', '        return ordinary'),
    ('NSF', 'C3-2b-4b-2 H1 the watch counts an unreleased supervised launch', '                        or self.host.sup_shutdown_unproved())', '                        )'),
    # (C3-2b-4c, Q2: "C3-2b-4b-2 H3 a completed release is carried to the look that applies it" retired with the carry
    # it mutated: a completed release job records its effect on its launch, so nothing collected needs carrying)
    ('NSF', 'C3-2b-4b-2 H4 a late attempt is given up on the loop, which then leaves the sweep to the shutdown', '        if self.stopping.is_set():\n            # (C3-2b-4b-2, H3/H4)', '        if False:\n            # (C3-2b-4b-2, H3/H4)'),
    ('NSF', "C3-2b-4b-2 H3 the loop's proof phase gives way to the shutdown's watch", '            if self.stopping.is_set():\n                break       # (C3-2b-4b-2', '            if False:\n                break       # (C3-2b-4b-2'),
    ('HSF', 'C3-2b-4b-2 H3 the shutdown makes no synchronous release (re-anchored: C3-2b-4c Q2, the loop neither; again: its review F3)', '                        self._submit_release(la, evidence, wait=not watch)      # (C3-2b-4c, Q2: on a worker)', '                        shimlaunch.release(self.groups, self.supervision.journal, self.supervision.owners, la, evidence=evidence)'),
    ('HSF', "C3-2b-4b-2 H5 the shutdown's stop is tracked by the shim, not the CLI", '        if s.child is None or not self._supervised(s) or s.child.shim_status is not None:\n            return\n        if s.stopping_since is None and not s.sup_stop_wanted:', '        if s.child is None or not self._supervised(s) or s.child.over:\n            return\n        if s.stopping_since is None and not s.sup_stop_wanted:'),
    ('HSF', "C3-2b-4b-2 a turn the shutdown's stop interrupts keeps the shutdown's reason", '                self._sup_keep_reason(s, self.SHUT_DOWN)', '                pass'),
    ('HSF', "C3-2b-4b-2 H6 the shutdown's KILL is owed by command", '        if kill and s.stopping_since is not None and not s.killed:\n            s.sup_cmd = "KILL"', '        if False:\n            s.sup_cmd = "KILL"'),
    ('HSF', 'C3-2b-4b-2 a direct shutdown stops a supervised CLI by command', '                    self._sup_shutdown_stop(s, now, kill=True)\n                    self._fail(s, self.SHUT_DOWN, out)', '                    self._fail(s, self.SHUT_DOWN, out)'),
    ('HSF', "C3-2b-4b-2 a direct shutdown fails a supervised turn as an ordinary one's", '                    self._sup_shutdown_stop(s, now, kill=True)\n                    self._fail(s, self.SHUT_DOWN, out)', '                    self._sup_shutdown_stop(s, now, kill=True)'),
    ('HSF', 'C3-2b-4b-2 H3 a completed release is recorded as proved (re-anchored: review finding 1; again: C3-2b-4c Q2, on the launch)', '                    and not (s.launch.removed or s.launch.lifecycle == shimlaunch.Launch.RELEASED)', '                    and not (s.launch.lifecycle == shimlaunch.Launch.RELEASED)'),
    # (Review finding 1: the watch's locked step is cached evidence and non-blocking transitions only)
    ('HSF', "C3-2b-4b-2 r1 F1 the watch's fence never waits: BUSY applies nothing", '        if fence == node_groups.Groups.BUSY:\n            return\n        self.apply_observation(s, obs, None, now, fenced=True)', '        self.apply_observation(s, obs, None, now, fenced=True)'),
    ('HSF', "C3-2b-4b-2 r1 F1 the watch's settlement makes no final read and no save", '            self._settle(s, now, io=False)', '            self._settle(s, now, io=True)'),
    # (Ownership C3-2b-4c) the supervisor-only items before the switch; Q1: a CLI that exits by itself
    ('HSF', 'C3-2b-4c Q1 a CLI that exits by itself while its supervisor runs is stopped by command', '        self._sup_cleanup(s, now)\n        return False\n\n    def _sup_cleanup', '        return False\n\n    def _sup_cleanup'),
    # (Retired by PS1: "C3-2b-4c Q1 the natural exit is settled before the cleanup stop". Its call order is now implied
    # by `_sup_cleanup`'s `sup_settled` guard, row "PS1 third review the Q1 cleanup stop waits for the settlement";
    # the order is kept as stated defence. DESIGN_NOTES, PS1, "The missed Q1 row".)
    # (C3-2b-4c, Q2) the release off the loop: a worker's half and the receiver's, one job per launch
    ('SLF', 'C3-2b-4c Q2 the worker leaves the proved entry fenced until the receiver lifts it', '        if not groups.prove_gone(launch.token, proof, fence=(launch.key, launch.cwd)):', '        if not groups.release(launch.token, proof, lambda: None, fence=(launch.key, launch.cwd)):'),
    ('NSF', 'C3-2b-4c Q2 each pass applies the completed release jobs', '            applied = host.apply_removed()', '            applied = []'),
    ('SLF', 'C3-2b-4c Q2 the application never waits for the launch lock', '        if not launch.state_lock.acquire(blocking=False):\n            return BUSY', '        if not launch.state_lock.acquire():\n            return BUSY'),
    ('SLF', 'C3-2b-4c Q2 the application never waits for the registry (re-anchored: its review F1)', '            if groups.try_lift(launch.token, during) == node_groups.Groups.BUSY:\n                return BUSY', '            groups._gone(launch.token)\n            if during is not None:\n                during()'),
    # (Sol's review of C3-2b-4c, F1: the detach and the fence's removal are one registry transition)
    ('GF', 'C3-2b-4c F1 the receiver detaches inside the registry transition that lifts the fence', '                if during is not None:\n                    during()\n                return self.RESERVED', '                return self.RESERVED'),
    # (Sol's review of C3-2b-4c, F2: a parked launch's cleanup found from its state, not from a dropped list)
    ('HSF', 'C3-2b-4c F2 a parked release collected by a step that missed the lock still has its handle closed', '        self._close_parked()        # (a parked launch\'s job over: its handle, as the loop\'s; review F2, not from `done`)', '        if done:\n            self._close_parked()'),
    ('HSF', "C3-2b-4c F2 the watch's parked release is recorded for its handle's close", '                    self._swept[la.launch_id] = la      # (review F2: its handle closed by whoever settles it)', '                    pass'),
    ('HSF', 'C3-2b-4c F2 a parked launch whose job is still running is not settled', '            if launch_id in self.releasers.outstanding or self._swept.pop(launch_id, None) is None:', '            if self._swept.pop(launch_id, None) is None:'),
    # (Sol's review of C3-2b-4c, F3: the cap's check and the reservation are one operation; the watch only tries it)
    ('HSF', "C3-2b-4c F3 the release cap's check and the slot's reservation are one operation", '        if not self._slots.acquire(blocking=wait):\n            return\n        try:\n            if len(self.outstanding) >= RELEASE_JOBS_MAX:\n                return\n', '        if len(self.outstanding) >= RELEASE_JOBS_MAX:\n            return\n        if not self._slots.acquire(blocking=wait):\n            return\n        try:\n'),
    ('HSF', "C3-2b-4c F3 the watch's release of an attached launch only tries the slots' lock", '                        self._submit_release(la, evidence, wait=not watch)', '                        self._submit_release(la, evidence, wait=True)'),
    ('HSF', "C3-2b-4c F3 the watch's release of a parked launch only tries the slots' lock", '                        self.groups, sup.journal, sup.owners, la, evidence=ev), wait=False)', '                        self.groups, sup.journal, sup.owners, la, evidence=ev))'),
    ('HSF', 'C3-2b-4c Q2 one release job per launch, whoever asks (re-anchored: its review F3)', '            if self.outstanding.setdefault(launch_id, mine) is not mine:\n                return      # (one job per launch', '            if False:\n                return      # (one job per launch'),
    ('HSF', 'C3-2b-4c Q2 release jobs are bounded (re-anchored: its review F3)', '            if len(self.outstanding) >= RELEASE_JOBS_MAX:\n                return', '            if False:\n                return'),
    ('HSF', "C3-2b-4c Q2 the sweep hands its releases to the workers", '                self.releasers.submit(la.launch_id, lambda la=la, ev=evidence: shimlaunch.release_if_abandoned(\n                    self.groups, sup.journal, sup.owners, la, evidence=ev))', '                shimlaunch.release_if_abandoned(self.groups, sup.journal, sup.owners, la, evidence=evidence)'),
    ('HSF', 'C3-2b-4c Q2 an expiry after the removal promotes nothing (re-anchored: its review F4)', '        if removed:\n            promoted = node_groups.Groups.MISSING', '        if False:\n            promoted = node_groups.Groups.MISSING'),
    # (Sol's review of C3-2b-4c, F4: a durable removal awaiting its application is not reported as already released)
    ('HSF', 'C3-2b-4c F4 an expiry after the removal reports the release as awaiting its application', '        if removed:\n            reason = self.PROOF_EXPIRED_APPLYING', '        if False:\n            reason = self.PROOF_EXPIRED_APPLYING'),
    # (PS1) the shared read path keeps a batch's unprocessed frames (all sessions)
    ('HRP', 'PS1 a raise after an event commit point is recoverable, not main\'s host error (re-anchored: review F1)', '            except _AfterCommit as e:\n                self._recover(s, e, ev.kind, events[j + 1:], lines[nxt:], keep)\n                return False', '            except _AfterCommit as e:\n                raise e.cause'),
    ('HRP', "PS1 a stopping process's ready save after resume is set is recoverable (re-anchored: review F1)", '                except _AfterCommit as e:\n                    self._recover(s, e, "ready", (), lines[nxt:], keep)\n                    return False', '                except _AfterCommit as e:\n                    raise e.cause'),
    # (Sol's review of PS1, F1: the unread tail is materialized only on a raise)
    ('HRP', 'PS1 review F1 no tail of the batch is copied per frame when nothing raises', '            if not self._after_feed(s, events, lines, i + 1, now, out, keep):', '            if not self._after_feed(s, events, lines[i + 1:], 0, now, out, keep):'),
    ('HRP', "PS1 ready's save after its commit point is recoverable", '            self._committed(self._save_state)       # (PS1: its commit point passed; a failed save is recoverable)', '            self._save_state()'),
    ('HRP', "PS1 the turn end's steps after its publication are recoverable", '            self._committed(lambda: self._forget_restart(s), self._save_state)', '            self._forget_restart(s)\n            self._save_state()'),
    ('HRP', 'PS1 the rest of a read is retained after a recoverable fault', '        if events or rest:\n            s.unread, s.unread_of = (list(events), list(rest)), s.child', '        if False:\n            s.unread, s.unread_of = (list(events), list(rest)), s.child'),
    ('HRP', 'PS1 the next read handles the retained tail first', '    def _read(self, s: Session, now: float, out: list[HostEvent]) -> int:\n        if s.unread is not None:', '    def _read(self, s: Session, now: float, out: list[HostEvent]) -> int:\n        if False:'),
    ('HRP', 'PS1 no newer batch is read while a tail is retained', '            if s.unread is not None or s.child is None:\n                return got', '            if s.child is None:\n                return got'),
    ('HRP', 'PS1 a retained tail is bound to the child it came from', '        if of is not s.child:', '        if False:'),
    ('HRP', 'PS1 recoverable faults are bounded', '        if s.frame_faults > FRAME_FAULTS_MAX:', '        if False:'),
    ('HRP', 'PS1 the bound counts per process incarnation', '        if s.frame_faults_of is not s.child:\n            s.frame_faults_of, s.frame_faults = s.child, 0', '        if s.frame_faults_of is None:\n            s.frame_faults_of, s.frame_faults = s.child, 0'),
    ('HRP', "PS1 the recovery completes the idempotent steps", '            for step in e.redo:\n                step()', '            for step in ():\n                step()'),
    ('HRP', 'PS1 a terminal raise keeps the rest of the read in the transcript', '                self._tee(s, line if keep is None else keep(line))\n                kept += 1', '                kept += 1'),
    ('HRP', 'PS1 a turn end not yet published goes back in flight (re-anchored: review F3)', '                if before is not None and s.in_flight is None and not self._end_published(s, before, out, mark):\n                    s.in_flight = before', '                if False:\n                    s.in_flight = before'),
    # (Sol's review of PS1, F2: a final read finishes the retained work before anything is settled)
    ('HRP', 'PS1 review F2 a final read finishes its child\'s retained tail (re-anchored: second review F2)', '        while s.unread is not None and s.child is not None and s.unread_of is s.child:\n            self._take_unread(s, now, out)', '        while False:\n            self._take_unread(s, now, out)'),
    # (Sol's second review of PS1: the recovery before a settlement handles only what was already read, and runs
    # again after the final reads' drain)
    ('HRP', 'PS1 second review F2 the final recovery reads no new pipe batch', '        while s.unread is not None and s.child is not None and s.unread_of is s.child:\n            self._take_unread(s, now, out)', '        while s.unread is not None and s.child is not None and s.unread_of is s.child:\n            self._read(s, now, out)'),
    # (Sol's third review of PS1: a tail a final read (or its drain) left waits for a LATER host pass; nothing is
    # settled or released for that child meanwhile, and it stays attached and fenced)
    ('HRP', "PS1 third review the last reads mark what their read or drain left for a later pass", '            self._defer_tail(s)     # (PS1, third review: a tail left here waits a pass; the release\'s proof sees it)', '            pass'),
    ('HRP', 'PS1 third review a child with a retained tail is not released (re-anchored: PS1b A4)', '            return absent["proved"] and not self._tail_of(s, child)', '            return absent["proved"]'),
    # (PS1b, A4: a release kept back only by a retained tail never arms the "could not be proved gone" line)
    ('HRP', 'PS1b A4 a release deferred only by a retained tail arms no unproved line', '            if (not released and not (absent["proved"] and self._tail_of(s, child))', '            if (not released'),
    ('HRP', 'PS1 third review a read handles a deferred tail only in a later pass', '            if not self._unread_due(s):\n                return 0', '            if False:\n                return 0'),
    ('HRP', 'PS1 third review a drain handles a deferred tail only in a later pass', '                    if not self._unread_due(s):\n                        break', '                    if False:\n                        break'),
    # (The owner's rule for host-side log lines, checked in PS1: a host error's line carries its type, never its text)
    ('HRP', "PS1 a host error's log line carries the exception type, never its message", '                        log.exception("session %s failed", s.session_id)\n                        self._served_error(s, e, now, out, refused)     # (rule 2: no drain; rule 5: a held end at once)', '                        log.exception(f"session {s.session_id} failed: {e}")\n                        self._served_error(s, e, now, out, refused)     # (rule 2: no drain; rule 5: a held end at once)'),
    # (PS1b, A1: a state save that failed after a commit point is owed, retried guarded and backed off, paid by any save)
    ('HRP', 'PS1b A1 a recoverable fault owes a save', '        self._owe_save(e.cause)     # (PS1b, A1: the state save did not complete; it is retried)', '        pass'),
    ('HRP', "PS1b A1 tick retries an owed save", '            self._retry_owed_save()     # (PS1b, A1: guarded; nothing when no save is owed)', '            pass'),
    ('HRP', 'PS1b A1 a successful replacement of the state file pays the debt', '        if self._save_owed:\n            # (PS1b, A1) the state file was replaced', '        if False:\n            # (PS1b, A1) the state file was replaced'),
    ('HRP', 'PS1b A1 a failed retry never raises out of the pass', '        try:\n            self._save_state()\n        except Exception:\n            self._save_wait = min(self._save_wait * 2, SAVE_RETRY_MAX)', '        self._save_state()\n        if False:\n            self._save_wait = min(self._save_wait * 2, SAVE_RETRY_MAX)'),
    ('HRP', 'PS1b A1 the retry backs off', '            self._save_wait = min(self._save_wait * 2, SAVE_RETRY_MAX)', '            self._save_wait = SAVE_RETRY_FIRST'),
    ('HRP', 'PS1b A1 the retry waits for its time', '        if not self._save_owed or self.clock() < self._save_retry_at:', '        if not self._save_owed:'),
    ('HRP', 'PS1b review the state file is replaced only after its whole payload is written', '            while payload:\n                n = os.write(fd, payload)\n                if n <= 0:\n                    raise OSError(errno.ENOSPC, "the state file took no bytes")\n                payload = payload[n:]', '            os.write(fd, payload)'),
    ('HRP', 'PS1b A1 the failure is said once', '        if not self._save_owed:\n            self._save_owed, self._save_wait = True, SAVE_RETRY_FIRST', '        if True:\n            self._save_owed, self._save_wait = True, SAVE_RETRY_FIRST'),
    # (Sol's fourth review of PS1: no timeout, interrupt-grace or stop decision before a retained tail is handled)
    ('HRP', 'PS1 fourth review no timeout or stop decision is made before a retained tail', '            if s.child is not None and s.stopping_since is None and self._tail_of(s, s.child):\n                # (PS1, fourth review)', '            if False:\n                # (PS1, fourth review)'),
    ('HRP', 'PS1 third review a leader that left members waits a pass for its retained tail', '                if self._defer_tail(s):\n                    # (PS1, third review) its read or drain left a retained tail: this exit is not settled and its', '                if False:\n                    # (PS1, third review) its read or drain left a retained tail: this exit is not settled and its'),
    ('HSF', "PS1 third review the supervised settlement waits a pass for its final reads' retained tail", '                if self._defer_tail(s):\n                    # (PS1, third review) its final reads left a retained tail: the settlement waits', '                if False:\n                    # (PS1, third review) its final reads left a retained tail: the settlement waits'),
    ('HSF', 'PS1 third review the Q1 cleanup stop waits for the settlement', '                or not s.sup_settled or s.child.shim_status is not None):', '                or s.child.shim_status is not None):'),
    # (Sol's review of PS1, F3: publication decided by identity, never by `in_flight` alone)
    ('HRP', 'PS1 review F3 a published turn end is never put back in flight', '                if before is not None and s.in_flight is None and not self._end_published(s, before, out, mark):', '                if before is not None and s.in_flight is None:'),
    ('HRP', 'PS1 the drain handles a retained tail first', '                if s.unread is not None:\n                    # (PS1) a read\'s retained tail first', '                if False:\n                    # (PS1) a read\'s retained tail first'),
    ('NF', "C3-2b-4b-2 pr the supervised watch advances while an ordinary run is unproved", '            if waiting and supervised is not None:\n                supervised(max(min(left, POST_KILL_STEP), 0.0))', '            if False:\n                supervised(max(min(left, POST_KILL_STEP), 0.0))'),
    ('NF', "C3-2b-4b-2 pr a node with supervision hands its window the supervised step", '                        supervised = others', '                        pass'),
    ('NF', 'C3-2b-4b-2 r1 F3 every grace step asks the owed supervised stops again (re-anchored: PR review)', '                quietly(lambda: sessions.retry_stops())', '                pass'),
    ('NSF', 'C3-2b-4b-2 r1 F3 the retry asks every owed stop', '            try:\n                self.host.sup_shutdown_stops()\n            finally:', '            try:\n                pass\n            finally:'),
    ('HSF', "C3-2b-4b-2 r1 F2 the proof readers' requests are serialized (re-anchored: review 2)", '            result, reader = self._take(key, snapshot)\n        finally:\n            self._book.release()', '            self._book.release()\n            result, reader = self._take(key, snapshot)\n            self._book.acquire()\n        finally:\n            self._book.release()'),
    # (Review 2, finding 2: no blocking handoff under the readers' lock)
    ('HSF', "C3-2b-4b-2 r2 F2 a reader is started outside the readers' lock", '        try:\n            result, reader = self._take(key, snapshot)\n        finally:', '        try:\n            result, reader = self._take(key, snapshot)\n            if reader is not None:\n                reader.start()\n                reader = None\n        finally:'),
    # (Review 3: the watch starts no thread, and its snapshot takes no reader bookkeeping)
    ('HSF', "C3-2b-4b-2 r3 F1 the watch's fresh read is a job for a worker started before the shutdown", '        if reader is not None and not wait:', '        if reader is not None and False:'),
    ('HSF', "C3-2b-4b-2 r3 F1 the watch's release is a job for a worker started before the shutdown", '        if not self.pool.submit(lambda: self._run_release(launch_id, release)):\n            self.outstanding.pop(launch_id, None)', '        threading.Thread(target=self._run_release, args=(launch_id, release), daemon=True, name="r").start()'),
    ('HSF', "C3-2b-4b-2 r3 F1 the loop starts the watch's workers at its launch", '        try:\n            self.readers.workers.start()\n            self.releasers.pool.start()\n        except Exception:', '        try:\n            pass\n        except Exception:'),
    # (Review 4: a refused watch read never waits for the readers' lock; the watch's pools close for good)
    ('HSF', "C3-2b-4b-2 r4 F1 a refused watch read is given back by the next collection", '                self._done.put((key, self.UNSTARTED))', '                with self._book:\n                    if key[2] in self.outstanding and self.outstanding[key[2]] == key:\n                        del self.outstanding[key[2]]\n                        self.started -= 1'),
    ('HSF', 'C3-2b-4b-2 r4 F2 a closed pool starts no worker', '        while not self._closed and len(self._workers) < self.size:', '        while len(self._workers) < self.size:'),
    ('HSF', 'C3-2b-4b-2 r4 F2 a worker started during the closure exits', '            if self._closed:\n                self._jobs.put(None)        # (closed during its start: it exits)', '            if False:\n                self._jobs.put(None)        # (closed during its start: it exits)'),
    ('HSF', 'C3-2b-4b-2 r4 F2 a closed pool takes no job', '        if self._closed or not self._workers:\n            return False', '        if not self._workers:\n            return False'),
    ('HSF', "C3-2b-4b-2 r3 F2 the shutdown's snapshot takes no reader bookkeeping", '        return self._targets(), list(self.supervision.owners.parked())', '        return self.proof_targets(), list(self.supervision.owners.parked())'),
    ('HSF', "C3-2b-4b-2 r2 F2 the watch only tries the readers' lock", '        elif not self._book.acquire(blocking=False):\n            return None', '        else:\n            self._book.acquire()'),
    ('HSF', 'C3-2b-4b-2 r1 F1 stop_all applies a completed release after the join (re-anchored: review 2; again: C3-2b-4c review F1, the lift)', '                        if shimlaunch.lift(self.groups, self.supervision.owners, la,\n                                           during=lambda s=s: io.append(self._detach(s))) in (', '                        if False and shimlaunch.lift(self.groups, self.supervision.owners, la,\n                                           during=lambda s=s: io.append(self._detach(s))) in ('),
    ('HSF', "C3-2b-4c F1 stop_all closes a released view's pipes after the lift", '                            self._released_io(s, *io[0], save=False)', '                            pass'),
    ('HSF', "C3-2b-4b-2 r2 F1 stop_all's application of a release makes no read (re-anchored: C3-2b-4c review F1)", '                            self._released_io(s, *io[0], save=False)', '                            self._read(s, now, out)\n                            self._released_io(s, *io[0], save=False)'),
    ('HSF', 'C3-2b-4b-2 H2 the watch looks at parked launches, not only attached ones', '        return self._targets(), list(self.supervision.owners.parked())', '        return self._targets(), []'),
    ('HSF', 'C3-2b-4b-2 H3 the watch releases a parked launch on its proof, by a worker', '                if not waiting and (isinstance(evidence, shimchild.ProofRead)\n', '                if False and (isinstance(evidence, shimchild.ProofRead)\n'),
    ('HSF', 'C3-2b-4b-2 H2 a parked launch is unproved until released', '                or any(la.lifecycle != shimlaunch.Launch.RELEASED for la in self.supervision.owners.parked()))', ')'),
    ('HSF', 'C3-2b-4a r2 R4 a reader that could not start gives its slot back (re-anchored: C3-2b-4b-2 review 2)', '                    if self.outstanding.get(key[2]) == key:\n                        del self.outstanding[key[2]]', '                    if False:\n                        del self.outstanding[key[2]]'),
    ('HSF', 'C3-2b-4a r2 R5 the expiry reports the checkout it actually left (re-anchored: C3-2b-4b-1, P1)', '        if promoted == node_groups.Groups.MISSING:\n            reason = self.PROOF_EXPIRED_RELEASED', '        if False:\n            reason = self.PROOF_EXPIRED_RELEASED'),
    ('GF', 'C3-2b-4a r1 R1(a) hold promotes only an existing entry (re-anchored: C3-2b-4b-1, P3(b))', '                if found:\n                    self.held.add(token)\n                return self.RESERVED if found else self.MISSING', '                self.held.add(token)\n                return self.RESERVED if found else self.MISSING'),
    ('HSF', 'C3-2b-4a r1 R1(b) a release authorized before the expiry stays authorized (re-anchored: C3-2b-4b-1, P1)', '        if not authorized:\n            s.sup_seen = "lost"', '        if True:\n            s.sup_seen = "lost"'),
    ('HSF', 'C3-2b-4a r1 R2 the marker is read by a reader, never on the loop (re-anchored: C3-2b-4b-2 review 2)', '                        evidence = self._proof_read(sid, gen, la, wait=not watch)','                        evidence = shimchild.read_proof(la.handle.proof_snapshot())'),
    ('HSF', 'C3-2b-4a r1 R2 one outstanding read per launch', '        if key[2] not in self.outstanding and len(self.outstanding) < self.cap:', '        if len(self.outstanding) < self.cap:'),
    ('HSF', 'C3-2b-4a r1 R2 the readers are capped', '        if key[2] not in self.outstanding and len(self.outstanding) < self.cap:', '        if key[2] not in self.outstanding:'),
    ('SLF', 'C3-2b-4a r1 R2 the release reads no marker when given evidence', '            if evidence is not None:\n                # (C3-2b-4a, R2)', '            if False:\n                # (C3-2b-4a, R2)'),
    ('SLF', "C3-2b-4a r1 R2 the release takes a reader's result only through take_proof", '                          else isinstance(evidence, ProofRead) and handle.take_proof(evidence))', '                          else evidence != NO_EVIDENCE)'),
    ('SCV', "C3-2b-4a r1 R2 a result made with another secret is refused", '                and hmac.compare_digest(snap.key, self._key) and snap.boot == self.boot', '                and snap.boot == self.boot'),
    ('SCV', "C3-2b-4a r1 R2 a result for another observed status is refused", '                and type(self._status) is int and snap.status == self._status', '                and type(self._status) is int'),
    ('NSF', 'C3-2b-4a r1 R3 each released handle is closed in its own target (re-anchored: C3-2b-4c Q2, before any target)', '        for la in applied:\n            try:\n                la.handle.close()', '        for la in []:\n            try:\n                la.handle.close()'),
    ('SLF', "C3-2b-4c Q2 the worker takes a reader's result only through take_proof", '                      else (isinstance(evidence, ProofRead) and handle.take_proof(evidence)))', '                      else (evidence != NO_EVIDENCE))'),
    ('HSF', "C3-2b-4a r1 a handshake's starting message fails once at the expiry (re-anchored: C3-2b-6, Sol's review of 1a256be, finding 2)", '                self._fail_start(s, failed, out)', '                pass'),
    ('HSF', "C3-2b-3b R6 a shim's observed end stops every write while its proof is pending", '        return self.leader_code is not None or self.proof is not None or self.shim_status is not None', '        return self.leader_code is not None or self.proof is not None'),
    ('NSF', 'C3-2b-3b R2 terminal observations are fenced before any blocking proof work', '                    host.apply_proofs(quick)\n                    self._emit([])', '                    pass'),
    ('HSF', 'C3-2b-3b R2 the first observation makes no marker read', '                results.append((sid, gen, la, observe_quickly(la), None))', '                results.append((sid, gen, la, (la.handle.empty(), observe_quickly(la))[1], None))'),
    ('HSF', 'C3-2b-3b R3 a loss after an exit makes the checkout HELD', '            if s.sup_seen != "lost":\n', '            if s.sup_seen is None:\n'),
    ('HSF', 'C3-2b-3b R3 no release once the proof no longer supports it (re-anchored: C3-2b-4a review round 1, R2)', '                    if authorized and evidence is not None and obs.proof in ("empty", "refused"):', '                    if authorized and evidence is not None:'),
    ('HSF', 'C3-2b-3b R3 the settlement guard: the bookkeeping is made once', '        if not s.sup_settled:\n            self._settle(s, now)', '        if True:\n            self._settle(s, now)'),
    ('HSF', 'C3-2b-3b R3 LOST is asked before the exit', '        if v.proof in ("lost", "unknown"):\n            return "lost"\n        if v.proof == "refused":', '        if v.leader_code is not None:\n            return "exit"\n        if v.proof in ("lost", "unknown"):\n            return "lost"\n        if v.proof == "refused":'),
    # (Ownership C3-2b-3b, review round 1, decision 1: no terminal observation is followed by a blocking call before
    # it is applied and fenced)
    ('NSF', "C3-2b-3b R2 decision 1 each target's result is applied before the next target is proven (re-anchored: C3-2b-4b-2)", "        for target in targets:\n            if self.stopping.is_set():\n                break       # (C3-2b-4b-2: the shutdown's watch takes over the proof phase)\n            results, released = [], []\n            try:\n                results = host.prove([target])\n", '        results = host.prove(targets)\n        for target in targets[:1]:\n            released = []\n            try:\n'),
    # (C3-2b-4a review round 1, R2: "C3-2b-3b R2 decision 1 a running shim's marker is never read" retired, an
    # equivalent mutant now: without prove's gate, a running shim still has no snapshot (`proof_snapshot` needs an
    # observed int status), so no reader is ever asked for it; re-applied by hand, it survives for that reason)
    ('HSF', 'C3-2b-3b R2 decision 1 a fact the second sub-phase first sees is applied before any proof read', '                if obs.shim_status is not None and not self._new(obs, known):', '                if obs.shim_status is not None:'),
    ('HSF', "C3-2b-3b R2 decision 1 a shim's end is fenced before its proof is read", '                self.groups.stopping(s.group_token)\n            return False', '                pass\n            return False'),
    # (C3-2b-4b-1: "C3-2b-3b D a stop is refused only while the supervised CLI runs" retired with its clause: the stops
    # are built, and `_unfinished` is called only by routes no supervised session reaches (steering's stops; a steering
    # or shutdown `_stop`), so "only while it runs" was dead; removed, those routes refuse any supervised session)
    ('HSF', 'C3-2b-3b C the launch stays attached until its release is applied', '        return s.child is not None and self._supervised(s) and s.child.over', '        return False'),
    ('SLV', 'C3-2b-3 B.3 a launch given up is fenced', '            groups.stopping(launch.token)\n        finally:\n            launch.lifecycle = Launch.ABANDONED', '            pass\n        finally:\n            launch.lifecycle = Launch.ABANDONED'),
    ('SLV', "C3-2b-3 B.3 a launch given up has its writer closed", '            launch.handle.close_commands()\n    except Exception:\n        pass        # (the pipe is gone already', '            pass\n    except Exception:\n        pass        # (the pipe is gone already'),
    ('SLV', 'C3-2b-3 B.3 an accepted launch is never given up', '        if launch.lifecycle != Launch.HANDED_OFF or groups.state(launch.token) == node_groups.Groups.LIVE:', '        if launch.lifecycle != Launch.HANDED_OFF:'),
    # (The next two re-anchored: Sol's review of 1d25b8e clears the session's cached resolved checkout with its key)
    ('HSV', 'C3-2b-3 B.4 stored first, then accepted (re-anchored: C3-2b-3b, review round 1)', '        s.launch, s.child, s.group_token, s.group_key, s.group_dir = la, view, la.token, la.key, None\n        s.sup_seen, s.sup_read, s.sup_settled = None, False, False\n        try:\n            ok = la.accept(self.groups)\n', '        s.sup_seen, s.sup_read, s.sup_settled = None, False, False\n        try:\n            ok = la.accept(self.groups)\n            s.launch, s.child, s.group_token, s.group_key, s.group_dir = la, view, la.token, la.key, None\n'),
    ('HSV', 'C3-2b-3 B.4 a refused accept is stopping, never kept', '        if not ok:\n            s.launch = s.child = s.group_token = s.group_key = s.group_dir = None', '        if False:\n            s.launch = s.child = s.group_token = s.group_key = s.group_dir = None'),
    ('HSV', 'C3-2b-3 B.4 an accept that raised asks is_live', '            ok = la.is_live(self.groups)', '            ok = True'),
    ('HSV', "C3-2b-3 B.4 the start time is the shim's, from its record (re-anchored: C3-2b-3b)", 'self._started(s, view, getattr(la.record, "shim_start", None), now, bind)', 'self._started(s, view, None, now, bind)'),
    # (C3-2b-4b-2: "C3-2b-3 fail closed: the shutdown TERM never reaches a supervised process" and "... the shutdown KILL
    # serves the siblings first" retired with the refusals they mutated: the shutdown's TERM and KILL of a supervised
    # CLI are commands now; their skip of the numeric path is kept, and pinned by the C3-2b-4b-2 rows)
    ('HSV', "C3-2b-3 fail closed: the host's shutdown leaves a supervised process out", '        live = [s for s in self.sessions.values() if s.child is not None and not self._supervised(s)]', '        live = [s for s in self.sessions.values() if s.child is not None]'),
    # (Ownership C3-2b-3, review round 1)
    ('NSV', 'C3-2b-3 R1 the shutdown publishes its decision under the runner lock before it enumerates', 'lock, is the early steer cutoff, unchanged.)\n            self.host.withdraw_starts("shutdown")', 'lock, is the early steer cutoff, unchanged.)\n            pass'),
    ('HSF', 'C3-2b-3 R2 the pass serves every other session before the refusal (re-anchored: C3-2b-3b; run with its pin: C3-2b-3b r1 addendum)', '                try:\n                    self._pass(s, now, out)\n                except SupervisedRouteUnfinished as e:\n                    refused.append(str(e))\n', '                try:\n                    self._pass(s, now, out)\n                except SupervisedRouteUnfinished as e:\n                    raise\n'),
    ('NSV', "C3-2b-3 R2 the runner's pass completes before the refusal", '        except SupervisedRouteUnfinished as e:\n            self._refused.append(e)\n            return self.host.take_outbox()', '        except ZeroDivisionError as e:\n            self._refused.append(e)\n            return self.host.take_outbox()'),
    ('HSV', 'C3-2b-3 R3 cleanup eligibility is published before the attempt is dropped (re-anchored: R5)', '                    shimlaunch.abandon(self.groups, la)\n                    give_up.append(la)', '                    give_up.append(la)'),
    ('HSV', 'C3-2b-3 R5 abandonment is published for each attempt even when its handling raises', '            finally:\n                # (Review rounds 1 and 2, R3 and R5)', '            except BaseException:\n                raise\n            if True:\n                # (Review rounds 1 and 2, R3 and R5)'),
    ('HSV', 'C3-2b-3 R3 the sweep completes a give-up whose close never ran', '            if la.lifecycle == shimlaunch.Launch.ABANDONED:\n                shimlaunch.let_go(la)', '            if False:\n                shimlaunch.let_go(la)'),
    ('HSV', 'C3-2b-3 no shim pid in the legacy state file', '        data = {s.session_id: {"pid": None if s.supervised else getattr(s.child, "pid", None),', '        data = {s.session_id: {"pid": getattr(s.child, "pid", None),'),
    ('SL', 'C3-2b-2 P0.2 a commit that raised with its file left counts as committed (re-anchored: C3-2b-3 R4, pinned)', '    out.committed = True\n    groups.restore_held(out.token, [out.key], out.cwd)', '    pass\n    groups.restore_held(out.token, [out.key], out.cwd)'),
    ('SJ', 'C3-2b-2 P0.2 a missing journal directory is already gone', '        except FileNotFoundError:\n            # (C3-2b-2, Part 0.2) No journal directory', '        except NotADirectoryError:\n            # (C3-2b-2, Part 0.2) No journal directory'),
    ('SL', 'C3-2b-2 P0.3 a running shim is KEPT with the registry untouched', '        if handle is not None and handle.shim_poll() is None:\n            # (C3-2b-2, Part 0.3)', '        if False:\n            # (C3-2b-2, Part 0.3)'),
    ('SL', 'C3-2b-2 P0.4 a command before GO never raises', '    except Exception:\n        return CLOSED                       # (C3-2b-2, Part 0.4', '    except ZeroDivisionError:\n        return CLOSED                       # (C3-2b-2, Part 0.4'),
    ('SJ', "C3-2b-2 P0.5 Finder's .DS_Store is ignored", '            if name == FINDER_FILE:', '            if False:'),
    ('SJ', 'C3-2b-2 P0.5 only that exact name is ignored', '            if name == FINDER_FILE:', '            if name.startswith(".") or "DS_Store" in name:'),
    # (The supervisor's trust boundary, stated; cheap checks) B1, B2, the one call, and B5's pins and origin check
    # (Review round 1, R1: B1 asks every resolved runtime component; the three first B1 rows' anchors are gone, these
    # nine replace them)
    ('TR', 'TRUST B1 R1 a checkout holding any runtime component is refused', '        if within(path, c, stat=stat):\n            return holds, what', '        if False:\n            return holds, what'),
    ('TR', 'TRUST B1 R1 a checkout inside a runtime directory is refused', '        if inside is not None and within(c, path, stat=stat):', '        if False:'),
    ('TR', 'TRUST B1 R1 the package root is a component', '    out = [(PACKAGE_ROOT, resolved(package_root), HOLDS_PACKAGE_ROOT, INSIDE_PACKAGE_ROOT),\n           (PACKAGE_DIR,', '    out = [(PACKAGE_DIR,'),
    ('TR', 'TRUST B1 R1 the resolved package directory is a component', '),\n           (PACKAGE_DIR, resolved(pkg), HOLDS_PACKAGE_DIR, INSIDE_PACKAGE_DIR)]', ')]'),
    ('TR', 'TRUST B1 R1 the resolved shim source is a component', 'SHIM_PACKAGE_FILES = ("__init__.py", "groupshim.py", "node_groups.py", "hostlog.py")', 'SHIM_PACKAGE_FILES = ("__init__.py", "node_groups.py", "hostlog.py")'),
    ('TR', "TRUST B1 R1 the package's __init__.py, an origin the bootstrap accepts, is a component", 'SHIM_PACKAGE_FILES = ("__init__.py", "groupshim.py", "node_groups.py", "hostlog.py")', 'SHIM_PACKAGE_FILES = ("groupshim.py", "node_groups.py", "hostlog.py")'),
    ('TR', "TRUST B1 R1 the shim's other package imports are components", 'SHIM_PACKAGE_FILES = ("__init__.py", "groupshim.py", "node_groups.py", "hostlog.py")', 'SHIM_PACKAGE_FILES = ("__init__.py", "groupshim.py")'),
    ('TR', 'TRUST B1 R1 the interpreter by name is a component', '    out += [(INTERPRETER, named(interpreter), HOLDS_INTERPRETER, None),\n            (INTERPRETER_TARGET', '    out += [(INTERPRETER_TARGET'),
    ('TR', "TRUST B1 R1 the interpreter's resolved target is a component", '),\n            (INTERPRETER_TARGET, resolved(interpreter), HOLDS_INTERPRETER, None)]', ')]'),
    ('TR', 'TRUST B1 containment is by path components, never a string prefix', '    if i[:len(o)] == o:\n        return True', '    if inner.startswith(outer):\n        return True'),
    ('TR', 'TRUST B1 containment by identity catches another spelling of the same directory', '        if st is not None and (st.st_dev, st.st_ino) == (ost.st_dev, ost.st_ino):\n            return True', '        if False:\n            return True'),
    ('TR', 'TRUST B2 a group- or world-writable runtime path is refused', '        if stat_mod.S_IMODE(st.st_mode) & 0o022:\n            return WRITABLE, what', '        if False:\n            return WRITABLE, what'),
    ('TR', 'TRUST B2 the owner is not judged (a root-owned interpreter passes)', '        if stat_mod.S_IMODE(st.st_mode) & 0o022:', '        if stat_mod.S_IMODE(st.st_mode) & 0o022 or st.st_uid != os.geteuid():'),
    ('TR', 'TRUST B2 the interpreter is judged at its resolved target', '(INTERPRETER_TARGET, resolved(interpreter), stat_mod.S_ISREG)]', '(INTERPRETER_TARGET, os.path.abspath(interpreter), stat_mod.S_ISREG)]'),
    ('TR', "TRUST B2 the fixed set holds the shim's source file", '    return [(SHIM_FILE, resolved(os.path.join(package_root, PACKAGE, SHIM_SOURCE)), stat_mod.S_ISREG),\n            (PACKAGE_DIR,', '    return [(PACKAGE_DIR,'),
    ('TR', 'TRUST B2 the fixed set holds the package directory', '            (PACKAGE_DIR, resolved(os.path.join(package_root, PACKAGE)), stat_mod.S_ISDIR),\n', ''),
    ('TR', 'TRUST B2 a missing runtime path is refused', '        except OSError:\n            return UNRESOLVABLE, what', '        except OSError:\n            continue'),
    ('TR', 'TRUST B2 a runtime path of the wrong kind is refused', '        if not kind(st.st_mode):', '        if False:'),
    # (re-anchored, Supervisor review fixes R3 (i): the call also passes the launch's journal and marker directory)
    ('SLT', 'TRUST the launch runs the checks first', '    shimtrust.require(cwd, shimchild._PACKAGE_ROOT, python or sys.executable, journal_dir=journal.directory,\n                      marker_dir=marker_dir)\n', '    pass\n'),
    ('SLT', 'TRUST the launch checks the interpreter the shim will run', 'shimchild._PACKAGE_ROOT, python or sys.executable, journal_dir=journal.directory,', 'shimchild._PACKAGE_ROOT, sys.executable, journal_dir=journal.directory,'),
    ('SCT', 'TRUST B5 the bootstrap refuses a module of another origin before it runs', '"if not ok:\\n"', '"if False:\\n"'),
    # (Review round 3, R5: "the shim module's own origin is compared" is replaced by the two R5 rows below, its anchor
    # gone with the check it mutated)
    ('SCT', 'TRUST B5 an origin refusal is a refusal (nothing was started)', 'REFUSED_EXITS = frozenset({groupshim.EXIT_USAGE, groupshim.EXIT_NOSECRET, EXIT_ORIGIN})', 'REFUSED_EXITS = frozenset({groupshim.EXIT_USAGE, groupshim.EXIT_NOSECRET})'),
    ('SCT', 'TRUST B5 the package root is appended after the standard library (the real command)', 'sys.path.append(sys.argv.pop(1))', 'sys.path.insert(0, sys.argv.pop(1))'),
    ('SCT', 'TRUST B5 the shim runs without site (the real command)', '"-I", "-S", "-c", _BOOT', '"-I", "-c", _BOOT'),
    ('SCT', 'TRUST B5 the shim runs isolated (the real command)', '"-I", "-S", "-c", _BOOT', '"-S", "-c", _BOOT'),
    # (Review round 2, R3) the bootstrap turns module caching off before its first package import
    ('SCT', 'TRUST B5 R3 the bootstrap loads no bytecode cache and writes none', '"import sys; sys.implementation.cache_tag = None\\n"', '"import sys\\n"'),
    # (Review round 3, R5) all four package modules required as source before any package code runs; B2 judges the
    # same four files. (Review round 4, S2) The exact-loader clause has its row (last below): it is NOT implied by the
    # origin clause, since an extension-suffixed symlink to the expected .py resolves to that file
    # but is loaded by ExtensionFileLoader
    ('SCT', 'TRUST B5 R5 every package submodule is required as source, not only the shim', "for f in %r if f != '__init__.py')", "for f in %r if f == 'groupshim.py')"),
    ('SCT', 'TRUST B5 R5 the package itself is checked, first', "    ok = source_at(p, '__init__.py') and all(", '    ok = all('),
    ('TR', 'TRUST B2 R5 a missing source among the four package files is refused', 'for name in SHIM_PACKAGE_FILES if name != SHIM_SOURCE]', 'for name in () if name != SHIM_SOURCE]'),
    # (Re-pinned after review round 5's V2, whose name clause now also refuses the extension-suffixed symlink: a ZIP
    # package root is the input only the loader clause refuses, test_s2_a_zip_package_root_...)
    ('SCT', 'TRUST B5 S2 the loader must be exactly the source loader (re-pinned: a zip package root)', 'type(s.loader) is m.SourceFileLoader and ', ''),
    # (Review round 5, the independent review) V1: paths resolved as the kernel resolves them; V2: no package-shaped
    # module (one row for the pair of clauses, which imply each other); V3: one link per package source file
    ('TR', 'TRUST B1 V1 the checkout is resolved as the kernel resolves it', '    return os.path.realpath(path)\n', '    return os.path.realpath(os.path.abspath(path))\n'),
    ('TR', 'TRUST B1 V1 the interpreter by name is resolved as the kernel resolves it', '    return os.path.join(resolved(os.path.dirname(path)), os.path.basename(path))', '    p = os.path.abspath(path)\n    return os.path.join(resolved(os.path.dirname(p)), os.path.basename(p))'),
    ('SCT', 'TRUST B5 V2 a module is not package-shaped, and its unresolved name is the expected one', '"            and os.path.basename(s.origin) == file "\n         "and (s.submodule_search_locations is None) is (file != \'__init__.py\'))\\n"', '"            )\\n"'),
    ('TR', 'TRUST B2 V3 a package source file with another hard link is refused', '        if what in single_linked and st.st_nlink != 1:', '        if False:')]
# (Ownership C3-1) The shim's rows run only its own tests: nothing else imports groupshim or shimchild yet.
ONLY = {"GS": ["tests/test_groupshim.py"], "SC": ["tests/test_groupshim.py"],
        # (Ownership C3-2b-1) the journal, the restore and the helpers have their own tests; the handle's host locks
        # are pinned statically by test_hostlog
        "SJ": ["tests/test_shim_journal.py", "tests/test_shim_restore.py"], "SL": ["tests/test_shim_launch.py"],
        "GR": ["tests/test_shim_restore.py", "tests/test_shim_launch.py"], "NR": ["tests/test_shim_restore.py"],
        "SH": ["tests/test_hostlog.py"], "SHL": ["tests/test_shim_launch.py"],
        "HSV": ["tests/test_supervised_launch.py"], "NSV": ["tests/test_supervised_launch.py"],
        "SLV": ["tests/test_supervised_launch.py"],
        "HSF": ["tests/test_supervised_facts.py", "tests/test_supervised_launch.py"],
        "NSF": ["tests/test_supervised_facts.py", "tests/test_supervised_launch.py"],
        "SCV": ["tests/test_supervised_facts.py", "tests/test_supervised_launch.py"],
        "SLF": ["tests/test_supervised_facts.py", "tests/test_supervised_launch.py"],
        "GF": ["tests/test_supervised_facts.py", "tests/test_supervised_launch.py"],
        "NF": ["tests/test_supervised_facts.py", "tests/test_supervised_launch.py"],
        # (The supervisor's trust boundary) every row is pinned by the one test file
        "TR": ["tests/test_shim_trust.py"], "SLT": ["tests/test_shim_trust.py"], "SCT": ["tests/test_shim_trust.py"],
        # (PS1) the shared read path: its own pins (both providers, the drain, real processes, main's golden)
        "HRP": ["tests/test_read_path.py"]}
FIRST = ["tests/test_claude_steering.py", "tests/test_claude_steering_enable.py", "tests/test_steering_followups.py",
         "tests/test_ownership_c1.py", "tests/test_hostlog.py", "tests/test_shutdown_latch.py"]
REST = ["tests/test_claude_correlation.py", "tests/test_codex_steering.py", "tests/test_steering_off_tripwire.py", "tests/test_session_restart.py",
        "tests/test_session_restart_hub.py", "tests/test_structured_results.py", "tests/test_hosted_sessions.py",
        "tests/test_session_host.py", "tests/test_nodes.py", "tests/test_dispatch.py"]


def main() -> int:
    # (Delivery D1) rows kept in modules of their own, loaded here: scripts/mutation_rows_delivery.py
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mutation_rows_delivery as delivery
    FILES.update(delivery.FILES)
    ONLY.update(delivery.ONLY)
    ROWS.extend(delivery.ROWS)
    # (Final reads off the lock) its rows, in a module of their own: scripts/mutation_rows_final_reads.py
    import mutation_rows_final_reads as final_reads
    FILES.update(final_reads.FILES)
    ONLY.update(final_reads.ONLY)
    ROWS.extend(final_reads.ROWS)
    import mutation_rows_c3_3 as c3_3       # (Ownership C3-3) restore after restart
    FILES.update(c3_3.FILES)
    ONLY.update(c3_3.ONLY)
    ROWS.extend(c3_3.ROWS)
    import mutation_rows_review_fixes as review_fixes     # (Supervisor review fixes, before the switch)
    FILES.update(review_fixes.FILES)
    ONLY.update(review_fixes.ONLY)
    ROWS.extend(review_fixes.ROWS)
    import mutation_rows_sup_steer as sup_steer       # (Ownership C3-2b-6: supervised steering)
    FILES.update(sup_steer.FILES)
    ONLY.update(sup_steer.ONLY)
    ROWS.extend(sup_steer.ROWS)
    import mutation_rows_c3_2b5 as c3_2b5   # (Ownership C3-2b-5) the switch
    FILES.update(c3_2b5.FILES)
    ONLY.update(c3_2b5.ONLY)
    ROWS.extend(c3_2b5.ROWS)
    import mutation_rows_c3_2c_a as c3_2c_a     # (Ownership C3-2c-a) a supervised dispatched run on the node (dark)
    FILES.update(c3_2c_a.FILES)
    ONLY.update(c3_2c_a.ONLY)
    ROWS.extend(c3_2c_a.ROWS)
    import mutation_rows_c3_2c_b as c3_2c_b     # (Ownership C3-2c-b) the hub owns a supervised run's attempt (dark)
    FILES.update(c3_2c_b.FILES)
    ONLY.update(c3_2c_b.ONLY)
    ROWS.extend(c3_2c_b.ROWS)
    import mutation_rows_c3_2c_c as c3_2c_c     # (Ownership C3-2c-c part 1) a person's release; the drain checks
    FILES.update(c3_2c_c.FILES)
    ONLY.update(c3_2c_c.ONLY)
    ROWS.extend(c3_2c_c.ROWS)
    import mutation_rows_account_pools as account_pools     # (Account pools) the balancing policy, board pool show
    FILES.update(account_pools.FILES)
    ONLY.update(account_pools.ONLY)
    ROWS.extend(account_pools.ROWS)
    root = Path(sys.argv[1])
    only = set(sys.argv[2].split("|")) if len(sys.argv) > 2 and sys.argv[2] else None
    results = []
    for key, name, old, new in ROWS:
        if only is not None and name not in only:
            continue
        path = root / FILES[key]
        text = path.read_text()
        if text.count(old) != 1:
            print(f"STALE  {name} ({text.count(old)})", flush=True)
            results.append((name, None))
            continue
        path.write_text(text.replace(old, new, 1))
        try:
            failed = []
            for sel in ((ONLY[key],) if key in ONLY else (FIRST, REST)):
                r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-x", *sel],
                                   cwd=root, capture_output=True, text=True, timeout=1800)
                failed = sorted(set(re.findall(r"^FAILED (\S+)", r.stdout, re.M)))
                if r.returncode not in (0, 1, 5):
                    failed = None       # (the mutant did not run: a collection error or an interruption)
                    break
                if failed or r.returncode == 1:
                    failed = failed or ["(exit 1)"]
                    break
        finally:
            path.write_text(text)
        if failed is None:
            print(f"BROKEN  {name}  (the mutant did not run)", flush=True)
            results.append((name, None))
            continue
        results.append((name, failed))
        print(f"{'CAUGHT' if failed else 'MISSED'}  {name}  {failed[0].split('::', 1)[-1] if failed else ''}",
              flush=True)
    print("rows:", len(results), flush=True)
    print("stale or broken:", [n for n, f in results if f is None], flush=True)
    print("missed:", [n for n, f in results if f == []], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
