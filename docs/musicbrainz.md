# MusicBrainz metadata and artwork

Albumary uses MusicBrainz to identify a release group, choose its standard
release, and recover track and credit metadata. The frontend reads these
results from Albumary. The Cover Art Archive supplies associated artwork.

<a id="listening-matching-phase-4"></a>

## Listening matching

```text
Spotify poll / Spotify ZIP / Last.fm import
  -> committed song_events and acquisition checkpoint
  -> prepare_resolution_batch with detached facts and bounded provider calls
  -> listening_write
       -> apply_resolution_batch after revalidation
       -> rebuild affected unpublished windows
       -> publish qualifying attempts, listens and membership provenance
```

The scheduled job selects due events even without a Spotify connection.
Import and owner-sync entry points prioritize their newly committed reports.
Matching and publication failures roll back their shared write and leave the
acquisition checkpoint intact.

A MusicBrainz release group identifies the album concept across editions. Its
release specifies label, format, media, tracks, credits and artwork. Each
medium and track position identifies a slot in the reference. A recording is
the audio identity linked to a track. A work is the underlying composition.
Recording and work artist relationships supply per-track credits.

The resolver verifies supplied group and release claims and Spotify album URL
relationships. Artist/title text needs one plausible group and song evidence.
Full titles and aliases receive priority before fallback searches that remove
recognized marketing suffixes. Album and song artist credit can differ for
compilations. A recording match alone leaves album identity unresolved.

The reference selector browses official release summaries to completion. It
orders by date, precision, the ListenBrainz format preference, country and
MBID. Comparison uses the latest possible day of a partial date while storage
preserves its original precision. The selected release needs a usable audio
tracklist. Expanded editions, video programs and repeated multi-format
programs are excluded from reference selection.

Attempts pin their reference. Overlapping unpublished windows use the
earliest compatible reference, with a verified eligible position preferred
over a bonus association. Saved position evidence is tied to its exact
tracklist snapshot, including when MusicBrainz corrects a release under the
same MBID. Metadata refresh changes the current reference for future attempts.

Different recording IDs can support a cross-release position when the
releases belong to the verified same group, the full titles and credits agree,
both lengths are known within three seconds, and the counterparts are unique.
Conflicting performance or edit qualifiers stay pending. Combined and split
tracks remain pending. A verified bonus can resolve without earning credit.
Source and reference recording IDs remain separate from the shared recording
identity mapping. [Listening design](listening-data-model-design.md)

### Last.fm recording IDs

A Last.fm scrobble can name the correct album edition but supply a recording
ID absent from its tracks. After normal matching fails, Albumary can credit
a unique standard position when the verified source and reference tracklists
place the same title and artist at the same position with known lengths
within three seconds. Repeated source titles require compatible versions
and the entire standard tracklist in order at the start of the edition,
with at least one shared recording ID. A recording ID that points to a
different song blocks this fallback. The original report stays intact and
the match is local to the play. It creates no shared recording mapping and
requires no additional provider lookups.

<a id="shared-lookup-and-client-design"></a>

## Requests, caches and retries

| Module | Responsibility |
| --- | --- |
| `clients/musicbrainz.py` | MusicBrainz and Cover Art Archive requests, pacing, retries and pagination |
| `clients/listenbrainz.py` and `metadata/recording_lookup.py` | Optional public recording batch and MusicBrainz recording fallback |
| `metadata/listening_lookup.py` | Release-group evidence, typed cache decisions and standard selection |
| `metadata/reference.py` and `reference_order.py` | Audio tracklist validation, reference ordering and position matching |
| `metadata/records.py` | Descriptive album fields, cover URL projection and relationship credits |
| `metadata/manual_lookup.py` and `refresh.py` | Explicit library selection and guarded refresh |
| `services/artwork/` | Cover discovery and local cache maintenance |

A resolution pass selects up to 100 events, uses up to 24 distinct MusicBrainz
requests and can make one optional ListenBrainz batch of up to 50 public music
text inputs. Incomplete reference browsing keeps a cursor and previously
rejected candidates on the unresolved event. Complete misses can be cached
with backoff. Provider failures, malformed responses and exhausted request
budgets leave the event retryable. Recording and album misses have separate
retry schedules.

`ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN` enables the public recording batch. This
application token is independent of the one-time user proof for the
[ListenBrainz connection](listenbrainz.md). The batch and the connection share
the same ListenBrainz request pacing and upstream cooldown. MusicBrainz fallback remains available when the token is absent. Typed
`album_lookup_cache` rows contain public candidates or verified provider
associations. Migrated candidate payloads require current verification.
Private selections stay profile-scoped.

### Source edition reuse

Matching first checks the album catalog for an exact release. For other
editions, SQLite table `release_tracklists` (revision `0008`) stores the
verified release group and public track evidence for 30 days. Matching can
reuse this evidence across profiles, even if a later group lookup failed.
A supplied ID alone never creates a cache entry. Missing and malformed
releases and failed requests remain retryable.

The cache cannot select a standard edition, replace a pinned reference or
override conflicting group claims. Manual refresh still fetches current
metadata. Resolution rechecks cached inputs before committing. Writes prune
expired rows, and cache hits do not extend the original expiry.

### Local review artifact

The [matching walkthrough](review/listening-phase4.html), when present locally,
shows real Spotify reports and captured MusicBrainz responses. The HTML and its
private captures in `data/review/phase4` are ignored. Rebuild offline with
`python -m scripts.listening_walkthrough`. Add `--check` to verify the current
source and capture fingerprints.

<a id="persisted-metadata-refresh-design"></a>

## Manual entry and requested refresh

Manual entry performs a bounded off-lock lookup through the shared
MusicBrainz identity and reference rules. An unavailable or inconclusive
lookup lets the owner retain the album privately. A manual listen is created
from the owner's date and remains independent of automatic publication.

Owner and operator refresh select a profile membership by stable album ID.
The service reads the current identity, closes the read, fetches the
metadata, then rechecks authority, membership, album state and lookup
dependencies under `listening_write`.

An identified album keeps its release group. A supplied Spotify album URL
must verify that group. An owner can identify a private album in place when
its verified group has no other catalog row. Identity conflicts leave the
selected row and its history intact. A usable refreshed reference applies to
future attempts. Omitted descriptive values, previous pinned snapshots,
existing listens and profile feedback survive the refresh.

Use `make refresh-metadata USER_SLUG=<profile>` and configure exact targets
by album ID in `one_time_scripts/_refresh_metadata.py`. Artist/title searches
require a stable ID when more than one album matches.

<a id="artwork-workflow-design"></a>

## Artwork workflows

The selected MusicBrainz release may advertise a front cover. The metadata
workflow records its URL. Separate artwork maintenance can recover a missing
cover through the release MBID and then the release group. Album state,
public activity and Connections can use cached artwork URLs.

| Operation | Current behavior |
| --- | --- |
| `make backfill-artwork` | Preview missing covers for identified albums. Apply can save the remote URL and cache the image. |
| `make cache-artwork` | Reuse complete files and download eligible saved remote URLs where needed. |
| `python -m one_time_scripts._cache_artwork --existing-only` | Optimize existing local covers without downloading replacements. |

The artwork repository reads IDs, display labels, MBIDs, URLs and paths.
Each operation finishes its read before provider and file work. Apply checks
the captured album and artwork fields before updating URLs or the local path.
A changed row keeps the concurrent result. An ordinary local-cache failure can
still save a newly discovered remote URL.

The cache keeps a content-hashed original with 240 px and 640 px WebP variants.
It bounds input size and decoded pixels and verifies regular files under the
configured artwork directory. Catalog pointers advance after the required
files exist. FastAPI serves `/media/artwork`, and the frontend derives the
recognized responsive variants. [Media storage and maintenance](data-layer.md#media-storage)

- [MusicBrainz terminology](https://musicbrainz.org/doc/Terminology)
- [MusicBrainz release groups](https://musicbrainz.org/doc/Release_Group)
- [MusicBrainz release details](https://musicbrainz.org/doc/Release)
- [MusicBrainz API](https://musicbrainz.org/doc/MusicBrainz_API)
