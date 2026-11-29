# Spotify tracking workflow redesign

Replace live Spotify tracking's full-library snapshot write with one workflow
that appends new listens and checkpoints tracking state. Route manual sync and
both standalone jobs through it. Preserve the completion threshold, 48-hour
stale rule, Spotify album eligibility, MusicBrainz matching, and frontend album
state. Keep snapshot replacement for restores and fixtures. This slice adds no
play ledger, queue, lease, or general transaction framework.

## Files and repository contracts

| Location | Responsibility |
| --- | --- |
| `services/spotify_tracking_service.py` | Existing public entry points, session factory selection, batch dispatch, and run logging. |
| `services/spotify_tracking/workflow.py` | Open and end database units of work, validate run guards, and orchestrate prepare and commit. |
| `services/spotify_tracking/derive.py` and `models.py` | Adapt the current tracking helpers into detached completion intents, prepared results, and typed workflow errors. |
| `database/repositories/spotify_tracking_repository.py` | Read tracking projections, acquire SQLite locks, and stage tracking writes. |
| `database/repositories/album_catalog.py` and `album_state.py` | Expose the catalog candidate and create operations tracking needs. Keep restore wired through shared progress and generation writes. |
| `database/repositories/spotify_credentials_repository.py` | Fence credential replacements and disconnects. Keep OAuth state consumption and credentials in one commit. |

Paths are under `backend/app/`. The repository takes an attached `Session`;
reads return detached projections, and staging methods may flush but never
commit. Keep shared projections free of circular repository imports.

| Proposed `SpotifyTrackingRepository(session)` method | Contract |
| --- | --- |
| `begin_read() -> None`, `begin_write() -> None` | Start explicit SQLite `BEGIN` and `BEGIN IMMEDIATE` respectively, before the first query on a fresh session. |
| `read_guard(user_slug) -> TrackingGuard \| None` | Read current profile ID, slug, owner account ID, active flag, Spotify grant, credential presence, provider account ID, and generation. Holds no credential secrets. |
| `read_snapshot(user_slug) -> TrackingSnapshot \| None` | Read the guard, refresh token, stored checkpoint origin, cursor, copied partials, and lightweight membership identities in the same SQLite snapshot. |
| `stage_generation(user_id) -> None` | Upsert a fresh opaque generation under the write lock. Initialize only when the guarded read found none. |
| `stage_progress(user_id, *, cursor, partials) -> None` | Set `last_checked` and synchronize only that user's complete partial set. Reuse this staging operation in restore and reset. |
| `stage_checkpoint_account(user_id, spotify_user_id) -> None` | Record the checkpoint origin, including explicit unknown. |
| `stage_completed_listen(user_id, *, artist, title, listened_at, metadata, repeat_hint, previous_memberships) -> StagedListen` | Resolve under the write lock using the table below. Return the album ID and whether catalog or membership rows were added. Raise a typed identity conflict on unresolved matches. |
| `stage_sync_success(user_id, *, synced_at) -> None` and `stage_sync_error(user_id, *, message) -> None` | Stage status on the credential row checked under the same write lock. Success sets the timestamp and clears the error. |

`TrackingSnapshot` and its comparison values contain no ORM instances. Exclude
secrets from repr, logs, exception details, and API output. Combine its refresh
token with the existing environment-based Spotify client settings after the read
session closes. A completion intent contains the Spotify artist/title, the
completion timestamp, any new MusicBrainz record, and an optional repeat hint.
Each captured membership records its catalog ID, normalized artist/title, and
release-group ID. An unambiguous exact-title hint can skip enrichment. The
checkpoint uses all captured memberships, including competing editions.

## Transaction sequence

