"""Persist verified MusicBrainz edition tracklists for source matching."""

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.listening_validation import integer, track_positions, uuid_text
from backend.app.database.models.release_tracklists import release_tracklists
from .listening.transaction import require_write

_OPTIONAL_TRACK_TEXT = ("recording_title", "recording_disambiguation", "artist")
_MATCHING_TRACK_FIELDS = (
    "position", "title", "recording_mbid", "artist_names", "duration_ms", "eligible",
    *_OPTIONAL_TRACK_TEXT,
)


def _matching_track(track):
    for field in _OPTIONAL_TRACK_TEXT:
        value = track.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{field} must be text")
    if "artist_names" in track and (
        not isinstance(track["artist_names"], list)
        or any(not isinstance(name, str) for name in track["artist_names"])
    ):
        raise ValueError("artist_names must be a list of strings")
    duration = track.get("duration_ms")
    if duration is not None and integer(duration, "duration_ms") <= 0:
        raise ValueError("duration_ms must be positive")
    return {field: track[field] for field in _MATCHING_TRACK_FIELDS if field in track}


def get_tracklist(session, release_mbid):
    """Return (group MBID, tracklist, fetched time in UTC epoch microseconds), or None."""
    columns = release_tracklists.c
    row = session.execute(
        select(columns.group_mbid, columns.tracklist_json, columns.fetched_at_us)
        .where(columns.release_mbid == uuid_text(release_mbid))
    ).one_or_none()
    return tuple(row) if row is not None else None


def put_tracklist(session, release_mbid, group_mbid, tracklist, fetched_at_us):
    """Store a verified public release and group; older or equal fetches are ignored."""
    require_write(session)
    uuid_text(release_mbid)
    uuid_text(group_mbid)
    if integer(fetched_at_us, "fetched_at_us") < 0:
        raise ValueError("fetched_at_us must be nonnegative")
    track_positions(tracklist)
    media = []
    for medium in tracklist["media"]:
        projected = {
            "position": medium["position"],
            "tracks": [_matching_track(track) for track in medium["tracks"]],
        }
        if "format" in medium:
            if medium["format"] is not None and not isinstance(medium["format"], str):
                raise ValueError("medium format must be text")
            projected["format"] = medium["format"]
        media.append(projected)
    statement = insert(release_tracklists).values(
        release_mbid=release_mbid,
        group_mbid=group_mbid,
        tracklist_json={"media": media},
        fetched_at_us=fetched_at_us,
    )
    incoming = statement.excluded
    session.execute(statement.on_conflict_do_update(
        index_elements=[release_tracklists.c.release_mbid],
        set_={
            "group_mbid": incoming.group_mbid,
            "tracklist_json": incoming.tracklist_json,
            "fetched_at_us": incoming.fetched_at_us,
        },
        where=incoming.fetched_at_us > release_tracklists.c.fetched_at_us,
    ))


def prune_tracklists(session, before_us):
    """Delete the cache entries fetched strictly before the supplied UTC epoch time."""
    require_write(session)
    cutoff = integer(before_us, "before_us")
    session.execute(delete(release_tracklists).where(release_tracklists.c.fetched_at_us < cutoff))
