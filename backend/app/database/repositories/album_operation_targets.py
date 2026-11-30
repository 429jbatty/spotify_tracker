"""Copy catalog and membership identities across album provider calls."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.album_identity import normalized_artist_title_identity, release_group_identity
from backend.app.database.models import Album, UserAlbum


@dataclass(frozen=True, slots=True)
class AlbumTarget:
    album_id: int
    album_key: str
    artist_title: str
    release_group: str | None

    @classmethod
    def from_album(cls, album: Album) -> "AlbumTarget":
        return cls._from_fields(album.id, album.album_key, album.artist, album.name, album.release_group_mbid)

    @classmethod
    def _from_fields(cls, album_id, album_key, artist, name, release_group_mbid) -> "AlbumTarget":
        return cls(
            album_id, album_key, normalized_artist_title_identity(artist, name),
            release_group_identity(release_group_mbid),
        )

    def matches_input(self, record: dict) -> bool:
        group = release_group_identity(record.get("release_group_mbid"))
        if group and self.release_group:
            return self.release_group == group
        return self.artist_title == normalized_artist_title_identity(record.get("artist"), record.get("name"))


def member_targets(session: Session, user_id: int) -> list[AlbumTarget]:
    rows = session.execute(
        select(Album.id, Album.album_key, Album.artist, Album.name, Album.release_group_mbid)
        .join(UserAlbum).where(UserAlbum.user_id == user_id)
    )
    return [AlbumTarget._from_fields(*row) for row in rows]
