# Offline matching evaluation

Run the suite from the repository root with the usual backend virtual environment.
It needs no credentials, network, running application or existing database.

```bash
make eval-matching
make eval-matching ARGS="--verbose --json /tmp/albumary-matching.json"
make eval-matching ARGS="--holdout"
```

The backend CI job runs the same comparison. The JSON report includes observed
and expected positions, reference recording IDs, resolution reasons, crossing
times, changes, source and category summaries, per-operation call counts and
replay time. Times for plays and listens are seconds from the scenario's fixed
start. A mixed scenario contributes to the mixed row only.

## Three separate benchmarks

Use `summary.by_benchmark` in the JSON report. The older combined summary keys
cover labeled scenarios only and are retained for compatibility. A green CI
comparison can still include known failures.

### Production coverage

The [aggregate snapshot](../evals/matching/production.json) records observations
on CT 105 on December 21, 2026 at deployed revision `2029dbd`, also current main
at capture. The acquisition cutoff is December 21 at 00:00 UTC. Every poll play
received before that cutoff is included for the specified source types,
including repeats, conflicts, unavailable providers and non-albums.

| Source | Profiles | Album positions / plays | Any position | Published automatic listens |
| --- | ---: | ---: | ---: | ---: |
| Spotify connection | 3 | 635 / 1,026 (61.9%) | 643 (62.7%) | 13 |
| Last.fm import | 1 | 4,475 / 7,882 (56.8%) | 4,487 (56.9%) | 135 |

Spotify covers December 8–20 UTC. One further play arrived on December 21.
This reconstructs the earlier count without an original event manifest. Stored
decisions may have changed with retries. Spotify ZIP uploads are excluded.
Last.fm includes the entire available import through the cutoff, spanning
December 2016 to December 2026. Its upstream players are unknown. Neither
cohort supports generalization to other users. Avoid pooling their rates.

Album coverage counts the stored `matched_position` reason. Some non-album
groups also carry a position. The second measure includes them. Published
listens are distinct automatic listens linked to sampled plays by credited
attempt events. These observations have no independent correctness labels.
In particular, added positions and crossings need review before calling them
recoveries. Production deltas are informational and never gate CI.

#### Replaying the private sample

The default command automatically uses `.cache/production.json.gz` in this
worktree. In another checkout or CI without that file, it explicitly displays
the aggregate snapshot only. To require a replay, supply the pinned file.

```bash
make eval-matching ARGS="--production .cache/production.json.gz"
```

The [exporter](../evals/matching/capture.py) takes a SQLite path, opens one
read-only transaction and writes compressed JSON to stdout. For an authorized
local database copy, capture to a fresh private file with restrictive permissions.

```bash
mkdir -p .cache
(umask 077 && set -C && .venv/bin/python evals/matching/capture.py "$DB_COPY" > .cache/new-production.json.gz)
```

Profile numbers and relative play offsets replace user IDs and dates. Listening
sequences remain sensitive. Keep the file outside version control and CI
artifacts. The report only contains aggregates for this cohort. The runner
checks the uncompressed SHA-256 fingerprint. Re-exporting from a changed
database creates a different benchmark requiring separate review.

The [position replay](../evals/matching/production.py) runs the production
selector with frozen album, reference, recording evidence and cached source
edition. Recording IDs inferred from a matched track are removed from inputs.
Upstream search, retries and album selection stay fixed. The replay uses the
stored decision as a comparison point. It does not fill gaps by silently
discarding a required source edition.

| Source | Replayed | Position failures covered | Missing source | Outside album replay |
| --- | ---: | ---: | ---: | ---: |
| Spotify | 627 | 158 / 163 | 195 | 204 |
| Last.fm | 5,983 | 1,590 / 1,590 | 101 | 1,798 |

All replayable positions agree at baseline. [Window estimates](../evals/matching/windows.py)
keep stored credits for missing sources and use production timing, restart and
coverage rules separately per source, profile, group and reference. Isolated
reconstruction yields 13 Spotify and 137 Last.fm crossings. It omits legacy
history, other providers, pinned attempt state and publication checks. The
two extra Last.fm crossings occur on separate albums with repeated listens
(7 versus 6 and 2 versus 1). The exact cause remains unverified.
Compare changes against the isolated baseline.

