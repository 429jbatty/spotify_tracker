"""Read public listening activity from shared catalog memberships and history."""

from typing import NamedTuple

from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from backend.app.database.models import User
from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum

from .album_records import iso_time, listen_record


class PublicListen(NamedTuple):
    listen_id: int
    listened_at: str
    album_id: int
    album_key: str
    artist: str
    name: str
    image_url: str | None
    local_image_path: str | None
    slug: str
    display_name: str


class FeaturedProfile(NamedTuple):
    id: int
    slug: str
    display_name: str
    total_albums: int
    total_listens: int
    last_updated: str | None


class PublicActivityRepository:
    def __init__(self, session: Session):
        self.session = session

    def recent_listens(self, limit: int) -> list[PublicListen]:
        return self._recent_listens(limit)

    def recent_activity(self, limit: int) -> list[PublicListen]:
        return self._recent_listens(limit)

    def _recent_listens(self, limit: int) -> list[PublicListen]:
        rows = self.session.execute(
            select(
                ListeningAlbumListen,
                ListeningAlbum.id,
                ListeningAlbum.album_key,
                ListeningAlbum.artist,
                ListeningAlbum.name,
                ListeningAlbum.image_url,
                ListeningAlbum.local_image_path,
                User.slug,
                User.display_name,
            )
            .select_from(ListeningAlbumListen)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
            .join(User, User.id == ListeningAlbumListen.user_id)
            .where(User.is_active.is_(True), ListeningAlbum.owner_user_id.is_(None))
            .order_by(ListeningAlbumListen.listened_at_us.desc(), ListeningAlbumListen.id.desc())
            .limit(limit)
        )
        return [PublicListen(listen.id, listen_record(listen)["listened_at"], *fields)
                for listen, *fields in rows]

    def featured_users(self, limit: int) -> list[FeaturedProfile]:
        """Summarize active profiles that have shared albums in their library.

        Args:
            limit: Maximum profiles in descending order of most recent listen.
        """
        rows = self.session.execute(
            select(
                User.id,
                User.slug,
                User.display_name,
                func.count(distinct(ListeningUserAlbum.album_id)).label("total_albums"),
                func.count(distinct(ListeningAlbumListen.id)).label("total_listens"),
                func.max(ListeningAlbumListen.listened_at_us).label("last_updated"),
            )
            .select_from(User)
            .join(ListeningUserAlbum, ListeningUserAlbum.user_id == User.id)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningUserAlbum.album_id)
            .outerjoin(ListeningAlbumListen, (ListeningAlbumListen.user_id == User.id)
                       & (ListeningAlbumListen.album_id == ListeningAlbum.id))
            .where(User.is_active.is_(True), ListeningAlbum.owner_user_id.is_(None))
            .group_by(User.id)
            .having(func.count(distinct(ListeningUserAlbum.album_id)) > 0)
            .order_by(func.max(ListeningAlbumListen.listened_at_us).desc().nullslast(), User.id.asc())
            .limit(limit)
        )
        return [FeaturedProfile(*fields, iso_time(latest) if latest is not None else None)
                for *fields, latest in rows]

    def recent_album_covers(self, user_id: int, limit: int) -> list[tuple[int, str | None, str | None]]:
        return [tuple(row) for row in self.session.execute(
            select(ListeningAlbum.id, ListeningAlbum.image_url, ListeningAlbum.local_image_path)
            .select_from(ListeningAlbumListen)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
            .where(ListeningAlbumListen.user_id == user_id, ListeningAlbum.owner_user_id.is_(None))
            .order_by(ListeningAlbumListen.listened_at_us.desc(), ListeningAlbumListen.id.desc())
            .limit(limit)
        )]

    def top_artist(self, user_id: int) -> tuple[str, int, int] | None:
        row = self.session.execute(
            select(
                ListeningAlbum.artist,
                func.count(ListeningAlbumListen.id).label("listen_count"),
                func.max(ListeningAlbumListen.listened_at_us).label("latest_listen"),
            )
            .select_from(ListeningAlbumListen)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
            .where(ListeningAlbumListen.user_id == user_id, ListeningAlbum.owner_user_id.is_(None))
            .group_by(ListeningAlbum.artist)
            .order_by(
                func.count(ListeningAlbumListen.id).desc(),
                func.max(ListeningAlbumListen.listened_at_us).desc(),
                ListeningAlbum.artist.asc(),
            )
            .limit(1)
        ).first()
        return tuple(row) if row else None

    def top_album(self, user_id: int) -> tuple[str, str, int, int] | None:
        row = self.session.execute(
            select(
                ListeningAlbum.name,
                ListeningAlbum.artist,
                func.count(ListeningAlbumListen.id).label("listen_count"),
                func.max(ListeningAlbumListen.listened_at_us).label("latest_listen"),
            )
            .select_from(ListeningAlbumListen)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
            .where(ListeningAlbumListen.user_id == user_id, ListeningAlbum.owner_user_id.is_(None))
            .group_by(ListeningAlbum.id, ListeningAlbum.name, ListeningAlbum.artist)
            .order_by(
                func.count(ListeningAlbumListen.id).desc(),
                func.max(ListeningAlbumListen.listened_at_us).desc(),
                ListeningAlbum.name.asc(),
            )
            .limit(1)
        ).first()
        return tuple(row) if row else None

    def listened_release_years(self, user_id: int) -> list[tuple[int, int, int]]:
        return [tuple(row) for row in self.session.execute(
            select(
                ListeningAlbum.release_year,
                func.count(ListeningAlbumListen.id).label("listen_count"),
                func.max(ListeningAlbumListen.listened_at_us).label("latest_listen"),
            )
            .select_from(ListeningAlbumListen)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
            .where(ListeningAlbumListen.user_id == user_id, ListeningAlbum.owner_user_id.is_(None),
                   ListeningAlbum.release_year.is_not(None))
            .group_by(ListeningAlbum.release_year)
        )]

    def profile_listens(self, user_id: int) -> list[tuple[int, str, str, str]]:
        return [(album_id, name, artist, iso_time(listen.listened_at_us))
                for album_id, name, artist, listen in self.session.execute(
            select(
                ListeningAlbum.id,
                ListeningAlbum.name,
                ListeningAlbum.artist,
                ListeningAlbumListen,
            )
            .select_from(ListeningAlbumListen)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
            .where(ListeningAlbumListen.user_id == user_id, ListeningAlbum.owner_user_id.is_(None))
            .order_by(ListeningAlbum.id.asc(), ListeningAlbumListen.listened_at_us.asc())
        )]
