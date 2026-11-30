# Design notes: a process's final reads off the runner lock

PR "The deadline watchdog no longer waits behind a process's final stderr read" (DESIGN_NOTES.md, "To land before the
switch is enabled", review round 2, R5), on main 0d7a8df. This file is this PR's own; DESIGN_NOTES.md's list is
updated later.

## State on main: every read that can run under the runner lock when a process ends or is settled

The runner lock is `SessionRunner.lock`. The loop holds it for its whole host pass (`pass_once` takes it, then
`host.tick`: node_sessions.py). The deadline watchdog takes it with an unbounded wait (node_sessions.py:1902,
`enforce_deadlines`). LOCK_SLACK_SECONDS (2 s) only decides when a late deadline is reported (`allowed`, :1906); it
bounds nothing. So any read below that stalls delays every session's self-stop and SIGKILLs for as long as it stalls.

### A. Filesystem reads (an open or a read can stall without bound: NFS, a FUSE mount, a FIFO in place of a file)

1. **The stderr log**, `_correct_start_mode` (session_host.py:2439-2441): open, seek to `stderr_from`, read up to
   64 KiB of `<sessions>/<id>.stderr.log`. Taken only when the process never confirmed the session (`not s.ready`)
   and the provider has `session_exists`. Callers, all under the runner lock:
   - live `start_failed` (:2234), then `_save_state` (:2235), before the failure is published (`_fail_start`,
     :2241) and the process stopped (:2242);
   - the ordinary reap, leader gone leaving members (:2309), before `_went_by_itself` publishes the failure;
   - the ordinary reap's `last_reads` (:2331), run as `prepare` INSIDE `Groups.release` after the admission fence is
     installed (node_groups.py:372-376), before the proof;
   - supervised settlement, `_final_reads` (:4472) from `_settle...` (:4399).
   **Who needs the result:** `s.resume`, and for Codex a fresh start (`provider_id`, `fresh_start`, the PROVIDER_FILE
   record). It must be applied before the session's next process starts (the next `_write` of a start), and on the
   `start_failed` path before `_save_state` and before the failure is published (main's persistence order: a host
   that restarts right after the report must not try the same resume again). **If it blocks today:** the loop and
   the watchdog wait with it; nothing bounds it.
2. **PROVIDER_FILE**, `_record_fresh_start` -> `_provider_ids` (:2453 -> :1363 -> :1335): read, then rewritten
   (`_write_provider_ids`, :1369). Only for a Codex fresh start found by (1). Same callers, same consumers.
   (Missed by this list until Sol's review of f04c435, finding 1) the same file is also read under the runner lock by
   `_record_provider_id` from an ended session's cleanup (`_after_tick` -> `forget`) and from a Codex session's first
   turn (`_write`), by every listing's `keep_provider_ids`, and by `open`. All are now made from the copy (below).

### B. Pipe reads (nonblocking: dispatch.PipedChild sets O_NONBLOCK on stdout, :1631; each `read_lines` takes at
most READ_BUDGET, 4 MiB, :1623 and :1642; the supervised view the same, shimchild.py:109)

3. The pass's read of every live session, `_read` (:1976), before its reap (every pass, not only at an end).
4. The reap with members left, `_read` (:2305), then the steer drain (:2307).
5. The reap's `last_reads`, `_read` (:2328) and the steer drain (:2329), inside `Groups.release` after the fence.
6. The steer drain's reads, `read_lines` under `_steer_stop_lock` (:1814), at most STEER_DRAIN_READS reads within
   one STEER_DRAIN_SECONDS window per pass, from (4), (5), (7) and the other single-session stop paths.
7. Supervised settlement, `_final_reads` (:4469-4470).
8. Shutdown's last transcript read in `stop_all` (:5043). The watchdog returns at once once `stopping` is set
   (node_sessions.py:1903), so this one never delays a deadline.
   **Who needs them:** frames read here can SETTLE the turn (a native result that made it before the exit wins over
   "the process exited") and decide `ready`/`checking`, which then decide which failure is published and whether (1)
   runs at all. The drain's cutoff (R6-01/R7-04/R8-03) decides what counts as evidence for a steer. **If they block:**
   they cannot block in the kernel (nonblocking fd); their cost is bounded by READ_BUDGET bytes and the frame handling
   they drive (`_take_lines` -> `_on_event`, which can save state).

### C. Probes under the lock (release evidence, not reads of output)

9. `s.child.poll()` (:2290), `group_alive` (:2293, `os.killpg(pgid, 0)`), `_proved_gone` -> `poll()` and
   `group_absent` (:2368, a listing of the group's members). These decide the release (C1); recorded here as evidence
   probes, not changed by this PR unless the review asks.

## Scope (the orchestrator's ruling, option B)

This PR moves the FILE reads (A1, A2) off the runner lock and off the registry lock. The PIPE reads (B3 to B8) and the
probes (C9) stay under the lock, as on main: they are nonblocking and take at most READ_BUDGET (4 MiB) per
`read_lines`, so they cannot hold the watchdog without bound, and their capture/apply seam belongs to the frame-path
builder's PR (`_read`, `_take_lines`, `_on_event` are not touched here). A possible follow-up once that PR lands:
pipe capture off the lock.

## Design, as built

- **What decides whether a read is needed.** A provider's `session_exists` decides the correction. Claude's answers
  from the stderr text; Codex's answers from its protocol alone (`_gone`, set when Codex refused thread/resume) and
  never reads its argument. A provider says which it is (`start_mode_reads_stderr`: Claude True, Codex False; an
  unknown provider is taken as True). For one that does not read stderr, nothing is read and the decision is made at
  once from its protocol (main's own decision when the log is unavailable, `""`), on every path, the live
  `start_failed` path included: that path is Codex's, so it needs no read and no deferral, and `_on_event` is not
  touched (Sol's plan check, item 1: "Codex's protocol-only correction").
- **The reader (A1).** `FinalReads`: a fixed pool (FINAL_READERS workers, the existing `WatchPool` threads, named
  `hosted-sessions-final-reads-<n>`). One job per (session, incarnation, process handle, stderr offset).
  - **Started off the lock only** (Sol's review, finding 3): by the loop's thread with no lock held, at the pass's
    look (`prefetch_final_reads`) and at a supervised launch (`run_attempt`, beside the shutdown watch's workers). A
    submission (under the runner lock, in a race) only ENQUEUES: it never starts a thread (`Thread.start` waits for the
    thread to come up). With no worker started yet, a read waits for the next start.
  - **A read waits for a busy worker** (finding 1): submitted reads queue (`pending`, at most FINAL_READS_PENDING,
    64) and are handed over, in order, as workers free (`collect`, and so `wait`). Three exits in one pass on two
    workers are all read. A read is given up at once (main's unreadable decision, a content-free line) only with
    EVERY worker held by a read past its deadline (wedged: no worker replaces it), past the pending bound, or once
    closed (`stop_all`).
  - **The deadline is enforced at completion** (finding 5): the worker records when it finished; a result that came
    after its deadline is given up as `wait` would have given it up, whichever runs first. The deadline check is in
    `collect`, so a read waiting for a worker is given up at its bound on any path, `wait` or not.
  Completions are collected without waiting.
- **When it runs (as built after the independent review, B1).** A read is SUBMITTED by the locked reap (or the
  supervised settlement) of a process whose exit it has seen under the runner lock, and waited for there out of the
  pass's 0.25 s budget: a prompt read is applied in that same tick, as main's in-place read is. A read that outlasts
  the budget is waited for by the NEXT pass's look, WITHOUT the runner lock (a first version took it briefly, which
  added a lock hold per pass: tests/test_codex_steering.py r5_04 counts them), each read up to its deadline
  (FINAL_READ_SECONDS, 5 s from its submission); that pass's reap then finds the text in memory. The look probes no
  process (an earlier version polled ended processes there, reaping them off the lock: B1, below). A read past its
  deadline is given up (a content-free line; main's unreadable decision), so the wait is once per read, never per
  pass.
- **Application, under the lock, from memory only.** `_correct_start_mode` looks up the result for the session's
  CURRENT key (incarnation, the exact process handle, the offset): a result for a process since replaced is never
  found, so it is dropped (pruned when its key goes). Then main's body: `said(stderr)`, `resume`, and for a Codex fresh
  start the PROVIDER_FILE record.
- **PROVIDER_FILE (A2).** The host keeps the file's content in memory as it last read or successfully wrote it (only
  this host writes it, through `_write_provider_ids`). The correction's record is made from that copy: the file is
  written as on main, never read on this path. Only what the file HOLDS updates the copy (Sol's review, finding 2):
  a read, no file, or content that is not a record (main's `{}` for those two, lasting states). A read that FAILS
  (any other OSError: EACCES, EIO, EMFILE) says nothing of the content and leaves the copy as it was, so a correction
  made once the file is readable again keeps its siblings' records, as main's reread at the correction keeps them.
  (Sol's review of f04c435, findings 1 and 2) On a node the file is NEVER read under the runner lock: every record
  (`_record_provider_id`: an ended session's cleanup, a first turn; `keep_provider_ids`; `open`) is made from the
  copy, which is main's outcome since this host is the file's one writer. It is read at the runner's start, and,
  while there is no copy, by the pass's look ON A WORKER (Sol's review of 6115ce9, finding 1: the bounded reader, the
  look's own wait, at most FINAL_READ_SECONDS; never on the loop's thread, whose stall would keep every reap and
  settlement waiting), one read of it at a time (a stalled file holds one worker, never both). A file that is not
  UTF-8 is main's invalid record, `{}`, on both paths (finding 2: main took the decoding error as its ValueError; the
  worker decodes strictly). A record that waits for a copy goes only once a write that holds it succeeds (finding 3).
  (Sol's review of 8c21561) A newer record for a session (a new thread's id, a drop, a fresh-start mark) replaces
  the one still waiting for it: a failed write keeps the newer one waiting, and an older mark is never written over a
  newer thread's id. (A record waits only for a session of this host, which leaves it by `forget`, whose drop is such
  a newer record: so a listing's drop never meets a waiting one.) Pin: the provider-ids test's fifth case (the old
  mark's writes failing while a new thread's id is recorded, then writes succeeding). Two rows more (forty-seven);
  one retargeted; each re-applied by hand and caught. With no copy at all (every read so far failed), a start-mode
  correction reads the whole file on a worker within the pass's 0.25 s budget: readable, the fresh-start mark is
  written beside its siblings' records BEFORE the failure is published, as main. Still unknown (unreadable, or past
  the budget): the mark, like any record made meanwhile, waits (`_ids_pending`, a content-free line) and is never
  written over records it does not know; the pass's look writes it once it can read the file. In that case alone the
  mark is on record after the failure was published: an accepted limit (below, "Not proven").
- **A process that ended after the list was taken (a race; the orchestrator's option 1).** No result yet: the read is
  submitted, and the reap waits for the WORKER's result under the runner lock, out of ONE budget for the whole pass
  (FINAL_READ_LOCKED_BUDGET, 0.25 s, granted by the pass's look and shared by every reap of the pass that needs it;
  never on the watchdog's thread, whose steps reap nothing: a guard only, unpinned). The read itself never runs on the
  locked thread. A prompt read is so in memory at once and the reap is main's, in main's tick: a host that stops a
  never-ready process in a pass (a timeout, a close) and sees it exit in that pass releases its checkout in that pass,
  as main does. Once the pass's budget is spent (a stalled read), the step waits for the next pass, doing nothing it
  cannot repeat, with its checkout fenced as on main:
  - the reap of a leader that went leaving members: the group is registered as stopping (no signal), as the steering
    latch's path does; nothing else (main's stop and failure come next pass, with the text);
  - the reap's release: the fence is installed by `Groups.release` as on main, and the proof is not taken this pass,
    so the token is HELD (main's own retry state for final reads that did not finish); next pass's release proves and
    lets it go;
  - supervised settlement: its final PIPE reads are made once, as on main (`sup_read`: what was consumed is never read
    again); only its correction waits (`start_mode_due`, keyed to the exact process), and the settlement ends there;
    `finish_observation` then runs nothing after it (its cleanup stop is asked only once it is settled, as when a
    settlement raises), and a later pass finishes it. Its proof, stop and release code is unchanged.
  The session takes no further step meanwhile (`_steps`: no write, no timer, no stop), as for a process reaped in
  that pass: on main the reap comes first in a pass, so the exit's outcome is the turn's.
- **The bound, and what a session shows meanwhile.** At most FINAL_READ_SECONDS (5 s) after its submission a read is
  given up. Until then the session's turn is unsettled as it is on main between a process's exit and its reap: the
  hub shows the turn still running; nothing new is written or started for the session; its checkout stays fenced. A
  sibling's deadline is delayed by a stalled read AT MOST 0.25 s, once per pass, against an unbounded wait on main:
  the look's wait is made with the runner lock let go (the watchdog takes the lock at once), and the race case's wait
  under the lock is the pass's one 0.25 s budget, whatever the number of reaps; the watchdog's allowance for a late
  deadline is its interval plus LOCK_SLACK_SECONDS (2 s). Only this node's loop waits longer (off the lock, at most
  FINAL_READ_SECONDS per read; on main, without bound).
- **Why a thread, not the loop.** An open of a FIFO or of a file on a dead mount stalls the thread that makes it, and
  the loop is the thread whose stall this PR exists to bound (Sol's plan check, item 4). The pool's threads are the
  existing `WatchPool` workers (already in tests/test_hostlog.py THREADS), each in `hostlog.enqueue_only()`; no line
  carries stderr text or an exception's message: the session id, and an exception TYPE or "timed out", at most.
- **A host driven without the runner** (the host's own tests, `recover` on a node with hosting off) keeps main's reads
  in place: `final_reads` is None until the runner enables it (`enable_final_reads`).

## What changed on an ordinary session's path, and why it is main's when the read is prompt

- `SessionRunner.__init__`: `enable_final_reads()` (the pool, not started; the provider ids read once, off any lock).
- `SessionRunner.pass_once`: `prefetch_final_reads()` before the locked section (no lock taken). With nothing ended,
  it submits nothing and waits for nothing. It starts the two workers on its first call (idle on their queue after),
  and rereads the provider ids' file only while no good copy is held (never, once one read succeeded).
- `SessionHost.run_attempt` (supervised launches only): the workers started there too, beside the shutdown watch's.
- `SessionHost._correct_start_mode`: the text from memory (prompt: the same text main read), then main's body.
- `SessionHost._reap`: `final_read_wait` cleared; the members-left branch waits only when the text is not in memory
  (never when the look found it); the release path's `last_reads` the same, its proof held back only then. When the
  text is not in memory, the worker's result is first waited for under the lock out of the pass's 0.25 s budget: a
  prompt read then gives main's same-tick reap (option 1).
- `SessionHost._release`: `hold` (None from every other caller: main's proof).
- `SessionHost._steps`: skips only a session marked waiting.
- `_provider_ids` / `_write_provider_ids` / `_record_fresh_start`: the copy in memory equals the file when only this
  host writes it; a failed write leaves the copy as the file is; a failed read leaves it too (`_provider_ids` still
  returns main's `{}` to its caller). Prompt and readable: the copy is the file, so the record is main's.
- `CodexSession.start_mode_reads_stderr = False`, `ClaudeSession.start_mode_reads_stderr = True`: Codex's decision
  never used the text.
Pinned against main's own recording (tests/fixtures/final_reads_main.json, from an untouched 0d7a8df): a Claude
correction (a real stderr log) and a Codex one (thread/resume refused), request for request, row for row, with the
saved state, the provider ids' file and each process's start mode.

## Pins (tests/test_final_reads.py)

- `test_a_prompt_start_mode_correction_is_mains_request_for_request[claude|codex]`: equal to main's recording.
- `test_the_correction_reads_no_file_under_the_runner_lock[claude|codex]`: the log opened only by a final-reads worker;
  Codex opens none; `_record_fresh_start` never reads the provider ids' file.
- `test_a_stalled_stderr_read_never_delays_a_siblings_deadline_through_the_real_watchdog`: real stand-in processes,
  the real watchdog thread, the real 5 s bound. B's self-stop is set to fall due 2 s into A's stuck read, DURING the
  loop's wait (Sol's review, finding 4); the stop is recorded at the call: made by the watchdog's thread, within its
  interval and 0.5 s of the deadline, before A's read reached its bound, with A's read still outstanding and A
  unsettled. (Its earlier form set the deadline after the wait had ended, and observed `stopping_since`, which a
  prompt reap clears: it could miss the stop.)
- `test_a_stalled_stderr_read_that_completes_in_time_settles_the_session_as_main`.
- `test_a_read_that_never_completes_is_bounded_and_a_late_result_after_a_respawn_changes_nothing`.
- `test_with_every_reader_held_by_a_wedged_read_a_new_one_is_given_up_at_once` (real FIFOs): busy but not past its
  deadline, a third read is queued; past it (wedged), given up at once.
- `test_a_read_waits_for_a_busy_worker_and_is_made_when_one_is_free` (finding 1, unit).
- `test_three_processes_that_end_in_one_pass_each_get_their_correction` (finding 1, through the node; also: the
  workers are started with no lock held).
- `test_a_submission_enqueues_only_and_starts_no_worker` (finding 3; also the pending bound and a closed reader).
- `test_a_result_completed_after_its_deadline_is_given_up` (finding 5).
- `test_a_failed_provider_ids_read_never_costs_a_siblings_record[a good copy|no good copy]` (finding 2): the pass's
  listing read fails (EACCES) in the refusal's own pass, readable again at the correction.
- `test_a_process_that_ended_after_the_look_with_a_stalled_read_waits_a_pass_with_its_checkout_fenced[its group
  gone|members left]` (reworked for option 1: a stalled read; the tick waits the budget, measured, then defers; the
  read done, a later pass settles it as main).
- `test_a_process_that_ended_after_the_look_with_a_prompt_read_is_reaped_in_main_s_tick[its group gone|members
  left]` (option 1: main's same-tick reap).
- `test_the_pass_s_budget_is_shared_and_bounds_the_real_watchdog_s_wait` (option 1): two stalled reads in one pass
  cost the budget together (the measured wait asserted between 0.23 s and 0.40 s: not 0.5 s); `enforce_deadlines`, called again and again on
  another thread meanwhile, waits at most the budget plus 0.15 s; both settle once their reads complete.
- tests/test_structured_results.py's three goldens against schema_free_main.json, untouched, pass.
- `test_an_ended_session_s_cleanup_never_reads_the_provider_ids_file_under_the_lock` (Sol's review of f04c435,
  finding 1): a Codex session closed, reaped and forgotten, another opened, every read of the file stalled: no pass
  waits; the record is dropped as main drops it.
- `test_a_failed_provider_ids_read_never_costs_a_siblings_record[...|no copy, readable at the correction|no copy,
  unreadable through it]` (finding 2): the worker read within the budget, the write before the failure's
  publication; unreadable, the mark waits and the look writes it.
- `test_no_provider_that_raises_start_failed_reads_stderr_for_its_start_mode` and
  `test_the_start_failed_pin_fails_for_a_provider_that_has_both` (finding 3, option B): the static pin over every
  provider module, and its check against synthetic providers (both: reported with what to build; a missing flag
  counts as reading stderr; the flag False, or no `start_failed`: not reported). The Codex row ("decides from its
  protocol", the flag flipped) is caught by it.
- Sol's review of 6115ce9: `test_with_no_copy_a_stalled_provider_ids_read_never_keeps_a_pass_from_its_reaps`
  (finding 1: every read stalled, the pass reaps and corrects within the bound, the loop's thread never reads the
  file, a second pass holds no second worker); `test_a_provider_ids_file_of_invalid_utf8_is_mains_invalid_record`
  (finding 2: startup and the worker read); `test_a_failed_provider_ids_read_never_costs_a_siblings_record[no copy,
  unreadable through it, its first write failing]` (finding 3). Five rows more (forty-five in all: the look's reread
  on a worker, one read at a time, invalid UTF-8 caught, a strict decoding, a waiting record kept until written),
  two retargeted (the look's reread, a freed reader's next read); each re-applied by hand and caught.
- `test_each_process_s_correction_reads_its_own_text` (a respawn in the pass that reaps).
- `test_a_supervised_settlement_reads_its_pipes_once_and_waits_only_for_its_text[group gone|member left]`.
- `test_a_result_read_with_the_exit_still_settles_the_turn_through_the_node` (unchanged by this PR).

## Mutation rows (scripts/mutation_rows_final_reads.py; keys FRH, FRN, FRP; all against tests/test_final_reads.py)

Twenty-eight rows, each re-applied by hand and caught. Three survived first and their pins were strengthened: the key
(a respawn in the pass that reaps; otherwise a pass with no process prunes the old result anyway), a late result
(checked before a pass prunes it), and the waiting session's other steps (its turn's timeout due then). After Sol's
review: eleven rows for the reader (the wait under the lock, the two starts, a submission that starts a reader, the
bound (retargeted into `collect`), the completion deadline, a busy reader, every reader wedged (it replaces "a full
pool gives a new read up at once"), the pending bound, closed, a freed reader's next read) and three for the provider ids (a failed read, no good copy, the look's reread; the record-from-memory row
retargeted). Two survived first: the good-copy case (a later listing reread refreshed the copy; the failure is now in
the refusal's own pass) and the look's reread (the next listing reread did it; the look is now called alone). The
bound's row is caught as a hang (the never-completing read is never given up), stopped by a 60 s faulthandler exit.
Option 1 added six rows (thirty-four in all): the budget's size (0.25 s, asserted as a number: the pins read the
constant), its grant by each pass's look, its sharing across the pass, the defer once it is spent, and each reap
branch's wait (group gone; members left); "the look starts the readers" was retargeted again. Each re-applied by hand
and caught. Sol's review of f04c435 added six (forty in all): a record, the listing's drop and an open made from the
copy; the correction's worker read with no copy; a mark that waits; the look writing what waited. Four were
retargeted (the fresh start's record, a failed read keeping the copy, "not written" now meaning written from `{}`, a
submission starting a reader). Each re-applied by hand and caught. Five existing rows of scripts/steering-mutation-check.py whose anchors this PR's lines had moved (A3, C1,
C1R5 S2, C3-2b-3b C, C3-2b-4c Q1) are re-anchored with the same mutation; each re-applied and caught.

## Not proven, or done differently

- The PIPE reads and probes stay under the lock (the orchestrator's ruling; nonblocking, 4 MiB per read).
- **Correction: the earlier "one timing difference" was NOT acceptable.** An earlier version of these notes called it
  harmless: a process that ends inside a pass, after its look (the host stopped it in that pass: a close or a timeout
  of a Claude process that was never ready; or it exited between the look and its reap), was released and settled one
  pass later than on main. That was wrong: tests/test_structured_results.py's three goldens against
  tests/fixtures/schema_free_main.json failed on it (a timed-out never-ready process, its checkout freed a tick late,
  so a sibling's delivery came a tick late), at 692331a already; they had not been run. The budget above (option 1)
  removes it for a prompt read: the goldens pass, untouched. What remains: a STALLED read in that case (past the pass's
  0.25 s) still defers its reap to a later pass; that is a stall main would have waited out under the lock.
- **Limit (the orchestrator's decision on Sol's review of f04c435, finding 3: option B): on the live `start_failed`
  path a stderr-dependent start-mode correction is NOT supported.** `_on_event` (left untouched: the frame-path PR
  that changes it is in review) applies the correction, saves the state and publishes the failure in one step, with
  no deferral; a correction still waiting for its stderr text past the pass's 0.25 s budget would be lost there. No
  provider on main has both: Codex is the only one that raises `start_failed`, and it decides from its protocol alone
  (`start_mode_reads_stderr = False`: its refused thread/resume, `_gone`); Claude decides from stderr and never raises
  `start_failed`. A static pin keeps it so (`test_no_provider_that_raises_start_failed_reads_stderr_for_its_start_mode`,
  checked against a synthetic provider with both, and by the Codex row flipping its flag). A future provider that
  needs both must first build **Option A**: when `_correct_start_mode` returns False on that path, stop the process
  but hold the state's save and the failure's publication (with its own detail, not the later reap's "the process
  exited") until a later pass applies the correction, and let no process start for the session meanwhile.
- **Accepted limit (finding 2's last case):** with no copy of the provider ids' file and the file unreadable
  throughout (every read since the node started failed, the worker's within the budget too), a Codex fresh-start mark
  is put on record only once the pass's look can read the file, AFTER the failure was published: a restart in that
  window resumes the refused session once. Main in the same case writes the mark alone (`{id: null}`, from its failed
  read's `{}`), before publishing, and so wipes every other session's record.
- The watchdog pin's timing is real time. Its first form failed about once in eight runs of the real code (a deadline
  that could pass before B's turn was written); its second form could miss the stop (it watched `stopping_since`,
  which B's prompt reap clears) and put the deadline after the wait. Now B's turn is in flight before A starts, B's
  deadline is set from the moment A's read stuck (2 s into a 5 s wait), and the stop is recorded where it is made.
- The pending bound (64) and a closed reader are pinned at the unit level only; a node never has 64 sessions'
  processes ending in one pass under the default `max_live` (4).
- The runner's start still reads the provider ids' file once on its own thread (`enable_final_reads`): no lock is
  held and the loop has not started, so no deadline waits on it; a stall there delays the node's start, as main's
  first read of the file would.
- A host's spawn still stats the stderr log for its offset (`os.path.getsize`) under the lock: that is a start, not a
  final read (outside this PR).

## After main's read-path merge (#140, e1edde3; the orchestrator's merge 52860ba)

The read path's retained tail (DESIGN_NOTES.md, "The shared read path keeps a batch's unprocessed frames") meets
this PR at a process's final reads. The merge's four session_host.py resolutions, reviewed:

- **The session's fields:** both sets, independent. Right.
- **The reap's last reads:** `_defer_tail(s)` first, then the start-mode correction that may wait for its text.
  Main's own order (#140 corrects after `_defer_tail` too). With a tail retained, the release is not proved this pass
  (`_tail_of`), and the next pass's last reads run the correction again: idempotent (`resume` flips once; a Codex
  mark is written once; the stderr result is the same key's, from memory). Right.
- **The release's proof:** not while the final reads wait for their text, nor while a tail is retained, and the group
  proved gone. Either condition HOLDS the token (fenced) for a later pass. Right.
- **The supervised settlement:** `corrected = self._final_reads(...)`; then, a tail retained, return before anything
  of the final reads is recorded; only then `start_mode_due`, then `sup_read`. With a tail, the next pass's
  settlement makes the final reads again (the other PR's design: the tail first, then main's one read). The
  correction then runs a second time: idempotent, as above; its stderr text is the same process's (the key), already
  in memory, or submitted and waited for by that pass's look (`ended`: `not s.sup_read`). The 0.25 s budget is spent
  only by a correction whose text is not in memory; the first pass's wait is bounded by it and changes nothing that
  the retry does not redo. `start_mode_due` is set only from the pass whose settlement goes on, so it is never left
  stale by a deferred one. "Its pipes are read once" now means: once per settlement that completes; a retained tail
  makes the settlement repeat the final reads, by #140's design. Right; no change.
- **One observation, not changed (#140's and main's):** with a tail retained, the correction runs while `s.ready` is
  still as before the tail's frames; a tail holding the process's `ready` would, on main before #140, have been
  handled first. It needs a recoverable fault in the final read itself.
- **Rows.** Re-anchored on the merged text, same mutations, re-applied by hand and caught: "C1R5 S2 a failed final
  read still says the hold" (`test_s2_a_failed_final_read_still_says_the_hold_once`) and "C3-2b-3b C the exit's final
  output is read before it is settled" (its mutant now `corrected = True`; `test_3_final_output_arriving_with_the_exit_
  is_delivered`). "C3-2b-4c Q1 the natural exit is settled before the cleanup stop" stays retired: applied on the
  merged code, it survives the Q1 pins and this PR's supervised pins, since `_sup_cleanup`'s own `sup_settled` guard
  (#140) carries the property; this PR's early return after an unsettled `_settle` is a second carrier, not a reason
  to restore it.
- **"PS2 the look submits the read of an ended process"** (missed by the script on a913c9a): since option 1, the
  reap's budgeted wait submits the read itself and a later pass settles it, so no pin needed the look. Re-pinned
  pass-exact: `test_a_stalled_stderr_read_that_completes_in_time_settles_the_session_as_main` now has the process exit
  before one pass and its read stuck 1 s; that one pass settles it, having waited off the lock. Caught by hand.
- **tests/test_supervised_facts.py's `test_r1_lost_bookkeeping_…` (failing on a913c9a and the merge).** It failed
  only without `AGENT_COMMS_MANAGED` (the builder's shell has it set; 4 to 7 in 10 without it): the shim is killed
  before the CLI's first frame, so the session is never `ready` and the settlement's correction needs the stderr
  text. On a node that text is read on a worker; the pass's look waits for it (bounded, off the lock) and grants the
  pass's 0.25 s budget. The test's `World.step`, documented as "one pass as the loop makes it", made the tick and the
  launch phase but not the look, so nothing waited and the budget was 0: the four fast steps raced the worker's
  scheduling (seen: both workers idle, the job still queued). Production is unaffected: every supervised settlement
  (`apply_proofs`, from the runner's launch phase) follows its pass's look, and the shutdown's settlement makes no
  final read. Fixed in the harness, not the expectation: `World.step` makes the look first, as `pass_once` does.
  Without the variable, 40 of 40 pass; both supervised files, 200 passed. The tests that build their own step
  functions (tick and launch phase) are unchanged and passing; they model a pass without the look.

## After main's read-path follow-ups (#141, 58e8081; the orchestrator's merge c03bd05)

- **The release's proof (the one conflict).** #141 keeps the absence check's answer apart from a retained tail's
  deferral, so the "could not be proved gone" line is not written (nor its clock armed) when the group WAS proved
  gone and only a tail held it. The merge put this PR's stderr wait first in that proof (no absence check while the
  final reads wait for their text): right, but it then left the line's clock to be armed, and the line written after
  the kill grace, by a release held back by the stderr wait alone, about a group no check had looked at. That line
  would be untrue, as A4's would be for a tail. Now the stderr wait, like the tail, neither writes the line nor arms
  its clock; it is bounded (FINAL_READ_SECONDS), and the next pass's real proof arms the clock if the group is still
  there. Pin: `test_a_release_held_only_by_the_stderr_wait_never_says_its_group_could_not_be_proved_gone` (the wait
  across more than the kill grace on the fake clock; then released, no line). Row: "PS2 a release held by the stderr
  wait alone arms no unproved line"; "PS2 a released process without its text takes no proof" retargeted onto the
  proof function.
- **Five rows the script missed on 177aa20 (serially, per row, without AGENT_COMMS_MANAGED).** The cause was the
  harness fix above: with `World.step` making the pass's look, the look had the text before the settlement, so the
  settlement never waited and the waiting branches were not reached; and this PR's early return in
  `finish_observation` made the other builder's Q1 row unreachable.
  - "PS2 a supervised correction that waits is remembered for its process" and "PS2 a supervised settlement waits
    while its correction does": kept, pinned deterministically. `test_a_supervised_settlement_reads_its_pipes_once_…`
    now holds the stderr read stuck from the pass that observes the exit: that pass's settlement waits out the pass's
    0.25 s budget and must defer (pipes read once, the correction remembered for this process, unsettled, nothing
    published, no cleanup stop); the test then lets the read go and a later pass settles it as main. 26 of 26 runs
    pass with and without the variable; each mutant fails it (by hand, `-x`, its key's file only).
  - "PS2 nothing after a waiting settlement runs before it": retired WITH its code. The early return was implied by
    what follows it (the LOST end checks `sup_settled`; `_sup_cleanup` has its own `sup_settled` guard, #140), and it
    hid the other builder's row.
  - "PS1 third review the Q1 cleanup stop waits for the settlement" (the other builder's): reachable again, its
    meaning kept, including a settlement that waits for its stderr text. Caught by hand on its own files (`-x`): by
    `test_r1_one_sessions_…` first, and by its recorded R4 final-reads case; and by this PR's supervised pin (member
    left: "no cleanup stop before it"), anchored to a row of this PR with the same mutation, "PS2 the cleanup stop
    waits for a settlement that waits for its text".
  - "PS2 a supervised launch starts the readers too": retired, implied. `run_attempt` has one caller, the runner's
    launch phase, which only `pass_once` calls, after its look (skipped only when stopping, and then the pass returns
    before its launch phase); the look starts the readers first. The start in `run_attempt` stays as defence for a
    driver that skips the look (the supervised tests' own step functions).

## The independent review of 349a182

- **B1 (blocker), the look reaped a session's leader outside the runner lock: fixed.** `prefetch_final_reads` asked
  `s.child.poll()` with no lock held. `Popen.poll()` REAPS an exited child, freeing its pid, while its group token was
  still STOPPING (`may_signal` True); with a stalled read the loop then waited off the lock, and the watchdog's
  `kill_due` → `_kill_if_due` → `kill()` sent SIGKILL by that number (reproduced through the real loop and watchdog:
  `('SIGKILL', -15, 'hosted-sessions-deadlines')`). On main every `poll()` of a session child is made under the
  runner lock, and a group found gone is fenced (HELD: `may_signal` False) or released in the same hold.
  - **Choice:** the look never probes a process. Reads are submitted only by the locked reap (or the supervised
    settlement), which has already seen the exit under the lock; the look waits off the lock for the reads still
    outstanding. Rejected: an observation that does not reap (`waitid` with WNOWAIT): platform- and `Popen`-
    dependent, and not available to the test children; the locked path already covers it. A prompt read is still
    made and applied in the reap's own tick, through the reap's 0.25 s budget (the goldens pass untouched); a
    stalled read costs that budget under the lock once per pass (the bound already accepted), and its reap is HELD
    in that same hold (no signal by number), then the next pass's look waits for the rest. Every file read stays on a
    worker. Hard requirement met: no call that can reap a session's child is made outside the runner lock in this PR.
  - **The signal sites (defence in depth): not changed.** Skipping a leader already reaped at `kill()`/
    `terminate()` would change main where the leader is reaped under the lock and members of its group live on
    (main's stop of a leader that went leaving members signals the group by number then, its pgid held by them): not
    identical when the leader is alive in the sense that matters. The invariant is kept by `may_signal` (HELD) at
    every site, which the locked reap sets in the same hold as its `poll()`.
  - **Everything this PR does to `s.child` outside the runner lock** (after the fix): the look reads
    `s.child is not None` and the key (`_stderr_key`: the session id, its incarnation, the child object's identity,
    the log offset); the reader's dictionaries hold that key (hash and equality of the child object: identity). No
    call on the process. The readers' start, the provider ids' helpers and the workers touch no session child.
  - **Pins.** `test_a_never_ready_process_timed_out_with_its_stderr_a_fifo_is_never_signalled_once_reaped` (a real
    stand-in, a never-ready turn timed out at 1 s, the kill grace 1 s, the stderr log a FIFO nobody writes, the real
    loop and watchdog: every `poll()` of the child made by the thread holding the runner lock; no signal to its group
    once its leader is reaped: the empty list main gives; `kill(pid, 0)` probes are not signals and are not counted).
    `test_no_code_this_pr_runs_off_the_runner_lock_reaps_a_process` (static: the look, every SessionHost method it
    calls, the provider ids' helpers and the reader class make no reaping call; the look calls only listed methods).
    The stalled-read pin reworked: the reap waits its budget, HELD; the next look waits off the lock.
  - **Rows.** "PS2 the look never reaps a process" (a `poll()` put back in the look: caught by both pins); retired with
    its code, "PS2 the look submits the read of an ended process".
- **S1 (should), the live `start_failed` path: runtime guard added.** Beside the static pin (which reads a provider
  module's own code, so a subclass or an imported helper raising `start_failed` would pass it): when the correction
  is not done there, one content-free line, "session <id>: its start-mode correction was skipped: its stderr text was
  not in memory". Pin: `test_a_live_start_failed_whose_correction_is_not_done_says_it_once` (and Codex's real refusal
  says nothing of it). Row: the line removed (the correction kept).
- **N2, every reader wedged: said once for the node.** "every final-reads worker is held by a read that never
  returned: stderr reads are given up at once until one returns", once; "a final-reads worker is free again: stderr
  reads are made again", once when one returns; each read's own line as before. Pin: the wedged-reader test. Rows:
  both lines.
- **N1 (note): one node process per log directory.** The provider ids' copy in memory is the file because this
  host is its one writer: within one node process every writer is the loop's thread, and failed writes or reads leave
  the copy as the file is. Nothing enforces it ACROSS processes: two node processes sharing one `log_dir` would
  overwrite each other's records (main reread the file before each write and kept the other's). Main's state file
  (`node-sessions.json`) already assumes one node process per directory, so this is a stated assumption, not a new
  one.
- **N3 (note): the pins that depend on timing, and their margins.** The budget pins measure the locked wait against
  0.25 s with a 0.15 s margin (and 0.02 s under it); the prompt-read same-tick reap needs a worker to answer within the
  0.25 s budget (a local file: microseconds, plus a thread's wake-up); the watchdog pins allow its interval plus
  0.5 s; the stalled-read pin asserts the locked pass under the budget plus 0.45 s and the next pass at least 0.4 s of
  waiting. All passed under `-n 8` (the reviewer) and here under `-n 4`/`-n 6`. The stall pins inject a slow `open`
  (deterministic) rather than a FIFO; the B1 pin uses a real FIFO, and the reviewer's FIFO probes agree.
- **N4 (note): the loop's own wait.** While a read is stalled, the loop thread (not the watchdog) waits for it off the
  lock up to FINAL_READ_SECONDS (5 s) from its submission, once per newly stalled read: the hub's reports and fetches,
  every other session's writes and starts, and the launch phase wait with it (main waited without bound, under the
  lock, the watchdog included).

## Sol's review of 2901f16: the survivor branch while the text is awaited

- **The finding (blocker): right, fixed.** A leader that exits leaving a member of its group: the locked reap reaps
  the leader, finds the member by its probe and, its stderr text not in memory, waits (the group registered as
  STOPPING, which `may_signal` allows; nothing signalled). On main the reap stops the survivors (SIGTERM by number)
  in the SAME hold as that probe, and later stops are no-ops (`stopping_since` set). Here a stop that came during the
  wait (the self-stop, a close, a cancel, a timeout: `_stop`) sent SIGTERM by number on the older probe (its own
  `group_alive` check finds a group by number, not by identity) and started the stop clock, so the watchdog's
  `_kill_if_due` could send SIGKILL after the grace, the last member possibly gone and its pgid a stranger's: the look's
  wait can put up to FINAL_READ_SECONDS between that probe and the next reap's.
- **As built.** While the reap waits in that branch (`final_read_wait`, no stop clock), `_stop` sends nothing and
  starts no clock (so no KILL can follow); the caller's own bookkeeping (the turn's failure, a session's end) is
  unchanged. The next reap, with the text in memory, probes again and stops the survivors in that same hold (main's
  `_went_by_itself` and stop), or releases a group found gone. The checkout stays fenced throughout (STOPPING). The
  shutdown (`stop_all`, after the loop is joined: no later reap) keeps main's path. Identical when the read is prompt
  (no wait). The three numeric signal sites are `_stop` (TERM), `_kill_if_due` (KILL: needs the stop clock, so it is
  covered) and the shutdown's bulk KILL (main's).
- **Pin.** `test_a_reaped_leaders_survivors_are_never_signalled_on_an_older_probe_while_its_text_is_awaited` (the
  read stuck; the self-stop during the wait; the last member gone; the grace past and `kill_due` run: no TERM, no KILL;
  the next reap releases the group, still no signal). **Row.** "PS2 a waiting survivor branch signals nothing on its
  older probe" (hand-checked with parallel workers: caught at "no signal on the older probe, no stop clock").
- **Sol's review of 5fa0b90 (blocker): the shutdown too. Right, fixed.** The first fix exempted the shutdown, and
  the node's own shutdown steps never asked: the runner's `signal()` sent SIGTERM to every ordinary session whose
  group `may_signal` allows (a STOPPING one included), and its `kill()` and `stop_all`'s bulk KILL sent SIGKILL to
  any group a probe found (a probe by number). Now one predicate, `SessionHost.awaiting_text` (the leader reaped, its
  reap waiting for its text, no stop sent), holds back every numeric signal site: `_stop` (the shutdown's no longer
  exempt), the runner's `signal()` and `kill()`, and `stop_all`'s bulk KILL (each a first step inside main's own
  `may_signal` check, which is unchanged). Ownership is kept: nothing is released on the way; `stop_all`'s final
  release proves the group gone, or keeps it HELD with the session's process handle and its record (C1's rule for a
  group not proved gone at shutdown; a survivor left then is the next node process's recovery's, as for any HELD
  group). Identical to main whenever the read was prompt. Pin:
  `test_a_shutdown_never_signals_a_reaped_leaders_group_whose_text_is_awaited[the node's signal, kill and shutdown |
  a direct shutdown]` (a member alive, the read stuck: no TERM, no KILL at any step; HELD, the handle kept). Rows: each
  of the four sites, and the shutdown's exemption put back; each hand-checked with parallel workers and caught. (A
  first version of this fix rewrote the `may_signal` lines and broke five existing rows' anchors; the repair keeps
  those lines as they were.)