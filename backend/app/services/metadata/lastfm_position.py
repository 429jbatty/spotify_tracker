"""Conservative position recovery for Last.fm plays with unreliable recording IDs."""

import unicodedata

from backend.app.database.listening_validation import track_positions

from .reference import PositionMatch, compatible_duration, same_credit, unqualified_track


def _complete_title(value):
    """Keep punctuation, allowing just whitespace differences around a slash."""
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    return "/".join(" ".join(part.split()) for part in normalized.split("/"))


def _title_matches(title, artist, track, album_artist):
    return (title in (_complete_title(track["title"]), _complete_title(track.get("recording_title")))
            and same_credit(artist, track.get("artist") or album_artist, track.get("artist_names", ())))


def _catalog_pair(first, second, album_artist):
    """Require track and recording titles, artist credits and known lengths to agree."""
    title = _complete_title(first["title"])
    lengths = first.get("duration_ms"), second.get("duration_ms")
    return (";" not in title
            and title == _complete_title(second["title"])
            and all(title == _complete_title(track.get("recording_title")) and unqualified_track(track)
                    and track.get("recording_mbid") for track in (first, second))
            and same_credit(first.get("artist") or album_artist, second.get("artist") or album_artist,
                            second.get("artist_names", ()))
            and all(lengths) and compatible_duration(*lengths))


def _aligned_standard_prefix(standard, source, album_artist):
    """Recognize a complete standard program that precedes extras on the source."""
    slots = sorted(standard)
    if slots != sorted(source)[:len(slots)]:
        return False
    return (any(standard[slot]["recording_mbid"] == source[slot]["recording_mbid"]
                for slot in slots if standard[slot].get("recording_mbid") and source[slot].get("recording_mbid"))
            and all(_catalog_pair(standard[slot], source[slot], album_artist) for slot in slots))


def lastfm_position(song, reference, source, *, album_artist):
    """Credit a title at the same standard and verified native Last.fm source slot."""
    supplied = song.recording_mbid
    if not supplied:
        return None
    standard = track_positions(reference.tracklist)
    tracks = track_positions(source.tracklist)
    title = _complete_title(song.title)
    candidates = [slot for slot, track in standard.items()
                  if _title_matches(title, song.artist, track, album_artist)]
    if len(candidates) != 1:
        return None
    position = candidates[0]
    target, source_track = standard[position], tracks.get(position)
    if (not target.get("eligible", True) or not source_track or not source_track.get("eligible", True)
            or title != _complete_title(target["title"])
            or not _title_matches(title, song.artist, source_track, album_artist)
            or not _catalog_pair(target, source_track, album_artist)
            or not all(compatible_duration(song.duration_ms, track["duration_ms"])
                       for track in (target, source_track))
            or song.reported_position not in (None, position)):
        return None

    if any(slot != position and track.get("recording_mbid") == supplied for slot, track in standard.items()):
        return None
    source_matches = {slot: track for slot, track in tracks.items()
                      if _title_matches(title, song.artist, track, album_artist)}
    supplied_slots = {slot for slot, track in tracks.items() if track.get("recording_mbid") == supplied}
    if supplied_slots and (position not in supplied_slots or not supplied_slots <= source_matches.keys()):
        return None
    if len(source_matches) > 1 and (
        not all(_catalog_pair(source_track, track, album_artist) for track in source_matches.values())
        or not _aligned_standard_prefix(standard, tracks, album_artist)
    ):
        return None
    source_ids = {track.get("recording_mbid") for track in source_matches.values()}
    source_id = source_track["recording_mbid"]
    return PositionMatch(position, "title", target["recording_mbid"],
                         source_id if len(source_ids) == 1 or source_id == supplied else None,
                         source.release_mbid != reference.release_mbid, basis="lastfm_release_track")
