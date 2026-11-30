# 10 — Runtime, recovery and storage

> 29 November 2026 implementation candidate: the [planned target-bundle worker
> pool](#planned-target-bundle-worker-pool) below defines concurrent preparation
> and P1/P2 execution. Both prerequisite macro rosters have verified complete
> native receipts. The opt-in implementation is being qualified; it is disabled
> by default and has not changed installed production behaviour.
> The original foundation draft below is retained; current bounded execution is
> governed by [23](23_p1_p2_submit_execution.md) and
> [28](28_shared_input_preparation.md) until the new mode passes its release gates.

Status: **review draft v0.2.0; operational implementation deferred**. Dependencies: [01](01_canonical_objects.md), [02](02_data_and_readiness.md), [04](04_experiment_submission.md), [12](12_data_pipeline_and_storage.md) and prescribed stage specifications. This proposal creates no scheduler, database, scientific result, migration or cleanup process.

## Authority and lifecycle

Experiment intent, operational request, resolved dependencies, attempt, trial, result and validation are different objects. The five-input v0.1.0 submission contract remains unchanged. A submission can be recorded before execution exists; only an actual claimed worker with a durable attempt can produce a running state. Scientific rejection or insufficient data is a preserved result; a disk error is an operational failure.

Proposed operational paths are `storage/catalog/submissions/<request_id>.json`, `storage/catalog/attempts/<attempt_id>/events/<event_id>.json` and `storage/catalog/operations/index.sqlite`. Their full state/event schema and APIs are deferred to the bounded submission implementation. Request idempotency scope is the entire platform instance: identical request ID and content returns the original; same ID with different content conflicts. A new request ID may refer to the same experiment and reuse exact compatible results without inventing a second scientific result. Attempt IDs identify actual executions/retries, not recipes. Signal-library groupings retain explicit attempt IDs as well as scientific result references so unresolved/failed work remains visible without a fabricated result. A trial-result idempotency comparison uses scientific_key, outcome, outcome_reason, metrics, artifact_manifests, lineage and exposure_record; operational provenance is excluded. An identical retry preserves the first immutable result row and appends a new runtime attempt link. Different scientific content under the same ID is a conflict, never an overwrite.

Proposed attempt transitions: `recorded → resolving → ready → running → succeeded|failed|cancelled`. Resolution may report `unresolved` or `blocked`; a new attempt/re-resolution event preserves the previous blocker. A scheduler may only move `ready` to `running` with exclusive claim/lease evidence. Worker loss makes completion unknown until reconciliation; it does not mark success. Stage progress is not authoritative scientific status. Exact heartbeat interval, leases, timeouts, cancellation checkpoints and concurrency limits remain deployment decisions before enabling an executor.

## Durable publication protocol

The [legacy ledger](../../Data/docs/global-trial-ledger.md) provides inspected precedent: immutable JSON compact evidence, separate artifacts, SQLite indexes, and file-before-index recovery. The new proposal retains that separation; the [compact artifact contract](../../Data/docs/compact-trial-artifacts.md) shows how exact shared inputs can support replay without copying every aligned history. Neither source proves current legacy integrity.

1. Resolve all immutable input refs and schemas. Obtain the one local writer lock for the affected catalog; computation may be concurrent, publication is serialized. Lock ownership and stale-lock handling require a proven process/lease protocol; never delete a lock because a timeout alone elapsed.
2. Write new blobs under `storage/temporary/<attempt_id>/`, on the same filesystem as their final destination. Flush and fsync bytes, validate checksum, logical row schema/count/order, and required lineage. Content-addressed publication uses create-if-absent/atomic installation; existing matching bytes are reused, conflicting bytes are corruption. Fsync destination directories after installation.
3. Construct and validate the immutable manifest against installed blobs and exact dependency refs. Install the manifest through a same-directory temporary file and atomic no-clobber publication, then fsync its directory. A manifest is the completion marker; readers never inspect uncommitted staging contents.
4. For a trial bundle, publish its artifact evidence first, then its authoritative trial JSON referencing verified installed artifacts. After a P1 trial is durable, publish its separate immutable admission record under `storage/catalog/admission_ledger/records/<admission_id>.json`; admitted/rejected/unresolved is the P1 decision, not P2 validation. Publish P2 validated/failed/unresolved records separately under the Validation Ledger, preserving originating/evaluation trial and exact validation policy/inputs similarly. Never publish an artifact-available flag before evidence exists.
5. In a SQLite immediate transaction, update derived index rows with authoritative paths and hashes. Commit the index only after file durability. Immutable record contents are never edited to match an index. A record file installed before an index failure remains valid and can be indexed by reconciliation.
6. Append the operational completion event only after verifying the scientific publication. Append signal-library links/projections afterward; a missing projection is recoverable from authoritative records and cannot make a failed trial disappear.

Reader contract: ignore temporary paths; resolve only committed manifest references; verify schemas/checksums/reference identities; use one consistent index snapshot and immutable dependencies per request. A stale/missing index may be rebuilt or fall back to exact record lookup. If index and record conflict, the authoritative record/hash wins for repair, but do not silently return inconsistent results. Catalogs on network filesystems or object stores are unsupported until their separate atomicity/locking protocol is designed. A local SQLite implementation may use WAL for concurrent readers; safe shutdown/backup and actual filesystem durability must be tested, not inferred.

An immutable JSON record is either absent or complete. A later artifact attachment is a new immutable attachment/correction event and a derived index update; it does not rewrite scientific result content. A corrected calculation requires a genuine versioned change to its scientific inputs, policy or implementation, which produces the corresponding new bound identity and an explicit supersession relation. Different result content under unchanged scientific inputs remains a conflict; do not fabricate a result ID/version to legitimize it. Never silently erase a failure or replace evidence under the same ID. A reference/annotation correction does not change the meaning of the original trial.

## Failure and recovery matrix

| Interruption or fault | Required visible behavior and repair |
| --- | --- |
| Crash while writing staging blob | No published manifest; trial remains incomplete/failed operationally. Preserve staging until ownership/recovery investigation; no automatic age-based deletion. |
| Blobs installed, manifest absent | Blobs are unreferenced candidates; retry can reuse verified hashes. Do not report a completed materialization. |
| Manifest installed, record/index absent | Reconcile immutable manifest, complete identical deterministic publication and append recovery evidence. No recalculation is required solely to repair indexing. |
| Trial record installed, SQLite commit missing | Re-index the exact record with hash verification; query visibility resumes without mutating the result. |
| Artifact or upstream dependency missing/corrupt | Exact replay unavailable/blocked, not ready; preserve compact result and report the broken ref. Quarantine/access block is operational metadata, not rewritten science. |
| Two publishers, same immutable ID/content | Single winner; loser verifies existing bytes and returns idempotently. |
| Same immutable ID, different semantic content | Hard identity conflict; preserve existing record, reject incoming content and retain diagnostic evidence. |
| Worker lost after scientific commit | Reconcile durable result before retry. Preserve attempt history; never duplicate the scientific result because the worker acknowledgement was lost. |
| Changed policy, code, input snapshot or membership | Create new bound identities and invalidate only affected readiness/descendants. Historical results and their original meaning remain available. Later policy approval/revocation is append-only lifecycle evidence outside the immutable policy definition; never mutate a definition approval marker to determine current eligibility. |
| Signal projection outdated | Rebuild links from authoritative relationship/trial/admission/validation records; do not independently recalculate metrics. |

## Storage and retention

Exact scientific paths, payload addressing, schema entries and proposed Parquet representation are in [12](12_data_pipeline_and_storage.md). Small immutable JSON records are authority. SQLite indexes are query aids; operational coordination tables may contain unrebuildable state, so not every SQLite file is disposable. Definitions remain one authoritative recipe source. Full histories are shared immutable inputs, not copied into every trial artifact. Artifact manifests retain unique detailed evidence and exact reconstruction refs; absence of unique rows is allowed only when the versioned evidence contract guarantees deterministic replay with all dependencies retained.

`storage/cache/` holds accelerators explicitly proven reconstructible. `storage/logs/` holds operational diagnostics, not scientific truth. `storage/temporary/` holds unpublished work with an owner and recovery state. No time-to-live, retention duration, deletion job or guaranteed free-space estimate is defined here. Catalogs, payloads, raw evidence, failures, invalid trials, research-period exposure, lineage and required code/environment refs are retained by default. The existing [inventory](../docs/storage_inventory.md) remains the only measured space report: overlaps and hard links prevent naïve summation or a reclaimable-byte guarantee.

Future backup must capture immutable dependencies plus the authoritative record set and operational state consistently, retain checksums, and demonstrate a restore to a separate root without altering scientific identity. Backup destination, encryption/access policy, retention, recovery-point/time objectives and responsible writer/operator are unresolved. Initial local deployment must explicitly choose them before claiming durable production service. No external transfers or backup writes are authorized by this design document alone.

## Acceptance criteria and gates

The later implementation must test duplicate/conflicting request IDs, competing publication, process termination at every publication boundary, index rebuild from immutable evidence, unreadable/corrupted/missing blobs, disk-full behavior, interrupted late attachments, relocation with matching hashes, stale worker reconciliation and affected-only invalidation. Preserve failed attempts and scientific failures separately throughout. Test deterministic shared-history reuse across multiple asset/horizon trials and full signal-library results including failures. These are implementation acceptance tests, not tests executed by this specification task.

Launch gate: persistent submission and versioned lookup may ship without engines if statuses remain truthful. Real computation additionally requires approved scientific definitions, verified read-only input adapters, readiness and exposure enforcement, safe writer/publication behavior, and one bounded replay comparison. Legacy cleanup or migration remains a separate reviewed action after dependency closure, writer/snapshot verification and restore/replay evidence. No automatic cleanup is scheduled.

## Planned target-bundle worker pool

Status: **opt-in implementation candidate, 29 November 2026; disabled by default
and not activated in production**. Qualification and controlled release are
defined in [the release guide](../docs/worker-pool-release.md).
This section owns scheduling, operational ownership and publication for a local
pool of processes. Spec [28](28_shared_input_preparation.md#planned-worker-pool-amendment)
owns reusable inputs; [23](23_p1_p2_submit_execution.md#planned-target-bundle-execution)
owns the P1/P2 workflow. It introduces no new scientific method or threshold.

### Scope and deferred implementation gate

Version 1 uses one coordinator and a configurable pool on one host and one
qualified local filesystem. Twenty workers is a capacity target, not a required
or currently safe default. Cross-host claims, network filesystems and object-store
publication require a separately qualified protocol; this specification does not
make local file locks distributed locks.

The implementation prerequisite was verified on 29 November 2026: both frozen
programme rosters completed under their original executor:

- `macro-annual-state-changes-20261125-v1` (20 authorised requests);
- `macro-core-trade-20261125-v1` (229 authorised requests).

Check their complete authorised rosters, canonical submission receipts, terminal
job records and saved result closures. Scientific rejection and Failed/Unresolved
validation decisions are preserved outcomes when native execution is complete;
successful execution does not require a signal to pass. Blocked, cancelled,
operationally failed, missing or operationally unresolved requests do not satisfy
this gate. A temporarily empty queue, an
inactive controller or the presence of a completion filename is insufficient.
Do not interrupt, restart, re-enqueue or move their requests to a new executor.
Their original implementations, UUIDs, evidence and failure histories remain intact.
Completion is a prerequisite, not a trigger for an automatic rollout or another
research programme. Source implementation and its synthetic tests do not install
a service, resize a machine or resume research.

### Work and identity model

A **target bundle** is a scheduling/affinity group of compatible input requirements,
not a new scientific experiment or one permanent worker assigned to a pair.
Its compatibility descriptor binds source root, pair, source snapshots, Target
references, horizons/return bases, phase, permitted coverage, calendar/endpoint/
funding policies, knowledge cutoff, scientific implementation and numeric runtime.
Individual immutable artifacts within it have the identities defined by Spec 28.
Recipe, user family and worker assignment do not determine return labels.
Members can require subsets of a bundle's compatible horizons or coverage; grouping
must never expand the horizons or sample delivered to an individual member.

Each membership references an existing canonical request, its frozen plan/spec and
its required views. Grouping never changes that request's identity, samples,
periods, horizons, economic direction or exposure classification. A bundle may
serve many recipes; unrelated input versions or unauthorised phase coverage cannot
be combined for convenience. A changed membership is a new operational scheduling
record, not an edit to a frozen experiment or an excuse to reroll its UUID.

The research scheduling unit is a **request-phase task**: all prescribed P1 branches
for one request, or its eligible P2 branches after P1 completes. It retains existing
per-horizon/per-family checkpoints. Preparation tasks own individual missing
artifact keys and can serve many request-phase tasks. A bundle claim gives affinity;
it does not implicitly claim every member job or grant P2 access.

Operational records must include:

| Record | Required information |
| --- | --- |
| Worker | Unique worker/session ID, host boot identity, process start identity, implementation, capacities, heartbeat and current task |
| Bundle | Compatibility descriptor/version, member references, required artifact/view keys, ordering and fairness counters |
| Task | Stable task ID, canonical request/attempt/phase or artifact key, dependencies, state, eligibility and prior checkpoint references |
| Claim | Owner/session, monotonically increasing fencing token, lease deadline, heartbeat, task and attempt references |
| Proposal | Owner/token, private staging location, frozen input/spec references, output manifests/checksums and expected prior checkpoint |
| Commit | Accepted proposal/token, installed immutable references, index/event acknowledgement and reconciliation state |

Worker IDs, claims and scheduling tokens are operational provenance, never inputs
to scientific identity. Existing scientific constructors remain authoritative.
Every result is traceable to recipe, pair/scope, horizon, return type, phase,
source/Target/input versions, policy/spec, implementation/runtime, request and attempt.

### Atomic ownership and coordinator responsibilities

One coordinator owns a transactional local claim registry and the authoritative
job-state/commit path. Claims are operational authority, separate from rebuildable
research-result indexes. Version 1 uses a dedicated SQLite registry at
`storage/catalog/operations/worker_pool.sqlite3`, with versioned worker, bundle,
membership, task, claim and commit-intent tables. Publish and validate its machine
schema, constraints, migrations and reconciliation protocol before activation.
A `BEGIN IMMEDIATE` compare-and-set transaction acquires a claim with a new fencing
token. Renewal validates its current owner/token and extends the lease without
changing that token; reassignment allocates a larger token. An in-memory queue is
not ownership. Unique constraints permit only one current owner per canonical
request/phase across attempts, and per artifact build key. All registry writers
use the same claim/commit protocol.

Proposed operating defaults are a 10-second worker heartbeat and a 60-second lease;
these are configurable deployment values to validate, not statistical parameters.
Use a coordinator-owned monotonic clock and recorded host/session identity. A
coordinator/host restart invalidates old sessions and requires reconciliation;
wall-clock adjustments must not silently transfer ownership. A missed deadline
marks the task `suspect`, not successful or immediately safe to repeat.

Reassignment requires proof the old process/session has ended, an acknowledged
release, or successful revocation of all its publication authority. Allocate a
larger token. No process may write authoritative final destinations around the
commit path. Thus a late proposal from an old owner can be rejected even if its
computation continued after expiry. Do not unlink a live lock or declare a worker
dead merely because a timer elapsed.

The coordinator schedules and verifies bounded control metadata; it does not run
source reconstruction or statistical kernels. Workers may prepare inputs and
compute trials concurrently. The current whole-execution lock cannot remain a
platform-wide lock around all worker computation. Retain singleton coordination,
per-task/per-key ownership, and short publication/index critical sections.

### Worker loop and scheduling fairness

1. Select the oldest eligible ready task, preferring compatible inputs already
   resident in that worker. Claim a bundle affinity and one task atomically.
2. Verify its immutable descriptor, phase authority and source witnesses. Reuse
   complete artifacts. If inputs are absent, acquire their build claims and run
   an explicit preparation task before entering the research consumer context.
3. If another worker owns an indispensable build, record the dependency wait,
   release research execution capacity and take other ready work. Do not hold a
   research claim or a publication lock while sleeping for another builder.
4. Load the exact permitted views and execute the retained phase kernel. Submit
   scientific checkpoint/result proposals through the commit path.
5. Continue with compatible member jobs while fair, or release affinity and take
   another bundle. Published artifacts remain reusable after worker exit.

Initially allow at most one CPU-heavy task per worker and at most one active build
per artifact key. Bound worker caches and in-flight output memory. The initial
fairness proposal is at most eight consecutive member jobs or 60 seconds of
scheduling preference while older ready bundles exist; an individual running
kernel is not unsafely preempted at this boundary. Waiting dependencies and busy
bundle ownership must not block unrelated ready work. P2 tasks retain their actual
admission age and must not starve behind an endless stream of new P1 tasks.

Pause/cancel prevents new claims for the affected work. Workers check cancellation
at the existing safe checkpoints. Cancellation of a requesting job does not revoke
a valid shared artifact or cancel another authorised consumer. A build with no
remaining authorised consumers may stop safely; its unfinished staging stays
unpublished and visible. Never prepare unadmitted P2 work speculatively.

### Fenced, atomic publication: the shared shelf

Workers have private staging and submit proposals; they cannot directly edit
canonical job/trial/admission/validation records or overwrite another task's
outputs. A trusted commit broker (which may be the coordinator) owns installation
and acknowledgement. Source stores remain read-only to preparation/execution roles.
The production service-account/permission design must enforce this boundary.

The broker must use the current Spec 10 file-before-index protocol, with these
additional concurrency requirements:

1. Take exclusive control of proposal bytes before validation. Workers must not
   retain writable aliases/handles to accepted staging. A bounded streaming copy
   into broker-owned private staging is permitted when needed to enforce this.
   Perform expensive output/schema/hash validation outside the serial commit guard
   against that sealed, immutable proposal. Staging and final destinations must share
   the qualified filesystem for atomic installation.
2. Under the same short guard used for claim revocation/reassignment, verify the
   current owner/token, uncancelled state, expected prior checkpoint and sealed
   file/source witnesses. Keep ownership valid through authoritative installation;
   a check followed by an unguarded rename has a fencing race.
3. Persist a fenced commit intent before authoritative installation. Flush blobs
   and publish a complete manifest/record atomically, using create-if-
   absent/no-clobber installation. Matching scientific content reuses the original
   record; different content under the same scientific identity is a conflict.
4. Commit derived indexes, close the intent and publish durable task/job
   acknowledgements after the immutable files exist. Recovery reconciles open
   intents against installed files before reassigning their tasks. Publish library
   projections afterward. Never announce success or
   READY from temporary files, partial blobs or a worker's completion message.

Ownership tokens cannot legitimise a different scientific result. Retry comparisons
use the native scientific-content rules, excluding operational timestamps/session
metadata where prescribed. Artifact manifests and result references must bind exact
versions; readers cannot substitute a mutable `latest` path or a naked ready flag.

### Crash and retry behaviour

| Failure point | Required recovery |
| --- | --- |
| Before claim or before any durable output | Job stays eligible or becomes suspect; reconcile ownership before reassignment |
| During preparation/computation or private staging | No result is READY; preserve failure/attempt evidence and reclaim only after fencing |
| Blobs installed, manifest absent | Incomplete publication; verify/reuse matching blobs without inventing completion |
| Manifest/scientific record installed, index or acknowledgement absent | Reconcile the original immutable output and acknowledge it; do not rerun completed science solely to repair indexes |
| P1 complete, admission publication interrupted | Reconcile the original P1/admission before authorising P2; never recompute direction from P2 |
| P2 interrupted after some branch checkpoints | Retain completed branches and exposure evidence; retry only genuinely unfinished authorised work through the original identity/executor rules |
| Old worker sends a late proposal | Reject its stale token; never overwrite the current owner's or an earlier completed result |
| Conflicting checksum/content or changed source | Block visibly for investigation; do not select whichever output finished first |

There is at most one accepted scientific publication, not a promise that computation
physically executes exactly once. Crash recovery may repeat unfinished calculation;
idempotent publication prevents duplicate or overwritten completed results. Do not
clear failures, reset exposure or create new request IDs to make retries appear new.
A new execution attempt follows native recovery rules and references its predecessor.
A dependency wait/resume within a valid attempt preserves already committed work.

### Coordination, observability and acceptance

Backups, releases and maintenance must fence new claims and drain **all** producer
and consumer roles before taking a consistent snapshot or changing implementation.
Require durable checkpoints, no active publication and reconciliation of uncertain
claims. Follow the existing control/backup/maintenance lock order; no worker may
hold a commit guard while waiting for those locks. Never infer global quiescence
from one heartbeat or an empty ready queue. Capture the claim registry consistently
with scientific files and indexes; restored sessions start fenced and paused.
Rollback preserves accepted requests and durable results; it cannot silently send
new-format tasks to the old executor. Drain, reconcile and restore compatible
control state before resuming. Preserve failure and backup-attempt history.

Expose per-worker ownership/heartbeat, active preparation versus P1/P2 execution,
ready/blocked queues, artifact build/hit counts, claim/commit waits, admission
latency, memory/CPU/I/O, and immutable completion references. A running coordinator
alone is not running research. End-to-end jobs/hour must include queue/preparation
and be reported separately from kernel time or a warm input-reading benchmark.

Before activation, require isolated local and hosted checks for:

- One-worker/multi-worker equality of samples, row IDs, exclusions, lineage,
  metrics, directions, decisions, evidence and native scientific identities;
  per-job scientific randomness must retain its prescribed seed and ordering,
  never a process-global random stream affected by scheduling.
- Simultaneous claims of the same/different jobs and artifact keys; one valid owner,
  one accepted publication, deterministic conflict detection and no stale commits.
- Crash injection at every publication boundary, coordinator/worker restart,
  delayed heartbeats/clock changes, expired ownership, cancellation and repeated
  delivery. Reconcile completion without duplicate science or unsafe lock deletion.
- Phase leakage/admission failures, paired-branch ordering, overlapping window
  equivalence from Spec 28, source changes/revocation/corruption and memory bounds.
- Concurrent backup/deployment drain, restore, maintenance lock order, rollback and
  preservation of existing accepted-job/implementation authority.
- Representative throughput tests at 1, 4, 8, 16 and 20 workers with the same frozen
  workload and recorded CPU, memory, storage and cost. Increase concurrency only
  while correctness holds and measured throughput benefits. No production research
  is run as a software test without separate user authorisation.

The release package must bind the exact reviewed commit, runtime/dependencies,
permissions, claim/publication schemas, compatibility and replay evidence, recovery
point and operations plan. Source approval or more hardware alone is not activation.
