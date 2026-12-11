"""Acquire one Spotify recent-play page and fence its atomic checkpoint."""

from dataclasses import dataclass, field
from pathlib import Path
import time
import traceback
import uuid

import structlog
from requests.exceptions import Timeout as RequestsTimeout
from spotipy.exceptions import SpotifyException
from structlog.contextvars import bind_contextvars, bound_contextvars

from backend.app.authorization import AuthorizedProfile
from backend.app.clients.spotify_user import RECENT_PLAY_LIMIT, create_user_spotify_client
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceConflict, SourceSnapshot
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read
from backend.app.persistence_logging import database_error_fields
from backend.app.services.listening.ingestion import AcquisitionBatch, stage_acquisition
from backend.app.services.listening.plays import AcceptedPlay, PlayCandidate, iso_time, utc_us, validate_play
from backend.app.services.listening.adapters.spotify import parse_recent_play
from backend.app.services.spotify_access_service import SpotifySyncAccessUnavailable, require_spotify_sync_access
from backend.app.services.listening.resolution import run_due_resolution
from backend.app.services.tracking.models import OpenSession, PollAcquisition, PollCounts, ScheduledPollTarget


from backend.app.observability import operation, observed, current_operation, set_fields, count, stage
from backend.app.observability.measurements import measured

logger = structlog.get_logger(__name__)


class TrackingConflict(Exception):
    """The checkpoint was rejected because its captured state was stale."""

    def __init__(self):
        super().__init__("Spotify sync state changed. Please try again.")


class TrackingDisconnected(LookupError):
    """The profile does not have usable Spotify credentials."""


class TrackingFailed(RuntimeError):
    """An unexpected tracking failure with an application-controlled message."""

    def __init__(self):
        super().__init__("Spotify sync failed. Please try again.")


_EXPECTED_ERRORS = (TrackingConflict, TrackingDisconnected, SpotifySyncAccessUnavailable)


@dataclass(frozen=True)
class PollSnapshot:
    """Detached profile and source identity with protected access material."""

    source: SourceSnapshot
    profile_uuid: str
    owner_account_id: int | None
    account_key: str
    refresh_token: str = field(repr=False)


def _load_snapshot(session, target):
    """Read eligible profile authority, protected credentials and source state.

    Args:
        session: Caller-owned read or write transaction.
        target: Owner authorization or scheduled profile.
    """
    users = UserRepository(session)
    if isinstance(target, AuthorizedProfile):
        user = users.find_owned_identity(target)
        if user is None:
            raise TrackingConflict()
    else:
        user = users.get_user_by_id(target.user_id)
        if user is None:
            raise TrackingConflict()
    bind_contextvars(user_id=user.id)
    set_fields(user_id=user.id)
    require_spotify_sync_access(user)
    credentials = SpotifyCredentialsRepository(session).get_for_user(user.id)
    if credentials is None or not credentials.refresh_token or not credentials.spotify_user_id:
        raise TrackingDisconnected("Spotify is not connected for this user.")
    sources = IngestionSourceRepository(session)
    if isinstance(target, ScheduledPollTarget):
        try:
            source = sources.require_acquiring(target.user_id, target.source_id)
        except (KeyError, SourceConflict) as exc:
            raise TrackingConflict() from exc
        if (source.incarnation, source.generation, source.kind, source.provider, source.transport) != (
            target.incarnation, target.generation, "connection", "spotify", "poll",
        ) or (target.provider, target.transport) != ("spotify", "poll"):
            raise TrackingConflict()
    else:
        source = sources.polling_connection(user.id, "spotify")
    if source is None or credentials.spotify_user_id != source.account_key:
        raise TrackingConflict()
    set_fields(source_id=source.id, source_kind="connection", source_provider="spotify", source_transport="poll")
    return PollSnapshot(SourceSnapshot.capture(source), user.profile_uuid, user.owner_account_id, source.account_key, credentials.refresh_token)


def _guard_snapshot(session, target, expected):
    """Reject a worker whose profile, credentials or source changed off-lock.

    Args:
        session: Fresh listening write transaction.
        target: Owner authorization or scheduled profile.
        expected: Detached snapshot taken before the provider request.
    """
    try:
        current = _load_snapshot(session, target)
    except (TrackingDisconnected, SpotifySyncAccessUnavailable) as exc:
        raise TrackingConflict() from exc
    if current != expected:
        raise TrackingConflict()


