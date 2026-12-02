# Lossless research evidence storage, protocol 1

Research artifact manifests continue to identify the exact canonical decoded
JSON bytes, including their final newline. Their `blob_sha256`, `byte_count`,
format, artifact IDs, trial references and scientific contents do not change.
This is a physical storage protocol, not a scientific policy or a new result.

## Smallest change

Large research payloads can use deterministic gzip (level 6, timestamp zero).
The physical file is `storage/payloads/sha256/XX/PHYSICAL_SHA.bin`. Its filename,
checksum and byte count describe compressed bytes. An immutable commit record at
`storage/catalog/research_payload_encodings/LOGICAL_SHA.json` contains:

- `protocol: gambit_research_evidence_gzip_v1`;
- `logical_sha256` and `decoded_bytes`, matching the unchanged artifact member;
- `physical: {blob_sha256, format: bin, byte_count}`;
- `record_sha256`, the canonical hash of the other record fields.

Without a commit record, readers use the historical `LOGICAL_SHA.json`. With a
record, readers require a valid encoded object; corruption never silently falls
back to a loose copy. Unknown protocols fail closed. A missing activation file
keeps new publication in the old representation. The activation file at
`storage/catalog/research_payload_storage/activation.json` is exactly:

```json
{"gzip_level":6,"minimum_decoded_bytes":65536,"protocol":"gambit_research_evidence_gzip_v1"}
```

This separately reviewed operational activation must follow installation and
qualification of all compatible readers and the deployment/rollback controller
compatibility guard. It is not implicitly installed by an application deploy.
New payloads below 64 KiB, or without a net file-block saving including a catalogue
block, stay loose. Already published loose content is reused; enabling the
writer does not convert existing files. Raw-source payloads and prepared-input
protocols are unchanged, even though raw and research objects share a namespace.

## Publication and reading

The writer streams exactly the existing canonical serialization, preserving
`.17g` float strings, sorted string keys, original row order, nulls, Unicode
escaping and the final newline. It hashes and synchronizes a private stage.
Field-name escaping uses a bounded pure encoding table (256 keys, each at most
256 characters); it contains no execution state or input bindings. Compression streams fixed-size chunks, then compares every reconstructed byte
with that stage and rechecks its identity. The immutable physical object is
installed and synchronized before its encoding record. Artifact manifests are
published afterward using the original logical member. Uncommitted objects and
interrupted temporary files are not ready evidence; failed work is retained for
inspection. Retry verifies immutable existing content rather than replacing it.

Readers bound input and decompression buffers, enforce decoded length while
streaming, and verify both hashes, both lengths, gzip integrity, end-of-stream,
absence of concatenated/trailing data, and stable file/catalogue witnesses.
Selected JSON tables are parsed incrementally. API table pages retain only the
page and count; scatter charts select the same stored indices as before. The
existing CS API response still includes its complete cumulative curve. Optional
chart-publisher size/time limits stay in place. Small JSON materialization is
explicitly bounded. Codec verification never materializes a full large payload.

## Migration boundary and rollback

A historical conversion is a separate operation, with research admissions held
and the existing backup/deployment/preparer/executor/writer coordination intact.
A reviewed finite plan must prove each hash is referenced by research artifacts
and has no non-research references. Unknown, oversized, unparsed or external
catalogue references block eligibility; inspecting only research manifests is
insufficient. Never convert arbitrary files by suffix across the shared CAS.

For each selected object: retain the loose file; create and verify the encoded
object and commit record; resolve every affected artifact/trial reference; test
an independent restored copy without the loose file; establish recoverable
backup coverage of originals and the new representation; only then retire the
redundant loose representation. Preserve conversion journals and original
failed qualification evidence. Repeating a step must verify its prior result.
No scientific record, observation, exclusion, lineage reference or identity may
be deleted or rewritten. A conversion plan is not authorization to prune caches,
reader generations, raw sources or failed operations.

Once compressed-only evidence exists, deployment and rollback require all
compatible readers. A loose-only application cannot be restored directly onto
that store. Restore/reconstruct and independently verify the original loose
representation before such a downgrade. The backup file walker and physical
manifest remain suffix-agnostic; restore qualification must additionally resolve
the logical catalogue using the compatible graph/artifact verifier. Finite
recovery-capsule collectors must include `Payload.closure()` rather than assume
that an artifact member maps to a loose JSON file.

## Qualification and capacity

Measure physical allocated space, apparent bytes, unique inodes, file and
directory counts by storage role before estimating capacity. Benchmark complete
representative CFTC and ETF evidence, including P1/P2, samples, exclusions,
lineage, statistics and metadata. Report compression/decompression/verification
time and fresh-process peak memory separately. Record actual block allocation,
encoding-record overhead, deduplication and bytes per completed request. Weight
capacity projections by the remaining recipe/source composition, and include
unchanged raw/derived data, metadata, temporary publication space, backup staging,
recovery supplements and the existing free-space reserve. The earlier four
samples' gzip ratio is not a whole-store measurement.

Measure repeated fields and embedded information before proposing normalization
or shared scientific objects. This first protocol does neither. Disposable-cache
and redundant-working-copy retention is a separate review; a ready preparation
journal may still depend on its artifact, so removing a cache alone is unsafe.

The owned execution-attempt bookkeeping implementation and all scientific
input verification, P1/P2 access controls and immutable requests remain intact.
Future program continuation must preserve accepted requests and implementation
epochs; never force a frozen request through a different implementation.

The threshold was selected from complete request measurements, rather than the
original four samples. An initial 1 MiB candidate left worthwhile smaller
objects loose. In the same six CFTC and six ETF requests, encoding the 64 KiB to
1 MiB objects recovered an additional 4,198,400 and 7,286,784 allocated bytes,
respectively, including encoding catalogue blocks. That incremental encoding,
exact comparison and publication cost averaged approximately 0.21 s/CFTC request
and 0.36 s/ETF request at the qualification host's limits. These measurements
select the threshold; the final candidate still requires its complete benchmark
and release gates, and they are not a whole-store compression ratio.
