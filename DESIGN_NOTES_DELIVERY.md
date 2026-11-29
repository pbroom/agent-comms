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
report: `{node, session_id, report_id, digest, outcome, answer, at}`. The digest is sha256 over canonical JSON
(sorted keys) of everything the report carries but its id: `events` as they arrived (from the API, each event's
`model_dump()`, defaults filled), `state`, `pid`, `resume`, `seq`, `provider_id`, `access`, `worktree`, `ceiling`,
`checkout`, `modes`. The receipt holds no message or reply text (the answer is the node view, which never has the
reply). If anything in the transaction raises (applying, or writing the receipt), nothing commits, the receipt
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
- `replayed`: `{"report_id", "outcome": "replayed", "receipt": {"outcome": <applied|stale>, "committed_at": <time>}}`
  and nothing else: no `session_id`, `state`, `stop`, `turns`, `queued` or `in_flight`. node_sessions' `_ack_report`
  takes an answer naming its session and an integer turn in flight as fresh evidence for the steer write authority,
  dated by the call's send time; a replay must not renew it, so it carries nothing it could read that way, and no
  old session state a node could act on as current.

The one write a replayed call still makes is api.py's `note_contact` (the node loop's contact time, at most every 5 s),
which main makes for every successful call of the session loop whatever path it took. It is the node's liveness, not
the session's state; leaving it out would make the hub take a live loop for a silent one and free a checkout early
(`may_still_run`). Pinned as the only change (`test_a_replay_moves_only_the_node_loops_contact_time`).

**R5. Retention and bounds.** `REPORT_RECEIPT_SECONDS` = 7 days (the node retries for 24 hours);
`REPORT_RECEIPTS_MAX` = 10,000 per session. Pruning happens in two places, both inside write transactions:
- at every report with an id, for that session: receipts older than the retention, then the oldest past the cap;
- in `hosted._prune` (run at every session start, with main's other hosted pruning): every receipt older than the
  retention whatever its session (by key range and the `updated_at` column, no JSON read), and all receipts of an
  ended session whose record is pruned (`KEEP_ENDED_SECONDS`).

So a receipt lives at most 7 days past its write (counting from the next start or the session's next report), and a
session never holds more than 10,000. A repeat after its receipt was pruned: if the session record is still there, it
is a new report to the hub and is taken as main takes it (events only move forward; an older `seq` is `stale`), which
is outside the node's 24-hour retry window by construction; if the session record is gone, main's 404. A receipt
evicted by the cap inside the window behaves the same way (it would take 10,000 newer reports with ids on one session
within the window). Each receipt is about 400 bytes.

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
  `test_a_sessions_receipts_are_capped_and_the_oldest_go_first`,
  `test_starting_a_session_prunes_old_receipts_of_every_session_and_those_of_a_pruned_session`,
  `test_a_pruned_session_takes_its_receipts_even_inside_the_retention`.
- Validation: `test_a_report_id_must_be_a_canonical_uuid`, `test_a_checkpoint_carries_no_report_id` (a checkpoint is
  write-once already and is not the session loop's report).
- `tests/test_delivery_d1_rows.py`: every mutation row's text is present exactly once (kept out of the rows' own test
  file, where it would catch every mutant for nothing).

### Existing test helper changed

`tests/golden_schema_free.py` gains `d1_named`: the schema-free recording's comparison with main takes `report_id` out
of each listing's features (right after `restart`) and records it in `D1_NAMED`; the D1 test asserts it took exactly
that, from all three listings. No assertion of the existing tests changed.

### Mutation rows (scripts/mutation_rows_delivery.py; loaded at the top of the script's `main()`)

Twenty-one rows, keys HD (hosted.py) and AD (api.py), each run against tests/test_delivery_d1.py only. Each was
re-applied by hand (its literal text, exactly its file, `-q -p no:cacheprovider -x`) and caught; the failing pins are
listed in the hand-back of this PR. The script itself was not run (the scoped shell cannot run it).

### Not done here (D2, D3)

The node sends no id; main's resend-with-a-new-seq behaviour stays for requests without one (R6). The hub's
concurrency pin uses two threads with their own SQLite connections in one process: the same file lock two hub
processes would contend on, not two processes.
