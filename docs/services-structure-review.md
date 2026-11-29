# Services structure review

**Status: proposal, not implemented.** Independent review of all 38 application
modules under `backend/app/services/` (41 Python files including package markers).
This is a destination map for future workflow work, not authorization for an
app-wide move. The [tracking proposal](spotify-tracking-structure-proposal.md)
remains the first implementation slice.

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

## Eventual structure

Names below are recommendations, not requirements to create every module now.

```text
backend/app/
  clients/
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
      lookup.py
      resolver.py
      refresh.py
    artwork/
      cache.py
      backfill.py
    library/
      manual.py
      activity.py
    auth/
      google_sign_in.py
      sessions.py
      profiles.py
    connections/
      queries.py
      contributors.py
      album_pairs.py
      paths.py
      payloads.py
      models.py
    spotify_access_service.py
    spotify_oauth_service.py
    public_activity_service.py
    admin_user_service.py
    credit_fact_service.py
```

## Findings that affect the design

| Area | Evidence and implication |
| --- | --- |
| Tracking | `spotify_tracking/derive.py::prepare_tracking` mixes legacy policy, fetching, completion rules, and enrichment. Separate supplied-data completion rules from orchestration; renaming alone does not resolve this. |
| Connections | `credit_intelligence_service.py` is 1,364 lines covering query orchestration, contributor aggregation, pathfinding, and payload formatting. Decompose within the feature. Queries already use repositories; no additional persistence rewrite is implied. |
| Artwork | `ArtworkStaticFiles` is FastAPI HTTP infrastructure. Cache code also mixes image/file operations with catalog batch maintenance. Relocation and responsibility extraction are separate tasks. |
| Spotify | User-token tracking, OAuth connection lifecycle, and application-credential catalog lookup serve different use cases. Do not combine them solely because they use Spotify. |
| Imports | The existing package is useful. `matching.py` can trigger remote metadata resolution and cache staging through `AlbumLookup`; it is not entirely pure calculation. ZIP parsing is local import behavior, not a remote client. |
| Authentication | Google sign-in, bearer sessions, profile ownership/creation, and operator binding can form a small feature package. Preserve current HTTP outcomes and transaction behavior during moves. |
| Manual library operations | The earlier illustrative feature list omitted these. Manual creation and activity logging have a natural library owner. |
| Small services | Public activity (234 lines), administrative deletion (12), and credit maintenance (56) are cohesive enough to remain standalone. A package for each adds little. |

## Complete module mapping

Current paths are relative to `backend/app/services/`. Proposed paths are relative
to the same folder unless they start with `backend/app/`.

| Current modules | Proposed home or decision |
| --- | --- |
| `spotify_tracking_service.py` | `spotify_tracking/entrypoints.py` |
| `spotify_tracking/workflow.py`, `spotify_tracking/models.py` | Keep; clarify commit naming and scheduled-target ownership |
| `spotify_tracking/derive.py` | `spotify_tracking/preparation.py`; extract provider-free rules into `completion.py` |
| `spotify_access_service.py` | Keep the small shared live-sync eligibility policy |
| `spotify_oauth_service.py` | Keep the distinct connection workflow for now |
| `spotify_catalog_service.py` | Eventually `backend/app/clients/spotify_catalog.py`; retain application credentials |
| `lastfm_import_client.py` | Eventually `backend/app/clients/lastfm.py`, or retain as an import-owned adapter; preserve its explicit normalized-event contract |
| `import_service.py` | `imports/entrypoints.py`; retain its actual runner and outcome responsibilities |
| `import_parsers.py` | `imports/normalization.py`; owns import records and normalization |
| `spotify_import_parser.py` | `imports/spotify_archive.py`; preserve ZIP validation and parsing |
| `imports/candidate_results.py`, `imports/candidate_workflow.py`, `imports/events.py`, `imports/history.py` | Keep in imports; revisit calculation/effect separation with that workflow |
| `imports/lastfm.py`, `imports/lastfm_candidates.py`, `imports/matching.py`, `imports/metadata.py` | Keep in imports; distinguish provider/cache resolution from calculation |
| `imports/progress.py`, `imports/review.py`, `imports/spotify.py`, `imports/spotify_candidates.py` | Keep in imports; preserve progress, resolution, and recovery checkpoints |
| `imports/spotify_completion.py`, `imports/spotify_diagnostics.py`, `imports/spotify_source.py`, `imports/track_matching.py` | Keep in imports; do not merge ZIP completion rules with live tracking |
| `auth_service.py` | Eventually `auth/google_sign_in.py`, `auth/sessions.py`, and `auth/profiles.py` |
| `manual_album_service.py`, `user_activity_logging.py` | `library/manual.py`, `library/activity.py` |
| `metadata_refresh_logging.py` | `metadata/refresh.py`; it owns a guarded refresh workflow, not only logging |
| `artwork_cache_service.py`, `artwork_backfill_service.py` | `artwork/cache.py`, `artwork/backfill.py` |
| `artwork_static_files.py` | `backend/app/artwork_static_files.py`, outside services |
| `credit_intelligence_service.py` | Connections feature decomposition shown above |
| `credit_fact_service.py` | Keep as small maintenance service; colocate later only if useful |
| `public_activity_service.py` | Keep as one cohesive module |
| `admin_user_service.py` | Keep as one small administrative module |

Retain the existing package markers as appropriate; avoid re-export scaffolding.
The mapping accounts for all 38 non-marker modules.

## Shared dependencies and exceptions

- Root `album_metadata_service.py`, `musicbrainz_resolver.py`, and
  `metadata_refresh_service.py` are inputs to shared metadata relocation.
  Root `musicbrainz_client.py` belongs with provider clients. None belongs
  beneath live tracking; manual creation, imports, and artwork also use them.
- `backend/app/credit_projection.py` remains below services because repositories
  use its pure calculations too.
- Transaction mechanics remain in database infrastructure; profile-authority
  values can remain in `authorization.py`.
- Last.fm currently imports pure records and normalizers from `import_parsers.py`.
  That is an explicit output contract, not a dependency on database/workflow code.
  A client may use feature-owned pure records, or remain an import-specific adapter.
  Do not duplicate DTOs or build a global shared hierarchy merely to remove
  `services` from an import path.
- Feature workflows coordinate clients and repositories. Pure calculations
  have no hidden I/O. Clients own provider details; they do not own application
  writes or transaction checkpoints.

## Decisions and implementation order

- No architectural blocker was found in the tracking-first proposal.
- Settle its per-run album-fact request deduplication behavior before implementation.
- Implement tracking first, then shared metadata/root relocation within group 3.
- Independently review Connections, artwork, imports, and auth as their workflows
  are touched. This broad review does not add those redesigns to group 3.
- Keep mechanical moves separately reviewable from behavior-sensitive extractions.
  Preserve routes, policies, matching rules, provider errors/retries, logging,
  progress recovery, and commit boundaries; update every caller and mock target.

The reviewer inspected code and callers only. No tests, migrations, provider
calls, or application edits were performed for this review.