```text
read:
  fresh session, BEGIN
  read the entire detached snapshot, then validate profile, caller, and connection
  if generation exists, close and return snapshot
  otherwise close, open a fresh session, BEGIN IMMEDIATE
  re-read and validate caller and connection, initialize generation if absent
  commit initialization only, close, and repeat the whole read

prepare (no database session):
  fetch Spotify plays using the snapshot's effective cursor
  run existing tracking rules against a mutable copy of the effective partials
  produce completion intents, next cursor, remaining partials, and counts

checkpoint:
  fresh session, BEGIN IMMEDIATE
  re-read guard and compare profile ID, current access, credential presence,
      provider account ID, and captured generation
  stage all completions and any new-album credit facts
  stage partials, cursor, checkpoint account, and successful sync status
  rotate generation
  commit once
  emit success and return counts
```

Explicit `BEGIN` provides a consistent SQLite snapshot; a session context alone
does not. Guard or identity conflicts roll back the whole checkpoint. Map
repository identity conflicts to `TrackingConflict`.

Manual sync passes the authorized profile ID and actor account ID. Verify the
same profile and owner at read and under the commit lock, along with the Spotify
grant. Default-user and all-user jobs require an active, sync-enabled profile and
existing credentials. Keep the existing three `run_tracking_for_*` entry points.
HTTP requests and batch runs reuse their supplied session factory. A standalone
single-profile call opens `job_session_factory()` once and reuses it for each
fresh phase session.

## Mapping the existing tracking logic

| Existing helper or behavior | Live workflow |
| --- | --- |
| `SpotifyAPI.fetch_recent_tracks(last_checked)` | Keep the single-page limit and full-page diagnostic. Compare timestamps as instants so legacy offsets and fractional seconds cannot replay older plays. Advance to the latest fetched play on a nonempty fetch and normally retain the cursor on an empty fetch. |
| `tracking.cleanup_stale_albums` | Reuse before processing plays, with the existing 48-hour cutoff. Run it on empty fetches as well. |
| `tracking.update_album_progress` | Reuse play ordering, unique track IDs, Spotify album-type check, completion flag behavior, and timestamps. |
| `tracking.check_album_completion` | Reuse `ALBUM_COMPLETION_THRESHOLD`. Continue checking the remaining partials on an empty fetch. Use each completion's `last_played` and remove its partial. |
| `tracking.log_completed_album` | Replace its mutation of the completed-library dictionary with intent creation. An unambiguous exact-key membership hint for the Spotify artist/title skips repeat enrichment. Otherwise call the existing canonical MusicBrainz adapter. An empty match still creates a fallback using the Spotify artist/title, `entry_source=spotify_sync`, and `source=unknown`. Preserve provider-error behavior. |
| Full-library merge, `tracking.get_most_recently_listened`, `AlbumStateRepository.replace` | Retire these calls from live tracking. Keep restore replacement and the album-state read projection, which computes recent albums from persisted listens. |

Keep individual intents when Spotify album IDs map to one album. Use SQLite
`ON CONFLICT DO NOTHING` on `(user_id, album_id, listened_at)`. Preserve
`AlbumListen.source = album.source` and reuse `ensure_membership`. Run
`CreditRepository.stage_changed_album_credits` for newly created catalog rows.

## Album identity at the write lock

Evaluate repeat hints first. A hint requires an exact profile membership key
with matching normalized Spotify artist/title and no competing catalog row
for that identity at read time. Capture these as lightweight projections,
without histories, feedback, or metadata blobs. For other intents derive the key
and normalized identity from canonical MusicBrainz artist/title when available,
or from the explicit Spotify fields for the fallback. Reuse catalog normalization
and candidate queries. Tracking needs all compatible candidates because the
current `resolve_identity` returns the first fallback match. Lookup reads only
identity and source fields. It trims legacy release-group IDs and avoids
decoding unrelated metadata.

