# 28 — Shared funding and return-Target preparation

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
