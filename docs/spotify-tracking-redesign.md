# Spotify tracking workflow redesign

This describes the checkpoint foundation and current execution path.
The [tracking implementation plan](spotify-tracking-structure-proposal.md)
records the follow-up decisions for preparation, module ownership, and removal
of completed partial state.

Replace live Spotify tracking's full-library snapshot write with one workflow
that appends new listens and checkpoints tracking state. Route manual sync and
both standalone jobs through it. Preserve the completion threshold, 48-hour
stale rule, Spotify album eligibility, MusicBrainz matching, and frontend album
state. Keep snapshot replacement for restores and fixtures. This slice adds no
play ledger, queue, lease, or general transaction framework.

## Files and repository contracts

| Location | Responsibility |
| --- | --- |
| `services/spotify_tracking/entrypoints.py` | Manual and scheduled entry points, standalone database lifetime, batch dispatch, and run outcomes. |
| `services/spotify_tracking/workflow.py` | Open and end database transactions, validate run guards, and orchestrate preparation and commit. |
| `services/spotify_tracking/preparation.py` | Resolve starting progress, fetch plays and needed album facts, and enrich calculated completion candidates. |
| `services/spotify_tracking/completion.py` | Expire old partials and calculate progress and completions from supplied data. |
| `services/spotify_tracking/models.py` | Detached completion intents, prepared results, scheduled targets, and workflow errors. |
| `clients/spotify_user.py` | Refresh the profile credential and normalize recent plays and album facts. |
| `database/transactions.py` | Start or reuse the explicit SQLite read transaction and write lock on the caller's session. |
| `database/repositories/spotify_tracking_repository.py` | Read the guard and full tracking snapshot. Resolve album identity and stage completed listens under the caller's write lock. |
| `database/repositories/spotify_tracking_state.py` | Read and stage cursor, partials, deferred completions, checkpoint account, and opaque generation in the caller's transaction. |
| `database/repositories/album_catalog.py` and `album_state.py` | Expose catalog candidate and create operations. Restore reuses the shared state functions in its existing commit. |
| `database/repositories/spotify_credentials_repository.py` | Stage tracking success and error status on the checked credential row. Connection changes fence earlier tracking work and commit together with OAuth state consumption. |

