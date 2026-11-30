# Two research workers

> The installed bounded mode below remains unchanged. The target-bundle worker
> pool is implemented as a default-off candidate being qualified under
> [10](../specs/10_runtime_recovery_storage.md#planned-target-bundle-worker-pool),
> [28](../specs/28_shared_input_preparation.md#planned-worker-pool-amendment) and
> [23](../specs/23_p1_p2_submit_execution.md#planned-target-bundle-execution).
> See [controlled worker-pool qualification and release](worker-pool-release.md).
> The current two-worker switch below does not enable twenty workers or arbitrary
> paired-return concurrency.

The research service defaults to one worker. To use two, set
`GAMBIT_RESEARCH_WORKERS=2` for the service. Leave one coordinator per
workspace. The coordinator retains the existing executor lock and assigns
unique requests in queue order. Only frozen individual FX price-return jobs
for distinct instruments run concurrently. Other jobs use one lane.

Each subprocess uses a bounded, private cache and revalidates the existing
input witnesses. A shared lock covers verified Feature catalog reads and an
exclusive lock covers Feature publication. The native writer, lineage index
and research record checks still apply. On a normal stop the service stops
claiming work and drains both requests. systemd should signal the coordinator
first (`KillMode=mixed`) and allow it to drain (`TimeoutStopSec=infinity`).

Before activating with an accepted queue, verify the same frozen scientific
implementation and compare saved closures from one and two workers sharing
the same isolated store on the deployment platform. This does not authorize
changing a frozen research envelope or moving it to another implementation.
Review the exact worker-only release under the standard backup and maintenance
locks, drain the current request, and restart the worker with the new setting.
Monitor worker health, both request IDs in the service heartbeat, queue
progress, memory, and the web and paper-trading services.

To return to one worker, drain the coordinator, remove the parallel setting
and restart the service. Successful trials and queued requests stay in the
same store.

## Target-bundle implementation candidate: capacity and rollout

This section records qualification and rollout requirements, not commands to run
against production. Both prerequisite macro programmes have native-verified full
completion: 20 annual-change and 229 core/trade requests. The user then authorised
implementation. The default-off candidate is being qualified; installed services
remain unchanged and further research programmes remain held. Preserve the completed
programmes' frozen plans, original executors and saved results. Meeting the macro
completion gate does not automatically deploy the candidate, resume the held
cross-asset programme or authorise buying/resizing a server.

### Resource and scheduling configuration

The proposed initial benchmark host is 32 dedicated vCPUs, 64 GiB RAM and measured
SSD capacity/bandwidth sufficient for the store. A vCPU is a provider-defined CPU
thread, not necessarily a physical core; record the actual CPU topology, storage
and limits with measurements. This is an unproven sizing estimate, not a guarantee
that twenty workers will fit or produce a twenty-fold gain.

The future deployment configuration must expose the following operational settings
independently of the scientific Research Spec:

| Setting | Initial qualification value or policy |
| --- | --- |
| Pool enabled / worker count | Disabled by default until qualified; progress through 1, 4, 8, 16, 20; worker count zero drains the pool |
| Compute threads per worker | One; explicitly bound numerical-library/OpenMP thread pools to prevent nested oversubscription |
| In-flight work | One CPU-heavy preparation or research task per worker; one build owner per artifact key |
| Worker memory | Start testing a 2-GiB per-worker budget; derive an enforced limit from measured worst-case private memory, native allocations and cache; an exceeded budget blocks safely, never truncates a sample |
| Host reserve | Plan for application/coordinator/commit services, filesystem cache and OS; do not allocate all CPU/RAM to workers; twenty 2-GiB budgets leave 24 GiB of a 64-GiB host outside those budgets |
| Cache / batch size | Explicit per-worker cache byte limit and bounded artifact chunks; evictions affect speed, never scientific content |
| Claim heartbeat / lease | Candidate defaults 10/60 seconds; test delayed heartbeats, revocation and restart before adoption |
| Bundle fairness | Candidate maximum eight consecutive member jobs or 60 seconds of affinity preference when older ready work exists; switch at task-safe boundaries |
| Backpressure | Bound pending preparation, queued task metadata and uncommitted output bytes; preserve authorised scope and job IDs |

A preparation task in the same worker process consumes that worker's CPU/memory
budget. Do not additionally start twenty unaccounted preparer processes. Job state
and metrics distinguish preparation from actual P1/P2 computation. Existing source
and data-version checks, cancellation and publication rules remain required.

### Qualification and operating evidence

Qualify the implemented claim registry, fenced commit broker, series/views,
batched routing and role/permission changes in isolation. No production statistical
experiment is a load test without separate research authorisation. Require the
one-worker/multi-worker parity, crash, cancellation, phase/admission, corruption,
backup/release/restore and compatibility checks specified in 10, 28 and 23, plus
all normal local/hosted release checks on the exact reviewed commit.

Benchmark the same frozen workload at each concurrency setting. Record processor
and disk utilisation, memory peaks/cache charge, cold builds, verified reuse,
missing-input waits, admission/index work, claim/commit contention, accepted jobs,
completed jobs and phase/outcome mix. Report first-submission-to-last-completion
elapsed time and startup/preflight separately. A faster isolated input read or a
larger number of running processes is not proof of higher programme throughput.

The discussion's full cross-asset candidate ceiling was 31,206 feature/pair
requests before eligibility filtering. A one-week campaign goal would require
about 186 completed requests/hour (roughly 15 times the observed 12.5/hour annual
batch). This is a proposed workload/cost objective, not an industry benchmark,
approved service guarantee or forecast for twenty workers. Different eligibility,
horizons, dates, P2 admissions and first-use/reuse mix change execution cost.
Use eligible frozen workload and matched conditions for any claimed speed-up.

Before choosing a host or worker limit, record compute-hour and storage/backup
cost per completed request, with a versioned resource configuration. Provider
prices belong in a dated estimate, not an immutable scientific policy. No machine
purchase, automatic scaling or production configuration change is authorised by
this specification.

### Controlled activation, drain and rollback

A release needs the exact-commit package, scientific equivalence/compatibility
evidence, schema migration and account/permission plan, and recovery coverage for
all newly required control state as well as the authoritative data. Preserve the
original backup capture age, failed-attempt evidence and active-backup exclusion.
Review how the claim registry and commit intents enter backup/restore.

After the macro completion gate and separate release authorisation, stop new
claims, drain/checkpoint every producer and consumer, reconcile pending commits,
then activate the qualified configuration under the established maintenance locks.
Do not kill live kernels or remove locks to achieve quiescence. Increase worker
count only at measured, controlled checkpoints; keep application/library services
responsive. Unexpected operational failures, memory pressure or lost integrity
stop additional claims and require inspection; they do not turn into scientific
rejections or automatic fresh-UUID retries.

To roll back, fence and drain the pool, reconcile durable records and restore
compatible configuration/executors. Preserve committed results, original queued
requests, failures and historical implementations. An old executor must not pick
up incompatible new tasks. Keep restored workers paused until ownership and file/
index/acknowledgement reconciliation completes. All scientific claims remain those
of the original immutable records.
