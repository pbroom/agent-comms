# Design notes: delivery of a node's reports to the hub

Three PRs make a node's reports to the hub survive a lost response, a crash and a bad neighbour. D1 is the hub's half
and is additive: no node sends the new field yet, so a request without a report id takes main's path unchanged.

## Delivery D1: hub receipts

### What was built, rule by rule

**R1. The check.** `NodeSessionReportIn` takes `report_id` (api.py); `hosted.report(..., report_id=)` accepts a UUID in
its one canonical spelling (`str(uuid.UUID(x)) == x`, so two spellings are never two receipts; anything else is a 400).
Inside the report's `db.write_tx` (BEGIN IMMEDIATE), right after the session is read and the caller is checked to be
its node (main's 404 otherwise, for a known id as for an unknown one), and before any event is applied, the receipt
for (node, session, id) is read. The key holds all three: `host.report.<session id>.<first 32 hex of
sha256(json [node, id])>`, so a different node, or a node presenting an id after the session moved to another node,
never reads another node's receipt.

**R2. The receipt.** Written by `_commit_receipt` in the same transaction as the effects, as the last write of the
report: `{node, session_id, report_id, digest, outcome, answer, at}`. The digest (as changed by D3, P1) is
`v2:<sha256>` of the canonical JSON of the request object AS THE NODE SENT IT: the parsed body with only its top-level
`report_id` removed, before the hub's model fills in a default or coerces anything (the route reads the parsed body
with an async dependency, which Starlette caches, and passes it only with a report id). The canonicalization is
frozen (`_report_digest`: keys sorted, no whitespace, non-ASCII kept): key order and whitespace do not matter;
every value, and whether a key is there at all, does (`"provider_id": null` differs from no `provider_id`). It is
stable across hub releases because nothing of the hub's model enters it: a release that adds an event field with a
default still replays a byte-identical retry (D1's digest, of each event's `model_dump()`, would have turned that
retry into a 409). A receipt without a version is D1's and is compared by D1's rule, frozen (`_digest_d1`: D1's event
fields and defaults and its top-level fields, None when not sent; a request with a field D1 did not know never
matches, as D1 refused it). D1's rule cannot tell an explicit null from an omitted field; that is inherent in what it
stored. The receipt holds no message or reply text (the answer is the node view, which never has the reply). If anything in the transaction raises (applying, or writing the receipt), nothing commits, the receipt
neither: there is no acknowledgement for effects that are not committed, and the repeat is applied as new.

**R3. Repeats.** Same id, same digest: the stored receipt answers, and the transaction ends with no write (no event,
no denial, no timestamp, no result; `hosted_spawn.flush` is not run either: nothing was applied, and every listing
fetch flushes anyway). Same id, any other digest: `ReportConflict`, **409** with error code `report_conflict`. Why
409: it conflicts with stored state, which is what 409 means here (core.Conflict); 400 and 422 are what a node reads
as "this hub cannot read the report" (node_sessions drops it, or retries it on its fallback ladder with fields stripped,
which would be yet another payload under the same id), and 404 means "not your session". The `seq` is part of the
digest: a resend must carry the same stamp. (D2 must therefore keep the stamp with the queued report rather than
restamp it on each send, which is what main's node does and what lets main's resend write `approval_requested`
denials again: verified, the golden recording below shows it.)

**R4. The answer.** A taken report answers main's node view plus `report_id` and `outcome`:
- `applied`: its status was taken (or it carried none), or its events ended the session;
- `stale`: committed, but its status was not taken, because a status with a higher `seq` was applied already, or the
  session had ended before it (then only the facts an ended session takes, as on main, were applied). Its events
  were applied as always (they only move a message forward).
- `replayed`: `{"report_id", "outcome": "replayed", "receipt": {"outcome": <applied|stale>, "committed_at": <time>,
  "ignored": [...]}}` (the receipt's facts about the report; `ignored` below)
  and nothing else: no `session_id`, `state`, `stop`, `turns`, `queued` or `in_flight`. node_sessions' `_ack_report`
  takes an answer naming its session and an integer turn in flight as fresh evidence for the steer write authority,
  dated by the call's send time; a replay must not renew it, so it carries nothing it could read that way, and no
  old session state a node could act on as current.

A replayed call records the node loop's contact (api.py's `note_contact`, throttled to every
`LOOP_CONTACT_EVERY` seconds as for any successful call) and writes nothing else: no session timestamp, no event,
nothing of the session in its answer. (D3, P2, Sol's ruling, superseding review round 1's finding 1, which had the
replay skip it.) Why: today's node renews its own self-stop clock on every 2xx (`node_sessions._call`), and the hub
frees an ended session's checkout at the loop's last recorded contact plus the node's shutdown bound
(`may_still_run`, `holds_slot`); a replay the node counts as contact but the hub does not could free a checkout while
the process may still run. Recording it errs the safe way.

Every taken report with an id also answers (and its receipt keeps) `ignored`: each `turn_ended` in it that settled
nothing, by its place in the report, with `why`: `settled` (its message was already settled, e.g. the hub failed the
turn as node_lost; the turn is never reopened and its reply and result are not taken; D3, P4: for a message that
carries children's results to a parent, `settled` means its terminal reply was ignored, while a late answered end
still confirms the carried results, `hosted_results.confirmed_late`), `unknown` (no such message),
or `ended` (the session had ended before it: on arrival, or earlier in the same report). So `applied` never stands for
a turn end the hub dropped, and D2 can tell such an end from one that was taken. A replay's `receipt` carries the same
list. (Review round 1, finding 3; main answers 200 for the same report and drops the end the same way.)

**R5. Retention and bounds** (as changed by review round 1, finding 2). `REPORT_RECEIPT_SECONDS` = 48 hours, and
every receipt is replayable for all of it. The node retries for 24 hours from its first send and the hub commits after
that send, so every retry reaches the hub within 24 hours of the commit. `REPORT_RECEIPTS_MAX` = 20,000 live receipts
per session (about seven a minute, sustained for 48 hours). The quota is per session, not per node (D3, P4): a node
with many sessions holds up to 20,000 live receipts for each. No live receipt is ever evicted:
- before a report with a NEW id is applied (`_receipt_room`, in its transaction, right after the receipt lookup, so
  an exact repeat is still `replayed` and a changed payload still 409 at capacity): at most `REPORT_PRUNE_BATCH`
  (64) of the session's expired receipts are deleted, and if a live receipt exists at offset 19,999 (D3 P4: one
  read-only query, `LIMIT 1 OFFSET 19999` over the session's key range, which walks at most 20,000 index entries:
  bounded, not a single lookup; it replaced deleting every expired one and counting) the report is refused with
  **429 `report_receipts_full`** (`ReceiptsFull`), nothing of it applied.
- **429 and 409 are per-session requirements for D2 (D3, P3).** Today's node does NOT take a 429 as "try again
  later" for that session: any status other than 400, 404 or 422 makes it end its whole report pass, forget the
  hub's features and back off (node_sessions.py: `_post_pending` near 846 ends the pass, `_call` near 442 forgets
  the features, the session loop's pass near 1026 sets `retry_at`). So with today's loop, one
  session's full quota, or a 409 that never clears, would hold up every session on that node. D2's sender must handle
  429 (wait for that session only, room comes back as receipts expire) and 409 (a changed payload under an id: never
  retried as it is, the session's report dropped or re-issued under a new id) per session, never as a failure of the
  hub.
- in `hosted._prune` (at every session start): every receipt past the retention whatever its session (key range and
  the `updated_at` column, no JSON read); an ended session due for pruning (`KEEP_ENDED_SECONDS`) is kept while it
  holds a live receipt, since a report into an ended session writes its receipt without touching the session record.
  It is pruned once its receipts have expired, and the same pass's sweep takes them.

So a receipt is replayable for its whole 48 hours, then goes at one of the session's next reports with an id (a
batch at a time) or the next start, and a session holds at most 20,000 live ones (about 400 bytes each, so 8 MB at worst). A node can keep an
ended session's record alive only by reporting into it with new ids, bounded the same way. A repeat after its
receipt expired: if the session record is still there, it is a new report and is taken as main takes it (events
only move forward; an older `seq` is `stale`), which is outside the node's retry window; if the record is gone,
main's 404.

**R6. Compatibility.** The hub names `report_id` in the listing's `features` (`NODE_REPORT_FEATURES`, right after
`restart`, so `held` and `steer` stay last as the existing golden tests read them). A node from main ignores a feature
name it does not know (it reads named members only), and this branch's node sends no report id
(`test_the_node_on_this_branch_never_sends_a_report_id`). A request without an id takes main's path: the route
passes `report_id` to `hosted.report` only when the node sent one, so without it the call is main's exactly (found by
the suite: test_claude_steering's rolled-back-hub wrapper has main's signature; pinned by
`test_without_a_report_id_the_route_makes_mains_call_exactly`); `hosted.report` only branches on
`report_id is not None`; and `tests/fixtures/report_legacy_main.json` (recorded by
`tests/golden_report_legacy.py` against an untouched origin/main checkout, 33cc09a, with main's own `agent_comms`
imported: the recording asserted it) equals this branch's run, answers and every `host.*` row (value, writer, time).
An old hub given a `report_id` refuses the whole report with 422 (main's body model forbids unknown fields), which is
why a node may send it only to a hub that names the feature (D2).

**R7. The database.** No new table or column, no schema version: receipts are `board_state` rows, as every hosted
record is ("No schema change" at the top of hosted.py). A hub that restarts on this code with an old database runs
no migration and finds no receipts: every report is taken as on main until a node sends ids. A rollback to main with
receipts present: main never reads the `host.report.` range (every prefix scan in main's hosted modules is a
different prefix; `host.result.` is not a prefix of it), so the rows sit inert; main never prunes them either, so they
stay, bounded by what was written before the rollback, until this code runs again and its first start's sweep drops
those past the retention.

### Pins (tests/test_delivery_d1.py unless named; a real hub app on its real database in a fresh temp directory)

- `test_a_committed_report_whose_answer_is_lost_is_replayed_after_a_hub_restart`: a real uvicorn server commits a
  child's turn end while the client has hung up (raw socket closed before reading); the hub restarts (a new Board on
  the same file, a new server); the same request is `replayed` (receipt `applied`), a changed seq is 409, the rows
  are identical to those after the first commit, one result.
- `test_a_lost_answer_then_the_same_report_on_the_running_hub`: the same without a restart.
- `test_an_exact_repeat_is_replayed_applies_nothing_and_answers_with_no_session_state`: approval report, then the
  turn end clearing the denials, then the approval report again: `replayed`, rows unchanged, denials stay `[]`
  (main rewrites them), the exact answer shape.
- `test_a_changed_payload_under_the_same_id_is_a_409_report_conflict_and_changes_nothing`: new seq, new pid, other
  events, another report: 409 `report_conflict`, nothing written.
- `test_another_node_presenting_a_known_id_learns_nothing_and_changes_nothing`: 404, same message as an unknown id.
- `test_a_node_no_longer_assigned_the_session_gets_no_replay_and_the_new_node_has_its_own_receipts`.
- `test_a_status_not_newer_than_the_last_applied_is_stale_and_its_replay_says_so`;
  `test_a_report_into_an_ended_session_is_stale_and_one_whose_events_end_it_is_applied`.
- `test_exactly_one_child_result_after_a_replay` (three replays, one result row).
- `test_the_report_id_is_checked_in_the_write_transaction_before_any_event_is_applied` (order and `in_transaction`);
  `test_two_hub_threads_taking_the_same_report_at_once_apply_it_once` (two connections; the first holds the write lock
  inside `_apply` while the second starts: `applied` then `replayed`).
- `test_a_report_whose_transaction_fails_commits_no_receipt_and_its_repeat_is_applied`;
  `test_a_receipt_that_cannot_be_written_takes_the_reports_effects_back_with_it`.
- `test_without_a_report_id_every_answer_and_stored_row_is_mains` (the golden);
  `test_the_listing_names_report_id_and_that_is_the_one_change_in_the_schema_free_recording`.
- Retention: `test_receipts_older_than_the_retention_go_at_the_sessions_next_report_and_a_repeat_after_is_taken_anew`,
  `test_a_full_quota_refuses_a_new_id_before_its_effects_and_every_accepted_id_stays_replayable` (quota 2; the
  approval report sent again is still replayed, its denials not written again),
  `test_starting_a_session_prunes_old_receipts_of_every_session_and_those_of_a_pruned_session`,
  `test_an_ended_session_due_for_pruning_is_kept_while_a_fresh_receipt_of_it_is_replayable`.
- Contact (as changed by D3, P2): `test_a_replay_moves_only_the_node_loops_contact` (past the contact interval),
  `test_a_newly_applied_report_with_an_id_still_records_the_contact`; the real-server pins allow only the contact to
  move (`only_contact_moved`); and in tests/test_delivery_d3_part0.py,
  `test_a_replay_records_contact_so_an_ended_sessions_checkout_stays_held_through_the_shutdown_bound`.
- D3 Part 0 (tests/test_delivery_d3_part0.py): `test_the_frozen_d1_rule_gives_the_digest_d1s_code_stored`,
  `test_a_d1_receipt_is_replayed_after_the_model_gains_a_default_and_a_changed_payload_is_still_409` (a receipt
  recorded from D1's code, tests/fixtures/d1_receipt.json, replayed by an app built with a later model),
  `test_a_new_receipt_is_versioned_and_replayed_under_the_later_model`,
  `test_key_order_and_whitespace_do_not_matter_and_an_explicit_value_differs_from_an_omitted_one`,
  `test_the_d1_rule_never_matches_a_request_d1_could_not_have_taken`,
  `test_at_capacity_a_replay_is_replayed_and_a_changed_payload_is_409_not_429`,
  `test_the_quota_counts_live_receipts_only_and_a_report_deletes_a_bounded_batch_of_expired_ones`.
- Ignored ends: `test_a_childs_turn_end_after_the_hub_failed_it_as_node_lost_is_said_ignored_and_never_reopens_it`,
  `test_in_a_mixed_report_only_the_turn_ends_that_settle_nothing_are_said_ignored`.
- Validation: `test_a_report_id_must_be_a_canonical_uuid`, `test_a_checkpoint_carries_no_report_id` (a checkpoint is
  write-once already and is not the session loop's report).
- `tests/test_delivery_d1_rows.py`: every mutation row's text is present exactly once (kept out of the rows' own test
  file, where it would catch every mutant for nothing).

### Existing test helper changed

`tests/golden_schema_free.py` gains `d1_named`: the schema-free recording's comparison with main takes `report_id` out
of each listing's features (right after `restart`) and records it in `D1_NAMED`; the D1 test asserts it took exactly
that, from all three listings. No assertion of the existing tests changed.

### Mutation rows (scripts/mutation_rows_delivery.py; loaded at the top of the script's `main()`)

Keys HD (hosted.py) and AD (api.py), run against tests/test_delivery_d1.py and (since D3) tests/test_delivery_d3_part0.py.
D3's Part 0 retargeted five rows to the changed code, replaced the replay-contact row by its opposite (`D3 P2 a replay
records the node loop's contact`) and added `D3 P1 ...` (4) and `D3 P4 ...` (2). Each new or changed row was re-applied
by hand (its literal text, exactly its file, `-q -p no:cacheprovider -x`) and caught. The script itself was not run
(the scoped shell cannot run it).

### Not done here (D2)

The node sends no id; main's resend-with-a-new-seq behaviour stays for requests without one (R6). The hub's
concurrency pin uses two threads with their own SQLite connections in one process: the same file lock two hub
processes would contend on, not two processes.

**D2's first item (pre-existing, found in D3's pre-merge review, not fixed here):** a report that carries a
`report_id` and a lone surrogate in a string (for example `"detail": "\ud800"`) makes `_report_digest` raise
`UnicodeEncodeError` (`json.dumps(..., ensure_ascii=False)` then `.encode()`), and the node gets a 500. D1's digest
used the same function, so main behaves the same (read, not run). It matters only once D2's node sends ids; D2 must
make the digest total over any JSON the API accepts (for example `.encode("utf-8", "surrogatepass")`, with the
frozen D1 rule kept as D1 computed it), and pin it. (Done in Delivery D2a, P1, below.)

