"""Turn Spotify tracks into album progress and completion candidates."""

import logging
from datetime import datetime, timedelta, timezone

from dateutil import parser

from spotify_manager import SpotifyAPI


def cleanup_stale_albums(state, max_age_hours=48):
    """Expire partials by when their last track played."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    logging.info(f"Cleaning up albums not listened to since {cutoff.isoformat()}")

    to_remove = []
    for album_id, album in state["albums_in_progress"].items():
        last_played = parser.isoparse(album["last_played"])

        if last_played.tzinfo is None:
            last_played = last_played.replace(tzinfo=timezone.utc)

        if last_played < cutoff:
            to_remove.append(album_id)

    for album_id in to_remove:
        logging.info(
            f"Removing stale album from in-progress: {state['albums_in_progress'][album_id]['artist']} - {state['albums_in_progress'][album_id]['album_name']}"
        )
        del state["albums_in_progress"][album_id]

    return state


def update_album_progress(state, sp: SpotifyAPI, tracks):
    """Apply plays in time order and count distinct tracks toward completion."""

    for t in sorted(tracks, key=lambda track: parser.isoparse(track["played_at"])):
        album_id = t["album_id"]

        if state["albums_in_progress"].get(album_id, {}).get("completion_logged"):
            del state["albums_in_progress"][album_id]

        if album_id not in state["albums_in_progress"]:
            # A new partial needs the album type and track count from Spotify.
            album_meta = sp.fetch_album_metadata(album_id)
            if album_meta["album_type"] != "album":
                continue
            total_tracks = album_meta["total_tracks"]

            state["albums_in_progress"][album_id] = {
                "album_name": t["album_name"],
                "artist": t["artist"],
                "total_tracks": total_tracks,
                "played_tracks": [],
                "first_played": t["played_at"],
                "last_played": t["played_at"],
            }

        album_entry = state["albums_in_progress"][album_id]

        if t["track_spid"] not in album_entry["played_tracks"]:
            album_entry["played_tracks"].append(t["track_spid"])

        album_entry["last_played"] = t["played_at"]

    return state


def check_album_completion(state, threshold: float):
    """Find unlogged albums whose distinct tracks meet the completion ratio."""

    if (threshold > 1) or (threshold < 0.01):
        raise ValueError("threshold must be between 0 and 1")

    completed = []

    for album_id, album_data in state["albums_in_progress"].items():

        if album_data.get("completion_logged"):
            continue

        total_tracks = album_data["total_tracks"]
        unique_tracks = album_data["played_tracks"]

        percent_listened = len(unique_tracks) / total_tracks
        if percent_listened < threshold:
            continue

        completed.append(album_id)

    return completed
