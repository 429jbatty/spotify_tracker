# Testing

Backend tests use Python `unittest`. Frontend verification uses Vitest, Vite build, and ESLint scripts.

## Commands

```bash
make test
```

```bash
cd frontend
npm run test
npm run build
npm run lint
```

Lint should pass; existing shadcn/Radix fast-refresh warnings may appear.

Run `make eval-matching` for the [offline metadata and completion evaluation](matching-evaluation.md).

## Coverage map

| Area | Tests |
| --- | --- |
| Startup and frozen migrations | `test_database_schema.py`, `test_database_migrations.py`, `test_listening_migrations.py`, `test_listening_migration_preflight.py` |
| Playback acceptance, acquisition and replay | `test_listening_plays.py`, `test_listening_ingestion.py`, `test_listening_connector_contracts.py` |
| Recording and album matching, reference selection | `test_listening_resolution.py`, `test_metadata_matching_boundaries.py` |
| Attempt progress, publication, retry and removal | `test_listening_completion.py`, `test_listening_persistence.py` |
| Stable IDs, legacy date precision and scoped owner actions | `test_album_state_contract.py`, `test_api_album_state.py`, `test_api_album_actions.py`, `test_multi_user_album_state.py` |
| Receipt review and profile purge | `test_import_conflict_review.py`, `test_profile_deletion.py` |
| Refresh, artwork and credit projection | `test_metadata_refresh_service.py`, `test_artwork_backfill_service.py`, `test_artwork_cache_service.py`, `test_credit_fact_service.py` |
| OAuth, authorization and public reads | `test_api_profile_authorization.py`, `test_authorization_route_inventory.py`, `test_spotify_oauth_service.py`, `test_api_public_activity.py` |

## Expectations

- Mock Spotify, MusicBrainz, and network-bound artwork calls.
- Add schema and upgrade tests for future changes that affect deployed data.
- Add API tests for any changed request/response contract.
- Add repository tests for persistence behavior and user scoping.
- Add frontend build/lint verification for meaningful frontend changes.
- Documentation-only changes do not require the app test suite, but should pass
  Markdown link/path sanity checks and `git diff --check`.