Paths are under `backend/app/`. Reads return detached projections. The
workflow passes one session to all checkpoint staging calls and commits them
together. See [Transaction boundaries](data-layer.md#transaction-boundaries)
for the complete commit map.

`TrackingSnapshot` and its comparison values contain no ORM instances. Exclude
secrets from repr, logs, exception details, and API output. Combine its refresh
token with the existing environment-based Spotify client settings after the read
session closes. A completion intent contains the Spotify album ID and
artist/title, completion timestamp, any new MusicBrainz record, and an optional
repeat hint.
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
  expire stale partials and fetch facts once for each album without surviving progress
  calculate from the whole batch, then enrich new and previously deferred candidates

checkpoint:
  fresh session, BEGIN IMMEDIATE
  re-read guard and compare profile ID, current access, credential presence,
      provider account ID, and captured generation
  stage resolved completions and any new-album credit facts
  stage partials, deferred completions, cursor, checkpoint account, and successful sync status
  rotate generation
  commit once
  emit success and return counts
```

Explicit `BEGIN` provides a consistent SQLite snapshot across the read queries.
Guard or stale identity conflicts roll back the whole checkpoint. Repository
identity conflicts become `TrackingConflict`.

Manual sync uses detached `AuthorizedProfile` authority. It verifies the same
profile ID, UUID, and owner at read and under the commit lock, along with the
Spotify grant. Default-user and all-user jobs require an active, sync-enabled
profile and usable credentials. The [authorization reference](authorization.md#spotify-execution)
describes the entry points. Each phase obtains a fresh session from the same
application or standalone job session factory.

## Progress and completion

The user Spotify client reads one page and compares the saved cursor and
provider timestamps by instant. A nonempty page advances to the newest play.
An empty page retains the cursor except when establishing a new baseline.
The client emits the full-page diagnostic for potentially missed plays.

Preparation discards partials last played before the 48-hour cutoff. It sorts
plays by time and requests facts once per played Spotify album ID that lacks
surviving progress. The rules count distinct tracks and admit new partials
only for Spotify albums. They apply the full batch before checking the shared
completion threshold, and still check partials on an empty fetch. Completion
uses the partial's `last_played` and removes it from returned progress.

Preparation uses an unambiguous exact-key membership hint to skip repeat
enrichment. Otherwise it calls the shared MusicBrainz metadata service once per
source artist/title per sync. An empty match can create a fallback with Spotify
artist/title, `entry_source=spotify_sync`, and `source=unknown`. Provider failures reach the sanitized workflow boundary.
`AlbumStateRepository.replace` is used for full snapshot restores. The album
state read projection computes recent albums from persisted listens.

The checkpoint retains Spotify album ID, source artist/title, and listen time
when the catalog offers no safe match. These listens already reached the
threshold and do not expire with partials. Preparation retries each saved
completion through the same identity resolution on the next sync, even on an
empty Spotify page. If an earlier lookup identified a MusicBrainz release
group, its identity still guides matching after a lookup miss. Repeated
completions for one Spotify album keep their separate listen timestamps.

Keep individual intents when Spotify album IDs map to one album. Use SQLite
`ON CONFLICT DO NOTHING` on `(user_id, album_id, listened_at)`. Preserve
`AlbumListen.source = album.source` and reuse `ensure_membership`. Run
`CreditRepository.stage_changed_album_credits` for newly created catalog rows
and fills that change an existing row’s credit sources.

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
| No repeat hint, including an edition alias | Identify a prior membership by enriched release group or compatible canonical artist/title matches, then verify the captured memberships under the lock before deferring any ambiguity. If a prior membership disappeared, was merged, or changed identity, reject the checkpoint. |
| An exact release-group match exists | Prefer it to fallback names. A captured, unchanged ungrouped membership cannot override a different exact release group. |
| No repeat hint and one compatible normalized artist/title candidate exists | Append to it. Exclude candidates with a different known release group when the intent has a known release group. Normalize legacy rows with missing stored identities from their artist/title fields, including rows with suffixed display keys. |
| More than one compatible candidate, including multiple groups for a no-MBID intent | Defer this completion and allow other resolved completions to commit. A display key alone does not resolve the ambiguity. |
| No candidate and the display key is free | Stage a new catalog row using the prepared record. |
| No candidate and the display key is taken | Use the established `[<release-group prefix>]` suffix if the intent has a known release group and the suffixed key is free. Otherwise defer this completion. |

For a resolved album, ensure membership only for a new-to-profile completion.
The write lock protects the catalog identity and the current field values. When
adding a membership to an existing row, Spotify can fill missing fields with a
fresh, high-confidence MusicBrainz release-group match. The canonical
artist/title must agree with the shared row. A row without a release group also
requires agreement with the Spotify artist/title. Conflicting existing MBIDs
prevent the fill. Keep populated values, the shared key, provenance, existing
artwork URLs, local artwork, and user feedback. The checkpoint rebuilds changed
credit facts in the same transaction as the fill and new listen. Repeat hints,
lookup misses, and saved identity alone skip enrichment. Count newly staged
memberships that actually commit for
`net_album_count_change`. Keep `tracks_fetched` as the number of fetched plays
and `completed_albums` as the number of resolved completion candidates, including
ones whose exact timestamps already exist. `deferred_completions` counts all
completions still awaiting a safe catalog match after the checkpoint. Snapshot
restore groups histories by display name and explicit release-group identity to
preserve distinct editions.
Enrichment preserves each existing catalog key, including its suffix.

## Generation and account transitions

| `user_app_state` key | Value |
| --- | --- |
| `last_checked` | Existing cursor key and format. |
| `spotify_tracking_generation` | Opaque random value scoped to the profile, independent of the credential row. |
| `spotify_tracking_deferred_completions` | JSON list of Spotify completion evidence awaiting a safe match. Absent when there are no deferred completions. |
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
unknown. If disconnected, retain the stored origin. Restore the cursor and
unfinished partials. Discard completed partials from old snapshots before
reconciling progress. A full snapshot restore replaces progress and clears
deferred completions from the previous checkpoint.

| Operation and account state | Cursor, partials, and deferred completions | Checkpoint account and status |
| --- | --- | --- |
| Connect or replace with a known ID equal to the recorded origin | Retain progress. | Keep origin and any existing successful-sync timestamp. Clear prior error. |
| Connect or replace with a different known ID | Clear progress atomically. | Set new origin. Clear successful-sync timestamp and prior error. |
| Connect or replace with an unknown incoming or previous ID, including NULL or a missing row | Clear progress atomically. | Set incoming ID or explicit NULL. Clear successful-sync timestamp and prior error. |
| Disconnect | Retain progress. | Retain origin independently and remove credential row and its status. |
| First upgraded sync with credentials but an absent origin row | Keep a valid legacy cursor and discard unattributed partials and deferred completions. With no valid cursor, record the newest play from the initial fetch (or the fetch start if empty) without deriving historical listens. Apply the progress only when the checkpoint commits. | Record the current account or explicit NULL. Initializing the generation alone leaves progress and origin intact. |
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

The synchronous endpoint returns HTTP 200 with four count fields. The frontend
refreshes after success and reports the number of deferred completions when
any remain. Translate `TrackingConflict` to HTTP 409 with a short retry message. Keep existing
authorization and initial eligibility responses. Scheduled batches record a
failed outcome and continue to the next profile. Skip automatic retries.

For non-conflict failures after a valid snapshot, record an application-controlled
error message in a fresh immediate transaction only if the captured guard still
matches. A status-write failure must not stop the batch. Read `docs/logging.md`
before changing logs; emit correlated outcomes and report success only after
commit. Update assertions that refer to `album_state_saved`.

## Upgrade and cutover

Generation and origin use existing app-state rows. Revision `0003` retires
the legacy partial marker. See the [migration guide](data-layer.md#schema-migrations)
for the data removed by that revision and its downgrade limits.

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
