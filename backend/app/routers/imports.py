"""Validate owned import requests and dispatch background acquisition workers."""

import logging
import threading
import time
import uuid
from pathlib import Path

import structlog
from fastapi import APIRouter, File, HTTPException, UploadFile, status
from structlog.contextvars import bound_contextvars, get_contextvars

from backend.app.observability import observed, current_operation, set_fields
from backend.app.observability.measurements import measured

from backend.app.config import get_settings
from backend.app.database.engine import SessionFactory
from backend.app.dependencies import AppSession, AppSessions, DetachedOwnedProfile, OwnedProfile
from backend.app.schemas import (
    ImportCommitResponse,
    ImportPreviewRequest,
    ImportPreviewResponse,
    ImportSessionLogEntry,
    ImportSessionSummary,
)
from backend.app.services.imports import entrypoints as import_service
from backend.app.services.imports import review as import_review


router = APIRouter(prefix="/users/{user_slug}/imports", tags=["imports"])
logger = logging.getLogger(__name__)
SPOTIFY_ZIP_CONTENT_TYPES = {
    "application/zip",
    "application/x-zip-compressed",
    "application/octet-stream",
}


def _run_import_background_worker(import_session_id: int, session_factory: SessionFactory, context=None) -> None:
    with bound_contextvars(import_session_id=import_session_id, **(context or {})):
        try:
            with session_factory() as session:
                import_service.run_import_session(session, import_session_id)
        except Exception as exc:
            if not getattr(exc, "_albumary_import_logged", False):
                structlog.get_logger(__name__).exception("import_failed")


def _start_import_background_worker(import_session_id: int, session_factory: SessionFactory) -> None:
    parent = current_operation()
    bound = get_contextvars()
    context = {"trigger": bound.get("trigger", "import"), "request_id": bound.get("request_id"),
               "caused_by_operation_id": parent.operation_id if parent else None,
               "dispatch_started_monotonic": time.perf_counter()}
    thread = threading.Thread(
        target=_run_import_background_worker,
        args=(import_session_id, session_factory, context),
        daemon=True,
    )
    thread.start()


def resume_interrupted_imports(session_factory: SessionFactory) -> None:
    with session_factory() as session:
        import_session_ids = import_service.resumable_import_session_ids(session)
    for import_session_id in import_session_ids:
        logger.info("Auto-resuming import session %s.", import_session_id)
        with bound_contextvars(trigger="recovery"):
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
@observed("import_dispatch", trigger="import", context=lambda session, session_factory, profile, request: {"user_id": profile.profile_id, "source_provider": "lastfm", "source_kind": "import", "source_transport": "poll"})
def commit_user_import(
    session: AppSession,
    session_factory: AppSessions,
    profile: OwnedProfile,
    request: ImportPreviewRequest,
) -> ImportCommitResponse:
    try:
        response = import_service.commit_import(session, profile, request)
        set_fields(import_session_id=response.import_session_id)
        _start_import_background_worker(response.import_session_id, session_factory)
        return response
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post("/spotify/upload", response_model=ImportCommitResponse)
@observed("import_dispatch", trigger="import", context=lambda profile, session_factory, file: {"user_id": profile.profile_id, "source_provider": "spotify", "source_kind": "import", "source_transport": "upload"})
def upload_spotify_import(
    profile: DetachedOwnedProfile,
    session_factory: AppSessions,
    file: UploadFile = File(...),
) -> ImportCommitResponse:
    """Stage an owned Spotify archive and dispatch processing after queueing.

    Args:
        profile: Detached owner identity rechecked while creating the receipt.
        session_factory: Application factory for receipt creation and the worker.
        file: Multipart Spotify Extended Streaming History ZIP.
    """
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

    set_fields(import_session_id=response.import_session_id)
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


@measured("store_upload", detail=True)
def _store_spotify_zip_upload(file: UploadFile) -> Path:
    """Copy a size-limited upload to a unique temporary artifact.

    Args:
        file: Submitted ZIP upload to validate and copy.

    Returns:
        The artifact path owned by the caller until the receipt is queued.
    """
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


@router.get("/{import_session_id}/review", response_model=list[import_review.ImportConflict])
def review_user_import(session: AppSession, profile: OwnedProfile, import_session_id: int):
    """List actionable conflicts in one owned receipt."""
    try:
        return import_review.conflicts(session, profile.profile_id, import_session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{import_session_id}/review/{event_id}/dismiss", status_code=204)
def dismiss_user_import_conflict(profile: DetachedOwnedProfile, sessions: AppSessions,
                                 import_session_id: int, event_id: int):
    """Retain a conflicting report while excluding it from future completion."""
    try:
        with sessions() as session:
            import_review.dismiss(session, profile, import_session_id, event_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{import_session_id}/review/legacy/{candidate_id}/dismiss", status_code=204)
def dismiss_legacy_import_candidate(profile: DetachedOwnedProfile, sessions: AppSessions,
                                    import_session_id: int, candidate_id: int):
    """Dismiss one migrated candidate while retaining its original diagnostic."""
    try:
        with sessions() as session:
            import_review.dismiss_legacy(session, profile, import_session_id, candidate_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
