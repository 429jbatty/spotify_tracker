# Listening data model implementation plan

The [design](listening-data-model-design.md) defines the behavior and constraints. The six phases build **one feature on this branch**, not six independently deployable releases. The app may be temporarily broken between phases. Do not maintain parallel legacy/new behavior, dual writes, compatibility adapters or extra tests solely to keep intermediate checkpoints runnable. Replace old paths directly as integration progresses.

Preserve existing production data through the migration, and release the completed migrations, API, import workers and tracking jobs together after rehearsal. Production remains untouched during development. Phase 5 replaces the temporary startup pin with the `0005` runtime. The application initializer and current Alembic environment acknowledge the supported frozen migration.

| Phase | Depends on | Result |
| --- | --- | --- |
| 1. Migration boundary | Verified backup and explicit route to `0004` | Reviewed crosswalk, exceptions and replay policy |
| 2. Persistence | Phase 1's schema-affecting decisions | Upgradeable target schema and repositories |
| 3. Ingestion | Target persistence | Three sources writing the same accepted-event contract |
| 4. Matching | Accepted events and metadata persistence | Verified album/reference selection and position evidence |
| 5. Completion and user flows | Ingestion and matching | One completion writer with existing API/UI workflows |
| 6. Rehearsal and deployment | All implementation and validation | Reconciled history and a tested cutover/recovery |

Detail each phase's tasks as it begins; keep decisions in the design and execution
status here. Read-only preflight can begin before the remaining migration exceptions
are resolved. Target schema implementation waits for those decisions.

## 1. Establish the migration and replay boundary

**Status: complete for the supplied snapshot.** Inventory, crosswalk, expected
fixtures and archive/reset disposition are agreed. Phase 2 implementation and
target-schema rehearsal results are recorded below.

### Evidence and reproducible checks

Use `one_time_scripts/_preflight_listening_migration.py` on a **frozen copy only**.
It opens SQLite read-only, emits a private per-row `crosswalk.jsonl` and
`exceptions.jsonl`, and checks a replay model. Production rows/credentials stay off
Git. Aggregate expected results and synthetic behavioral cases live in
`tests/fixtures/listening_migration/`; tests are in
`tests/test_listening_migration_preflight.py`.

```sh
python -m one_time_scripts._preflight_listening_migration \
  --database /path/to/frozen-copy.sqlite \
  --output-dir /path/to/new-private-audit-directory --frozen-copy
```

On the NUC, artifacts are under
`/mnt/proxmox-usb-backup/albumary-migration-rehearsal-20261203-021008/`:
`phase1-final-original/`, `phase1-final-0004/`, and
`phase1-replay-fixture-result.json`. Both inputs produce the same migration counts
and legacy-listen fingerprint, with no blocking row-mapping exceptions. The
provided December 3 snapshot is **unversioned**, not stamped `0001`; verify the
live database separately. Reconciliation built an exact frozen `0001` schema,
copied every baseline row, normalized two null tag values, and archived `app_state`.
The populated upgrade through `0004`, full integrity/FK checks and repeated startup
passed. Original backup and production were untouched.

| Existing revision | Verified effect |
| --- | --- |
| `0001` | Exact baseline schema is the reconciled test input; never blindly stamp a mismatched database. |
| `0002` | Adds unique immutable profile UUIDs; user IDs, ownership and dependents survive. |
| `0003` | Removes completed-marker partials; this snapshot has none, so all 88 unfinished rows survive this step. |
| `0004` | Retires password hashes/redundant owner index; restore requires the matched backup, not just code rollback. |

### Old-to-new crosswalk

