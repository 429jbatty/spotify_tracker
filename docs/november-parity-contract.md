# November parity contract

Draft for approval. PR #88 fixes track matching. Full parity is a separate
release decision. This contract authorizes no change to production or history.

## Unit of comparison

Judge one profile's listening session, using credited event IDs to associate
results. Preserve every existing valid publication, including standard-only
completions. Each supported November session needs one correct album listen.
A different recovered session cannot compensate for a loss. A pairing must
be unique in both directions. Hold uncertain identity, overlapping sessions
and policy disagreements separately. A candidate awaiting identity is
detected but still missing from published history. Count an incorrect group
as a false positive and a miss, and a duplicate as an extra.

## Proposed behavior

1. A coherent direct Spotify album report can qualify independently using
   one album ID, consistent total and distinct track IDs and disc/track
   positions. Reject a contradictory mapping, missing evidence, non-album
   reports and local or excluded plays from this route. Scope by profile
   and edition. This is a detection requirement. It does not prescribe an
   additional writer, attempt table or user-visible status. A scrobble
   mentioning Spotify cannot establish a native list.
2. Independently accept distinct eligible slots on one standard list from
   any supported feed. An expanded Spotify edition can qualify this way.
   Combine mixed-source credits only on that list. Never combine numerators
   across lists. One source reporting the same slot twice contributes one.
3. Require at least ceil(0.9 × eligible slots). Retain the current inclusive
   fixed 48 hours while comparing rolling 48 hours and November inactivity
   separately. A repeat inside an existing window needs fresh independent
   playback starting at the opener strictly after the crossing.
4. Missing or contradictory identity holds a complete native session. Retain
   its evidence across restarts and retry using original play time. No
   visible listen until canonical identity is safe. A provider group link
   cannot resolve contradictory versions, participants, or programs on
   its own. Hold those conflicts and unverified shorter lists for review.
   Avoid double counting reports arriving earlier or later than a sealed session. Respect removals,
   manual history and other users. One-track mirror ambiguity stays open.

## Ship gates

**PR #88.** Preserve all 13 paired sessions and the six reviewed supported
recoveries. Five are measurable by frozen selection and the sixth requires
reconstructed upstream text lookup. Check all six individually through
the worker. Require one listen on retry for No Bad Memories, unchanged
mixed and repeat behavior, no new wrong tracks, false listens or duplicates
on the scored fixtures. Keep existing failures visible.

Run the separate validation set. Inspect each added, lost or moved credit
and every changed listen. Reject loss of a valid credit. Record client calls
and elapsed time on identical inputs and investigate material increases.

For both gates run the actual worker with both sources together, Spotify
first and Last.fm first. Five plus four complementary positions on a ten-track
standard must publish once. Five positions mirrored on both feeds yield zero.
A full mirror shifted by four seconds yields one. A fresh full restart yields
two. Preserve the earlier publication when later reports arrive. A one-track
mirror and a full sequence shifted 27 minutes need separate decisions when
a true restart and a clock error are observationally identical.

**Full parity.** For each approved session require detection and exactly one
correct publication, or an explicitly approved policy exclusion. Account for
all 27 original candidates and the six subsequent direct Spotify cases.
Keep pending and disputed sessions visible in the report. Verify additional
standard-only sessions, conflicting feeds, outages followed by retry, late
mirrors in both orders, true restarts, removals, profile isolation and
concurrent workers before changing publication. Require independently
verified incremental gains on direct reports before adding a separate path.
No new false listens. Verification on ZIP simulations cannot satisfy the
direct Spotify gate. A green matcher test run alone cannot certify parity.

## Decisions before implementation

Approve or revise holding unresolved qualifications outside the library.
Decide whether a shorter or materially different program counts, what proves
independent repeats when feeds disagree, and which time policy should apply.
Keep unresolved cases open until adjudicated. Defer fuzzy matching, duration
expansion and bulk historical recovery.

## Current scorecard and scope

