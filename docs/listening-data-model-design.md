# Listening data model design

**Status: current runtime schema is revision `0006`.** The
implementation plan tracks full validation and the separate production rehearsal.
Albumary accepts song reports, reuses
ListenBrainz-style identification, finds MusicBrainz album metadata, and records
completed listens. This is the single working design. The accompanying interactive
walkthrough is an example, not another specification. This revision incorporates
all decisions from the table review; no items from that review remain undecided.

The implementation phases are one feature, with no requirement for a working app
at intermediate checkpoints or simultaneous legacy/new runtime support. Preserve
historical data in the migration and validate the completed feature before deployment.

Build phases, migration gates and validation live in the
[implementation plan](listening-data-model-implementation-plan.md).

## Scope and behavior

- Adopt ListenBrainz behavior unless a demonstrated Albumary need requires adaptation.
- Preserve the first accepted original report for each counted event. Ignore later
  exact duplicates; do not track all reports of the same event.
- Keep one `ingestion_source_id` on the event for its original acquisition source. Completed listens link to their
  contributing events. Library membership records how it was first added.
- **No import undo.** Import history is provenance; removing an uploaded artifact or
  hiding a receipt must not subtract plays or completed history. Retain referenced
  receipt/account identities. Users can remove albums/listens explicitly.
- Each MusicBrainz release group has one standard completion tracklist for all
  sources. An attempt pins that reference once. Deluxe plays can fill positions
  on that list, and verified bonus tracks remain in song history without credit.
  Provider IDs can verify album identity or support a position match.
- Derive cumulative distinct coverage from event matches inside an inclusive
  rolling 48-hour window and qualify at 90%. Never increment a stored progress counter. A restart before completion does not reset accumulated coverage.
- Once completed, keep the listen and its attempt's final matches and reference. Metadata refresh
  never recalculates completed history. There is no refresh monitor, historical
  approval queue, competing evaluation history or automatic historical repair.

[ListenBrainz research](listenbrainz-albumary-research.md) supplies background.
Upstream behavior below was inspected at `15fb4f9c5612298d56731539d34d098b1e76a917`;
its deployment/API availability and licensing still need verification before use.

## MVP scope and existing workflows

The first implementation supports the current source workflows: **Spotify ongoing
tracking, Spotify Extended Streaming History ZIP imports, and Last.fm username
history imports**. Additional providers and delivery modes can be added gradually
through the common accepted-event contract. The generic ingestion schema does not
require implementing every source or introducing ongoing Last.fm polling in the MVP.

Choose the exact ListenBrainz files/functions to reuse during implementation,
after inspecting their dependencies, availability and licensing. Keep the agreed
behavior and Albumary service/repository boundaries; a separate exhaustive porting
inventory is not a prerequisite. Adapt selected code rather than assume the whole
ListenBrainz server is an installable Albumary dependency.

Keep current Albumary entry points and user flows as the MVP baseline:

- Spotify's existing scheduled tracking job triggers acquisition, matching and
  completion through the common workflow. Extend that same scheduled job with a
  bounded pass over due unresolved listening work, independent of Spotify credentials,
  connection state or whether an import is already completed. Select by resolution
  status and `next_check_us`; apply the existing miss backoff. Save resolution,
  affected-window rebuild and any publication together after rechecking inputs
  under the write lock. A pre-commit failure leaves the work retryable; already
  resolved trailing plays do not become recurring work.
- Last.fm preview/commit and Spotify ZIP upload keep their current entry points;
  existing import workers process accepted events, metadata and completion in the
  background. Reuse current interrupted-import resume and failure/retry mechanisms.
  Last.fm acquisition saves all accepted fetched raw events and its acquired phase
  in one transaction after remote fetching finishes. Partial raw-storage progress
  must not commit. An interrupted save rolls back; a committed acquisition resumes
  derivation from persisted unprocessed rows. Incremental boundaries must represent
  completed acquisition and overlap the boundary second for deduplication. No page
  checkpoint or interval ledger is required for the MVP.
- Keep existing import history/progress, actionable review and resolution, manual
  entry, editing, deletion and requested metadata-refresh flows. Adapt their service
  calls and response shaping to the new storage model; no new review screen or
  correction/voting experience is required for the MVP.

These are workflow and presentation defaults, not a requirement to preserve old
completion or persistence behavior. Apply the rules in this design, including
MusicBrainz-based completion, no import undo and fixed historical attempts.
Unresolved song events remain durable without becoming completed listens or flooding
the review queue with partial/non-actionable listening. Use existing background
passes and recovery paths for eligible pending work under the agreed retry policy;
advancing an acquisition cursor or finishing an import must not make that work
undiscoverable. No new scheduling platform or continuous metadata monitor is needed.
Private corrections remain profile-scoped; only verified associations can update
shared mappings. Unresolved private albums are visible in the owning profile's
authenticated library and export. Public profile views, activity, and credit
queries expose only shared albums.

Album state and export dictionaries use stable album IDs as keys. Recent-listen
references, frontend selection and exact mutation/operator lookups use IDs too.
Artist/title keys remain display/search values; ambiguous name searches require
selection. Ship the API contract and its frontend consumers together so distinct
same-name albums cannot overwrite each other. Profile state and export expose
structured listen entries with a stable ID, display date or timestamp, precision
and source. Edit and removal select a listen by ID. Owners can edit dates on
manual and legacy entries. An automatic listen retains the crossing time of its
sealed attempt. Legacy entries preserve their original source and display value
when an owner edits the date.

**Album merging is out of scope for the MVP**, including manual and legacy history.
Keep entries separate; remove the conditional merge prompt and reject merge requests
at the backend boundary. Maintenance/deduplication paths must not bypass this policy.
If an edit or metadata refresh would replace an album's identity with another
existing album, report the conflict and leave the original unchanged. Ordinary
same-identity metadata updates remain supported. No historical reassignment or
merge-specific tables are introduced. Production migration identity reconciliation
is a separate, explicitly reviewed mapping in phase 1 of the implementation plan.