### November parity and validation

See the [November review](november-parity.md) for the 27 historical Spotify
candidates, all 14 discrepancies and the acceptance criteria. The comparator
runs on the private capture. Only aggregate results are available in CI.
The optional `--holdout` flag runs seven additional cases against their own
[baseline](../evals/matching/holdout.json). These stay out of development scores.
The validation baseline includes one missed guest credit and one incorrect
live-to-studio credit, leading to a missed listen and an extra listen.

### Known failures and regression controls

The [labeled snapshot](../evals/matching/baseline.json) records behavior at
`2029dbdc0a6fed054c5cbf08b71fc8fa1b646ca6`. Fixture labels describe intended
outcomes independently. The known failures use reconstructed catalog examples.
Controls use synthetic boundary conditions.

| Benchmark | Cases | Plays | Correct / expected credits | Wrong | Correct / expected listens | Extra |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Known failures | 14 | 114 | 41 / 110 (37.3%) | 0 | 1 / 8 (12.5%) | 0 |
| Regression controls | 26 | 210 | 202 / 202 (100%) | 1 | 13 / 13 (100%) | 1 |

Two further policy probes with 12 plays are reported outside scoring. One
tests the ten-track edition of *Javelin* against the fifteen-track reference.
The other tests a one-track listen mirrored four seconds later.

Adding *Black Messiah* and *Lianne La Havas* changed the labeled denominators.
The previous 12 cases still score 31/87 credits and 1/6 listens.
The initial misses include *No Bad Memories*, *Live at Carnegie Hall*, *IGOR*,
*Led Zeppelin IV* and *The Velvet Underground & Nico*. For *No Bad Memories*
the fixture has 31 plays, 27 expected standard credits and four non-crediting
tracks. Six positions match on main. The extra scored listen is a synthetic
Last.fm repeat carrying a conflicting recording ID. It exposes a false credit
that crosses the threshold. These failures are benchmark results, not fixes.

## How labeled scenarios run

Each scenario creates its own in-memory SQLite engine and application tables.
The [runner](../evals/matching/replay.py) constructs Spotify recent-play and
Last.fm recenttracks payloads, calls the production adapters and validator,
stages acquisition via the repository workflow and runs the production due-event
worker. The worker uses its normal metadata lookup, recording resolution,
reference selection and completion logic. The evaluator reads persisted song
decisions and published listens. It checks that all submitted events survived
ingestion in order. It advances a virtual clock through short batch deferrals,
without simulating long-term retries.

The [offline catalog](../evals/matching/provider.py) supplies MusicBrainz
client responses from each declared catalog. Public music facts are projected
into the response fields that the application consumes. Search for a declared
album returns that group. Declared recording searches and optional ListenBrainz
batches return no extra candidates. Unknown lookups, attempted DNS or socket
connections invalidate the run. These fixtures do not measure live API coverage,
OAuth, download behavior, migrations or provider outages. Replay is serial
because the provider patches are process-wide.

Provider counts measure client invocations including empty lookups. They do
not measure HTTP round trips. Each case starts cold and can reuse the normal
cache within its timeline. Elapsed time includes ingestion and worker execution,
excluding schema setup and final inspection. Timing is diagnostic and is kept
out of the deterministic baseline.

## Scoring and regression rules

- A correct credit requires the expected release group, reference release,
  disc, position and reference recording MBID. The expected recording comes
  from the fixture track at the labeled position. A supplied ID on a scrobble
  is input evidence only. A missing position is a miss when credit was expected
  and a correct abstention otherwise. A misplaced or unexpected credit is wrong.
- Track precision divides correct by all granted credits. Recall divides correct
  by all expected credits. The report separately counts expected credits for
  which the matcher established the correct release group.
- A listen must match the release group and exact threshold-crossing time.
  Counts preserve duplicates. A wrong time is both an extra listen and a missed
  expected listen. The report uses these counts for listen precision and recall.
