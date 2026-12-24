# Spotify edition publication

`SPOTIFY_NATIVE_PUBLICATION_ENABLED` defaults to false. The read-only
[shadow job](spotify-shadow.md) is always read-only. Enabling the setting
lets the existing resolution worker publish eligible Spotify editions in
its normal SQLite transaction. There is no new worker, migration or sweep.

## Decision order

1. Rebuild the standard list first, including mixed-source plays. A standard
   completion wins if both paths qualify in the same pass.
2. For a newly applied direct Spotify poll decision, project that profile's
   retained reports for the affected edition using the same edition validator and
   rolling qualifier as shadow mode. A candidate must include an applied
   event. Imports and scrobbles cannot supply Spotify positions.
3. Require one verified MusicBrainz Album group, consistent provider evidence
   and distinct placements. A shorter edition needs a verified release and
   distinct mapped tracks. A track missing a standard position can count on
   a non-shorter list only when the verified edition corroborates its exact
   slot, normalized title and participants. If any track is a bonus on the
   standard, require a different verified release in the same group and
   check every credited source slot for eligibility, title, participants,
   duration within one second and no recording ID disagreement. The source
   track count must match Spotify. Standard bonus credit remains zero.
   A provider URL alone cannot qualify.
4. Check existing publications, repeat boundaries, owner removals and manual
   or migrated history. For a one-track album, a matching report from another
   feed within a known track duration of a direct Spotify play is treated as
   a mirror, including a Spotify ZIP report. Sealed sessions constrain the
   rolling window before it consumes a new opener. This heuristic does not resolve arbitrary clock offsets.
5. Use the existing automatic publisher once. A sealed `spotify-1` attempt
   stores the Spotify album ID, credited slots and track IDs, and the reported
   total including unheard tracks. Its release MBID identifies the catalog
   context. The snapshot records the verified source release separately.
   A native-only credit is resolved as `spotify_native_position` without a
   fabricated standard position. Rebuild remaining standard progress.

Both paths check manual history in the same publication transaction, even
when native publication is disabled. A same-profile, same-album manual
timestamp inside the credited interval holds the prefix for review. A
midnight UTC value may represent a calendar date, so it also covers a
session starting on that UTC date, including a crossing after midnight.
Manual timestamps lack a separate precision field. A real midnight instant
therefore has the same treatment. Each manual entry reserves one prefix.
The worker retains the conflict and its bounds for future rebuilds. A
valid restart remains eligible. Editing or removing a manual listen does
not silently approve a held session.

A retry uses retained reports and the original crossing time. Transient
failures follow existing retry and parking limits. Terminal conflicts stay
held. A fully resolved but rejected edition has no independent retry queue.
An ordinary retry after activation can qualify older pending plays. Turning
the flag off stops new native publications and leaves sealed history intact.

## Offline verification

Run `make test` and `make eval-matching ARGS="--holdout"` with the flag unset
and enabled. With the pinned private capture in place, run
`.venv/bin/python -m evals.matching.publication`. It creates isolated SQLite
databases, reconstructs direct reports from anonymous aliases and relative
play times, substitutes retained lookup evidence at worker planning, then
uses the real apply, qualification and publication paths. This is a cold
replay without production history, original poll scheduling or live lookups.
Missing source lists keep their stored placements. No raw data is committed.

On 1,026 plays, 18 standard publications retained their group and time and
two more qualified on verified editions, Billie Eilish and OFFLINE!
Seven of 27 November sessions remained unpublished. They include
three missing/conflicting metadata cases, three unresolved programs
and Lianne La Havas. The separate [upgrade replay](november-parity-contract.md)
recovers Lianne La Havas when upstream text lookup is available. Do not add
that result to the frozen run. Detection and publication have separate gates.

The frozen publication replay drains profiles in sorted capture order with the
same starting clock for each profile. Production multi-profile selection can
break equal-rank ties in either profile order, so an unscoped replay could make
the comparison depend on incidental cross-profile scheduling. For example,
splitting the last two songs of Hounds of Love across worker batches lets
native publication cross at track 11 of 12, 158 seconds before standard.
The verified source confirms track 3, The Big Sky (special single mix),
which the standard list missed. The last two songs arrived in the same
captured poll. Processing both together lets standard publication win.
Neither order adds a second listen.

### Expanded replay, December 24 UTC

The read-only production capture through 00:04:37 UTC includes the original
1,026 polls plus 443 more. These runs use retained catalog evidence,
including the captured source tracklists. They do not repeat live searches.

| Direct Spotify playback | Automatic listens out of 41 November sessions |
| --- | ---: |
| Stored production history | 19 |
| Standard replay | 27 |
| Native enabled before verified bonus support | 28 |
| Native enabled with verified bonus support | 29 |

All 19 production sessions remain represented. The 12 unpaired sessions
include eight with retry candidates and four requiring review in this
simulation. The replay reconstructs lookup decisions, so these counts
cannot predict which production retries are currently due. The earlier
lookup-enabled run recovered Lianne La Havas and omitted OFFLINE! despite
also reporting 29. The two totals are not directly comparable.

Adding the manual Led Zeppelin IV entry to this replay holds that one
automatic session under both settings. With native enabled, this gives
28 automatic entries and one manual entry. It remains uncertain whether
the owner meant the same performance. November coverage is agreement
with a qualification rule, not ground truth about listening intent.
