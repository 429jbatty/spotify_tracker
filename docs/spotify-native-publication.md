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
   slot, normalized title and participants. Hold bonuses, contradictory
   editions and insufficient evidence. A provider URL alone cannot qualify.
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
one verified 14-track Billie Eilish edition qualified against a 17-track
standard. Eight of 27 November sessions remained unpublished. They include
three missing/conflicting metadata cases, three unresolved programs, OFFLINE!
and Lianne La Havas. The separate [upgrade replay](november-parity-contract.md)
recovers Lianne La Havas when upstream text lookup is available. Do not add
that result to the frozen run. Detection and publication have separate gates.
