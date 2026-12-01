import logging
import threading
import uuid
from pathlib import Path

import structlog
from fastapi import APIRouter, File, HTTPException, UploadFile, status
from structlog.contextvars import bound_contextvars

from backend.app.config import get_settings
from backend.app.database.engine import SessionFactory
from backend.app.dependencies import AppSession, AppSessions, DetachedOwnedProfile, OwnedProfile
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.schemas import (
    CompletedAlbum,
    ImportCommitResponse,
    ImportDeleteResponse,
    ImportPreviewRequest,
    ImportPreviewResponse,
    ImportResolveRequest,
    ImportReviewItem,
    SpotifyImportDiagnosticsResponse,
    ImportSessionLogEntry,
    ImportSessionSummary,
)
from backend.app.services.imports import entrypoints as import_service
from backend.app.services.auth import entrypoints as auth


router = APIRouter(prefix="/users/{user_slug}/imports", tags=["imports"])
logger = logging.getLogger(__name__)
SPOTIFY_ZIP_CONTENT_TYPES = {
    "application/zip",
    "application/x-zip-compressed",
    "application/octet-stream",
}


def _run_import_background_worker(import_session_id: int, session_factory: SessionFactory) -> None:
    with bound_contextvars(import_session_id=import_session_id):
        try:
            with session_factory() as session:
                import_service.run_import_session(session, import_session_id)
        except Exception as exc:
            if not getattr(exc, "_albumary_import_logged", False):
                structlog.get_logger(__name__).exception("import_failed")


def _start_import_background_worker(import_session_id: int, session_factory: SessionFactory) -> None:
    thread = threading.Thread(
        target=_run_import_background_worker,
        args=(import_session_id, session_factory),
        daemon=True,
    )
    thread.start()


def resume_interrupted_imports(session_factory: SessionFactory) -> None:
    with session_factory() as session:
        import_session_ids = import_service.resumable_import_session_ids(session)
    for import_session_id in import_session_ids:
        logger.info("Auto-resuming import session %s.", import_session_id)
        _start_import_background_worker(import_session_id, session_factory)


@router.post("/preview", response_model=ImportPreviewResponse)
def preview_user_import(
    profile: DetachedOwnedProfile,
    sessions: AppSessions,
    request: ImportPreviewRequest,
) -> ImportPreviewResponse:
    try:
        return import_service.preview_import(profile, sessions, request)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post("/commit", response_model=ImportCommitResponse)
def commit_user_import(
    session: AppSession,
    session_factory: AppSessions,
    profile: OwnedProfile,
    request: ImportPreviewRequest,
) -> ImportCommitResponse:
    try:
        response = import_service.commit_import(session, profile, request)
        _start_import_background_worker(response.import_session_id, session_factory)
        return response
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post("/spotify/upload", response_model=ImportCommitResponse)
def upload_spotify_import(
    profile: DetachedOwnedProfile,
    session_factory: AppSessions,
    file: UploadFile = File(...),
) -> ImportCommitResponse:
    # A single synchronous request worker owns the file through queueing and dispatch.
    try:
        artifact_path = _store_spotify_zip_upload(file)
        try:
            response = import_service.create_spotify_import_session(
                session_factory, profile, artifact_path=str(artifact_path), original_filename=file.filename,
            )
        except BaseException:
            artifact_path.unlink(missing_ok=True)
            raise
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    _start_import_background_worker(response.import_session_id, session_factory)
    if response.duplicate_of_import_session_id is not None:
        structlog.get_logger(__name__).warning(
            "spotify_import_duplicate_archive", user_id=profile.profile_id,
            import_session_id=response.import_session_id,
            duplicate_of_session_id=response.duplicate_of_import_session_id,
        )
    return response


@router.get("", response_model=list[ImportSessionSummary])
def list_user_imports(
    session: AppSession,
    profile: OwnedProfile,
) -> list[ImportSessionSummary]:
    try:
        return import_service.import_history(session, profile.profile_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/{import_session_id}/logs", response_model=list[ImportSessionLogEntry])
def list_user_import_logs(
    session: AppSession,
    profile: OwnedProfile,
    import_session_id: int,
    limit: int = 100,
    order: str = "asc",
) -> list[ImportSessionLogEntry]:
    try:
        return import_service.import_session_logs(
            session,
            profile.profile_id,
            import_session_id,
            limit=limit,
            order=order,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/{import_session_id}/diagnostics", response_model=SpotifyImportDiagnosticsResponse)
def get_spotify_import_diagnostics(
    session: AppSession,
    profile: OwnedProfile,
    import_session_id: int,
    artist: str,
    album: str,
) -> SpotifyImportDiagnosticsResponse:
    try:
        repository = AlbumLibrary(session, auth.require_current_profile(session, profile))
        return import_service.spotify_import_diagnostics(
            session,
            repository,
            import_session_id,
            artist=artist,
            album=album,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


def _store_spotify_zip_upload(file: UploadFile) -> Path:
    settings = get_settings()
    filename = file.filename or ""
    if not filename.casefold().endswith(".zip"):
        raise ValueError("Upload a Spotify .zip file.")
    if file.content_type and file.content_type not in SPOTIFY_ZIP_CONTENT_TYPES:
        raise ValueError("Upload must be a ZIP archive.")

    upload_dir = Path(settings.data_dir) / "import_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = upload_dir / f"spotify-{uuid.uuid4().hex}.zip"
    max_bytes = settings.spotify_import_max_zip_bytes
    bytes_written = 0

    try:
        try:
            with artifact_path.open("wb") as output:
                while chunk := file.file.read(1024 * 1024):
                    bytes_written += len(chunk)
                    if bytes_written > max_bytes:
                        raise ValueError("Spotify ZIP upload is too large.")
                    output.write(chunk)
        finally:
            file.file.close()
        if bytes_written == 0:
            raise ValueError("Spotify ZIP upload is empty.")
    except BaseException:
        artifact_path.unlink(missing_ok=True)
        raise

    return artifact_path


@router.get("/review", response_model=list[ImportReviewItem])
def list_user_import_review(
    session: AppSession,
    profile: OwnedProfile,
) -> list[ImportReviewItem]:
    try:
        return import_service.unresolved_review_items(session, profile.profile_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/review/{review_item_id}/resolve", response_model=CompletedAlbum)
def resolve_user_import_review(
    session: AppSession,
    profile: OwnedProfile,
    review_item_id: int,
    request: ImportResolveRequest,
) -> CompletedAlbum:
    try:
        return import_service.resolve_review_item(
            session,
            profile,
            review_item_id,
            request,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.delete("/{import_session_id}", response_model=ImportDeleteResponse)
def delete_user_import(
    session: AppSession,
    profile: OwnedProfile,
    import_session_id: int,
) -> ImportDeleteResponse:
    try:
        auth.begin_profile_write(session, profile)
        return import_service.delete_import_session(
            session,
            profile.profile_id,
            import_session_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