The [original ledger](november-parity.md) labels the 14 candidates beyond
the 13 published sessions. Dispositions are provisional until approved.
The [matcher suite](matching-evaluation.md) and the upgrade check below
test different stages. Never add the results together.

| Evidence | Disposition |
| --- | --- |
| 13 previously published | All 13 retained one-to-one projected crossings. No historical writes tested. |
| 6 supported | All six passed the upgrade and redelivery check below. Five paired in frozen position replay. |
| 2 edition decisions | Billie Eilish shorter program and OFFLINE! alternate program remain open. |
| 3 unresolved | Grid of Points, The Wall and Solid Air require track or program review. |
| 3 metadata gaps | Ed Buys Houses, Alice and Madvillainy require availability or conflict resolution. |
| Later direct reports, 6 candidates | The Heart of Saturday Night, U and fata morgana counted. My World needs guest ordering review. Ungodly Hour and Lean Into Life have unresolved album conflicts. These six are a separate review, outside the pinned automated run. |

On the independent 38,342-play historical comparison, 25 of the 29
November-only sessions exceeded the original fixed window. Seven contained
a later qualifying 48-hour span and 18 did not. This measures potential
coverage inside those sessions. Rolling-window restart and deduplication
can change outcomes. All 22 standard-only sessions used shorter lists.
The ZIP simulation lacks real polling times. Keep time policy separate.

| Three-track example in hours, with immediate polls | Fixed | Rolling | Inactivity |
| --- | --- | --- | --- |
| 1 at 0, 2 at 24, 3 at 48 | yes | yes | yes |
| 1 at 0 and 24, 2 at 40, 3 at 49 | no | yes | yes |
| 1 at 0, 2 at 30, 3 at 60 | no | no | yes |

### Running the PR #88 gate

Use this evaluation checkout with the baseline application from `6761df0`
and a separate trusted PR #88 checkout at `c18f245`. The private capture
must match the pinned SHA-256. From the evaluation checkout run

```sh
make test
.venv/bin/python -m evals.matching.upgrade_replay --candidate ../spotify_tracker-track-identity
```

Also run the following in each checkout with the pinned file available.

```sh
make eval-matching ARGS="--holdout --production .cache/production.json.gz"
```

The [upgrade replay](../evals/matching/upgrade_replay.py) reconstructs
the six retained sequences including repeats, with relative whole seconds,
synthetic identifiers, fixture responses, and one ingestion batch per
album. It checks No Bad Memories against every retained baseline reason
including the last play after November's 30-report prefix. The baseline
creates zero listens on all six isolated SQLite databases. The candidate
worker processes due events eight virtual days later, then receives the
same reports on day 16. Require correct slots, reference recordings,
group and first threshold time and one unchanged listen ID on redelivery.
This does not clone production mapping history, exclusions, manual entries,
scheduler state or unrelated events. It cannot promise a live backfill.

| Session | Reports | Distinct credited slots | Before → retry → redelivery |
| --- | ---: | ---: | --- |
| The Velvet Underground & Nico | 14 | 11 | 0 → 1 → 1 |
| Live at Carnegie Hall | 12 | 12 | 0 → 1 → 1 |
| Lianne La Havas | 11 | 11 | 0 → 1 → 1 |
| Black Messiah | 12 | 12 | 0 → 1 → 1 |
| No Bad Memories | 31 | 27 | 0 → 1 → 1 |
| Led Zeppelin IV | 10 | 8 | 0 → 1 → 1 |

On the pinned replay PR #88 added 94 positions with none lost or moved,
and projected 18 crossings versus 13. Last.fm was unchanged. The offline
Spotify evidence calculation paired all 27 November candidates. It does
not run in production. All 12 scored arrival cases passed. The one-track
mirror still produced two listens in all three orders. The conflicting
scrobble and live-title control remain false positives and IGOR remains
missed. No new scored regressions. On a single matched run the 42-case
suite went from 288 to 224 simulated client calls and 2.33 to 2.32 seconds.
These times exclude external latency and are not a production speed claim.