| Current catalog or membership | Result |
| --- | --- |
| An additional catalog row now competes for the source identity of a repeat hint | Reject the checkpoint so a fresh run can request MusicBrainz identity. |
| Repeat hint still belongs to the profile and the row has the same release-group ID | Append to that row. A display rename with the verified release group keeps the current name and metadata. |
| Repeat hint has no previous release-group ID and the same row, membership, and normalized artist/title remain | Append to that row. A spelling-only edit or newly populated release-group field may keep the verified row. |
| Repeat membership no longer exists after removal or merge, even if another user still has its row | Reject the checkpoint. Preserve the removal or merge. |
| Repeat row disappeared, changed release group, or was renamed without a release-group match and changed normalized identity | Reject the checkpoint. Do not fall back to the old display key. |
| No repeat hint, including an edition alias | Identify a prior membership by enriched release group or one compatible canonical artist/title match, then verify it under the lock. If the prior membership disappeared, was merged, or changed identity, reject the checkpoint. |
| An exact release-group match exists | Prefer it to fallback names. A captured, unchanged ungrouped membership cannot override a different exact release group. |
| No repeat hint and one compatible normalized artist/title candidate exists | Append to it. Exclude candidates with a different known release group when the intent has a known release group. Normalize legacy rows with missing stored identities from their artist/title fields, including rows with suffixed display keys. |
| More than one compatible candidate, including multiple groups for a no-MBID intent | Reject the checkpoint. A display key alone does not resolve the ambiguity. |
| No candidate and the display key is free | Stage a new catalog row using the prepared record. |
| No candidate and the display key is taken | Use the established `[<release-group prefix>]` suffix if the intent has a known release group and the suffixed key is free. Otherwise reject as an identity conflict. |

For a resolved album, ensure membership only for a new-to-profile completion
and leave all shared fields and existing membership fields intact. Use catalog
creation only on the new-row path. The tracker never calls catalog enrichment
on an existing row. Count newly staged memberships that actually commit for
`net_album_count_change`. Keep `tracks_fetched` as the number of fetched plays
and `completed_albums` as the number of derived completion candidates, including
ones whose exact timestamps already exist. Snapshot restore groups histories by
display name and explicit release-group identity to preserve distinct editions.
Enrichment preserves each existing catalog key, including its suffix.

## Generation and account transitions

| `user_app_state` key | Value |
| --- | --- |
| `last_checked` | Existing cursor key and format. |
| `spotify_tracking_generation` | Opaque random value scoped to the profile, independent of the credential row. |
| `spotify_tracking_account` | Spotify account ID for the checkpoint. A row with NULL means the current connection's ID is unknown. An absent row means there is no recorded attribution, as on an untouched legacy profile. |

The existing `(user_id, key)` constraint protects initialization. Generate a new
value for every successful checkpoint, even a no-track checkpoint, and for
`connect_profile`, `upsert_credentials`, an actual disconnect, and
`AlbumStateRepository.replace`. Lock before reading state that controls these
writes and rotate the generation in the same transaction as their effects.
Restore and credential writers already holding the write lock reuse that
transaction. Other callers start an immediate transaction before reading the
state they will modify.
Profile deletion deletes these rows; a missing or new token rejects a stale run
even if SQLite reuses the profile ID. Treat restore as a same-profile,
same-account operation because its payload has no source account. Use
the connected credential's account ID, including explicit NULL if the ID is
unknown. If disconnected, retain the stored origin. Apply the restored cursor
and partials as given.

| Operation and account state | Cursor and partials | Checkpoint account and status |
| --- | --- | --- |
| Connect or replace with a known ID equal to the recorded origin | Retain both. | Keep origin and any existing successful-sync timestamp. Clear prior error. |
| Connect or replace with a different known ID | Clear both atomically. | Set new origin. Clear successful-sync timestamp and prior error. |
| Connect or replace with an unknown incoming or previous ID, including NULL or a missing row | Clear both atomically. | Set incoming ID or explicit NULL. Clear successful-sync timestamp and prior error. |
| Disconnect | Retain both. | Retain origin independently and remove credential row and its status. |
| First upgraded sync with credentials but an absent origin row | Keep a valid legacy cursor and discard unattributed partials. With no valid cursor, record the newest play from the initial fetch (or the fetch start if empty) without deriving historical listens. Apply the progress only when the checkpoint commits. | Record the current account or explicit NULL. Initializing the generation alone leaves progress and origin intact. |
| Continued sync on a credential with an explicit NULL origin | Reuse progress within that connection. A replacement of unknown credentials follows the reset rule above. | Retain explicit NULL until known credentials are installed. |