## Process

```mermaid
flowchart TD
    A["Song item from import, polling or push"] --> V["Validate common accepted-event contract"]
    V --> B["Find or reuse submitted-metadata UUID"]
    B --> C{"Existing playback or excluded event?"}
    C -->|Yes| D["Skip duplicate or suppressed item<br/>Advance acquisition progress safely"]
    C -->|No| E["Save song event<br/>Original report + first origin"]
    E --> F["Reuse or resolve recording and album identity"]
    F -->|Unresolved| G["Keep event pending"]
    F -->|Album and MusicBrainz tracklist found| H["Group unpublished listening windows<br/>Pin the standard tracklist once"]
    H --> I{"90% cumulative coverage within 48 hours?"}
    I -->|No| J["Append matched event links<br/>Progress query derives coverage"]
    I -->|Yes| K["Save completed listen<br/>Reference the completed attempt"]
```

## Accepted-event validation contract

All adapters feed one typed validator before finding/creating submitted identities
or inserting ordinary song events. Reuse the applicable ListenBrainz validation
rules and source adapters rather than create a new permissive normalizer.

| Input | Acceptance requirement | Normalized storage |
| --- | --- | --- |
| Listening time | Parseable timestamp, bounded under the adopted upstream policy; explicit source timezone/semantics and precision. Do not coerce an invalid value to an epoch or keep an unparsed string as accepted time. | Integer UTC `listened_at_us`; source representation retained separately. |
| Title and artist credit | Strings with content after whitespace validation. Preserve pinned upstream boundary normalization; do not stringify arbitrary objects or invent unknown placeholders. | Required fields in the referenced `submitted_metadata` row. |
| Ownership and origin | Application-authorized profile plus its import or connection; derive nonempty stable source-item keys. Never trust profile IDs from raw payloads. | Typed columns, same-profile FKs and replay constraints. |
| Album, track number, catalog duration and played duration | Optional across sources; validate types, conversions and upstream bounds when supplied. A malformed supplied value is not silently equivalent to missing. | Identity fields where applicable; other source evidence in the validated envelope. Played duration stays distinct from catalog duration. |
| Original report | Validated envelope with an object source payload and labeled original IDs/provenance. `{}` being syntactically valid JSON alone does not establish a listen. | One immutable `original_report_json`; no duplicate claims table. |

Required normalized values need not be native keys in every provider format. If
an adopted adapter must fetch missing names from a provider ID before acceptance,
make that a documented required-hydration stage, retain raw and hydrated provenance
separately, and freeze the accepted identity. Required-hydration failure stays a
source-level retry/diagnostic, not an accepted ID-only `pending` event. Optional
catalog enrichment never changes an already accepted identity. Recognize exact
source-item replays before repeating hydration; recheck replay identity under the
write lock across repeated imports, not just within one receipt. This preserves
upstream adapter capabilities without allowing malformed accepted rows.

The ordinary order is **validate → find/reuse submitted identity → check counted
event identity → insert or skip**. An exact source-item replay may safely short-cut
that path. An identity reused at a new listening time creates a new event; sharing
an MSID alone never suppresses a playback. Invalid items receive bounded per-source
diagnostics/retry treatment and do not enter ordinary events. Now-playing remains
transient. Valid plays missing album/MBIDs remain ingestible and can await matching.

