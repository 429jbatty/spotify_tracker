"""Project Spotify-origin ListenBrainz history into the shared play contract."""

import re

from backend.app.database.listening_validation import integer, object_json
from backend.app.services.listening.plays import (
    MIN_LISTENED_US, SECOND_US, OriginalPlay, PlayCandidate, SkipReason, SkippedPlay, stable_key,
)

# The native Spotify importer submits these fields in track_metadata.additional_info.
# Select only stable music and service evidence. API response fields like
# inserted_at, user_name, and inferred mappings can change independently.
_SUBMITTED_FIELDS = (
    "music_service", "submission_client", "spotify_id", "spotify_album_id",
    "recording_msid", "recording_mbid", "release_mbid", "release_group_mbid", "artist_mbids",
    "track_mbid", "release_artist_name", "tracknumber", "discnumber",
    "duration_ms", "duration", "duration_played_ms", "duration_played",
)


def history_second(row):
    """Read the exact epoch-second value used in provider pagination."""
    second = row.get("listened_at") if isinstance(row, dict) else None
    return second if type(second) is int and second >= MIN_LISTENED_US // SECOND_US else None


def _spotify_id(value, entity):
    if not isinstance(value, str):
        return None
    match = re.fullmatch(rf"https?://open\.spotify\.com/{entity}/([A-Za-z0-9]{{1,64}})(?:[?#][^\s]*)?", value)
    return match[1] if match else None


def _duration(fields, key):
    milliseconds = fields.get(f"{key}_ms")
    seconds = fields.get(key)
    return integer(seconds) * 1_000 if milliseconds is None and seconds is not None else milliseconds


def parse_history_play(raw, *, account_key, active_from_s):
    """Capture submitted evidence and retain returned mappings as separate provenance."""
    try:
        raw = object_json(raw)
        if raw.get("listen_type") == "playing_now" or raw.get("playing_now") is True:
            return SkippedPlay(SkipReason.NOW_PLAYING)
        second = history_second(raw)
        if second is None:
            return SkippedPlay(SkipReason.INVALID)
        if second < active_from_s:
            return SkippedPlay(SkipReason.BEFORE_ACTIVATION)
        track = object_json(raw.get("track_metadata"))
        extra = object_json(track.get("additional_info") or {})
        if extra.get("music_service") != "spotify.com":
            return SkippedPlay(SkipReason.SOURCE_FILTERED)

        title, artist, album = (track.get(key) for key in ("track_name", "artist_name", "release_name"))
        track_id = _spotify_id(extra.get("spotify_id"), "track")
        album_id = _spotify_id(extra.get("spotify_album_id"), "album")
        track_number = extra.get("tracknumber")
        if type(track_number) is int:
            track_number = str(track_number)
        duration_ms = _duration(extra, "duration")
        msid = raw.get("recording_msid")
        native_track = track_id or msid or extra.get("recording_msid") or [
            title, artist, album, track_number, duration_ms,
        ]
        replay = stable_key(["listenbrainz-history-v1", account_key, second, native_track])
        submitted = {key: extra[key] for key in _SUBMITTED_FIELDS if key in extra}
        original = OriginalPlay(replay.hex(), replay, str(second), second * SECOND_US, "unspecified", "second", {
            "listened_at": second,
            "recording_msid": msid,
            "track_metadata": {"track_name": title, "artist_name": artist, "release_name": album,
                               "additional_info": submitted},
        })
        ids = {
            "spotify": {key: value for key, value in (
                ("track_id", track_id), ("track_uri", f"spotify:track:{track_id}" if track_id else None),
                ("album_id", album_id),
            ) if value is not None},
            "listenbrainz": {key: value for key, value in (
                ("recording_msid", msid), ("submitted_recording_msid", extra.get("recording_msid")),
            ) if isinstance(value, str) and value.strip()},
            "musicbrainz": {key: extra[key] for key in (
                "recording_mbid", "release_mbid", "release_group_mbid", "track_mbid", "artist_mbids",
            ) if extra.get(key) is not None},
        }
        metadata = {"format": "history", "disc_number": extra.get("discnumber"),
                    "release_artist": extra.get("release_artist_name")}
        if isinstance(track.get("mbid_mapping"), dict):
            metadata["listenbrainz_inferred_mbid_mapping"] = track["mbid_mapping"]
        return PlayCandidate(
            original, title=title, artist=artist, release_name=album, track_number=track_number,
            duration_ms=duration_ms, played_ms=_duration(extra, "duration_played"),
            source_metadata=metadata, supplied_ids={key: value for key, value in ids.items() if value},
        )
    except (TypeError, ValueError, OverflowError, UnicodeError):
        return SkippedPlay(SkipReason.INVALID)
