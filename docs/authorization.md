# Profile authorization

**Status** — Implemented and independently reviewed as group 1 of the
[Spotify tracking review plan](spotify-tracking-code-review.md#action-plan).
The [route inventory](authorization-route-inventory.md) records the behavior
and coverage of the 50 registered API routes.

## Identity and policy

| Term | Meaning |
| --- | --- |
| Account | Google-backed identity authenticated by an application bearer session. |
| Profile | Listening history, library, feedback, and settings. The database model is `User`. |
| Owner | Account referenced by `User.owner_account_id`. |
| Slug | Canonical URL selector for a profile. |
| Profile ID | Integer key used by database relationships. |
| Profile UUID | Permanent random identity for one lifetime of a profile. |
| Spotify eligibility | The profile must be active and have the Spotify sync grant to connect or sync. |

[`AuthorizedProfile`](../backend/app/authorization.py) is immutable. It
carries the resolved `profile_id`, `profile_uuid`, canonical `user_slug`, and
`actor_account_id`. Only trusted application code constructs this value.
It captures authority at request authorization. A write uses current database
facts to confirm that authority under the SQLite lock.

[`require_profile_owner`](../backend/app/services/auth_service.py) resolves the
profile first, authenticates the bearer session, then checks ownership. This
produces 404 for a missing profile, 401 for missing or invalid authentication
on an existing profile, and 403 for an authenticated non-owner.
[`ProfileAuthorityChanged`](../backend/app/authorization.py) maps to a 409
`detail` response after initial authorization. Bearer-session revocation
prevents future authorization. An in-flight write rechecks profile identity
and authority without authenticating the bearer again.

FastAPI resolves authorization dependencies before validating individual route
fields. On an otherwise valid HTTP request with invalid or missing fields,
an authorization failure can therefore produce 401, 403, or 404 before field
validation. Malformed JSON and field-validation failures after successful
authorization still return 422.

## Request sessions

The adapters live in [`dependencies.py`](../backend/app/dependencies.py).
Each uses the configured application session factory and honors test
overrides. The [SQLite transaction helpers](data-layer.md#transaction-boundaries)
open the read snapshot and acquire the guarded write lock. The authorization
service owns the rollback between those steps.

| Operation | Adapter and transaction |
| --- | --- |
| Database-only owner read | `OwnedProfile` shares an explicit read snapshot with `AppSession`. |
| Database-only owner write | `OwnedProfile` authorizes first. `begin_profile_write` ends the read snapshot, takes the SQLite write lock, and reloads the matching profile ID, UUID, and owner. Short album writes use a guarded library adapter. |
| Upload or provider-backed operation | `DetachedOwnedProfile` closes the authorization session before returning. Services open separate short read and write sessions. |
| Default-profile owner | `OwnedDefaultProfile` and `DetachedOwnedDefaultProfile` resolve `DEFAULT_USER_SLUG` through the same policy. Existing `/albums` endpoints use these adapters. |
| Account read or profile creation | `AuthenticatedAccount` reuses the request session and `require_account`. Profile creation still requires an account without a profile. |
| Public read | The existing read session and route-specific queries. |
| Google sign-in, logout, Spotify callback | Dedicated sign-in, session revocation, and OAuth-state policies. |

### Protected effects

- Manual album creation captures relevant catalog and membership identities
  before metadata lookup. The final locked write verifies those identities
  and ownership. Creating an album or adding a listen can attach an existing
  shared catalog entry to the owner's own library.
- Metadata refresh snapshots an album with a current membership before the
  provider call. It checks the same album identity and membership before
  applying metadata. Other album mutations retain their existing membership
  and listen scoping.
- Last.fm preview reads its cursor, closes the session during the provider
  fetch, then checks authority in the read snapshot used to classify returned
  rows. The preview has no persisted effects.
- Last.fm commit queues work under the write lock. ZIP upload authorizes
  before artifact storage and hashes the archive before taking the write
  lock. Queue creation holds that lock through the authority check and commit.
  An authority conflict cleans up the unclaimed file. Workers start after
  commit, and accepted jobs retain their existing profile-scoped execution
  after an ownership change.
- Import history, logs, diagnostics, review, and deletion scope their queries
  to the profile. Diagnostics reads stored events, metadata, and cache data.
  Review resolves the existing grouping and stages collection, feedback, and
  event changes under one lock. Delete checks the session is terminal.
- Spotify connect validates current ownership and eligibility under the
  write lock before storing an owner-bound state. Status reports eligibility
  separately from the credential connection. An owner can disconnect an
  ineligible profile and invalidate its pending states. Disconnect checks
  authorization before acquiring the write lock and returns 409 if the
  profile identity or ownership changed. The callback checks eligibility
  before the provider exchange, then checks profile UUID, account, state, and
  eligibility under the write lock before saving credentials. Connect and
  callback return 403 when the profile is ineligible. Authorization and
  tracking use fresh in-memory OAuth caches. A successful callback stores
  the refresh token in SQLite.

## Spotify execution

[`sync_owned_profile`](../backend/app/services/spotify_tracking/entrypoints.py)
accepts `AuthorizedProfile`. `sync_scheduled_profile` accepts a trusted
job's slug and constructs a private `_ScheduledTrackingTarget` without an
actor. Each requires a session factory. The default and batch job entry
points obtain that factory once, and the batch isolates per-profile failures.

Both entry points share the
[tracking workflow](../backend/app/services/spotify_tracking/workflow.py).
Unsupported context types are rejected before opening a session or calling
a provider. Manual tracking returns 403 for initial eligibility loss, 409
when disconnected on the starting read, and 409 for stale authority or a
checkpoint conflict. Scheduled tracking requires an active, enabled profile
with usable credentials.

```mermaid
flowchart TD
    request["Authorize profile owner · short session"] -->|"Close session"| manual["AuthorizedProfile"]
    job["Trusted scheduled job"] --> scheduled["_ScheduledTrackingTarget"]
    manual --> snapshot["Read authority, credentials, progress, and membership"]
    scheduled --> snapshot
    snapshot -->|"Close session"| provider["Fetch Spotify plays and album metadata"]
    provider --> lock["Take SQLite write lock"]
    lock --> verify{"Current authority, identities, and generation?"}
    verify -->|"Current"| commit["Commit listens, progress, credits, and status"]
    verify -->|"Changed"| conflict["Roll back and report conflict"]
```

Both modes compare the captured profile ID, UUID, Spotify account, checkpoint
account, credentials, and generation. Manual tracking checks that the
initiating account still owns the profile. Checkpoint and failure-status
writes both validate under the same lock that protects their effects.
Credential changes and successful checkpoints rotate the tracking generation.

## Account responses

`GET /api/auth/me` returns the account email and `profiles`, a list of owned
profiles with `slug` and `display_name`. After Google sign-in, the profile
list directs the user to their profile or to profile setup. Profile creation
opens the profile using the slug returned by `POST /api/users`.

## Schema upgrade

[Alembic revision `0002`](../backend/app/database/migrations/versions/0002_profile_uuid.py)
adds and backfills `users.profile_uuid` with a distinct random UUID for each
profile. It rebuilds `users` with a non-null column and a unique constraint,
and adds an immutability trigger. The migration checks foreign-key integrity
inside the schema transaction before commit and restores enforcement on the
connection after success or rollback. The frozen `0001` baseline and integer
foreign keys stay in place.

Future rebuilds of `users` must preserve UUID values, the non-null and unique
constraints, and the immutability trigger.

The [model default](../backend/app/database/models/users.py) generates a UUID
for repository, account, and default seed creation. Startup preserves a
seeded profile and its UUID. Rename, owner binding, and Spotify credential
changes retain the UUID. A replacement profile receives a fresh UUID even
when its ID, slug, and account match the deleted profile.

See the [schema migration guide](data-layer.md#schema-migrations) and the
[existing-database adoption procedure](deployment.md#adopt-an-existing-sqlite-database).

## Audit

- The routers have one owner policy for initial authorization. Remaining
  calls to `require_profile_owner` are in the dependency implementation and
  focused tests. Disconnect uses the same locked profile identity check as
  other owner writes. The callback validates its owner-bound OAuth state.
- `require_account` is used by the account dependency, owner policy, and
  authentication tests. Logout still receives a bearer header so that it can
  revoke that session and return an idempotent 204.
- The owner routes no longer manually close an injected authorization session.
  Callback service rollback releases its connection during the provider
  exchange. Google sign-in and callback retain their separate state flow.
- Manual and scheduled tracking callers select an explicit entry point.
  The default and all-user wrappers remain the standalone job boundaries.

Review found no blocking issues. The implementation suite passed 407 tests
with one opt-in live-provider test skipped; the independent reviewer also
passed 47 focused tests and verified a populated baseline upgrade, UUID
stability, dependent data, and foreign-key integrity. Alembic upgrade/check
passed at `0002`. Existing development and production databases were not
adopted or upgraded during this work.