**The held field (D3's pre-merge review, the review bot):** D1's report model took `held`, and D1's `hosted.report`
took `"held": null` beside a report id and left it out of its digest. The frozen D1 rule (`_digest_d1`) does the same:
an explicit null `held` is accepted and not hashed, so a receipt D1 wrote for such a report is replayed (pinned with a
receipt recorded on c994053, `tests/fixtures/d1_receipt_held_null.json`); a non-null `held`, which D1 refused beside
an id, never matches.

## Delivery D3: a parent's result delivery is isolated from the other parents

Hub side only, with today's node protocol (Sol's plan check, item 3: D3 before D2). The hub's durable parent results
and the carrier-confirmation rules (`carried`, `confirmed_late`, MAX_ATTEMPTS: delivered once when confirmed, at most
one marked repeat, never silently lost) are unchanged.

### Where one parent could affect another's delivery (listed before the change), and what became of each

1. **hosted_results.py `deliver` (510; was 480-498): one shared savepoint for every parent.** An exception for parent
   A, in its eligibility check (`_free`, 423) or while making its turn (`_deliver`, 588), rolled back every parent's
   turn made before A in that pass and skipped every parent after it. **Fixed:** everything about one parent (its
   backoff lookup, its record, its eligibility check, its reservation, the clearing of its earlier failures) runs in
   a savepoint and handler of its own (`hosted_results_parent`); a failure undoes that parent's writes only and is
   recorded for it alone (`_failed`, itself in its own savepoint and never raising). (Review round 1, finding 2: the
   backoff's two lookups first sat outside it, where a parent-local read failure, or an outbox value that is not an
   object, could undo a sibling already reserved.)
2. **hosted_results.py `due` (487; was 465-477): one try around every parent.** A's check raising returned False for
   the whole node, so the listing's write transaction might not be taken and B's due turn waited. **Fixed:** each
   parent in its own try; one whose check raises counts as due (so `deliver` runs and records its failure), and never
   stops another from being found; one backing off is passed over.
3. **hosted_results.py `_complain` (618): one 60 s throttle per message.** A failing parent silenced the same
   complaint for every other parent. **Fixed:** throttled per parent. It now logs the exception's TYPE only (it used
   `log.exception`, whose line carries the exception's text, which the logging rule forbids).
4. **No backoff:** a parent whose delivery failed was tried again at every listing of its node, each attempt again a
   rolled-back write transaction share. **Fixed:** per-parent backoff (below), passed over by `due` and `deliver`.
5. **hosted_results.py `_pending_parents` (441): the one read of what waits, for every parent.** Left: shared
   (enumeration). A failure there is a failure of the store, not of a parent: no turn is made for anyone and nothing
   is written (`due` and `deliver` catch it and say so).
6. **hosted_wake.py `listing` (482-523): the write transaction around the wake re-check (`_recheck` for every
   session), `deliver`, and the listing's construction.** Left: shared boundaries. A savepoint cannot outlive its
   outer transaction (Sol, item 3): a failure in the wake re-check, in the construction (`build`, `_listed`), or in the
   commit rolls back every parent's turn with it; the node then gets the fallback listing (`_fallback`) with no new
   turn, and the results stay `pending`, durable, for the next listing. Reservation and the listing stay in that one
   transaction, so a turn is never shown that was not made, nor made without being shown.
7. **hosted.py `node_sessions.deliver` (1171-1175): after results, `_reserve_tasks` (an agent's tasks, every
   session) and `hosted_steer.offer` run in the same transaction.** Left: shared (task reservation, steer offers). An
   exception there propagates to `listing`, which rolls back and falls back, as in 6.
8. **hosted.py `_apply` (1476, 1500, 1534, 1536) and `_end` (1068): `confirmed_late`, `carried`, `turn`, `ended` in a
   node's report of ONE session.** Left: parent-local on the hub (one report's transaction, one session); a failure
   fails that report only. Its effect on other parents is the node's: today's node ends its whole report pass on a
   5xx (D1 notes, P3), which D2 makes per session.
