"""Catalog artwork reads and guarded updates for maintenance workflows."""

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from backend.app.database.models.listening import ListeningAlbum


_ARTWORK_COLUMNS = (
    ListeningAlbum.id, ListeningAlbum.album_key, ListeningAlbum.artist, ListeningAlbum.name,
    ListeningAlbum.release_mbid, ListeningAlbum.release_group_mbid, ListeningAlbum.image_url,
    ListeningAlbum.remote_image_url, ListeningAlbum.local_image_path,
)
_ARTWORK_GUARD_COLUMNS = (
    ListeningAlbum.album_key, ListeningAlbum.release_mbid, ListeningAlbum.release_group_mbid,
    ListeningAlbum.image_url, ListeningAlbum.remote_image_url, ListeningAlbum.local_image_path,
)
_ARTWORK_ID_BATCH_SIZE = 500


class ArtworkRepository:
    """Select displayable artwork and stage changes against captured catalog rows."""

    def __init__(self, session: Session):
        self.session = session

    def artwork_inventory(self, *, existing_only: bool = False) -> list[dict[str, Any]]:
        query = select(*_ARTWORK_COLUMNS)
        if existing_only:
            query = query.where(ListeningAlbum.local_image_path.is_not(None), ListeningAlbum.local_image_path != "")
        return self._artwork_rows(query)

    def artwork_backfill_candidates(
        self, *, ids: list[int] | None = None, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if ids is not None:
            unique_ids = list(dict.fromkeys(ids))
            rows = []
            for start in range(0, len(unique_ids), _ARTWORK_ID_BATCH_SIZE):
                batch = unique_ids[start : start + _ARTWORK_ID_BATCH_SIZE]
                query = select(*_ARTWORK_COLUMNS).where(ListeningAlbum.id.in_(batch))
                rows.extend(self._artwork_rows(query if limit is None else query.limit(limit)))
            rows.sort(key=lambda row: row["album_key"])
            return rows if limit is None or limit < 0 else rows[:limit]
        query = select(*_ARTWORK_COLUMNS).where(
            ((ListeningAlbum.release_mbid.is_not(None)) & (ListeningAlbum.release_mbid != ""))
            | ((ListeningAlbum.release_group_mbid.is_not(None)) & (ListeningAlbum.release_group_mbid != "")),
            (ListeningAlbum.image_url.is_(None)) | (ListeningAlbum.image_url == ""),
            (ListeningAlbum.remote_image_url.is_(None)) | (ListeningAlbum.remote_image_url == ""),
        )
        if limit is not None:
            query = query.limit(limit)
        return self._artwork_rows(query)

    def _artwork_rows(self, query) -> list[dict[str, Any]]:
        return [dict(row) for row in self.session.execute(query.order_by(ListeningAlbum.album_key)).mappings()]

    def stage_artwork(
        self, snapshot: dict[str, Any], *, remote_url: str | None, local_path: str | None,
    ) -> bool:
        """Stage artwork only if the catalog still matches the selection snapshot."""
        values = {}
        if remote_url is not None:
            values.update(image_url=remote_url, remote_image_url=remote_url)
        if local_path is not None:
            values["local_image_path"] = local_path
        result = self.session.execute(
            update(ListeningAlbum)
            .where(
                ListeningAlbum.id == snapshot["id"],
                *(column == snapshot[column.key] for column in _ARTWORK_GUARD_COLUMNS),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

