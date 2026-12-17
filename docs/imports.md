# Imports

Last.fm and Spotify ZIP use the same counted-play validator and acquisition
writer as live Spotify polling. The worker retains a first-origin song event
for each accepted play. A receipt completes when acquisition finishes.
Retained events remain eligible for later resolution independently of the
receipt. [Listening data model](listening-data-model-design.md#process)

## Current entry points

- `POST /api/users/{user_slug}/imports/preview` previews up to five Last.fm pages
  or 1,000 source items using the accepted-play rules. It performs no writes.
  `preview_rows` includes every sampled record, even a now-playing entry.
  `reported_total` is present only when Last.fm supplies a count. The older
  `total_rows` field can contain an estimate.
- `POST /api/users/{user_slug}/imports/commit` queues a finite Last.fm receipt;
  the worker fetches the full requested history.
- `POST /api/users/{user_slug}/imports/spotify/upload` stores and hashes a
  temporary ZIP, queues a receipt and returns before archive parsing.
- `GET /api/users/{user_slug}/imports` shows owned receipt progress.
  For modern receipts, `summary.matching` groups eligible plays into resolved,
  ready, waiting for retry, parked and awaiting review. A resolved play does
  not necessarily complete an album. `provider_delayed` reflects the last
  recorded reason for pending work, independent of current provider health.
  `GET /api/users/{user_slug}/imports/{id}/logs` reads the receipt lifecycle log.
- `POST /api/users/{user_slug}/spotify/sync`, `make track` and `make track-all`
  use the Spotify connection workflow.
- `GET /api/users/{user_slug}/imports/{id}/review` returns the actionable
  conflicts associated with an owned receipt.

Matching runs after the receipt's acquisition commit and can retry independently
of receipt or connection state. `listening/resolution.py` coordinates due work;
`metadata/listening_lookup.py`, `recording_lookup.py` and `reference.py` share
matching rules across sources. See [matching and retries](musicbrainz.md#listening-matching).

## Backend module map

| Task | Start here |
| --- | --- |
| Dispatch import workers and resume queued or interrupted receipts | `services/imports/entrypoints.py` |
| Queue and preview Last.fm imports or acquire finite scrobbles with `LastfmImport` | `services/imports/lastfm.py` and `clients/lastfm.py` |
| Queue a Spotify upload and validate or stream its ZIP | `services/imports/spotify_source.py` and `spotify_archive.py` |
| Resume a Spotify upload with `SpotifyZipImport` and hydrate missing required names with `ZipBatchPreparer` | `services/imports/spotify.py` |
| Build safe import responses and read receipt history | `services/imports/acquisition_receipts.py` and `history.py` |
| Parse, validate and stage counted plays across sources | `services/listening/adapters/`, `services/listening/plays.py` and `services/listening/ingestion.py` |
| Persist sources, original reports and pending resolution | `database/repositories/ingestion_source_repository.py` and `song_event_repository.py` |

The router uses its existing background dispatch. The dispatcher selects an
`ImportHandler` factory by receipt kind, provider and transport. Each receipt
worker captures the source incarnation, generation and checkpoint before
fetching or parsing. `stage_acquisition` rechecks eligibility inside the
handler's fresh `listening_write` unit and stages accepted events, fixed-category
counts and the new checkpoint together. After acquisition, the dispatcher
invokes idempotent artifact cleanup and completes the receipt. Recovery from a
committed `acquired` marker takes that same cleanup path.

Last.fm acquires all fetched pages in one transaction. Bounded chunks reduce SQL
round trips inside that transaction. Only a trusted `acquired` checkpoint can
supply an incremental lower bound. The next fetch includes that boundary second
and the writer handles duplicate plays. The provider documents an exclusive
lower bound, so the request sends one second before the trusted timestamp.
[Last.fm recent tracks](https://www.last.fm/api/show/user.getRecentTracks) An interruption before commit loses the
whole acquisition. An interruption after commit resumes from persisted pending
events without refetching.

Spotify ZIP validates entry count, paths, compression and expansion before
streaming JSON arrays. Each batch stores events and the member/row position
together. Recovery reparses the same verified archive past the saved position.
A missing or invalid archive records a terminal failure. A required-hydration
transport failure keeps the artifact and prior checkpoint for retry. Acquisition
cleans up the temporary file. The receipt retains hash, labels, member count and
file evidence. Accepted events preserve the untouched source object and its
member and row without exposing artifact handles in public receipts.

Native Spotify ZIP names require no provider call. For rows missing a required
name, the preparer checks native replay in a short read transaction and closes
it before using the app-scoped catalog client. Its bounded cache lives for one
run. A replay recheck asks the writer to verify the retained original under the
write lock. A matching report counts as a duplicate, a contradiction records a
bounded diagnostic, and a vanished original rolls back the batch for
re-preparation. Malformed catalog responses leave the ZIP resumable. An
explicit null track slot counts as missing required names. Accepted plays keep
hydration evidence alongside the immutable native payload. Album and recording
matching follow acquisition.

ZIP replay preflight requires an idle worker session, closes its read before catalog hydration, and treats both matches and conflicts as recheck hints. The atomic batch writer remains authoritative; a vanished original triggers one bounded reprepare.

### Retained listening conflicts and receipt counts

Accepted reports are resolved and completed through the shared listening workflow
for Spotify tracking, Spotify ZIP and Last.fm. The import receipt keeps acquisition
counts; its pending, review and completed-listen counts are derived from retained
first-origin events and published attempts. A listen supported by multiple receipts
is counted for each receipt that supplied credited evidence. Duplicate reports do
not change first-origin provenance. Removing a listen removes it from these derived
counts without deleting its source receipt or reports.

`GET /api/users/{user_slug}/imports/{id}/review` lists up to 500 actionable
conflicting events owned by that receipt. Pending metadata and ordinary incomplete
listens are not review items. `POST .../review/{event_id}/dismiss` excludes one
conflict from future completion while preserving its original report. Migrated review
candidates appear with stable legacy references, original dates and diagnostics.
Dismissing one excludes its unpublished owned evidence and preserves sealed
listens. An owner who confirms a separate listen during legacy-overlap review can
enter it manually. Both operations are profile-scoped. Receipt cleanup retains
listening history.