9. **hosted.py `_settle` (1086): node-lost settlement.** Left: one transaction per session (parent-local).
10. **(Pre-merge review S1) The dispatcher's run records, read inside every parent's eligibility check**
    (`_free` -> `hosted_wake._occupied` -> `hosted_wake._run_dir` (the hub's settings) and
    `dispatch.occupied_run_dirs` (`realpath` over every active run record)). Missing from this list until the
    pre-merge review: a record that cannot be read raised inside each parent's savepoint and was counted against every
    parent, so after about 31 minutes every parent's results were stopped for good. **Fixed:** `_held_by_a_run` holds
    the parent as busy when that read fails, as `hosted._checkout_busy` already did for its own reads: no attempt,
    nothing stopped, the results wait and go once the records can be read (pinned with the reviewer's reproduction).
    `waiting_because` uses the same rule, so `show` says the parent waits for a checkout instead of failing.

Every read and call inside a parent's savepoint, by kind (S1's inventory):
- **Parent-local** (its own rows and data; a failure there is the parent's, counted, backed off, bounded):
  `_cooling` (its outbox), `_deliverable` and `stopped` (its outbox and result rows), its session record, the record
  checks in `_free`, resolving its OWN run directory (`hosted_wake._occupied` given the records already read:
  `_run_dir` and `realpath` of its project; round 2, finding 2: that used to sit inside the shared read's handler, so
  a malformed path looked permanently busy), `_deliver`'s batch and `render` (its results' text and fields),
  `hosted._enqueue` (its session and messages: refusals there are guarded by `_free`), its result and message writes,
  `_failures` and `_recovered`; and any SQLite error that is not a store failure (a constraint above all: it may
  concern its rows only; round 2, finding 1, pinned with a real trigger refusing one parent's rows).
- **Shared, costing no attempt:** the dispatcher's run records in `_held_by_a_run`, read alone in their own handler
  (busy, as above); `hosted._checkout_busy`'s claims and active records (busy, as before D3; its own path work comes
  after `_occupied` has already resolved the same path, so a parent-local path failure surfaces first); and the store
  itself: an SQLite error whose primary result code says the store failed (`SHARED_SQLITE_CODES`: busy, locked, out
  of memory, read-only, I/O error, corrupt, full, cannot open, protocol, not a database) undoes that parent's writes
  and is counted against no parent (`deliver`; pinned), so the results stay pending, as main left them, and go once
  the store works again. An error without a result code is never taken for a store failure. `show` says when a
  parent's own checkout cannot be checked instead of failing (`waiting_because`).
- **Shared, left:** `secrets.token_hex` in `render` (the operating system's random source): a failure there would be
  counted per parent; it is not realistic to see one, and handling it would hide a broken host.

So the guarantee is scoped to **parent-local result failures**: an exception while one parent's eligibility is checked
or its turn is made, from its own data. Shared failures (enumeration, the dispatcher's records, the store, the wake
re-check, task reservation and steer offers, the listing's construction, the commit) fail every parent alike, count
against none, and lose nothing: results stay pending.

### The backoff

On the parent's outbox (`host.outbox.<parent>`, written in the listing's transaction, so it survives a restart):
`failures: {count, kind (the exception's type, never its text), at, next_at}`. The next try waits
`RETRY_BASE_SECONDS` (5) doubled per failure, at most `RETRY_MAX_SECONDS` (600); until then `due` and `deliver` pass
the parent over (no hot polling). Every writer of the outbox keeps the record (`_box`; review round 1, finding 1: a
child's new result during the cooldown used to write the outbox back without it, resetting the count and the wait).
After `FAILURES_MAX` (10) failures in a row, about 31 minutes from the first (the nine waits between them are 5, 10,
20, 40, 80, 160, 320, 600 and 600 s; pre-merge review N4 corrected an earlier "37"), the delivery of the results pending then
STOPS, each on its own; the parent itself is never suppressed (review round 4, finding 1). The terminal state is a
durable boundary, `stopped: {results, count, kind, at}` (`results`: the ids of the results PENDING then, kept by every
writer of the outbox; round 3 made it this explicit set instead of "every id up to the last", so that a result then in
an unconfirmed carrier keeps its one marked repeat), recorded first, alone in its savepoint, with the retry count
cleared: the parent's next cycle starts afresh. Then, in a savepoint of their own (`_keep_undelivered`), those results
are kept `undelivered` with the reason (`EXHAUSTED`: the count and the exception type), shown to the human with the
child's reply (`board session show`). If those rows cannot be written (round 1, finding 3: the very write that kept
failing), they stay `pending` with their text, visible, and `waiting_because` says their delivery stopped. Any other
result (a new one, or one an unconfirmed carrier gives back as its marked repeat) goes on its own, with no unrelated
result needed to unblock it (round 4, finding 1). A parent left with only stopped results is not looked at at all,
neither by `due` nor by `deliver` when a sibling opens the listing's write transaction: `deliver` checks for a
deliverable result inside the parent's savepoint before its eligibility check, so a check that keeps failing can
never start another retry cycle for it (round 5). A stopped row is retained and dropped as an undelivered one is
(`_trim`: within MAX_KEPT, each drop counted on `dropped`, its id leaving the boundary with its row; round 4, finding
2), and `show` lists every one with its reply, not only the most recent.
Every check of "still waiting" goes through one rule (`waits`, round 3): a pending result whose delivery stopped is
not waiting. So it is never put in a turn again (`_deliver`), makes no parent due (`due`, so a parent left with only
such rows is not polled), holds no place under MAX_WAITING (`_add`: a full exhausted backlog never turns the next
result `undelivered`), keeps no wake back (`waiting`), keeps no subtree open (`outstanding`, hosted_tree's
`subtree_open`), has its reply labelled `kept` rather than going to the parent (hosted.py `carried_copy`), and is not
listed to the caller as coming (hosted_spawn.py `_child_view`'s `results_waiting`; it stays in
`results_waiting_because`). Its `waiting_because` says its delivery stopped, and it stays visible with its payload.
`waiting` and `outstanding` keep their one-row SQL as the fast path: with no boundary they answer as before. Checked and
left: `ended` (a parent's end closes every waiting row, stopped ones too), `confirmed_late` (a late confirmation still
delivers), `claim` (a caller explicitly taking the payload once: no attempts, no retries), `_pending_parents`
(enumeration only; `due` filters). So repeated new results can never give an exhausted row more attempts, nor hold
newer results, wakes or a subtree behind it. A turn made after failures
clears the count. The retry state is read from the outbox value already read (`_retry`), by the bookkeeping and by
the cooldown alike (round 2, finding 2): a lookup that keeps failing can neither lose a failure nor defeat the
backoff. A parent that is merely busy (a turn in flight, a message queued, a dispatched
run in its checkout: `_free` says no) is never counted: waiting costs no attempt, and the carrier attempts
(MAX_ATTEMPTS) are only ever spent by turns that were made. What a person sees meanwhile: each waiting result's
`waiting_because` says the hub failed to make its turn N times in a row (last exception type), when it tries again,
and that after 10 it keeps the result undelivered; the hub's log says it once a minute per parent.

A new pending result for a parent with nothing else left to deliver (what failed was claimed, delivered or stopped
since) clears the parent's retry record: it starts a fresh cycle, and nobody is shown a count from another result's
wait (pre-merge review S2: a claim used to leave `failures: {count: 9}` behind, so one failure of the next result
stopped it, and `show` showed it the stale count while the parent was merely busy; pinned with the reviewer's
reproduction). A backoff whose own results still wait is kept (round 1, finding 1).

**Accepted residuals** (pre-merge review):
- N1. If writing the retry record itself keeps failing (`_failed`'s outbox write, for that parent only), the parent
  gets no backoff and never reaches the stop: it is tried again at every listing and its results show no failure.
  Siblings are not affected, and per parent this is main's behaviour (main retried every listing); a store that
  cannot take that one row is outside what the backoff can record, and an in-memory fallback would differ per hub
  process and vanish at a restart. Left.
- N5 was fixed instead: `_deliverable` answers from one indexed row when nothing is stopped (the healthy case), and
  reads the parent's results only when some are stopped.
- N2 and N3 were fixed: `deliver`'s docstring says when an exception does escape (a rollback the database refuses,
  which `listing` catches), and the "message carries results" line is logged only once the parent's turn stands.

### Healthy parents

With no failure nothing new is written (no `failures` key, ever), and the listings and rows are main's byte for byte:
`tests/golden_results_healthy.py`, recorded into `tests/fixtures/results_healthy_main.json` on an untouched origin/main
checkout (33cc09a, whose delivery modules are byte-identical to c994053's, main's own `agent_comms` imported), equals
this branch's run (D1's `report_id` feature name aside).

### Pins (tests/test_delivery_d3.py; a real hub app on its real database in a temp directory)

- `test_a_reservation_that_fails_midway_leaves_no_trace_and_the_other_parent_is_delivered[first|second]`: A fails at
  its first result row's write, after its carrier message and session were written; A looked at before B, and after.
  A's record, messages and results are as before (no partial reservation); B's turn is made, shown in the same
  listing, and confirmed by its provider.
- `test_a_parent_whose_eligibility_check_fails_never_keeps_another_due_parent_waiting`; and
  `test_a_parent_alone_whose_check_raises_is_still_recorded_and_backed_off`.
- `test_each_failing_parent_is_said_once_with_the_exception_type_and_never_its_text`.
- `test_the_backoff_doubles_to_its_cap_survives_a_restart_and_ends_in_results_kept_for_the_human`: every wait, no try
  before its time, a restart keeps count and wait, B made during A's cooldown is delivered at once, the tenth failure
  keeps A's result undelivered with the reason and shows it.
- `test_success_after_a_failure_clears_the_count`;
  `test_a_new_result_after_exhaustion_starts_the_count_again_and_is_delivered`.
- Review round 1: `test_a_new_result_during_the_cooldown_keeps_the_backoff_and_the_first_result_still_reaches_the_cap`
  (finding 1); `test_a_parent_local_lookup_failure_after_another_parent_reserved_never_undoes_that_reservation`
  (`[cooldown lookup]`, `[after success]`) and `test_an_outbox_that_is_not_an_object_never_breaks_a_delivery`
  (finding 2); `test_a_persistent_result_row_write_failure_still_ends_in_a_terminal_state_with_no_hot_retries`
  (finding 3; extended in round 2 with a new result: delivered on its own, the exhausted row visible and never
  attempted again); `test_a_persistent_failure_of_the_retry_lookup_is_still_recorded_and_backed_off` (round 2,
  finding 2); `test_a_full_exhausted_backlog_holds_no_place_keeps_no_wake_back_and_a_new_result_goes` and
  `test_a_result_queued_in_an_unconfirmed_carrier_at_exhaustion_keeps_its_one_marked_repeat` (round 3; since round 4
  with no third result: the repeat goes on its own); `test_repeated_exhaustion_keeps_stopped_results_within_the_retention_cap`
  and `test_an_old_stopped_result_is_listed_like_an_undelivered_one` (round 4, finding 2);
  `test_a_parent_with_only_stopped_results_is_never_checked_while_a_sibling_is_delivered` (round 5); and, in tests/test_delivery_d3_part0.py,
  `test_a_malformed_report_without_an_id_gets_the_legacy_validation_answer` (finding 4: the route's dependency reads
  the body's bytes only, parsed for a report with an id).
- `test_results_for_a_busy_parent_wait_without_cost_and_go_in_order_once_it_is_free`.
- `test_a_parent_that_closes_before_confirmation_keeps_its_results_and_the_other_parent_is_untouched`.
- `test_an_ambiguous_consumption_gives_exactly_one_marked_repeat_while_another_parent_fails`.
- `test_with_healthy_parents_every_listing_and_row_is_mains`.
- Pre-merge review: `test_a_shared_dispatcher_read_failure_costs_no_parent_an_attempt_and_the_results_go_once_it_clears`
  (S1, the reviewer's reproduction and the recovery); `test_a_store_error_while_a_turn_is_made_costs_no_parent_an_attempt`
  (S1's inventory); `test_a_claimed_result_leaves_no_failure_count_for_the_next_result` (S2, the reviewer's
  reproduction); `test_no_line_says_a_turn_was_made_when_its_savepoint_undid_it` (N3);
  `test_a_real_constraint_failure_scoped_to_one_parent_is_that_parents_and_reaches_the_cap` and
  `test_a_parent_local_path_failure_in_the_checkout_check_is_that_parents_and_reaches_the_cap` (pre-merge review
  round 2); and, in
  tests/test_delivery_d3_part0.py, `test_a_d1_receipt_for_a_report_with_an_explicit_null_held_is_replayed` (the review
  bot).

### Mutation rows (key RD, hosted_results.py, run against tests/test_delivery_d3.py only)

Twelve, then twenty after review round 1, twenty-six after round 2, thirty-three after round 3, thirty-six after
round 4, thirty-seven after round 5, forty-three after the pre-merge review, and forty-six after its round 2 (`D3
only a store failure is shared`, `D3 a parent's own path is its own failure`, `D3 show says a parent's checkout cannot
be checked`; three retargeted). The pre-merge review's (RD: `D3 an unreadable dispatcher
record holds the parent as busy`, `D3 show uses delivery's busy rule`, `D3 a store error counts against no parent`,
`D3 a new result starts a fresh cycle when nothing else waits`, `D3 a backoff whose results still wait is kept`, `D3
the carries line only for a turn that stands`; HD: `D3 P1 the D1 rule takes an explicit null held`, `D3 P1 the D1 rule
never matches a non-null held`; one retargeted). Round 5's (`D3 deliver never checks a parent with only stopped results`; two
retargeted). Round 4's (six new: `D3 exhaustion suppresses no parent`, `D3 the next cycle starts afresh`, `D3 a stopped result is
retained as an undelivered one`, `D3 a dropped stopped result is counted`, `D3 a dropped stopped result leaves the
boundary`, `D3 an old stopped result is listed`; three retired with the code they named: `D3 a new result starts an
exhausted count again`, `D3 exhaustion is terminal`, `D3 an exhausted parent is passed over`). Round 3's (`D3 the boundary is
the results pending at exhaustion`, `D3 a stopped result is not waiting`, `D3 a stopped result holds no place`, `D3 a
stopped result keeps no wake back`, `D3 a stopped result keeps no subtree open`, and, keys HDR and SDR,
`D3 a stopped result's reply is kept, not going to the parent`, `D3 a stopped result is not offered to the caller as
coming`; three retargeted). Round 2's (`D3 the exhausted boundary is recorded`,
`D3 every outbox writer keeps the boundary`, `D3 an exhausted result is never in a turn again`, `D3 due needs a result
above the boundary`, `D3 the bookkeeping reads the outbox already read`, `D3 the cooldown reads the retry state
itself`; three retargeted). Round 1's (finding 1: `D3 every outbox writer keeps the backoff`, `D3 a new result
starts an exhausted count again`; finding 2: `D3 the cooldown lookup is inside the parent's savepoint`, `D3 clearing
the failures is inside the parent's savepoint`, `D3 an outbox that is not an object has no failures`; finding 3: `D3
exhaustion is terminal`, `D3 an exhausted parent is passed over`, `D3 the terminal state is recorded apart from the
rows`, `D3 a person sees that delivery to the parent stopped`; and the AD row `D3 P1 the body is parsed only for a
report with an id`), each re-applied by hand and caught. The first twelve: `D3 a failed parent undoes its own writes`, `D3 a failed parent never ends
the pass for the parents after it`, `D3 a failure is recorded for its parent`, `D3 a backing-off parent is passed
over`, `D3 due passes over a backing-off parent`, `D3 due counts a parent whose check raises as due`, `D3 the backoff
doubles to a cap`, `D3 the failures are bounded and the results kept for the human`, `D3 a made turn clears the count`,
`D3 a person sees why a backing-off parent's result waits`, `D3 complaints are throttled per parent`, `D3 a complaint
carries the exception type, never its text`.

## Delivery D2a: the node's report journal and its sender logic, as a module nothing uses yet

### Part 0 (from D3's independent review; hub side)

**P1, the digest over a lone surrogate.** `hosted._report_digest` keeps its canonical JSON (keys sorted, no
whitespace, `ensure_ascii=False`) and now encodes it with UTF-8 `surrogatepass` (Sol's plan check, item 6). Valid
Unicode, which is everything that worked before, encodes to exactly the bytes plain UTF-8 gave, so no digest moves:
pinned with D1's recorded digest (frozen rule, `tests/fixtures/d1_receipt.json`) and a v2 digest main (8a677ac)
computed for a body with accented, symbol and astral text (`test_the_historical_digests_are_unchanged`). A lone
surrogate (valid JSON as `\ud800`, which the model takes) gets the deterministic three-byte encoding instead of
`UnicodeEncodeError`: `test_a_keyed_report_with_a_lone_surrogate_answers_as_an_ordinary_report` sends one through the
hub endpoint (applied, a v2 receipt, its repeat `replayed`, a different lone surrogate 409). Before the change it
raised in `_digest_v2` (seen). Not fixed here and pre-existing (it happens without a report id too): the hub stores
such a string as the node sent it, and a later read of that session through the JSON API fails to encode it (seen
with a probe, not pinned). The node already cleans event metadata (`node_sessions._clean`); a hub-side rule for
event text is a separate change.

**P2, what the store-error pin does not show.** `test_a_store_error_while_a_turn_is_made_costs_no_parent_an_attempt`
fakes the error: a raised `sqlite3.OperationalError` carrying SQLITE_IOERR's code, after which the parent's savepoint
is rolled back and `deliver` goes on. Under a real "database full" (SQLITE_FULL; likewise an I/O error or out of
memory) SQLite may roll back the whole transaction, not just the statement. Then `ROLLBACK TO hosted_results_parent`
itself fails (the savepoint is gone), the error leaves `deliver`, `hosted_wake.listing` catches it ("could not
re-check a queued wake") and answers from `_fallback`: no turn is made, no parent is counted (the transaction that
would have recorded it is gone too), the results stay pending and go once the store works. The same outcome as the
pin, by another path. Read, not run (SQLite's documented behaviour, and the code above).

### Part 1: agent_comms/report_journal.py (nothing imports it: D2b wires it behind a switch, off by default)

The module takes its clock (wall-clock seconds, since retry ages are persisted), its random source (report ids, the
epoch, the jitter) and its directory. It does no network I/O, logs nothing (as shimjournal: errors are raised, with
reasons that carry no payload), and takes no lock of its caller's. Its state lock is never held across a write or a
sync; a session's write lock is held across that session's own write and syncs only.

**Storage (J1, J5, J6; Sol's item 5).** `<data dir>/report-journal/`, one file per session, `<sha256(sid)[:32]>.json`,
one ASCII JSON line: the session's accepted events not yet cleared (oldest first, each with its key and size), its
one report out (or the quarantined one), and its diagnostics. A write goes to `<name>.json.tmp` (O_NOFOLLOW, 0600),
written whole (`_write_all`), file-synced (F_FULLFSYNC where taken), renamed over `<name>.json`, then the directory is
synced. A session with nothing left has its file removed (then the directory synced). As shimjournal: the private
0700 directory checked (never repaired), its parent made 0700 and synced once per process, the same full-write and
sync helpers, `.DS_Store` ignored. Where it differs, and why: (1) a record is REPLACED atomically, not created
exclusively, because a session's record changes (retry state, clearing); (2) a `<name>.json.tmp` is a write that
never committed (the rename that commits it did not happen): torn, removed at restore and counted; any `<name>.json`
that cannot be read or validated is damage to COMMITTED state: that session alone is blocked (`SessionBlocked` on
commit, listed by `view` with its file name and the failure's kind), its file left for a person, and every other
session restored (shimjournal closes the whole node, which here would let one bad file stop every session's
reports: J4); (3) other stray names are counted and left alone. An unsafe directory: `JournalUnreadable` at open.

**Publication (J1; Sol's item 1).** `commit(sid, [(incarnation, publication sequence, event)])`. The key is
(producer epoch, incarnation, publication sequence); the epoch is 128 random bits drawn at every open, apart from
every epoch restored, because the host's incarnations (`_gens`) and `_pub_seq` start at 1 every boot. It returns only
after the file and directory syncs returned; a failure before the rename changes nothing (the source keeps the
event); a failure after it (the directory sync) raises too and the sync is owed: the session is not offered to the
sender until a later write, a repeated commit or `repair()` has paid it (review finding 5: `claim` does no I/O, and
the keys are known as soon as the state is installed). A key already committed by this process (pending, or cleared
since: the last COMMITTED_MEMORY keys) is not stored again (`False`): a repeated source handoff is a no-op that still
returns only once durable.

**Reports (J2; Sol's items 3, 4).** `claim(limit, status_due, takes_ids)` gives at most `limit` ready sessions one
claim each, round robin from the one after the session served last; a claimed session is not offered again until
its claim's own `record` or `release` (review finding 3: never by age, since its send may still be under way; a
restart ends every claim). `claim` and `next_due` share one readiness rule (`_due_at`; review round 2, finding 5).
A claim with an outstanding report is that report's exact bytes, sent only as `resend(claim)` returns them;
otherwise the session's oldest events (at most BATCH_EVENTS_MAX and REPORT_MAX_BYTES less REPORT_SLACK_BYTES), or
none for a status-only report the caller asked for. `begin(claim, body)` adds a fresh UUID as `report_id`, serialises
once, persists the bytes, `seq`, event keys and retry state (first send, tries, next time, history, doubt, pending),
and only then returns them.

**Every send is reserved before it goes (review round 2, findings 1 and 2).** `begin` reserves the first send in its
own write, and `resend(claim)` reserves each later one in a write that returns before the bytes are handed out: the
try is counted and the backoff set at the reservation, and a send still unresolved from before (`pending`) is
written down as doubt. So a timeout whose outcome could not be written still blocks a new id with no restart, and a
send whose claim is only released still costs its try and its wait: the limits hold on every path. `resend` checks
the limits again (a report whose age passed since its claim is quarantined, not sent). `record` resolves the
reservation; a restart turns an unresolved one into doubt, exactly. `release` takes the session's write lock, so it
waits for a decision being made durable and then finds its claim ended; `release(maybe_sent=False)` gives the
reservation back (written; if that write fails, the reservation stands).

**One send per claim, and its handle (review round 3, finding 1).** A claim records the one send it reserved; a
second `resend` (or a `begin`) on it is refused. Only the handle `begin` or `resend` returned completes that send
(`record`) or gives it back (`release(..., maybe_sent=False)`): the attempt a Claim shows carries no send token (it is
for reading), so it records nothing, and neither it nor the Claim can refund a send an earlier claim left unresolved.
**Its deadline (round 3, finding 2).** Every send handle carries `send_by`, the report's first send plus
RETRY_FOR_SECONDS: the caller checks it immediately before its POST (past it: `release` the handle unsent, and the
report is never offered again). A reservation whose write stalls past it hands out nothing (`begin` and `resend`
return None and the claim ends). The hub keeps a receipt 48 hours, so a POST begun before `send_by` that is still in
flight has a day's margin. A
body with `held` (checkpoints keep their path) is refused, and so is one whose events are not the claim's, position
by position, with at most `answered`, `restarted_by` or `steer` left out (review finding 4). Every resend is those
bytes. `takes_ids` False (the hub's listing no longer names report ids): nothing is claimed, so a keyed report is
never resent without its id. A report past its limits (24 hours from its first send, or RETRY_TRIES_MAX tries) is
never handed out again, whatever happened since (review finding 2).

**Outcomes (J3; Sol's item 3).** `record(attempt, status, answer, fallback=, rolled_back=)`, durable before it
returns:

| the hub's answer | decision |
|---|---|
| 2xx with a valid receipt for this report: `applied`, `stale` naming this session | CLEARED; `answer` passed on |
| 2xx, `replayed` with `receipt.outcome` applied/stale | CLEARED; `answer` None (no state, no steer authority); `contact` True |
| either, with `ignored` / `receipt.ignored` items that each name one of the report's own events | the items kept as a diagnostic IN THE CLEARING WRITE |
| no answer, 408, 429, 5xx, other statuses, a 2xx without a valid receipt (another session, an ignored item that is not the hub's or not this report's, any field of the wrong JSON type: checked before it is compared, never raising; review round 2, finding 3) | RETRY: same bytes, jittered (0.75-1 of 2, 4, ... capped at 60 s, never under 2 s) |
| any but a valid receipt, past 24 h from the first send or RETRY_TRIES_MAX (2000) tries | QUARANTINED |
| 409 | QUARANTINED |
| 400, 404, 422 and `rolled_back` (the caller's word) | PAUSED: nothing changes, no try spent |
| 400, 404, 422 and a `fallback` body, no send of this id in doubt | FALLBACK: a NEW id persisted for it, same events and `seq`, same retry age |
| 400, 404, 422 otherwise (a send of this id may have committed, or no rung) | QUARANTINED |

A send's outcome other than 400, 404, 409, 422 or 429 (which the hub gives before applying anything) leaves the
attempt in DOUBT, persisted and never cleared; so does a send that was reserved and never resolved, found at the next
reservation or at a restart. An id in doubt never gets a fallback rung (review finding 1). A valid receipt is taken
whenever it comes, even past the limits.

A report out keeps its session's later events behind it, through retries, quarantine and restarts (FIFO); a
quarantined one holds them until a person calls `discard(sid, report_id)`, which gives it up and records that as a
diagnostic. A session's failure never delays another's claim; `next_due()` says when the next claim is due.

**Bounds, and what happens at each (J1, J5; Sol's item 5).** EVENT_MAX_BYTES (768 KiB) holds every event the hub
takes as ASCII JSON (review finding 7: a 64 KiB reply at up to six bytes per byte is 384 KiB; with the detail, meta,
tool names and a steer extension under 640 KiB). An event over it, which the hub would refuse whole, is never refused
for its size: it is stored with its outcome fields, its reply cut with a note, its meta and steer left out, and a
diagnostic (`outcome` "cut") in the same write. A session over SESSION_EVENTS_MAX (1000) events or
SESSION_EVENT_BYTES_MAX (4 MiB), or the node over TOTAL_EVENT_BYTES_MAX (32 MiB): `JournalFull`, nothing of that
commit stored, everything accepted kept and still sent; a restart at capacity restores it all and still refuses.
SESSIONS_MAX (256) files: a new session reserves its slot under the state lock for the length of its first write
(review finding 6), else takes the place of the session holding diagnostics only whose last one is oldest (never one
with work, never by waiting for its lock), else `JournalFull`. A write that fails before its rename removes its
temporary file; if it cannot, that name holds a slot until `repair` removes it (review round 2, finding 4), so failed
first writes never fill the directory past the cap. The write-lock registry holds an entry only while someone holds
or waits for it. Per session: DIAG_MAX (16) diagnostics of at most IGNORED_MAX (100) items, HISTORY_MAX (20)
outcomes in a report's history (older ones counted). One report is at most REPORT_MAX_BYTES (1 MiB). So the disk holds
at most about twice the event bound (a report repeats its events) plus 256 sessions' diagnostics.

**Restore (J6).** A new `Journal` over the same directory rebuilds exactly the pending events, each report out with its
bytes and retry state (in doubt if a send of it was reserved and never resolved), the quarantined ones with their
history, and the diagnostics; claims are not state. A temporary file found there is a write a dead process never
committed (a live one removes its own). A file
whose report is not its own bytes (its id, `seq` or number of events) or whose report does not cover its oldest events
is damage.

**The view (J5).** `view()`: per session the number of waiting events and their message numbers, its report out (id,
events, tries, first and next time, outcome history, quarantine reason and time), its diagnostics, plus damaged
files (name and failure kind), torn writes dropped, strays, totals and bounds. No event text, detail, meta, body
bytes, or exception text.

### Pins (tests/test_report_journal.py and tests/test_report_journal_static.py; real files in a temp directory)

J1: `test_a_commit_returns_only_after_the_file_and_the_directory_are_synced_and_a_restart_restores_it`,
`test_a_file_sync_failure_acknowledges_nothing_and_leaves_a_torn_write_that_restore_drops`,
`test_a_directory_sync_failure_after_the_rename_owes_the_sync_and_the_retry_pays_it`,
`test_a_decision_whose_directory_sync_failed_is_offered_once_repair_has_paid_it`,
`test_a_repeated_source_handoff_stores_nothing_twice_even_after_the_event_was_cleared`,
`test_the_epoch_is_new_at_every_open_so_a_restarted_hosts_numbers_never_collide`. J2:
`test_a_report_is_persisted_before_it_is_sent_and_every_resend_is_byte_identical`,
`test_a_fallback_needs_a_definitive_refusal_and_gets_a_new_persisted_id`,
`test_begin_refuses_a_checkpoint_an_id_or_other_events`. J3:
`test_applied_and_stale_clear_with_the_answer_and_a_replay_clears_without_it`,
`test_ignored_items_are_kept_with_the_clearing_in_one_write_and_a_replays_too`,
`test_an_answer_without_a_valid_matching_receipt_never_clears`,
`test_the_backoff_is_jittered_doubles_from_2_to_60_seconds_and_ends_in_quarantine_after_24_hours`,
`test_the_retry_count_bounds_a_clock_that_was_set_back`,
`test_a_409_is_quarantined_and_a_422_from_a_rolled_back_hub_pauses_without_a_legacy_resend`. J4:
`test_ready_sessions_take_turns_with_a_bounded_number_of_claims_and_one_report_each`,
`test_one_sessions_failures_never_delay_a_sibling_and_its_order_holds_behind_them`,
`test_next_due_says_when_and_a_report_in_backoff_never_holds_another`,
`test_a_status_only_report_is_claimed_only_when_asked_and_goes_like_any_other`,
`test_a_claim_offers_no_more_events_than_one_report_may_carry`,
`test_a_slow_sync_holds_only_its_own_session_and_the_view_and_claims_stay_live` (a watchdog's stand-in thread). J5,
J6: `test_at_capacity_admission_is_refused_explicitly_and_accepted_work_is_kept_across_a_restart`,
`test_the_session_bound_evicts_only_diagnostics_never_work`,
`test_damage_to_committed_state_blocks_only_that_session_and_a_healthy_sibling_goes_on`,
`test_a_file_whose_attempt_is_not_its_own_bytes_is_damage`,
`test_files_are_private_and_no_payload_or_exception_text_reaches_the_view`, `test_an_unsafe_directory_is_refused_whole`,
`test_a_restart_rebuilds_exactly_the_pending_and_quarantined_state`. J7:
`test_no_file_under_agent_comms_imports_the_report_journal`, `test_the_module_logs_and_prints_nothing`.

Sol's review of c40f8b2: finding 1, `test_no_new_id_once_a_send_of_the_report_may_have_committed` (no answer, a 503,
a 2xx without its receipt, an abandoned send, a restart; the earlier expectation of a fallback after a 503 reversed)
and `test_a_send_released_unsent_keeps_the_fallback_open`; finding 2,
`test_a_report_past_its_age_is_never_sent_again_and_an_answer_already_under_way_is_still_taken` (offline for days,
paused by a rollback, a fallback past its age); finding 3,
`test_a_stalled_decision_keeps_its_session_claimed_until_it_is_durable` and
`test_a_late_completion_from_an_earlier_claim_changes_nothing`; finding 4,
`test_a_report_carries_exactly_its_events_in_order_with_only_compatibility_fields_left_out`; finding 5,
`test_a_publication_whose_directory_sync_failed_is_never_stored_twice_once_repaired_and_sent` and
`test_a_stalled_repair_never_holds_a_ready_siblings_claim`; finding 6,
`test_concurrent_first_writes_at_the_cap_take_one_slot_and_the_lock_registry_stays_bounded`; finding 7,
`test_every_reply_the_hub_takes_is_admitted_whole_and_sent` (60 KiB of emoji, 64 KiB of control characters, accents)
and `test_an_event_larger_than_any_the_hub_takes_keeps_its_outcome_and_says_so`; finding 8,
`test_a_receipt_clears_only_when_its_shape_session_and_ignored_items_match_the_report`.

Sol's review of 27acdfd (round 2): finding 1,
`test_a_timeout_whose_outcome_write_failed_still_mints_no_new_id_without_a_restart` and
`test_a_report_whose_age_passes_between_its_claim_and_its_send_is_not_sent`; finding 2,
`test_a_release_waits_for_a_decision_being_made_durable` and
`test_releasing_possibly_sent_reports_spends_tries_and_waits_and_reaches_the_cap`; finding 3,
`test_a_malformed_receipt_of_any_json_shape_is_retried_keeping_the_events_and_ending_the_claim`; finding 4,
`test_repeated_failed_first_writes_never_fill_the_directory_past_the_cap` (`[works]`, `[fails]`: the removal fails
too, and `repair` clears it later); finding 5, `test_next_due_and_claim_agree_for_a_status_only_report_of_a_session_holding_diagnostics`.
Six earlier pins now wait out the backoff a reserved send set before the report is offered again (after a release,
a `begin` whose write failed after its rename, or a restart), and count the reserved try.

Sol's review of 24f89af (round 3): finding 1, `test_a_claim_reserves_one_send_and_only_its_handle_completes_or_refunds_it`
(a duplicate `resend`, a `begin` after it, `record` and `release` of the attempt a Claim shows) and
`test_an_unresolved_send_of_an_earlier_claim_is_never_refunded_by_a_later_one` (by the later Claim and by the attempt
it shows); finding 2, `test_a_send_handle_carries_its_deadline_and_a_sync_that_crosses_it_hands_out_nothing`. The
rotation pin's release now passes the claim's token (it had passed the claim's record, which released nothing).

### Mutation rows

Forty-four at first (HP: `D2a P1 the digest is total over a lone surrogate`, run against
tests/test_delivery_d2a_part0.py; RJ: forty-three, run against the two journal test files). After Sol's review:
sixty-seven (RJ sixty-six: twenty-five new, `D2a R1` to `D2a R8`, one per decision; ten retargeted to moved anchors;
two retired with the behaviour they named, `D2a J4 an abandoned claim is taken again` and `D2a J4 the next claim pays
an owed sync`). After its round 2: eighty (RJ seventy-nine: fourteen new, `D2a S1` to `D2a S5`; fourteen retargeted,
among them the slow-sync row, whose mutant now holds the state lock across the file sync alone, since wrapping the
whole write would deadlock now that a write takes that lock itself; one retired, `D2a R1 a released send is in doubt`,
the reservation doing it now; and the receipt's outcome type check dropped with its row, which survived because a
tuple membership test never hashes). After its round 3: eighty-six (RJ eighty-five: six new, `D2a T1` and `D2a T2`;
four retargeted). Each re-applied and caught before each hand-back: the RJ rows by a scratch
harness that swapped each row's exact text into the loaded module and ran the two files in-process (not committed),
the HP row by hand.

### What D2b must do to wire it (node_sessions.py; Sol's items 1-4)

1. **Open and restore first.** When the switch is on, `journal_for(log_dir, clock=time.time)` in `SessionRunner`'s
   start-up, before `recover()` and before any listing is reconciled (a reconciliation may synthesise LOST, and the
   restored reports must already be ahead of it). `JournalUnreadable`: the switch stays off for this process, with one
   WARNING (its reason only).
2. **Publication, in `_put`/`_add`.** An ordinary terminal event (every kind but `held`) is staged under the runner
   lock as today, then committed OUTSIDE every lock the watchdog needs: `journal.commit(sid, [(e.ident[1],
   e.ident[2], item)])`, `item` as `_event` builds it (before `_for_hub`). Then, under the lock again, the session's
   incarnation is checked (`host.sessions[sid].gen == e.ident[1]`) and only then is the source acknowledged
   (`host.ack(e)`, or the watched list's pop). Until the commit returns, that session is fenced: no next turn
   admitted, no saved settlement finalised, the source never forgotten (`_on_event` clears `in_flight` before
   publication, so an outbox-only hook is not enough). A repeated handoff gets `False` and is acknowledged.
   `JournalFull` / `SessionBlocked` / OSError: the event stays in its source, the session stays fenced, and the state
   is shown (view; one WARNING, no payload).
3. **Watchdog lanes.** The watchdog keeps publishing to memory only (`watched`, `watched_steer`) and never waits for
   the journal. `_deliver` drains its lanes in main's order (the A1 promotion of an earlier same-incarnation watched
   event before `ended`, the pre- and post-reconciliation lanes) into step 2. A crash before a watchdog-only event is
   committed is recovered as LOST, as on main (a limit, not a regression).
4. **Sending, replacing `_post_pending` when on.** `journal.claim(K, status_due=[sid for sid, st in status.items()
   if reported.get(sid) != st], takes_ids="report_id" in hub_features and features_known)`. For a claim without a
   report: the body as `_post_pending` builds it today (`_for_hub`, status, tree, modes, `seq=_stamp()`), then
   `attempt = journal.begin(claim, body)`; for a claim with its report out, `attempt = journal.resend(claim)` (None:
   past its limits, nothing to send). Only an attempt `begin` or `resend` returned is sent (each reserved its send
   first; one per claim), and only if `clock() < attempt.send_by` immediately before the POST (else
   `release(attempt, maybe_sent=False)`). That same handle is what `record` and `release` take. POST `attempt.data`
   with `content=` and `Content-Type: application/json`,
   its own timeout. Then `journal.record(attempt, status_or_None, answer)`; on a 400/422 pass the next rung of
   `_rungs(json.loads(attempt.data) minus report_id)` as `fallback=` (the journal mints its id only if no send of the
   report may have committed), or `rolled_back=True` when the listing no longer names report ids. Every claim ends
   in `record` or `release` in a `finally` (it is never taken back by age); `release(attempt, maybe_sent=False)` only
   when no byte of it left. CLEARED with an `answer`: `_ack_report(sid, sent, answer)` and the status bookkeeping;
   `contact` only (a replay): renew the contact, nothing else (no `_ack_report`: no steer authority). Sending never
   holds up the listing: claims are bounded and do no I/O, sends have their own timeout, and `journal.next_due()`
   tells the loop when to come back. A 409 or 429 touches only its session. `journal.repair()` runs off the send path
   (each pass, or on its own thread) to pay a directory sync a failed write owes.
5. **Untouched.** `held` checkpoints (`_checkpoint`, `_post_checkpoints`), and the switch-off path (main's).
6. **Shutdown.** The final flush claims what is due; whatever is not cleared stays in the journal, in order, for the
   next start. **Status.** `journal.view()` into the node's status for a person.

### Not proven here, or done differently

- The module is not wired: the watchdog pin uses a stand-in thread and lock; that the real watchdog's deadlines stay
  live is D2b's to pin. Power-loss durability (F_FULLFSYNC) is read, not run; one node process per directory is
  assumed (the write locks are in-process).
- A 2xx without a matching receipt is retried, not paused: whether the hub rolled back is the caller's judgement
  (`rolled_back`, from the listing's features), as is the compatibility ladder (`fallback`).
- Idempotency after clearing covers the last COMMITTED_MEMORY (65536) keys of this process; a source's repeat comes
  right after its commit, so this is far more than needed.
- A wall clock set back cannot make retries unbounded (RETRY_TRIES_MAX), but it lengthens the 24 hours. A report past
  its limits is shown quarantined (by `view`, and `discard` takes it) without a write of its own: the limit is
  computed from the persisted first send and tries.
- Doubt is conservative where it must be: a reserved send that was never resolved is in doubt, even if its bytes never
  left (a `begin` or `resend` whose caller then crashed or released without `maybe_sent=False`), so a later
  400/404/422 quarantines instead of trying a rung. A person sees it and may discard it. Each send costs two writes
  (its reservation and its outcome).
- A claim abandoned by a caller that never ends it blocks its session until a restart (by design: its send may still
  be under way). D2b ends every claim in a `finally`.

## Delivery D2b: the node sends its reports through the journal, behind a switch that is off by default

### Part 0: the journal's follow-ups (D2a's independent review, the Codex review bot)

**F1, forgetting (Sol's plan check, item 3).** `forget(sid, UNKNOWN_SESSION)` drops a session's work only on
authoritative evidence that delivery can no longer proceed: its report quarantined because the hub answered 404 (the
hub does not know the session, so it keeps no receipt for it either). Never on a listing's omission: listings omit
ended sessions, and the hub still takes their ends, worktree removals and replays of earlier commits. Refused while
the session is claimed (taken under its write lock: serialised with the sender and with publication). What a person
keeps: one diagnostic (`outcome` "forgotten") naming the report and, for every event dropped, its kind and message
number, with the disposition; the session then holds diagnostics only, evictable at the cap (counted in `view`). No
automatic eviction of stopped work (refused or expired): that would not keep expired work intact (item 1); at
SESSIONS_MAX the journal refuses admission, explicitly and visibly, until a person discards. An open question for
the owner, with F2's.

**F2, the 24-hour limit (Sol's plan check, item 1, binding over the brief).** The automatic send cutoff stays: a
report is not sent again 24 hours after its first send. The hub keeps a receipt 48 hours (hosted.REPORT_RECEIPT_
SECONDS); after that the same id and bytes are a NEW report there: its settled-message guards drop a second result
for a turn already settled (an ignored item, no second result row), but an old `approval_requested` report is applied
again and can overwrite a session's denials. Retention is apart from retry: an expired report is shown as `expired`
(with its time), not as `quarantined`, and is kept whole (its events, bytes and history) until a person discards it;
a report whose next send would fall past its deadline is never due. The try count (RETRY_TRIES_MAX, 2000) stays as a
bound: at the capped backoff (waits of 45 to 60 s once capped) at most about 1,925 sends fit in 24 hours, so the count
cannot stop a report during an ordinary outage (a weekend offline stops it by age, pinned); it bounds only a wall
clock set back. NOT BUILT: a setting that keeps retrying past 24 hours. Item 1: it changes the delivery guarantee and
needs the owner's explicit decision first (the brief's recommendation was one such setting, default no age stop).

**F3, opening never fails on one entry.** A leftover temporary entry that cannot be unlinked holds a slot until
`repair()` removes it; a failed directory sync after restore's removals is owed and paid by `repair()`. `view()`
shows both (`temporary_left`, `sync_owed`); every session is restored. A listing of the directory that fails is still
`JournalUnreadable` (the journal cannot be used at all).

**F4, validation at restore (the Codex review bot on #136).** Every attempt key (none filtered, no more than the
events), every history entry and every diagnostic (its fields and items, as `view` reads them) is checked when a
file is restored: a malformed part marks only its own session damaged, and `view()` never raises for the others.

**F5.** An event that is not serialisable is a ValueError (the commit contract's one error), nothing stored.
`next_due(takes_ids=False)` says nothing is due, as `claim` refuses everything then. `view()` counts the diagnostics
eviction dropped (`diagnostics_evicted`). `begin` may return None (annotation and docstring). A restored file owned by
another user is damage; one open to its group or to others is made 0600 again before it is read.

Pins (tests/test_report_journal_d2b.py): F1 `test_a_session_the_hub_does_not_know_is_forgotten_keeping_what_was_dropped_for_a_person`,
`test_nothing_is_forgotten_without_the_hubs_404` (waiting, refused for 409, expired, claimed, unknown); F2
`test_an_outage_stops_automatic_sending_at_24_hours_by_age_never_by_the_try_count`; F3
`test_an_entry_that_cannot_be_removed_or_a_failed_sync_at_restore_never_fails_the_open`; F4
`test_a_malformed_part_of_a_file_damages_only_its_session_and_the_view_never_raises` (six damages); F5
`test_an_event_that_is_not_json_is_a_value_error_and_nothing_is_stored`,
`test_next_due_says_nothing_is_due_while_the_hub_takes_no_ids`, `test_the_view_counts_the_diagnostics_eviction_dropped`,
`test_a_restored_file_open_to_others_is_made_private_again`. Three D2a pins (tests/test_report_journal.py) now read
`expired` where expiry was shown as `quarantined`.

### The switch

`[dispatch.sessions] report_journal`, default `false`, read when the session runner starts (a change needs a node
restart, as `claude_steer`). Off: `SessionRunner.delivery` is None and every function touched below takes main's
own lines; report_delivery and report_journal are never imported (a fresh interpreter, pinned), no journal directory
is made and no report carries an id. Pinned against main itself: tests/golden_d2b_switch_off.py's scripted run (a
turn, a turn in flight at a node restart, its LOST, a third turn, a close), recorded on an untouched checkout of
88c8156 with its own agent_comms imported (tests/fixtures/d2b_switch_off_main.json), equals this branch's run request
for request (method, path, query, body), answer for answer and stored row for row. An unusable journal (an unsafe
directory) stops the runner at start with its reason: never a silent switch to main's sending (Sol's item 5).

### What changed in node_sessions.py and session_host.py

session_host.py: `_save_state` only (Sol's third review, finding 1): with the switch on the runner sets the host's
`unsettled` hook, and the state file keeps the `turn` of an end not yet durable (also once its process stopped); with
it off no hook is set and the file is main's. Its outbox already keeps each event until the runner acknowledges it,
and its `turn_gate` is asked before every write of a turn (its inbox inside `tick` included): the fence below lives in
the gate the runner already gives it. node_sessions.py, each a guard that takes main's path when the switch is off:
- `__init__`: the switch, read once; the Delivery made (and the journal opened and restored) there.
- `_add`, `_deliver`, `_flush`: to report_delivery when on (one line each).
- `_turn_allowed`: the fence (one line).
- `_hand_over`: a fenced session's next message is neither handed over nor recorded as handed (two lines; Sol's
  review, finding 1).
- `_after_tick`: an ended session with staged events is not forgotten yet (two lines).
- `_reconcile_listing`: the purge of `pending` for dropped sessions only when off (one line).
- `active`: what is staged, not the journal's mirror; and a session the journal holds for a person keeps no short
  cadence (`journal.blocked`).
- `start`: the publishers, report workers and status thread, before the loop thread (second review, finding 2).

### W1: restore first

The journal is opened in `SessionRunner.__init__` and every event it holds goes into `pending`, which with the switch
on is the in-memory MIRROR of the journal (and of what is staged for it), session by session in order. That is before
`recover()` and before any listing is reconciled, so main's own checks on `pending` see what is durable: the
reconciliation's LOST detection (a turn whose end is durable is never reported LOST), a cancel, an `ended`, a
checkpoint waiting behind its session's earlier reports. Pinned by a node killed after the terminal commit and before
the send (no LOST, one turn) and by an end that never became durable (main's LOST recovery, kept).

### W2: publication, and the fence (Sol's items 1 and 2)

`_deliver` (report_delivery `deliver`) walks main's sources in main's order on copies: the host's outbox, the
watchdog's `watched_steer`, and `watched` once the listing is reconciled, with the A1 promotion of an earlier
same-incarnation watched event before an `ended`. Each event is put (`_put`, by its identity), staged with its key
(the host's incarnation and publication sequence, or a runner sequence for an event the runner made), and LEFT in its
source. Publisher threads (PUBLISHERS = 4; inline `publish` only for a node driven pass by pass and for shutdown's
last pass), outside the runner lock, commit each session's staged events (file and directory synced) as a unit of
its own, one commit per session at a time, then under the lock acknowledge each committed event's source by its
identity; they also pay the journal's owed syncs (`repair`). The loop's flush only wakes them (Sol's review, finding
2). The fence: the host's turn gate refuses a
session's next turn while an end of its current incarnation is still in a source or staged, so the host never writes
it, also from its own inbox in the very `tick` that published the end (pinned). A commit that fails (disk, damage,
JournalFull) leaves the event in its source and the session fenced, is said once with its type, and holds no other
session and never the listing (the loop's flush reports no hub failure: fixed when the disk-failure pin found it). An
ended session is not forgotten (its outbox purged) while it has staged events. The watchdog never touches the
journal: it publishes to memory, takes the runner lock only, and the lock is never held across a commit; pinned with
the REAL watchdog thread meeting a sibling's self-stop while a terminal commit is stuck in its sync with that session's
next message queued. A crash before a watchdog-only event is committed keeps main's LOST recovery.

### W4, W5: sending (Sol's item 4)

Worker threads (SEND_WORKERS = 4) claim from the journal: one report in flight per session, the body built as main's
`_post_pending` builds it (events as this hub takes them, a new stamp, the status) and the id added by the journal;
the exact stored bytes are POSTed with SEND_TIMEOUT (30 s). `pass_once` never waits on a POST: its flush only
publishes and wakes the workers. Each POST is preceded, immediately, by its deadline (`send_by`), the hub's capability
(a listing naming `report_id`) and the stop. Only while a listing has said what the hub takes. Answers:
- applied or stale: an acknowledgement as on main (`_ack_report`, the status it carried taken as reported), contact
  renewed from the request's send time; the mirror loses the events taken;
- replayed: contact renewed from the request's send time and nothing else (no acknowledgement, no status, no steer
  authority);
- 422: first the hub is asked again what it takes (a fresh listing; the report waits, no try spent, its session held
  back from every claim until a NEWER listing is applied, its siblings not); a hub rolled back
  to one without ids says so there, and then nothing keyed is sent (never resent without its id); refused again under
  a newer listing that still names ids: the next compatibility rung under a new id (only if no send may have
  committed: the journal's doubt), else quarantined;
- 400: the next rung, else quarantined; 409: quarantined; the hub's own 404 (`report_session_unknown`, below):
  quarantined and the session forgotten on that evidence (Part 0, F1), its status then counted as reported, as main
  does on a 404; any other 404 (a proxy's, a route's, a generic `not_found`) is no evidence: retried with backoff;
- 429, 5xx, no answer: the journal's per-session backoff. One session's failures never delay another's report or the
  listing (pinned for 429, 500, 503, unreachable, 409, a refusal at commit).
A session held for a person (refused, expired, damaged) keeps no short cadence.

### W6: checkpoints, shutdown, status

`held` checkpoints keep their own path and their sender thread, released only when nothing of their session is
pending (the mirror), as main's `_flush` does. Shutdown: its last publish and send pass runs on a thread of its own
and is waited for at most FINAL_SECONDS (10 s): a wedged sync or hub never holds it (pinned with both); what is durable
stays in the journal, in order, for the next start (pinned); what was not made durable keeps main's LOST recovery. The
journal's `view()` is written, when it changes, to `report-journal-status.json` in the node's log directory (private,
written whole); a quarantine, an expiry and a damaged file are each said once, with no payload.

### Sol's review of 3b47f47: six blockers, each verified and fixed

1. The hand-over could record the next message as handed while the last end was not durable (a crash then reported
   it LOST, never written). `_hand_over` now skips a fenced session, as the host's write gate does. The host clearing
   `in_flight` and saving its state before the commit needs no change: LOST is decided from `handed` (saved before a
   write, never lowered) and the durable journal, not from the host's state file; pinned by a crash during a failing
   commit with message 2 queued (turn 1 LOST, message 2 written by the next process, never LOST).
2. `pass_once` committed inline, session after session, before the listing: a stalled sync for A held B and the
   listing. Now the publisher threads (W2 above); pinned with A's write stuck: every pass under a second, B delivered,
   B's next message written, A fenced, then A delivered once its write returns.
3. A report's completion (the runner's acknowledgement, `reported`, `sent`) ran after its claim was released: an
   older completion could land after a newer one. Each session's sends now complete in order (`_guard`, held from
   claim to the runner's updates); pinned with the first completion stalled after its durable receipt.
4. Concurrent workers took stamps and wrote the stamp and status files through fixed temporary paths at once. Stamps
   (`stamp`) and status writes are each serialized by a lock of their own, never a watchdog lock; pinned with eight
   threads (distinct stamps, the highest saved; no failed status write).
5. A first 422 left its report at once claimable (its try refunded): it could be POSTed again and again while the
   listing stalled. Its session is held back (`waiting`, the journal's `claim`/`next_due` `skip`) until a newer
   listing is applied; pinned with five worker passes and no listing (one POST, B delivered).
6. Any 404 forgot the session's durable work. The hub now says `report_session_unknown` (hosted.py,
   `ReportSessionUnknown`, a NotFound) for a KEYED report of a session it does not host for this node (an unkeyed one
   keeps main's `not_found`); only that code is evidence. Any other 404 is recorded as a transient failure
   (`record(..., transient=True)`: backoff, never a quarantine); pinned for a bare proxy page, a generic `not_found`
   and a framework's route 404, then the hub back (delivered once).

### Sol's third review (53fd292): both fixed

1. The host still saved `turn` None as a turn ended, before its end was durable; `recover` reads that `turn` to
   raise `handed` when the runner's own record is missing (unreadable) or behind. My second-round answer assumed
   `handed` intact: wrong. Now, with the switch on, the runner's `unsettled` hook (report_delivery) names, per
   session, the latest message whose end the host published and is not yet committed (its outbox, a watchdog lane,
   or staged from those, never an end the runner made itself, such as a cancel's), remembered until that commit so a
   save made while the host has its outbox set aside keeps it too; the host's `_save_state` keeps it as the
   session's `turn`, also once its process stopped. Nothing waits on it: stop and release are untouched. Pinned with
   nothing reaching the hub and the handed record missing, and behind (message 1 LOST, never written a second time:
   without the fix it is written again), and the evidence let go once the end is durable.
2. The report workers POST while the loop's fetch is out: a listing built before the hub took an end could be
   reconciled after the runner's queue lost it, and its synthetic LOST made. The same fault, checked in the
   neighbouring makers that read the queue: a cancelled queued message's end (made again), and a session's `ended`
   (made again for a session `ending`). The delivery now remembers each end the hub took (a turn's by its message,
   a session's `ended`) with when its answer came (`taken`, recorded in the same hold of the lock that clears the
   queue), until a listing fetched after that is in (pruned every pass); the three makers ask `took` (node_sessions.py
   `_reconcile_listing`, three guards). Pinned with a listing captured before the POST and applied after the queue
   was cleared, for a turn's LOST and for `ended`; the cancel's guard is the same check, not pinned on its own. Also
   checked and not affected: the checkpoint release (reads the queue, no listing), main's own POST path (switch off),
   `_steer_listed` (judges by the fetch's own acknowledgement snapshot, R3-03).

### Sol's second review (612f9dd): three fixed, one answered (reversed in the third review)

1. Answered, not changed: the host's saved `turn` was argued to be no recovery evidence, since `handed` is never
   below it. The third review showed `recover` uses it exactly when `handed` is missing or behind: fixed there.
2. `SessionRunner.start` started the loop before the publishers existed: its first pass could publish and repair
   inline and stall on restored sync debt before its listing. The delivery threads now start first, as the
   checkpoint sender does (node_sessions.py `start`, a line moved); pinned with the real threads, a stuck repair and a
   slow starting thread.
3. After the hub's own 404, the runner's queue lost every event of the session, staged ones too, so an event
   committed after the forget was durable and out of view. `journal.forget` now returns how many events it dropped
   (None: refused); the queue loses exactly those, the session's oldest (`_cleared`). Pinned with an event staged
   while the 404'd report was on its way.
4. Every sender wrote the status file under one lock: one stuck write parked every sender. With the threads running
   a status thread of its own writes it and the senders only wake it; shutdown's last pass writes it only if no
   write is under way. Pinned with the write stuck: a healthy report delivered, the shutdown not waiting on it.

### Pins (real hub, real node, fresh temp directories)

tests/test_delivery_d2b_review.py (the third review):
`test_with_the_handed_record_missing_or_behind_the_hosts_state_still_makes_the_turn_lost` (2 cases);
`test_once_the_end_is_durable_the_hosts_state_lets_the_turn_go`;
`test_a_listing_fetched_before_the_end_was_taken_makes_no_lost`;
`test_a_listing_fetched_before_the_sessions_ended_was_taken_makes_no_second_ended`.
(the second review):
`test_the_hosts_saved_state_on_either_side_of_the_commit` (2 cases; now: `turn` kept by the save before the commit);
`test_at_startup_a_stalled_repair_never_holds_the_first_listing`;
`test_a_forget_on_the_hubs_404_drops_from_the_queue_only_what_it_forgot`;
`test_a_stalled_status_write_parks_no_sender_nor_the_shutdown`.
tests/test_delivery_d2b_review.py (the review):
`test_a_crash_while_an_end_is_not_durable_with_the_next_message_queued_loses_only_that_turn`;
`test_a_stalled_commit_holds_neither_the_listing_nor_another_sessions_report`;
`test_an_older_completion_stalled_after_its_receipt_never_overwrites_a_newer_ones`;
`test_a_report_refused_422_waits_for_a_newer_listing_while_its_siblings_go_on`;
`test_a_404_that_is_not_the_hubs_word_forgets_nothing_and_the_report_goes_once_the_hub_is_back` (3 cases);
`test_the_hub_says_its_own_code_for_a_keyed_report_of_a_session_it_does_not_host`;
`test_concurrent_workers_take_distinct_stamps_and_the_saved_stamp_is_the_highest`;
`test_concurrent_status_writes_never_collide`. tests/test_report_journal_d2b.py adds
`test_a_refusal_the_caller_says_is_not_the_hubs_is_retried_never_quarantined`.
tests/test_delivery_d2b.py: `test_a_turn_goes_through_the_journal_and_its_report_carries_an_id`;
`test_a_stalled_terminal_commit_fences_its_queued_next_turn_and_the_real_watchdog_meets_its_deadline`;
`test_a_session_whose_reports_fail_for_a_while_is_retried_alone_and_delivered_once` (429, 500, 503, down);
`test_a_session_whose_report_is_refused_for_good_is_held_for_a_person_and_never_holds_another` (409, visible, idle);
`test_a_session_refused_at_its_commit_holds_no_other_session` (the poisoned session staged first, and second);
`test_an_ended_session_is_not_forgotten_before_its_end_is_durable`;
`test_a_session_the_hub_stops_listing_keeps_its_durable_work_in_the_queue`;
`test_a_hub_rolled_back_to_one_without_report_ids_pauses_keyed_reports_and_nothing_goes_without_its_id`;
`test_an_end_that_arrives_after_the_hub_settled_the_turn_lost_is_ignored_and_no_second_result`;
`test_a_replay_renews_contact_and_gives_no_steer_authority`;
`test_a_session_the_hub_answers_404_is_forgotten_with_what_it_held_kept_for_a_person`;
`test_a_session_the_listing_omits_keeps_its_durable_end_and_the_restart_replays_it` (Sol's item 3);
`test_shutdown_with_unsent_work_leaves_it_in_the_journal_and_the_next_start_sends_it_once`;
`test_shutdown_completes_with_a_wedged_sender_and_a_wedged_sync`;
`test_a_disk_failure_at_the_commit_keeps_the_end_in_its_source_the_session_fenced_and_says_so`;
`test_the_host_never_writes_from_its_own_inbox_in_the_tick_that_published_the_end`;
`test_killed_after_the_terminal_commit_and_before_the_send_the_restart_sends_it_and_makes_no_lost`;
`test_killed_after_the_hub_committed_and_before_the_local_acknowledgement_the_resend_is_a_replay`;
`test_an_end_that_never_became_durable_keeps_mains_lost_recovery`. tests/test_delivery_d2b_tree.py:
`test_a_childs_end_committed_at_the_hub_then_replayed_is_one_result_for_its_parent`. tests/test_delivery_d2b_off.py:
`test_with_the_switch_off_every_request_answer_and_stored_row_is_mains`,
`test_with_the_switch_off_neither_module_is_imported_and_no_journal_is_made`,
`test_only_the_switch_imports_the_journal_path` (D2a's J7 pin, tests/test_report_journal_static.py, rewritten to
"only report_delivery imports the journal").

### Mutation rows

D2b adds RJB (15, the journal's Part 0, against tests/test_report_journal_d2b.py), RJD (2, against
tests/test_delivery_d2b.py), DD (1, the switch's default, against tests/test_delivery_d2b_off.py), ND (9, the runner's
hooks, against the switch-off and switch-on files) and DL (12, the delivery module, against the switch-on and tree
files); three D2a rows were retargeted where Part 0 moved their anchors. Re-applied before the hand-back: the 22 DD,
ND and DL rows by hand on disk, each key's files run with `-q -p no:cacheprovider -x`; every report_journal.py row
(RJ, RJB, RJD: 102) by the scratch harness, which writes each mutant to disk and into the loaded module and runs the
key's files with `-x` in-process (for report_journal.py that is the script's run: tests and report_delivery look its
names up at call time; for node_sessions.py it would not be, as node.py holds its own reference to SessionRunner,
hence those by hand). Two F4 rows survived first (older checks caught their pins' damages): their pins now use shapes
only F4's checks see.

Sol's review of 3b47f47 adds ten V rows (ND 1, DL 6, RJD 1, RJB 1, and HDB 1: hosted.py's own code, against the
review file) and retargets four whose anchors the fixes moved (D1 R1, D2a R3, the two D2b W2 commit rows); RJD, ND
and DL now also run tests/test_delivery_d2b_review.py. Re-applied: HDB and D1 R1 by hand on disk; every ND, DL, RJ,
RJB and RJD row (131) by a scratch harness (each mutant on disk and in the loaded module, the key's files with `-x`
in-process; for node_sessions.py the mutated SessionRunner's functions are grafted onto the class node.py holds),
after a control run of each key's files unmutated. One survived first, 'D2b W2 one sessions commit failure holds no
other': its pin passed whenever the healthy session happened to be staged first; it now runs both orders.

The second review adds five X rows (ND 'D2b X2 the publishers start before the session loop'; DL 'D2b X3 the mirror
loses only what the forget dropped', 'D2b X4 a sender only wakes the status thread', 'D2b X4 the shutdowns last pass
never waits on a status write'; RJB 'D2b X3 forget says how many events it dropped') and retargets two ('D2b W4 a 404
forgets the session', 'D2b V4 one status write at a time'). Re-applied by the same harness: every ND, DL, RJ, RJB
and RJD row (136), each caught, after the unmutated controls.

The third review adds a key SHB (session_host.py, against the review file) and seven Y rows: SHB 'D2b Y1 the host
keeps the turn of an end not yet durable'; DL 'D2b Y1 an end in the hosts outbox is evidence', 'D2b Y1 the evidence
goes once the end is durable', 'D2b Y2 an end the hub took is remembered', 'D2b Y2 a fresher listing lets the
evidence go'; ND 'D2b Y2 no LOST from a listing older than a taken end', 'D2b Y2 no second ended from a listing older
than a taken one'. Re-applied: SHB by hand on disk; every DL and ND row (37) and the RJD rows by the harness, after the
controls; each caught. The journal was not changed this round.

### The owner's decision: `report_retry` (2026-11-30)

Sol's plan check (item 1) kept the 24-hour cutoff until the owner decided. He decided, in his own chat, on
2026-11-30: "Keep retrying. Same behaviour as today. Cost: after the hub's 48-hour receipt window a late retry is
treated as new; a result is still stored only once, but an approval denial could be written twice." He accepted
that cost.

- The setting: `[dispatch.sessions] report_retry`, beside the switch, read when the node starts. `"keep"` (the
  default): a report still undelivered after 24 hours keeps being sent with the same id and the same bytes, at the
  capped backoff (RETRY_MAX_SECONDS), for as long as the node runs and across its restarts; it is never set aside for
  its age or for its number of tries (RETRY_TRIES_MAX follows the same setting). `"stop_after_24h"`: the behaviour as
  built before the decision (automatic sending stops 24 hours after the first send, or at the tries cap; the report
  stays whole and visible, and a person may discard it). A definitive refusal (409; 400, 404, 422 after the
  fallbacks) and a damaged file are handled the same under both.
- One place: the runner reads the key once and opens the journal with it (`Journal(retry=...)`); the journal alone
  decides what is due (`_due_at`), what is past its limits (`_expired`) and each send handle's deadline (`send_by`,
  infinite under keep), and the sender only checks what the journal gives it. `view()` names the value in force and,
  per report, `waiting_seconds` (since its first send), so a long outage is visible under either value.
- Restored under the other value: the value in force at restore rules. Under keep, a report set aside under
  stop_after_24h for its age or tries is sent again: an expiry computed at use time needs nothing, and one written as
  a quarantine (an answer, or a reservation, that came past the limits; or a past-limits 400, 404 or 422 that within
  its limits would have paused or taken its next rung) is marked `expiry` and lifted at restore, the lift made
  durable by the session's next write. A refusal's quarantine is never lifted. (Review of 1abae9d) Nor is a
  refusal ever recorded as set aside: under stop_after_24h a 400, 404 or 422 answered after the cutoff, with no rung
  to take and no rollback, is quarantined for itself (its reason the status, as within the limits), so the hub's own
  404 answered after the cutoff still reads "404" and the session's work is forgotten (it held a slot forever
  before). Pinned in the journal and with a real hub and node (a POST sent before the cutoff, its 404 after);
  rows 'D2b R3 a refusal past the limits is marked only where it would have paused or taken a rung' (retargeted to
  the new condition) and 'D2b R3 a pause or rung past the limits is marked as set aside' (new). Under stop_after_24h, a report older
  than 24 hours that keep was still sending stops at once, shown expired, kept whole.
- What the hub does with a retry later than its receipt window (hosted.REPORT_RECEIPT_SECONDS, 48 hours): its
  receipt is gone, so the report is treated as new and applied again. The settled-message guards drop a second
  result for a turn already settled (a result is still stored only once); an approval report can write its denials
  again. This is the cost the owner accepted; within 48 hours a retry is a replay as before.
- Pins (tests/test_report_retry.py): the setting and its default; keep past 24 hours and past the tries cap, same id
  and bytes, nothing quarantined or expired, `waiting_seconds`; refusals under both values and across a restore;
  damage under both; stop_after_24h's set-aside work sent again under keep, and only that (A by `resend`, B a
  rollback 422, not C's 400); keep's old work stopped under stop_after_24h; a real hub and node with the report route
  down for 32 hours: under keep delivered once when it is back, report 1 before turn 2's events, one result per
  message; under stop_after_24h nothing more sent, kept, visible. The D2a and D2b journal pins open the journal under
  stop_after_24h, the behaviour they were written for (tests/test_report_journal.py `opened`).
- Mutation rows: keys DDR (dispatch.py), DLR (report_delivery.py), RJR (report_journal.py), each against
  tests/test_report_retry.py: 'D2b R1 report_retry keeps retrying by default', 'D2b R1 report_retry takes its other
  value', 'D2b R1 the senders journal follows the nodes setting', 'D2b R2 the age and tries limits only under stop',
  'D2b R2 the deadline rule for what is due only under stop', 'D2b R2 no send deadline under keep', 'D2b R3 a retry
  past the limits is marked as set aside', 'D2b R3 a resend past the limits is marked as set aside', 'D2b R3 a refusal
  past the limits is marked only where it would have paused or taken a rung', 'D2b R4 restored under keep what was set
  aside sends again', 'D2b R4 a refusals quarantine is never lifted', 'D2b R4 a quarantine marked expiry is a valid
  one', 'D2b R5 view says how long a report has waited', 'D2b R5 view says the value in force'; eight D2a and D2b
  journal rows retargeted (their anchors now carry the setting). Each re-applied by hand on disk, caught.

### The independent review of 1bc377a, and the Codex review bot

1. (Blocker) The fence withdrew a turn being written: `fenced` was True for any staged `turn_ended` of the session,
   the runner's own included (a cancelled queued task's CANCELLED, a LOST), and the host asks its gate before every
   write of a turn. Now, precisely: the fence holds only the START of a new turn (nothing being written, nothing in
   flight), and only on an end the HOST published (in its outbox or a watchdog lane, of the current incarnation, or
   staged from one of those). An end the runner made never fences: no turn of this host ended in it, and a restart
   makes it again from `handed`. What each caller of the gate sees now:
   - session_host `_write_turns` before a new turn (4456: nothing being written or in flight): the fence, then the
     parent rule;
   - the same, before every later write of a turn being written (4490): the parent rule only, never the fence;
   - the steer gate (3030: a turn in flight): the parent rule only;
   - `_read_gates` at the decision point (2648): the next message, as at 4456; a staged one, as at 4490;
   - the runner's `_hand_over` (asks `fenced` directly): an idle session's next message waits for its last end, as
     before; with a turn in flight the next message may be handed (that turn started after its predecessor's end
     was durable).
   Pinned with the reviewer's reproduction (a turn written in pieces, a parent's cancel of a queued task behind it;
   switch off and on), a host-published end pending while a turn is written, a next turn starting in the pass that
   staged a runner-made end, and the steer into the turn in flight with a cancel staged in the same pass.
2. (Should) A new report's capability checks and its body now come from ONE snapshot of what the hub takes, taken
   before `begin` (main's `_takes` included); nothing is stored while it says no. Pinned with the window opened inside
   `journal.claim` and with a body built while the runner's fields are cleared.
3. (Nit) `_renew_contact`'s docstring: called from the report workers too; a lost update of its `max` can only bring
   the self-stop earlier.
4. (Nit, and the bot) The status a report carries is kept by SESSION, so a fallback rung's new id still finds it: an
   idle session whose report the hub refuses and takes as a rung sends it once, with no repeat cycle (pinned for 400
   and 422). The old id's 422 entry goes at the FALLBACK; the said-once memory is bounded (SAID_MAX) and a session's
   entries go when its report is cleared.
5. (Nit) An item `journal.commit` did not store (a repeat) leaves the runner's queue by its identity; pinned with a
   forced repeat. (Sol's review of 0876d81) Not when the False is the journal's copy of THAT item: a commit whose
   file was renamed into place and whose directory sync failed raises, and its retry pays the sync and stores
   nothing again (False). The cleanup removed the mirror's only copy then (a reconciliation made a synthetic LOST
   while the durable end waited; the hub's later receipt cleared a later event from the mirror). The Delivery now
   remembers the keys of a session's commits that raised (`_raised`, until one returns); a False for one of those
   keeps its entry, any other repeat still leaves. Pinned: the directory sync fails once, the retry, reconciliations
   before any send (no LOST), the turn then done once. Rows 'D2b Z5 a retried commits own key keeps its mirror entry'
   and 'D2b Z5 a commit that raised remembers its keys' (with Z4 re-applied), each caught by hand.
Rows (key DLF, report_delivery.py against tests/test_delivery_d2b_fence.py): 'D2b Z1 a turn being written or in
flight is never fenced', 'D2b Z1 an end the runner made never fences', 'D2b Z2 a new report is checked on its
snapshot before it is begun', 'D2b Z2 the events are built from the snapshot', 'D2b Z2 the modes are built from the
snapshot', 'D2b Z3 the carried status is the sessions', 'D2b Z3 a fallback lets its old ids entry go', 'D2b Z3 the
said-once memory is bounded', 'D2b Z3 a cleared report ends what was said of its session', 'D2b Z4 a repeat leaves the
mirror'. Each re-applied by hand, caught (the first only after the pin with a host-published end was added).

### Not proven here, or done differently

- Stopped work (refused, or set aside under stop_after_24h) holds its journal slot until a person discards it or the
  hub answers 404 for the session; at SESSIONS_MAX the journal refuses admission, visibly. Under keep nothing is set
  aside for age, so a long outage holds slots by its pending reports instead (shown with their waiting time).
- A node killed between a commit and its acknowledgement of the source is pinned by what a new process restores; a
  real process kill (SIGKILL of `board node`) is not run here. The end-to-end scripts were not run (environment).
- After a restart, a send that may have gone out waits its backoff before it goes again (the journal's reservation):
  up to a minute more than main, which resent at once without an id.
- Main's R5-05 rule (a plain retry accepted after a 422 forgets `steer` for that listing) is not repeated on the
  journal path: there what the hub takes comes from its listings only, and a 422 first asks for a fresh one.
- The capability check immediately before a POST is not pinned on its own (a listing that changes between a claim
  and its POST); the claim checks the same thing just before.

## Delivery end to end: the switch on

The step between the merged delivery line and turning `report_journal` on for a real node: real `board` processes,
the switch on, real kills, evidence from the hub's stored rows and the node's journal directory. The one product
change is the owner's decision on F1 (option A): a person's view and discard of a held report, below ("Held reports:
a person's view and discard"); agent_comms/session_host.py and agent_comms/node_sessions.py are untouched.

### How it runs

- `scripts/session-host-e2e.py --only delivery` runs `scripts/e2e_delivery.py`: a hub (`board serve`) and a node
  (`board node`, `[dispatch.sessions] report_journal = true`) of their own in the script's temp directory, both the
  script's children. **The provider is explicit** (`--delivery-provider claude|codex`, default claude, said in the
  header): every session of the group runs on it, three agents of it (Claude: `claude`, `claude-steer`,
  `claude-corr`; Codex: `codex-host` and two more the group adds, `codex-host-b`, `codex-host-c`, on the same Codex
  runner). The stand-in CLI by default; `--claude-bin` / `--codex-bin` the real one (each provider's agents go through
  one wrapper to one binary). Each session's hub record must name the provider's agent and runtime, and the group
  ends by checking every session's runtime, so a run asked for one provider cannot pass on the other; a binary for
  the provider NOT chosen is refused before anything runs, as are `--with-board` and `--gateway`.
- **The fault proxy** (`FaultProxy`, a threaded HTTP server in the script's own process) is the node's only way to
  the hub (`--hub` points at it). It forwards everything (the listing's long poll, every other session's traffic,
  `held` checkpoints) and applies a rule to ONE session's ordinary report POSTs (`POST /api/nodes/sessions/<sid>`
  whose body is not a checkpoint): hold the first match before forwarding (`hold_before`); forward it, record the
  hub's answer and withhold it (`hold_after`); answer given statuses without forwarding, optionally only for bodies
  carrying a given turn's end (`statuses`: 429, 500, 503, 409); or close the connection unanswered (`drop`). A rule
  sets `reached` at its boundary, and every scenario waits for it and checks it: none passes without reaching its
  fault. The proxy keeps every request's exact bytes and the hub's answer.
- **Evidence:** the hub's database, read only (`host.session.`, `host.msg.`, `host.result.`, `host.report.`
  receipts) and the journal directory (session files, `report-journal-status.json`). Never log lines.
- **Processes:** the node is killed with SIGKILL by its own `Popen` handle and stopped with SIGTERM the same way; the
  hub likewise. At the end the script checks that no session process is left. The hub keeps one open ROOT session
  per agent and checkout, so each scenario closes its sessions and waits until the hub records them ended.
- **The verdict.** Every check passes, or the script ends `FAIL: <the check>` (exit 1). (Between Sol's review of
  9ad0ddb and the owner's decision the group ended FAIL on open finding F1, E6's stuck close; with F1 built (option
  A) E6 checks the person's path whole and that outcome is gone.)
- `tests/test_delivery_e2e.py` runs both stand-in forms, each under a 180 s limit (measured about 60-70 s each, run
  two at a time; the limit allows a loaded parallel run), and asserts PASS (exit 0), every scenario run, no process
  left, and E6's person's path. On the limit: SIGTERM to the script (it stops its own processes), then SIGKILL. A
  third test: a binary for the provider not chosen is refused.

### The scenarios (times from the last stand-in run; Claude, Codex in brackets)

| | what it does | what it checks (hub rows, journal, proxy bytes) | time |
|---|---|---|---|
| E1 | two turns of one session | both messages done once with their replies; journal holds no pending, in-flight or quarantined work; every ordinary report POST carried a report id (8 POSTs; `held` checkpoints counted separately, unkeyed); one receipt per id; each end reported once, nothing ignored as settled; the journal directory 0700, its files 0600, the node's user | 1.5 s (2.0) |
| E2 | message 2's first report (no end) held at the proxy; the hub SIGTERMed; the hold let go; turn 2 ends while the hub is down; the hub started again | before the outage that report is the journal's attempt, byte for byte; port closed; during the outage the attempt is STILL that id and those bytes and turn 2's end waits behind it, in no report (it gets its id at its first claim); after the restart the spanning report reaches the hub under the same id with the same bytes (every send identical, receipt `applied`); the end goes under one id first claimed after the restart, stored once; one receipt per id | 6.8 s (7.3) |
| E3 | the node SIGKILLed with the terminal report held at the proxy before forwarding | the held bytes are the journal's attempt byte for byte; no receipt; exit -9; a second message sent while no node runs; a new node over the same directories delivers the end under the SAME id once (`applied`, not LOST), then runs the second message; the killed node's session process is stopped by the new node's recovery; the end never went under another id | 5.6 s (5.6) |
| E4 | forwarded, the hub's answer withheld, the node SIGKILLed | the hub's receipt is committed (`applied`) before the kill; the new node resends the SAME bytes; the hub answers `replayed`; one result row, one receipt, the end under one id | 5.1 s (5.8) |
| E5 | A's reports answered 429, then 500 for as long as the fault stands; B started only after both | while A is STILL refused (every A send a 429 or 500, no receipt, not done): B's result stored and listings answered 200 since A's first refusal; only then is the fault lifted; A stored, its refused report sent again under the same id with the same bytes; one receipt per id | 6.5 s (6.9) |
| E6 | a REAL hub 409 for the report carrying turn 1's end (the script first sends the hub its own report under that id with other bytes, which it applies and keeps a receipt for; the node's own report is then refused by the hub itself); a person's path | the hub's answer is 409 `report_conflict`; quarantined in `report-journal-status.json`; the other session done; turn 1 not done at the hub; after a graceful node restart still quarantined, the attempt kept whole, never resent; `board report-held` (as a person on the node's machine) lists it: session, report, `409`, `turn_ended #1`, no reply text; the human's close meanwhile WAITS (the hub's record `idle`, `stop='close'`; `board report-held` shows `ended` waiting behind it) and the agent cannot start another session in that checkout; `board report-discard` refuses without `--confirm-loss`, then asks; the close goes through and the hub ends the session; the node's status keeps a `discarded` diagnostic naming turn 1's end and why it was held; `board report-held` no longer lists it; turn 1 is `failed` with the detail "its result was discarded on the node by a person (the report was held: 409)", nothing ignored as settled; the agent starts a new session there and it runs | 10.1 s |
| E7 | one session's reports dropped unanswered (a short outage) | the status file shows it waiting (tries, `waiting_seconds`); after the outage delivered once; the dropped id resent byte for byte; one receipt per id | 13.4 s (14.4) |
| E8 | a child's terminal report held before forwarding; the node SIGKILLed | the child's end is the journal's attempt and the parent has no result yet; after a new node: the child done, ONE result row for the parent (`delivered`), its carrier message done, the parent's process given it once (its wrapper's stdin log) | 6.2 s (8.0) |
| E9 | turn 1's end refused (503) so turn 2's end queues behind it; the node SIGTERMed | exit 0 (graceful, not a kill); both ends in the journal in order, neither done at the hub; after a restart both delivered in order [1, 2] | 5.1 s (5.5) |
| E10 | the switch OFF on a FRESH node directory, same run | the result stored; none of its report POSTs carried an id; no journal directory and no status file; no receipt; no held-report view, request directory or consumer lock, and `board report-held` there says no node with the journal on publishes | 1.2 s (2.1) |

### What the scenarios found (F1, decided and built; three things to know)

1. **F1: a quarantined session could not be closed at the hub (E6).** Its `ended` is queued behind the quarantined
   report (FIFO, as D2a designed: later events wait until a person calls `discard`); 15 s after the human's close the
   hub's record was still `state='idle', stop='close'`, and the hub's one-root-per-agent-and-checkout rule kept that
   agent out of that checkout, with no supported command for a person (`Journal.discard()` was internal). A first
   review called it a rollout gap and let the group PASS; Sol's review of 9ad0ddb held that it needed the owner's
   decision, and the group ended FAIL on it until then. The owner chose OPTION A: a supported view and discard
   (below). The waiting close is now the EXPECTED state while a report is held, and E6 checks the whole path.
2. **Work in a journal is sent only by a node with the switch on over THAT directory.** Measured before F1 was built
   (E10 after E6): a node on a fresh directory ended E6's closed session at the hub itself (`ended_by='node'`: it does
   not host it), while the old directory still held the rejected report. Switched OFF, a node never opens the journal
   (D2b "The switch"), so pending work there is neither sent nor shown, nor offered to `board report-held` (no node
   with the journal on publishes). What main's recovery then makes of those turns (LOST, most likely) was not run.
3. **An end committed during a hub outage gets its id at its first claim (E2).** A session has one report out at a
   time and the node claims only while a listing says the hub takes ids; the report out across the outage keeps its
   id and bytes (checked before, during and after), and the end, waiting behind it, goes out after the return under
   a new id, once. "The same id across the outage" holds for the report that spans it.
4. **The node polls the listing about once a second while a session's status is unreported (E7: 5 fetches
   without waiting in a 5.9 s outage)** rather than long-polling. The same rule as with the switch off; for a long
   per-session refusal under `keep` that is a steady load on the hub.

