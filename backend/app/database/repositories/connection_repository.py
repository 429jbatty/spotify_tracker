"""Read the projected album credits in one profile's library."""

from sqlalchemy import Row, func, select
from sqlalchemy.orm import Session

from backend.app.database.models import Album, AlbumCreditFact, UserAlbum


_ALBUM_FIELDS = (
    Album.id.label("album_id"),
    Album.album_key,
    Album.artist,
    Album.name,
    Album.artist_mbid,
    Album.image_url,
    Album.local_image_path,
)


class ConnectionRepository:
    def __init__(self, session: Session, profile_id: int) -> None:
        self.session = session
        self.profile_id = profile_id

    def album_details(self, album_ids: set[int]) -> list[Row]:
        return list(self.session.execute(
            select(*_ALBUM_FIELDS)
            .select_from(UserAlbum)
            .join(Album, Album.id == UserAlbum.album_id)
            .where(UserAlbum.user_id == self.profile_id, UserAlbum.album_id.in_(album_ids))
            .order_by(Album.id)
        ))

    def credit_rows(
        self, *, person_key: str | None = None, album_ids: set[int] | None = None,
    ) -> list[Row]:
        stmt = (
            select(
                *_ALBUM_FIELDS,
                AlbumCreditFact.person_key,
                AlbumCreditFact.person_name,
                AlbumCreditFact.person_mbid,
                AlbumCreditFact.role_bucket,
                AlbumCreditFact.raw_role,
                AlbumCreditFact.track_count,
                AlbumCreditFact.quality_flags_json,
                AlbumCreditFact.identity_resolution,
                AlbumCreditFact.ingestion_version,
            )
            .select_from(UserAlbum)
            .join(Album, Album.id == UserAlbum.album_id)
            .join(AlbumCreditFact, AlbumCreditFact.album_id == UserAlbum.album_id)
            .where(UserAlbum.user_id == self.profile_id)
        )
        if person_key is not None:
            stmt = stmt.where(AlbumCreditFact.person_key == person_key)
        if album_ids is not None:
            stmt = stmt.where(UserAlbum.album_id.in_(album_ids))
        return list(self.session.execute(stmt.order_by(
            AlbumCreditFact.person_name, Album.artist, Album.name, AlbumCreditFact.id,
        )))

    def coverage_counts(self) -> tuple[int, int, int]:
        library_album_count = self.session.scalar(
            select(func.count(UserAlbum.id)).where(UserAlbum.user_id == self.profile_id)
        )
        albums_with_facts, fact_count = self.session.execute(
            select(func.count(func.distinct(AlbumCreditFact.album_id)), func.count(AlbumCreditFact.id))
            .join(UserAlbum, UserAlbum.album_id == AlbumCreditFact.album_id)
            .where(UserAlbum.user_id == self.profile_id)
        ).one()
        return library_album_count, albums_with_facts, fact_count