Completed listens and membership survive every connection transition.
`connect_profile` rechecks the OAuth state and profile under the credential
write lock after the provider exchange. A successful connection, credential
replacement, or disconnect invalidates all outstanding states for that profile
in the same transaction, including a disconnect without credentials. Disconnect
authorizes the owner before taking the lock and rechecks identity under it. An unexpected
mismatch between a recorded origin and the current credential outside these
transitions is a conflict, with no checkpoint write.

## HTTP, scheduled errors, and observability

The synchronous endpoint returns HTTP 200 with the existing three count fields.
The frontend already waits and refreshes after success. Translate
`TrackingConflict` to HTTP 409 with a short retry message. Keep existing
authorization and initial eligibility responses. Scheduled batches record a
failed outcome and continue to the next profile. Skip automatic retries.

For non-conflict failures after a valid snapshot, record an application-controlled
error message in a fresh immediate transaction only if the captured guard still
matches. A status-write failure must not stop the batch. Read `docs/logging.md`
before changing logs; emit correlated outcomes and report success only after
commit. Update assertions that refer to `album_state_saved`.

## Upgrade and cutover

Generation and origin rows need no schema change. Validate lazy initialization
and first-run behavior on a populated pre-change database. Update
`docs/data-layer.md`, `docs/backend.md`, and the deployment runbook.

Use the [one-time cutover runbook](deployment.md#one-time-spotify-tracking-cutover)
to gate all API traffic, suspend standalone writers, verify import workers have
exited, and establish exclusive access for any final legacy sync. Back up
SQLite after all writers stop and keep the timer paused through verification.

## Validation and acceptance

Use isolated file-backed SQLite with the app engine configuration, fresh
sessions, deterministic barriers, and mocked Spotify and MusicBrainz adapters.

- Write an album, listen, feedback, shared metadata, and an import during paused
  provider work. Verify the checkpoint preserves them. Exercise repeat rename,
  removal, merge, enriched aliases, same-name release groups, and concurrent
  catalog creation. Round-trip the same-name groups through snapshot restore.
- Arrange two runs with the same generation to checkpoint in reverse order.
  Cover stale snapshot restoration, empty results, separate users, and reads
  spanning attempted concurrent writes.
- Revoke manual ownership or Spotify eligibility during provider work, replace
  credentials, disconnect and reconnect, and delete and recreate a profile.
  Verify old work cannot write. Exercise all account transitions and repeated
  initialization against an upgraded copy. Cover delayed OAuth callbacks after
  both kinds of disconnect and a newer connection.
- Inject failures after staging listens, cursor, partials, credits, and success
  status. Verify all checkpoint changes roll back and that a stale or failed
  error-status write cannot interfere with another run or profile.
- Check two Spotify IDs mapping to one album with distinct timestamps, identical
  timestamps within a run and across retries, MusicBrainz no-match,
  non-album exclusion, completion threshold, stale cleanup, and empty fetches.
  Cover valid, missing, and invalid legacy cursors and malformed catalog JSON.
- Verify owner-only HTTP 200 and conflict 409, the existing count contract, and
  that manual, default-user, and all-user commands share the writer without
  reinitializing the request database. Rehearse backup and cutover with the
  actual deployment units.

Run `make test` after implementation. Mark the Spotify slice complete in the
workflow inventory only after validation. The broader persistence issue remains
open for the other workflows listed there.
