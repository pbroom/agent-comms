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
- **When it runs: before the pass's locked section, off the lock.** The loop takes the runner lock briefly to list
  the sessions whose process has ended (`poll()`; a supervised one: its exit applied, its final reads not made) and
  never confirmed the session, and whose provider reads stderr; it submits their reads and lets the lock go; it waits
  for the outstanding reads WITHOUT the lock, each up to its deadline (FINAL_READ_SECONDS, 5 s from its submission);
  then the pass goes on as on main. So main's reap, in the same pass, finds the text in memory: the same decisions,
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
  - supervised settlement: its final reads stay unfinished (`sup_read` False) and the settlement ends there; the next
    pass finishes it. The session takes no further step meanwhile (no write, no timer).
- **The bound, and what a session shows meanwhile.** At most FINAL_READ_SECONDS (5 s) after its submission a read is
  given up. Until then the session's turn is unsettled as it is on main between a process's exit and its reap: the
  hub shows the turn still running; nothing new is written or started for the session; its checkout stays fenced. A
  sibling's deadline is never delayed by it: the wait is made with the runner lock let go, so the watchdog takes the
  lock at once; only this node's loop waits (as it would on main, there without bound).


- **Filesystem reads (A1, A2): a bounded reader facility.** A fixed pool of lifecycle threads, in the pattern of
  `WatchPool`/`ReleaseWorkers`: one job per (session, incarnation, process handle), a cap on outstanding jobs, a job
  that never returns keeps its slot (no replacement worker is started for it), completions collected without waiting.
  The loop thread cannot do these reads itself: an open of a FIFO or a dead mount stalls the thread that makes it,
  and the loop is the thread whose stall this PR exists to prevent (Sol's plan check, item 4). Registered in
  tests/test_hostlog.py THREADS; logs through the enqueue-only path; no stderr content, only an exception TYPE.
- **Application under the lock, from memory only.** The result is applied only if the session's incarnation, the
  exact process handle and the settlement phase are still the ones the read was taken for; anything else is dropped.
  The correction and its PROVIDER_FILE record are applied before the failure is published and before a respawn, in
  main's order.
- **The bound.** A read not completed within FINAL_READ_SECONDS (proposed: 5 s) is given up: a content-free line
  (the session id and the exception type or "timed out"), and main's own decision for an unreadable stderr (`""`:
  no correction, except Codex's protocol-only one) is applied. The session is then settled as main settles it after
  a failed read. A wedged job keeps its pool slot (bounded: no growth).
- **Pipe reads (B): capture off the lock, apply under it.** The loop captures each process's bytes with the
  nonblocking `read_lines` before it takes the runner lock, and the frame handling applies them under the lock, in
  order, with the steer cutoff checked at application. This is the shared read path the other builder is changing:
  see the decision below.
</content>
</invoke>
<invoke name="Bash">
<parameter name="command">git add DESIGN_NOTES_FINAL_READS.md