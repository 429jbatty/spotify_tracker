"""Compose the catalog backfill and cache operations for application callers."""

from sqlalchemy.orm import Session

from backend.app.database.repositories.artwork_repository import ArtworkRepository

from . import maintenance
from .backfill import ArtworkBackfillResult, ArtworkBackfillService, ArtworkBackfillSummary
from .cache import ArtworkCacheResult, ArtworkCacheService


def backfill_missing_artwork(
    session: Session,
    *,
    media_dir: str,
    apply: bool = False,
    limit: int | None = None,
    album_ids: list[int] | None = None,
    cache_local: bool = True,
) -> tuple[ArtworkBackfillSummary, list[ArtworkBackfillResult]]:
    """Look up missing covers using an open session with no active transaction."""
    service = ArtworkBackfillService(media_dir=media_dir)
    return service.backfill_missing_artwork(
        ArtworkRepository(session),
        apply=apply,
        limit=limit,
        album_ids=album_ids,
        cache_local=cache_local,
    )


def cache_catalog_artwork(
    session: Session, *, media_dir: str, existing_only: bool = False,
) -> list[ArtworkCacheResult]:
    """Cache catalog covers using an open session with no active transaction."""
    return maintenance.cache_catalog_artwork(
        ArtworkRepository(session), ArtworkCacheService(media_dir), existing_only=existing_only,
    )