| Snapshot records | Target and preservation rule |
| --- | --- |
| 8,741 `album_listens` | Preserve IDs/owner/album. `source=legacy`, null attempt. Preserve original source/date/precision in `legacy_context_json`; 8,731 aware timestamps convert exactly, ten date-only values retain their calendar display with UTC midnight used only for sorting. No fabricated attempts. |
| 2,989 `user_albums` | Preserve IDs, membership, tags/rating/notes, including 62 memberships without listens. Original added time/origin is not recorded: use null `added_at_us` and `{kind:legacy,migration_source_id:...}`. Do not infer provenance from the old `musicbrainz` source label. |
| 2,278 `albums` | Keep IDs: 2,276 valid unique shared groups and two unresolved albums, each owned by one profile. No merge/split is needed in this snapshot. Keep artwork/credits/display metadata; 122 have no release ID. Old flattened lists cannot prove medium positions (75 repeat positions): new completion JSON starts null and is fetched lazily when needed. No migration network calls. |
| Five completed Spotify import receipts | Preserve IDs and creation/completion times; map to `ingestion_sources` import/upload. Keep original summaries, logs, file evidence and duplicate-receipt links. Artifacts are already absent; do not pretend uploads can resume. |
| Three Spotify credential records | Keep credentials in protected storage and preserve sync-enabled/ownership flags. Allocate connection/poll sources with known account IDs. Old `last_checked` values are unbound hints: archive them; initialize the new polling boundary at quiesced cutover time and verify the provider account before committing acquisition. Historical imports remain unrestricted by this live-poll boundary. |
| 434,119 Spotify raw rows | Native payloads supply names/time and first receipt/file/row. Separate historical `_spotify_*` enrichment from native evidence. Apply the adopted incognito/conditional-short-skip exclusions, then stable original-item and playback dedupe. Planned result: 347,536 song events and 69,868 submitted identities with persistent random UUIDs; see replay fixture. First origin wins. Source-excluded rows remain diagnostic counts, not ordinary events. |
| 23,533 `imported_listening_events` | All are derived Spotify album candidates, despite having a representative `track` string. **Never ingest these as 23,533 extra songs.** Use their raw-ID links for protection/diagnostics; retain existing 14 reviews in typed receipt progress JSON and terminal candidate diagnostics in receipt JSON. Keep original IDs in namespaced `(source_id,legacy_candidate_id)` review references; never collide with new review IDs. All raw-ID links pass ownership checks. |
| 129,260 raw IDs referenced by old processed/duplicate candidates | Mark admitted canonical events excluded from completion, including references without a currently visible listen. After source filtering/dedupe, 122,172 canonical events are protected. This avoids resurrecting previously handled history. |
| 88 unfinished tracking rows | Archive and reset at a planned low-activity cutover; no temporary legacy tracking path. Preserve old aggregate rows in the profile's internal migration receipt/archive, never as fabricated events or attempts. At snapshot time, 55 were touched within 48 hours and 33 were stale; re-inventory the actual deployment snapshot. Completed listens remain unchanged. |
| Old metadata cache | Retain 7,674 positive entries as versioned text candidates requiring current verification; discard ten obsolete negative results from the active cache. No imported verified provider associations or recording mappings. |
| Other auth/app/artwork/credit data | Preserve existing IDs and dependencies, except the documented revision changes. Archive unbound legacy cursors and the extra `app_state` table. New internal migration receipts hold guard/provenance facts, not credentials. |

Schema exceptions are encoded in the design's [legacy rules](listening-data-model-design.md#legacy-dates-provenance-and-replay-protection):
legacy context on listens, nullable unknown legacy membership addition time, and a
legacy origin tag. No new physical table is needed. Allocate one internal migration
receipt per profile after the preserved import IDs, then the new connection IDs;
JSON references are validated against owner/source allocation before committing.

### Historical admission and replay

Store frozen guard facts in each profile's internal migration receipt. Include both
visible legacy listens and old processed/duplicate candidate anchors—even after a
later owner deletion. Metadata matching runs before the final guard check:

```text
source-excluded report                 -> no ordinary event
known processed old playback          -> retained event, excluded from completion
otherwise: retain and identify album  -> compare proposed window with frozen guard
plausible same album + intersecting window -> hold conflict, no automatic publication
unrelated album/window or new profile -> normal matching/completion
```

Use the design's explicit ±48-hour anchor bounds; expand date-only anchors for
unknown timezone. Source IDs, known album IDs/groups and reported context help find
a possible overlap, but do not turn hints into canonical identity. Unknown album
context cannot publish before resolution. Held ambiguity is terminal for automatic
retry, not a silent claim the play was counted; an owner can use the existing manual
listen flow. No general historical-review system or global pre-cutover ban is added.

The full-snapshot **mapping model** replays admitted items with a different receipt:
zero additional events, unchanged first origins, and 8,741 retained legacy listens.
It creates zero automatic listens/attempts. Synthetic cases check unrelated historical
albums, later performances, date precision and deleted-history guards. This is not
the actual persistence/matching test: phases 2–5 implement those rules and phase 6
replays them from a fresh original backup.

**Exit met:** freeze this crosswalk and expected fixtures as phase 2's starting
contract. Rerun preflight on the actual cutover snapshot; new
exceptions (including previously absent Last.fm data) require an explicit mapping,
not placeholders or silent loss. Any changed source filters or identity/replay rules
must update expected counts with an explained diff. The private row manifest, not a
public aggregate report, is the reconciliation evidence.

## 2. Implement target persistence

**Status: complete; independent review findings addressed.** Fresh creation, populated upgrades from `0001`–`0004`, rollback
tests and the full original-backup chain to `0005` passed. The latest NUC evidence is
`phase2/run-review-fixes-verified-20261204/report.json` under the rehearsal directory above;
it records hashes of every frozen migration source. No production upgrade occurred.

Implementation: opt-in revision `0005` and frozen `migrations/listening_v1/`;
target ORM registry `models/listening/`; source/event/attempt, catalog/library and
recording-mapping repositories. `listening_write` owns the SQLite lock/transaction.
The Phase 2 checkpoint pinned application startup to `0004`. Phase 5 uses
the target registry for startup and the current Alembic environment supports
ordinary upgrades through `0005`.

Existing migration tests retain their engine/rollback assertions against supported
`0004` or isolated synthetic revisions. New target tests exercise `0005` explicitly,
including ownership, source fences, immutable originals/snapshots, rollback,
concurrent publication, lazy caches, legacy guards and derived progress. The full
backend run passed: 493 tests, one skipped (`make test`).

