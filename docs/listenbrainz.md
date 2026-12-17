# Guided ListenBrainz sync

Connect Spotify in ListenBrainz first. An Albumary profile owner can then
verify a ListenBrainz user token through the owner API. Albumary retains the
verified username and discards the proof. Scheduled and manual sync read public
history by that username. Resetting the ListenBrainz token leaves sync active.
Disconnect the account in Albumary to stop polling.

## Profile tools

The owner-only profile tools menu offers **Connect Spotify via ListenBrainz**
beside the existing Spotify and import actions. Setup links to ListenBrainz and
asks owners to enable Spotify's **Record listening history**, then verify a user
token. The token stays in temporary dialog state and clears on close, success,
or a profile/owner change. Connected accounts show their username and can be
disconnected; missing accounts can be verified again through the same dialog.
After verification, the menu shows whether a Spotify play has arrived and
the playback time of the latest accepted play for this connection. The last
successful check can be more recent than the last play. **Sync ListenBrainz now**
checks for new history and refreshes connection status and the library.
A successful sync can return zero new plays. Scheduled checks continue.

Spotify and ListenBrainz share one profile-owned connection hook and menu
interface, with provider-specific setup and capabilities. Spotify status preloads
for the existing onboarding action; ListenBrainz status first loads when tools
open. Menu opens revalidate statuses older than 60 seconds without polling.
Failed status reads remain unavailable rather than implying disconnection.
Lost mutation responses trigger a status check, never automatic token resubmission.
The frontend plan was reviewed by Astra for state safety and proportionate reuse.

## Owner API

Use the existing Albumary session bearer on each route under
`/api/users/{user_slug}/listenbrainz`.

| Method and path | Contract |
| --- | --- |
| `POST /connect` | Accepts JSON with a string `token` and returns status for the verified username. An invalid proof returns 400. |
| `GET /status` | Returns the active username, activation and coverage times, last attempted and successful checks, latest retained first-origin playback time, acquisition counts, any error and retry time, and whether catch-up remains. All times use UTC. |
| `POST /sync` | Commits one bounded acquisition, then runs one shared metadata resolution pass. Returns acquisition counts, metadata event counts and catch-up status. |
| `DELETE` | Returns 204 and stops acquisition. Retained plays can still resolve and publish. Repeated disconnects have the same outcome. |

An active account's activation time is the first whole UTC second at or after
connection. That second is included. Re-verifying the active username preserves
coverage. Explicit reconnect and switching usernames open a fresh active period.
A disconnect with no active account leaves an initial proof already in progress
eligible to finish. Competing or stale commits return 409. A history 404 also
returns 409 and pauses polling until the account is verified again.

An upstream 429 or a local pacing refusal before the first successful page returns
429 with `Retry-After`. A local pacing deferral after successful pages commits
the proved prefix and returns 200 with its counts, `last_error=rate_limited`
and `retry_at`. If the same pass also hit a saturated second, it reports
`incomplete_history` with the retry time. An upstream request failure leaves
previously committed coverage intact. A malformed response returns 502.
Temporary transport or provider failures return 503. A successful empty result
shows that Albumary checked public history. Spotify collection health is unknown
in that case.

## Acquisition and matching

The first version admits listens with `track_metadata.additional_info.music_service`
equal to `spotify.com`. Other and unknown service origins count as
`source_filtered`. Spotify-looking IDs alone do not establish origin. Native
Spotify IDs, positions and track duration inform Albumary's existing resolver.
Returned `mbid_mapping` is retained as inferred evidence beside the submitted
report. Albumary verifies a song's actual album against the shared reference.

Each pass allows up to four history pages of at most 1,000 rows. The page-start
budget is 16 seconds, with separate connect and read timeouts for in-flight
requests. Overlap gets at most one page. If it cannot start within the forward
pass's time or request quota, the next pass gives it the first slot. Albumary
uses exclusive `min_ts`, clips locally at the fixed upper second, and advances only through
completely fetched seconds. A full page ending on a tied second triggers a
re-read of that second. A full page all at one second is ambiguous and yields
`incomplete_history` without crossing it. This also applies when exactly 1,000
listens exist in one second. Later polls resume from the last proved boundary.
A rotating 72-hour overlap, clamped to activation, picks up recent late arrivals.
Older corrections and upstream deletions are outside the acquisition contract.

The existing source checkpoint stores activation, forward and overlap coverage,
latest check and success times, bounded diagnostics and retry eligibility.
`tracks_fetched` counts rows considered in the committed prefix, including
`source_filtered`, `invalid`, `now_playing`, and duplicate rows. The pending
batch count is the size of the available due-work batch before resolution.
Resolution reports selected and applied events separately. Completed listens
appear through the existing album state and history APIs with the
`listenbrainz_sync` origin when credited evidence first arrived from ListenBrainz.

Both direct Spotify sync and ListenBrainz can be connected. A repeated report
with the same exact timestamp and shared five-field song identity retains its
first source. Precision, catalog duration, position, and text differences can
leave separate events. Existing album completion and repeat rules govern when
those events contribute to a listen.

The single-host API and worker share one ListenBrainz request slot through
`DATA_DIR/.listenbrainz-rate`. It stores a request timing value and upstream
cooldown. Anonymous history quotas apply, and long cooldowns defer work to
later requests. The optional app token `ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN`
authenticates metadata lookup. It is separate from the owner proof and public
history access. Provider-shaped fixtures exercise the native Spotify importer
fields. Compatibility with real third-party submitters remains a pilot check.
