"""Read one profile's album state for display and export."""

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.database.models import Album, AlbumListen, User
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.repositories.album_library import AlbumLibrary


class AlbumStateRepository:
    def __init__(self, session: Session, user: User):
        self.session = session
        self.user = user
        self._library = AlbumLibrary(session, user)

    def load(self) -> dict[str, Any]:
        return {
            "last_checked": spotify_tracking_state.read_cursor(self.session, self.user.id),
            "albums_in_progress": spotify_tracking_state.read_partials(self.session, self.user.id),
            "completed_albums": self._library.list_records(),
            "most_recently_listened": self._most_recently_listened(),
        }

    def _most_recently_listened(self, limit: int = 10) -> list[str]:
        rows = self.session.execute(
            select(Album.album_key)
            .join(AlbumListen)
            .where(AlbumListen.user_id == self.user.id)
            .group_by(Album.id)
            .order_by(func.max(AlbumListen.listened_at).desc())
            .limit(limit)
        )
        return [row[0] for row in rows]
