# Authorization route inventory

**Status: migration pending.** Companion checklist for the
[authorization blueprint](authorization.md). Every current HTTP route is listed
below; paths assume the configured API prefix (normally `/api`). Compare this
inventory with registered routes again during implementation and before completion.

## Checklist rules

- Owner routes: migrate to common policy/context and test the indicated boundary.
- Account routes: centralize account authentication without inventing a profile owner.
- Public and special routes: retain their policies and verify them; no forced owner dependency.
- Mark each row `Done` only with implementation/test evidence or an explicit retained-policy reason.
- Do not remove default-profile API routes as part of removing old auth helpers.
- Provider/session classifications below guide investigation; trace service calls before choosing the adapter.

## Routes

### album_state.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `GET /album-state` | Public | Retain public access; verify no owner dependency. | Pending |

### albums.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `POST /albums/{album_id}/refresh-metadata` | Default-profile owner | Migrate; detached authority across metadata work; recheck owner and target before protected write. | Pending |
| `POST /albums` | Default-profile owner | Migrate; detached authority across metadata work; recheck owner and target before protected write. | Pending |
| `PATCH /albums/{album_id}` | Default-profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `POST /albums/{album_id}/listens` | Default-profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `DELETE /albums/{album_id}/listens` | Default-profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `POST /albums/{album_id}/merge` | Default-profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `DELETE /albums/{album_id}` | Default-profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `PUT /albums/{album_id}/your-tags` | Default-profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `PUT /albums/{album_id}/your-feedback` | Default-profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |

### auth.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `GET /auth/google/start` | Public sign-in entry | Retain Google state creation and authorize response. | Pending |
| `GET /auth/me` | Account | Use shared account dependency; preserve account payload. | Pending |
| `POST /auth/logout` | Special: session revocation | Retain idempotent 204, including missing/invalid token; do not require owner or valid account. | Pending |
| `GET /auth/google/callback` | Special: OAuth state | Retain Google state consumption, identity checks, and error/redirect behavior. | Pending |

### credit_intelligence.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `GET /users/{user_slug}/connections/recurring` | Public | Retain public access; verify no owner dependency. | Pending |
| `GET /users/{user_slug}/connections/contributors` | Public | Retain public access; verify no owner dependency. | Pending |
| `GET /users/{user_slug}/connections/graph` | Public | Retain public access; verify no owner dependency. | Pending |
| `GET /users/{user_slug}/connections/album-pairs` | Public | Retain public access; verify no owner dependency. | Pending |
| `GET /users/{user_slug}/connections/album-connection` | Public | Retain public access; verify no owner dependency. | Pending |
| `GET /users/{user_slug}/connections/people/{person_key:path}` | Public | Retain public access; verify no owner dependency. | Pending |

### health.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `GET /health` | Public | Retain public access; verify no owner dependency. | Pending |

### imports.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `POST /users/{user_slug}/imports/preview` | Profile owner | Migrate; trace provider calls and write/queue boundaries; recheck after slow work; preserve import semantics. | Pending |
| `POST /users/{user_slug}/imports/commit` | Profile owner | Migrate; trace provider calls and write/queue boundaries; recheck after slow work; preserve import semantics. | Pending |
| `POST /users/{user_slug}/imports/spotify/upload` | Profile owner | Migrate; detached upload authority; locked recheck with import creation; cleanup on rejection; dispatch only after commit. | Pending |
| `GET /users/{user_slug}/imports` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `GET /users/{user_slug}/imports/{import_session_id}/logs` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `GET /users/{user_slug}/imports/{import_session_id}/diagnostics` | Profile owner | Migrate; trace provider calls and write/queue boundaries; recheck after slow work; preserve import semantics. | Pending |
| `GET /users/{user_slug}/imports/review` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `POST /users/{user_slug}/imports/review/{review_item_id}/resolve` | Profile owner | Migrate; trace provider calls and write/queue boundaries; recheck after slow work; preserve import semantics. | Pending |
| `DELETE /users/{user_slug}/imports/{import_session_id}` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |

### public.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `GET /public/recent-listens` | Public | Retain public access; verify no owner dependency. | Pending |
| `GET /public/splash` | Public | Retain public access; verify no owner dependency. | Pending |

### spotify.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `POST /users/{user_slug}/spotify/connect` | Profile owner | Migrate request authority; preserve eligibility and owner-bound OAuth-state creation. | Pending |
| `GET /users/{user_slug}/spotify/status` | Profile owner | Migrate; session-bound owner read; preserve credential/status scoping. | Pending |
| `POST /users/{user_slug}/spotify/sync` | Profile owner | Migrate; explicit manual context; preserve starting and final tracking guards. | Pending |
| `DELETE /users/{user_slug}/spotify` | Profile owner | Migrate request authority; preserve locked owner recheck and OAuth invalidation. | Pending |
| `GET /spotify/callback` | Special: OAuth state | Retain provider/state checks and error/redirect behavior; Spotify keeps locked credential rechecks. | Pending |

### users.py

| Route | Policy | Required action | Status |
| --- | --- | --- | --- |
| `GET /users` | Public | Retain public access; verify no owner dependency. | Pending |
| `POST /users` | Account | Use shared account dependency; preserve profile-creation eligibility. | Pending |
| `GET /users/{user_slug}/album-state` | Public | Retain public access; verify no owner dependency. | Pending |
| `GET /users/{user_slug}/export` | Profile owner | Migrate; session-bound owner read; preserve owner-only export. | Pending |
| `POST /users/{user_slug}/albums` | Profile owner | Migrate; detached authority across metadata work; recheck owner and target before protected write. | Pending |
| `POST /users/{user_slug}/albums/{album_id}/listens` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `DELETE /users/{user_slug}/albums/{album_id}/listens` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `PUT /users/{user_slug}/albums/{album_id}/your-tags` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `PUT /users/{user_slug}/albums/{album_id}/your-feedback` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `POST /users/{user_slug}/albums/{album_id}/refresh-metadata` | Profile owner | Migrate; detached authority across metadata work; recheck owner and target before protected write. | Pending |
| `PATCH /users/{user_slug}/albums/{album_id}` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `POST /users/{user_slug}/albums/{album_id}/merge` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |
| `DELETE /users/{user_slug}/albums/{album_id}` | Profile owner | Migrate; session-bound read/write, with resource scoping and protected writes. | Pending |

## Completion evidence

- Baseline: 50 routes across 9 router modules registered in `backend/app/main.py`.
- During implementation, record the test names/checks for each module below.

| Router module | Implementation or retained-policy evidence | Verification |
| --- | --- | --- |
| `album_state.py` | Pending | Pending |
| `albums.py` | Pending | Pending |
| `auth.py` | Pending | Pending |
| `credit_intelligence.py` | Pending | Pending |
| `health.py` | Pending | Pending |
| `imports.py` | Pending | Pending |
| `public.py` | Pending | Pending |
| `spotify.py` | Pending | Pending |
| `users.py` | Pending | Pending |

Include application-mounted non-router surfaces in the final audit (for example
static artwork and API documentation); preserve existing exposure. Reconcile added
or removed routes instead of treating this baseline count as a permanent invariant.