### Held reports: a person's view and discard (F1, the owner's option A)

A report is HELD when the journal will not send it again by itself: quarantined (a 409; a 400, 404 or 422 past its
fallbacks) or, under `report_retry = "stop_after_24h"`, past its limits. It holds its session's later events behind
it, the session's `ended` (its close) included. The person's path, in agent_comms/report_held.py, in the pattern of
`board node-held` / `board node-release` (node_release.py):

- **`board report-held`** (no arguments; on the node's machine, its `AGENT_COMMS_HOME`): per held report, the session,
  the report id, why it is held (`409`, ...; "refused by the hub" or "set aside past its limits"), how long it has
  waited from its first send and over how many tries, then `carries:` and `waiting behind it:` as event kinds with
  message numbers (`turn_ended #1`, `ended`), with how many more are not listed. NO payload: no text, detail, meta or
  bytes. Changes nothing. It says when no node with the journal on publishes here, and when the view is from a node
  that has stopped.
- **The view's size bound** (Sol's review of dcffa87: unbounded, 256 sessions of 1000 events could pass the 4 MiB the
  CLI reads, and the CLI would then say nothing is held and refuse every discard). Each row is bounded: the report's
  own events (at most a batch, 100), the first 20 events waiting behind it, both totals, kinds cut to 40 characters and
  reasons to 200. The journal's worst case (256 held sessions at 1000 events, kinds longer than the cap) is 2.4 MB of
  4 MiB, pinned. And the view is never written past the bound (`report_held.encode`): one that would is written with
  every row's ids, reason, tries and totals and no event lists, so every held report stays listed and discardable;
  pinned past the boundary (256 rows of 5000 events: all listed, "5000 event(s), not listed here", a discard asked).
