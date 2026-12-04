"""Bound repository read query; never maintains a progress counter."""

from dataclasses import dataclass

from sqlalchemy import text

# LEFT JOINs preserve empty attempts. The pinned JSON supplies the denominator;
# credited links supply distinct slots. Later published starts clip late evidence
# so it cannot cross a sealed history boundary. Published rows retain their saved
# credits even after owner deletion excludes those song events from future work.
QUERY = text("""
SELECT a.id AS attempt_id, a.window_start_us, a.window_end_us, a.published_at_us, a.removed_at_us,
 (SELECT count(*) FROM json_each(a.tracklist_json,'$.media') m, json_each(m.value,'$.tracks') t
  WHERE coalesce(json_extract(t.value,'$.eligible'),1)!=0) AS eligible_tracks,
 count(e.id) AS matched_tracks, max(e.listened_at_us) AS last_match_us
FROM album_attempts a
LEFT JOIN attempt_events l ON l.attempt_id=a.id AND l.user_id=a.user_id
LEFT JOIN song_events e ON e.id=l.event_id AND e.user_id=a.user_id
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


def album_attempt_progress(session, user_id, attempt_id, *, as_of_us):
    """Derive coverage and lifecycle from an attempt's saved evidence.

    The query never updates a counter. Published evidence remains countable after
    owner removal excludes its events; unpublished progress requires live eligibility.

    Args:
        session: SQLAlchemy session used for the bound read query.
        user_id: Profile owning the attempt.
        attempt_id: Stable attempt identifier.
        as_of_us: UTC epoch microseconds used only for open/expired classification.

    Returns:
        Immutable AttemptProgress with distinct credited slots and the pinned denominator.

    Raises:
        KeyError: The attempt is missing or belongs to another profile.
    """
    row = session.execute(QUERY, {"user_id": user_id, "attempt_id": attempt_id}).mappings().one_or_none()
    if row is None:
        raise KeyError("Attempt not found for profile")
    # Compare exact integer ratios rather than rounding a floating-point percentage.
    qualifies = row["eligible_tracks"] > 0 and row["matched_tracks"] * 10 >= row["eligible_tracks"] * 9
    status = ("removed" if row["removed_at_us"] is not None else "completed" if row["published_at_us"] is not None
              else "expired" if as_of_us > row["window_end_us"] else "open")
    return AttemptProgress(row["attempt_id"], row["window_start_us"], row["window_end_us"],
                           row["eligible_tracks"], row["matched_tracks"], qualifies,
                           row["last_match_us"] if qualifies else None, status)
