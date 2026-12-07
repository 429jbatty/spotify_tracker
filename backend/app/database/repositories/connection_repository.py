"""Read the projected album credits in one profile's library."""

from sqlalchemy import Row, func, select
from sqlalchemy.orm import Session

from backend.app.database.models import AlbumCreditFact
from backend.app.database.models.listening import ListeningAlbum, ListeningUserAlbum


_ALBUM_FIELDS = (
    ListeningAlbum.id.label("album_id"),
    ListeningAlbum.album_key,
    ListeningAlbum.artist,
    ListeningAlbum.name,
    ListeningAlbum.artist_mbid,
    ListeningAlbum.image_url,
    ListeningAlbum.local_image_path,
)


class ConnectionRepository:
    def __init__(self, session: Session, profile_id: int) -> None:
        self.session = session
        self.profile_id = profile_id

    def album_details(self, album_ids: set[int]) -> list[Row]:
        return list(self.session.execute(
            select(*_ALBUM_FIELDS)
            .select_from(ListeningUserAlbum)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningUserAlbum.album_id)
            .where(ListeningAlbum.owner_user_id.is_(None), ListeningUserAlbum.user_id == self.profile_id, ListeningUserAlbum.album_id.in_(album_ids))
            .order_by(ListeningAlbum.id)
        ))

    def credit_rows(
        self, *, person_key: str | None = None, album_ids: set[int] | None = None,
    ) -> list[Row]:
        """Read contributor facts for shared albums in this profile's library.

        Args:
            person_key: Optional exact contributor identity.
            album_ids: Optional set of stable album IDs for narrowing the result.
        """
        stmt = (
            select(
                *_ALBUM_FIELDS,
                AlbumCreditFact.person_key,
                AlbumCreditFact.person_name,
                AlbumCreditFact.person_mbid,
                AlbumCreditFact.role_bucket,
                AlbumCreditFact.raw_role,
                AlbumCreditFact.quality_flags_json,
                AlbumCreditFact.identity_resolution,
                AlbumCreditFact.ingestion_version,
            )
            .select_from(ListeningUserAlbum)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningUserAlbum.album_id)
            .join(AlbumCreditFact, AlbumCreditFact.album_id == ListeningUserAlbum.album_id)
            .where(ListeningAlbum.owner_user_id.is_(None), ListeningUserAlbum.user_id == self.profile_id)
        )
        if person_key is not None:
            stmt = stmt.where(AlbumCreditFact.person_key == person_key)
        if album_ids is not None:
            stmt = stmt.where(ListeningUserAlbum.album_id.in_(album_ids))
        return list(self.session.execute(stmt.order_by(
            AlbumCreditFact.person_name, ListeningAlbum.artist, ListeningAlbum.name, AlbumCreditFact.id,
        )))

    def coverage_counts(self) -> tuple[int, int, int]:
        library_album_count = self.session.scalar(
            select(func.count(ListeningUserAlbum.id)).join(
                ListeningAlbum, ListeningAlbum.id == ListeningUserAlbum.album_id,
            ).where(ListeningAlbum.owner_user_id.is_(None), ListeningUserAlbum.user_id == self.profile_id)
        )
        albums_with_facts, fact_count = self.session.execute(
            select(func.count(func.distinct(AlbumCreditFact.album_id)), func.count(AlbumCreditFact.id))
            .join(ListeningUserAlbum, ListeningUserAlbum.album_id == AlbumCreditFact.album_id)
            .join(ListeningAlbum, ListeningAlbum.id == ListeningUserAlbum.album_id)
            .where(ListeningAlbum.owner_user_id.is_(None), ListeningUserAlbum.user_id == self.profile_id)
        ).one()
        return library_album_count, albums_with_facts, fact_count
