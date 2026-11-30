# 28 — Shared funding and return-Target preparation

> Installed mode: a separate publisher prepares shared inputs and research
> consumers cannot build them. The [planned worker-pool amendment](#planned-worker-pool-amendment)
> changes that process boundary only after implementation and qualification under
> [Spec 10](10_runtime_recovery_storage.md#planned-target-bundle-worker-pool).
> Its phase-safe series/view design also extends reuse across compatible windows.
> Neither change is installed or enabled by this document.

This version moves expensive funding-source and Target arithmetic verification
to a separate publisher. It does not change source observations, recipes,
economic Target definitions, horizons, periods, P1/P2 policies or certification.
Original source/Target stores remain authority; shared artifacts are derived,
immutable evidence and read representations. Preparation never starts research.

## Identity and ownership

The version-1 key binds the artifact kind, exact source/Target references,
price/funding snapshots, applicable calendar/endpoint/financing policies,
knowledge cutoff, phase and inclusive/exclusive period, plus the full scientific
implementation and numeric runtime. Funding source evidence is phase independent;
phase readers bound the values returned. Price endpoint artifacts are shared
across horizons for the same source/policy/phase interval. Target artifacts bind
the exact horizon and return basis. Target keys exclude recipe, user family,
direction, request ID and admission, which do not determine the labels.

A publisher-owned directory outside the research root holds artifacts, staging,
per-key locks, revocations, requests and operational status. Workers read complete
artifacts only; coordinator-written requests are separate from publisher-written
data. A source pathname or mutable `verified=true` flag is not a certificate.
Canonical manifests bind output hashes, the exact verifier and dependency file
witnesses. A consumer checks manifests and source witnesses and hashes bounded
chunks it reads. Missing, revoked, changed or corrupt evidence cannot fall back to
heavyweight verification inside a worker.

Source signatures are operational witnesses, not scientific IDs. File relocation
or restore can require operational revalidation without changing the original
data identity. Publication never upgrades archive timestamps into historical PIT
or live certification. Decimal text, statuses, missing values, IDs, original
availability fields and lineage remain exact.

## Publication and recovery

Each artifact has one build owner. The publisher performs the original independent
verification, writes bounded immutable members, rechecks captured dependencies,
flushes data and publishes its manifest last by atomic directory installation.
Only a complete manifest is READY. Competing consumers share the same artifact;
conflicting content under an existing identity is an integrity failure. A failed
task is an operational preparation failure and cannot become a scientific P2
failure or an invented empty sample. Failed work and revocation reasons remain
visible; no age-based source or historical-artifact deletion is introduced.

## Phase and admission boundary

P1 bundles can be prepared ahead of an authorized programme. P2 preparation and
reads require the requesting job's exact frozen plan and authoritative admitted
P1 trial/decision, with a usable direction and successful existing prechecks.
Paired execution completes every P1 branch before P2 sample access. A P2 spot
dependency may support an admitted total-return relationship at that horizon;
total-return preparation itself requires total-return admission.

An artifact prepared for one job never grants another job P2 access. The consumer
verifies the latter job's own admission before decoding P2 values. Anchors, entries
and exits remain within the permitted phase. SGD's next-fixing date-only witness
retains a null rate; no later fixing value is supplied to earlier arithmetic.
The preparer does not align Features, fit a model or issue scientific decisions.

## Research lifecycle

Submission and workers perform short deterministic readiness checks, never builds.
Missing inputs generate idempotent preparation requests. A worker records an
explicit nonterminal waiting state and releases execution capacity. Only the
research coordinator changes scientific job state. It resumes the same request
and attempt when its exact requirements are READY, preserving committed P1,
admission and directions. Cancelled waiting work never resumes automatically.
Preparation failure/integrity issues remain explicit blockers. Metrics distinguish
preparation/waiting from actual research execution.

## Equivalence and release requirements

Compare legacy and shared modes on isolated persisted sources, including paired
Spot/Total Return branches. Require equal original input references, numerical
samples, row IDs, exclusions, source lineage, metrics, decisions and evidence.
Only verified implementation-derived identities may be mapped; no provenance or
scientific differences are silently dropped. Test admission, phase boundaries,
corruption, changed witnesses, concurrent publication, cancellation and restart.
Warm consumers must call neither raw funding parsers nor Target reconstruction.
Report cold preparation, waiting, warm execution and complete elapsed time.

The adapter change creates a new implementation fingerprint. Existing accepted
paired jobs retain their original executor; they cannot silently cross this
release. Re-preflight unsubmitted programmes under the new implementation and
preserve existing historical records. Service/accounts/permissions and expanded
backup coverage require the reviewed operations migration. Backup and release
controllers must drain the publisher and hold its publication lock. A source
merge or successful preparation never starts a research programme.

## Planned worker-pool amendment

Status: **opt-in implementation candidate; default off, not activated**. Spec 10's
macro completion prerequisite is verified; the [release guide](../docs/worker-pool-release.md)
defines the remaining qualification and operations gates. The separate-publisher paragraphs above describe the installed
version. The following amendment permits a pool worker to perform explicitly
claimed preparation and research tasks in different execution contexts. It does
not permit an ordinary consumer read to silently run a missing-input verifier.

### Bundle preparation and ownership

A worker first resolves a bundle's complete dependency graph: funding evidence
where required, phase-safe prices/schedule, spot labels, and modelled total-return
labels. Build dependencies before publishing parents. Acquire claims in a
consistent topological/key order; never retain a parent build lock while waiting
for a child owned by another worker. Cycles are invalid. One current owner builds
each artifact key; other workers reuse the completed artifact or take other work.
A total-return bundle reuses its exact verified spot and funding dependencies.

The role boundary is explicit even if both roles run in the same OS process:

- A **producer task** has a valid build claim and, for P2, a specific current
  admission authority. It runs the independent verifier and proposes an immutable
  publication through the fenced commit broker defined in Spec 10.
- A **research consumer task** has a valid request-phase claim and reads complete,
  verified artifacts/views only. It cannot expand coverage, reconstruct missing
  inputs, mutate shared arrays or write another job's evidence.

Source stores are read-only. Staging is private to the worker/claim. Only the
trusted commit path can install final artifacts or scientific records. Do not
simply grant every process unrestricted write access to the shared shelf. Clear
per-job execution/admission/random state between tasks; bound caches and use
immutable or private values so one recipe cannot alter another recipe's inputs.
The producer cannot fit models, align Features to a job or make scientific
admission/validation decisions as part of preparing common return labels.

### Phase-safe series and exact job views

The installed version keys a Target artifact by its **exact phase interval**.
Consequently overlapping intervals can require separate builds. The proposed
version separates a shared Target series from an exact per-job view:

| Object | Identity and permitted contents |
| --- | --- |
| Source foundation | Exact source/funding snapshots, source policy and verifier/runtime; reusable evidence with phase-safe value readers |
| Phase price series | Exact pair, snapshots, phase, authorised coverage, cutoff and calendar/source policies; no Feature-dependent alignment |
| Phase return series | Exact Target definition, horizon, return basis, price/funding/model references, phase, authorised coverage, cutoff, arithmetic/verifier/runtime and representation format |
| Job view | Series/chunk references, exact frozen request/plan/phase/family/horizon, interval and endpoint rules, exclusions and the requesting job's admission where required |

Series keys exclude recipe, direction, family assignment, worker and request ID.
Coverage and all inputs that affect labels remain explicit in the series identity;
this is not a mutable pair-only cache. Operational claim tokens and consumer
admission records are not determinants of the common return values. Job views
retain the particular scientific authority and cannot be exchanged between jobs.

For an authorised P1 programme, define canonical coverage as the union of its
frozen compatible P1 view intervals for that Target. Record the programme/plan
references that authorise preparation. A larger source history is not permission
to extend coverage or to use more observations in a test. Preserve disjoint
intervals; do not fill an unauthorised gap merely to make one contiguous range.
Materialise each necessary label once into bounded immutable chunks. Different
recipe windows select the appropriate chunks and exact rows rather than replaying
source reconstruction for every overlapping window. Later authorised extensions
publish a new coverage manifest referencing compatible existing chunks; they
never append to or overwrite a READY manifest. Conflicting overlapping rows block.

A view must reproduce the current independent phase verifier exactly. Filter
prediction anchor, entry and exit by the frozen inclusive/exclusive bounds before
values reach a kernel. Retain native missing/invalid/pending statuses, endpoint
rules, original row IDs, ordering, decimal values, source availability/lineage and
boundary exclusions. A longer cached series cannot supply a future endpoint, fill
a missing observation or change a shorter window's maturity/exclusion decision.
Feature/Target alignment and sample sufficiency remain per-job research work.

P1 and P2 series are separate. P2 coverage may include **only intervals/horizons/
return families already authorised by actual admitted P1 relationships**. One
narrow admission cannot authorise a broader union or other unadmitted horizons.
A later admission may authorise a new coverage manifest/chunks; permission and
source bounds must be checked before decoding any additional P2 values. An
existing broad artifact never grants a narrower or different consumer access.
Every consumer validates its own current admission, frozen direction and paired
prechecks before its exact P2 view is opened. Preparing spot as an admitted total-
return dependency retains the current explicit exception; total-return preparation
still requires its own total-return admission.

For example, two AUDUSD 21-day spot P1 jobs with different starts can share a
phase series covering their authorised union, while each receives exactly its
original interval. Reusing the P1 base never opens the 2022+ P2 region. Once a
particular P2 relationship is admitted, another admitted compatible relationship
may reuse its allowed P2 data; a rejected relationship cannot read it.

### Reuse and invalidation contract

Changing only the signal recipe must not cause source/Target reconstruction for a
compatible already-published series/view. A new horizon or return basis can need
new labels while sharing compatible verified prices/funding. Source, policy,
cutoff, phase, numeric implementation or authorised coverage differences require
an explicit compatible identity; pair equality alone is insufficient.

Readers check complete manifests, original source witnesses, dependency ancestry,
chunk hashes and phase/view authority. A failed or revoked artifact remains a
visible operational blocker; it is never treated as an empty sample, a scientific
P2 rejection, or an invitation to silently regenerate in the consumer. A worker
can request a separately claimed producer task after the blocker is investigated.
Restored/relocated sources follow explicit operational revalidation rules without
rewriting scientific source identity. Current version-1 artifacts remain immutable;
new format/implementation artifacts must use versioned descriptors. No blanket
trust or relabelling of an old ready flag is allowed.

### Required proof before replacement of exact-window artifacts

In isolated persisted sources compare each new job view to the independent
original verifier, not merely to another reader of the same new cache. Cover
nested, overlapping, disjoint and single-window requests; all supported horizons;
Spot/Total Return; missing endpoints, partial years, phase edges, leap dates,
funding gaps and SGD's date-only successor witness. Include different cutoffs,
policies/versions and exact P2 admission/paired-family constraints.

Require equal numerical samples, row identities, statuses/exclusions, ordering,
lineage, downstream metrics, directions, decisions and evidence. Compare scientific
identities directly within one implementation. Across an executor/format change,
only reviewed implementation-derived identity mappings are allowed; original
source, policy, Target and historical evidence references cannot be dropped.
Verify frozen randomness and serial/multi-worker parity under Spec 10. Publishing
canonical coverage must never change a job's frozen plan, dates or statistics.

Test simultaneous same-key preparation, a builder crash with waiting consumers,
source mutation during a build, invalid overlapping content, cancellation and
restoration. Measure first preparation separately from subsequent reuse; verify
that compatible later recipes perform no raw-source reconstruction. Record actual
cache hits/misses and reasons, including interval/version differences, rather than
claiming every job on the same pair received a hit.
