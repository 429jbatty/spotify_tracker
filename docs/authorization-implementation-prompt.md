Implement the app-wide authorization blueprint in /Users/jacobbattenberg/Documents/github/spotify_tracker-router-boundaries.

You are the implementation agent, using Sol High. The parent agent will independently review your code and validation when you finish. Work in this existing worktree only. Do not create another worktree, commit, push, deploy, or migrate/adopt any existing development or production database. Do not spawn further agents.

Read AGENTS.md, docs/authorization.md, docs/authorization-route-inventory.md, docs/spotify-tracking-code-review.md (group 1), docs/data-layer.md, and the relevant migration/deployment instructions first. Read docs/logging.md before changing application logs. Apply relevant local skills for high-risk import/business-rule work where applicable. Follow the blueprint, making routine implementation decisions without stopping for approval. If a substantive conflict with the agreed product policies appears, send the parent a concrete explanation before dependent changes.

CURRENT STATE
- This branch is codex/router-boundaries, based on main fd2ba06, with Alembic baseline 0001 integrated.
- There is substantial pre-existing uncommitted tracking redesign code plus documentation. Preserve it. Treat the current working files as your starting point, not HEAD. Do not reset, stash away, overwrite, or discard that work.
- The full backend suite passed: 387 tests, one skipped, using isolated test data and the shared Python environment below.
- This task implements group 1 only. Groups 2 and 3 (generic transaction infrastructure extraction and broader tracking/module cleanup) are not authorized scope unless a minimal supporting change is necessary for group 1.

REQUIRED OUTCOME
1. Add immutable scalar AuthorizedProfile(profile_id, profile_uuid, user_slug, actor_account_id), with canonical resolved identities. No ORM/session/token/permission flags in it. No permission framework, registry, base-class hierarchy, or global auth state.
2. Add users.profile_uuid: random, unique, non-null, immutable during profile lifetime. Preserve integer foreign keys and URLs. New profiles including default seeding get a fresh UUID; renamed/rebound/reconnected profiles retain it. A recreated profile gets a new UUID even when ID/slug/owner are reused.
3. Implement a new Alembic revision after 0001, with a per-row UUID backfill and SQLite-safe constraints/foreign-key handling. Never modify the frozen 0001 baseline. Preserve populated data and dependent rows; test migration rollback/integrity where applicable and repeated startup. Check default-seed and every profile creation path.
4. Centralize owner policy with small session-bound and detached dependencies using the same context construction. Reuse existing auth primitives. Share AppSession for short database-only operations; own/close a short session before return for slow provider/upload work. Use the application factory and overrides; no new engines/schema initialization in request paths.
5. Inventory and handle ALL registered routes, not just Spotify. Migrate owner routes in users.py, albums.py (including default-profile APIs), imports.py, spotify.py. Centralize account-only authentication where appropriate. Preserve public profile/Connections/activity/health reads, OAuth-state flows, Google sign-in, and idempotent logout. Inspect and reconcile all 50 route-inventory rows, record actual verification evidence, and compare inventory to registered routes.
6. Preserve profile resource scoping: album memberships, import-session ownership, review-item ownership. Add checks at the protected write boundary; do not assume a SQLAlchemy session alone provides a SQLite snapshot/lock. Preserve current initial response precedence, route paths, schemas and error shapes, except explicitly specified post-I/O authority conflicts (409).
7. For ZIP uploads, authorize before file storage; after streaming, verify captured UUID/profile/owner under the write lock in the same transaction as import creation. Conflict must remove the unclaimed artifact, create no import row and dispatch no worker; dispatch only after commit.
8. Inspect import preview/commit/diagnostics/review services for slow/provider work and persisted effects. Carry/recheck authority after I/O where needed without redesigning derivation, matching, recovery or accepted-job execution. Already accepted jobs do not gain owner-change cancellation.
9. Manual album creation and metadata refresh perform provider work: detach inputs and close read sessions, then recheck authority and target identity before saving. Do not apply stale work to a replacement profile/unrelated album or resurrect removed memberships. Preserve shared catalog semantics, logging and fallback behavior.
10. Tracking must have explicit manual and scheduled entry points/types. Reject unsupported context values before providers; no implicit else-scheduled fallback or optional profile/actor ID API. Keep a private small scheduled target, one shared provider/commit/logging workflow, existing initial/final guards, account/generation comparisons, identity rules, failure-status fencing, and batch isolation. Include UUID guards for both modes.
11. Preserve Spotify callback and disconnect locked rechecks and OAuth-state invalidation; shared request dependencies do not replace OAuth validation. Ownership changes and credential changes during provider calls must still fence old work.
12. Remove superseded router helpers, repeated owner/header plumbing, manual closing of injected auth sessions, unused wrappers/imports, optional tracking identity arguments and tests tied solely to removed APIs. Search every caller first; retain legitimate shared primitives, callback logic, operator usage and bearer revocation. Do not leave old/new reachable auth implementations or compatibility scaffolding. Do not delete default-profile endpoints.
13. Update authorization docs and route inventory to accurate implemented names/behavior, retain concise bullets/tables/Mermaid, record tests and legitimate old-pattern survivors. Mark group 1 ready for parent review, not independently reviewed/complete until the parent verifies it.

VALIDATION
- Add meaningful regression tests for UUID migration/backfill, all creation paths/seed stability, same-ID/slug/owner replacement, context dispatch and dependency lifetimes, owner/cross-owner/public/account-only route behavior, OAuth/logout behavior, post-I/O profile/owner/target changes, upload cleanup/no queue on rejection, tracking stale/overlap/failure guards, and library/import scoping.
- Mock all providers. Do not make live MusicBrainz/Spotify/Last.fm calls. Do not run tests against the repo's existing unversioned local database.
- Python: /Users/jacobbattenberg/Documents/github/spotify_tracker/.venv/bin/python (Alembic installed). This worktree has no .venv.
- Run focused tests during implementation, then make test PYTHON=/Users/jacobbattenberg/Documents/github/spotify_tracker/.venv/bin/python.
- For full discovery, launch subprocess with DATA_DIR and MEDIA_DIR under a TemporaryDirectory and REMOVE DATABASE_URL from its environment. This ensures import-time app creation uses a temporary DB; setting DATABASE_URL breaks the test of DATA_DIR's default-location behavior.
- If frontend changes become necessary, run its build and lint. Otherwise preserve frontend contracts.
- Run git diff --check, compare registered routes with inventory, search obsolete auth patterns, and report survivors. Avoid adding tests that merely mirror the implementation.

HANDOFF
Send the parent progress updates at meaningful milestones. When done report:
- What changed and which new files/modules were necessary.
- Migration strategy and evidence from populated/fresh/integrity tests.
- Route coverage and intentionally retained special/public policies.
- Removed APIs/helpers and any legitimate remaining occurrences.
- Exact checks/results, limitations, any uncompleted requirements.
Do not claim complete if a requirement is untested or deferred. Continue through routine failures rather than leaving a partial migration.