def _record_failure(open_session, snapshot, target):
    """Record a sanitized error only for the still-current connection.

    Args:
        open_session: Factory for a fresh write unit.
        snapshot: Detached state of the failed run.
        target: Owner authorization or scheduled profile.
    """
    try:
        with open_session() as session, listening_write(session):
            _guard_snapshot(session, target, snapshot)
            SpotifyCredentialsRepository(session).stage_sync_error(
                snapshot.source.user_id, message="Spotify sync failed. Please try again.",
            )
    except TrackingConflict:
        return
    except Exception as exc:
        logger.warning("spotify_sync_error_status_write_failed", error_type=type(exc).__name__, **database_error_fields(exc))


@dataclass(frozen=True)
class SpotifyCursor:
    """Inclusive lower bound for the next Spotify acquisition."""

    after_us: int | None

    @classmethod
    def from_checkpoint(cls, checkpoint):
        """Decode the connection's previous cursor.

        Args:
            checkpoint: Persisted source checkpoint, if one has committed.

        Returns:
            Cursor with the connection's saved inclusive lower bound.
        """
        return cls((checkpoint or {}).get("after_us"))

    def checkpoint(self):
        """Encode the cursor after verifying the provider account."""
        return {"after_us": self.after_us, "account_verified": True}


class SpotifyPoll:
    """Acquire and checkpoint one Spotify recent-play page."""

    def __init__(self, open_session, client_factory, parse, writer):
        """Compose one Spotify polling workflow.

        Args:
            open_session: Factory for independent read and write units.
            client_factory: Client factory accepting the snapshot's refresh token.
            parse: I/O-free native recent-play parser.
            writer: Shared writer that stages acquisition in the active transaction.
        """
        self.open_session = open_session
        self.client_factory = client_factory
        self.parse = parse
        self.writer = writer

    def poll(self, target: ScheduledPollTarget) -> PollAcquisition:
        """Acquire one page for the exact connection selected by the scheduler.

        Args:
            target: Detached source identity and generation chosen by the scheduler.

        Returns:
            Acquisition counts for the committed poll.
        """
        if not isinstance(target, ScheduledPollTarget):
            raise TypeError("Scheduled Spotify sync requires an exact connection target.")
        return self._sync(target)

    def sync_owned(self, profile: AuthorizedProfile) -> PollCounts:
        """Acquire one page for the profile authorized for an owner request.

        Args:
            profile: Profile identity and owner authority verified by the HTTP entry point.

        Returns:
            Acquisition counts for the committed poll.
        """
        if not isinstance(profile, AuthorizedProfile):
            raise TypeError("Manual Spotify sync requires an authorized profile.")
        acquired = self._sync(profile)
        with operation("metadata_resolution", trigger="manual", caused_by_operation_id=self.last_operation_id,
                       user_id=profile.profile_id, scope="profile"):
            with self.open_session() as session:
                run_due_resolution(session, user_id=profile.profile_id, preferred_ids=acquired.event_ids)
        return acquired.counts

    @observed("acquisition", context=lambda self, target: {
        "source_kind": "connection", "source_provider": "spotify", "source_transport": "poll",
        "user_id": target.profile_id if isinstance(target, AuthorizedProfile) else target.user_id,
        "source_id": target.source_id if isinstance(target, ScheduledPollTarget) else None,
    })
    def _sync(self, target: AuthorizedProfile | ScheduledPollTarget) -> PollAcquisition:
        """Log a Spotify run and sanitize unexpected failures.

        Args:
            target: Authorized profile or exact connection selected by the scheduler.

        Returns:
            Acquisition counts for the committed poll.

        Raises:
            TrackingFailed: The poll encountered an unexpected failure.
        """
        self.last_operation_id = current_operation().operation_id
        set_fields(checkpoint_committed=False)
        started = time.perf_counter()
        with bound_contextvars(
            sync_run_id=uuid.uuid4().hex, user_id=current_operation().fields["user_id"],
            sync_phase="initialize", checkpoint_committed=False,
        ):
            try:
                result = self._acquire(target)
            except _EXPECTED_ERRORS as exc:
                current_operation().outcome = "conflict" if isinstance(exc, TrackingConflict) else "no_work"
                set_fields(failure_category="conflict" if isinstance(exc, TrackingConflict) else "ineligible")
                logger.info(
                    "spotify_sync_failed", duration_ms=_duration_ms(started),
                    failure_category="conflict" if isinstance(exc, TrackingConflict) else "ineligible",
                )
                raise
            except Exception as exc:
                _log_unexpected_failure(started, exc)
                raise TrackingFailed() from None
            if not result.counts.get("tracks_fetched"):
                current_operation().outcome = "no_work"
            logger.info("spotify_sync_completed", duration_ms=_duration_ms(started), **result.counts)
            return result

    def _acquire(self, target: AuthorizedProfile | ScheduledPollTarget) -> PollAcquisition:
        """Read and fetch outside the fresh transaction that commits acquisition.

        Args:
            target: Authorized profile or exact connection selected by the scheduler.

        Returns:
            Counts for acquired plays and the selected pending work.

        Raises:
            TrackingConflict: The account, authority or checkpoint changed.
        """
        open_session = self.open_session
        bind_contextvars(sync_phase="read_snapshot")
        with stage("read_snapshot", detail=True):
            with open_session() as session:
                begin_read(session)
                snapshot = _load_snapshot(session, target)
        logger.info("spotify_sync_started")

        try:
            bind_contextvars(sync_phase="fetch_recent_plays")
            with stage("fetch_source", detail=True):
                client = self.client_factory(snapshot.refresh_token)
                if client.account_id() != snapshot.account_key:
                    raise TrackingConflict()
                raw = client.fetch_recent_plays()
                count("source_rows_seen", len(raw))
            with stage("prepare_source", detail=True):
                now_us = utc_us()
                candidates = [self.parse(item, account_key=snapshot.account_key) for item in raw]
                prepared = [validate_play(item, now_us) if isinstance(item, PlayCandidate) else item for item in candidates]
                previous = SpotifyCursor.from_checkpoint(snapshot.source.checkpoint).after_us
                if previous is not None:
                    prepared = [item for item in prepared if not isinstance(item, AcceptedPlay)
                                or item.original.listened_at_us >= previous]
                if len(raw) >= RECENT_PLAY_LIMIT and len(prepared) == len(raw):
                    logger.warning("spotify_recent_plays_page_full", raw_play_count=len(raw), page_limit=RECENT_PLAY_LIMIT)
                high = max((item.original.listened_at_us for item in prepared if isinstance(item, AcceptedPlay)), default=previous)

            bind_contextvars(sync_phase="checkpoint")
            with stage("persist_acquisition", detail=True):
                with open_session() as session, listening_write(session):
                    _guard_snapshot(session, target, snapshot)
                    staged = self.writer(
                        session, snapshot.source, AcquisitionBatch(prepared), now_us=now_us,
                        checkpoint=SpotifyCursor(high).checkpoint(),
                    )
                    counts = staged.counts
                    SpotifyCredentialsRepository(session).stage_sync_success(snapshot.source.user_id, synced_at=iso_time(now_us))
        except SourceConflict as exc:
            raise TrackingConflict() from exc
        except TrackingConflict:
            raise
        except Exception:
            _record_failure(open_session, snapshot, target)
            raise
        bind_contextvars(checkpoint_committed=True)

        with stage("read_pending", detail=True):
            with open_session() as session:
                pending = SongEventRepository(session).due(now_us=now_us, user_id=snapshot.source.user_id, preferred_ids=staged.current_event_ids)
        return PollAcquisition(
            {"tracks_fetched": len(prepared), "accepted_plays": counts.get("accepted", 0),
             "duplicate_plays": counts.get("duplicate", 0), "pending_batch_count": len(pending)},
            staged.current_event_ids,
        )


