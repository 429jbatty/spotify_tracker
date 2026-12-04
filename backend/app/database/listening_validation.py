"""Local persistence boundary validation, independent of provider matching."""

import hashlib
import json
from uuid import UUID


def integer(value, name="integer"):
    """Validate an integer without accepting Python boolean values.

    Args:
        value: Candidate value.
        name: Field label included in validation errors.

    Returns:
        The unchanged integer.

    Raises:
        ValueError: The value is not an integer or is a boolean.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    return value


def uuid_text(value):
    """Validate canonical lowercase, hyphenated UUID text.

    Args:
        value: Candidate UUID string.

    Returns:
        The unchanged UUID string.

    Raises:
        ValueError: The value is malformed or not canonical UUID text.
    """
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Expected canonical UUID text")
    return value


def nonblank(value):
    """Require text containing at least one non-whitespace character.

    Args:
        value: Candidate text.

    Returns:
        The original text, without trimming or normalizing it.

    Raises:
        ValueError: The value is not a nonblank string.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected nonblank text")
    return value


def object_json(value):
    """Require a JSON-serializable object with finite numeric values.

    Args:
        value: Candidate dictionary.

    Returns:
        The unchanged dictionary.

    Raises:
        ValueError: The value is not an object or contains non-finite numbers.
        TypeError: An object member cannot be serialized as JSON.
    """
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    json.dumps(value, allow_nan=False)
    return value


def submission_key(title, artist, release_name=None, track_number=None, duration_ms=None):
    """Hash the five submitted fields using the adopted identity equality.

    Text compares case-insensitively without trimming. Null and empty optional
    fields remain distinct; the digest is a lookup key, not the persisted UUID.

    Args:
        title: Submitted song title.
        artist: Submitted artist name.
        release_name: Submitted album name, or None when absent.
        track_number: Source track-position string, or None when absent.
        duration_ms: Catalog track duration in milliseconds, not elapsed play time.

    Returns:
        SHA-256 digest bytes used to find a shared submitted identity.

    Raises:
        ValueError: Required text, optional field types, or duration are invalid.
    """
    nonblank(title)
    nonblank(artist)
    if any(value is not None and not isinstance(value, str) for value in (release_name, track_number)):
        raise ValueError("Optional identity names/positions must be strings")
    if duration_ms is not None and integer(duration_ms, "catalog duration") < 0:
        raise ValueError("Negative catalog duration")
    values = [title.lower(), artist.lower(), release_name.lower() if release_name is not None else None,
              track_number.lower() if track_number is not None else None, duration_ms]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).digest()


def track_positions(tracklist):
    """Validate a MusicBrainz-shaped completion tracklist and index its slots.

    Args:
        tracklist: Object containing nonempty media with positive disc/track positions.

    Returns:
        Dictionary from (disc position, track position) tuples to original tracks.

    Raises:
        ValueError: Structure, positions, titles, eligibility, or recording IDs are invalid.
        TypeError: A tracklist object contains a non-JSON-serializable value.
    """
    object_json(tracklist)
    media = tracklist.get("media")
    if not isinstance(media, list) or not media:
        raise ValueError("Missing media")
    positions, discs = {}, set()
    for medium in media:
        object_json(medium)
        disc = integer(medium.get("position"), "disc position")
        if disc <= 0 or disc in discs:
            raise ValueError("Duplicate/invalid disc")
        discs.add(disc)
        tracks = medium.get("tracks")
        if not isinstance(tracks, list) or not tracks:
            raise ValueError("Empty medium")
        for track in tracks:
            object_json(track)
            position = integer(track.get("position"), "track position")
            nonblank(track.get("title"))
            if position <= 0 or (disc, position) in positions:
                raise ValueError("Duplicate/invalid position")
            if not isinstance(track.get("eligible", True), bool):
                raise ValueError("Eligibility must be boolean")
            if track.get("recording_mbid") is not None:
                uuid_text(track["recording_mbid"])
            positions[disc, position] = track
    if not any(t.get("eligible", True) for t in positions.values()):
        raise ValueError("No eligible positions")
    return positions
