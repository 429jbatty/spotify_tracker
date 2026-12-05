"""Adapt Last.fm recent-track responses to common counted-play evidence."""

from uuid import UUID
import re

from backend.app.database.listening_validation import object_json
from backend.app.services.listening.plays import PlayCandidate, OriginalPlay, SECOND_US, SkipReason, SkippedPlay, stable_key


def _object_or_empty(value):
    """Validate a nested Last.fm object, with an empty object for absent fields.

    Args:
        value: Decoded provider field, or None when absent.
    """
    return object_json({} if value is None else value)


def _mbid(value):
    """Preserve an optional Last.fm-supplied MBID as canonical UUID text.

    Args:
        value: Native provider field, possibly blank or null.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid Last.fm MBID")
    return str(UUID(value))


def parse_scrobble(raw, *, account_key) -> PlayCandidate | SkippedPlay:
    """Keep timestamped scrobbles and label Last.fm's supplied MusicBrainz IDs.

    Args:
        raw: Original recenttracks item.
        account_key: Case-insensitive Last.fm account namespace.
    """
    try:
        raw = object_json(raw)
        flag = _object_or_empty(raw.get("@attr")).get("nowplaying")
        if flag in (True, "true"):
            return SkippedPlay(SkipReason.NOW_PLAYING)
        if flag not in (None, False, "false"):
            raise ValueError("Invalid Last.fm now-playing flag")
        date = object_json(raw.get("date"))
        second = date.get("uts")
        if not (type(second) is int or isinstance(second, str) and re.fullmatch(r"[0-9]+", second)):
            raise ValueError("Invalid Last.fm scrobble time")
        artist = _object_or_empty(raw.get("artist"))
        album = _object_or_empty(raw.get("album"))
        # Last.fm exposes no per-scrobble native ID. Timestamp alone would collapse
        # distinct scrobbles in the same second.
        replay = stable_key([
            "lastfm-poll-v1", account_key, int(second), raw.get("name"), artist.get("#text"), album.get("#text"),
        ])
        original = OriginalPlay(replay.hex(), replay, str(second), int(second) * SECOND_US,
                                "unspecified", "second", raw)
        ids = {key: value for key, value in {
            "recording_mbid": _mbid(raw.get("mbid")), "artist_mbid": _mbid(artist.get("mbid")),
            "release_mbid": _mbid(album.get("mbid")),
        }.items() if value is not None}
        return PlayCandidate(
            original, title=raw.get("name"), artist=artist.get("#text"),
            release_name=album.get("#text"), supplied_ids={"lastfm": ids},
            source_metadata={"format": "recenttracks"},
        )
    except (ValueError, TypeError, OverflowError):
        return SkippedPlay(SkipReason.INVALID)