- **`board report-discard <session> <report> --confirm-loss`**: asks the running node to give up that ONE report.
  Refused (nothing asked) without `--confirm-loss`, for ids that are not ids, when no running node reads requests (its
  consumer lock), or when the node's view does not list that report as that session's held one. A request that cannot
  be written is said by its exception's type and errno, never its message (which carries the path; N2).
- **Its wording is its own, and every row module was checked** (the independent review of 3585ba6, B1: the first
  version repeated `board node-release`'s line "if not reading: raise SystemExit("not asked: no running node", which
  the older row module scripts/mutation_rows_c3_3.py anchors on: its CL3 row matched twice, and the full gate's
  tests/test_c3_3_rows.py failed). This PR was the first to add text that an OLDER row module anchors on: a new string
  in agent_comms/ must be checked against EVERY row module's anchors (tests/test_c3_3_rows.py,
  tests/test_shim_mutation_rows.py, tests/test_delivery_d1_rows.py and tests/test_final_reads_rows.py, the last added
  in round 2 for scripts/mutation_rows_final_reads.py, which had no such check), not only its own.
- **The files** (the node's log directory, 0700; each 0600, never a link): `report-held.json` (the view the running
  node publishes), `report-discard/<report id>.json` (one per request, consumed when read; one under another name, or
  malformed, is removed and never applied), `report-discard.lock` (the consumer lock). A node's start removes what an
  earlier process left (its view and unread requests) and takes the lock; its shutdown's last pass lets it go.
