"""Rebuild unpublished album windows and seal qualifying listening prefixes."""

from bisect import bisect_left
from types import SimpleNamespace

from backend.app.database.listening_validation import track_positions
from backend.app.database.models.listening import AlbumAttempt, ListeningAlbum, SongEvent
from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.listening_rules import RULE_VERSION, WINDOW_US, qualifies
from backend.app.database.repositories.listening.legacy_guard import LegacyOverlap
from backend.app.database.repositories.listening.transaction import require_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services.metadata.reference import Reference, SongEvidence, match_position
from .plays import stable_key
from .qualification import Credit, RollingWindow


def _match(event, submitted, album, attempt):
    """Match retained evidence against the attempt's immutable reference.

    Args:
        event: Retained play and its current match explanation.
        submitted: Original normalized song description.
        album: Current album metadata used for an absent track artist credit.
        attempt: Attempt whose pinned list defines eligible positions.
    """
    evidence = event.resolution_json or {}
    if evidence.get("reason") == "bonus_track":
        return None
    pos = evidence.get("matched_position")
    same_snapshot = evidence.get("reference_digest") == stable_key(attempt.tracklist_json).hex()
    if same_snapshot and evidence.get("reference_release_mbid") == attempt.release_mbid and pos:
        position = tuple(pos)
        slots = track_positions(attempt.tracklist_json)
        if position in slots and slots[position].get("eligible", True):
            method = evidence.get("position_method")
            if method in ("position", "recording", "title"):
                return position, method
    reference = Reference(attempt.release_mbid, attempt.tracklist_json)
    reported = evidence.get("reported_position")
    verified = (tuple(reported) if evidence.get("verified_release_mbid") == attempt.release_mbid
                and isinstance(reported, (list, tuple)) and len(reported) == 2 else None)
    song = SongEvidence(submitted.title, submitted.artist, submitted.duration_ms, verified,
                        evidence.get("recording_mbid"))
    match = match_position(song, reference, album_artist=album.artist, verified_position=verified)
    return (match.position, match.method) if match else None


def rebuild_affected(session, pairs, now_us):
    """Rebuild profile/album windows beneath the caller's listening write lock.

    Published and removed attempts retain their evidence. Working snapshots are
    reused when late evidence reanchors or splits a window. Resolution and this
    operation must commit together so a failure leaves the events retryable.

    Args:
        session: Caller-owned session in a listening_write transaction.
        pairs: Affected (user_id, album_id) pairs.
        now_us: UTC epoch microseconds for publication.
    """
    require_write(session)
    for user_id, album_id in sorted(pairs):
        _rebuild(session, user_id, album_id, now_us)


def _pin_start(row, events, boundaries, album):
    """Recover the start of a continuous run when only its rolling suffix is stored."""
    start = row.window_start_us
    floor = max((crossing for _, crossing in boundaries if crossing < start), default=None)
    index = bisect_left(events, start, key=lambda pair: pair[0].listened_at_us)
    for i in range(index - 1, -1, -1):
        event, submitted = events[i]
        time = event.listened_at_us
        if time < start - WINDOW_US or (floor is not None and time <= floor):
            break
        if _match(event, submitted, album, row):
            start = time
    earliest = min(start, row.window_start_us - WINDOW_US)
    return earliest if floor is None else max(earliest, floor + 1)


def _select_reference(pins, used, timestamp, event, submitted, album):
    """Select a compatible pinned reference, or the current reference for a new window.

    Args:
        pins: Chronological unpublished attempts and their earliest connected plays.
        used: Attempt IDs already assigned during this rebuild.
        timestamp: Candidate event time.
        event: Resolved event to match.
        submitted: Original normalized song description.
        album: Current album and reference.
    """
    candidates = [row for row, start in pins if row.id not in used and
                  start <= timestamp and row.window_end_us >= timestamp]
    candidate = next((row for row in candidates if _match(event, submitted, album, row)), None)
    if candidates and candidate is None:
        return None
    if candidate is None and album.release_mbid and album.tracklist_json:
        candidate = AlbumAttempt(user_id=event.user_id, album_id=album.id, release_mbid=album.release_mbid,
                                 tracklist_json=album.tracklist_json)
    return candidate


