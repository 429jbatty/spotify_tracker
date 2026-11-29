# Profile authorization flow

**Status: proposed, not implemented.** App-wide authorization migration blueprint
for human and AI agents: group 1 of the
[review plan](spotify-tracking-code-review.md#action-plan). Complete every applicable
route in the [route inventory](authorization-route-inventory.md), including cleanup;
Spotify sync alone is not completion. Names and signatures below are proposed.

## Identity and permissions

| Term | Meaning |
| --- | --- |
| Account | Signed-in identity authenticated through Google and an application bearer session. |
| Profile | Listening library, history, feedback, and settings; database model: `User`. |
| Owner | Account referenced by `User.owner_account_id`. |
| Profile slug | URL selector; carries no ownership authority. |
| Profile ID | Database identity of the selected profile. |
| Profile UUID | Proposed permanent, unique identity for a profile's lifetime; prevents confusion when an integer ID is reused. |
| Actor account ID | Account initiating an owner-authorized operation; distinct from a profile ID. |
| Spotify eligibility | Business permission to use live sync, separate from ownership. |

Keep three decisions separate:

- **Authentication:** which account made the request?
- **Ownership:** may that account act on this profile?
- **Operation eligibility:** can the feature run, given its grants and connection?

## Current behavior

Paths are relative to `backend/app/`.

| Component | Responsibility |
| --- | --- |
| `services/auth_service.py` | Parses the bearer header, hashes the token, resolves its account through `AccountRepository`, and checks ownership. `require_profile_owner` returns an attached `User` and raises HTTP exceptions on failure. |
| `dependencies.py` | Provides request sessions (`AppSession`) and the application session factory (`AppSessions`). |
| Spotify sync route | Checks ownership and eligibility, copies profile/owner IDs, explicitly closes the request session, and passes IDs plus the factory to tracking. |
| Tracking workflow | Reads detached state, closes the session, performs provider work, then rechecks profile/connection/version facts under the write lock before committing. |

**Contract weakness:** optional `profile_id` and `actor_account_id` select manual
versus scheduled execution. Without `profile_id`, ownership checks are skipped
even if an actor ID is supplied. Current HTTP callers supply both; the internal
API still permits misuse.

## Proposed owner context

```python
@dataclass(frozen=True)
class AuthorizedProfile:
    profile_id: int
    profile_uuid: str
    user_slug: str
    actor_account_id: int
```

Meaning: **this account owned this profile when request authorization succeeded.**

- Require all fields, copied from the resolved account/profile; use the canonical slug.
- Construct only through trusted application code after authentication and ownership checks.
- Never accept it as a request body or trust client assertions of authorization.
- Store plain values only: no ORM objects, sessions, factories, tokens, credentials,
  or mutable permission flags.
- Omit `is_authorized`; obtaining the context represents the initial check.
- Keep Spotify eligibility and generation in the operation's state/snapshot.
- Treat immutability as a clear contract, not protection against arbitrary code
  constructing an instance. Authority still needs rechecking before writes.

## Proposed HTTP flow for work across sessions

Use the detached pattern below for uploads, provider work, and other operations
that outlive their authorization session. Use the simpler session-bound pattern
for database-only operations; see the session table below.

1. Owner dependency receives path slug, bearer header, and application factory.
2. In its own short session, reuse the existing check: resolve profile,
   authenticate account, verify ownership. Preserve this lookup order.
3. Copy identity values inside the session; exit the session context before
   returning `AuthorizedProfile`.
4. Route passes that context and `AppSessions` to manual sync.
5. Sync validates Spotify eligibility/connection in its starting read, closes
   the session, and performs provider work.
6. Final write transaction rechecks authority and run state before committing.

```python
OwnedProfile = Annotated[AuthorizedProfile, Depends(require_owned_profile)]

def sync_spotify_now(profile: OwnedProfile, sessions: AppSessions):
    return sync_owned_profile(profile, open_session=sessions)
```

Dependency requirements:

- Use the application factory, including test overrides; no new engine or schema setup.
- Close the authorization session before returning, not during post-route teardown.
- Remove the route's need to receive and explicitly close an authorization session.
- Keep HTTP response handling outside `AuthorizedProfile`.

Preserve existing responses and lookup precedence. The Spotify-specific rows
below describe sync; preserve other routes' existing contracts unless a new
post-I/O authority conflict requires a 409 response:

| Outcome | HTTP status |
| --- | --- |
| Missing profile | 404 |
| Missing/invalid authentication for an existing profile | 401 |
| Non-owner at request authorization | 403 |
| Spotify ineligibility at the starting read | 403 |
| Authorized but disconnected profile | 409 |
| Commit-time guard conflict, including eligibility loss during provider work | 409 tracking conflict |

## Session patterns across the app

Use one ownership policy and one `AuthorizedProfile` type with two small adapters.
Keep both adapters in the existing dependencies module unless it becomes too large.

| Operation | Session and authorization pattern |
| --- | --- |
| Database-only owner read | Session-bound owner dependency uses `AppSession`, returns scalar context, and shares that session with the query. No extra session or factory needed. |
| Database-only owner write | Same adapter; verify current profile/owner in the protected write unit before staging changes. A SQLAlchemy session alone does not guarantee a SQLite snapshot or lock. |
| Upload or provider-backed operation | Detached owner dependency opens/closes its own short session. Pass context and app factory to the operation; reload and recheck authority under the write lock before persisting effects. |
| Account-only operation | Shared account dependency reuses `require_account` and the operation session. Existing account ORM values are sufficient here; do not invent another context hierarchy. |
| Public read | Existing read session; no owner or account dependency. |
| OAuth callback or logout | Dedicated existing policy, as listed in the inventory; no blanket owner dependency. |

- Both owner adapters copy the same fields and reuse the same ownership check.
  The detached adapter must not depend on `AppSession` if that would keep a second
  session open through provider work.
- Default-profile routes resolve the configured default through the same policy;
  no synthetic slug parameter and no separate authorization implementation.
- Private reads must remain profile-scoped. Album, import-session, and review-item
  IDs still require membership/ownership checks; owning a profile grants no access
  to another profile's resources.
- Manual creation also performs metadata work. Treat it and metadata refresh as
  provider-backed operations, not database-only writes.
- Refactor service boundaries only as needed to carry context and place checks
  before effects. Do not redesign import derivation, metadata matching, or jobs.

### Required checks after slow work

- **Spotify sync:** retain existing identity, owner, eligibility, connection,
  generation, membership, and failure-status guards.
- **ZIP upload:** authorize before storing the file; after streaming, recheck the
  captured profile identity and owner under the write lock in the transaction
  that creates the import session. On conflict, remove the unclaimed artifact,
  create no import session, dispatch no worker, and return 409. Reloading by slug
  alone is insufficient.
- **Other import entry points:** inspect preview, commit, diagnostics, and review
  resolution for provider calls. Release sessions during slow work where needed;
  recheck before persisting or queueing, and preserve source/review semantics.
- **Manual creation and metadata refresh:** copy provider inputs, close the read
  session, then reload/revalidate authority and target identity before saving.
  Preserve membership checks and shared catalog behavior; do not apply a prepared
  result to a replacement profile or unrelated album.
- **Spotify connect/disconnect/callback:** preserve OAuth-state ownership,
  invalidation, and locked rechecks. Shared request dependencies do not replace
  callback validation or final credential-write checks.
- **Profile replacement:** capture `profile_uuid` and compare it before writes
  after I/O; test delete/recreate even when ID, slug, and owner match. Keep
  tracking's generation checks too; they detect changes within a profile's lifetime.
- **Already accepted import jobs:** preserve existing profile-scoped execution and
  recovery. This migration guards request authorization through queue creation;
  it does not add cancellation of accepted jobs when ownership later changes.

## Proposed scheduled flow

Use explicit entry points sharing one tracking implementation:

```python
def sync_owned_profile(
    profile: AuthorizedProfile, *, open_session: OpenSession,
) -> dict[str, int]: ...

def sync_scheduled_profile(
    user_slug: str, *, open_session: OpenSession,
) -> dict[str, int]: ...
```

- Internally pass `AuthorizedProfile` or a separate
  `ScheduledTrackingTarget(user_slug)` to the shared workflow.
- Handle both types explicitly; reject unsupported values before provider work.
  Never use an implicit `else` fallback to scheduled execution.
- Use concrete types with required fields; avoid optional identity arguments,
  mode booleans, and a generic context hierarchy.
- Scheduled execution has no actor and does not construct an owner context.
- Only trusted job entry points select scheduled mode; HTTP callers cannot choose it.
- Require an active, sync-enabled profile with usable Spotify credentials.
- Capture profile ID and generation in the starting snapshot.
- Preserve default/all-user jobs, shared engine lifetime, and per-profile failure isolation.

## Transaction boundaries and revalidation

```mermaid
flowchart TD
    subgraph auth["HTTP owner dependency · short session"]
        owner["Resolve profile, authenticate account,<br/>verify ownership"]
    end
    owner -->|"Close session"| manual["AuthorizedProfile"]
    job["Trusted scheduled job"] --> scheduled["ScheduledTrackingTarget"]

    subgraph read["Shared workflow · read transaction"]
        validate["Validate authority and eligibility"]
        snapshot["Capture consistent profile,<br/>connection, and generation state"]
        validate --> snapshot
    end
    manual --> validate
    scheduled --> validate

    snapshot -->|"Close read session"| prepare["Spotify and MusicBrainz work<br/>No open database session"]

    subgraph write["Fresh write transaction"]
        lock["Acquire SQLite write lock"]
        guard{"Authority and run state<br/>still valid?"}
        commit["Stage changes and commit atomically"]
        reject["Roll back and report conflict"]
        lock --> guard
        guard -->|"Yes"| commit
        guard -->|"No"| reject
    end
    prepare --> lock
```

| Check | Required behavior |
| --- | --- |
| Manual authority | Match current profile ID, UUID, and owner account ID to the context at the starting read and under the commit lock. |
| Both execution modes | Retain active/eligible checks, credential presence, provider identity, checkpoint-account attribution, and generation comparisons. |
| Completion resolution | Preserve album-identity and membership checks against current state. |
| Profile replacement | Compare the permanent profile UUID; retain tracking generation checks for changes within that profile. |
| Invalidating writes | Credentials, restore, and checkpoints rotate generation per the [tracking redesign](spotify-tracking-redesign.md). |
| Final checks and writes | Run in the same locked transaction; checking before acquiring the lock leaves a race. |
| Failure status | Guard status writes too; stale runs cannot overwrite newer status. |
| Bearer-session revocation | Preserve current policy: no token reauthentication at commit, and revocation alone does not cancel in-flight work. Changing this requires a separate decision and tests. |

## Implementation scope and placement

| Area | Plan |
| --- | --- |
| Owner value | Small HTTP-independent module, e.g. `backend/app/authorization.py`. |
| Owner dependencies | Session-bound and detached adapters in `dependencies.py`; share policy and scalar context construction. |
| Scheduled target | Private one-field dataclass in the tracking feature; no separate module, base class, or registry. |
| Workflow guards | Adapt `_validate_initial` and `_guard_matches` to consume the contexts; do not add a parallel authorization-policy layer. Keep provider work, logging, failure status, and commits in the existing shared implementation. |
| Caller migration | Migrate all applicable routes and manual/scheduled tracking callers. Use the inventory as the completion checklist. |
| Transaction helpers | Keep extraction in review-plan group 2; group 1 changes authority representation and handoff. |
| All routers | Inspect every route, migrate applicable protected routes, and explicitly retain public/special policies. No permission framework. |
| Existing policies | Preserve Google sign-in, bearer-session storage, public reads, and Spotify OAuth state validation. Callbacks retain their OAuth-state checks and locked rechecks; the owner-header dependency does not replace them. |

## Profile UUID and Alembic upgrade

**Agreed design; implementation pending:** add `users.profile_uuid` as a unique,
non-null UUID string. Keep integer IDs, foreign keys, and URLs unchanged.

- Generate a random UUID at creation, including for the default profile.
- Preserve it through renames, ownership changes, and credential changes.
- Give a recreated profile a new UUID; do not derive it from slug or owner.
- Add it to `AuthorizedProfile` and capture it for scheduled tracking runs.
- Use a new Alembic revision after `0001`; never edit the frozen baseline.
  Backfill each existing profile with a distinct UUID, then enforce non-null and
  uniqueness using the repository's SQLite migration conventions.
- Update the `User` model, all creation paths, and default-profile seeding. Test
  populated-database upgrades, fresh databases, repeated startup, constraints,
  and foreign-key integrity. Existing UUIDs must never be regenerated at startup.
- Alembic is now included from `main`. Follow the
  [schema migration guide](data-layer.md#schema-migrations) and existing-database
  [adoption procedure](deployment.md#adopt-an-existing-sqlite-database).
- No product-policy input is required for the current plan: preserve public reads,
  idempotent logout, OAuth policies, and accepted-job behavior. Ask the owner only
  if implementation would require changing those policies.

## Migration stages and removal checklist

Implement in reviewable stages; all stages are required for app-wide completion.

| Stage | Deliverable |
| --- | --- |
| 1 | Confirm every registered route against the inventory; add the profile UUID model, migration, creation/backfill behavior, and regression coverage. |
| 2 | Add scalar owner context, shared owner/account dependencies, and focused policy/lifetime tests. |
| 3 | Migrate owner routes in users, default albums, imports, and Spotify; preserve account-only, callback, logout, and public behavior. |
| 4 | Replace optional tracking identity arguments with explicit manual/scheduled callers; keep one guarded workflow. |
| 5 | Remove obsolete plumbing, run full checks, reconcile every inventory row, and obtain an independent implementation review. |

Remove after migrating their callers:

- `users.py::_require_owner` and repeated owner/header plumbing in protected routes.
- Authentication inside `_default_album_library`; retain a thin repository adapter
  only if useful, consuming the common owner dependency.
- Manual closing/reopening of injected authorization sessions around slow work.
- Optional tracking identity arguments, implicit scheduled fallback, and unused
  wrappers/imports/fixtures for those contracts.
- Superseded documentation and tests that preserve removed internal APIs.

Retain shared `require_account`/ownership primitives where used by dependencies,
OAuth validation, operator scripts, or supported tests. Search all callers before
removing or renaming them. Keep legitimate bearer handling for session revocation.
Do not retain duplicate old/new auth paths as compatibility scaffolding, and do
not delete existing API routes merely because their auth plumbing is replaced.

## Acceptance and maintenance

- Account for every inventory row: migrated and tested, or explicitly retained
  with a reason. Compare against actual registered routes, not just text search.
- Verify owner success and every HTTP outcome listed above, including preserved
  idempotent logout and callback behavior.
- Verify both owner adapters return plain values and use the configured sessions;
  the detached adapter releases its session before provider work.
- Verify incomplete manual authority cannot select scheduled execution and
  unsupported context values are rejected before provider work.
- Preserve coverage for owner change, eligibility loss, credential replacement,
  disconnect/reconnect, profile replacement, restore, and overlapping runs.
- Verify scheduled runs need no actor and isolate profile failures.
- Add post-I/O tests for upload, creation, and refresh authority/target changes;
  verify rejected uploads leave no artifact, import row, or dispatched worker.
- Audit remaining `require_profile_owner`, `_require_owner`, `require_account`,
  bearer-header, explicit session-close, and optional tracking-ID usages; explain
  legitimate survivors. No obsolete auth path may remain reachable.
- Preserve route paths, public access, schemas, and error shapes except the
  documented post-I/O conflict behavior. Update frontend handling only if needed.
- Mock providers; run `make test` with an available Python environment. If frontend
  changes are needed, also run its build and lint.
- Have an independent reviewer check inventory coverage, obsolete-path removal,
  session boundaries, and authorization regressions; resolve demonstrated blockers.
- On completion, replace proposed names with actual code links, update current
  behavior/status, and mark review-plan group 1 complete after acceptance passes.

Existing regression tests (also inspect import, metadata-refresh, manual-album,
Google-auth, public-read, and frontend tests relevant to migrated routes):

- `tests/test_api_profile_authorization.py`
- `tests/test_spotify_tracking_checkpoint.py`
- `tests/test_spotify_tracking_transitions.py`
- `tests/test_spotify_tracking_service.py`
