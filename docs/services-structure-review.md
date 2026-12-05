# Services structure review

**Status: service destination map proposed. Tracking, Connections, artwork,
authentication, metadata, and profile library actions have been implemented.**
The original review covered all 38 application
modules under `backend/app/services/` (41 Python files including package markers).
This is a destination map for future workflow work, not authorization for an
app-wide move. The [tracking proposal](spotify-tracking-structure-proposal.md)
records the completed tracking slice. Other destinations remain proposals unless
identified as moved below. The tracking and imports paths in this review
predate the listening-model redesign. [Current services](backend.md#services)

## Verdict

- Organize substantial, cohesive features as packages under `services/`.
- Keep provider clients, persistence, and HTTP infrastructure in appropriate
  separate locations. Not everything belongs under services.
- Small cohesive services can remain individual modules. Do not create one
  package per existing service file.
- A generic `shared/` folder is unnecessary: reusable behavior should retain
  an explicit owner, such as metadata or database infrastructure.
- Folder moves improve ownership and navigation; mixed responsibilities still
  need deliberate function boundaries and tests.

Feature package conventions are documented in [application boundaries](architecture-boundaries.md#feature-package-convention).

## Workflow redesign principles

Redesign one complete workflow at a time, including its callers, persistence,
failure handling, and retirement of the old execution path. Settle the workflow's
product and data-integrity requirements before implementation. Keep its concrete
decisions in one feature plan; other documents link to that plan.

- Give each responsibility one clear owner. Expose provider calls, transaction
  boundaries, and other side effects. A direct function and an existing data
  structure are preferable to another interface or framework without a concrete need.
- Replace and remove: migrate callers, delete superseded implementations and
  forwarding facades, and remove state no longer needed. Moving code into new
  files is organization; it does not by itself reduce complexity.
- Tests protect intended requirements, not every historical behavior. Rewrite or
  delete tests tied to obsolete interfaces, representations, or incidental
  behavior. Do not preserve production code solely to satisfy such tests. Cover
  the intended replacement; investigate failures before deciding what to change.
- Make persisted-data transitions explicit. Prefer migration or normalization at
  an input boundary to carrying old representations through every runtime layer.
  Retain compatibility only for an identified supported state and purpose.
- Keep the task bounded. Necessary shared-caller updates are included; redesigning
  neighboring workflows is separate work. A destination map does not authorize
  creating every proposed package or moving every module at once.
- Evaluate the final execution path and the concepts a maintainer must understand.
  Report relocated code, eliminated mechanisms, and introduced mechanisms
  separately. For a cleanup with little new capability, expect normal runtime
  code to stay roughly flat or shrink; explain material growth. Keep migrations,
  tests, and documentation separate from runtime counts. Do not sacrifice
  readability or integrity checks to hit a line quota.

Completion requires both meaningful validation and a simpler supported design.
Passing old tests or deleting old filenames alone is insufficient.

## Eventual structure

Names below are recommendations, not requirements to create every module now.

```text
backend/app/
  clients/
    google_auth.py
    spotify_user.py
    spotify_catalog.py
    musicbrainz.py
    lastfm.py
  artwork_static_files.py
  services/
    spotify_tracking/
      entrypoints.py
      workflow.py
      preparation.py
      completion.py
      models.py
    imports/
      ...existing feature modules...
      entrypoints.py
      normalization.py
      spotify_archive.py
    metadata/
      entrypoints.py
      lookup.py
      scoring.py
      records.py
      refresh.py
    artwork/
      entrypoints.py
      cache.py
      backfill.py
      maintenance.py
    library/
      entrypoints.py
      manual.py
      activity.py
    auth/
      entrypoints.py
      google_sign_in.py
      sessions.py
      profiles.py
      models.py
    connections/
      entrypoints.py
      contributors.py
      paths.py
      payloads.py
      models.py
    spotify_access_service.py
    spotify_oauth_service.py
    public_activity_service.py
    credit_fact_service.py
```

## Findings that affect the design

| Area | Evidence and implication |
| --- | --- |
| Tracking | The original `derive.py` mixed legacy policy, fetching, completion rules, and enrichment. The tracking slice now separates provider work in `preparation.py` from supplied-data rules in `completion.py`. |
| Connections | The `connections/` feature package coordinates scoped reads, contributor selection, graph exploration and path search. Its read repository narrows person details and direct album connections to relevant credits. |
| Artwork | `ArtworkStaticFiles` is FastAPI HTTP infrastructure. The cache handles files for one album. Artwork maintenance owns catalog iteration and the guarded checkpoint shared with backfill. |
| Spotify | User-token tracking, OAuth connection lifecycle, and application-credential catalog lookup serve different use cases. Do not combine them solely because they use Spotify. |
| Imports | The existing package is useful. `matching.py` can trigger remote metadata resolution and cache staging through `AlbumLookup`; it is not entirely pure calculation. ZIP parsing is local import behavior, not a remote client. |
| Authentication | The `auth/` feature package owns sign-in, bearer sessions, profile ownership and operator binding. Google transport lives in `clients/google_auth.py`. See the [authorization workflow](authorization.md#authentication-and-profile-access-redesign). |
| Profile library actions | The [library package](backend.md#profile-library-actions) coordinates owner actions, bounded manual metadata enrichment and post-commit activity. |
| Small services | Public activity (234 lines), administrative deletion (12), and credit maintenance (56) are cohesive enough to remain standalone. A package for each adds little. |

## Complete module mapping

Current paths are relative to `backend/app/services/`. Proposed paths are relative
to the same folder unless they start with `backend/app/`.

| Current modules | Proposed home or decision |
| --- | --- |
| Former `spotify_tracking_service.py` | Moved to `spotify_tracking/entrypoints.py`. |
| `spotify_tracking/workflow.py`, `spotify_tracking/models.py` | Retained. The workflow owns the commit and models owns the scheduled target. |
| Former `spotify_tracking/derive.py` | Replaced by `spotify_tracking/preparation.py` and provider-free rules in `completion.py`. |
| `spotify_access_service.py` | Keep the small shared live-sync eligibility policy |
| `spotify_oauth_service.py` | Keep the distinct connection workflow for now |
| Former `spotify_catalog_service.py` | Moved to `backend/app/clients/spotify_catalog.py`; retains application credentials |
| Former `lastfm_import_client.py` | Moved to `clients/lastfm.py` for provider HTTP and pagination; import workflows own acquisition |
| Former `import_service.py` | Moved to `imports/entrypoints.py`, retaining runner and outcome responsibilities |
| Former `import_parsers.py` | Moved to `imports/normalization.py`; owns import records and normalization |
| Former `spotify_import_parser.py` | Moved to `imports/spotify_archive.py`; owns ZIP validation and parsing |
| `imports/candidate_results.py`, `imports/candidate_workflow.py`, `imports/events.py`, `imports/history.py` | Keep in imports; revisit calculation/effect separation with that workflow |
| `imports/lastfm.py`, `imports/lastfm_candidates.py`, `imports/matching.py`, `imports/metadata.py` | Keep in imports; distinguish provider/cache resolution from calculation |
| `imports/progress.py`, `imports/review.py`, `imports/spotify.py`, `imports/spotify_candidates.py` | Keep in imports; preserve progress, resolution, and recovery checkpoints |
| `imports/spotify_completion.py`, `imports/spotify_diagnostics.py`, `imports/spotify_source.py`, `imports/track_matching.py` | Keep in imports; do not merge ZIP completion rules with live tracking |
| Former `auth_service.py` | Replaced by `auth/` and `clients/google_auth.py`. |
| Former `manual_album_service.py` and `user_activity_logging.py` | Replaced by `library/entrypoints.py`, `library/manual.py`, and `library/activity.py`. |
| Former `metadata_refresh_logging.py` and root `metadata_refresh_service.py` | [One persisted refresh workflow](musicbrainz.md#persisted-metadata-refresh-design) under `metadata/`, for the editor and maintenance commands. |
| Former `artwork_cache_service.py`, `artwork_backfill_service.py` | Moved to `artwork/cache.py` and `artwork/backfill.py`, with public operations in `artwork/entrypoints.py`. `artwork/maintenance.py` coordinates catalog caching and guarded updates. |
| Former `artwork_static_files.py` | Moved to `backend/app/artwork_static_files.py`, outside services. |
| Former `credit_intelligence_service.py` | Replaced by the `connections/` feature modules shown above |
| `credit_fact_service.py` | Keep as small maintenance service; colocate later only if useful |
| `public_activity_service.py` | Keep as one cohesive module |

Retain the existing package markers as appropriate; avoid re-export scaffolding.
The mapping accounts for all 38 non-marker modules.

## Shared dependencies and exceptions

- Shared album lookup and matching live in `services/metadata/`. MusicBrainz
  and Cover Art Archive requests live in `clients/musicbrainz.py`. Manual
  creation, imports, tracking, refresh, and artwork use these shared boundaries.
- `backend/app/credit_projection.py` remains below services because repositories
  use its pure calculations too.
- Transaction mechanics remain in database infrastructure; profile-authority
  values can remain in `authorization.py`.
- Last.fm imports pure records and normalizers from `imports/normalization.py`.
  That is an explicit output contract, not a dependency on database/workflow code.
  Its adapter remains import-owned.
  Do not duplicate DTOs or build a global shared hierarchy merely to remove
  `services` from an import path.
- Feature workflows coordinate clients and repositories. Pure calculations
  have no hidden I/O. Clients own provider details; they do not own application
  writes or transaction checkpoints.

## Decisions and implementation order

- No architectural blocker was found in the tracking-first proposal.
- The [tracking plan](spotify-tracking-structure-proposal.md) covers the
  implemented per-run fact deduplication and completed-state retirement.
- [Persisted metadata refresh](musicbrainz.md#persisted-metadata-refresh-design)
  and [shared lookup](musicbrainz.md#shared-lookup-and-client-design) are implemented.
- Independently review the remaining import workflows as they are touched.
  This broad review does not add those redesigns to group 3.
- Keep mechanical moves separately reviewable from behavior-sensitive extractions.
  Preserve the explicit requirements of each workflow plan; update callers and
  mock targets, and intentionally revise tests when supported behavior changes.

This map records the completed tracking, Connections, artwork, authentication,
metadata, and profile library work and the proposed destinations for remaining
workflows.
