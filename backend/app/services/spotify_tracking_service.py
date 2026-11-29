"""Run Spotify tracking from HTTP or standalone jobs and emit correlated outcomes."""

from pathlib import Path
import time
import traceback
import uuid

import structlog
from requests.exceptions import Timeout as RequestsTimeout
from spotipy.exceptions import SpotifyException
from structlog.contextvars import bound_contextvars

import utils as util
from backend.app.authorization import AuthorizedProfile
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.user_repository import DEFAULT_USER_SLUG
from backend.app.job_database import job_session_factory
from backend.app.persistence_logging import database_error_fields
from backend.app.services.spotify_access_service import SpotifySyncAccessUnavailable
from backend.app.services.spotify_tracking.models import (
    TrackingConflict, TrackingDisconnected, TrackingFailed, TrackingProfileNotFound,
)
from backend.app.services.spotify_tracking.workflow import OpenSession, _ScheduledTrackingTarget, run_tracking
from spotify_manager import SpotifyAPI


logger = structlog.get_logger(__name__)

_EXPECTED_ERRORS = (
    TrackingConflict, TrackingDisconnected, TrackingProfileNotFound, SpotifySyncAccessUnavailable,
)
_BATCH_ERRORS = (*_EXPECTED_ERRORS, TrackingFailed)


def run_tracking_for_default_user() -> dict[str, int]:
    with job_session_factory() as sessions:
        return sync_scheduled_profile(DEFAULT_USER_SLUG, open_session=sessions)


def run_tracking_for_all_users() -> dict[str, dict[str, int | str]]:
    """Reuse one engine for the job and isolate each profile's outcome."""
    results: dict[str, dict[str, int | str]] = {}
    with job_session_factory() as sessions:
        with sessions() as session:
            users = SpotifyCredentialsRepository(session).users_with_credentials()
            user_slugs = [user.slug for user in users]

        for user_slug in user_slugs:
            try:
                results[user_slug] = sync_scheduled_profile(user_slug, open_session=sessions)
            except _BATCH_ERRORS as exc:
                results[user_slug] = {"error": str(exc)}
    return results


def sync_owned_profile(profile: AuthorizedProfile, *, open_session: OpenSession) -> dict[str, int]:
    """Sync the exact profile authorized for this owner request."""
    if not isinstance(profile, AuthorizedProfile):
        raise TypeError("Manual Spotify sync requires an authorized profile.")
    return _sync(profile, open_session)


def sync_scheduled_profile(user_slug: str, *, open_session: OpenSession) -> dict[str, int]:
    """Sync an eligible profile selected by a trusted job."""
    if not isinstance(user_slug, str):
        raise TypeError("Scheduled Spotify sync requires a profile slug.")
    return _sync(_ScheduledTrackingTarget(user_slug), open_session)


def _sync(
    target: AuthorizedProfile | _ScheduledTrackingTarget, open_session: OpenSession,
) -> dict[str, int]:
    started = time.perf_counter()
    with bound_contextvars(
        sync_run_id=uuid.uuid4().hex, user_id=None, sync_phase="initialize", checkpoint_committed=False,
    ):
        try:
            result = run_tracking(target, open_session, _spotify_client)
        except _EXPECTED_ERRORS as exc:
            logger.info(
                "spotify_sync_failed", duration_ms=_duration_ms(started),
                failure_category="conflict" if isinstance(exc, TrackingConflict) else "ineligible",
            )
            raise
        except Exception as exc:
            _log_unexpected_failure(started, exc)
            raise TrackingFailed() from None
        logger.info("spotify_sync_completed", duration_ms=_duration_ms(started), **result)
        return result


def _spotify_client(refresh_token: str) -> SpotifyAPI:
    credentials = util.get_local_credentials()
    credentials["refresh_token"] = refresh_token
    return SpotifyAPI(credentials)


def _log_unexpected_failure(started: float, exc: Exception) -> None:
    status_code = exc.http_status if isinstance(exc, SpotifyException) else None
    category = "other"
    if status_code == 429:
        category = "rate_limited"
    elif isinstance(exc, (TimeoutError, RequestsTimeout)):
        category = "timeout"
    # Keep stack locations without exception text, SQL arguments, or provider payloads.
    logger.error(
        "spotify_sync_failed", duration_ms=_duration_ms(started), failure_category=category,
        status_code=status_code, error_type=type(exc).__name__,
        stack="\n".join(
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
            for frame in traceback.extract_tb(exc.__traceback__)
        ),
        **database_error_fields(exc),
    )


def _duration_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 3)