The final full-data conversion preserves 2,278 albums, 2,989 memberships, 8,741
legacy listens and 7,794 logs; creates 347,536 song events, 69,868 submitted
identities and 18 sources; protects 122,172 canonical events from completion;
archives all 88 partials; and creates zero fabricated attempts/listens. Counts match
the Phase 1 fixture. Integrity/FK checks, retained-field fingerprints, repeated
explicit upgrade and refusal by the legacy application all pass. The `0004→0005`
step took about 293 seconds on the USB backup drive, excluding earlier reconciliation
and validation. One development failure also demonstrated rollback to intact `0004`.

Independent Sol High review follow-up (December 4): candidate receipts now require
matching owner/provider, and legacy skip/privacy flags are parsed explicitly. A
read-only check found neither issue in the supplied backup (zero receipt mismatches;
flags are booleans or absent). Both fixes stay local to conversion/preflight, with
no additional compatibility machinery. Backend validation passed 494 tests, one
skipped. The updated full-backup NUC rehearsal also passed with unchanged counts,
all 8,741 historical listens preserved, zero FK violations and matching source hashes.
Same-start automatic publication is fixed at the repository boundary: an existing
published start at or before the proposed start participates in the sealed-prefix
check. A regression reproduces two disjoint qualifying event sets at the same start
and confirms the second cannot publish, while manual entries remain allowed.
The legacy overlap check now uses credited events’ original submitted artist/release
pairs when an old group is unknown. Known group identities still take precedence;
profile/time bounds still apply. Tests confirm an overlapping reported-name match
holds publication while canonical catalog metadata stays unchanged. No additional
tables or migration changes were needed. Final backend validation passed: 498 tests,
one skipped.

Two independent boundary reviews support the implemented ownership split:
Library owns completed-history publication/removal; Attempt owns working windows,
credits and progress. Source owns acquisition eligibility; Event delegates that
check. Reconnection and retained due work remain independent of new-event admission.

Revision `0005` follows the approved crosswalk. Keep migrations deterministic with respect to historical facts and network-free. Copy and verify dependent rows before retiring old shapes. Separate optional metadata hydration and evidence backfills into bounded, resumable jobs. Preserve unrelated auth, artwork and credit infrastructure. Verify existing cascade paths after replacing receipt storage.

| Code location | Responsibility |
| --- | --- |
| `backend/app/database/migrations/versions/`, `backend/app/database/models/` | Add the eight new tables, rebuild the three existing shapes and register the models. Implement the design's typed checks, partial unique indexes, same-owner composite keys and private-album isolation. |
| `backend/app/database/repositories/` | Extend catalog/library reads and writes. Add focused source, event and attempt persistence modules. Keep SQLite locking, guarded checkpoint updates, publication and the bound `album_attempt_progress(as_of_us)` query here. |
| `backend/app/services/listening/` (phases 3–5) | Add provider-neutral workflow orchestration over the phase 2 repositories; I/O-free source adapters live in `listening/adapters/`; metadata selection remains in its existing package. |

Proposed file layout (new files; refine names while keeping these boundaries):

```text
backend/app/
  services/listening/        # workflow files added in phases 3–5
    entrypoints.py          # common workflow, called by existing feature entrypoints
    plays.py                # pure play validation and immutable evidence
    ingestion.py            # stage first-origin reports and source checkpoints
    identity.py             # adapted MessyBrainz equality/key behavior
    attempts.py             # affected-window grouping and position credits
    completion.py           # qualification and publication orchestration
  database/repositories/
    ingestion_source_repository.py
    song_event_repository.py
    album_attempt_repository.py  # pinned working attempts and derived progress
    listening_library_repository.py  # membership and atomic completed-history commands
one_time_scripts/
  _preflight_listening_migration.py  # read-only inventory and reconciliation
tests/
  test_listening_migrations.py
  test_listening_ingestion.py
  test_listening_completion.py
```

Extend existing catalog/library and metadata modules rather than duplicating them.
Alembic revisions keep frozen schema/data transformations independent of future
service or model implementations.

**Exit met:** fresh databases and populated upgrades reach the target contract;
ownership/negative writes, immutability, same-name album IDs, same-time distinct
listens, failure rollback and idempotence are covered. This is persistence readiness,
not a deployable end-to-end application: phases 3–5 still wire workflows/API/UI.

## 3. Route the three acquisition paths through one contract

**Status: implemented on the target schema.** The three public acquisition
paths write first-origin song events. The Phase 5 checkpoint below records the
integration with matching and completion.

The manual Spotify route uses `SpotifyPoll` through `sync_owned_spotify`.
The generic scheduler in `services/tracking/entrypoints.py` selects exact
connected poll targets and returns one outcome per source. The finite worker
dispatches `SpotifyZipImport` and `LastfmImport` from fresh factories keyed by
kind, provider and transport. Each workflow selects its own checkpoint
transaction and calls `stage_acquisition`. An acquired ZIP resumes through
idempotent artifact cleanup. `ZipBatchPreparer` checks prior evidence and uses a
bounded per-run catalog cache for required name hydration. Pending resolution
remains discoverable from the first-origin event after restart.

