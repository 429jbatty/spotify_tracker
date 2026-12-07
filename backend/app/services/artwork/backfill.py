"""Coordinate artwork lookup, caching, and catalog updates for a batch."""

from dataclasses import asdict, dataclass
from typing import Callable

import structlog

from backend.app.clients import musicbrainz as mb
from backend.app.database.repositories.artwork_repository import ArtworkRepository
from backend.app.database.transactions import begin_read
from backend.app.persistence_logging import database_error_fields

from .cache import ArtworkCacheService
from .maintenance import ARTWORK_CHANGED, apply_artwork

logger = structlog.get_logger(__name__)


@dataclass
class ArtworkBackfillResult:
    album_id: int
    album_key: str
    status: str
    remote_image_url: str | None = None
    local_image_path: str | None = None
    error: str | None = None


@dataclass
class ArtworkBackfillSummary:
    total: int = 0
    updated: int = 0
    dry_run_updates: int = 0
    skipped: int = 0
    unchanged: int = 0
    failed: int = 0
    cached: int = 0
    cache_failed: int = 0


CoverArtLookup = Callable[[str | None, str | None], str | None]


class ArtworkBackfillService:
    def __init__(
        self,
        *,
        media_dir: str,
        cover_art_lookup: CoverArtLookup | None = None,
        cache_service: ArtworkCacheService | None = None,
    ):
        self.cover_art_lookup = cover_art_lookup or mb.get_cover_art_url
        self.cache_service = cache_service or ArtworkCacheService(media_dir)

    def backfill_missing_artwork(
        self,
        catalog: ArtworkRepository,
        *,
        apply: bool = False,
        limit: int | None = None,
        album_ids: list[int] | None = None,
        cache_local: bool = True,
    ) -> tuple[ArtworkBackfillSummary, list[ArtworkBackfillResult]]:
        """Find missing covers and optionally apply each guarded update.

        Args:
            catalog: Artwork repository with an idle session.
            apply: Persist each prepared change when true.
            limit: Optional maximum number of selected albums.
            album_ids: Explicit catalog scope or None for the missing-cover inventory.
            cache_local: Cache the found cover locally when applying changes.

        Returns:
            Batch summary and the result for each selected album.
        """
        results: list[ArtworkBackfillResult] = []
        summary = ArtworkBackfillSummary()
        stage = "select"
        try:
            with catalog.session.begin():
                begin_read(catalog.session)
                albums = catalog.artwork_backfill_candidates(ids=album_ids, limit=limit)
            summary.total = len(albums)
            stage = "process"
            for album in albums:
                result = self._backfill_album(
                    catalog,
                    album,
                    apply=apply,
                    cache_local=cache_local,
                )
                results.append(result)
                _apply_result_to_summary(summary, result)
        except Exception as exc:
            logger.error(
                "artwork_backfill_failed", mode="apply" if apply else "preview",
                stage=stage, processed=len(results), error_type=type(exc).__name__,
                partial_commits_possible=apply and stage == "process",
                **asdict(summary), **database_error_fields(exc),
            )
            raise
        logger.info(
            "artwork_backfill_completed", mode="apply" if apply else "preview",
            processed=len(results), **asdict(summary),
        )
        return summary, results

    def _backfill_album(
        self,
        catalog: ArtworkRepository,
        album: dict,
        *,
        apply: bool,
        cache_local: bool,
    ) -> ArtworkBackfillResult:
        """Discover and optionally save the cover for a selected album.

        Args:
            catalog: Artwork repository used for the guarded write.
            album: Detached artwork snapshot with the stable album ID and MBIDs.
            apply: Save the prepared update when true.
            cache_local: Cache the found cover locally when applying the update.
        """
        album_id = album["id"]
        album_key = album["album_key"]
        release_mbid = album.get("release_mbid")
        release_group_mbid = album.get("release_group_mbid")

        if album.get("image_url") or album.get("remote_image_url"):
            return ArtworkBackfillResult(
                album_id=album_id,
                album_key=album_key,
                status="skipped",
                error="Album already has remote artwork.",
            )
        if not release_mbid and not release_group_mbid:
            return ArtworkBackfillResult(
                album_id=album_id,
                album_key=album_key,
                status="skipped",
                error="Album has no MusicBrainz release or release-group MBID.",
            )

        try:
            remote_image_url = self.cover_art_lookup(release_mbid, release_group_mbid)
        except Exception as exc:
            logger.warning("artwork_lookup_failed", album_id=album_id, error_type=type(exc).__name__)
            return ArtworkBackfillResult(
                album_id=album_id,
                album_key=album_key,
                status="failed",
                error=str(exc),
            )

        if not remote_image_url:
            return ArtworkBackfillResult(
                album_id=album_id,
                album_key=album_key,
                status="unchanged",
                error="No artwork found.",
            )

        if not apply:
            return ArtworkBackfillResult(
                album_id=album_id,
                album_key=album_key,
                status="dry_run_update",
                remote_image_url=remote_image_url,
            )

        local_image_path = None
        cache_error = None
        if cache_local:
            cache_result = self.cache_service.cache_album_artwork({
                **album, "image_url": remote_image_url, "remote_image_url": remote_image_url,
            })
            if cache_result.optimized:
                local_image_path = cache_result.local_image_path
            else:
                cache_error = cache_result.error or "Artwork could not be cached."

        if not apply_artwork(catalog, album, remote_url=remote_image_url, local_path=local_image_path):
            return ArtworkBackfillResult(
                album_id=album_id, album_key=album_key, status="skipped", error=ARTWORK_CHANGED,
            )

        return ArtworkBackfillResult(
            album_id=album_id,
            album_key=album_key,
            status="updated_cache_failed" if cache_error else "updated",
            remote_image_url=remote_image_url,
            local_image_path=local_image_path,
            error=cache_error,
        )


def _apply_result_to_summary(
    summary: ArtworkBackfillSummary,
    result: ArtworkBackfillResult,
) -> None:
    if result.status == "updated":
        summary.updated += 1
        if result.local_image_path:
            summary.cached += 1
    elif result.status == "updated_cache_failed":
        summary.updated += 1
        summary.cache_failed += 1
    elif result.status == "dry_run_update":
        summary.dry_run_updates += 1
    elif result.status == "skipped":
        summary.skipped += 1
    elif result.status == "unchanged":
        summary.unchanged += 1
    elif result.status == "failed":
        summary.failed += 1
