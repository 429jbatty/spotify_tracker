# Authorization route inventory

**Status** — Reconciled against FastAPI registration and ready for independent
review. Companion to [profile authorization](authorization.md). Paths assume the
configured API prefix, normally `/api`. The route policy test compares the table
with the registered method/path pairs, including the Connections path converter.

## Routes

### auth.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `GET /auth/google/start` | Public sign-in entry | Public Google state creation and authorization URL. | Verified |
| `GET /auth/me` | Account | Shared account dependency and existing account payload. | Verified |
| `POST /auth/logout` | Special: session revocation | Session revocation and idempotent 204 for missing, invalid, and used tokens. | Verified |
| `GET /auth/google/callback` | Special: OAuth state | Google state consumption, verified identity, and existing error and redirect responses. | Verified |

### product.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `POST /product/landing` | Public | Anonymous browser UUID and bounded acquisition labels only. | Verified |
| `POST /users/{user_slug}/product/view` | Profile owner | One of four sections. Actor and profile come from the owner dependency. | Verified |

### credit_intelligence.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `GET /users/{user_slug}/connections/recurring` | Public | Public read through the existing route and data scope. | Verified |
| `GET /users/{user_slug}/connections/contributors` | Public | Public read through the existing route and data scope. | Verified |
| `GET /users/{user_slug}/connections/graph` | Public | Public read through the existing route and data scope. | Verified |
| `GET /users/{user_slug}/connections/album-connection` | Public | Public read through the existing route and data scope. | Verified |
| `GET /users/{user_slug}/connections/people/{person_key:path}` | Public | Public read through the existing route and data scope. | Verified |

### health.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `GET /health` | Public | Public read through the existing route and data scope. | Verified |

### imports.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `POST /users/{user_slug}/imports/preview` | Profile owner | Detached owner authorization, then a fresh authorized read after the Last.fm fetch. | Verified |
| `POST /users/{user_slug}/imports/commit` | Profile owner | Session-bound authorization and locked queue creation before worker dispatch. | Verified |
| `POST /users/{user_slug}/imports/spotify/upload` | Profile owner | Detached authority before storage, locked recheck after hashing, cleanup on conflict, and dispatch after commit. | Verified |
| `GET /users/{user_slug}/imports` | Profile owner | Session-bound owner read with the profile's receipt scope. | Verified |
| `GET /users/{user_slug}/imports/{import_session_id}/logs` | Profile owner | Session-bound owner read with the profile's receipt scope. | Verified |
| `GET /users/{user_slug}/imports/{import_session_id}/review` | Profile owner | Profile and receipt scoped conflict read. | Verified |
| `POST /users/{user_slug}/imports/{import_session_id}/review/{event_id}/dismiss` | Profile owner | Locked profile and receipt scoped conflict exclusion. | Verified |
| `POST /users/{user_slug}/imports/{import_session_id}/review/legacy/{candidate_id}/dismiss` | Profile owner | Locked profile and receipt scoped legacy review exclusion. | Verified |

### public.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `GET /public/recent-listens` | Public | Public read through the existing route and data scope. | Verified |
| `GET /public/splash` | Public | Public read through the existing route and data scope. | Verified |

### spotify.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `POST /users/{user_slug}/spotify/connect` | Profile owner | Session-bound authorization and locked eligibility check before storing owner-bound OAuth state. | Verified |
| `GET /users/{user_slug}/spotify/status` | Profile owner | Session-bound owner read of profile credentials and sync status. | Verified |
| `POST /users/{user_slug}/spotify/sync` | Profile owner | Detached owner context and explicit manual tracking with initial and final guards. | Verified |
| `DELETE /users/{user_slug}/spotify` | Profile owner | Session-bound authorization, locked owner and UUID recheck, and pending OAuth-state invalidation. | Verified |
| `POST /users/{user_slug}/listenbrainz/connect` | Profile owner | Verify a proof token and connect public history. | Verified |
| `GET /users/{user_slug}/listenbrainz/status` | Profile owner | Read ListenBrainz identity and acquisition status. | Verified |
| `POST /users/{user_slug}/listenbrainz/sync` | Profile owner | Acquire a bounded history prefix and resolve due events. | Verified |
| `DELETE /users/{user_slug}/listenbrainz` | Profile owner | Stop new acquisition while retaining listening history. | Verified |
| `GET /spotify/callback` | Special: OAuth state | OAuth state and provider checks, locked profile UUID recheck, and existing errors and redirect. | Verified |

