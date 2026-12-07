"""Copy catalog and membership identities across album provider calls."""

from dataclasses import dataclass

from backend.app.album_identity import normalized_artist_title_identity, release_group_identity
from backend.app.database.models.listening import ListeningAlbum


@dataclass(frozen=True, slots=True)
class AlbumTarget:
    album_id: int
    album_key: str
    artist_title: str
    release_group: str | None

    @classmethod
    def from_album(cls, album: ListeningAlbum) -> "AlbumTarget":
        return cls._from_fields(album.id, album.album_key, album.artist, album.name, album.release_group_mbid)

    @classmethod
    def _from_fields(cls, album_id, album_key, artist, name, release_group_mbid) -> "AlbumTarget":
        return cls(
            album_id, album_key, normalized_artist_title_identity(artist, name),
            release_group_identity(release_group_mbid),
        )
