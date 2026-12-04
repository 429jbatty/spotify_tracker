# ListenBrainz architecture research for Albumary

**Research:** December 1, 2026 · [Upstream repository](https://github.com/metabrainz/listenbrainz-server), `master`.

Sections 1–8 document upstream behavior; §9 consolidates all Albumary-specific proposals and Codex investigation tasks.

## 1. Architecture and data model

ListenBrainz separates listening events, submitted track identities and canonical music metadata. Listens can be stored before metadata is resolved; mappings are shared across users and can be corrected without rewriting historical events.

```mermaid
flowchart LR
    A[Raw listen] --> B[MessyBrainz MSID]
    B --> C[Stored listen]
    B --> D[Background recording mapper]
    D --> E[MSID to recording MBID]
    E --> F[MusicBrainz metadata cache]
    C --> G[Enriched listen on read]
    F --> G
```

| Table | Relevant fields / role |
|---|---|
| `listen` | `user_id`, `listened_at`, `created`, `recording_msid`, `data` (JSONB); hash-partitioned by user |
| `messybrainz.submissions` | UUID (`gid`), recording, artist credit, release, track number, duration, submission time |
| `mapping.mbid_mapping` | MSID, nullable recording MBID, match type, last updated, next retry |
| `mapping.mbid_manual_mapping` | User-specific MSID-to-recording overrides |
| `mapping.mbid_mapping_metadata` | Recording-keyed mapping metadata, including selected release and artist IDs |
| `mapping.mb_metadata_cache` | Recording-keyed enriched metadata, representative release, release group, artists, tags and cover art information |

MusicBrainz entity distinctions:

| Entity | Meaning | ListenBrainz role |
|---|---|---|
| Work | Composition (e.g. Hallelujah) | Not required |
| Recording | Specific recorded performance (e.g. Jeff Buckley's studio version) | Primary canonical identity |
| Track | Placement of a recording on a particular medium/release | Not required in core mapping |
| Release | Specific edition of an album/single (CD, digital, vinyl, etc.) | Representative metadata |
| Release group | Conceptual album/single across editions | Album statistics |
| Medium | Individual disc or other medium within a release | Tracklist/format metadata |

A recording can appear on multiple releases belonging to different release groups. ListenBrainz chooses a representative release, not necessarily the edition actually played. A work is not part of its core identification chain.

Sources: [schema](https://github.com/metabrainz/listenbrainz-server/blob/master/admin/listens/create_tables.sql), [metadata cache](https://github.com/metabrainz/listenbrainz-server/blob/master/mbid_mapping/mapping/mb_metadata_cache.py).

## 2. Raw recording metadata to MSID

MessyBrainz is a persistent registry of submitted metadata, not a fuzzy matching engine. The listen writer extracts five fields from normalized submissions:

```python
key = (
    track_name.lower(),
    artist_name.lower(),
    release_name.lower() if release_name is not None else None,
    track_number_string.lower() if track_number_string is not None else None,
    int(duration_ms) if duration_ms is not None else None,
)
```

The writer converts track number to a string and duration in seconds to milliseconds when applicable. It reads `track_number`, whereas some Spotify paths emit `tracknumber`; verify normalization before assuming equivalent keys. User, timestamp, provider, Spotify ID and submitted MBID are **not** part of the key.

MessyBrainz deduplicates keys within a batch, performs case-insensitive exact SQL lookups with null-safe comparisons, reuses existing UUIDs (earliest submitted if duplicates exist), or generates `uuid.uuid4()` and inserts a row. It returns MSIDs in input order. No fuzzy matching, punctuation removal, whitespace cleanup or duration tolerance occurs here. UUIDs are random persistent identities, not deterministic hashes.

| Artist | Title | Release | Track no. | Duration (ms) | MSID (illustrative) |
|---|---|---|---|---:|---|
| Radiohead | Nude | In Rainbows | 3 | 255000 | A |
| radiohead | nude | in rainbows | 3 | 255000 | A |
| Radiohead | Nude | In Rainbows | 3 | 255001 | B |
| Radiohead | Nude | NULL | NULL | NULL | C |
| Radiohead | Nude (2007) | In Rainbows | 3 | 255000 | D |

The listen is then stored with its MSID and original metadata. A million identical submissions can share one identity and one mapping, subject to retries/corrections. Different providers can share an MSID; the same Spotify ID can produce different MSIDs if metadata varies.

Sources: [MessyBrainz](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/messybrainz/__init__.py), [writer](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/timescale_writer/timescale_writer.py#L96-L127).

## 3. MSID to MBID

### 3.1 Matching pipeline

The background worker deduplicates by MSID and checks the persistent mapping table. Successful mappings normally bypass matching; new MSIDs, due failed matches, explicitly marked rechecks and legacy unmapped items are eligible. It attempts normalized exact SQL matching, then fuzzy matching for remaining items.

**Two critical findings:**

- The automatic worker passes only artist credit and recording title into its matching functions. It does not use album name, duration, track number or provider IDs, despite the wider infrastructure supporting release-aware searches.
- The inspected `MBIDMappingQuery.fetch()` contains an unconditional `return []` labeled temporary disablement. The fuzzy fallback therefore does not run through this background path in the inspected branch. Live deployment status is unknown.

### 3.2 Canonical catalog and exact lookup

ListenBrainz builds a flattened `mapping.canonical_musicbrainz_data` table from MusicBrainz. A combined key concatenates artist and recording title, strips non-word characters, lowercases and transliterates accents (`unidecode`). Examples: `Radiohead` + `Nude!` → `radioheadnude`; `Nude (2007)` → `radioheadnude2007`; `Beyoncé` + `Halo` → `beyoncehalo`.

The builder ranks candidates by preferred release score and keeps one row per combined key using `row_number() OVER (PARTITION BY combined_lookup ORDER BY score)`. Distinct discarded recording IDs may become canonical redirects. Thus a lookup returns a preselected recording, release and artist IDs, without a live MusicBrainz query. An exact normalized string match does not prove identical audio; same-name performances may be conflated.

### 3.3 Fuzzy algorithm (implemented, disabled in inspected background path)

Typesense searches prebuilt artist/title or artist/title/release indexes. It evaluates the top hit per attempt, using Levenshtein edit distance separately for each supplied field. Release score influences default search sorting. Normalization removes punctuation, lowercases, collapses spaces and transliterates accents; optional stop-word removal and a year/remaster regex further simplify input.

| Match type | Acceptance rule |
|---|---|
| Exact | Zero edits in compared fields |
| High | At most 2 edits per field |
| Medium | At most 5 edits per field |
| Low | Accepted after detuning, at most 5 edits per field |
| No match | No acceptable candidate |

Detuning removes trailing content after markers such as parentheses, brackets, `feat.`, `ft.`, or ` - `; artist-specific markers include commas, `with` and `&`. It may simplify candidate fields too. General search tries release-aware input if supplied, then artist/title, then detuned artist, both fields, then title alone. It returns the first acceptable hit, not an exhaustive ranking. These heuristic labels are not calibrated probabilities, and stripping “Live” can conflate different recordings.

### 3.4 How the preferred release is chosen

Release selection is precomputed, not based on listening popularity or the user's actual edition. Non-various-artists releases are ranked first, then various-artists releases. Within those groups, sorting is lexicographic:

1. Combined release-group primary/secondary type (unknown last).
2. Medium format (unknown last).
3. Earliest release date (missing month/day default to December/28 in the SQL expression).
4. Country, release-group artist credit, release-group name, release ID.

The hardcoded initial combined-type order is:

| Rank | Type | Rank | Type |
|---:|---|---:|---|
| 1 | Album (no secondary type) | 9 | Album / Spokenword |
| 2 | Single (no secondary type) | 10 | Album / Interview |
| 3 | EP (no secondary type) | 11 | Album / Demo |
| 4 | Album / Soundtrack | 12 | Album / Live |
| 5 | Album / Mixtape | 13 | Album / Field recording |
| 6 | Album / Remix | 14 | Album / Compilation |
| 7 | Album / Audiobook | 15 | Album / DJ-mix |
| 8 | Album / Audio drama | | |

Other combinations follow primary-type order (Album, Single, EP, Other, Broadcast, null) and the defined secondary order. Plain singles and EPs are explicitly promoted ahead of albums with secondary types.

Format ranking starts **CD, SACD, MiniDisc, DAT, Digital Media**, then remaining digital formats, video formats, and analog formats (starting with vinyl, 7-inch, 10-inch, 12-inch). CD is preferred over digital or vinyl even for Spotify listens.

The sorted release rows are deduplicated by release ID and assigned serial ranks; the catalog uses that rank as its score. Example ordering for the same recording, all else equal:

| Preference | Release | Format | Year |
|---:|---|---|---:|
| 1 | Ordinary album | CD | 2007 |
| 2 | Album reissue | CD | 2016 |
| 3 | Ordinary album | Digital | 2007 |
| 4 | Ordinary album | Vinyl | 2007 |
| 5 | Single | CD | 2006 |
| 6 | Compilation album | CD | 2010 |

Type outranks format, which outranks date. The selected recording/release pair and recording-keyed cache yield a representative release group; the actual release played is not independently resolved. Examples are hypothetical, not catalog tests.

### 3.5 Persistence and read-time enrichment

Store successful `(MSID, recording MBID, match_type, last_updated)` mappings; failures store null MBID and `no_match`. Retry after one day, doubling to 32 days in inspected SQL (documentation says 30). Existing successful mappings are reused; rechecks are scheduled rather than performed for every listen.

At retrieval, recording identity precedence is: client-supplied MBID → current user's manual mapping → automatic mapping → other users' manual mapping fallback. Join the resolved recording to its metadata cache for release/release group, artists, cover art and links. Original submitted metadata remains separate.

Sources: [matcher](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/mbid_mapping_writer/matcher.py), [exact lookup](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/labs_api/labs/api/recording_lookup_base.py), [fuzzy algorithm](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/mbid_mapping_writer/mbid_mapper.py), [disabled wrapper](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/labs_api/labs/api/mbid_mapping.py), [canonical catalog](https://github.com/metabrainz/listenbrainz-server/blob/master/mbid_mapping/mapping/canonical_musicbrainz_data.py), [ranking definitions](https://github.com/metabrainz/listenbrainz-server/blob/master/mbid_mapping/mapping/custom_sorts.py), [ranking SQL](https://github.com/metabrainz/listenbrainz-server/blob/master/mbid_mapping/mapping/canonical_release.py), [read-time join](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/listenstore/timescale_listenstore.py#L178-L246).

## 4. Historical and ongoing imports

| Service | File import | Native API polling |
|---|---|---|
| Spotify | Extended history ZIP | Recent 50 listens |
| Last.fm | No dedicated upload | Full history + incremental |
| Libre.fm | CSV | Full history + incremental |
| ListenBrainz | ZIP | External clients can read history API |
| Pano Scrobbler | JSONL | — |
| Maloja | JSON | — |
| AudioScrobbler | LOG | — |
| Spinitron | CSV | — |

Apple Music is not an enabled upload adapter in inspected code. Other scrobblers can push events through `POST /1/submit-listens`; playback integrations do not necessarily provide history polling.

**File pipeline:** Upload with service/date range/timezone; temporary object storage; background task downloads file; service adapter yields batches and converts them into common listen format. Shared base validates/submits, reports progress, supports cancellation/retries and deletes uploaded files. ZIP base checks archive/file sizes. Adapter interface: `process_import_file()` and `parse_listen_batch()`.

**Spotify ZIP:** Stream JSON with `ijson` from filenames containing `audio` or `endsong`. Read `ts`, track URI, title, album artist/name, `ms_played`, skip and incognito fields. Exclude incognito and non-track URIs; exclude plays under 30 seconds when specified skip/interruption conditions apply (not all short plays). Batch unique Spotify IDs; use local metadata cache then API for missing tracks; fall back to original export title/artist/album when enrichment fails. Preserve played duration and provenance. No successful Spotify API enrichment is required for otherwise valid entries.

**Spotify continual:** Refresh OAuth tokens; request `current_user_recently_played(limit=50, after=last_timestamp_ms)` and `current_user_playing_track()`. Now-playing is separate, not a permanent event. Validate, submit and update cursor. No webhook or unlimited historical endpoint. Rate limits, token revocation/expiry and delayed upstream reporting require handling.

**Last.fm/Libre.fm:** `user.getrecenttracks`, 200 per page, username/API key, `from=latest_timestamp+1` or minimum listen date initially. Determine page count, process oldest pages first, update cursor after batches. Same mechanism handles historical and incremental imports; public-history/privacy limitations apply.

**Worker:** Persistent processes claim up to 50 least-recently-updated users using PostgreSQL `FOR UPDATE SKIP LOCKED`, with expiring claims for crash recovery. Sleep 10 seconds when fewer than 50 users are processed; otherwise continue. No fixed per-user interval.

Sources: [upload API](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/webserver/views/import_listens.py), [upload adapters](https://github.com/metabrainz/listenbrainz-server/tree/master/listenbrainz/background/listens_importer), [polling adapters](https://github.com/metabrainz/listenbrainz-server/tree/master/listenbrainz/listens_importer), [claim/cursor state](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/db/listens_importer.py).

## 5. Deduplication and upstream interfaces

ListenBrainz's unique event index is `(user_id, listened_at, recording_msid)`. Replaying identical events is safe at that identity level, but differing timestamps or MSIDs can create cross-source duplicates. A timestamp-only high-watermark may miss backdated inserts.

Sources: [indexes](https://github.com/metabrainz/listenbrainz-server/blob/master/admin/listens/create_indexes.sql).

The ListenBrainz history API exposes `track_metadata.mbid_mapping` enrichment. An authenticated batch [metadata lookup API](https://listenbrainz.readthedocs.io/en/latest/users/api/metadata.html) is also available. Historical [MSID mapping dumps](https://ftp.musicbrainz.org/pub/musicbrainz/listenbrainz/labs/mappings/msid-mbid-mapping/) identified in earlier research date to June 2020; current snapshot availability is unverified. Canonical catalog/redirect exports are distinct from MSID mapping results. No direct production database access is implied.

ListenBrainz documentation recommends user-token authentication with explicit consent in most third-party cases. The special `listenbrainz:connect-services` OAuth scope for connecting Spotify on another app's behalf requires approved commercial support. This does not imply that all reads require that scope.

Source: [third-party connection docs](https://github.com/metabrainz/listenbrainz-server/blob/master/docs/users/connect-music-services.rst).

## 6. Canonical album tracklists

`mapping.mb_release_group_cache` stores **one representative release's tracklist per release group**, not a union of every edition. SQL joins releases to `mapping.canonical_release`, orders by release-group MBID and canonical release rank, and selects the first release per group (`DISTINCT ON`). It then joins release → medium → track → recording → recording artist credit.

The cached `recording_data` contains the selected `release_mbid`, a flattened recordings list and ordered `mediums`. Each medium includes name, position, format and tracks; tracks include position, recording MBID, recording name, recording length and artist credits/MBIDs. Tracks are sorted by track position, media by medium position. This is recording length/name rather than necessarily edition-specific track length/title; the cache does not include track MBIDs. A recording repeated at different positions remains represented by distinct track positions. The algorithm does not explicitly prefer a standard-length edition or remove bonus tracks; the canonical ranking in §3.4 determines the edition.

The release-group metadata API exposes this structure using `GET /1/metadata/release_group/?release_group_mbids=<uuid>&inc=recording` (URL-encode parameters as appropriate). Its response is keyed by release-group MBID; `recording` includes the chosen release MBID and mediums, but the API removes the redundant flattened recordings list.

Sources: [release-group cache](https://github.com/metabrainz/listenbrainz-server/blob/master/mbid_mapping/mapping/mb_release_group_cache.py), [metadata API](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/webserver/views/metadata_api.py).

## 7. Cover art resolution

ListenBrainz uses Cover Art Archive (CAA), which stores artwork against specific releases. The backend maintains two separate identifiers: `caa_id` (image ID) and `caa_release_mbid` (release actually hosting the image). The latter can differ from the representative tracklist release. In the recording and release-group caches, SQL selects release-group cover art from releases in the group, favoring the MusicBrainz designated release-group artwork release, then dates and image ordering. It restricts results to front images (`type_id = 1`) and excludes PDFs. The separate release-based helper prefers the requested release's front image, then release-group artwork. Missing artwork can produce null identifiers.

The inspected listen UI uses this fallback order:

1. Spotify track's album image if the user has the necessary Spotify permissions (refresh token on 401).
2. Explicitly submitted release/release-group MBID artwork, preferring front images.
3. Cached automatic mapping's `caa_id` + `caa_release_mbid`.
4. Automatically mapped release group's artwork.
5. YouTube thumbnails for YouTube listens; otherwise no image. The image component renders a fallback icon on load error.

Example CAA URL: `https://coverartarchive.org/release/{caa_release_mbid}/{caa_id}-250.jpg`. Do not substitute the canonical release MBID for the artwork's release MBID.

Sources: [CAA helpers](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/db/cover_art.py), [recording cache](https://github.com/metabrainz/listenbrainz-server/blob/master/mbid_mapping/mapping/mb_metadata_cache.py), [frontend art resolver](https://github.com/metabrainz/listenbrainz-server/blob/master/frontend/js/src/utils/utils.tsx), [JSON fields](https://github.com/metabrainz/listenbrainz-server/blob/master/docs/users/json.rst).

## 8. Spotify-to-MusicBrainz mapping (and the reverse direction)

**Critical finding:** the named `spotify_mbid_lookup.py` implements **MusicBrainz recording MBID → Spotify track IDs**, not Spotify ID → MusicBrainz MBID. It retrieves canonical MusicBrainz artist/title/release metadata (with redirect handling intended), then performs text lookups against `mapping.spotify_metadata_index`. This is not an authoritative ID crosswalk; the redirect utility should be tested, since its SQL lookup uses the original input MBIDs despite computing canonical MBIDs.

The index is built from cached Spotify albums, tracks and ordered track artists. Incoming listens with Spotify album IDs can queue albums for fetching. Index rows retain Spotify artist, album and track IDs and two normalized keys: artist + album + track, and artist + track. Normalization removes non-word characters, lowercases and transliterates accents. The ranking prefers albums, singles, compilations, then other types; ties use release date, album ID, track number and track name. Negative serial scores encode the order.

The lookup attempts exact full key, full key with featuring join phrases removed from artist, album-less key, then detuned album-less key. It returns matching Spotify track IDs sorted by score at the first successful stage, or an empty list. It does not use acoustic fingerprints or duration to verify equivalence. A sibling `spotify-id-from-metadata` query uses the same index without an input MBID.

The authenticated ListenBrainz `/1/metadata/lookup/` accepts artist, title and optional release text, not a Spotify ID. It tries release-aware exact lookup before artist/title exact lookup. GET calls the fuzzy mapper directly, while POST uses the currently disabled wrapper from §3.1 (up to 50 inputs). No authoritative direct Spotify-ID-to-MBID endpoint was established by this investigation.

Sources: [Spotify lookup](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/labs_api/labs/api/spotify/spotify_mbid_lookup.py), [metadata index builder](https://github.com/metabrainz/listenbrainz-server/blob/master/mbid_mapping/mapping/album_metadata_index.py), [lookup utilities](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/labs_api/labs/api/utils.py), [Spotify cache handler](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/metadata_cache/spotify/handler.py), [metadata lookup API](https://github.com/metabrainz/listenbrainz-server/blob/master/listenbrainz/webserver/views/metadata_api.py).

## 9. Application to Albumary

The preceding sections describe ListenBrainz. The proposals below are hypotheses for Codex to evaluate against Albumary's existing implementation, not committed architectural decisions.

### 9.1 Source identities and metadata caching

Retain this separation, but prefer `(provider, external_track_id)` when reliable. Retain provider album IDs and original metadata. Use a metadata-key fallback for ID-less sources. Provider track IDs are not cross-provider recording IDs: the same audio can appear under multiple IDs. Upstream MSIDs can be retained when importing ListenBrainz; they cannot be independently calculated from metadata.

Prefer a lazy local mapping cache over importing the entire catalog; persist successful mappings and support corrections and scheduled retries for misses.

### 9.2 Independent album resolution

**A recording MBID is not sufficient for Albumary.** Radiohead's Creep can appear on Pablo Honey, a single and a compilation. All may share the recording but belong to different release groups. ListenBrainz's canonical release can misattribute an album listen even when its recording match is correct.

```mermaid
flowchart TD
    A[Raw listen and source metadata] --> B[Recording resolution]
    A --> C[Observed album resolution]
    B --> D[Recording MBID]
    C --> E[Release MBID if known]
    C --> F[Release group MBID]
    E --> F
    D -. candidate evidence .-> C
    D --> G[Album detection]
    F --> G
```

Proposed Albumary approach:

- Preserve raw events and source-track identities; cache recording and album mappings separately. Never impose a single album on a recording.
- Prefer known provider album/track mappings or explicit release IDs; otherwise match album artist/title plus track membership. Use duration, position and edition tracklist as additional evidence. Resolve release group without inventing an edition when possible.
- Treat canonical release selection as fallback evidence, not proof. Keep ambiguity, provenance, match quality and manual overrides. Release group is a plausible primary album identity, while edition-specific tracklists may be needed for completion detection (deluxe editions, bonus discs, etc.). Preserve event-level album context and manual album listens.

### 9.3 Historical imports, ongoing tracking and deduplication

Consider a minimal provider-neutral ingestion contract, idempotent event storage, and Spotify ZIP and ListenBrainz adapters. Albumary's existing periodic SQLite worker is likely sufficient initially; retain SQLite unless demonstrated constraints require otherwise. Test Spotify ZIP/API and ListenBrainz overlap, source-specific timestamp semantics, repeated plays, late historical arrivals and cursor behavior. Verify public history access, API limits, current terms and data licensing.

### 9.4 Canonical album tracklists

Use this as a convenient default tracklist when the actual edition is unknown. When a provider album ID or explicit release MBID is known, prefer that edition's tracklist for completion detection. Preserve disc/track position and repeated recordings; avoid penalizing a standard-album listen for absent deluxe bonus tracks or silently merging different tracklists. Test multidisc, deluxe, remastered and compilation cases before adopting a completion threshold. Keep the release-group identity separate from the edition used for detection.

### 9.5 Cover art resolution

Resolve art for the observed album/edition, not a possibly unrelated canonical recording album. Cache artwork pointers separately from album identity, retain provenance, prefer source/edition art or the selected release group's CAA front art, and use a placeholder for misses. Verify provider image caching/display terms and CAA usage rights; these were not assessed here.

### 9.6 Spotify-to-MusicBrainz mapping

Retain Spotify track and album IDs from raw listens; when importing ListenBrainz, pair them with its supplied recording mapping as evidence, not proof of the observed album. For direct Spotify ingestion, investigate explicit MusicBrainz URL relationships/ISRC and release-aware matching. Use the release-aware metadata lookup API described in §8 as another candidate source. Even a successful result may be the wrong edition or album; verify album membership independently. Cache vetted mappings by provider track/album ID, with provenance and correction support.

### 9.7 Codex investigation and validation

Inspect Albumary's actual FastAPI/SQLAlchemy/SQLite schema, Alembic migrations, worker, album detection and tests before proposing changes. Evaluate the proposals above against the existing architecture; do not treat them as predetermined requirements.

Validate: real ListenBrainz payloads from different sources (mapped/unmapped), album IDs and original album metadata, representative vs actual edition tracklists and completion detection, cover art provenance/fallbacks, direct vs text-based provider mappings, pagination/rate limits/cursors, late historical arrivals, ZIP fixtures and filtering, replay/overlap/crash recovery, studio/live collisions, compilations and differing editions. Verify deployed fuzzy behavior and licensing/data-use terms before adopting code or data. Produce a phased schema/backfill and test plan preserving existing user history; do not implement migrations until reviewed.

## 10. Evidence limits

Static upstream source research, not production execution. Exact commit SHA was not captured; links point to mutable master. Albumary's code, live matching accuracy, live API responses, artwork rights and current dump availability have not been verified. The three added sections are based on static source inspection; candidate matching and artwork behavior were not executed. Proposed policies are recommendations rather than existing implementation or authorized changes.