def _save_window(attempts, active, window, *, working):
    """Keep latest working plays for expiry, earliest qualifying plays for publication."""
    credits = [{"event_id": play.event_id, "disc_position": play.slot[0],
                "track_position": play.slot[1], "match_method": play.method}
               for play in window.distinct(latest=working)]
    attempts.replace_matches(active.id, credits, start_us=window.plays[0].time_us)
    return credits


def _mark_legacy_conflict(session, attempts, active, credits, timestamp):
    """Retain conflicting evidence diagnostics and remove its working attempt.

    Args:
        session: Caller-owned listening write session.
        attempts: Profile-scoped attempt repository.
        active: Conflicting working attempt.
        credits: Credited positions and event identifiers.
        timestamp: Conflicting threshold crossing time.
    """
    attempts.replace_matches(active.id, [])
    for credit in credits:
        event = session.get(SongEvent, credit["event_id"])
        event.resolution_status = "conflict"
        event.resolution_json = {**(event.resolution_json or {}), "reason": "legacy_overlap",
            "legacy_overlap": {"window_start_us": active.window_start_us, "crossing_us": timestamp}}
        event.next_check_us = None
    attempts.delete_working(active.id)
    session.flush()


def _rebuild(session, user_id, album_id, now_us):
    """Repartition unpublished evidence around frozen history and publish crossings.

    Args:
        session: Session holding the caller's listening write lock.
        user_id: Profile owning all candidate plays and attempts.
        album_id: Album whose matched events changed.
        now_us: Commit time for publication and derived progress reads.
    """
    album = session.get(ListeningAlbum, album_id)
    if not album or str(album.metadata_json.get("primary_type", "")).lower() != "album":
        return
    attempts = AlbumAttemptRepository(session, user_id)
    library = ListeningLibraryRepository(session, user_id)
    rows = attempts.for_album(album_id)
    working = [row for row in rows if row.published_at_us is None]
    sealed = [row for row in rows if row.published_at_us is not None]
    # Clear all unpublished links before redistributing events among split windows.
    attempts.clear_working_matches(working)
    event_repo = SongEventRepository(session)
    events = event_repo.resolved_for_album(user_id, album_id)
    boundaries = [(row, attempts.progress(row.id, as_of_us=now_us).crossing_us) for row in sealed]
    boundaries.extend((SimpleNamespace(id=0, window_start_us=start, window_end_us=start + WINDOW_US), crossing)
                      for start, crossing in event_repo.legacy_overlap_boundaries(user_id, album_id))
    pins = [(row, _pin_start(row, events, boundaries, album)) for row in working]
    active = None
    used = set()
    for event, submitted in events:
        timestamp = event.listened_at_us
        previous = max(((row, crossing) for row, crossing in boundaries if row.window_start_us <= timestamp),
                       key=lambda item: (item[0].window_start_us, item[0].id), default=None)
        if active and (timestamp > window.plays[-1].time_us + WINDOW_US or
                       (previous and window.plays[0].time_us < previous[0].window_start_us)):
            _save_window(attempts, active, window, working=True)
            active = None
        if previous and timestamp <= previous[1]:
            continue
        if active is None:
            candidate = _select_reference(pins, used, timestamp, event, submitted, album)
            if candidate is None:
                continue
            matched = _match(event, submitted, album, candidate)
            if not matched:
                continue
            eligible = [slot for slot, track in track_positions(candidate.tracklist_json).items() if track.get("eligible", True)]
            window = RollingWindow(min(eligible), previous[0].window_end_us if previous else None,
                                   previous[1] if previous else None)
        else:
            matched = _match(event, submitted, album, active)
            if not matched:
                continue
        window.add(Credit(event.id, timestamp, matched[0], matched[1]))
        if not window.plays:
            continue
        if active is None:
            active = candidate if candidate.id is not None else attempts.create(
                album_id, start_us=timestamp, now_us=now_us, rule_version=RULE_VERSION)
            used.add(active.id)
        if qualifies(len(window.counts), len(eligible)):
            credits = _save_window(attempts, active, window, working=False)
            try:
                library.publish_automatic(active.id, now_us=now_us)
            except LegacyOverlap:
                _mark_legacy_conflict(session, attempts, active, credits, timestamp)
            boundaries.append((active, timestamp))
            active = None
    if active:
        _save_window(attempts, active, window, working=True)
    for row in working:
        if row.id not in used:
            attempts.delete_working(row.id)
