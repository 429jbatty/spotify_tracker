"""Read legacy Spotify progress for the provisional album-state API."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.database.models import AlbumInProgress, UserAppState


def read_cursor(session: Session, user_id: int) -> str | None:
    """Return the legacy cursor for one profile.

    Args:
        session: Caller-owned album-state read session.
        user_id: Owning profile ID.
    """
    return session.scalar(select(UserAppState.value).where(
        UserAppState.user_id == user_id, UserAppState.key == "last_checked",
    ))


def read_partials(session: Session, user_id: int) -> dict[str, Any]:
    """Project saved partials for the legacy album-state response.

    Args:
        session: Caller-owned album-state read session.
        user_id: Owning profile ID.
    """
    albums = session.scalars(
        select(AlbumInProgress).where(AlbumInProgress.user_id == user_id)
        .order_by(AlbumInProgress.spotify_album_id)
    )
    partials = {}
    for album in albums:
        partials[album.spotify_album_id] = {
            "album_name": album.album_name,
            "artist": album.artist,
            "total_tracks": album.total_tracks,
            "played_tracks": list(album.played_tracks or []),
            "first_played": album.first_played,
            "last_played": album.last_played,
        }
    return partials
