Implement group 2 (transaction and tracking-state ownership) in /Users/jacobbattenberg/Documents/github/spotify_tracker-router-boundaries.

You are a Sol High implementation agent. The parent agent will independently review your diff and verification. Read this complete prompt, AGENTS.md, docs/spotify-tracking-code-review.md (group 2), docs/authorization.md, docs/data-layer.md, and docs/spotify-tracking-redesign.md before editing. Read docs/logging.md before changing logs. Use relevant local skills if applicable. Do not spawn more agents.

BASELINE AND SCOPE
- Branch codex/router-boundaries. Baseline commit 1deb207 contains the reviewed app-wide auth migration; df5bbc0 contains the preceding tracking redesign. Source worktree was clean before this prompt was added.
- Full baseline: 407 backend tests, one opt-in live-provider test skipped.
- Implement group 2 only. Do not rename/restructure preparation, checkpoint, provider adapters, root modules, matching rules, or the authentication API (group 3 and other work).
- No schema change, Alembic revision, API/frontend change, new repository class, unit-of-work framework, transaction manager hierarchy, or broad repository consolidation.
- Do not commit, push, deploy, reset/stash unrelated changes, or migrate/adopt any existing local or production database. Work in this worktree only.

EXACT BOUNDARY MAP
1. Generic transaction mechanics:
   - Move SpotifyTrackingRepository.begin_read/begin_write into backend/app/database/transactions.py as small functions taking Session.
   - Remove those methods and the credential repository's begin_write forwarding method; migrate all callers directly.
   - Replace the session.info transaction marker tied to TRACKING_GENERATION with an internal generic marker scoped to the actual SQLAlchemy transaction, not a feature app-state key.
   - No feature repository imports in this module. Preserve real explicit SQLite BEGIN for consistent multi-query reads, BEGIN IMMEDIATE before guarded writes, reuse of a lock already held by the current transaction, and safe handling of callers that already staged/flushed writes.
   - Existing no-op UPDATE promotion for an existing deferred transaction may be retained with a documented existing-schema requirement if needed. Do not silently rollback/restart an existing transaction to acquire a lock, discard pending writes, accidentally commit, or pretend SQLite's Session autobegin establishes a DB read snapshot.
   - Define repeated-call behavior explicitly: repeated read calls must be safe or clearly rejected; repeated write calls in the same write transaction must be safe; commit/rollback must invalidate the old marker. A read-to-write promotion can legitimately conflict with a concurrent SQLite writer; do not add retries or weaken guards to hide that.
2. Shared tracking-state persistence:
   - Create backend/app/database/repositories/spotify_tracking_state.py as a small FUNCTION module, not another repository class.
   - Move LAST_CHECKED, TRACKING_GENERATION, CHECKPOINT_ACCOUNT and the cursor, partials, checkpoint-account, opaque-generation reads/writes from SpotifyTrackingRepository into this module.
   - Suggested equivalent functions: read_cursor(session,user_id), read_partials(session,user_id), read_checkpoint_account(session,user_id), stage_progress(session,user_id,...), stage_checkpoint_account(session,user_id,...), stage_generation(session,user_id). Retain small private app-state helpers as needed.
   - These functions do not begin/end transactions, commit, rollback, initialize engines/schema, or enforce HTTP policy. They read or stage within the caller's unit. Explicit flushes are allowed only where necessary and documented.
   - Preserve detached data shapes, canonical keys, missing origin vs explicit NULL distinction, per-profile scope, partial synchronization, generation rotation semantics, and restore/account-transition behavior.
   - Lightweight dataclasses may remain in spotify_tracking_records.py to avoid needless type churn. Avoid circular imports and generic app-state frameworks.
3. Tracking-specific repository:
   - SpotifyTrackingRepository retains read_guard, composite read_snapshot, album identity resolution and stage_completed_listen.
   - read_snapshot may compose shared state functions: this is a useful composite read, not a reason to keep forwarding methods for each state operation.
   - Remove moved state methods/constants and forwarding aliases. Update all production/test imports and call sites rather than leaving duplicate or deprecated paths.
4. Credential status ownership:
   - Move stage_sync_success and stage_sync_error into SpotifyCredentialsRepository, since they stage fields on credential rows.
   - They must not commit. The tracking workflow calls them on the SAME session used for guard checks, listens, credits, progress and generation.
   - Remove the credential repository's construction/dependency on SpotifyTrackingRepository; use transaction helpers and shared state functions instead. Keep credential/OAuth domain commands and their existing commits as described below.