- **NOT authentication; the same-user limit.** A request is a file any process of this user can write, and
  `--confirm-loss` is a flag any such process can pass (the hosted CLIs have a shell). This adds no power that user
  lacks (it can edit the journal itself), but makes a "helpful" discard easier than hand-editing it.
- **Where it runs.** Only in the delivery module (report_delivery.py), which exists only with the switch on:
  `Delivery.persons()`, called from the loop's report step (`flush`) when the node is driven pass by pass, and by the
  status thread (woken by that step, or once a second) when the threads run. It takes the requests, applies each
  (`_discard`), and publishes the view when it changed: the view carries when each report was first sent and when it
  was held, never an age (the independent review, S2: an age made it change, and be rewritten and synced, every
  second while anything was held); `board report-held` computes how long it has waited. Pinned: five idle passes, a
  second apart, publish nothing. A request for a session that holds no such report is refused from memory first,
  never waiting for that session's send guard (N1). No line of session_host.py or node_sessions.py changed. With
  the switch OFF nothing of it is imported, runs, publishes or creates a file (pinned in a fresh interpreter, and
  by E10).
- **Applying a discard, re-checked.** Under the session's completion guard (no send of it under way), the journal's
  `give_up` re-checks, under the session's write lock, that the report is the session's report out, HELD, and not
  claimed; anything else is refused and logged as a refused request (session and report id only), and nothing is
  given up. Done: the report and its events are given up, the runner's queue (the journal's mirror) loses exactly
  those events (the session's oldest), and the session's later events go in order, its close included.
- **One request's failure is its own** (Sol's review of dcffa87: `take` removes a pass's requests as it reads them,
  and one discard that raised ended the pass, losing the rest unattempted). Each request taken is tried on its own;
  one that raises is said by its exception's type ("the report stays held: ask again") and the next is still applied.
  A discard whose write was renamed into place but whose directory sync then failed IS done (the journal installs it
  with its sync owed, which repair pays): the runner's mirror loses those events and it is logged as a discard. Both
  pinned (a write that fails before anything is stored; a directory sync that fails after the rename).