def spotify_poll(open_session: OpenSession) -> SpotifyPoll:
    """Build a Spotify workflow for a single manual or scheduled dispatch.

    Args:
        open_session: Factory for independent polling transaction units.

    Returns:
        A fresh workflow with the Spotify client factory, parser and shared writer.
    """
    return SpotifyPoll(open_session, create_user_spotify_client, parse_recent_play, stage_acquisition)


def sync_owned_spotify(profile: AuthorizedProfile, *, open_session: OpenSession) -> PollCounts:
    """Poll Spotify for the authorized HTTP profile.

    Args:
        profile: Profile identity and owner authority verified by the route.
        open_session: Factory for independent polling transaction units.

    Returns:
        Acquisition counts for the committed poll.
    """
    return spotify_poll(open_session).sync_owned(profile)


def _log_unexpected_failure(started: float, exc: Exception) -> None:
    """Emit a sanitized diagnostic for an unexpected poll failure.

    Args:
        started: Performance counter value recorded at the start of the run.
        exc: Provider or database exception used for classification.
    """
    status_code = exc.http_status if isinstance(exc, SpotifyException) else None
    category = "other"
    if status_code == 429:
        category = "rate_limited"
    elif isinstance(exc, (TimeoutError, RequestsTimeout)):
        category = "timeout"
    set_fields(failure_category=category, status_code=status_code, error_type=type(exc).__name__)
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
    """Convert elapsed run time to milliseconds for structured logs.

    Args:
        started: Performance counter value recorded at the start of the run.

    Returns:
        Elapsed milliseconds rounded to three decimal places.
    """
    return round((time.perf_counter() - started) * 1000, 3)