5. Callers to migrate:
   - dependencies.py authorization read snapshots.
   - auth_service.read_profile_snapshot and begin_profile_write. Keep explicit ending of the authorization read snapshot in begin_profile_write at its existing boundary before the write lock and current ID/UUID/owner check; do not move its rollback into generic transaction helpers.
   - AlbumLibrary.begin_manual_collection_write.
   - AlbumStateRepository.load and replace (restore).
   - SpotifyCredentialsRepository connection/update/disconnect commands.
   - spotify_oauth_service callback/disconnect guarded write boundaries.
   - spotify_tracking/workflow.py read, generation initialization, checkpoint and conditional failure status.
   - All tests/fixtures/scripts that use moved operations/constants or monkeypatch old methods; search beyond the named list.
   - General auth, dependencies, library, credentials, restore and OAuth code must no longer depend on SpotifyTrackingRepository just for infrastructure/state.

COMMIT/ROLLBACK CONTRACT: PRESERVE, DO NOT SILENTLY RELOCATE
Document this matrix in docs/data-layer.md and/or a concise group-2 design section:
- Tracking read phase: fresh read transaction closed before providers; generation initialization commits only its initialization in a separate guarded write transaction, then rereads.
- Tracking checkpoint: one commit for listens/catalog/membership/credits/progress/account/status/generation, after guards under the same lock.
- Tracking failure status: one fresh conditional commit only if the captured guard still matches; stale failure cannot overwrite newer work.
- AlbumStateRepository.replace: existing single committing restore command; related progress/account/generation and credit writes remain atomic.
- Credential create/discard OAuth state, connect_profile, upsert_credentials, delete_for_user: retain their current committing-command boundaries. Shared state and new status staging functions never commit inside them.
- AlbumLibrary existing command commits remain; its stage_* operations do not commit. Do not convert the whole repository into staging-only APIs in this slice.
- Authorization read release and OAuth provider-call rollback remain at existing service boundaries.
- None of the extracted helpers owns session/engine lifetime or commits.
Keep profile UUID/ownership, eligibility, provider identity, checkpoint account, generation and album membership/identity guards unchanged.

REMOVAL AND DOCUMENTATION
- Remove obsolete begin methods, state/status methods and constants from the old owner; no compatibility wrappers/re-exports or duplicate SQL.
- Review rg callers for moved symbols and SpotifyTrackingRepository imports. Explain legitimate surviving tracking-specific usages.
- Update docs/data-layer.md, docs/backend.md, docs/authorization.md, and tracking design/current references as needed to reflect implemented ownership. Keep historical review comments identifiable as historical.
- Add a concise current boundary/commit ownership map to the review plan; mark group 2 ready for parent review, not independently reviewed/complete.
- Preserve the user's preference for concise bullets/tables. Do not write a broad theoretical transaction design document.

VALIDATION
- Add focused file-backed SQLite tests for explicit consistent reads across concurrent writes, repeated transaction calls, marker reset after commit AND rollback, preservation of already-staged/flushed writes, and lock-before-guard atomicity where missing from current coverage.
- Test shared state staging rollback/no hidden commit, missing-vs-NULL account state, and profile isolation.
- Reuse/update existing checkpoint interleaving, snapshot consistency, restore fencing, credential/account transitions, OAuth ownership/state, auth, credit rollback and failed-status tests. Do not weaken assertions or just assert that an old method has a new name.
- Mock providers. No live MusicBrainz/Spotify/Last.fm requests.
- Python: /Users/jacobbattenberg/Documents/github/spotify_tracker/.venv/bin/python. Worktree has no .venv.
- Run focused tests then full make test PYTHON=/Users/jacobbattenberg/Documents/github/spotify_tracker/.venv/bin/python.
- Full discovery creates the app at import time. Run via a subprocess with DATA_DIR and MEDIA_DIR in TemporaryDirectory and REMOVE DATABASE_URL from environment, so existing unversioned DB is untouched and the DATA_DIR behavior test works.
- git diff --check; verify no migration/schema/route changes, no stale wrappers or unintended commit boundaries. Frontend checks unnecessary unless scope changes unexpectedly.

HANDOFF
Send milestone updates. Finish implementation and routine fixes autonomously. If a significant design contradiction appears, message parent before dependent changes.
When done report: changed boundaries/files, exact commit contract, removed APIs and legitimate survivors, test commands/results/log paths, limitations, and production Python LOC delta from 1deb207 excluding tests/docs. Parent will review and request fixes for demonstrated blockers.