Pure parsers produce a `PlayCandidate` or bounded `SkippedPlay`. A ZIP item
first produces `ParsedZipPlay` so required name hydration can finish before
validation. The shared `validate_play` function constructs `AcceptedPlay`
with detached original and hydration evidence. `RecheckOriginal` requests a
write-time replay check. The repository still verifies the original and a
vanished row forces ZIP batch re-preparation before retry.
[Accepted-event contract](listening-data-model-design.md#accepted-event-validation-contract) Distinguish identity reuse at another time from a duplicate playback. Diagnose conflicting keys and malformed inputs. Under the write lock recheck owner, source incarnation, generation and checkpoint, then commit first-origin events, skip counts and acquisition progress together. Pending resolution must remain discoverable after a cursor advances or a receipt finishes.

Resolve current acquisition work promptly; the large migrated pending-event backlog
must not force new plays to wait for an oldest-first global drain. Keep recovery
bounded and respect per-event miss backoff while wiring the existing worker.

For Last.fm's current all-pages-in-memory fetch, use **one atomic raw-acquisition
commit**. Fetch and validate remotely before the write transaction; insert all
accepted raw events and set `progress_json.phase = 'acquired'` together. Staging
batches are allowed, but storage-progress callbacks must not commit partial raw
rows. Before commit, a crash rolls back the acquisition; after commit, resume from
the receipt's persisted unprocessed events, not only newly inserted rows. Overall
import status is not proof of acquisition completion. Use incremental bounds only
from trusted completed acquisition, overlap the boundary second and deduplicate
instead of adding a second and potentially skipping reports. Measure SQLite lock
duration on a representative large history. Saved-range replay, page checkpoints
and interval ledgers are not required for this MVP fix.

The completed pipeline has two durable checkpoints:

```text
capture + validate/hydrate source items                 # remote work outside locks
transaction: verify source state; insert/skip events; advance cursor
resolve pending album/recording evidence + fetch lists # remote work outside locks
transaction: revalidate inputs; save resolution; rebuild eligible windows
             publish qualifying listens + initial origin atomically
```

A crash between checkpoints leaves durable pending events for recovery. During
phases 3–4, exercise those stages without publishing listens; phase 5 installs the
single completion writer. Never enable both old and new derivation for one source.

**Exit:** replay an archive, overlapping Last.fm fetches and a stale Spotify worker against the same profile. Interrupt Last.fm during raw insertion and immediately after its acquisition commit; verify no skipped older rows and successful processing of already persisted events. Check same-second distinct plays, immutable first origins, bounded diagnostics, retry after interruption and isolation across profiles. Exercise the new writer through each real entry point in integration fixtures, with external calls mocked and legacy completion disabled.

### Implementation and validation

The application adapts these behaviors from ListenBrainz server commit
`15fb4f9c5612298d56731539d34d098b1e76a917` (GPL version 2):

- Trim the required title and artist credit and treat blank optional release
  names as absent at admission. Keep the five-field submitted identity key
  unchanged. Adopt the UTC minimum of October 1, 2002, one-hour future skew,
  and the upstream 24-day catalog-duration ceiling. Native Spotify archive
  elapsed milliseconds allow zero and remain source evidence.
  [Upstream validator](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/webserver/views/api_tools.py#L162-L389)
- Extract Spotify poll track artists, title, position, catalog duration and
  album hints from the track. Preserve the reported timestamp precision.
  [Upstream poll adapter](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/listens_importer/spotify.py#L28-L113)
- Apply ZIP incognito, conditional short-skip and music-track URI checks before
  durability. Reuse the provider reason codes and the batch lookup pattern when
  required names are missing. Albumary retains its existing streaming and ZIP
  safety checks, basic-history UTC-minute convention, and native names whenever
  they are usable. Catalog lookup only fills missing required names.
  [Upstream ZIP adapter](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/background/listens_importer/spotify.py)
- Extract Last.fm scrobble time and native names, labeling supplied Last.fm MBIDs.
  Keep now-playing transient and fetch the boundary second again.
  [Upstream Last.fm adapter](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/listenbrainz/listens_importer/lastfm.py#L29-L91)

The application implements these rules in its existing Python and SQLAlchemy
stack. The upstream adapters rely on Flask, ListenBrainz service/cache objects
and PostgreSQL, and its validator is coupled to ListenBrainz request/error types.
The implementation uses local adapter code and does not ship upstream modules.
[Upstream license](https://github.com/metabrainz/listenbrainz-server/blob/15fb4f9c5612298d56731539d34d098b1e76a917/LICENSE)

Spotify's documented account and recent-play endpoints support the poll path.
The several-tracks catalog endpoint used only for required ZIP hydration is
deprecated and unavailable to some Development Mode clients. Receipts awaiting
that dependency retain the artifact and checkpoint. Archives carrying valid
native names do not require catalog access.
[Spotify Development Mode migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide)
· [Spotify recent plays](https://developer.spotify.com/documentation/web-api/reference/get-recently-played)

The acquisition package shrank from 22 Python files to eight, including the
package marker. The retired candidate engine, Spotify-denominator completion,
review/diagnostic handlers and old import repositories were removed. Phase 5
restores actionable review from retained events and receipt data.
The retained Spotify archive parser and credentials support the new acquisition
entry points. Last.fm transport lives in `clients/lastfm.py`; I/O-free provider
conversions live in `services/listening/adapters/`. Repositories own SQLite-sized
statement chunks inside the transaction chosen by the acquisition workflow.

The target-schema integration suite covers the actual HTTP routes, worker
dispatch and scheduled poll service with mocked providers. It exercises
same-second plays, archive replays without re-hydration, cross-source dedupe,
first-origin and profile isolation, failed provider fetches, stale polling
workers, and Last.fm interruptions on both sides of its acquisition commit.

Import diagnostics accumulate across batches within one receipt. A Spotify
connection checkpoint reports the counts for its latest committed poll.

The composed implementation passes 104 network-blocked focused tests.
The network-blocked full backend run recorded 381 passes, one failure, eight
errors and one skip across 391 tests. The failing tests match the
pre-composition run and exercise full-app startup and Spotify routes on
`0004` fixtures, including an album action that seeds history through the
former Spotify completion path.
Full app validation depends on the phase 5 cutover to `0005` and migration
of the remaining API, review and completion flows.

A file-backed SQLite fixture acquired 50,000 Last.fm scrobbles with 10,000
distinct song identities (five plays per identity). The all-rows acquisition
transaction took 5.0 seconds including commit on the development machine with
the composed Last.fm worker. The earlier per-item database implementation
took 57.9 seconds for that write. The measurement wraps
`listening_write` around the real worker's raw storage step with a mocked fetch.
Provider time and validation before the lock are outside the measurement.

Repository contract: all event insertion uses the bounded batch writer. ZIP
preflight owns an idle-session short read and returns hints only. Shared cache
writes accept typed public identities; Phase 4 must verify migrated legacy cache
JSON before using it instead of assuming the new runtime shape.

## 4. Resolve recordings, albums and standard track positions

Use the design's [selection order](listening-data-model-design.md#selection-order).
Verify the release group and use its standard MusicBrainz tracklist for all
source editions. Match standard and deluxe plays to eligible disc/track positions
and resolve verified bonus tracks without assigning a position. Keep recording
mapping precedence and miss backoff separate from album identification. Verify
upstream batch responses and distinguish complete misses from unavailable or
truncated evidence.

Reuse local references and typed provider/text caches. Bound candidate and fetch attempts, fetch outside transactions and revalidate at commit. Keep private corrections profile-scoped. Extend the existing scheduled job with a bounded due-work pass independent of Spotify credentials, connection state and receipt status; select unresolved events by status and `next_check_us`. Save resolution, affected-window rebuild and publication atomically after rechecking inputs. A crash before commit leaves work due; resolved trailing plays do not retry indefinitely. Requested refresh remains explicit, with no continuous metadata checking.

**Exit:** fixture lookups cover different-group conflicts, compilations, repeated recordings, shared standard coverage, bonus tracks, transient failures and cache reuse across profiles without private leakage. Exercise a completed Last.fm import without Spotify through a metadata outage, restart and successful retry, including a crash before publication and late evidence for an expired unpublished attempt. A requested refresh can change future defaults while earlier snapshots remain byte-for-byte stable.

### Phase 4 implementation checkpoint

Implemented in `listening/resolution.py` and `resolution_inputs.py`, composed
with `metadata/listening_lookup.py`, `recording_lookup.py`, `reference.py`,
`refresh.py`, and the MusicBrainz/optional ListenBrainz clients.

- All three sources invoke matching after their raw checkpoint. Scheduled due
  work runs without a Spotify connection and prioritizes new acquisition IDs.
- Short read snapshots → off-lock provider work → locked input/dependency
  revalidation. Strongly retained ORM objects are reloaded before validation.
  Album-derived recording evidence stays attached to its own plan's fences.
- Group identification precedes selection of the standard reference and
  track-position matching. Full titles and aliases take priority over marketing
  suffix normalization. Same-group release IDs can support matches on the
  standard, and corroborated bonus tracks resolve without credit. Ambiguous
  positions remain pending. Late events reuse the profile's pinned standard
  after a refresh.
- Per pass: 100 due events, 24 MusicBrainz calls including failures, optional one
  ListenBrainz batch of 50 public music-text queries. Up to six new standard
  reference candidates per event. Unresolved scans retain compact candidate sort keys, browse offsets and rejected IDs
  for continuation; a complete browse precedes selection. Date precedes the
  published ListenBrainz format priority; partial dates compare at their latest
  possible day. Combined/split tracks remain pending in both directions.
  Empty optional LB responses do not create negative mappings. Its internal
  server matcher is infrastructure-dependent; the ordinary MB fallback needs
  no new token or service.
- Explicit same-group refresh preserves history, profile data, usable omitted
  fields and existing snapshots. No continuous metadata checking or album merge.

**Phase boundary:** `prepare_resolution_batch` / `apply_resolution_batch` save
matched evidence and return affected `(user_id, album_id)` pairs. Phase 5 must
rebuild and publish them in the *same* caller-owned `listening_write`, then switch
remaining library/API consumers and startup to `0005`. This checkpoint does not
publish completed listens or make the whole application ready for deployment.

**Validation:** The latest focused resolution and provider-boundary suite passes
58 tests with outbound networking blocked. The full `make test` run exercises
448 tests with 2 failures, 33 error reports and 1 skip; all 35 named failures and
errors match the existing baseline. They exercise old-schema startup/API paths
and legacy refresh/operator fixtures that still expect the replaced refresh
helper, old schema or album merging; convert them with Phase 5. Target-schema
refresh tests cover history/feedback preservation, failed lookups,
ownership/reference changes and pinned snapshots. Independent Sol and Astra
reviews informed the final matching and reference-selection rules; the parent
reviewed the implementations and verified the real-data walkthrough. Combined
track coverage remains explicitly deferred, with no partial or bonus credit.

### Real-data review findings

The code-generated walkthrough now replays actual Spotify export and live-poll
reports plus captured MusicBrainz HTTP responses. It exposes these matching
outcomes without manufacturing successful examples:

- *American Idiot* matches a plain Album and Single by Green Day. Confirmed
  matching canonical identity now selects the Album; the title track matches
  position 1 on the real standard release. *Shoplifter* remains pending because
  the export provides no release identity and its track is not corroborated.
  Four paired tracks on the nine-track digital edition span eight CD positions.
  Split/combined coverage is deferred because each event credits one whole
  position. These plays stay pending against the incompatible reference.
- *Electric Relaxation* matches track 8 of the original 14-track US CD by
  recording MBID. The previously selected 15-track vinyl can still be pinned
  on an older attempt. There the verified correspondence uses disc 2, track 1
  while retaining the different source and reference recording IDs.

Last.fm capture was blocked by the configured key's provider-side Pro requirement.

## 5. Publish completion and convert existing user flows

**Status: complete on the development branch.** Runtime integration, focused
review and local validation passed. Production rehearsal and deployment belong
to Phase 6.

`services/listening/completion.py` implements the
[window and removal rules](listening-data-model-design.md#completion-repeat-windows-and-owner-removal).
Live Spotify polling, Spotify ZIP imports, Last.fm imports and the scheduled
due-event pass use the same caller-owned `listening_write` to apply revalidated
resolution, rebuild affected unpublished windows and publish qualifying history.
The shared pure `backend/app/listening_rules.py` owns runtime coverage, window
and repeat policy. The attempt repository queries eligible evidence and derived
coverage. The library repository validates persisted publication invariants and seals the credited prefix and creates its listen and first
membership origin in that transaction. Published and removed attempts retain
their evidence. Late evidence can update expired unpublished windows. Normal
owner progress reads only current windows.

Resolution chooses the earliest compatible pinned attempt when windows
overlap. Saved position evidence identifies the exact reference snapshot so a
MusicBrainz correction under the same release MBID cannot reuse a stale slot.
The migration replay guard considers credited events' original Spotify album
IDs and submitted names. A held import prefix remains actionable in receipt review.
A later first-position restart can still qualify when its own evidence clears
the guard.

The API, worker and operator paths use one `0005` registry. Profile state and
export keep their dictionary shape with album ID keys. Recent references and
operator targets use those IDs. History entries carry listen IDs and precision.
Owners can edit manual and legacy dates, with original legacy provenance
retained. Automatic timestamps stay fixed to their qualifying crossings.
Removal by listen ID suppresses its automatic evidence and seals the removal.
Membership changes and profile purge preserve other owners and shared catalog
identity. Unresolved private albums appear in owner views and exports.

Import history derives pending work, conflicts and published contribution from
retained evidence. Receipt review exposes current conflicts and actionable
migrated candidates under scoped IDs with original dates and diagnostics.
Dismissal retains the original report and any sealed history. Receipt artifact
cleanup and Spotify disconnect preserve listening data.

Removed the conditional merge UI, timestamp-addressed listen mutations,
aggregate tracking reads, old catalog and library persistence, the former
metadata selector and its unused provider wrappers and edition-scoring helpers,
and merge/remediation commands that used the retired model.
Merge requests receive a conflict at the API and repository boundaries. A
metadata edit or refresh that would reuse another album identity fails without
moving history. Exact selection for maintenance uses album IDs, with ambiguity
reported for name searches.

### Validation

- Network-blocked `make test` passed all 382 backend tests. Coverage includes
  inclusive 48-hour windows, integer 90-percent qualification, mixed sources,
  reanchoring, competing pinned references, corrected tracklists, replay,
  atomic resolution/publication rollback and concurrent publication. Additional
  cases exercise trailing plays, close restarts, late completion, window splitting
  and exact threshold/end boundaries.
- Frontend tests passed all 110 cases. Build and lint passed. The build
  reported the existing chunk-size advisory. API and frontend coverage exercises
  same-name albums, duplicate listen dates, historical date precision, scoped
  review, owner actions and private visibility.
- A fresh temporary database passed ordinary `alembic upgrade head`, repeated
  upgrade, `alembic check` and SQLite integrity and foreign-key checks. Populated
  upgrade and rollback are covered by the migration fixtures.
- The local walkthrough regenerated six examples and 31 steps from retained
  captures with zero live MusicBrainz requests. Its private output remains in
  the local review directory.

The suite dropped retired fallback resolver, merge, globally unique display
key and aggregate-table scenarios. Their retained business coverage moved to
the current source workflows, pinned-reference and completion tests, ID-scoped
library and refresh tests, review fixtures, and schema/migration coverage.
Artwork, contributor, public activity, authorization and logging tests now
use the current registry. The obsolete Spotify URL fallback logging test was
removed with that unused SDK wrapper; current provider-failure and retry-log
coverage remains.

## 6. Rehearse the complete feature and prepare deployment

**Status: complete; deployed December 7, 2026.** Production is on reviewed commit
`8dccdbe`, schema `0005`, checkpoint `resumed`. The one-time cutover must not be
repeated. Routine updates follow [deployment guidance](deployment.md#updates).

### Production cutover result

The live unversioned database matched the rehearsed layout. Independent row
fingerprints approved adoption of a fresh frozen copy into exact `0001`, allowing
only the two known null-tag normalizations and archiving the legacy app-state row.
A second independent gate verified the actual `0004` baseline against `0005`:
8,750 completed listens, 2,990 memberships, 2,278 albums and all 10 profile UUIDs
survived; 347,536 canonical song events were retained, 122,172 protected from
completion. The 60 incomplete old progress rows were archived/reset as approved.
Integrity and foreign-key checks passed. All 7,724 media files were restored and
matched by SHA-256. Public API/assets and browser history checks passed; API and
tracking timer resumed. Downtime was approximately 27 minutes.

CT105's primary disk was expanded from 16 to 32 GiB with user approval. The old
checkout's directory ownership was repaired after preserving partial checkout
state. Bash was used for the non-executable script, and public build permissions
were repaired without changing private file permissions. The follow-up hardens
those two script behaviors. No database/model changes were required.

Complete private recovery artifacts, checksums, status and independent gate
reports: `/mnt/proxmox-usb-backup/albumary-cutover-20261207/` on the NUC.
Earlier rehearsal limits below describe evidence available at those dates;
production verification supersedes their incomplete media/cutover checks.

### December 6 isolated rehearsal

A private NUC workspace used the December 3 backup and the owner's ZIP; no
production service, copied credential, poller or startup recovery was activated.
The original unversioned backup was reconciled through `0001` and `0004` to
`0005` in a disposable copy. Same-run preservation assertions, SQLite integrity
and foreign-key checks passed. An incorrectly shaped expected-results input
caused a later `KeyError`; corrected fixture counts and two initializations
passed separately. The pre-import snapshot had 8,741 legacy listens, 2,989
memberships, 2,278 albums and 347,536 migrated Spotify events, of which 122,172
were protected from completion. Migration conversion took 307 seconds.

The full ZIP contained 163,717 audio rows. Initial replays found 135,212
duplicates, 28,472 source skips and 33 false conflicts caused by auxiliary
Spotify fields differing on otherwise matching source reports. After correcting
replay comparison, the original ZIP replayed as 135,245 duplicates and 28,472
skips, with no new plays or failures; a separate fresh sandbox import of 66
unchanged real rows from the 33 conflicting pairs produced 33 accepted and 33
duplicate plays. The first fresh sandbox full-ZIP import, before the correction,
accepted 134,488 plays; the later corrected full replay added none. Each replay
took approximately 24–26 seconds; the fresh import took 249 seconds. The
migration directory peaked above 4.2 GiB, and the pre-import snapshot was 2.1 GB.

For the migrated profile, eight real In Rainbows plays matched eight distinct
positions and remained a partial against a ten-position reference and 90%
threshold. A Donuts sample stayed pending after provider errors. The initial
bounded pass used three retained real MusicBrainz HTTP captures and 24 live
MusicBrainz requests (16 HTTP 200, eight HTTP 503); it made no Spotify or
ListenBrainz requests. In a separate sandbox profile, ten unchanged real ZIP
plays matched ten positions using shared metadata verified by those captures;
nine credits produced a listen at the ninth play. Service-level owner history
and receipt reads, manual date editing, automatic-listen removal and replay
without resurrection passed. Automatic listen date editing was rejected under
the recorded-completion-time policy. These checks did not exercise the UI.
An SQLite backup restored the pre-import snapshot in 85 seconds, reopened at
`0005` with matching baseline counts and an identical file checksum. The full
integrity and foreign-key checks were performed on the migrated source before
the snapshot, not repeated on the restored file.

A separate fresh profile imported the exact ZIP with resolution deferred. Its
SHA-256 matches Jacob's completed historical Spotify import receipt. That receipt
records 4,337 processed listens; 4,332 across 1,192 albums remain saved with the
same album ID and timestamp. The 2,796 saved listens on albums labeled
`spotify_import` are a different, album-level cohort that includes later listens.

A capture-only comparison processed all 383 accepted In Rainbows events: 381
resolved and two remain pending. It published 27 listens against 26 saved receipt
listens for the same MusicBrainz release group. All 26 pair on the same UTC day;
new crossings occur 0.08–1.48 hours earlier. The additional listen and its nearby
counterpart each credit nine distinct positions using disjoint events; both start
at position one, with the second starting 17.92 hours after the first crossing.
This repeat is supported by the new rules; the old importer's reason for saving
one is not established. Neither pending event is within 48 hours of these two
attempts. Date proximity is descriptive, not proof of identical timestamp semantics.
Two further album histories had 11 saved receipt listens but insufficient resolved
metadata to compare: 60 of 101 events remained pending in one, and all 218 in the
other. These are unresolved, not missing listens. No new live requests were made;
the previous 24-request total is unchanged. Private per-event evidence and
comparison reports remain in the NUC rehearsal workspace. This bounded pilot does
not resolve the full backlog or establish a full-history comparison.

### December 7 operational checks

On a separate disposable copy, actual application startup with recovery disabled
left a queued real one-row Spotify ZIP receipt untouched; enabled startup ran
the real worker and accepted the row. Provider connections from the API process
were blocked. Authenticated API checks covered health, owner history, import
progress and review, and manual listen add, edit and removal. A bounded browser
smoke rendered the public profile and dated history using the isolated API;
missing local artwork caused 404s and a development-server font restriction
remained. Browser outbound artwork requests were not independently blocked or
verified.

The restored `0005` database opened with matching baseline counts and the
restored application archive passed health; all 420 archived code files matched
the archive. One current cached artwork file referenced by the snapshot was
copied read-only, matched its source checksum and was served by the restored app.
The full artwork cache and its correspondence to the backup date were not
verified. A matching database, code and complete artwork backup remains a
cutover prerequisite.

Five isolated, unprivileged checkpoint tests passed on the NUC. They exercised
actual migration and reconciliation of a small populated fixture, refusal of
missing or changed checkpoint evidence, and fake-service verify/resume behavior
including health before timer startup. A separate unprivileged run exercised the
actual deployment script end to end with a small populated fixture and fake
service and setup commands: bare deploy was blocked before the checkpoint,
prepare and verify left services stopped, a modified database blocked resume,
and successful resume checked health before starting the timer. The populated
original-backup migration above is separate evidence. No host service commands
were run. Python 3.13 emitted SQLite connection ResourceWarnings during the
checkpoint tests.

Private aggregate reports, input hashes, selected-row provenance and the
pre-import snapshot are under
`/mnt/proxmox-usb-backup/albumary-phase6-rehearsal-20261206/` on the NUC.
The full backlog was not resolved and a real legacy-overlap conflict was not
observed. The later production cutover verified full artwork restoration. Public and direct
write ingress were gated through migration and verification, then restored.

| Step | Work | Required evidence |
| --- | --- | --- |
| 1. Inventory and isolate | Locate the ZIP and verified backup; inspect sizes and free space to choose Mac or NUC. Preserve originals, copy inputs, and disable copied credentials, schedulers and startup import recovery before launching the app. | Input checksums, schema revision, baseline counts and dates by profile, sufficient working space. |
| 2. Rehearse migration | Run preflight and upgrade the backup copy from its actual revision to head; rerun initialization. | Preserved completed history, membership, date precision and reviews; archived/reset partials; integrity check `ok`, no foreign-key errors. |
| 3. Process real song history | Import the ZIP through the normal application workflow into the migrated copy. Keep account polling disabled. Use retained MusicBrainz captures where applicable and paced read-only MusicBrainz requests for missing metadata; record which were used. | Accepted, duplicate, skipped, pending and conflict counts; completion counts; runtime, disk growth and failures. Pending metadata must not lose accepted plays. |
| 4. Inspect and replay | Trace representative real album windows from raw events through matching, credited tracks and publication. Include legacy-overlap conflicts and new completions where the data permits. Reimport the same ZIP after the first pass has settled. | Expected qualification and timestamps, no duplicate plays or completed history from replay, removal remains final. Record scenarios absent from the real input; retain automated coverage for them. |
| 5. Verify app and recovery | Exercise owner history, progress, import review, date edits and removal on the disposable copy. Rehearse queued-import startup gating and restore matching backup/code/artifacts. | Usable application reads/actions, reconciliation report, measured restoration time and deployment go/no-go. |

Follow the [deployment procedure](deployment.md). Record input identifiers,
commands, results, runtime, temporary disk needs and exceptions in the rehearsal
report. Snapshot the migrated copy before ZIP ingestion so migration preservation
and import effects can be compared separately. Fix demonstrated failures and rerun
the affected stages before marking this phase complete.

At deployment, quiesce API, timer, running worker, imports, artwork maintenance and
standalone writers; gate public and direct write ingress. Take and verify a fresh
SQLite backup with matching code and recoverable artifacts. Repeat preflight on the
frozen data. Add an explicit reconciliation stop to deployment: migrate and reconcile before any API starts. Exercise representative reads on a
private copy with startup import recovery disabled, then explicitly resume the
verified target and check health before reopening ingress. Test this gate with a queued import.
Run allowed backfills in bounded batches and reconcile counts after retry.

Schedule the cutover for a low-activity maintenance window and give a short notice
that incomplete album progress will restart. Inspect recent partials on the fresh
snapshot before proceeding; a quiet window reduces disruption but does not preserve
progress from earlier in the 48-hour period. Archive/reset all old aggregate
partials, retain completed history and begin new tracking at the cutover boundary.
No date/time has been scheduled by this plan.

Before reopening writes, rehearse restoration of the matching database, code and
artifacts. On failure keep writers stopped and retain the failed database for
diagnosis. The first newly accepted write that cannot be reliably replayed ends
lossless snapshot rollback; after that, forward-fix or reconcile new writes before
restoring. A checkout or Alembic downgrade alone cannot recover discarded data.