- **Whether it was done is the journal's own fact** (Sol's review of e41a2a6: the node inferred it from the held view,
  which under stop_after_24h moves with the clock; a write failing before its rename while the wall clock stepped
  back below the cutoff dropped the report from the view, and the node then cleared its mirror and logged a discard
  that never happened). `give_up` raises only when nothing changed (its new state not installed); installed with its
  sync owed it returns `synced` False; the delivery acts only on that. Pinned with exactly that case: the report and
  its events stay, the mirror keeps them, no discard is logged, and it is held again once past the cutoff. Rows 'F1b a
  discard installed despite its failed sync is done' (retargeted to the journal) and 'F1c a discard is done only when
  its state was installed', each hand-checked.
- **Logged and visible afterwards.** One WARNING: the session, the report id and why it was held; nothing else. The
  journal keeps a diagnostic (`outcome` "discarded") naming each event given up by kind and message number with "why"
  "discarded by a person (held: <reason>)", shown in `report-journal-status.json`; the loss stays visible.
- **No resend under a new id.** Not offered, by the owner's decision: after a 409 the hub holds a receipt for THAT id
  with OTHER bytes, so whether the report's first send was applied is not known to the node; sending its events again
  as a new report could apply a turn's end twice.
- **The order within a session stays strict.** A close never gets past a held report by itself (option B was not
  built): while it is held the close waits, the hub keeps the session open (`stop='close'`) and its agent cannot start
  another root session in that checkout. A person's discard is the way through.
