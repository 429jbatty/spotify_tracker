# Profile authorization

The [route inventory](authorization-route-inventory.md) records the behavior
and coverage of the registered API routes.

## Authentication and profile access redesign

**Status:** Implemented. The workflow preserves the app's public and
owner route policies, keeps Google as the account identity provider, and makes
session and ownership checkpoints explicit.

### Capabilities and callers

| Capability | Active caller and contract |
| --- | --- |
| Sign in with Google | The browser starts at `GET /api/auth/google/start`. Google returns to the app's callback, which verifies the identity and issues a bearer session. The SPA receives the session token in the redirect fragment and routes the listener to their profile or profile setup. |
| Identify the signed-in account | `GET /api/auth/me` returns email and zero or one owned profiles. The splash page, callback page and profile views use it to route users and show owner controls. |
| Sign out | `POST /api/auth/logout` revokes the supplied bearer session. The browser clears its local copy and the route returns 204 for a missing, invalid or already revoked token. |
| Create a profile | The profile form calls `POST /api/users` with the existing bearer. An account can own at most one profile. The database enforces unique slugs and owners. |
| Authorize an owner action | The Users, Imports and Spotify routers share the owner policy. Short reads share the authorization snapshot. Work that leaves the database carries detached authority and rechecks before its effects. Public reads retain the route inventory's policies. |
| Assign an existing profile | The operator commands bind an account after sign-in, prebind an email before sign-in, or remove a binding. They preserve the profile, account, history and existing profile UUID. These are supported deployment and maintenance operations. |

The staged `complete_google_sign_in` helper is used directly only in tests and
by its callback wrapper. Replace both layers with a single callback use case
and move tests to the real checkpoints. Profile eligibility has one caller
inside profile creation. Keep that check inside the operation. Existing OAuth
settings, frontend storage and redirects remain part of the contract. This work
keeps the current application bearer lifetime, which ends on revocation, and
preserves the existing one-profile rule, optional operator prebinding,
and independent Spotify OAuth and tracking policies.

### Package and data boundaries

| File | Responsibility |
| --- | --- |
| `services/auth/entrypoints.py` | Public operations for HTTP adapters, feature workflows and maintenance commands. Compose account responses, session revocation and profile creation here. |
| `services/auth/google_sign_in.py` | Start and cancel a Google attempt. Consume callback state, verify identity through the client, then commit the account and application session. |
| `services/auth/sessions.py` | Parse, hash and issue bearer sessions and resolve an authenticated account. |
| `services/auth/profiles.py` | Owner policy and snapshot rechecks, profile creation, and operator binding operations. Keep the profile write guard composable with the caller's write transaction. |
| `clients/google_auth.py` | Build the Google authorization URL, exchange the code and verify the identity. Exchange and certificate requests each have a 10-second transport timeout. |
| `dependencies.py`, auth and users routers, and the app error adapter | Parse HTTP inputs, supply the application factory or request session, map application failures to HTTP, form redirects and serialize responses. |

Move provider-specific requests, token parsing and verification into the
Google client. It returns only verified subject and normalized email. Keep
settings and external error interpretation near the provider boundary. A
missing or malformed identity, unverified email, unsuccessful exchange and
transport failure each have their existing user-facing outcome. Validate
field types before normalization. Use an inert result for an exchanged
identity, an account identity containing ID and email for HTTP dependencies,
and the existing detached `AuthorizedProfile` for ownership checks. A
successful sign-in returns the scalar account ID and raw bearer token. Reuse
existing ORM rows inside the database unit of work, including the current
`User` used by `AlbumLibrary` and other profile repositories.

Keep `AccountRepository` for account, state and session SQL and
`UserRepository` for profile reads and writes. Repositories stage changes
or flush to get generated IDs. The use case decides when to commit.
Profile lookup and owner rechecks stay in the existing user repository, and
the owned profile response can keep the existing scalar name/slug query.
Return scalar values, rather than an ORM session or model, to the browser
adapter after a session closes. Add repository methods only for the concrete
operations below. The existing constraints and columns suffice.

### Google sign-in and session checkpoints

1. **Start:** Check the Google configuration, generate a random state, store its
   hash and UTC creation time, and commit before returning the authorization
   URL. Keep the existing 10-minute validity window and Google parameters.
