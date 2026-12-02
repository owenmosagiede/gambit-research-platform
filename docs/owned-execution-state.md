# Owned execution state

The current serial executor retains a verified operational state only while its
existing `research-executor` lock owns an invocation. Frozen submissions and
scientific input verification are separate from this mutable execution state.
Direct/unowned invocations and the optional two-lane executor retain full readers.

## Writers and synchronization

`ResearchJobs._save` publishes immutable events before mutable job projections,
with file and directory synchronization. Its callers hold `research-writer`:

* Worker `_update`, `_horizon`, input-ready binding and wait/error transitions.
  Paired-return execution uses the same helpers.
* API/operator cancellation and resume. Resume changes the attempt UUID.
* Intake/publication recovery through `_received` and `_ensure_recorded`, including
  recovery initiated by an API read of an interrupted initial publication.
* `_poll_shared_inputs`, which rechecks attempt and receipt before requeueing,
  cancelling or blocking waiting work.
* The reviewed queued momentum replacement tool, which requires a drained worker.

Quarantine incidents also invalidate ownership. Input preparers, preparation
display sidecars, identity-index rebuilds and heartbeats do not publish job events.
Restore and migration operations require the existing executor/maintenance locks.

## Claim, check and transition

At claim, the worker fully verifies the selected chain and submission under the
writer lock and repairs an interrupted projection. The owned object records the
attempt, verified sequence/hash, frozen submission and a private progress copy.

Fixed-path witnesses cover the submission, projection, selected attempt directory,
its events directory, verified tail file and quarantine marker. These include
inode/device, mode, size, mtime and ctime and reject symlinks. Witnesses detect a
change; they never establish an event's authority. Unchanged control checks use
two fixed witness collections, without a global writer lock or archive discovery.

Before a transition, the worker takes `research-writer` and rechecks the witness.
Only explicitly worker-owned fields can change. The event and projection retain
their existing format and durable publication order. Memory advances only after
both publications succeed and the new exact head is checked.

A changed witness triggers full verification. The previously verified prefix must
still exist. Ordinary concurrent cancellation first uses bounded incremental
verification: at most eight new events link back to the known tail, and the
selected attempt's bounded directory membership must match exactly. This route
does not discover unrelated history. Missing projections, interrupted publication
and inconsistent controls retain full replay. Verified cancellation can be adopted; other unexpected
transitions or changed attempts end this invocation without stale error-handler
publication. In particular, an event-directory change detects an event published
before a crash prevented its projection update. Ambiguous publication also ends
ownership and leaves authoritative events for recovery.

Waiting for inputs, terminal outcomes, exceptions and lock release end the owned
state. Requeue/resume/restart verifies again, even with an unchanged attempt UUID.
The saved-phase entry-result snapshot keeps its existing independent semantics.

## Controls, audits and measurements

Explicit cancellation remains checkpoint cancellation. Process stop checks are
immediate; service SIGTERM still drains the current submission and claims no next
job. Non-cooperative calculations are not made interruptible by this change.

Full readers remain for claim, recovery, detected inconsistencies and audits.
Unrelated history is no longer continuously audited by routine active checks.
Between-job queue discovery is unchanged. No scientific verifier, P1/P2 access
gate, request identity or existing evidence is weakened or rewritten.

Operational profiles distinguish `attempt.claim_verification`,
`attempt.control_check`, `attempt.head_probe`, `attempt.transition`, and exceptional
`attempt.reconciliation`. `attempt.head_paths` measures fixed checking work.
Intervals are inclusive; nested history/probe timings must not be added together.
Complete request latency, worker invocation spans and external preparation time
must be reported separately for matched CFTC and ETF qualification cases.