- **What the discard costs, and what the hub is told** (the independent review of 3585ba6, S1: before this, the node
  dropped the report's events and its listing reconciliation then made a LOST end for turn 1, "the node restarted
  while this turn was in flight", after turn 2's end; on the close path the hub's reason was "session ended: closed by
  the human"; neither was the truth). Now, in the discarded report's place, at the head of the session, under its
  events' own keys and in their order, the journal puts what tells the hub the truth without the discarded result
  (report_journal `_in_place_of`), sent as a NEW report under a new id by the ordinary path; the runner's mirror takes
  the same, so the reconciliation sees each end on its way and makes no LOST. Kind by kind:
  - `turn_ended` (each one): a FAILED end for that message, detail "its result was discarded on the node by a person
    (the report was held: <reason>)", fixed wording, the reason cut to HELD_REASON_MAX (200 characters); no reply,
    denials, meta, steer or `answered`; `delivered` as the node had it; `restarted_by` as the node had it (round 2:
    the link between an interrupted turn and the restart that replaced it is not result content, and the hub applies
    it on any turn's end before it looks at `ok`, so on this failed end exactly as on the original; pinned through the
    hub's own report route: message 1 `restarted_by` 2, message 2 `replaced` 1).
    The turn's result never reaches the hub (this is not the ruled-out "resend as new": nothing of the result is sent).
    The hub settles the message `failed` for that reason, in order: before any later turn's end. If the hub HAD
    applied the first send (what a real 409's receipt may mean), the message is settled already: the hub answers this
    end as ignored (`settled`) and the real result stays.
  - `delivered`, `turn_started`: the same fact again, kind and message only (no result in them). The hub moves a
    message forward only, so a repeat changes nothing; without them a message whose end comes later would stay queued
    at the hub, and the provider's session would not be known to exist (`resume`).
  - `ended`: again, its node-made detail only: without it the session could never end at the hub.
    `worktree_removed`: again, its kind only.
  - `approval_requested`: nothing. Its denials are part of the discarded turn's result; the failed end sets the
    session's denials (to none) in its place.
  - anything else: nothing (no other kind is sent by a node).
  Pinned: an open session (turn 1 `failed` for that reason, settled before turn 2, which is `done`; the last result
  and reply turn 2's; no LOST); a hub that had applied the first send (the end ignored as settled, the real result
  kept, turn 2 done); the close path (turn 1 `failed` for that reason, not "session ended"); each kind; E6 end to
  end on a real hub 409.
- **A discard and the byte budgets** (Sol's review of 1e1e7ac: a replacement end can be larger than the end it
  replaces, and `give_up` installs it without `commit`'s budgets). A discard is never refused for size: a person is
  clearing a blocked session. Its replacement is bounded instead: DISCARD_END_MAX_BYTES (2595 bytes) is the most a
  replacement turn end can take, its message and `restarted_by` numbers aside (the end it replaces carried those too),
  with every character of its cut reason escaped at its longest. So a discard may leave a session's events above
  SESSION_EVENT_BYTES_MAX (4 MiB), and the node's above TOTAL_EVENT_BYTES_MAX (32 MiB), by at most 2595 bytes per
  discarded turn end (a report carries at most 100: 259.5 KB at most). Nothing else in a replacement is larger than
  what it replaces. The next ordinary `commit` is judged against the real limits, so nothing more is admitted until
  the hub takes enough. Pinned at both limits: the discard succeeds, the stored record is above the limit by no more
  than that allowance, it restores whole, and the next commit is refused (JournalFull).
- **give_up's own check is reached** (round 2: the mutation script found the row 'F1 give_up re-checks the report is
  the sessions own' uncaught: the node's first look, `Journal.holds`, refuses a wrong id before give_up). The check is
  kept, not dead: the look is from memory and without the session's guard, and the held report can change between
  it and give_up (another request's discard, a newer report held). Pinned with a look that is out of date (it says
  yes): give_up's own check refuses the wrong id under the session's write lock, and the held report stays.
- **Pins** (tests/test_report_held.py; a real hub app and a real node driven pass by pass): the whole path (seen,
  private, no payload; the close waiting with `ended` behind; the root still taken; the CLI's refusals; discarded; the
  session ended; the queue's mirror emptied; the diagnostic; one log line; a new session); the node's re-check
  (another session's report, a report that is not held, a malformed file, a file under another name: all refused);
  give_up refuses a second time; a restart removes the old view and requests and lists the held report again; no
  reading node: the CLI asks nothing and a request written anyway is never applied; a report only being retried is
  not held; the switch off: nothing imported or created (fresh interpreter); only the delivery and the CLI import it.
- **Mutation rows** (scripts/mutation_rows_delivery.py; keys RJH (the journal), DLH and DLT (the delivery; DLT runs
  the end-to-end group), RH (report_held.py), CLH (the CLI); D2a J5 retargeted to `give_up`). Each was hand-checked:
  applied on disk, its key's test files run with parallel workers, caught, restored; the mutation script itself was
  not run by this work (the orchestrator's run found the one uncaught row, re-pinned in round 2).
  - The first build: 'F1 give_up re-checks the report is the sessions own', 'F1 the discard diagnostic names what
    was given up', 'F1 the held view lists only held reports', 'F1 the held view carries no payload', 'F1 the held
    view shows what waits behind', 'F1 an earlier processes view and requests are removed at start', 'F1 requests are
    read only while this process reads them', 'F1 the held view is published', 'F1 a discard is logged as a persons',
    'F1 the loops report step applies requests when driven pass by pass', 'F1 the status thread applies requests when
    the threads run', 'F1 a request is named by its report', 'F1 discard asks only with --confirm-loss', 'F1 discard
    asks only for a listed held report', 'F1 discard asks only while a node reads requests'.
  - Sol's review of dcffa87: 'F1b the held view samples what waits behind', 'F1b a kind is cut to its bound', 'F1b
    the view is never written past its bound', 'F1b one requests failure never keeps another from being applied'; two
    F1 rows retargeted to the bounded lists.
  - Sol's review of e41a2a6: 'F1b a discard installed despite its failed sync is done' (retargeted to the journal),
    'F1c a discard is done only when its state was installed'.
  - The independent review of 3585ba6: 'S1 a discarded turn end becomes a failed end with why', 'S1 the result-free
    facts come again', 'S1 the session end comes again', 'S1 the replacement takes the discarded reports place', 'S1
    the mirror takes the replacement' (replacing 'F1 the mirror loses what was given up'), 'N1 a request is first
    looked at without the sessions guard', 'S2 the held view carries when it was first sent, not an age', 'N2 a
    request not written is said by its type, never its path'.
  - Round 2: 'R2 a replacement end carries restarted_by', 'R2 a replacement ends reason is cut to its bound', 'R2 the
    discard allowance is a replacement end at its longest'; 'S1 a discarded turn end becomes a failed end with why'
    retargeted; 'F1 give_up re-checks the report is the sessions own' re-pinned (above).

### E7: more than 24 hours

Not waitable, and `ReportDelivery.wall` is an in-process seam an unmodified `board node` subprocess cannot be given.
The script shows a real short outage with byte-identical retries and the status file's `waiting_seconds`. The policy
is covered only by clock-driven tests: tests/test_report_retry.py (`keep` past 24 hours and the tries cap with the
same id and bytes; a real hub and node with the report route down 32 hours, delivered once in order under `keep`,
stopped and kept under `stop_after_24h`) and tests/test_report_journal.py (backoff 2 s to 60 s, quarantine after
24 hours under stop). Separately, the accepted cost: a retry later than the hub's receipt window (48 hours) is taken
as a new report; the settled-message guards keep one result per turn, an approval report can write its denials again.

### The supervised gap (tests/test_delivery_supervised.py)

A real SessionRunner with the switch on and the supervision seam (`rsup`'s world from tests/test_supervised_launch.py):
the session's stand-in CLI runs under a real shim. Its turn's end is in the journal before the hub has it; delivered
with one receipt per id, nothing ignored, the reply stored; the journal then empty; the human's close ends it at the
hub through the journal; its launch is released on the shim's proof and its checkout is free. 0.8 s.

### The production layout (tests/test_delivery_layout.py; reasoned from scripts/install-launchagents.py)

The installer's node job sets `AGENT_COMMS_HOME` and `WorkingDirectory` to the board home and sends only stdout and
stderr to `~/Library/Logs/Agent Comms/node.log` (0600 in a 0700 directory). `board node` puts its log directory at
`config.home()/data/node-logs` (agent_comms/node.py `_run`), so the journal is
`<board home>/data/node-logs/report-journal` and its status file `<board home>/data/node-logs/report-journal-status.json`:
nothing of it is under `~/Library/Logs`. The plist sets no Umask (launchd's default, 022); the journal makes its
directory 0700 and its files 0600 explicitly and checks only its own directory (an older, wider `node-logs` is
accepted). Pinned in a temporary replica built from the installer's own `job()`: the path, the modes under umask 022,
a second journal reading and writing it, and a `report-journal` open to group or others refused at open
(`JournalUnreadable`): a node with the switch on is not built over it, so under launchd it would exit and be restarted
every 30 s until its owner runs `chmod 700` on it. Nothing under the real `~/Library` was read or written.

### The real-CLI form (not run here)

`--only delivery --claude-bin <path>` (provider claude) or `--only delivery --delivery-provider codex --codex-bin
<path>`: the same scenarios against the real CLI (Claude `--model haiku`; Codex `--codex-model`, low effort, the
run's real-Codex runner with its `workspace-write` sandbox), costing real turns. Prompts ask for an exact word and,
where a turn must last, for the shell command `sleep N` (Claude's steer runner allows only `Bash(sleep:*)`; for
Codex whether the command runs without an approval request is NOT verified); replies are checked for presence, not
text (E1's exact replies are stand-in only); E8's count of carrier turns reads the wrapper's stdin log, real or not.
A real Codex run also checks afterwards that the user's Codex configuration is as it was. Real turns are slower and
may batch events differently, so report counts differ; every boundary is still a proxy event the scenario waits for.

### Before turning report_journal on for a real node

0. **This PR's own gate first.** It changes product code (the held-report view and discard): its independent review
   and the full gate pass before the group counts as rollout evidence.
1. **Not verified until checked on that machine:** the group against each real provider CLI the node hosts
   (`--claude-bin`; `--delivery-provider codex --codex-bin`), and the real node's ownership: `<board
   home>/data/node-logs` owned by the node's user, and no `report-journal` there yet or one that is 0700 and that
   user's.
2. **The hub:** running a build with report receipts (D1, #133, with D3's follow-ups #135; its listing says it takes
   `report_id`). Against a hub whose listing does not, the node claims nothing (D2a, `takes_ids`): every end waits in
   the journal and no turn is done at the hub until it does (E2's mechanism, while the hub was down).
3. **A held report waits for a person.** A 409, or a refusal under `stop_after_24h`, holds the session's later
   events and its close. Decide who watches `board report-held` on that machine and who may run `board report-discard
   --confirm-loss` (it gives up a turn's result; any process of the node's user can run it: not authentication).
4. **Stopping or rolling back.** Stop the node with SIGTERM (launchctl), never SIGKILL by choice. Before switching
   OFF: run `board report-held` and read `report-journal-status.json`; any session with pending events or a report
   out must be delivered first (leave the switch on until it settles), and each held one discarded by a person or
   written down, because a node with the switch off will not send, show or offer it (finding 2). Keep the journal
   directory; do not edit or delete its files.
5. **Load:** a session whose reports keep failing keeps the node fetching the listing once a second (finding 4).
6. **`report_retry`:** `keep` (the default) retries forever; past 48 hours a retry is applied as new at the hub.
