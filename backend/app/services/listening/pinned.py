"""Position matching against a retained completion reference."""

from backend.app.database.listening_validation import track_positions
from backend.app.services.metadata.reference import Reference, SongEvidence, match_position
from .plays import stable_key


def match_pinned(event, submitted, album, attempt):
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
