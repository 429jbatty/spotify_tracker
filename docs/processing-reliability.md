# Albumary reliability roadmap

## Roadmap

| Phase | Issues | Outcome |
|---|---|---|
| 1 | 3 | Measure the persistent backlog, throughput and provider use. Alert on stalls and missing data. |
| **1.5** | Deployment reliability | [Preflight, safe recovery, retention, restore tests and independent monitoring](deployment-reliability.md) |
| 2 | 5, 8 | Audit migrated evidence and recovered listens. Decide backfill controls and retry policies. |
| 3 | 1, 2, 4 | Decouple matching from polling. Share MusicBrainz pacing across processes and schedule profiles fairly. |
| 4 | 6, 7 | Separate acquisition and matching progress. Only preview measured statistics. |
| 5 | 9, 10, 11 | Benchmark lookup reuse, SQL and throughput. Add operational controls. |

Keep SQLite authoritative. Preserve evidence, user isolation, replay protection,
album completion rules, resumability and provider limits throughout.

## Phase 1 implementation plan

A scheduled run can finish successfully while newer imports wait behind older
plays. The December 15 investigation found roughly 150,000 untouched migrated
plays ahead of a new import, with 7,774 untouched plays on that import alone.
The operational question is whether individual workloads are making progress.

1. **Measure persistent state.** After all-profile polling and resolution, read
   one consistent SQLite snapshot in an independent session. Reuse the worker's
   active-profile, inclusion and status criteria, separating untouched rows,
   eligible retries and future checks. Use receipt provenance for migrated
   imports. Never infer migration from the age of a song. Report global and
   source-level counts, including zero when work clears. Record time since
   receipt for the oldest eligible play. This includes time spent in backoff.
2. **Expose the baseline.** Send aggregate JSON through the existing journal,
   Alloy and Loki path. Use internal IDs and bounded fields, with no track
   details or new indexed labels. Link Operations to a dedicated dashboard.
   Display recent state separately from per-window matching outcomes and
   provider calls. Estimate drain time only when measured outstanding work
   falls. Keep historic charts available when the latest sample is missing.
3. **Detect silent failure.** Provision production Grafana rules independently
   for missing snapshots, sustained high volume, no resolutions despite due
   work and an import whose untouched count stays positive and flat while
   other sources may still advance. Use existing notification policies.
4. **Verify before changing scheduling.** Test mixed eligibility, timing
   boundaries, cleared sources and failure isolation. Check LogQL against Loki,
   compare aggregate SQL with independent counts and time it at production
   scale. Run the backend suite and validate provisioning scripts. After
   deployment verify fresh samples, totals and alert states in Grafana using
   the [runbook](../deploy/observability/README.md#listening-backlog).

No schema changes, extra provider calls, new workers or processing-policy
changes belong in this phase. Telemetry failures must leave committed work
intact. The 15-minute sampling cadence cannot reveal every short-lived state.
