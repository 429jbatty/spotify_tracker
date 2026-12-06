# MusicBrainz Metadata

Album metadata and artwork are retrieved from MusicBrainz and the Cover Art
Archive. The frontend should not call MusicBrainz directly.

This document describes current metadata lookup, the
[shared lookup and client design](#shared-lookup-and-client-design),
[persisted refresh](#persisted-metadata-refresh-design), and
[artwork workflows](#artwork-workflow-design).

## Listening matching (Phase 4)

For a guided review, open the [code-generated In Rainbows walkthrough](review/listening-phase4.html).
It executes selected real Spotify ZIP and live-poll reports against disposable
SQLite. Real MusicBrainz HTTP statuses and bodies are replayed through the actual
client parser; the default rebuild blocks networking. The linear page shows a raw
Nude event, its actual MusicBrainz requests and response excerpts, and the
saved match. Compact code/JSON sections also cover the full session, the real
matching cases, outage/retry, and refresh/late play. There are no case or step
controls. Complete captures remain downloadable. The existing attempt in the
advanced example is explicit setup; Phase 4 does not publish album listens.

Regenerate with the project virtual environment active:
`python -m scripts.listening_walkthrough`. Check its source fingerprint with
`python -m scripts.listening_walkthrough --check`. Private input captures remain
in ignored `data/review/phase4`; the HTML contains selected actual listening
history with network/device fields omitted. Missing public MusicBrainz responses
can be captured explicitly with `--capture-musicbrainz`. Last.fm capture is not
fabricated when the configured key is rejected by the provider. The generator
and template are committed; the generated HTML and private captures stay local
because they contain selected personal listening history.

```text
Last.fm import / Spotify ZIP / Spotify poll
  -> committed song_events + acquisition checkpoint
  -> listening/resolution.py: prepare_resolution_batch (off-lock)
       -> resolution_inputs.py: detached event, mapping, catalog and attempt facts
       -> metadata/recording_lookup.py: optional LB batch, then exact MB fallback
       -> metadata/listening_lookup.py: group -> standard MusicBrainz reference
       -> metadata/reference.py: standard tracklist and per-play position evidence
  -> listening_write: apply_resolution_batch (reload and recheck facts)
       -> catalog / recording mapping / event repositories
       -> affected (profile, album) set for Phase 5 window rebuilding
```

The scheduler runs a bounded due-event pass even with no Spotify connections.
Import and owner-sync entry points prioritize their newly acquired event IDs.
Matching failures leave the acquisition checkpoint and completed receipt intact.

Selection verifies strong group/release claims and MusicBrainz links to Spotify
album URLs before text fallback. Recording IDs alone never select an album.
Text requires one plausible group plus song corroboration; compilation album
credits may differ from the song artist. Ambiguity remains unresolved.

One usable standard tracklist serves each release group. Plays in an applicable
unpublished attempt use its pinned snapshot, including late arrivals after a
refresh. Full title and alias matches take priority. A recognizable marketing
suffix such as `(Deluxe)` can be removed for a fallback group search while
retaining the submitted text. Same-group source releases can help place a track
on the standard list. Different recording IDs require verified same-group releases,
matching full titles and compatible credits, known lengths within three seconds,
and a unique plausible counterpart in each list. Explicit alternate performance
or edit qualifiers and medleys remain pending. When a source track combines
songs listed separately on the standard, the resolver preserves the play for
later resolution. A single component likewise supplies no credit for a combined position. Source and reference recording IDs
remain separate evidence and do not create a shared recording mapping. A
corroborated source track without a plausible standard
position resolves as a bonus with no coverage or scheduled retry. Unverified or
ambiguous track evidence remains pending. Completion uses MusicBrainz audio
positions and catalog lengths for matching.

The standard comes from a complete official release after browsing every official summary.
Sort by date first, using the latest possible day for partial dates only for comparison;
more precise dates win equal endpoints. Equal dates use the published ListenBrainz
format order, then country and MBID. The saved date retains its original precision.
Clearly expanded releases and bundles that repeat the album across formats are excluded. If only those releases have usable lists, an event
waits for a usable standard.

Each pass selects at most 100 events and attempts at most 24 distinct MusicBrainz
requests (including failures), plus at most one optional ListenBrainz batch of
50 public music-text inputs. Calls and failures are memoized within the pass.
Reference scans inspect at most six new candidates per event per pass. Pending
events retain compact sortable summary keys, browse offsets and IDs of unusable
candidates so a retry can advance. An incomplete or stalled browse never yields a winner. A completed
unsuccessful scan resets that hint and allows future metadata corrections.
Transport failures remain eligible for retry.

`ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN` optionally enables the authenticated public
recording lookup. Its absence requires no network request and leaves the full
MusicBrainz fallback available. Responses must match request indices and echoed
fields. Empty LB rows are inconclusive. The pinned upstream internal matcher
requires PostgreSQL, Typesense and Flask, so it is not imported as an application
package. See the [adoption record](listening-data-model-design.md) for provenance.

Listening matching can use a front-cover URL advertised by the selected
MusicBrainz release. It resolves plays without querying the Cover Art Archive.
Manual album creation uses the separate full lookup described below.

## Main Modules

- `backend/app/clients/musicbrainz.py` handles requests to MusicBrainz and the
  Cover Art Archive, including pacing, retries and Spotify URL search.
- `backend/app/services/metadata/entrypoints.py` exposes manual album lookup
  and guarded owner or operator refresh.
- `services/metadata/lookup.py` runs bounded manual enrichment lookups.
  `scoring.py` scores supplied release groups and editions, and `records.py`
  shapes album data, tracks and credit evidence.
- `services/metadata/refresh.py` refreshes an identified target-schema album at a guarded library checkpoint.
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
| `Primary type` | Release-group type such as `Album`, `Single`, `EP`, `Broadcast`, or `Other`. | Listening matching can assign standard track positions to confirmed albums. Unknown types remain pending and confirmed non-albums receive no album credit. |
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

## Shared Lookup and Client Design

`metadata/entrypoints.py` exposes `get_album_metadata(artist, album, spotify_url=None)`
for manual album creation. It returns a canonical album record with MusicBrainz
IDs, descriptive metadata, tracklist, credits, cover URL and `_musicbrainz_match`
diagnostics, or `{}` on a miss. The manual workflow has two lookup slots and
waits up to eight seconds. It saves the submitted identity if the lookup is
unavailable, times out, fails, or returns confidence below
`CANONICAL_AUTO_APPLY_CONFIDENCE` (70).

`scoring.py` ranks supplied MusicBrainz results. Duplicate analysis reuses its
text normalization, and the offline benchmark exercises the bounded resolver
with mocked provider responses. `clients/musicbrainz.py` owns provider queries,
pacing, retries and Cover Art Archive URL selection.

## Persisted Metadata Refresh Design

The target listening model uses `metadata/refresh.py` for explicit owner and
operator refresh. There is no scheduled metadata-change checker.

1. Read the current profile authority, membership and stable album ID, then
   detach the public album/reference snapshot and close the read transaction.
2. Fetch the **same release group** and its standard MusicBrainz release.
   An optional Spotify album URL must verify that group. The standard selection
   is independent of the linked release.
3. Under `listening_write`, recheck owner identity, membership, album/reference
   and any lookup dependencies. Reject stale work rather than merging albums.
4. Apply usable descriptive fields and the new standard reference. Keep existing
   values when the provider omits them. Preserve user feedback, history and
   every attempt's pinned tracklist. A failed lookup leaves the album unchanged.

`metadata/entrypoints.py` exposes `refresh_owned_album`, `refresh_operator_album`
and stable operator selectors. Ambiguous name selectors require an album ID.
The remaining library/API cutover is Phase 5; legacy `0004` refresh fixtures do
not exercise this target-schema implementation.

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

A successful URL relationship match has confidence 100. An empty URL search,
missing full release, or exhausted URL-search network retries fall back to
artist/title search.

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

The manual resolver returns low-confidence best guesses with diagnostics.
Manual enrichment applies the result only when it meets the confidence threshold.

## Release selection

The resolver evaluates up to six ranked release groups. It ranks official
release summaries first, falls back to the available summaries when necessary,
and examines up to four full releases per group within an overall budget of 18
returned releases. Cover availability contributes to the score for each
loaded release. A full release is scored for title match, status, track count, labels, date,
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
| `image_url` | Cover Art Archive URL when available. |
| `source` | Always `musicbrainz`. |

Tracklist rows are built by `_extract_tracks_and_credits(release)`:

- Iterate each medium in `release["medium-list"]`.
- Iterate each medium's `track-list`.
- Store `position`.
- Store track title from `track["title"]`, falling back to
  `track["recording"]["title"]`.
- Store `recording_mbid` from the linked recording.
- Store credits extracted from recording-level and work-level relationships.

Credit entries include the artist name, MusicBrainz artist ID when available,
role, relationship attributes and provenance. Work-level artist roles have a
`work ` prefix, for example `work composer`.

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
6. Cover art `ResponseError` is treated as a miss. If cover request retries
   are exhausted, manual lookup can still return the album without artwork.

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

## Listening lookup cache and retry behavior

All three acquisition paths use the target matching workflow below. They no
longer call the legacy import metadata helper or `album_metadata_cache`.
Typed `album_lookup_cache` entries contain only public candidate identities or
verified provider associations; private selections cannot install shared keys.
Migrated positive cache JSON is a hint that requires current verification.

Complete search misses can be cached. An outage, malformed positive response,
truncated search or exhausted budget is pending work, never a negative match.
Recording misses and unresolved album work have separate backoff schedules.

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