2. **Claim:** The callback handles a denial even without a code by consuming
   the supplied state if present. A callback missing a code or state returns
   `invalid_request` and leaves any stored state untouched. For a normal
   callback, check configuration and atomically take the matching state in a
   short transaction. Use the existing SQLite write lock for the lookup and
   deletion. This matches the application's transaction helpers and needs no
   newer SQLite SQL feature. Exit the claim transaction successfully before
   testing the copied timestamp and raising an expired-state rejection. This
   commits deletion even when the claim was expired. An absent or expired
   state produces `invalid_or_expired` and makes no provider call. Denials use
   the same serialized take so cancellation and callback have one winner.
3. **Verify:** Exchange and verify the Google identity outside any database
   session. Check that the exchange produced an object with a nonempty string
   ID token before invoking Google's verifier. Use the verifier's issuer,
   signature and client ID audience checks. Require a nonempty string subject,
   a usable string email and boolean `email_verified=true`.
   Treat network failures from the existing code exchange as `unavailable`,
   and rejected or invalid identity responses as `invalid_or_expired`.
   Verification can separately fetch signing certificates: explicitly bound
   that request and preserve the current mapping of verifier failures, including
   certificate-fetch failures, to `invalid_or_expired`. Mock both network paths.
   Both are recoverable through a fresh sign-in.
4. **Issue:** In a fresh write transaction, check the verified subject first.
   If it is new, look up the normalized email. Link a matching prebound
   account if it has no subject, reject an email already bound to another
   subject with `identity_conflict`, or create an account. Issue the random
   application token and stage its hash with the account change. Commit
   together before returning the token. Serialize the decision and writes under
   SQLite's existing write lock. Preserve the established account email for
   a returning subject.
5. **Return:** The router keeps the 303 redirect and exact fragment/query
   keys and error codes. An unexpected failure after state claim rolls back
   account and session changes. The state stays consumed so an interrupted or
   concurrent attempt cannot repeat the exchange. This intentionally replaces
   restoration of state after an unexpected issuance failure. The user starts
   a new attempt. Unexpected persistence or programming errors follow normal
   server error handling.

Use the configured session factory for the callback's two database units so
neither session survives a network request. Preserve the narrow account
dependency for /me and profile creation. Copy scalar return values before
commit or session close so default ORM expiration cannot cause a detached
read. Session lookup resolves one account
from the bearer hash; logout deletes by exact hash and commits the revocation
before returning 204. Its idempotence also applies if a second logout already
removed the session. Match current header parsing and rejection messages.
For `/me`, start an explicit read snapshot before resolving both the account and
its profile if returning them together.

The existing state is a single-use random nonce, but it is not bound to the
browser that started sign-in. Atomic consumption prevents replay races; it does
not by itself address login CSRF. Browser binding and its deployment implications
need separate design and testing; do not claim this redesign resolves that risk.

### Profile policy and effects

- Initial owner authorization looks up the normalized slug first, then checks
  the bearer and owner. Keep the existing 404, 401, 403 precedence. Separate
  the service's typed expected failures from HTTP conversion. Map missing
  authentication and missing resources in the FastAPI adapters, retaining the
  existing shared 409 handling for `ProfileAuthorityChanged`. Leave the
  policy ordering and protected route coverage visible in the inventory.
- A bound owner dependency shares its read snapshot with the protected read.
  A detached dependency closes its session. A write ends the read snapshot
  before changing data, takes the SQLite write lock, and reloads matching
  profile ID, UUID and owner. The guard returns the current profile record
  and leaves the transaction open for the caller's changes. It runs before
  the caller stages writes. Existing owner authorization can remain valid for
  an in-flight request unless the profile or owner changes. Logout invalidates
  later authentication.
- For account-backed profile creation, use the authenticated account ID and
  check eligibility and slug uniqueness under the same write lock used to
  stage creation. Carry the scalar account ID across the transition from the
  initial bearer read to a fresh write snapshot. Roll back only at the start
  of that write unit, before any changes have been staged. Reuse the repository's slug normalization and profile
  defaults. The operation commits after staging the new profile and handles
  known duplicates as 409 using the current messages. Other database failures
  follow normal error handling. Separate staging from the existing repository
  commit and migrate its current callers and fixtures to explicit commits.
- Bind, prebind and unbind run in short write transactions. Preserve the
  idempotent same-owner and already-unbound cases, the existing audit row on
  a new assignment, and no change to profiles or accounts on a refused
  assignment. A prebind that creates an account commits that account, the
  ownership link and audit row together. Unbind keeps the account and its
  sessions usable and removes current authority over the profile. The CLI
  keeps its normal output and nonzero exit for input or assignment conflicts.