### users.py

| Route | Policy | Implemented behavior | Status |
| --- | --- | --- | --- |
| `GET /users` | Public | Public read through the existing route and data scope. | Verified |
| `POST /users` | Account | Shared account dependency and one-profile eligibility. | Verified |
| `GET /users/{user_slug}/album-state` | Public | Public read through the existing route and data scope. | Verified |
| `GET /users/{user_slug}/export` | Profile owner | Session-bound owner export from the same SQLite read snapshot. | Verified |
| `POST /users/{user_slug}/albums` | Profile owner | Detached authorization, provider work without a session, and locked profile and album checks. | Verified |
| `POST /users/{user_slug}/albums/{album_id}/listens` | Profile owner | Locked owner write attaches the shared album and records a listen for this profile. | Verified |
| `DELETE /users/{user_slug}/albums/{album_id}/listens/{listen_id}` | Profile owner | Locked owner write scoped to the listen ID. | Verified |
| `PATCH /users/{user_slug}/albums/{album_id}/listens/{listen_id}` | Profile owner | Locked owner write scoped to the listen ID. | Verified |
| `PUT /users/{user_slug}/albums/{album_id}/your-tags` | Profile owner | Locked owner write with the route's existing membership or listen checks. | Verified |
| `PUT /users/{user_slug}/albums/{album_id}/your-feedback` | Profile owner | Locked owner write with the route's existing membership or listen checks. | Verified |
| `POST /users/{user_slug}/albums/{album_id}/refresh-metadata` | Profile owner | Detached authorization, provider work without a session, and locked profile and album checks. | Verified |
| `PATCH /users/{user_slug}/albums/{album_id}` | Profile owner | Locked owner write with the route's existing membership or listen checks. | Verified |
| `POST /users/{user_slug}/albums/{album_id}/merge` | Profile owner | Locked owner write with the route's existing membership or listen checks. | Verified |
| `DELETE /users/{user_slug}/albums/{album_id}` | Profile owner | Locked owner write with the route's existing membership or listen checks. | Verified |

## Verification

[`test_authorization_route_inventory.py`](../tests/test_authorization_route_inventory.py)
matches all registered routes and exercises every owner
route with missing, invalid, and cross-profile credentials. It verifies
profile lookup precedence, public and account access, idempotent logout,
and both session lifetimes through an overridden application factory. It also
checks the existing public media mount and API documentation routes.

| Router | Additional verification |
| --- | --- |
| `auth.py` | `test_api_google_auth_callback` covers start, success, cancellation, expired state, and provider failure. The route policy test verifies account payload and logout. |
| `credit_intelligence.py` | `test_api_credit_intelligence` verifies public reads, matching, and profile data scope for all six routes. |
| `health.py` | Anonymous health response in the route policy test. |
| `imports.py` | `test_listening_ingestion` covers imports and connected polling on the target schema. |
| `public.py` | `test_api_public_activity` covers public activity and splash data. |
| `spotify.py` | `test_api_profile_authorization`, `test_spotify_oauth_service`, and the tracking transition and checkpoint tests cover eligibility, callback state, disconnect, UUID replacement, failure status, and overlapping runs. |
| `users.py` | The album action, profile authorization, activity logging, and authorization boundary tests cover owner success, creation, shared catalog scoping, export, album writes, and post-I/O conflicts. |
