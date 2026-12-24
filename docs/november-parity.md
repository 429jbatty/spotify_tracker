# November parity review

The [historical comparator](../evals/matching/november.py) replays the Spotify
connection path at `6234988`, the main revision in early November 2026. This
measures qualification before persistence and metadata enrichment. It makes
no claim about the code deployed on a particular day or older import paths.

See the [proposed parity contract](november-parity-contract.md) for the
upgrade replay, remaining decisions and release criteria.

## Reproduction

```bash
make eval-matching ARGS="--production .cache/production.json.gz --holdout --json .cache/validation.json"
```

Use the private capture described in [matching evaluation](matching-evaluation.md).
Without it, the default run prints saved historical counts. The capture contains
profile-relative event and receipt times, local numeric aliases for album, track
and published listen IDs, plus album type and size. The extended capture keeps
the previous frozen lookup outcomes. Between reads, retries changed six Spotify
and 32 Last.fm explanations. All positions and publication totals stayed stable.
Only native Spotify inputs and links were added after validating the timelines.
The input hash binds the session labels to that specific frozen sample.

The comparator starts empty, groups by profile and acquisition batch, takes
the latest 50 reports, advances the last-play watermark and expires progress
after 48 hours of inactivity. It uses the first observed album type and size
in place of the old remote call. It checks 90% distinct native IDs once at
batch end. The old and current algorithms differ in window anchoring, restart
handling and edition choice. Poll boundaries are inferred from receipt times.
Missing responses and previously filtered plays cannot be reconstructed.

Replaying the original `tracking.py` progress, cleanup and completion functions
from `6234988` on the same reconstructed batches produced the same 27 candidates,
including their qualifying batches and counts. All 13 published automatic listens
shared credited events one-to-one with those candidates. None were ambiguous.
The replay pairs by shared evidence within a profile. Two crossings occurred
on different plays, so identical final timestamps would undercount overlap.
Report projected crossings separately from published sessions. Ambiguous links
do not earn projected credit.

## Adjudication of the 14 additional candidates

These judgments use cached titles, editions, recording IDs, artist credits,
lengths and source positions. There is no independent human sign-off. Each
line below describes one session. The repository contains neither user history
nor the private capture. The session keys in the evaluator fingerprint lists
of indices within the frozen sample. Publishing a new sample requires review.

| Native tracks | Judgment | Decisive evidence |
| --- | --- | --- |
| 11/11 | Supported | All 11 recording IDs align. Joint and solo credits vary. |
| 12/12 | Supported | All 12 IDs align on the same live concert. Venue suffix on every title. |
| 11/11 | Supported | A 292,506 ms opener fits within 1 ms of the full-length cut. The namesake is 236,640 ms. This would give 11/12. |
| 12/12 | Supported | All 12 IDs align. Catalog track credits include the backing band. |
| 30/31 | Supported | 26 distinct source recordings match the 28-slot standard. Four unmatched extras are unnecessary. |
| 8/8 | Supported | Eight identical recording IDs across editions with remaster wording. |
| 7/7 | Unresolved | A component title is within 80 ms of a combined track. Check recording identity. |
| 24/26 | Unresolved | Three abbreviated part names and six length differences beyond tolerance. No verified source edition. |
| 9/10 | Unresolved | The ninth song differs from the standard by 66,666 ms. |
| 10/11 | Metadata | No usable standard in the catalog cache. |
| 15/15 | Metadata | All 15 were provider-unavailable. |
| 21/22 | Metadata | Album metadata conflict. The catalog candidate combines tracks and includes a remix. |
| 18/20 | Edition | Alternate mixes, bonus positions and changed sequence. One of 18 reference slots credited. |
| 13/14 | Edition | 13 credited slots against a 17-track reference containing three additional songs. |

## Acceptance criteria for future changes

- Preserve all 13 existing shared sessions. Demonstrate a correct full-pipeline
  completion for each of the six supported misses. Compare sessions individually.
  A total of 19 alone cannot establish parity.
- Inspect every new, lost and moved credit and every changed listen. Verify
  album identity, reference position, repeat timing and duplicate prevention.
  Require zero new confirmed false completions and no lost correct outcomes.
- Keep the eight unresolved, metadata and edition decisions separate. Review
  outcomes before relabeling. Revisit policy only when a concrete case needs it.
- Run the validation-only cases after developing a candidate. They include
  contradictory recording evidence, near misses, mirrors and repeat crossings.
  Their labels are visible and synthetic, so they are a regression check,
  not a blind estimate of generalization.
- Check provider calls and elapsed time on the same sample and machine.
  Frozen upstream evidence and missing source lists limit the private replay.
  A projected gain still needs an end-to-end scenario before release.