Use an auth rejection carrying a stable reason and safe message for expected
failures. Translate it at the HTTP edge. Map sign-in required and invalid
session to 401, missing profile to 404, wrong owner to 403, duplicate owner or
slug to 409, and unavailable sign-in to 503. The Google callback maps its
documented outcomes to redirects separately from JSON route errors. Preserve structured
sign-in and access-denied event names and safe outcome codes. Apply the
[logging conventions](logging.md#sensitive-data) to both provider and
persistence failures. Redact or omit bearer tokens, OAuth codes and states,
credential-bearing URLs, raw provider bodies and secret-bearing exceptions.

### Implementation and acceptance

1. Establish the current auth, operator and owner-policy test baseline. Add the
   Google client and public auth entry points. Migrate the callback and tests
   together, and remove the staged callback API. Use mocked Google calls.
2. Make account/session and profile repositories stage the relevant effects,
   then migrate HTTP dependencies, CLI and feature callers to the auth package.
   Remove the old service module after its callers move. Preserve the
   existing album, metadata, import and Spotify transaction owners and unrelated
   profile deletion behavior.
3. Verify a repeated or concurrent callback using the same state exchanges
   at most once. Observe the committed state claim from a second SQLite session
   during mocked provider work and let an unrelated write complete. Use a
   file-backed disposable database, independent sessions and synchronization
   events for race tests. Mock both the exchange and token verification,
   which can itself fetch signing certificates. Verify
   a failed issuance leaves no account change or session, and a fresh sign-in
   succeeds. Cover expired and cancelled states, malformed or unverified
   identity, transport failure, normalized prebind and subject conflict.
4. Verify competing profile creations cannot grant two profiles to one
   account, and binding races cannot overwrite ownership or stage an extra
   audit record. Keep the policy inventory, missing/invalid/foreign-bearer
   cases, locked identity and replacement-profile tests, and detached provider
   and upload tests. Assert logout revokes only the supplied session. Use
   disposable SQLite and the injected app factory.
5. Run focused Google callback, profile authorization, route inventory, owner
   write, Spotify OAuth and diagnostic logging tests, then `make test`.
   Exercise a mocked sign-in through the callback, profile creation and logout
   against test data. Run frontend tests, lint and build if frontend files
   change.

The auth and owner-policy checks passed 70 focused tests. The full backend
suite ran 459 tests with one opt-in live MusicBrainz test skipped. The mocked
callback test uses its issued bearer to create a profile, read account ownership
and log out. Bind, prebind and unbind commands also passed smoke checks against
a disposable SQLite database.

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

[`require_profile_owner`](../backend/app/services/auth/profiles.py) resolves the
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
| Account read or profile creation | `AuthenticatedAccount` reuses the request session and `require_account`. Profile creation still requires an account without a profile. |
| Public read | The existing read session and route-specific queries. |
| Google sign-in, logout, Spotify callback | Dedicated sign-in, session revocation, and OAuth-state policies. |

### Protected effects

- Manual album creation captures relevant catalog and membership identities
  before metadata lookup. The final locked write verifies those identities
  and ownership. Creating an album or adding a listen can attach an existing
  shared catalog entry to the owner's own library.
- Metadata refresh snapshots an album with a current membership before the
  provider call. Under the write lock it rechecks identity and membership,
  then merges the provider fields into the current catalog record. Fields
  omitted by the provider or returned as null retain their current values.
- Last.fm preview reads its cursor, closes the session during the provider
  fetch, then checks authority in the read snapshot used to classify returned
  rows. The preview has no persisted effects.
- Last.fm commit queues work under the write lock. ZIP upload authorizes
  before artifact storage and hashes the archive before taking the write
  lock. Queue creation holds that lock through the authority check and commit.
  The synchronous ZIP request worker cleans up unclaimed files and dispatches
  accepted imports after commit, including when the client disconnects during
  queueing. Accepted jobs remain profile-scoped after an ownership change.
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
actor. Each requires a session factory. The single-profile and batch jobs each obtain that factory once. The batch
isolates per-profile failures.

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

`GET /api/auth/me` returns the account email and `profiles`, a list containing
at most one owned profile with `slug` and `display_name`. The frontend uses
that response for owner controls and to route Google sign-in to the existing
profile or profile setup. `POST /api/users` creates the profile using the
existing bearer session and returns the profile record. That same bearer
authorizes owner actions and is revoked by logout.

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
when creating a profile. Startup, renames, owner binding, and Spotify
credential changes preserve existing UUIDs. A replacement profile receives a fresh UUID even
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
  Standalone jobs select a named profile or all eligible profiles.