- CI compares individual outcomes. A lost correct match, new incorrect credit,
  lost expected listen or new false listen fails even if aggregate scores improve.
  Fixture additions, edits and deletions require baseline review. Provider-call
  changes are informational. A worker error or missing response fails the run.
- A change that fixes a known miss can pass. Review and ratchet the baseline
  after accepting improvements so future reversions will be detected.

## Adding cases and reviewing baselines

1. Add an explicit control in [controls.py](../evals/matching/fixtures/controls.py)
   or a public-metadata case under [real](../evals/matching/fixtures/real/).
   Use synthetic timing and never include credentials, user identifiers or
   personal listening exports. The real cases use catalog facts from the
   December 21, 2026 cache. Dates, formats and ranking metadata in the replay
   envelopes are synthetic controls. The cases exercise known editions rather
   than searching the complete MusicBrainz catalog.
2. Check recording IDs, artist credits, slots, bonus tracks and expected
   crossings independently of the matcher. The JSON field `crossing_play`
   uses a one-based input index. A null expected position means the play should
   receive no standard credit. Include a rationale and mark unsettled policy
   questions with `policy: true`. Have a reviewer check labels and source facts.
3. Run the default comparison and inspect each changed outcome. For a new case,
   capture its starting behavior with production code at the target revision.
   Keep a proposed matching fix separate from that baseline.
4. To propose a reviewed replacement, capture to a fresh file in a clean
   checkout. The revision records Git HEAD. The snapshot command never
   overwrites an existing file.

```bash
out=$(mktemp -d)
make eval-matching ARGS="--snapshot $out/proposed.json"
git diff --no-index evals/matching/baseline.json "$out/proposed.json"
```

Review the diff and copy the proposed file into place only when the changes
are understood. Rerun the default command. Never update labels to make an
incorrect result pass. For an alternative comparison use
`make eval-matching ARGS="--baseline /path/to/snapshot.json"`.

## Track identity experiment

The table compares cumulative changes against the same pinned capture and
labeled fixtures. Each row adds one rule. The private column counts credits
among 627 replayable Spotify plays. The projected listen count includes fixed
credits from plays with missing source lists. The last two columns use
independent fixture expectations.

| Rule added | Spotify positions | Projected listens | Known credits / 110 | Known listens / 8 |
| --- | ---: | ---: | ---: | ---: |
| Original matcher | 445 | 13 | 41 | 1 |
| Featured artist suffix | 474 | 14 | 62 | 2 |
| Remaster suffix | 507 | 15 | 72 | 3 |
| Repeated live album label | 520 | 16 | 84 | 4 |
| Recurring joint artist credit | 539 | 18 | 103 | 6 |
| Full-length cut | 539 | 18 | 104 | 7 |

An additional remaster experiment rejected every recording with a variant
label, including catalog notes identifying an original studio mix. It gained
22 positions and no listen. Keeping the entire source title and using the
identical recording ID across editions gained 33 positions and one listen.
This does not broaden matching between different recording IDs.

All 13 shared November sessions retained a projected crossing. Five supported
misses gained one. The sixth failed before selection of a reference, so the
position replay cannot measure it. A separate offline replay of each of the
six sessions used the captured play order, including repeats, and reconstructed
catalog responses. Each completed once, including the sixth via text lookup.
These cold replays omit historical mapping state. A conflicting recording ID
in the private sample stayed unresolved even though the clean fixture could
credit that track.

All 94 new private credits agreed with the recording at the reported source
position and a unique reference recording. No stored credit moved or was
lost. The Last.fm sample had no position changes. No new wrong credit or
false completion appeared in the labeled scenarios. The pre-existing
conflicting-ID control and live-title validation case each still produce
one false listen. Catalog agreement cannot prove the absence of false
positives on unlabeled plays.

Run the command below with the original private capture to repeat the final
comparison. Keep the historical snapshots for before/after reporting.
The six end-to-end regression tests also check recovered positions and
threshold crossings against the labels.

```bash
make eval-matching ARGS="--production .cache/production.json.gz --holdout"
```