Database null/FK checks are defense in depth, not the complete validator. Use
nonblank text checks and `typeof(...)= 'integer'` checks for integer operational
values on non-STRICT SQLite tables; `INTEGER` affinity and `json_valid()` alone do
not enforce this contract. Validate JSON structure and source-specific consumed
eligibility fields at the application boundary, and repeat guarded ownership/key
checks inside the commit transaction.
[Upstream accepted-listen validation](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/webserver/views/api_tools.py#L162-L265)

## Physical schema conventions

`I` = SQLite `INTEGER`, `T` = `TEXT`, `B` = `BLOB`; columns are NOT NULL unless
marked `?`. `PK`, `FK`, `U` mean primary, foreign and unique keys. UUID/MBID values
are canonical UUID text validated at boundaries. Times ending `_us` are UTC Unix
microseconds. JSON is text with `CHECK(json_valid(...))`. Booleans are 0/1 checks.
Enable foreign keys on every connection; use `ON DELETE RESTRICT` unless stated.
Enum lists below are enforced with checks. No unspecified defaults are implied.

There are **11 physical tables specified here: eight new tables and three existing
table shapes**. The acquisition model genuinely consolidates the two old source
records into `ingestion_sources`, rather than adding a registry above them.
The named `album_attempt_progress` read query is not a stored table.
Existing `users` and unrelated authentication, artwork/credit and other tables are
outside this count. These declarations describe the target, not an upgrade plan.
Keep `albums`, `user_albums`, and `album_listens` identities; acquisition uses
`ingestion_sources` for both receipts and live account sources.
Remove globally unique artist/title keys and the old user/album/time listen
uniqueness: names alone do not establish identity and two performances can share
a timestamp.

### Shared identification and album metadata

| Table | Proposed columns and constraints | Purpose |
| --- | --- | --- |
| `submitted_metadata` | `id T PK` random UUID; `title T CHECK(typeof(title) = 'text' AND length(trim(title)) > 0)`, `artist T CHECK(typeof(artist) = 'text' AND length(trim(artist)) > 0)`, `release_name T?`, `track_number T?`, `duration_ms I? CHECK(duration_ms IS NULL OR (typeof(duration_ms) = 'integer' AND duration_ms >= 0))`, `identity_key B U`, `created_at_us I` | Shared five-field MessyBrainz identity. The key encodes exact case-insensitive comparison values with explicit null tags; verify equivalence with upstream, including Unicode. It is not a playback or MBID. Unique insert/re-read handles concurrent equivalent submissions. |
| `recording_auto_mapping` | `submitted_id T PK FK(submitted_metadata.id)`, `recording_mbid T?`, `match_type T CHECK(match_type IN ('no_match','low_quality','med_quality','high_quality','exact_match'))`, `updated_at_us I`, `next_check_us I?`, `miss_count I DEFAULT 0 CHECK(miss_count >= 0)` | Inherited qualitative rule labels, not probabilities or a new numeric confidence scale. A genuine `no_match` has null MBID and positive miss count; success has MBID and zero misses. Miss intervals double from one day to a 32-day cap. Transport errors do not become misses. |
| `recording_manual_mapping` | `user_id I FK(users.id)`, `submitted_id T FK(submitted_metadata.id)`, `recording_mbid T`, `updated_at_us I`; PK `(user_id,submitted_id)` | Profile-owned recording override; retain upstream community aggregation rather than introduce another voting store. |
| `albums` | Existing `id I PK`; `owner_user_id I? FK(users.id)`, `album_key T` nonunique index, `artist T`, `name T`, `release_group_mbid T? U`, `release_mbid T?`, `tracklist_json T?`, `metadata_updated_at_us I?`, existing display/artwork fields | One current default MusicBrainz release and tracklist per local album. CHECK exactly one of `owner_user_id` and `release_group_mbid` is non-null. Shared identified groups have null owner; unresolved manual albums are private. A tracklist requires a release MBID. Artwork hosting release/image identifiers remain separate from selected release identity. |
| `album_lookup_cache` | `kind T CHECK(kind IN ('provider_album','text_search'))`, `query_key B`, `status T CHECK(status IN ('verified','candidates','no_match'))`, `album_id I? FK(albums.id)`, `release_mbid T?`, `result_json T`, `updated_at_us I`, `next_check_us I?`; PK `(kind,query_key)` | One cache for two explicitly typed purposes. Verified entries require provider kind and a shared `album_id`; candidates require text kind and no accepted album FK. Misses carry no accepted album. Keys namespace provider/ID versus versioned text inputs. Validate the distinct JSON shapes. No user payloads or private overrides. Transport failures are not cached misses. |

MessyBrainz equality uses title, artist credit, release, track-number string and
catalog duration in milliseconds. Do not add fuzzy equality or substitute elapsed
play time. User, event time and provider IDs do not participate. Reuse random UUIDs
across profiles/providers. Imported upstream MSIDs remain namespace-labeled values
in the accepted event report, not locally reproducible UUIDs.

Automatic match types use the pinned upstream values `exact_match`, `high_quality`,
`med_quality`, `low_quality`, and `no_match`. They describe matching rules, not
probabilities; no invented numeric confidence scale is added. Recording metadata
needed initially comes from album tracklists/credits, so an independent recording
catalog has no initial consumer and is deferred.

Recording precedence remains supplied MBID → own manual mapping → automatic →
community fallback. Community requires three distinct profiles agreeing, ranked
by count and recency. Imported ListenBrainz `mbid_mapping` is returned enrichment,
not proof of a supplied MBID or independent community votes.
[Upstream identity](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/messybrainz/__init__.py#L58-L95)
· [Community aggregation](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/admin/listens/create_views.sql#L3-L17)

### Acquisition and counted song events

| Table | Proposed columns and constraints | Purpose |
| --- | --- | --- |
| `ingestion_sources` | `id I PK`, `user_id I FK(users.id)`, `provider T`, `kind T CHECK(kind IN ('import','connection'))`, `transport T CHECK(transport IN ('upload','poll','push'))`, `account_key T?`, `incarnation T U` UUID, `generation I DEFAULT 0 CHECK(generation >= 0)`, `created_at_us I`, `updated_at_us I`, `import_status T?`, `finished_at_us I?`, `receipt_json T?`, `progress_json T?`, `connection_state T?`, `checkpoint_json T?`; U `(id,user_id)` | One physical acquisition table. Import permits upload or finite poll; connection permits ongoing poll or push. Kind-specific checks and indexes are defined below. Owner/provider/account/kind/transport/incarnation are immutable. Secrets stay outside this row. |
| `song_events` | `id I PK`, `user_id I FK(users.id)`, `listened_at_us I`, `submitted_id T FK(submitted_metadata.id)`, `received_at_us I`, `excluded_from_completion bool DEFAULT 0`, `ingestion_source_id I`, `item_key T`, `replay_key B`, `source_time T`, `time_semantics T CHECK(time_semantics IN ('start','end','unspecified'))`, `precision T`, `original_report_json T`, `album_id I? FK(albums.id)`, `resolution_status T CHECK(resolution_status IN ('pending','resolved','conflict','no_match')) DEFAULT 'pending'`, `resolution_json T?`, `next_check_us I?`; U `(id,user_id)`, U `(user_id,listened_at_us,submitted_id)` | One row per distinct reported playback, with its original report and first accepted origin. FK `(ingestion_source_id,user_id)` to `ingestion_sources(id,user_id)` enforces origin ownership. U `(ingestion_source_id,item_key)` and U `(user_id,replay_key)` prevent receipt-local and exact original-item replay. Only resolution and exclusion fields are mutable; original identity/payload/origin are fixed. Existing excluded events stay excluded when duplicates arrive. |

`kind` describes lifetime; `transport` describes delivery. A Spotify ZIP is
`import/upload`; fetching a finite Last.fm history is `import/poll`; regular
Spotify sync is `connection/poll`; authorized live submissions use `connection/push`.
Enforce discriminator branches with explicit `IS NULL`/`IS NOT NULL` checks:

- Imports require object `receipt_json` and `progress_json`, and status
  `queued|running|completed|failed`. Terminal states require `finished_at_us`;
  nonterminal states forbid it. `connection_state` is null. Receipt holds file
  identity/label or finite-fetch parameters; progress holds phase/counts and bounded
  diagnostics. Completion means acquisition finished; song matching may remain pending.
- Connections require `connection_state IN ('connected','disconnected')`; all import
  fields are null. Poll/push require a nonblank account namespace. Upload can have
  no known account. Checkpoints are null initially or validated transport-specific
  objects; push has no checkpoint. Secrets/private artifact handles never appear
  in public provenance. Cleanup removes an artifact, not its origin row or history.
- Partial U `(user_id,provider,transport,account_key)` applies to connections.
  Keep one connected Spotify poll account per profile using a further partial
  unique index on `(user_id,provider,transport)` for that branch. Reconnect reuses
  its namespace; another account receives another row. A receipt is never reused
  for another import.

Credentials remain in existing protected storage, verified against the authorized
profile/provider/account. Under the write lock compare incarnation, generation,
eligibility and expected checkpoint; increment generation for every committed
checkpoint change, retry or connect/disconnect transition. Commit accepted events,
skipped/invalid counts and progress/checkpoint together. A concurrent or stale
worker must retry from current state, not overwrite a newer cursor.

`original_report_json` is one documented accepted report envelope: original source
payload, supplied IDs and their provenance, source metadata, and namespace-labeled
upstream MSIDs when present. Do not duplicate it into a second claims store.
Optional later enrichment lives in `resolution_json` or shared caches. Capture the
original before adapters mutate it, and keep event identity independent of optional
enrichment. File item keys use member/row within the receipt; stable replay keys
also include original content identity. Connection item keys use native IDs or a
stable original-field projection. A key must not depend on fetched metadata.

On duplicate event/source identity, keep the existing event and first origin.
Do not copy a second report, change the original import, merge its supplied claims,
or create source support. Conflicting stable keys are diagnosed/skipped rather than
silently rewriting an existing event. Extended Spotify ZIP replays from different
archive positions (within one receipt or across receipts) may differ only in `offline_timestamp`, `reason_start`, `offline`, or
`ip_addr` when the native replay key and timestamp agree. The adapter supplies
this comparison policy to both preflight and the atomic writer. All other native
fields remain strict, including `skipped`, `reason_end`, and `incognito_mode`;
rereading the same receipt/member/row is always strict. Retain the first payload and exclusion
state. Different time/UUID can still produce cross-feed duplicates: inherit that
limitation until demonstrated need warrants more.
[Upstream event key](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/db/listens.py#L22-L31)

### Attempts, completion and library provenance

| Table | Proposed columns and constraints | Purpose |
| --- | --- | --- |
| `album_attempts` | `id I PK`, `user_id I FK(users.id)`, `album_id I FK(albums.id)`, `release_mbid T`, `tracklist_json T`, `rule_version T`, `window_start_us I`, `window_end_us I`, `created_at_us I`, `published_at_us I?`, `removed_at_us I?`; U `(id,user_id)`, U `(id,user_id,album_id)`; CHECK end = start + 172800000000 microseconds; CHECK removal requires publication and cannot precede it | Stable listening-window identity and pinned reference. No stored status, revision, summary or working count. Bounds and match links may change only before publication; pinned release/list/rule never change for that row. Published/removed rows retain their final matches. |
| `attempt_events` | `attempt_id I`, `user_id I`, `event_id I`, `disc_position I CHECK(disc_position > 0)`, `track_position I CHECK(track_position > 0)`, `match_method T CHECK(match_method IN ('position','recording','title'))`; PK `(attempt_id,event_id)`, U `(user_id,event_id)`, U `(attempt_id,disc_position,track_position)`; FK `(attempt_id,user_id)` to attempts, FK `(event_id,user_id)` to events | Only credited matches, linking raw events to positions inside the attempt's JSON. One play can credit one attempt and one position. Repeated plays remain raw events but do not add coverage to an already credited position. No separate slot FK/table. |
| `album_listens` | Existing `id I PK`, `user_id I`, `album_id I`, `listened_at_us I`, `source T CHECK(source IN ('automatic','manual','legacy'))`, `attempt_id I?`, `legacy_context_json T?`; CHECK automatic requires non-null attempt, manual/legacy require null attempt; legacy requires an object context, other sources require null context; FK `(user_id,album_id)` to `user_albums(user_id,album_id)`, FK `(attempt_id,user_id,album_id)` to attempts; partial U `(attempt_id)` where non-null | Automatic row requires a published, nonremoved qualifying same-owner/same-album attempt. Legacy context preserves the original date string, precision and source label; no song evidence is invented. Publication is one atomic transaction. |
| `user_albums` | Existing `id I PK`, `user_id I FK(users.id)`, `album_id I FK(albums.id)`, `your_tags` JSON, `rating I?`, `notes T?`; `added_at_us I?`; U `(user_id,album_id)` | Membership and initial addition time only. Historical unknown addition times stay null; new memberships require a timestamp. Identity and initial addition time are immutable. No source attribution. |

Revision `0006` removes album `source`/`entry_source` and membership
`initial_origin_json`; these remain only in frozen migration definitions and
historical implementation notes. A listen's display origins are derived from its
own evidence: automatic history traces through `attempt_events → song_events →
ingestion_sources`, manual history is manual, and migrated history uses its
preserved original label or Unknown. The API publishes deduplicated, sorted
`origins` codes, not account or receipt details. See [Profile library
actions](backend.md#profile-library-actions). The internal listen classification
and date-editing rules are unchanged.

### Derived progress and time-bounded attempts

`album_attempt_progress` is a repository read query with bound `as_of_us`; a SQLite
view cannot accept that parameter. Return attempt ID/bounds, numerator, denominator,
qualification, crossing and display state. Count unique matching positions from
`attempt_events`, joining actual same-owner events inside the inclusive bounds.
For unpublished rows exclude `excluded_from_completion = 1`. For published/removed
rows retain the frozen links as recorded, including events excluded by later owner
removal, so historical coverage still explains the original decision.

Derive denominator from eligible positions in the snapshot. Qualification is
`eligible_tracks > 0 AND matched_tracks * 10 >= eligible_tracks * 9`. Insert matches
in listening-time order, crediting each position's first unambiguous event, and stop
at first crossing; when qualified, `MAX(linked listened_at_us)` is the crossing time.
Tie order uses stable replay keys; equal timestamps do not establish a new pass.
An unpublished candidate before a later published window stops strictly before
that published start, even if its nominal end is later; validate this effective
bound when admitting match links.
No sync writes a numeric counter. Derive state in order: removed if removal time
exists; completed if publication time exists; otherwise expired only when `as_of_us`
is strictly greater than the inclusive end, else open. Expired is a display state,
not a barrier to late listening evidence.

Windows are **not append-only temporal versions**. Before publication rebuild the
affected unpublished windows from sorted eligible raw events, including previously
uncredited plays. Reuse the earliest compatible provisional row and its pinned list
when re-anchoring; newly split windows pin a reference under the selection rules below. Replace working
match links and delete redundant unpublished rows in the same write transaction.
No unbounded adjacent-gap chaining: plays at 0, 47 and 94 hours form `[0,48]` and
`[94,142]`. If 47/94 arrived first, late 0 changes the provisional partition. If a
window was already published, its bounds and credited prefix stay fixed. Immediate
publication deliberately does not promise the same history as if all future late
evidence had already been known.

Compute local grouping and publication under the same SQLite write lock after
revalidating any off-lock metadata input. Unpublished work is rebuilt from raw events;
no historical revision graph is needed. Publication atomically installs matches,
`published_at_us`, membership and listen with crossing as listening time.
A unique attempt reference prevents a duplicate listen. Each new attempt pins
the currently saved standard. A requested metadata refresh leaves existing
snapshots intact.

Tracklist JSON is ordered media with positions, titles and available recording
MBIDs/lengths/credits; preserve edition track title when it differs from recording
title. `(disc_position,track_position)` uniquely identifies a position within that
list. Application validation rejects empty/duplicate-position lists and verifies
matched positions, eligibility, album compatibility, time window and coverage.
Database checks/FKs enforce identity, uniqueness, ownership and one credited use
per event. Working links may move only during the transactional rebuild of unpublished windows. Late events can reevaluate expired unpublished windows. After
completion the repository rejects changing the snapshot, decision or match rows;
only setting `removed_at_us` on a published attempt is allowed. No generic sealing,
redaction permissions or historical-repair APIs are required. Profile purge deletes
children first in an authorized transaction.

Useful indexes: `song_events(user_id,listened_at_us)`,
`song_events(user_id,resolution_status,next_check_us)`,
`song_events(ingestion_source_id)`, `song_events(user_id,replay_key)`,
`album_attempts(user_id,album_id,window_start_us)`, `attempt_events(event_id)`,
`album_listens(user_id,listened_at_us)`, `recording_auto_mapping(next_check_us)`.
Enforce private-album ownership on all profile references. Resolved automatic
attempts require a shared MusicBrainz album and a usable reference release/list.

## Album identification and metadata refresh

Identify the **release group** (which album) before choosing a **release** (the
standard release supplying the completion tracklist). Reuse Albumary's
album-aware search, title/artist/variant matching and bounded MusicBrainz client.
Reuse ListenBrainz's submitted-song identification, recording mappings and cache
lifecycle. Its preferred release for a recording can suggest a candidate album.
Choose the standard independently of artwork, credit richness and attained
coverage.

The Phase 4 implementation composes Albumary's album-aware policy with the
upstream recording API contract rather than installing the ListenBrainz server.
At the pinned upstream revision, the internal matcher depends on PostgreSQL,
Typesense and Flask; the public batch endpoint's empty rows are inconclusive.
`ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN` enables optional positive recording lookup;
without it, independently verified MusicBrainz lookup remains available.
Provider input/response association, recording precedence, miss lifecycle and
public-only cache rules remain mandatory. See the
[implementation checkpoint](listening-data-model-implementation-plan.md#phase-4-implementation-checkpoint)
for the current module map and bounded-work limits.

### Selection order

1. **Use validated identity evidence first.** Check supplied release/group MBIDs
   and verify bounded MusicBrainz relationships for any Spotify album URL.
   Multiple releases can establish one group. Claims for different groups remain
   unresolved. Recording IDs supply song evidence.
2. **Fall back to album-aware text matching.** Check local candidates, then use
   fielded search, broader fallback and artist/title/type ranking. Prefer the
   complete title or an alias. If that yields no exact match, a recognized
   marketing suffix such as `(Deluxe)` can be removed for a second search.
   Preserve live, remix and rerecorded titles and all original source text.
   Fuzzy matches must meet the strongest shortlist gates. A text match requires
   a unique plausible group and a corroborating track. Within the winning text
   evidence tier, freshly verified plain Album and plain Single groups with the
   same canonical title, full credit and artist IDs resolve to the Album.
   Distinct Albums, unknown types and variants remain contenders; supplied and
   verified identities are unaffected. Compilation album artists can differ
   from individual track artists.
3. **Select the standard independently of coverage.** Use an applicable
   attempt's pinned reference or the group's saved standard. If neither is
   available, choose an official release with a complete, ordered audio
   tracklist. Skip clearly expanded releases and bundles that repeat the album
   across formats. Exclude video recordings and ambiguous packages such as an
   audio CD with a generic DVD. Explicit DVD-Audio and original multi-disc
   audio programs remain eligible. Browse every official
   summary before ranking. Compare release dates by the last possible calendar
   day of the supplied year or month, with unknown dates last. At equal endpoints
   prefer the more precise date, then ListenBrainz medium format priority,
   country and release MBID. This gives an original digital or vinyl issue
   precedence over a later CD reissue. Only the reported date is stored.
   Fetch candidates in that order until a full tracklist passes validation. An album with only identified expanded
   releases waits for a usable standard.
4. **Match an eligible standard position.** A reported disc and track number
   needs a uniquely verified source release and corroborating song evidence.
   Use a proved position on the same reference, a unique recording MBID, or
   an unambiguous track title with compatible artist and catalog duration.
   A number from a different release can help identify the source recording.
   Different non-null recording IDs can correspond only when source and standard
   are verified in the same group and their actual tracks have matching full
   titles, compatible credits, known catalog lengths within three seconds, and
   unique plausible counterparts in both lists. Alternate performance or edit
   qualifiers and medleys remain pending. Repeated positions need evidence that
   identifies a particular position. On the nine-track digital *American Idiot*,
   “Holiday / Boulevard of Broken Dreams” spans two of the 13 CD positions.
   A play of the pair stays pending against that CD, as does a play of one half
   against a pinned combined position. Neither case establishes a whole position.
   A corroborated source track with no plausible position on the standard
   resolves as a bonus with no coverage credit. Unknown or ambiguous tracks
   remain due for resolution. Apply the 90%/48-hour rule to the standard.

When strict source matching fails, a reported slot on a verified edition
can corroborate a featured credit, a remaster suffix, the live album title
with matching venue evidence, or a recurring solo/joint artist credit.
Require known compatible duration and the same recording at exactly one
eligible standard position. Never override an existing recording claim.
Without an identified source edition, a literal full-length cut also needs
the reported slot, matching artist, unique title and recording, no competing
exact match and a duration within one second. This local title inference
does not create a shared recording mapping. See the
[benchmark](matching-evaluation.md#track-identity-experiment).

A known group without a usable tracklist can be displayed but cannot establish
automatic completion. A known non-Album group remains in song history without
qualifying as an automatic album listen.

### Storage, reuse and lookup limits

`albums.release_mbid`/`tracklist_json` hold the shared standard. Attempts copy
those fields when created. Record the selected reference, any verified source
release ID, any matched position and the reason in event `resolution_json`.
Source and reference recording IDs remain separate evidence in that JSON;
correspondence does not assert recording identity or create a shared recording
mapping. Source track evidence is used during lookup. A verified provider cache entry may
retain a uniquely associated source release MBID. Text entries remain candidates
until accepted with current evidence. Only verified public associations can
populate shared provider caches.

Coalesce lookups by provider album ID or versioned text query and by release MBID.
Reuse saved references and caches. Bound candidate and fetch attempts, including
failed fetches. An unfinished reference browse keeps its next offset, seen
release IDs and candidate sort keys in event resolution JSON. Rejected full
releases are skipped when validation resumes. Truncated searches and unusable provider responses stay pending
when they cannot establish a match. Fetch outside write transactions and
revalidate inputs at commit. Requested refresh is the way to revisit a usable
stored standard.

For *In Rainbows*, tracks shared by the ordinary album and an expanded release
can fill the same standard positions. Verified expanded-release tracks outside
the standard remain available in song history without changing coverage.

Implementation starting points: [Albumary search and selection](../backend/app/services/metadata/listening_lookup.py),
[existing scoring](../backend/app/services/metadata/scoring.py),
[ListenBrainz recording lookup](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/mbid_mapping_writer/matcher.py#L205-L243)
and [preferred-release ordering](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/mbid_mapping/mapping/canonical_release.py#L34-L90).

### Association and refresh behavior

Store the current album association and explanation on each event. Compatible
events from different feeds or releases can form one attempt using the same
standard reference. A duplicate report keeps the original source evidence.
Shared text lookup returns candidates, and private overrides stay profile-scoped.

A requested or necessary fetch can update usable descriptive metadata and the
current reference on `albums`. A Spotify URL supplied for refresh must verify
the same release group. A successful refresh can change the standard for future
attempts. A refresh without a usable standard preserves the saved reference.
Existing snapshots and completed history remain intact. Full historical
recalculation/repair and immutable chains proving every former matching decision
are outside this initial design.

## Completion, repeat windows and owner removal

Only events matched to eligible standard positions can seed attempts or earn
coverage. Resolved bonus tracks remain in song history with no matched position.
At play time t, count distinct eligible positions in [t − 48 hours, t].
Only expired plays drop out. A repeat keeps its slot live for another 48 hours.
Working links retain the latest play per position for progress. At the first
crossing, seal the earliest surviving play per position. Use the integer 90%
threshold. Published attempts keep their original evidence. Ordinary rebuilds
can qualify previously unfinished history on affected albums. Before qualification, `1–8, 1, 2, 9` on a ten-position list qualifies;
restarts do not clear coverage. On first qualification, freeze the bounds and matches, publish the attempt,
and create the listen/membership with the derived crossing time. Keep unused trailing plays from automatically seeding an extra listen.
Repeated-title/recording positions need distinct plays and sufficient placement
evidence; one play cannot fill two positions.

Initial source admission adopts the upstream source-specific exclusion rules,
including incognito exclusion before durable retention and conditional short-skip
filtering; now-playing stays transient. A valid scrobble need not supply played
duration. Automatic album completion requires MusicBrainz primary type Album;
other accepted music events stay stored without being misclassified as album listens.
Manual album entries remain independent of automatic attempts unless the owner
explicitly links them; a failed lookup may retain private owner-entered album/date.

After publication a window owns its event-time prefix through crossing. Within
its nominal 48-hour interval, a later attempt may start only at a distinct,
confidently matched **first eligible position**, strictly after crossing. Trailing
plays before that restart cannot seed or carry into another attempt. After the
nominal end, any eligible matched song may open a new independent window. A
candidate cannot cross into an already published window's sealed prefix. This
initial repeat policy permits close ordered repeat listens while deliberately
not guessing an unanchored shuffle restart inside the original window. It does
not impose a blanket one-listen-per-48-hours cooldown. Repeated events with equal
timestamps stay on the same side of a crossing; tie ordering is not restart evidence.

No import-wide undo or contribution subtraction. Import receipts remain to explain
history; optional receipt hiding or artifact cleanup cannot delete song/listen
rows. Disconnecting a connection only stops future acquisition.

When removing an automatic listen, set `excluded_from_completion = 1` on its
contributing song events, set the published attempt's removal time and delete the listen
in one transaction. Keep original events and final attempt data. Reimported exact
events remain excluded; future distinct listening creates eligible new rows.
Album removal applies this to its listens before deleting the profile membership.
There are no standalone tombstones: raw-event deletion is not an initial feature.
A later erasure feature must decide whether removals survive deletion of those
rows. Profile purge deletes that profile's events, matches and other private data
child-first; shared catalog data can remain. No import undo is reintroduced.

## Relationships

```mermaid
erDiagram
    users ||--o{ song_events : owns
    submitted_metadata ||--o{ song_events : describes
    submitted_metadata ||--o| recording_auto_mapping : maps
    submitted_metadata ||--o{ recording_manual_mapping : maps
    users ||--o{ recording_manual_mapping : owns
    ingestion_sources ||--o{ song_events : first_origin
    users ||--o{ ingestion_sources : owns
    albums o|--o{ song_events : currently_resolves
    albums o|--o{ album_lookup_cache : verified_association
    users ||--o{ album_attempts : owns
    albums ||--o{ album_attempts : evaluated_album
    album_attempts ||--o{ attempt_events : matches
    song_events ||--o| attempt_events : credited_once
    album_attempts o|--o| album_listens : establishes
    user_albums ||--o{ album_listens : contains
    users ||--o{ user_albums : owns
    albums ||--o{ user_albums : identifies
```

`album_lookup_cache` stores typed shared identification results. A dedicated
recording metadata catalog is deferred: initial album browsing/completion already
obtains recording names, IDs and available credits from release metadata. No
independent recording-metadata consumer is required by this design. Automatic
and manual recording-ID mappings remain separate. Discs and positions live inside
JSON rather than as diagram entities. No edge represents duplicate-source support.

## Repository placement and recovery

Repository ownership follows the data lifecycle: `IngestionSourceRepository` decides
whether a source may acquire new events; `SongEventRepository` stages them and
keeps retained resolution work independent of acquisition state.
`AlbumAttemptRepository` owns working attempts and derived progress, while
`ListeningLibraryRepository` publishes automatic listens and owns membership,
manual history and removal. Publication and its evidence remain one atomic write.

Finite acquisition lives in `services/imports/`. Ongoing poll selection and
Spotify acquisition live in `services/tracking/`. Each concrete workflow
composes a reader or client, pure provider conversion, and the shared validated
play contract in `services/listening/plays.py`. `AcceptedPlay` validates at
construction and detaches original evidence. The common writer stages an
acquisition in a transaction chosen by each workflow. Metadata selection stays
in `services/metadata/` and library actions stay in `services/library/`.
Repositories own queries and SQLite locking. Workers open their own sessions.
[Backend service boundaries](backend.md#services)

Perform remote work outside write transactions. Under the write lock, compare
profile, ingestion-source incarnation, generation and expected checkpoint. Commit
new events, duplicate counts and acquisition checkpoint together. Pending events and unpublished windows are discoverable after restart.
Completion rebuilds current unpublished inputs under the write lock, then commits
match rows, publication time, listen and initial membership atomically. Rule version is code/config plus a string
on the attempt; no rule-generation table is needed. Preserve the repository's
[guarded checkpoint pattern](../backend/app/services/tracking/spotify.py).
Use the verified upstream mapping lifecycle and validate cleaned-key batch response
association before recording a miss; no local Postgres/Typesense stack is implied.

## Historical listens carried forward

Production is at Alembic revision `0001`; the full upgrade and data mapping still
follow the [implementation plan](listening-data-model-implementation-plan.md) and require rehearsal on a production backup.
Preserve existing album listens as `source = 'legacy'` with `attempt_id = NULL`.
This source value is the legacy flag; no additional boolean or table is needed.
Retain their IDs, owners, album associations and existing listen date/time, along
with library membership, ratings, notes and available import provenance. Legacy
marks how the record was carried forward, not its original acquisition provider.

Legacy listens appear in history and totals like other listens, but cannot claim
song-level coverage evidence. Do not manufacture events or attempts, apply the new
completion threshold retroactively, or discard a listen because its evidence is
missing. Any old raw plays migrated separately must not publish additional listens
for performances already represented by preserved history; the migration plan must
define that safeguard before backfill runs. New automatic listens require qualifying
attempts; owner-entered listens use `manual`, never `legacy`.

### Legacy dates, provenance and replay protection

At a planned low-activity deployment, archive old aggregate unfinished tracking
progress in the profile's internal migration receipt/archive and start the new
tracker fresh. Do not carry old counters/track-ID aggregates into attempts or invent
missing song timestamps. Completed listens remain unchanged. Notify users of the
one-time partial-progress reset; a quiet maintenance window reduces but cannot
eliminate its effect on albums started earlier. No temporary legacy tracking path
is required. Inspect the actual cutover snapshot rather than reuse old partial counts.

Preserve original listen date/source in `legacy_context_json`. Convert timezone-aware
timestamps exactly to integer UTC microseconds. For date-only history, keep the
calendar date authoritative for display and use UTC midnight only as a sortable
value; mark precision `date`, without claiming a known time/timezone. An invalid or
unexplained naive timestamp blocks conversion until explicitly mapped. Unknown
library addition dates remain null with a legacy origin, not migration-time fiction.

Create one internal `ingestion_sources` import/upload receipt per migrated profile
(`provider = 'albumary_legacy'`). It identifies the snapshot and migration time and
holds immutable, profile-scoped `receipt_json.legacy_guard` evidence: original listen
IDs, stable album IDs/known group IDs, original date precision, and previously
processed/duplicate candidate references. These are migration facts, not additional
source claims or fabricated plays. Hide internal receipts from ordinary provider
import lists; retain until profile purge, including after owner deletion of history.

Exclude admitted song events known to have contributed to old processed or duplicate
candidates. Coalesced duplicate reports inherit protection if any original row is
known to be processed, while retaining the first origin. Replayed raw items preserve
that exclusion through stable native replay keys and playback identity. Do not
reconstruct identity from mutable enrichment or substitute elapsed duration for
catalog duration. Where the old report was already enriched, label retained native
fields and historical enrichment separately; do not claim an untouched capture.

Before publishing a newly identified historical attempt, check the frozen guard
for that profile and plausible album identity. An aware legacy timestamp covers
plus/minus 48 hours because old timestamps may represent the start or end; a
date-only anchor includes the full possible calendar day across timezone offsets
before expanding by 48 hours. Treat any intersection conservatively. Known provider
album evidence or exact reported artist/title can identify a potential collision
when an old group is unknown; compare the anchor against both canonical names
and the credited events’ original submitted artist/release names (trimmed,
case-insensitive exact pairs). A known different group takes precedence over name
hints. Original names are comparison evidence only: the catalog and site retain
canonical MusicBrainz names. These hints cannot establish canonical album identity.
If the performance may already be represented, retain events with a
`resolution_json.legacy_overlap` conflict and no automatic retry/publication. This
can withhold a legitimate close repeat; it must not silently mark it as counted.
The existing explicit manual-listen flow remains available for an owner-intended
additional listen. Different albums/windows and profiles without legacy guards
remain eligible. Recheck the guard after metadata resolution, not only at raw import.
No global pre-cutover date ban, new review system or separate suppression table is added.

Old flattened tracklists remain display/credit metadata. They do not prove medium
positions: initialize new `tracklist_json` as null and fetch verified MusicBrainz
media lazily when a future attempt needs a list. Preserve available valid release
IDs; a missing ID is unresolved. Migration makes no network calls and does not
promote old text-cache entries into verified provider associations.

## Review checks

- Reimporting A or importing duplicate B leaves counted events, first origins,
  library membership and listens unchanged. B's summary records skipped duplicates.
- Each automatic listen can be traced through its credited events to
  imports/connections; albums and library memberships carry no source attribution.
- Eight matching plays produce one open attempt; the ninth inside the window
  completes it. A later independent window reuses catalog data and creates new
  events/attempt/listen. Compatible origins can jointly establish coverage.
- A lookup outage preserves events for later resolution. Contradictory evidence
  remains pending; exact duplicates cannot quietly replace original claims.
- Metadata refresh changes the album's current JSON only; open/completed attempts
  keep their own snapshot. Same MBID with changed content does not change history.
- Standard and deluxe reports share the saved standard reference and eligible
  positions. Verified bonus tracks earn zero coverage. Distinct release-group
  claims and ambiguous standard positions remain unresolved.
- Owner removal suppresses the same identifiable events on replay while later
  performances remain eligible. Duplicate imports cannot resurrect the removed
  listen. Profile purge and album removal respect foreign keys and user scoping.
- Legacy listens retain their identity, ownership, date/time and history/totals
  without attempts or fabricated song evidence. Migrated raw plays do not duplicate
  that history.

## Simplification summary

The original 29-table specification is now **11 tables plus one derived progress query**. These removals concern the proposed design, not live data.

| Removed tables | Replacement / tradeoff |
| --- | --- |
| `source_supports`, `upstream_msids` | First original report, IDs and origin on each event; no duplicate-report history or import undo. |
| `album_releases`, `tracklist_versions`, `tracklist_media`, `track_slots` | Current release/list JSON and per-attempt snapshot; no standalone edition catalog or relational list history. |
| `album_contexts`, `context_supports` | Event resolution fields; no versioned attribution graph. |
| `attempt_evaluations`, `evaluation_events`, `evaluation_supports`, `active_event_credits` | One attempt result and relational matched events; no historical evaluation swapping. |
| `event_suppressions`, `source_suppressions` | Exclusion flag on retained events; removal memory does not survive a future raw-event purge. |
| `completion_rule_state` | Code/config rule version on the attempt. |
| `recording_catalog` | Deferred; recording identification remains, independent recording metadata cache omitted. |
| `provider_album_cache` | Typed provider and text entries consolidated in `album_lookup_cache`. |
| `source_connections`, `import_sessions` | One typed `ingestion_sources` table; lifecycle and transport remain distinct, events have one origin FK. |

## Completed review decisions

Required-field validation, per-play wording, identity reuse versus event skipping,
listen-level origins, derived progress, revisable unpublished windows,
unified ingestion, retained-event exclusion, deferred recording catalog, typed album
cache consolidation, separate automatic/manual recording mappings and inherited
qualitative match types are all encoded above. No review-list item is waiting on
another design investigation. The standard reference selection and reuse rules
are encoded above. Schema and migration implementation are
complete for Phase 2. Phase 5 integrates the application with the target registry.

Runtime cache writes accept typed public candidate identities only (canonical group and optional release UUIDs), serialized by the repository. Migrated legacy candidate JSON has a different shape and is reverified by the matching workflow; reads do not automatically trust it. Native replay equality sorts object keys and distinguishes JSON booleans and numbers, including integer versus floating-point representations.
