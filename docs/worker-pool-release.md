# Target-bundle pool qualification and controlled release

Implementation work is on the existing worker-pool specification branch. The
pool is disabled by default; the installed production services and held research
programmes are not changed by writing, testing, merging or packaging this code.
Both prerequisite macro programmes have verified complete native receipts (20
annual-change requests and 229 core/trade requests). Their accepted envelopes,
scientific records and original implementation remain immutable.

## Runtime and source permissions

The existing one/two-worker switch retains its meaning. The new mode uses an
independent explicit `GAMBIT_WORKER_POOL_ENABLED=1` and
`GAMBIT_WORKER_POOL_SIZE`; it does not reinterpret the old switch as twenty lanes.
Start qualification at one worker. The initial pool supports individual FX TS
native price recipes and external stored Features
(`external_stored_feature_to_individual_ts`), with Spot or paired modelled Total
Return Targets. CS, carry/value application adapters and separately submitted P2
follow-up requests are blocked; the original request's own P1-to-P2 continuation
is supported. Unsupported modes and
unreviewed executors remain visible blockers, never an unclaimed legacy fallback.

The coordinator owns the registry and commit path. Workers have one CPU-heavy
task each, fixed numerical thread limits and private staging. Linux Landlock
denies content writes outside that staging. A required native libseccomp filter
also denies metadata mutations and cross-process or namespace escape operations;
[Landlock alone does not restrict those metadata calls](https://docs.kernel.org/userspace-api/landlock.html#filesystem-flags).
The native OS library must already be present and qualified with the selected
runtime; this source release does not install it. Missing confinement support
fails closed. RPC adapters alone are not the write boundary. Linux containment
and peer-process checks are required;
there is no unconfined production fallback on an unsupported OS/kernel.

Use a **new** `/srv/gambit/shared-inputs-pool-v2` shelf owned by the trusted
coordinator account (`gambit` on the current host), with qualified private modes
and the same filesystem as the broker's atomic-install staging. The old
`/srv/gambit/shared-inputs` remains owned by its original publisher and is retained
unchanged. Do not chown or relabel old artifacts to let the new broker publish.
Workers cannot publish to either shelf directly. Original data/definition stores
remain read only to producers and research consumers. Credentials are masked
from the service namespace. Claim-private blob staging lives on disk under the
coordinator-owned mode-0700 sibling `/srv/gambit/worker-pool-private`; it shares the
qualified filesystem and grants no worker write access to ROOT. Broker sockets
live in a private runtime directory outside backed-up source trees; sealed
proposal files are ordinary durable files.

The example [service drop-in](../deploy/examples/worker-pool.conf) is review
material, not an installation command. It requires the separate account/path,
preparer exclusion, service permission and resource migration. Existing publisher
and executor locks must exclude competing legacy producer/worker processes.

## Equivalence and measurements

Run the normal full local/hosted release checks with the locked runtime, including
the new claim/broker, exact-view oracle, phase, service and maintenance suites.
Compare legacy full-window verification with the new views on persisted isolated
sources: all horizons, Spot/Total Return, overlapping/nested/disjoint intervals,
phase endpoints, missing data and funding, staleness and SGD successor evidence.
Compare native serial and phased/concurrent complete scientific closures, not
only numerical kernels or another reader of the same new cache. Preserve source,
policy, recipe, pair, horizon, phase and version identities.

On qualified Linux, `tools/benchmark_worker_pool.py --lineage packed_v1 --output REPORT.json` prepares
its own synthetic source-only copy and measures native serial execution against
pool sizes 1, 4, 8, 16 and 20. Each case has the same distinct-recipe roster and a
fresh process/store. The report separates startup/intake from first submission to
verified completion, records P1/P2 outcome mix, CPU, maximum process RSS, I/O block
counts, task counts and scientific closure hashes. Lineage storage is explicitly
selected for fixture creation and both native/pool cases, and recorded in the
report; `packed_v1` is the default, with `--lineage loose` available for comparison.
This is a cold full-batch measurement. Each pool size starts with an empty shared
shelf; verified reuse within the batch is included, and there is no separate warm
throughput case. Report the independently measured warm-view reuse evidence
separately. Both paths poll completion every 0.5 seconds; elapsed time includes
up to one nominal interval of sampling delay. The report records the observer
thread's CPU spent checking health and job states. Total coordinator CPU still
includes that observer; no estimated overhead is subtracted from the measurement.
The per-process RSS figures do not measure aggregate concurrent memory
or qualify a twenty-worker host. The small synthetic fixture
is not a production throughput estimate or a host sizing guarantee. Record the
same measurements on a representative eligible frozen workload, including cold
preparation and verified warm reuse, before raising production concurrency.

Twenty workers is a benchmark target. The proposed 32 dedicated vCPU/64-GiB host
and 2-GiB per-worker starting budget remain unproven sizing assumptions. Do not
buy/resize a host or change its resource limits as part of a source-only release.
Measure cost per completed request using the selected host's actual dated price.

## Backup, deployment and restart

The registry is authoritative coordination state at
`storage/catalog/operations/worker_pool.sqlite3`. Schema migration/version/layout
checks must pass; lost tables or altered constraints are not repaired by creating
an empty replacement. Retain workers, ownership tokens, events and open commit
intents. Application result indexes remain derived from immutable scientific files.

Install the reviewed privileged controller changes separately: `backup_cloud.py`,
`release_server.py` and `worker_pool_state.py`, together with their existing
controller dependencies. The maintenance helper does not import application code.
It pins the reviewed SQL/layout hashes, uses read-only SQL and retains the same
commit fence through copying/replacement. It refuses active/uncertain ownership
and unreconciled intents even if a service manager reports that processes stopped.
The backup inventory retains both shelf generations, registry, claim-private disk
staging and sealed proposals. Failed staging is retained for explicit recovery.

A normal code deployment still requires idle accepted research, the exact-commit
release archive and passing receipt, a verified recovery point covering required
data/control changes, the original 36-hour capture-age rule, and exclusion of active
backups. Preserve failed-attempt timestamps and diagnostics. Qualification does
not authorize resetting backup age or starting a new full backup solely because a
later attempt failed. Source, schema/service migration and capacity activation are
separate reviewed operations; no research programme starts automatically.

Pause new claims and drain every producer/consumer before maintenance. Reconcile
durable commit intents against installed files and native checkpoints, then enter
the existing service/executor/writer locks and registry fence in the documented
order. Never infer drain from an empty queue or one worker heartbeat. Never kill
a kernel or remove a live lock to speed up release or backup.

After coordinator/host restore or restart, fence old sessions and remain paused
until exact current-session reconciliation and explicit resumption. A persistent
environment boolean is not resumption authority. New submissions do not unpause
the pool. Preserve completed results and retry only unfinished authorised work,
with the existing identity/executor and attempt rules. Downgrading to an executor
that cannot understand unfinished pool tasks is blocked before code replacement.


## Explicit recovery controls

The worker heartbeat at `storage/catalog/operations/worker_service.json` reports
`activity.pool.epoch`, `session_id`, mode, active claims, capacity and staging
credits. After a restart, inspect the paused state and recorded process identities
before sending a command. Both commands below target that exact current session;
substitute the inspected values rather than copying an old session from a log.

```sh
python tools/run_research_worker.py --pool-control reconcile --epoch EPOCH --session-id SESSION
python tools/run_research_worker.py --pool-control resume --epoch EPOCH --session-id SESSION --reconciliation-sha256 RECEIPT_SHA256
```

Reconciliation refuses a still-live old worker or unresolved conflicting intent.
Review its returned receipt before resuming. Resume consumes that receipt once and
refuses any intervening ownership change. A timed-out command remains recorded;
inspect its existing command/receipt instead of submitting another command. A
service restart, new submission or persistent environment setting cannot substitute
for these controls. Programme controllers remain held separately.
