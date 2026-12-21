# Offline matching evaluation

Run the suite from the repository root with the usual backend virtual environment.
It needs no credentials, network, running application or existing database.

```bash
make eval-matching
make eval-matching ARGS="--verbose --json /tmp/albumary-matching.json"
```

The backend CI job runs the same comparison. The JSON report includes observed
and expected positions, reference recording IDs, resolution reasons, crossing
times, changes, source and category summaries, per-operation call counts and
replay time. Times for plays and listens are seconds from the scenario's fixed
start. A mixed scenario contributes to the mixed row only.

## Reading the initial baseline

The [snapshot](../evals/matching/baseline.json) records production behavior at
`2029dbdc0a6fed054c5cbf08b71fc8fa1b646ca6`. The labels describe intended outcomes
independently. A passing gate can include known failures.

| Scored scenarios | Correct credits | Wrong credits | Missed credits | Correctly withheld | Correct listens | Extra listens | Missed listens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Spotify | 161 | 0 | 52 | 10 | 11 | 0 | 4 |
| Last.fm | 29 | 1 | 4 | 1 | 1 | 1 | 1 |
| Mixed | 43 | 0 | 0 | 0 | 2 | 0 | 0 |
| Total | 233 | 1 | 56 | 11 | 14 | 1 | 5 |

There are 40 scenarios with 313 inputs. The table excludes two policy probes
with 12 inputs. One probes whether the ten-track edition of *Javelin* should
qualify independently of the fifteen-track reference. The other probes a
one-track listen mirrored four seconds later. Their outcome changes are reported
without failing the gate. The suite deliberately emphasizes difficult cases.
Its percentages cannot estimate production prevalence or generalization.

The initial misses include *No Bad Memories*, *Live at Carnegie Hall*, *IGOR*,
*Led Zeppelin IV* and *The Velvet Underground & Nico*. For *No Bad Memories*
the fixture has 31 plays, 27 expected standard credits and four non-crediting
tracks. Six positions match on main. The extra scored listen is a synthetic
Last.fm repeat carrying a conflicting recording ID. It exposes a false credit
that crosses the threshold. These failures are benchmark results, not fixes.

## What runs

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
