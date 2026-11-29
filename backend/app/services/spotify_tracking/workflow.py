"""Coordinate snapshot, provider work, and atomic checkpoint for Spotify sync."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timezone

from sqlalchemy.orm import Session
import structlog
from structlog.contextvars import bind_contextvars

from backend.app.database.repositories.credit_repository import CreditRepository
from backend.app.database.repositories.spotify_tracking_records import (
    TrackingGuard, TrackingIdentityConflict, TrackingSnapshot,
)
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository
from backend.app.persistence_logging import database_error_fields
from backend.app.services.spotify_access_service import (
    SPOTIFY_SYNC_UNAVAILABLE_MESSAGE, SpotifySyncAccessUnavailable,
)
from backend.app.services.spotify_tracking.derive import prepare_tracking
from backend.app.services.spotify_tracking.models import (
    PreparedTracking, TrackingConflict, TrackingDisconnected, TrackingFailed,
    TrackingProfileNotFound,
)
from spotify_manager import SpotifyAPI


OpenSession = Callable[[], AbstractContextManager[Session]]
SpotifyClient = Callable[[str], SpotifyAPI]
logger = structlog.get_logger(__name__)


def run_tracking(
    user_slug: str,
    open_session: OpenSession,
    spotify_client: SpotifyClient,
    *,
    profile_id: int | None,
    actor_account_id: int | None,
) -> dict[str, int]:
    """Read a snapshot, prepare outside the database session, then checkpoint."""
    bind_contextvars(sync_phase="read_snapshot")
    snapshot = _load_snapshot(open_session, user_slug, profile_id, actor_account_id)
    guard = snapshot.guard
    bind_contextvars(user_id=guard.user_id)
    logger.info("spotify_sync_started")

    try:
        bind_contextvars(sync_phase="initialize_spotify_client")
        prepared = prepare_tracking(snapshot, spotify_client(snapshot.refresh_token))
        bind_contextvars(sync_phase="checkpoint")
        return _checkpoint(open_session, snapshot, prepared, profile_id, actor_account_id)
    except TrackingIdentityConflict:
        # Ambiguity also rolls back the whole checkpoint. The current API
        # reports the same conflict for persistent ambiguity and a stale run.
        raise TrackingConflict() from None
    except TrackingConflict:
        raise
    except Exception:
        _record_failure(open_session, snapshot, profile_id, actor_account_id)
        raise


def _load_snapshot(
    open_session: OpenSession, user_slug: str, profile_id: int | None,
    actor_account_id: int | None,
) -> TrackingSnapshot:
    """Read credentials, progress, and membership identities consistently."""
    while True:
        with open_session() as session:
            repository = SpotifyTrackingRepository(session)
            repository.begin_read()
            snapshot = repository.read_snapshot(user_slug)
            if snapshot is not None:
                bind_contextvars(user_id=snapshot.guard.user_id)
            guard = _validate_initial(
                snapshot.guard if snapshot is not None else None, user_slug, profile_id, actor_account_id,
            )
            if not snapshot.refresh_token:
                raise TrackingDisconnected("Spotify refresh token is missing.")
            if snapshot.account.is_recorded and snapshot.account.spotify_user_id != guard.spotify_user_id:
                raise TrackingConflict()
            if guard.generation is not None:
                return snapshot

        # Older profiles may lack a generation. Initialize it under the write
        # lock, then read the full snapshot again in a fresh transaction.
        with open_session() as session:
            repository = SpotifyTrackingRepository(session)
            repository.begin_write()
            current = _validate_initial(repository.read_guard(user_slug), user_slug, profile_id, actor_account_id)
            if current.generation is None:
                repository.stage_generation(current.user_id)
                session.commit()


def _validate_initial(
    guard: TrackingGuard | None, user_slug: str, profile_id: int | None, actor_account_id: int | None,
) -> TrackingGuard:
    if profile_id is not None and (
        guard is None or guard.user_id != profile_id or guard.owner_account_id != actor_account_id
    ):
        raise TrackingConflict()
    if guard is None:
        raise TrackingProfileNotFound(f"User not found: {user_slug}")
    if not guard.is_active or not guard.spotify_sync_enabled:
        raise SpotifySyncAccessUnavailable(SPOTIFY_SYNC_UNAVAILABLE_MESSAGE)
    if not guard.has_credentials:
        raise TrackingDisconnected("Spotify is not connected for this user.")
    return guard


def _guard_matches(
    current: TrackingGuard | None, captured: TrackingGuard, profile_id: int | None,
    actor_account_id: int | None,
) -> bool:
    """Recheck eligibility and current ownership for an owner-initiated run."""
    return (
        current is not None
        and current.user_id == captured.user_id
        and current.is_active
        and current.spotify_sync_enabled
        and current.has_credentials
        and current.spotify_user_id == captured.spotify_user_id
        and current.generation == captured.generation
        and (
            profile_id is None
            or (current.user_id == profile_id and current.owner_account_id == actor_account_id)
        )
    )


def _checkpoint(
    open_session: OpenSession, snapshot: TrackingSnapshot, prepared: PreparedTracking,
    profile_id: int | None, actor_account_id: int | None,
) -> dict[str, int]:
    """Revalidate under the write lock and commit listens, progress, and status together."""
    guard = snapshot.guard
    with open_session() as session:
        repository = SpotifyTrackingRepository(session)
        repository.begin_write()
        if not _guard_matches(repository.read_guard(guard.user_slug), guard, profile_id, actor_account_id):
            raise TrackingConflict()
        if repository.read_checkpoint_account(guard.user_id) != snapshot.account:
            raise TrackingConflict()

        membership_count = 0
        new_catalog_ids = []
        for intent in prepared.completions:
            staged = repository.stage_completed_listen(
                guard.user_id, artist=intent.artist, title=intent.title, listened_at=intent.listened_at,
                metadata=intent.metadata, repeat_hint=intent.repeat_hint,
                previous_memberships=snapshot.memberships.values(),
            )
            membership_count += staged.membership_added
            if staged.catalog_added:
                new_catalog_ids.append(staged.album_id)
        if new_catalog_ids:
            CreditRepository(session).stage_changed_album_credits(new_catalog_ids)

        repository.stage_progress(guard.user_id, cursor=prepared.cursor, partials=prepared.partials)
        repository.stage_checkpoint_account(guard.user_id, guard.spotify_user_id)
        bind_contextvars(sync_phase="stage_sync_success")
        repository.stage_sync_success(guard.user_id, synced_at=datetime.now(timezone.utc).isoformat())
        repository.stage_generation(guard.user_id)
        bind_contextvars(sync_phase="commit_checkpoint")
        session.commit()

    bind_contextvars(checkpoint_committed=True)
    return {
        "tracks_fetched": prepared.tracks_fetched,
        "completed_albums": len(prepared.completions),
        "net_album_count_change": membership_count,
    }


def _record_failure(
    open_session: OpenSession, snapshot: TrackingSnapshot,
    profile_id: int | None, actor_account_id: int | None,
) -> None:
    """Record an unexpected failure while the run still owns its checkpoint version."""
    guard = snapshot.guard
    try:
        with open_session() as session:
            repository = SpotifyTrackingRepository(session)
            repository.begin_write()
            if not _guard_matches(repository.read_guard(guard.user_slug), guard, profile_id, actor_account_id):
                return
            if repository.read_checkpoint_account(guard.user_id) != snapshot.account:
                return
            repository.stage_sync_error(guard.user_id, message=str(TrackingFailed()))
            session.commit()
    except Exception as exc:
        logger.warning(
            "spotify_sync_error_status_write_failed", error_type=type(exc).__name__,
            **database_error_fields(exc),
        )
