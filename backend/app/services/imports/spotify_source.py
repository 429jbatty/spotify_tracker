"""Queue Spotify ZIP uploads with their original file evidence."""

import hashlib
import os

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.schemas import ImportCommitResponse
from backend.app.services.auth.entrypoints import require_current_profile
from backend.app.services.imports.acquisition_receipts import queue_response
from backend.app.services.listening.plays import utc_us


def create_spotify_import_session(
    sessions: SessionFactory,
    profile: AuthorizedProfile,
    *,
    artifact_path: str,
    original_filename: str | None,
) -> ImportCommitResponse:
    """Record the upload and return a queued receipt without parsing the archive.

    Args:
        sessions: Application session factory.
        profile: Authorized destination profile.
        artifact_path: Private path to the staged upload.
        original_filename: User-facing filename from the multipart request.
    """
    size = os.path.getsize(artifact_path)
    file_hash = file_sha256(artifact_path)
    with sessions() as session, listening_write(session):
        user = require_current_profile(session, profile)
        sources = IngestionSourceRepository(session)
        duplicate = sources.spotify_archive_duplicate(user.id, file_hash)
        row = sources.create(
            user.id, provider="spotify", kind="import", transport="upload", now_us=utc_us(),
            receipt={"artifact_path": artifact_path, "file_sha256": file_hash, "file_size_bytes": size,
                     "original_filename": original_filename, "duplicate_of_import_session_id": duplicate,
                     "session_name": f"Spotify import from {original_filename}" if original_filename else "Spotify import"},
        )
        return queue_response(row)


def file_sha256(path):
    """Hash an upload in bounded chunks outside the write transaction.

    Args:
        path: Private path to the staged upload.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
