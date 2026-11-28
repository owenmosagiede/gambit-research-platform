# Shared-input publisher rollout and recovery

See specification 28 for the data and phase contract. This document describes a
separately reviewed operations migration, not an installer run by a code release.
No command here authorizes starting a research programme. Keep the user research
hold and closed admission controls in force throughout installation/acceptance.

## Release gates

Use an exact committed source artifact with passing isolated release checks,
hosted validation and saved-science equivalence evidence. Inventory the current
source hashes, service units, job states, free memory/disk/inodes and backup state.
Drain existing accepted work on its original executor. Already accepted paired
requests cannot cross this implementation merely by changing configuration.
Re-preflight unsubmitted programmes; retain their original intended hypotheses
and historical evidence. Do not reroll or edit accepted request envelopes.

## Publisher ownership

Create the system account `gambit-input-preparer` with primary group `gambit` and
no login shell. The mounted `/srv/gambit` remains root-owned. Create
`/srv/gambit/shared-inputs` owned by the publisher, group `gambit`, mode 0750.
Create `artifacts`, `locks`, `staging`, `revoked` and `state` with the same owner
and mode. Create `state/publisher.lock` as publisher:gambit, mode 0640.
Create the separate `requests` child as gambit:gambit, mode 0750: the research
coordinator writes immutable tasks; the publisher reads them. No worker receives
write permission to published artifacts or publisher status.

Install the reviewed service example as `gambit-input-preparer.service`.
The publisher reads the source tree only and writes only the separate output.
It has one CPU of quota and a 1536MiB hard/soft memory ceiling; validate actual
production-shaped build memory before activation. SIGTERM stops claiming tasks
and finishes the active atomic artifact. Never force-kill a scientific worker.

Set `GAMBIT_SHARED_INPUTS_DIR=/srv/gambit/shared-inputs` for both the web/intake
and research-worker services through explicit reviewed drop-ins. Do not set it
on legacy frozen executors. Their existing `ProtectSystem=strict` confinement
also requires `ReadWritePaths=/srv/gambit/shared-inputs/requests`; grant only
that request directory, keeping published artifacts read-only to consumers.
An absent setting retains their old independent
verification behavior; it is not a fallback after a configured artifact fails.
Create `/etc/gambit/shared-inputs-enabled` only after code, permissions, source
fingerprints and publisher commands have been checked. Service installation
alone does not prepare data or submit research.

## Backup and release integration

The reviewed backup control version must include the new source root and drain
the publisher before source reconciliation. It records/restarts only services
that were originally active and takes `state/publisher.lock` before accepting a
consistent copy. Published manifests/data and preparation requests/status are
covered by the encrypted snapshot. Preserve original source captures and all
referenced shared evidence. Temporary build files do not establish readiness.

Install the reviewed `release_server.py` control component separately with
before-images and checksums. Its normal apply and rollback paths drain the
publisher and take its publication lock, so it cannot import half-installed
code. The original queue, backup, source allowlist, writer/executor locking and
health gates remain in force. Ordinary application deployment still never
installs service/runtime/registry changes.

## Acceptance without research execution

Verify all historical job bytes before/after. Confirm both held programme units
remain inactive and their accepted counts remain zero. Using exact frozen source
refs and phase requirements, record preparation tasks through the explicit CLI:

```
tools/prepare_shared_inputs.py --root /srv/gambit/research_platform request --plan /protected/plan.json --phase P1 --output /protected/receipt.json
tools/prepare_shared_inputs.py --root /srv/gambit/research_platform run --limit 1
tools/prepare_shared_inputs.py --root /srv/gambit/research_platform status --receipt /protected/receipt.json
```

The CLI uses the configured separate directory. Run builds as the publisher
account. Request creation and status inspection do not execute P1/P2. P2 requests
add `--request-id` for an existing admitted job and optional exact admission
token; caller-supplied flags cannot replace the authoritative P1 record checks.
Do not create a production P1 trial solely to make an acceptance test pass.

Check READY manifests, original source references, selected chunk hashes and
source witnesses. Repeat a read from another process with raw funding parsers
and Target constructors unavailable; it must consume the same bytes. Verify
website authentication, waiting metrics, worker/publisher heartbeats, library
reader refresh and backup coverage. Report preparation time separately from
research and do not promise a speedup from inclusive timing percentages.

## Recovery and rollback

A failed/invalid task is visible and does not make research succeed or fail
scientifically. Investigate source or publication corruption; never delete a
revocation or rewrite old artifacts to force READY. Resume an exact cancelled
job only through its original version's supported recovery contract.

Before rollback, keep admission closed and drain both producer and research
services. A new accepted request freezes the new implementation and cannot be
silently executed by the old code. Use the controlled source rollback and retained
service/drop-in before-images; remove the new setting only for a fully idle
legacy executor. Retain shared manifests/data referenced by historical jobs and
restore them under their original identities. Restored file signatures may need
explicit external revalidation. Rebuild disposable readiness indexes from the
immutable publications; no numerical result is recreated by editing an index.
