# Spotify tracking service structure proposal

**Status: proposed, not implemented.** Independent investigation for group 3 of
the [review plan](spotify-tracking-code-review.md). Focus on live tracking's
service boundaries now; organize other workflows separately. The broader
[root-module inventory](spotify-tracking-code-review.md#group-3-scope-and-relocation-inventory)
remains required group-3 work.

The [all-services structure review](services-structure-review.md) supports this
tracking-first direction and maps the remaining service modules for future work.
It does not require a package for every service or an app-wide move now.

## Recommendation

Expand the existing `services/spotify_tracking/` package. Keep `services/` as
the application-operation folder; no additional umbrella `spotify/` hierarchy
or generic workflow/domain framework is needed.

```text
backend/app/
  clients/
    spotify_user.py
  services/
    spotify_tracking/
      entrypoints.py
      workflow.py
      preparation.py
      completion.py
      models.py
    spotify_access_service.py       # shared eligibility
    spotify_oauth_service.py        # connection lifecycle
    spotify_catalog_service.py      # import catalog adapter
```

## Current responsibilities and destinations

| Current location | Responsibility | Proposed destination |
| --- | --- | --- |
| `services/spotify_tracking_service.py` | Manual/scheduled entry points, standalone database lifetime, batch dispatch, outcome logging, exception sanitization, client construction | `spotify_tracking/entrypoints.py`; client factory moves beside the client |
| `spotify_tracking/workflow.py` | Snapshot read, generation initialization, guard checks, provider coordination, atomic commit, guarded failure status | Keep; rename `_checkpoint` to `_commit_tracking_result` |
| `spotify_tracking/derive.py` | Legacy start policy, play fetching, progress calculation, repeat shortcut, MusicBrainz enrichment | `spotify_tracking/preparation.py`, delegating provider-free rules to completion |
| Root `tracking.py` | Progress/completion rules with a hidden album-metadata fetch and wall-clock access | `spotify_tracking/completion.py`; supply album facts and time explicitly |
| `spotify_tracking/models.py` | Completion intents, prepared values, expected errors | Keep; also own the private scheduled target currently imported from workflow |
| Root `spotify_manager.py` | User-token refresh, recent-play requests/filtering, Spotify album facts, response normalization | `clients/spotify_user.py` |
| `_spotify_client` and `utils.get_local_credentials` | Assemble application settings and the profile refresh token | `create_user_spotify_client(refresh_token)` beside the client |

- Preserve public entry-point function names; update routers/jobs to import
  `spotify_tracking.entrypoints` directly.
- Remove superseded modules and update callers, mocks, docs, and logger-name
  references. No forwarding facade or separate logging module is needed.
- Keep the legacy start policy as a named private helper in preparation.
- Keep `TrackingSnapshot` unless an actual ambiguity justifies a rename; it
  already describes persisted state captured consistently before provider work.
- Moving the credentials helper does not relocate unrelated state helpers into
  the client; handle the rest of `utils.py` through the root-module inventory.

## Boundaries to keep outside tracking

| Existing dependency | Why it stays outside |
| --- | --- |
| `spotify_oauth_service.py` | Coordinates connection/state/token exchange and locked credential writes, rather than album-listen tracking. Keep this connection workflow separate. |
| `spotify_access_service.py` | Small shared eligibility policy used by both connection and tracking. |
| `spotify_catalog_service.py` | Batch catalog lookup for imports/remediation using application credentials. It must not acquire a profile refresh-token dependency. |
| Album metadata service and MusicBrainz resolver/client | Shared by tracking, manual creation, imports, and artwork. Their relocation belongs to shared metadata work, never under the tracking package. |
| Metadata refresh and artwork services | Independent workflows with their own persistence/provider boundaries. |

## Function contracts

| Module | Inputs and work | Output or effect |
| --- | --- | --- |
| `entrypoints.py` | Authorized profile or scheduled slug; supplied session factory, or standalone job lifetime | Counts/batch outcomes and correlated logging; invokes one shared workflow |
| `workflow.py` | Execution context, factory, client factory | Reads detached state, closes the session, constructs the client, invokes preparation, validates and commits, guards failure status |
| `preparation.py` | Snapshot and user client | Resolves starting progress, fetches plays and needed album facts, calls completion rules, applies repeat hints and shared enrichment, builds `PreparedTracking` |
| `completion.py` | Copied partials, ordered plays, supplied album facts, threshold, explicit `now` | Proposed progress and completion candidates; no database, provider, or hidden wall-clock calls |
| `spotify_user.py` | Application settings plus the current profile refresh token | Provider-specific requests, authentication, filtering, and normalized Spotify data; no application database writes |

Preparation keeps the legacy-baseline early return before album-fact fetching.
One small pure helper can determine which album facts are needed after effective
partials and stale cleanup are accounted for. Reuse existing shapes rather than
adding parallel classes for every phase.

Dependency direction:

```text
router/job -> entrypoints -> workflow -> repositories + transaction helpers
                                   -> preparation -> user Spotify client
                                                  -> completion rules
                                                  -> shared metadata service
```

## Change and verification scope

- **Mechanical changes:** move entry points/client, rename preparation/commit,
  migrate imports/mock targets/logger references/docs, and remove old modules.
- **Behavior-sensitive extraction:** remove Spotify calls from progress rules,
  supply time explicitly, separate completion calculation from enrichment.
- Preserve UUID/owner, eligibility, credentials/provider-account, generation,
  checkpoint-account, membership/identity, and failure-status guards.
- Preserve single-page fetching, timestamp filtering, 48-hour expiry, unique
  tracks, completion flags/timestamps, empty-fetch behavior, and API counts.
- Preserve legacy valid/invalid/missing cursor behavior, discarded unattributed
  partials, baseline-only runs, and failed-attempt persistence behavior.
- Preserve repeat enrichment shortcuts, MusicBrainz fallback, and provider errors.
- Keep provider work outside database sessions and preserve atomic commits.
- Test provider-free rules directly and run existing integration regressions
  with mocked providers. Investigating this proposal made no code changes.

## Decision before implementation

**Album-fact request deduplication:** fetching facts up front may produce one
request per distinct new album. Today, rejected non-albums can be fetched again
for each play. Decide and test whether per-run deduplication is intentional;
do not introduce persistent caching or silently change provider-error behavior.
