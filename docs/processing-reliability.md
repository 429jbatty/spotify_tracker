# Albumary reliability roadmap

## Roadmap

| Phase | Issues | Outcome |
|---|---|---|
| 1 | 3 | Measure the persistent backlog, throughput and provider use. Alert on stalls and missing data. |
| **1.5** | Deployment reliability | [Preflight, safe recovery, retention, restore tests and independent monitoring](deployment-reliability.md) |
| 2 | 5, 8 | Defer migrated history, share lookup capacity and bound retries. |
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

## Phase 2 implementation

The December 16 audit found 204,597 unresolved migrated Spotify plays.
The first 29 recovered listens were repeats across five existing albums,
all from one import. That sample supports preserving the evidence and
pausing bulk recovery. It cannot predict the yield of the other imports.

- Scheduled matching skips migration receipts and legacy sources. A new ZIP
  or Last.fm import remains active regardless of how old the plays are.
  This is a selection rule. No event, checkpoint or existing listen is removed.
- Within each 100-play pass, reserve 25 places and six of the existing 24
  MusicBrainz calls for due retries. Either side can borrow unused capacity.
  Interleave profiles and live/import work, oldest due first within each
  retry queue. Immediate import processing stays scoped to its receipt.
- Budget yields and advancing release scans preserve retry progress. An
  untouched overdue retry keeps its place if no call was available. Network
  errors, rate limits and server outages stop new MusicBrainz calls for that
  pass. Failed plays wait 10 minutes, 30 minutes, two hours, then six hours.
  These are eligibility times. The scheduled worker runs every 15 minutes.
- Repeated misses and inconclusive results wait one, seven and 30 days.
  A fourth unsuccessful check parks the play. A newer positive recording
  mapping or that profile's own correction makes it eligible again. Published,
  excluded and conflicting plays remain protected.
- Monitor active, migrated and parked totals separately using the
  [backlog runbook](../deploy/observability/README.md#listening-backlog).
  A drop in active work at rollout represents reclassification. Ignore the
  six-hour drain estimate until its baseline is entirely post-rollout.

### Targeted recovery

For a promising album window, select the owning profile and specific song
event IDs. Run one bounded pass with the application's database configuration
during a quiet period. For example, for profile 7 and three event IDs run

```sh
python -m backend.app.jobs.recheck_plays --user-id 7 101 102 103
```

The command accepts 1–100 IDs. It can revisit parked or migrated plays, uses
normal matching and publication guards, and skips future checks. It commits
decisions and can publish listens. It never enables general backfill.
Repeat only for the chosen IDs when due if a scan needs another pass. Compare
new albums and repeat listens per provider call before expanding recovery.

## Phase 3 implementation

The [paired systemd timers](../deploy/README.md#matcher-rollout-and-rollback)
separate scheduled polling from matching. Polling commits plays and checkpoints
every 15 minutes. The matcher runs one bounded pass, then waits two minutes
after completion. It reads SQLite even when no connections are active. The
Phase 2 selector gives profiles and live/import workloads turns within each
batch. No separate queue or handoff is needed.

Manual syncs and imports retain their immediate matching pass. API requests,
scheduled jobs and operator commands share the same writable `DATA_DIR` on
one host. A file lock protects the next permitted request start in
`.musicbrainz-rate`. The lock covers the request through its response, with a
1.1-second gap before the next call. A 429 extends the shared deadline
using Retry-After. A wait beyond five seconds defers work instead of blocking
a request or deployment drain for the entire cooldown.

Check both the poll completion and matcher snapshot alerts. On the first
rollout, keep the old combined worker unit until the new deploy script can
drain both jobs. The split needs no data conversion.

## Phase 4 import progress

The [import dialog](imports.md) separates the Last.fm sample from the reported
total. During acquisition it shows recorded progress without estimating an
end time. After saving, it shows matching counts and album listens so far.
While open, it checks acquisition every two seconds, ready work every 30
seconds and waiting work every minute. Polling stops on close or when only
finished, parked or review work remains. Closing the dialog leaves processing
running on the server.

## Phase 5 MusicBrainz failures

[MusicBrainz can throttle with HTTP 503](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting).
A 503 with Retry-After sets the shared deadline and stops new calls for the
pass, as does a 429. A 503 without that header reserves a three-second gap
across processes. Play matching may continue with distinct lookups after
the first such response. A second one ends remote work for that pass.
Manual lookup and refresh still stop on the first outage.

The failed lookup remains memoized for the pass and counts against the
24-call limit. Its plays retain their existing retry schedule. Compare
`operation_provider_failure_summary` with attempt totals and resolution
outcomes. A cooldown count measures deferred plays, not HTTP failures.
