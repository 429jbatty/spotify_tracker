"""Synthetic ListenBrainz history matching the native Spotify importer and API."""

from copy import deepcopy
from uuid import UUID

from backend.app.clients import listenbrainz


START = 1_767_355_200


def history_play(second, title="Song", *, album="Record", track_id=None, position=None, mapping=None, **extra):
    additional = {
        "music_service": "spotify.com", "submission_client": "listenbrainz",
        "duration_ms": 60_000, **extra,
    }
    if track_id is not None:
        additional["spotify_id"] = f"https://open.spotify.com/track/{track_id}"
    if position is not None:
        additional["tracknumber"] = position
        additional["discnumber"] = 1
    track = {"track_name": title, "artist_name": "Artist", "release_name": album, "additional_info": additional}
    if mapping is not None:
        track["mbid_mapping"] = mapping
    return {"listened_at": second, "inserted_at": START, "user_name": "fixture", "track_metadata": track}


def history_page(rows, min_ts):
    """Select the earliest qualifying rows and return them newest first."""
    ascending = sorted((row for row in rows if row["listened_at"] > min_ts), key=lambda row: row["listened_at"])
    return deepcopy(ascending[:listenbrainz.HISTORY_PAGE_LIMIT][::-1])


def mbid(number):
    return str(UUID(int=number))
