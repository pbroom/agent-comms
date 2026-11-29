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
  (64) of the session's expired receipts are deleted, and if a live receipt exists at offset 19,999 (one indexed
  existence check, D3 P4, instead of deleting every expired one and counting) the report is refused with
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
- Contact: `test_a_replay_writes_no_row_at_all_not_even_the_node_loops_contact` (past the contact interval),
  `test_a_newly_applied_report_with_an_id_still_records_the_contact`; the real-server pins compare every row.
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

Twenty-seven rows after review round 1, keys HD (hosted.py) and AD (api.py), each run against tests/test_delivery_d1.py only. Each was
re-applied by hand (its literal text, exactly its file, `-q -p no:cacheprovider -x`) and caught; the failing pins are
listed in the hand-back of this PR. The script itself was not run (the scoped shell cannot run it).

### Not done here (D2, D3)

The node sends no id; main's resend-with-a-new-seq behaviour stays for requests without one (R6). The hub's
concurrency pin uses two threads with their own SQLite connections in one process: the same file lock two hub
processes would contend on, not two processes.
