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
  `hosted-sessions-final-reads-<n>`), started by the loop. One job per (session, incarnation, process handle, stderr
  offset). A job that never returns keeps its slot: no worker replaces it. With every slot taken, a new read is given
  up at once (main's unreadable decision, a content-free line). Completions are collected without waiting.
- **When it runs: before the pass's locked section, off the lock.** The loop looks, WITHOUT the runner lock (a first
  version took it briefly, which added a lock hold per pass: tests/test_codex_steering.py r5_04 counts them), for the
  sessions whose process has ended (`poll()`; a supervised one: its exit applied, its correction not made) and never
  confirmed the session, and whose provider reads stderr. The loop's thread is the one that adds and removes sessions
  and replaces process handles, so a stale field (a watchdog's read can make a process `ready`) costs a read nobody
  uses, or a reap that waits a pass, never a result applied to another process. It submits their reads and waits for
  the outstanding ones, each up to its deadline (FINAL_READ_SECONDS, 5 s from its submission); then the pass goes on
  as on main. So main's reap, in the same pass, finds the text in memory: the same decisions,
  reports, saved state and order. A read past its deadline is given up (a content-free line; main's unreadable
  decision), so the wait is once per read, never per pass.
- **Application, under the lock, from memory only.** `_correct_start_mode` looks up the result for the session's
  CURRENT key (incarnation, the exact process handle, the offset): a result for a process since replaced is never
  found, so it is dropped (pruned when its key goes). Then main's body: `said(stderr)`, `resume`, and for a Codex fresh
  start the PROVIDER_FILE record.
- **PROVIDER_FILE (A2).** The host keeps the file's content in memory as it last read or successfully wrote it (only
  this host writes it, through `_write_provider_ids`). The correction's record is made from that copy: the file is
  written as on main, never read on this path.
- **A process that ended after the list was taken (a race).** No result yet: the read is submitted and the step waits
  for the next pass, doing nothing it cannot repeat, with its checkout fenced as on main:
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
  sibling's deadline is never delayed by it: the wait is made with the runner lock let go, so the watchdog takes the
  lock at once; only this node's loop waits (as it would on main, there without bound).
- **Why a thread, not the loop.** An open of a FIFO or of a file on a dead mount stalls the thread that makes it, and
  the loop is the thread whose stall this PR exists to bound (Sol's plan check, item 4). The pool's threads are the
  existing `WatchPool` workers (already in tests/test_hostlog.py THREADS), each in `hostlog.enqueue_only()`; no line
  carries stderr text or an exception's message: the session id, and an exception TYPE or "timed out", at most.
- **A host driven without the runner** (the host's own tests, `recover` on a node with hosting off) keeps main's reads
  in place: `final_reads` is None until the runner enables it (`enable_final_reads`).

## What changed on an ordinary session's path, and why it is main's when the read is prompt

- `SessionRunner.__init__`: `enable_final_reads()` (the pool, not started; the provider ids read once, off any lock).
- `SessionRunner.pass_once`: `prefetch_final_reads()` before the locked section (no lock taken). With nothing ended,
  it submits nothing and waits for nothing.
- `SessionHost._correct_start_mode`: the text from memory (prompt: the same text main read), then main's body.
- `SessionHost._reap`: `final_read_wait` cleared; the members-left branch waits only when the text is not in memory
  (never when the look found it); the release path's `last_reads` the same, its proof held back only then.
- `SessionHost._release`: `hold` (None from every other caller: main's proof).
- `SessionHost._steps`: skips only a session marked waiting.
- `_provider_ids` / `_write_provider_ids` / `_record_fresh_start`: the copy in memory equals the file when only this
  host writes it; a failed write leaves the copy as the file is.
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
  the real watchdog thread: B's self-stop within its interval and 0.5 s while A's stderr open is stuck.
- `test_a_stalled_stderr_read_that_completes_in_time_settles_the_session_as_main`.
- `test_a_read_that_never_completes_is_bounded_and_a_late_result_after_a_respawn_changes_nothing`.
- `test_with_every_reader_held_by_a_wedged_read_a_new_one_is_given_up_at_once` (real FIFOs).
- `test_a_process_that_ended_after_the_look_waits_a_pass_with_its_checkout_fenced[its group gone|members left]`.
- `test_each_process_s_correction_reads_its_own_text` (a respawn in the pass that reaps).
- `test_a_supervised_settlement_reads_its_pipes_once_and_waits_only_for_its_text[group gone|member left]`.
- `test_a_result_read_with_the_exit_still_settles_the_turn_through_the_node` (unchanged by this PR).

## Mutation rows (scripts/mutation_rows_final_reads.py; keys FRH, FRN, FRP; all against tests/test_final_reads.py)

Sixteen rows, each re-applied by hand and caught. Three survived first and their pins were strengthened: the key
(a respawn in the pass that reaps; otherwise a pass with no process prunes the old result anyway), a late result
(checked before a pass prunes it), and the waiting session's other steps (its turn's timeout due then).

## Not proven, or done differently

- The PIPE reads and probes stay under the lock (the orchestrator's ruling; nonblocking, 4 MiB per read).
- **One timing difference, the outcome unchanged.** A process that ends INSIDE a pass, after its look (the host
  stopped it in that pass: a close or a timeout of a Claude process that was never ready; or it exited between the
  look and its reap), has no text in memory at its reap: its release and settlement come one pass later than on main,
  its checkout held until then. The same decisions, reports, state and order; one pass later. A slot it frees then
  frees a pass later too, so a session waiting for that slot starts a pass later. One hosted test that waits for such
  a start with exactly two passes (`test_a_caller_reaches_only_children_it_started_never_its_parents_siblings_or_the_
  humans`) failed once in two full hosted runs; it passed alone, in its file, and in the other run.
- `_on_event` (the live `start_failed`) is untouched: Codex reads no stderr. A future provider that emits
  `start_failed` AND decides from stderr would submit and go on without the correction on that path (no such provider).
- The watchdog pin's timing is real time. Its first form failed about once in eight runs of the real code: its
  deadline (2.5 s from the runner's construction) could pass before B's real process had its turn written, and past
  the self-stop nothing new is written, so B had no turn to stop. B's turn is now in flight before A starts, and the
  deadline is at 6 s (A's read still given up at 1 s, so only a read under the lock could hold the watchdog then).
- A host's spawn still stats the stderr log for its offset (`os.path.getsize`) under the lock: that is a start, not a
  final read (outside this PR).