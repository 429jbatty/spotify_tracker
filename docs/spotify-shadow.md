# Spotify qualification in shadow mode

This opt-in job compares retained Spotify reports to automatic library
listens for one profile. It runs independently of acquisition and matching.
No scheduler, migration, credentials, network request or write is needed.
The existing worker remains the only publisher. Unresolved evidence stays
in the original song events and the next run recomputes the comparison.

For the separate disabled-by-default worker flag, see [Spotify publication](spotify-native-publication.md).

## Run

From the repository root, specify an existing SQLite database and one profile.

```sh
.venv/bin/python -m backend.app.jobs.spotify_shadow --database /path/to/spotify_tracker.sqlite --user-id 1
```

The [job](../backend/app/jobs/spotify_shadow.py) opens SQLite with
`mode=ro`, enables `query_only` and uses one snapshot without schema
initialization. It reads the entire direct Spotify timeline for that profile,
including unresolved reports. Time and memory grow with that history.
Use on demand. Default output is aggregate JSON without titles, user or event IDs.

## Review qualified sessions awaiting publication

Add `--holds` for a private, profile-scoped list of unpaired sessions.
Keep this output local. It contains timestamps, event IDs and reasons.
The durable source is the retained poll history. The job derives each
session using the same rolling qualifier, even during a catalog outage.
A later publication removes the corresponding hold on the next read.
Late reports or exclusions can change the derived prefix.

- `retry` lists pending or unmatched reports in `retry_ids`. The normal
  worker already retries due lookups. For an explicitly approved recovery,
  the existing `recheck_plays` job accepts up to 100 IDs from one profile
  and enforces backoff and exclusion rules. The report does not run it.
- `review` means a conflict exists or no unresolved reports remain. Check
  catalog identity and manual history before considering any recovery.
  A hold is evidence of qualification and does not prove a missing listen.

## Interpret the comparison

The [adapter](../backend/app/services/listening/spotify_shadow.py) checks
the original poll payload against retained typed IDs. Excluded, local,
non-music and malformed reports cannot earn a credit. Singles and
compilations cannot qualify. The same album ID must have one consistent
type and total, feasible multi-disc positions, and one-to-one track and
slot assignments. Contradictions invalidate that edition for this snapshot.
An incorrect report can therefore suppress earlier candidates for the same
edition. No qualification decision is persisted.

The [ordered calculation](../backend/app/services/listening/qualification.py)
uses the production threshold, inclusive rolling 48 hours and restart rule.
It operates on one list at a time. Play time and replay key order decide
ties. Replaying a slot adds no credit. The first 90% crossing ends the
prefix. The following labels describe evidence, never authorization to
write history.

- `polls` counts all direct Spotify plays. `eligible_reports` includes
  repeat plays on coherent albums. `conflicting_reports` counts reports
  on inconsistent editions. Other ineligible reports are outside both.
- `automatic_with_poll_credit` counts distinct actual automatic listens
  sharing any retained poll credit, including mixed-source listens.
  `standard_only` counts those with no shared qualifying Spotify credit.
  Pure Last.fm listens and manual and legacy history are outside this comparison.
- `candidates` includes single-track albums. Its dispositions sum to the
  total. `paired` requires unique shared-event overlap in both directions.
  `ambiguous` flags other overlap. A paired result takes precedence over
  any unplaced or conflicting credits in the rest of its prefix.
- Unpaired results are classified first as `conflicting_or_bonus` if a
  conflict or bonus occurs, then `unresolved` if any remaining report lacks
  resolution, otherwise `resolved_unpaired`. Missing categories count as
  zero. None is necessarily a missing listen. Disjoint mirrors and removals
  require separate review. This job cannot adjudicate identity or duplicates.

## Validation on December 22, 2026

| Comparison | Polls | Spotify shadow | November candidates paired | Published or projected sessions paired |
| --- | ---: | ---: | ---: | ---: |
| Original pinned capture | 1,026 | 27 | 27/27 | 18/18 PR #88 projections |
| Read-only live snapshot, three profiles | 1,253 | 34 | 34/34 | 16/16 automatic publications |

These samples overlap. The second row used the same read-only query and
projector in memory on CT 105, without deploying code. November used
reconstructed receipt batches, the last-50 rule and inactivity expiry.
Of 1,171 eligible reports, the 34 prefixes included 11 unpaired with
unresolved evidence, six with conflicts or bonuses and one with resolved
credits. No automatic session with Spotify evidence was lost from the
comparison. A future snapshot can differ after polling or resolution.

With the pinned private capture present, run the following comparison.

```sh
.venv/bin/python -m evals.matching.shadow
```

The sanitized capture lacks complete raw envelopes. This check starts
at edition evidence and verifies all 326 contributing events and their
crossing times against the offline replay. Both paths share the rolling qualifier. Database
tests cover the real adapter, exclusion on removal, mixed progress, retries
and unchanged data before and after the job. See the
[parity contract](november-parity-contract.md) for remaining publication gates.
