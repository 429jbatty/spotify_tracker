"""Bound repository read query; never maintains a progress counter."""

from dataclasses import dataclass

from sqlalchemy import func, select, text

from backend.app.database.listening_validation import track_positions
from backend.app.database.models.listening import AlbumAttempt, AttemptEvent, ListeningAlbum, SongEvent, SubmittedMetadata
from backend.app.listening_rules import SPOTIFY_RULE_VERSION, WINDOW_US, qualifies as coverage_qualifies
from backend.app.services.listening.pinned import match_pinned
from ..song_event_repository import SongEventRepository


def overlaps_working_window(time_us):
    """An existing pin can extend through 48 hours after its last working credit."""
    recent = select(AttemptEvent.event_id).join(SongEvent, SongEvent.id == AttemptEvent.event_id).where(
        AttemptEvent.attempt_id == AlbumAttempt.id,
        AttemptEvent.user_id == AlbumAttempt.user_id,
        SongEvent.listened_at_us >= time_us - WINDOW_US,
    ).exists()
    return (AlbumAttempt.window_end_us >= time_us) | recent


# LEFT JOINs preserve empty attempts. The pinned JSON supplies the denominator;
# credited links supply distinct slots. Later published starts clip late evidence
# so it cannot cross a sealed history boundary. Published rows retain their saved
# credits even after owner deletion excludes those song events from future work.
QUERY = text("""
SELECT a.id AS attempt_id, a.window_start_us, a.window_end_us, a.published_at_us, a.removed_at_us,
 CASE WHEN a.rule_version=:spotify_version THEN json_extract(a.tracklist_json,'$.total_tracks')
 ELSE (SELECT count(*) FROM json_each(a.tracklist_json,'$.media') m, json_each(m.value,'$.tracks') t
  WHERE coalesce(json_extract(t.value,'$.eligible'),1)!=0) END AS eligible_tracks,
 count(e.id) AS matched_tracks, max(e.listened_at_us) AS last_match_us,
 min(e.listened_at_us) AS first_match_us
FROM album_attempts a
LEFT JOIN attempt_events l ON l.attempt_id=a.id AND l.user_id=a.user_id
LEFT JOIN song_events e ON e.id=l.event_id AND e.user_id=a.user_id
 AND (:live_start IS NULL OR e.listened_at_us BETWEEN :live_start AND :as_of_us)
 AND e.listened_at_us BETWEEN a.window_start_us AND a.window_end_us
 AND e.listened_at_us < coalesce((SELECT min(p.window_start_us) FROM album_attempts p
   WHERE p.user_id=a.user_id AND p.album_id=a.album_id AND p.published_at_us IS NOT NULL
   AND p.window_start_us>a.window_start_us), a.window_end_us+1)
 AND (a.published_at_us IS NOT NULL OR
      (e.excluded_from_completion=0 AND e.resolution_status='resolved' AND e.album_id=a.album_id))
WHERE a.id=:attempt_id AND a.user_id=:user_id
GROUP BY a.id
""")


@dataclass(frozen=True)
class AttemptProgress:
    """Derived attempt snapshot with UTC epoch-microsecond bounds and crossing.

    Attributes:
        attempt_id: Stable attempt identifier.
        window_start_us: First credited play time.
        window_end_us: Inclusive 48-hour upper bound.
        eligible_tracks: Eligible slots in the pinned MusicBrainz tracklist.
        matched_tracks: Currently counted distinct credited slots.
        qualifies: Whether coverage reaches the 90-percent threshold.
        crossing_us: Latest credited time when qualifying, otherwise None.
        status: Open, expired, completed, or removed lifecycle classification.
    """

    attempt_id: int
    window_start_us: int
    window_end_us: int
    eligible_tracks: int
    matched_tracks: int
    qualifies: bool
    crossing_us: int | None
    status: str


def live_window_start(session, attempt, as_of_us):
    """Find the first legal restart when the original opener has aged out.

    Only close repeats need a second look. Latest-per-slot links can hide
    an earlier, still valid replay of track one.
    """
    cutoff = as_of_us - WINDOW_US
    if cutoff <= attempt.window_start_us:
        return cutoff
    user, album = attempt.user_id, attempt.album_id
    prior = session.scalar(select(func.max(AlbumAttempt.window_end_us)).where(
        AlbumAttempt.user_id == user, AlbumAttempt.album_id == album,
        AlbumAttempt.published_at_us.is_not(None), AlbumAttempt.window_start_us < attempt.window_start_us))
    conflicts = SongEventRepository(session).history_overlap_boundaries(user, album)
    end = max([prior or 0] + [start + WINDOW_US for start, _ in conflicts if start < attempt.window_start_us])
    if cutoff > end:
        return cutoff
    first = min(slot for slot, track in track_positions(attempt.tracklist_json).items() if track.get("eligible", True))
    rows = session.execute(select(SongEvent, SubmittedMetadata).join(
        SubmittedMetadata, SubmittedMetadata.id == SongEvent.submitted_id).where(
        SongEvent.user_id == user, SongEvent.album_id == album, SongEvent.resolution_status == "resolved",
        SongEvent.excluded_from_completion == 0, SongEvent.listened_at_us.between(cutoff, end)
    ).order_by(SongEvent.listened_at_us))
    record = session.get(ListeningAlbum, album)
    for event, submitted in rows:
        match = match_pinned(event, submitted, record, attempt)
        # Only the opener can restart inside the previous window.
        if match and match[0] == first:
            return event.listened_at_us
    return end + 1


def album_attempt_progress(session, user_id, attempt_id, *, as_of_us, live_start=None):
    """Derive coverage and lifecycle from an attempt's saved evidence.

    The query never updates a counter. Published evidence remains countable after
    owner removal excludes its events; unpublished progress requires live eligibility.

    Args:
        session: SQLAlchemy session used for the bound read query.
        user_id: Profile owning the attempt.
        attempt_id: Stable attempt identifier.
        as_of_us: UTC epoch microseconds for open/expired classification.
        live_start: Optional earliest surviving play time for current UI progress.
            Publication needs the full saved prefix even for delayed events.

    Returns:
        Immutable AttemptProgress with distinct credited slots and the pinned denominator.

    Raises:
        KeyError: The attempt is missing or belongs to another profile.
    """
    row = session.execute(QUERY, {
        "user_id": user_id, "attempt_id": attempt_id, "as_of_us": as_of_us,
        "live_start": live_start, "spotify_version": SPOTIFY_RULE_VERSION,
    }).mappings().one_or_none()
    if row is None:
        raise KeyError("Attempt not found for profile")
    qualifies = coverage_qualifies(row["matched_tracks"], row["eligible_tracks"])
    start = row["first_match_us"] if live_start is not None and row["matched_tracks"] else row["window_start_us"]
    end = start + WINDOW_US
    status = ("removed" if row["removed_at_us"] is not None else "completed" if row["published_at_us"] is not None
              else "expired" if as_of_us > end else "open")
    return AttemptProgress(row["attempt_id"], start, end,
                           row["eligible_tracks"], row["matched_tracks"], qualifies,
                           row["last_match_us"] if qualifies else None, status)
