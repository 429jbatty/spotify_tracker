"""Calculate live album progress from supplied plays and album facts."""

from datetime import datetime, timedelta, timezone
from typing import Any

from dateutil.parser import isoparse

from backend.app.database.repositories.spotify_tracking_records import TrackingCompletion


STALE_HOURS = 48


def active_partials(
    partials: dict[str, Any], *, now: datetime,
) -> dict[str, Any]:
    """Select partials whose last play is at or after the stale cutoff."""
    cutoff = now - timedelta(hours=STALE_HOURS)
    active = {}
    for album_id, partial in partials.items():
        last_played = isoparse(partial["last_played"])
        if last_played.tzinfo is None:
            last_played = last_played.replace(tzinfo=timezone.utc)
        if last_played >= cutoff:
            active[album_id] = partial
    return active


def calculate_progress(
    active: dict[str, Any], chronological_plays: list[dict[str, Any]],
    album_facts: dict[str, dict[str, Any]], *, threshold: float,
) -> tuple[dict[str, Any], list[TrackingCompletion]]:
    """Apply ordered plays to copied progress, then split completed partials out."""
    if not 0.01 <= threshold <= 1:
        raise ValueError("threshold must be between 0.01 and 1")

    partials = {
        album_id: {**partial, "played_tracks": list(partial["played_tracks"])}
        for album_id, partial in active.items()
    }
    for play in chronological_plays:
        album_id = play["album_id"]
        if album_id not in partials:
            facts = album_facts[album_id]
            if facts["album_type"] != "album":
                continue
            partials[album_id] = {
                "album_name": play["album_name"],
                "artist": play["artist"],
                "total_tracks": facts["total_tracks"],
                "played_tracks": [],
                "first_played": play["played_at"],
            }

        partial = partials[album_id]
        if play["track_spid"] not in partial["played_tracks"]:
            partial["played_tracks"].append(play["track_spid"])
        partial["last_played"] = play["played_at"]

    completed_ids = [
        album_id for album_id, partial in partials.items()
        if len(set(partial["played_tracks"])) / partial["total_tracks"] >= threshold
    ]
    completed = []
    for album_id in completed_ids:
        partial = partials.pop(album_id)
        completed.append(TrackingCompletion(album_id, partial["artist"], partial["album_name"], partial["last_played"]))
    return partials, completed
