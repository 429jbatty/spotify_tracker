# Import Testing

Use this guide before deploying changes to import behavior.

## Spotify ZIP Regression Tests

Purpose: validate source traceability, raw event storage, Spotify catalog
completion, diagnostics, and cleanup without live Spotify or MusicBrainz calls.

`tests.test_api_imports.ApiImportTests.test_spotify_zip_regression_slice_from_personal_export`
builds a temporary reduced ZIP from a local Spotify Extended Streaming History
export and asserts a known 2015 album-session target. It runs automatically when
`/Users/jacobbattenberg/Downloads/my_spotify_data.zip` exists, or when
`SPOTIFY_IMPORT_REGRESSION_ZIP` points at an equivalent export. Override the
local benchmark guard with `SPOTIFY_IMPORT_REGRESSION_MAX_SECONDS` if the
machine is slower than the default threshold.

Expected coverage:

- Uploaded ZIP metadata is stored: original filename, byte size, SHA-256, ZIP
  member count, and duplicate-session marker when applicable.
- Raw `spotify_streaming_events` rows store `source_file` and `source_index`.
- Re-uploading the same ZIP surfaces the duplicate hash without corrupting
  existing completed imports.
- Similar filenames with different hashes are treated as distinct sources.
- Spotify catalog lookup dedupes track IDs and batches requests, normally in
  chunks of 50.
- Album completion for Spotify-sourced rows uses Spotify album ID and
  `total_tracks` when catalog metadata is available.
- Missing/deleted/unresolved Spotify tracks fall back safely and are logged.
- Diagnostics report raw rows, timestamp range, candidate sessions,
  matched/missing tracks, source row locations, final statuses, and listen IDs.
- Large raw insert fixtures cover more than one insert batch and guard against
  SQLite `too many SQL variables` failures after persisted columns change.
- Import deletion removes raw rows, imported listening events, and album
  listens for the selected session.

Tests must mock Spotify and MusicBrainz at the project wrapper boundary. Unit
and integration tests should not make live external API requests.

## Mock 500-Scrobble Test

Purpose: validate UI behavior, background progress, grouping, review display,
and cleanup without live Last.fm or MusicBrainz.

Expected fixture shape:

- 45 complete album sessions x 8 tracks = 360 scrobbles.
- 20 partial album sessions x 3 tracks = 60 scrobbles.
- 10 unresolvable album sessions x 5 tracks = 50 scrobbles.
- 30 missing-album scrobbles = 30 scrobbles.
- Total: 500 scrobbles.

Expected results:

- 45 derived album listens.
- 10 grouped review candidates.
- 30 missing-album rows.
- No live Last.fm or MusicBrainz calls.
- Import remains visible for inspection until cleanup.

## Live Small-User Test

Purpose: validate real Last.fm paging, real album names, MusicBrainz latency,
metadata cache behavior, and UI progress on a small public account.

Steps:

1. Use the real backend and real `LASTFM_API_KEY`.
2. Find a public Last.fm user with roughly 300-700 total scrobbles.
3. Back up the dev SQLite DB.
4. Ensure user `test` exists.
5. Delete only prior `test` imports for the chosen Last.fm username/session.
6. Preview from the UI and confirm the total is plausible.
7. Start background import and watch status recovery after dialog close/reopen
   and browser refresh.
8. Confirm history, album table, review queue, duplicate preview, and cleanup.

Use a dedicated validation profile for these imports.

## Live Scale Test

Purpose: validate behavior against a realistic larger account such as
`jbatty429`.

Run this only after the mock and small-user tests pass. The current import path
has no request-level cap for commit, so it may import all available newer
scrobbles.

Acceptance checks:

- Progress does not stall at `fetching_metadata 0/N`.
- One-track singles and MusicBrainz `Single` release groups are not created as
  album listens.
- `not_found` metadata cache rows are not retried in a tight loop.
- Review items are grouped and readable.
- Duplicate preview after import shows stored scrobbles as duplicates.
- Deleting the test import removes imported events/listens for that session.

## API Checks

Use a profile owner’s session token in `ALBUMARY_TOKEN` for the import endpoints.

```bash
curl -s -H "Authorization: Bearer $ALBUMARY_TOKEN" http://127.0.0.1:8000/api/users/test/imports | ./.venv/bin/python -m json.tool
```

```bash
curl -s -H "Authorization: Bearer $ALBUMARY_TOKEN" http://127.0.0.1:8000/api/users/test/imports/review | ./.venv/bin/python -m json.tool
```

```bash
curl -s http://127.0.0.1:8000/api/users/test/album-state | ./.venv/bin/python -m json.tool
```

## Required Test Commands

```bash
./.venv/bin/python -m unittest tests.test_api_imports -v
make test
```

Run frontend checks when UI code changes:

```bash
cd frontend
npm run build
npm run lint
```

Lint should pass; existing shadcn/Radix fast-refresh warnings may appear.
