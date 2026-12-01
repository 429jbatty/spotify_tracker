"""Log a metadata refresh at the boundary that persists its result."""
import structlog

import metadata_refresh_service
from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_operation_targets import AlbumTarget
from backend.app.database.repositories.album_records import catalog_record
from backend.app.services.auth.entrypoints import begin_profile_write, read_profile_snapshot

logger = structlog.get_logger(__name__)


def refresh_album(
    profile: AuthorizedProfile, sessions: SessionFactory, album_id: int, spotify_url: str | None = None,
) -> dict:
    with sessions() as session:
        library = AlbumLibrary(session, read_profile_snapshot(session, profile))
        album = library.require_member(album_id)
        target = AlbumTarget.from_album(album)
        artist, title = album.artist, album.name

    try:
        provider_record = metadata_refresh_service.fetch_refreshed_metadata(artist, title, spotify_url=spotify_url)
        with sessions() as session:
            library = AlbumLibrary(session, begin_profile_write(session, profile))
            try:
                current = library.require_member(album_id)
            except KeyError as exc:
                raise ValueError("The album changed during metadata lookup. Please try again.") from exc
            if AlbumTarget.from_album(current) != target:
                raise ValueError("The album changed during metadata lookup. Please try again.")
            refreshed, warnings = metadata_refresh_service.merge_refreshed_metadata(
                catalog_record(current), provider_record,
            )
            result = library.replace_metadata(album_id, refreshed)
    except Exception as exc:
        reason = metadata_refresh_service.classify_refresh_error(exc)
        logger.warning("album_metadata_refresh_failed", album_id=album_id, reason=reason, error_type=type(exc).__name__)
        raise
    logger.info("album_metadata_refreshed", album_id=album_id, warning_count=len(warnings))
    return result
