# MusicBrainz Metadata

Album metadata and artwork are retrieved from MusicBrainz and the Cover Art
Archive. The frontend should not call MusicBrainz directly.

This document describes current metadata lookup, the
[shared lookup and client design](#shared-lookup-and-client-design),
[persisted refresh](#persisted-metadata-refresh-design), and
[artwork workflows](#artwork-workflow-design).

## Main Modules

- `backend/app/clients/musicbrainz.py` handles requests to MusicBrainz and the
  Cover Art Archive, including pacing, retries and Spotify URL search.
- `backend/app/services/metadata/entrypoints.py` exposes canonical lookup, import
  matching lookup and guarded owner or operator refresh.
- `services/metadata/lookup.py` runs bounded lookups and selects candidates.
  `scoring.py` scores supplied release groups and editions, and `records.py`
  shapes album data, tracks and credit evidence.
- `services/metadata/refresh.py` applies a lookup result at a guarded library
  checkpoint.
- `backend/app/services/artwork/entrypoints.py`: public operations for backfill
  and catalog caching.
- `backend/app/services/artwork/cache.py`: downloads remote artwork
  and writes originals and WebP variants to local media storage.
- `backend/app/services/artwork/backfill.py` resolves missing remote covers.
  `backend/app/services/artwork/maintenance.py` runs catalog cache maintenance
  and supplies the guarded artwork checkpoint used by both operations.

## Benchmark

Use `one_time_scripts/_benchmark_musicbrainz_resolver.py` to compare the current
bounded resolver against a local copy of the previous one-shot selection logic.
See `docs/musicbrainz-resolver-benchmark.md` for the command and how to read
accuracy, auto-apply, confidence, and wrapper-call metrics.

## Duplicate Cleanup

Use `one_time_scripts/_dedupe_albums.py` to report duplicate album records and
apply conservative safe merges. See `docs/dedupe-albums.md` for dry-run,
`--apply`, and `--refresh-candidates` usage.

## MusicBrainz Terms Used By This App

MusicBrainz's model is more precise than the word "album." The app has to map
that model into a single album record.

| Term | MusicBrainz meaning | How this app uses it |
| --- | --- | --- |
| `MBID` | A stable MusicBrainz identifier for an entity. | Stored as `artist_mbid`, `release_group_mbid`, `release_mbid`, and `recording_mbid`. |
| `Artist` | A person, group, orchestra, fictional artist, or other credited creator/performer. | Used to filter release-group searches and identify the canonical album artist. |
| `Artist credit` | The credited display name for an entity, possibly including multiple artists and join phrases. | The app reads the first release-group artist credit and stores its display name as canonical `artist`. |
| `Release group` | The abstract concept of an album/single/EP across editions. | The app searches release groups first and stores the selected release-group MBID as the shared album identity from MusicBrainz. |
| `Primary type` | Release-group type such as `Album`, `Single`, `EP`, `Broadcast`, or `Other`. | Imports accept an explicit `Album` type or a missing type with at least three tracks. Completion and confidence still apply. |
| `Secondary type` | Extra release-group classification such as `Compilation`, `Soundtrack`, `Live`, `Remix`, etc. | Stored and used by the resolver to penalize unrequested variants such as live, compilation, and remix releases. |
| `Release` | A concrete issued product/version: country, date, barcode, label, media format, packaging, cover art, and tracklist can differ. | The app chooses one release inside the selected release group to get release MBID, label, cover art, media, recordings, and tracklist. |
| `Status` | How official a release is, e.g. `Official`, `Promotion`, `Bootleg`, `Pseudo-Release`. | The client browses official releases for a release group and the normal metadata path prefers official summaries. |
| `Medium` | A disc, digital medium, vinyl side grouping, or similar container inside a release. | The app walks each release medium to build one flattened album `tracklist`. |
| `Track` | A position/title on a medium. A track points to a recording. | The app stores track position and title in album metadata. |
| `Recording` | A distinct audio recording that may appear as tracks on multiple releases. | The app stores `recording_mbid` per track and reads recording-level artist relationships for credits. |
| `Work` | The underlying composition/song that recordings can perform. | The app follows recording-to-work relationships to pull work-level artist credits such as composers. |
| `Relationship` | A typed link between MusicBrainz entities, optionally with attributes. | The app reads artist relationships from recordings and works into per-track credit tuples. |
| `Cover Art Archive` | The image service linked to MusicBrainz releases and release groups. | The app first asks for release cover art, then falls back to release-group cover art. |

The most important distinction is release group vs release. A release group is
the concept, like "Purple Rain." A release is one concrete edition of that
concept, such as a US LP, a CD reissue, a digital edition, or a deluxe edition.
The app searches release groups to identify the concept, then chooses a release
because tracklists and labels live at release level.

## Low-Level API Wrapper

`backend/app/clients/musicbrainz.py` wraps `musicbrainzngs` and centralizes network behavior:

- Sets a MusicBrainz user agent.
- Applies a process-wide socket timeout of 20 seconds.
- Paces all wrapper attempts through one process-local gate at 1.1-second
  intervals.
- Attempts a wrapped request up to five times on network failure. The SDK can
  also retry before a wrapper attempt returns.
- Uses MusicBrainz JSON-like dictionaries returned by `musicbrainzngs`.

The wrapper methods used by album lookup are:

| Wrapper | MusicBrainz operation | Important request details |
| --- | --- | --- |
| `search_release_groups(artist, album, limit=25)` | Fielded release-group search. | Uses `releasegroup=album`, `artist=artist`, and a caller-provided limit. |
| `search_release_groups_by_title(artist, album, limit=25)` | Broad release-group query search. | Used as a fallback for cases where fielded search misses alternate or symbolic titles. |
| `get_release_group_by_id(release_group_mbid)` | Lookup one release group. | Includes `artist-credits`, `aliases`, `tags`, and `url-rels`. |
| `get_releases_for_group(release_group_mbid)` | Browse releases in a release group. | Includes `artist-credits`, `labels`, and `media`; asks for official releases; limit 100. |
| `get_release_by_id(release_id)` | Lookup one full release. | Includes recordings, labels, tags, artist credits, release relationships, release-group relationships, work relationships, URL relationships, and recording-level relationships. |
| `get_cover_art_url(release_mbid, release_group_mbid)` | Cover Art Archive lookup. | Tries release images first, then release-group images. |
| `search_release_by_spotify_url(spotify_url)` | Search releases by linked URL. | Uses a release search query shaped as `url:"<spotify_url>"`. |

## Public Metadata Entry Points

The lookup operations are in `backend/app/services/metadata/entrypoints.py`.

### `get_album_metadata(artist, album, spotify_url=None)`

This is the full enrichment path used by normal metadata refresh and album
creation paths. It tries to return an album record with canonical artist/title,
MusicBrainz IDs, release date, label, tracklist, tags, genres, and cover art.

Internally it calls `resolve_spotify_candidate(...)` when a Spotify URL is
available, otherwise `resolve_musicbrainz_candidate(...)`, then
`build_album_record(...)`.

### `get_album_metadata_for_import_matching(artist, album)`

This is the Last.fm and Spotify ZIP import matching path. It returns the same album-record shape
but skips cover art lookup. The importer mainly needs `primary_type`, confidence
diagnostics, and `tracklist` to decide whether a candidate may become an album
listen.

The import workflow can persist this result in `album_metadata_cache`. Its
matching and cache policy determine when later imports reuse the result.

## Shared Lookup and Client Design

**Status: implemented.** The metadata feature owns provider lookup and album
record construction. The caller decides whether to use the result, which data
to keep, and when to write it. There is one path for canonical enrichment and
one for import matching because their evidence and call budgets differ.

### Callers and requirements

| Caller | Lookup needs | Acceptance, fallback, and state owner |
| --- | --- | --- |
| Manual album creation | Canonical record with release-group identity, tracks, credits, and cover. Accepts a supplied Spotify URL hint. | The manual workflow has two lookup slots and waits up to eight seconds. It saves the supplied identity on timeout, unavailable slot, error, no match, or confidence below 70. The detached lookup can finish later without changing the saved album. |
| Live Spotify tracking | Canonical artist/title lookup with cover and shared release-group identity. The workflow currently supplies no Spotify URL. | Tracking can skip enrichment for a verified existing membership and reuses results for identical artist/title pairs within the run. Confidence below 70 leaves catalog identity untouched. The tracking checkpoint owns whether and how metadata is attached. An unexpected lookup error still follows tracking's failure path. |
| Persisted refresh | Canonical record, including credits and cover. The API and standard maintenance command accept an optional Spotify URL. The current editor sends only the album ID. The editor, standard maintenance, dedupe candidate refresh, and credit experiment share the lookup through the refresh workflow. | Confidence below 70 or an empty result stops before catalog writes. The refresh workflow owns identity checks, merge policy, rollback, and credit projection. Commands report failed items and can continue. See [persisted refresh](#persisted-metadata-refresh-design). |
| Last.fm imports | Artist/title lookup with concrete release tracks and credits, release-group type and confidence, without cover calls or a Spotify URL. | `AlbumLookup` checks current library tracklists, a shared persistent cache and a per-pass cache. Preview skips remote lookup. Background enrichment requires at least three distinct tracks and groups missing lookups by normalized artist/title. The importer owns album eligibility, confidence of at least 80 for new albums, track coverage, and review/partial decisions. |
| Spotify ZIP imports, including resumed and repaired candidates | The same no-cover resolver via `AlbumLookup`. Spotify catalog evidence and recorded plays remain separate from MusicBrainz evidence. | Cached passes can complete with existing data. The background pass owns completion thresholds, call eligibility, review, and checkpoints. When Spotify completion facts exist they govern play coverage. Without those facts the existing evidence gate is eight distinct tracks, or five with at least 20 minutes. A new catalog match still uses import confidence and release-type checks. |
| Artwork backfill, including post-import | Cover Art Archive lookup by known release MBID first, optionally by release-group MBID. Supports release-group-only albums. | Artwork uses the provider client directly and owns local file caching, partial success, and catalog updates. Release-group fallback after an ordinary miss and propagation of an exhausted network error keep their current distinctions. No artist/title matching is needed. |
| Duplicate analysis and offline benchmark | Duplicate analysis uses the resolver's current text normalization for its report grouping. The benchmark compares the old one-shot selection to the current resolver with mocked responses. | Keep duplicate grouping's normalization semantics. Keep historical ranking code in the benchmark. The benchmark continues comparing selected release and release-group IDs, confidence, safety decisions, and wrapper calls. |

The import cache remains owned by imports. Keep its `musicbrainz-import-v2`
key, `matched`/`not_found` behavior, and per-pass reuse. An ordinary no-match is
eligible for negative caching. An exception becomes a miss for that pass but
does not create a persistent negative entry. Tracklist and completion thresholds
remain import decisions. A new durable catalog record can use the returned
credits, so the no-cover mode still constructs the full tracklist and credits.
The shared lookup receives artist/title strings and an optional URL only. It
does not need a session, profile ID, persistent cache, or write capability.

### Package and public contracts

| Owner | Responsibility |
| --- | --- |
| `services/metadata/entrypoints.py` | Public canonical lookup and no-cover matching lookup, alongside the existing refresh operations. Expose the named confidence thresholds and reader used by callers. Keep the same arguments and dict result or `{}` contract. |
| `services/metadata/lookup.py` | Resolve a candidate through the provider. Derive cover and Spotify URL behavior from the two supported intents. Own candidate ordering, fallback orchestration, and the final lookup log. Keep the persisted refresh operation using the same canonical implementation inside the package. |
| `services/metadata/scoring.py` | Score supplied release groups and releases. Put the existing `normalize` helper here and import it directly in duplicate analysis. It stays independent of provider setup. Group-related provider query assembly and I/O stay outside scoring. |
| `services/metadata/records.py` | Shape release-group, release, medium, recording, and work data into the existing album record with match diagnostics. Share the artist-credit display-name helper with scoring. Preserve current null values, track order, evidence fields and credit ingestion version. |
| `clients/musicbrainz.py` | Own MusicBrainz and Cover Art Archive transport, wrapper pacing/retries, provider exception classification, and cover-image selection/URL normalization. The client returns provider data and never decides what the catalog should adopt. |

Functions exposed by the public metadata module may delegate to the implementation
that refresh also calls. Avoid an import cycle between lookup and refresh and
avoid root compatibility shims once actual callers and test targets migrate.
Keep one record format and the existing `_musicbrainz_match` diagnostic shape
and `musicbrainz-resolver-v2` version. `metadata_match_confidence` still treats
an empty result as zero and a nonempty legacy record without diagnostics as 100.
Freshly shaped provider results always include diagnostics. Keep the distinction
between canonical and import confidence thresholds at the acceptance sites.

### Resolver and provider limits

- Canonical lookup tries the MusicBrainz release relationship for a supplied
  Spotify URL before using title search. A successful relationship result
  retains confidence 100. An empty result, missing full release, or exhausted
  URL-search network error falls back to artist/title. A later group or release
  request error retains its existing behavior. Import lookup starts with
  artist/title and performs zero cover requests. Build the provider's raw
  `url:"..."` query at the client boundary. The explicit URL match is
  caller-directed; do not apply a new text-confidence gate to it.
- Preserve the fielded search, at most one broader search when no candidate
  meets all current strong-match criteria, and deduplication by release-group MBID. Each search can
  return up to 25 groups. Evaluate at most six groups, with at most four
  full-release requests per group and a budget of 18 returned full releases.
  Missing responses do not currently debit that budget, so up to 24 attempts
  are possible. Preserve that existing selection behavior in this slice. Keep
  the official-release preference, bounded browsing, usable-tracklist
  preference, score weights, diagnostics, and tie-breaking order.
- Canonical scoring uses cover availability for each loaded candidate. Fetching
  only the winning release's cover would change ranking. Keep the existing
  release-to-release-group fallback, including the current nonfatal behavior
  when cover transport fails during enrichment. A cover request can perform
  up to two Archive operations. Album lookup and image-byte download remain
  separate responsibilities.
- Use the same retry and pacing helper for Spotify URL search as the other
  wrapper operations. Pace wrapper attempts at 1.1 seconds in one
  process-local gate using a monotonic clock. Make five total wrapper attempts
  with a three-second retry delay for provider `NetworkError`. On terminal URL
  search failure retain one `musicbrainz_lookup_fallback` event and return an
  empty result, without also emitting the generic failure warning. Other
  exhausted requests emit `musicbrainz_request_failed`
  once and propagate. Cover `ResponseError` remains a miss. Expose the provider
  network exception type through the client so refresh and lookup can classify
  it without importing the third-party transport. Preserve event fields and
  omit raw URLs, queries, and provider errors per [logging guidance](logging.md).
  Preserve the `metadata_lookup_completed` info level for canonical lookups and
  debug level for import lookups.
- The installed `musicbrainzngs` transport uses the process-wide 20-second
  socket default established by this wrapper and can retry internally before a
  wrapper attempt returns. The five-attempt setting is a wrapper budget,
  not a bound on individual HTTP attempts or total lookup wall time. Keep the
  current transport here. A transport change with a provider-scoped timeout
  and a single retry owner requires validating equivalent XML parsing, query
  escaping, response codes, and Cover Art Archive behavior. Do not simply
  remove the socket default and leave provider requests without a timeout.

### Replacement and validation

1. Capture the current mocked benchmark results. The baseline selects all seven
   expected groups and makes all seven expected canonical auto-apply decisions
   for 63 current wrapper calls. The focused caller, resolver, and diagnostics
   suite ran 173 tests with one opt-in live test skipped. Keep the legacy
   comparison callable by moving
   its release-ranking helper into the benchmark script. The runtime has no
   caller for that ranking, `search_artists`, or `get_work_by_id`. Remove those
   unused production paths, the unused `ReleaseCandidate.summary` field,
   and the unused intent parameter on the explicit Spotify branch. Consolidate
   the two lookup result/logging paths and duplicate artist-credit extraction.
2. Move the provider client and split resolution from scoring and record shaping.
   Preserve the existing full-release relationship includes, CAA preference,
   and raw provider dictionary shapes. Offer one cover operation accepting
   either or both IDs so artwork can remove its dispatch helper. Update the
   in-repository callers listed above, including benchmark, maintenance tools,
   import mock paths, and tests. Remove the three root modules once callers use
   the new locations. Update the module inventory and repository guidance in
   the same change. Preserve the import type gate, including its existing
   acceptance of absent primary type with at least three tracks. No data
   migration is needed for a behavior-preserving move.
3. Add targeted mocked boundary checks for the shared retry gate and terminal
   failure policies and for a positive import match receiving usable tracks with
   no cover calls. Keep regression cases for Spotify URL hit/miss/fallback,
   exact and alias/symbol titles, singles and variants, missing tracklists,
   limited group/release evaluation, cover errors, and recording/work credits.
   A missing recording should leave an empty credit value. Remove the old
   empty-record logging branch, which references an unimported `logging` name.
4. Run the fixture benchmark and compare every selected release and group ID,
   confidence, decision and wrapper count. Run the full mocked backend suite
   with live provider tests disabled. Cover manual timeout and confidence
   fallback, tracking reuse, refresh checkpoints, import cache/transient
   behavior, and release/group artwork fallback. Report production LOC against
   the starting commit and distinguish removed runtime code from relocated
   benchmark code. Do not combine ranking, persistence, negative-cache policy,
   and transport changes to reach a line target. The benchmark script is an
   operational script and counts as production code in LOC reporting; report
   the removed runtime helper and relocated benchmark code separately.

The full backend suite ran 463 tests with one opt-in live test skipped. A
temporary guard at the MusicBrainz SDK request boundary recorded no unmocked
MusicBrainz or Cover Art Archive requests. All seven benchmark fixtures kept
the same release-group and release IDs, confidence, auto-apply decisions, and
call counts. The current resolver made 63 wrapper calls and the historical
resolver made 29.

## Persisted Metadata Refresh Design

**Status: implemented.** Refresh an album already in a profile's library by
applying a confident provider result to the latest shared catalog row. Adopt
canonical metadata and rebuild credit facts together. Preserve the profile's
listens and feedback, including when refresh resolves to a duplicate.

| Capability | Current caller | Workflow |
| --- | --- | --- |
| Refresh from the album editor | `AlbumMetadataActions` → `POST /api/users/{user_slug}/albums/{album_id}/refresh-metadata` | Checks profile ownership and returns a `CompletedAlbum`. |
| Refresh a selection or a library | `make refresh-metadata` → `_refresh_metadata.py` | Selects by key, artist/title, or whole library. Reports each result and can continue after errors. |
| Refresh selected duplicate or credit samples | `_dedupe_albums.py --refresh-candidates` and `_credit_refresh_experiment.py --apply` | Use the same guarded operation by album ID. Each script owns selection, dry runs, analysis, and reporting. |
| Look up metadata for a new album | Manual album creation and Spotify tracking preparation | These callers own fallbacks and decide when to attach metadata. |
| Find a candidate tracklist or missing cover | Last.fm matching/cache and artwork backfill | Matching uses a no-cover lookup, and artwork uses existing MBIDs to find covers. Each retains its own persistence and retry behavior. |

The four refresh callers share a guarded write operation. They close the
selection session before the provider request, then merge into the current
catalog row. The previous dedupe and credit paths could overwrite edits
with a pre-request record. Benchmark and audit commands that only analyze
lookup or credit data keep their inputs and outputs.

### Boundaries

- `services/metadata/entrypoints.py` exposes owner refresh and trusted operator
  refresh. The owner receives the existing `AuthorizedProfile` and app session
  factory. Commands pin a selected profile and use a job session factory for
  refresh. The operations support album ID, key and artist/title selection,
  returning the committed record and any warnings. Commands own bulk iteration
  and report formatting.
- `services/metadata/refresh.py` owns the read, lookup and write sequence. It
  keeps the confidence gate, merge rules and error classification in one place.
  It uses the shared MusicBrainz lookup and replaces the separate root refresh
  module and route logging adapter.
- `AlbumLibrary` owns membership, replacement or same-profile merge, and its
  committed record. `AlbumCatalog` still checks keys and resolves shared
  identities. `CreditRepository` still stages derived credit facts in that
  transaction. The by-ID `replace_metadata` checkpoint requires source
  membership and checks canonical target membership before staging enrichment.

### Read, lookup and checkpoint

1. Start a read snapshot and resolve the profile and source album. The HTTP
   path checks current owner authority. The command path pins the selected
   profile ID and UUID for the operation, without treating it as web owner
   authorization. Keep the existing selector precedence of explicit key, exact
   artist/title key, then case-insensitive supplied fields with an ambiguity
   error. Copy the existing `AlbumTarget` identity and lookup artist/title into
   scalar values, then close the read session. A missing or foreign album makes
   no provider call. For whole-library work, pin the profile once and snapshot
   the member targets in album-key order. Check each planned identity before
   lookup so a renamed or merged key cannot select an unrelated replacement.
   Use one engine for the command and short sessions per album, and hold no
   selection session across provider work.
   Apply the same profile ID/UUID and `AlbumTarget` pinning to preselected
   dedupe and credit-experiment candidates, including across engine lifetimes.
   Recheck before each lookup; skip foreign or changed targets without calling
   the provider. Close the dedupe report's outer session before provider work.
2. Resolve full metadata, with the current optional Spotify URL hint, outside
   any database session. Use `CANONICAL_AUTO_APPLY_CONFIDENCE` and preserve the
   distinction between no match, low confidence and network failure. Cover art
   failure remains nonfatal when metadata resolves. No result or a rejected
   result gets no write session. Reuse the current provider retry and request
   budgets and keep the batch sequential. Manual fallback, tracking, import
   confidence and cache policy continue to belong to those callers.
3. Open a fresh write session, acquire the SQLite write lock and reload the
   profile and member album. Use the existing owner guard for the API. Check
   the same profile lifetime for commands and the same `AlbumTarget` fields for
   all callers. Reject changed identities or lost membership before preparing
   the update. Merge against `catalog_record(current)`, giving an explicit
   non-null provider value precedence under the existing rules. Preserve fields
   the provider omits or returns as null, and keep the current local artwork
   path and manual input identity. A newly supplied image URL updates the
   remote URL when the provider does not supply it separately. Keep warnings in
   the operation or report result. They are diagnostics and do not belong in
   the stored album JSON.
4. Call one `AlbumLibrary.replace_metadata` checkpoint. Keep its current key
   preservation for unchanged artist/title and identity conflict checks. If
   the canonical result resolves to a different album, require both memberships
   before changing the target or its facts. Keep the established library merge
   behavior for deduplicating listens, combining tags, choosing feedback and
   relinking the selected profile's imported events. Existing catalog
   enrichment rules govern copying source metadata to a canonical target. This
   can apply nonempty source fields, including local artwork and manual input
   identity, to that target even when the provider omits them; preserve that
   existing merge policy in this slice rather than claiming destination fields
   are protected by the ordinary replacement omission rule.
   Other profiles retain their memberships and history. Save the shared metadata
   and its credit facts atomically. Close or roll back a failed write session
   before reporting or moving on to another album. Log success only after commit.

Preserve the owner's existing 404 for a missing source at selection or an
unavailable merge target, 502 for no usable result, and 409 for changed target
or owner authority and album key conflicts. Use the existing route handling for
other persistence or provider failures. Preserve the command report's status
categories for low confidence, no match, duplicate key, network failure and
general failure. A batch failure describes the originally selected album using
its captured display values. Keep the success and failure event names, report
sanitized database diagnostics, and omit raw provider inputs and payloads
under the [logging guide](logging.md#sensitive-data).

### Validation and follow-on

Tests exercise the editor route and maintenance adapters with mocked MusicBrainz
responses and disposable SQLite. They cover preserved null and omitted fields,
concurrent edits, stale targets, owner and profile replacement, scoped album
merges, and Spotify edition keys. They verify that provider calls run without a
checked-out SQLite connection and that failed credit projection rolls back both
album metadata and credit changes before the batch continues.

The full backend suite ran 462 tests with one opt-in live test skipped. The
resolver fixture benchmark returned seven correct selections and seven
correct automatic-apply decisions across seven cases.

The [shared lookup design](#shared-lookup-and-client-design) defines the caller
contracts and provider boundary for manual creation, tracking, imports, refresh,
and artwork.

## Full Lookup Flow: `get_album_metadata`

`get_album_metadata` has two possible lookup paths.

### Path A: Spotify URL

When a Spotify album URL is available:

1. `search_release_by_spotify_url(spotify_url)` searches MusicBrainz releases
   for a URL relationship matching that Spotify URL.
2. If a release is found, the code reads the release's embedded
   `release-group`.
3. `get_release_group_by_id(release_group["id"])` reloads the release group
   with artist credits, aliases, tags, and URL relationships.
4. `get_release_by_id(release["id"])` loads the full release, including media,
   tracks, recordings, labels, tags, and relationship data.
5. The resolver gets release cover art or falls back to release-group cover art.
6. `build_album_record(...)` converts the selected MusicBrainz entities into
   the app's album metadata shape.

If this path finds a release, artist/album search is skipped.

### Path B: Artist/Album Search

When there is no Spotify URL match:

1. `search_release_groups(artist, album, limit=25)` runs the fielded
   MusicBrainz search.
2. The resolver scores release groups by album-title match, artist match,
   MusicBrainz search score, primary type, secondary type, and date presence.
3. If the fielded results do not contain a strong album candidate, the resolver
   runs `search_release_groups_by_title(...)` with a broad query shaped like
   `artist:"Artist Name" AND Album Title`.
4. Fielded and fallback candidates are merged by release-group MBID, then ranked
   together.
5. The resolver evaluates the top bounded set of release groups and release
   summaries, preferring official releases and usable tracklists.
6. Each full release is scored for title fit, official status, track count,
   label/date presence, cover art, country, media format, and relationship
   richness.
7. The selected release group/release is returned with match diagnostics and a
   confidence score, then `build_album_record(...)` converts it into the app's
   album metadata shape.

## Release Group Scoring Today

`services/metadata/scoring.py` scores release groups before loading full release
details. The title score uses the best match among release-group title,
disambiguation, and aliases. This handles cases such as David Bowie's
`Blackstar`, where MusicBrainz stores the title as `★` and exposes `Blackstar`
as disambiguation.

The release-group score combines:

- album title-like score: normalized/fuzzy match against title,
  disambiguation, and aliases
- artist score: fuzzy token-set ratio of candidate artist credit vs input artist
- MusicBrainz search score
- primary-type adjustment, with albums preferred and singles penalized
- secondary-type penalties for unrequested live, compilation, remix, DJ-mix, and
  mixtape variants
- a small bonus when first-release date is present

The resolver keeps low-confidence best guesses in diagnostics, but automatic
write paths use confidence thresholds:

- canonical refresh auto-apply threshold: `CANONICAL_AUTO_APPLY_CONFIDENCE`
- Last.fm import matching threshold: `IMPORT_MATCH_CONFIDENCE`

Current implications:

- Symbolic titles, aliases, and disambiguation text can satisfy title matching
  without hardcoded album exceptions.
- A strong title-like match does not override weak artist matching by itself.
- Import and refresh flows can skip low-confidence metadata instead of
  overwriting local state with a plausible but unsafe match.
- The resolver may perform more bounded MusicBrainz wrapper calls than the old
  one-shot flow in order to avoid bad metadata writes.

## Release selection

The resolver evaluates up to six ranked release groups. It ranks official
release summaries first, falls back to the available summaries when necessary,
and examines up to four full releases per group within an overall budget of 18.
A full release is scored for title match, status, track count, labels, date,
artwork, country, format, and relationships. Confidence combines the group
score (72%) and the full-release score (28%). The offline benchmark uses
`_choose_best_enriched_release` to score its comparison implementation.

## Album Record Construction

`build_album_record(release_group, release, image_url)` maps MusicBrainz data
to the app's album record.

The record fields are:

| App field | Source |
| --- | --- |
| `artist` | First release-group artist credit display name. |
| `artist_mbid` | First release-group artist credit artist ID. |
| `name` | Release-group title. |
| `primary_type` | Release-group primary type. |
| `secondary_types` | Release-group secondary type list. |
| `release_group_mbid` | Release-group ID. |
| `release_mbid` | Selected release ID. |
| `label` | First label name from selected release label info. |
| `release_year`, `release_month`, `release_day` | Split from release-group first release date. |
| `tracklist` | Flattened tracks from all selected release media. |
| `genres` | Release-group genre list. |
| `tags` | Release-group tag list. |
| `image_url` | Cover Art Archive URL, or `None` in import-matching path. |
| `source` | Always `musicbrainz`. |

Tracklist rows are built by `_extract_tracks_and_credits(release)`:

- Iterate each medium in `release["medium-list"]`.
- Iterate each medium's `track-list`.
- Store `position`.
- Store track title from `track["title"]`, falling back to
  `track["recording"]["title"]`.
- Store `recording_mbid` from the linked recording.
- Store credits extracted from recording-level and work-level relationships.

Credits are currently tuples shaped as `(artist_name, credit_type, attributes)`.
Recording-level artist relationships are used directly. Work-level artist
relationships are prefixed with `work `, for example `work composer`.

## Cover Art Lookup

Cover art lookup lives in `backend/app/clients/musicbrainz.py` and uses the Cover Art
Archive through `musicbrainzngs`:

1. `get_cover_art_url(release_mbid, release_group_mbid)` first asks for images
   attached to the selected release.
2. If no release image exists and a release-group MBID is available, it asks for
   release-group images.
3. `_front_cover_url_from_images(...)` prefers approved front images, then any
   front image, then any image.
4. It chooses the largest useful thumbnail in this order: `1200`, `500`,
   `large`, then the original image URL.
5. URLs are normalized from `http://` to `https://`.
6. Cover art `ResponseError` returns `None`; `NetworkError` is caught in the
   resolver so metadata refresh can continue without artwork.

## Artwork Workflow Design

**Status: implemented.** Artwork is shared catalog data. Its purpose is to show
the best available cover for an album, recover missing covers from an already
identified MusicBrainz release, and make locally cached covers fast to display.
These operations only update artwork fields. Existing metadata matching and
refresh workflows continue to supply cover URLs where applicable.

| Capability | Current caller and supported behavior |
| --- | --- |
| Display a cover | Album state, public activity, and Connections prefer a catalog local path when one is recorded. A stored remote URL is also available where the API exposes it. FastAPI serves `/media/artwork`, and the UI derives responsive URLs for recognized hashed covers. Display performs no provider lookup or cache write. |
| Discover a missing remote cover | `make backfill-artwork` previews by default. It looks up the stored release MBID, then its release group when appropriate. Apply can save the URL alone or also cache it. An existing remote URL is preserved. |
| Cache or optimize a cover | `make cache-artwork` uses existing local files or a stored remote URL. Run `python -m one_time_scripts._cache_artwork --existing-only` to optimize recorded local files without downloading. Repeat runs reuse complete files. |
| Fill gaps after an import | Completed Spotify and Last.fm imports attempt a bounded backfill of linked albums. Artwork failure leaves the import and its listens completed. |

### Selection and ownership

`artwork/entrypoints.py` exposes two operations and builds their catalog and
cache dependencies from the caller's session and media directory.
`backfill_missing_artwork` coordinates cover discovery for the CLI and the import
worker. `cache_catalog_artwork` iterates the catalog for the cache CLI.
`artwork/backfill.py` and `artwork/maintenance.py` implement those workflows and
share the single-album cache in `artwork/cache.py` and the guarded catalog update.
The CLI owns its job session and output. The worker owns import progress and
warnings. FastAPI serves the files.

Use the existing `AlbumCatalog` scalar projection (ID/key, release and
release-group MBIDs, both URL fields, local path). Global backfill selects
albums with an MBID and missing remote URLs. Explicit IDs select those albums
even if they yield a skipped result. An explicitly empty list selects nothing.
Keep the existing album-key order and apply the limit to selected albums.
For large imports, select at most 100 distinct linked albums in album-key order
at the database boundary. Keep import-session scoping in the import repository
using both import session ID and user ID, and avoid binding every linked ID
into a second query. Apply SQL DISTINCT and album-key LIMIT before materializing
the selection; independently retain the total distinct count for import logs.

### One album, one checkpoint

1. Load scalar candidates and end the read transaction. Both CLI and worker
   call the artwork operation at a clean session boundary. The worker commits
   its artwork-start log first. Provider lookup, downloading and all file work
   occur while the session has no active transaction.
2. Skip discovery when a URL is already present or both MBIDs are missing.
   Otherwise use the existing MusicBrainz cover helpers for release and
   release-group lookup, including their existing retry and error behavior.
   Preserve their response-error-as-miss and exhausted-network-error behavior;
   a raised network error does not trigger release-group fallback.
   Preview may perform that lookup and reports what it found. Apply with
   `--no-cache-local` skips the file cache.
3. Cache mode prefers a usable local file (including the existing legacy
   naming convention) and falls back to the stored HTTP(S) URL when needed.
   Use `remote_image_url` before the legacy `image_url`. Optimize-only passes
   an explicit no-download choice through to the single-album cache, including
   when a selected file disappears. Only reuse contained regular files inside
   the configured artwork directory, including originals and variants. Enforce
   the existing 20 MiB and 25-million pixel limits on input, using a bounded
   read for local files as well as downloads before decoding.
4. Preserve the content-hashed original and the 240px/640px WebP naming
   contract. A recorded hashed cover with its two regular variant files is a
   cheap hit. Publish newly generated files with same-directory temporary files
   and atomic replacement. The catalog can reference a new hashed path only
   after all three files exist. A failed legacy upgrade may keep its existing
   regular file and report the optimization failure, not a complete cache hit.
   A disappeared or rejected file cannot be reported as successfully preserved.
   Treat directory creation and variant publication errors as ordinary cache
   failures so a discovered remote URL can still be committed.
5. When the prepared artwork fields differ, use a single conditional UPDATE
   through `AlbumCatalog` in a fresh transaction. Match the candidate's ID, key,
   MBIDs, both URL fields and local path, including NULLs. Set just the new
   artwork fields. A zero row count means the album changed or disappeared.
   Skip it and preserve the concurrent result. Commit a successful update once
   for that album. This avoids a separate locked read. A same-path hit needs
   no database update.
6. Backfill sets both URL fields when it finds a cover. An ordinary cache
   failure still checkpoints that remote URL and returns `updated_cache_failed`.
   Report success only after commit. A database error rolls back the current
   album and propagates to the batch caller. Earlier commits survive, and files
   published before a failed checkpoint can remain on disk. Report the usual
   per-album lookup, cache and skip outcomes for commands and imports.
7. The import worker rolls back a failed session before writing its warning.
   If warning persistence also fails, roll back again so final summary/logging
   can safely read the already-completed import. Use the existing structured
   events and diagnostics. [Logging conventions](logging.md)

### Implementation and acceptance

- Replace the two committing catalog setters and both batch callers together.
  Use a second SQLite session to edit a URL or release identity during injected
  provider work. Assert that the first session has no active transaction during
  that work, and that the concurrent edit survives. In WAL mode a second writer
  can succeed even while a reader is active, so the edit alone cannot verify
  the read boundary. Check that an unrelated edit survives a successful apply.
- Exercise preview, remote-only apply, provider miss/failure and local-cache
  failure with mocked provider and file operations. Verify output counters,
  both URL fields, and unchanged local path on failure.
- Cover a cheap repeated hit, legacy upgrade/failure, an optimize-only file
  disappearing, byte and pixel bounds, rejected paths, and partial variant
  publication. Retain responsive URLs and static cache headers.
- Verify an empty and an oversized import scope, rollback after a failed
  checkpoint, and the completed import status after both successful and failed
  warning persistence. Run focused cache, catalog, import and logging tests,
  then the full backend suite. Compare first and repeat runs on disposable
  covers using provider call counts and catalog update counts.

Automatic replacement of a usable local cover after a metadata refresh and
garbage collection of unused files remain separate product decisions.

On a disposable batch of 24 covers (eight remote, eight legacy and eight
already optimized), the first run made eight mocked downloads and sixteen
catalog updates. The repeat run made zero downloads and zero catalog updates.
The fixture completed in about 450 ms and 5 ms respectively on one local run.
Those measurements exclude external provider latency.

Both command entry points ran against a disposable database. The full backend
suite ran 458 tests with one skip, the opt-in live MusicBrainz test.

## Last.fm Import Metadata Cache

Last.fm import does not call MusicBrainz for every raw scrobble. The import
service first persists raw events, groups candidate album sessions, checks
existing user albums, then checks `album_metadata_cache`.

For MusicBrainz-backed import matching:

1. The cache key is based on normalized `artist` and `album`, with a versioned
   prefix so matcher changes can bypass stale negative cache rows.
2. `status = "matched"` stores the metadata JSON returned by
   `get_album_metadata_for_import_matching(...)`.
3. `status = "not_found"` stores a negative lookup.
4. Negative cache hits return `None`; they are not retried in the same import
   path.
5. Candidates with fewer than `LASTFM_REMOTE_METADATA_MIN_UNIQUE_TRACKS`
   unique tracks skip remote lookup.
6. Candidates with a tracklist are judged by unique scrobbled track coverage
   against the MusicBrainz tracklist.

This is why a bad release-group choice can persist as confusing review state.
When matcher semantics change, the cache key version should change if old
matched or negative cache rows are no longer trustworthy.

## Current Failure Modes To Understand Before Fixing

- **External search misses:** MusicBrainz fielded search can miss albums whose
  canonical title is symbolic or alternate text, so the resolver has a bounded
  broad-query fallback.
- **Ambiguous variants:** live, compilation, remix, and single release groups can
  still appear in candidate sets; resolver scoring and confidence thresholds are
  the guardrail.
- **Low-confidence best guesses:** lookup can return a diagnostic best guess
  while refresh/import auto-write paths reject it below their confidence
  thresholds.
- **Canonical metadata can differ from source text:** `build_album_record`
  stores the MusicBrainz release-group title and first artist credit, not the
  imported/entered strings. For example, a symbolic MusicBrainz title can remain
  the canonical stored album name.
- **Cache semantics can outlive code fixes:** after matcher changes, bump the
  versioned cache key or clear affected `album_metadata_cache` rows for
  retesting.

## Source Notes

Official MusicBrainz docs that define the terms used above:

- MusicBrainz terminology: https://musicbrainz.org/doc/Terminology
- Release groups: https://musicbrainz.org/doc/Release_Group
- Releases, media, and tracklists: https://musicbrainz.org/doc/Release
- Artist credits: https://musicbrainz.org/doc/Artist_Credits
- MusicBrainz API: https://musicbrainz.org/doc/MusicBrainz_API
- MusicBrainz API search fields: https://musicbrainz.org/doc/MusicBrainz_API/Search

## Stored Fields

The album record may include canonical artist/title, artist MBID,
release-group MBID, release MBID, label, release date parts, tracklist,
genres, tags, remote artwork URL, local artwork path, and source.

`albums.metadata_json` stores additional metadata while first-class columns
hold fields needed for lookup, display, and filtering.

## Failure Behavior

- A failed MusicBrainz match should return an empty metadata record or a clear
  service-level error, depending on the caller.
- Cover art lookup failure should not prevent metadata refresh.
- Refresh logic must preserve listen history, user tags, ratings, notes, and
  useful existing artwork fields when refreshed values are missing.
- Unit tests should mock MusicBrainz and Cover Art Archive calls.

## Operational Notes

Use `make refresh-metadata USER_SLUG=<profile>` for targeted refreshes configured in
`one_time_scripts/_refresh_metadata.py`. Keep broad refreshes deliberate because
MusicBrainz is rate-limited and external metadata can change canonical album
identity.
