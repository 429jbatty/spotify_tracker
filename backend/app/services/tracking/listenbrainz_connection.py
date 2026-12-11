"""Owner-authorized lifecycle and safe status for guided ListenBrainz sync."""

from dataclasses import asdict, dataclass, field, replace

from backend.app.clients import listenbrainz
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceConflict, SourceSnapshot
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.observability import observed, set_fields
from backend.app.schemas import ListenBrainzCheckError, ListenBrainzStatus
from backend.app.services.auth import entrypoints as auth
from backend.app.services.listening.plays import SECOND_US, iso_time, utc_us

PROVIDER = "listenbrainz"


@dataclass(frozen=True, slots=True)
class ListenBrainzCheckpoint:
    """Acquisition coverage and the latest safe status, stored on the existing source."""

    active_from_s: int
    covered_through_s: int
    overlap_through_s: int | None = None
    overlap_first: bool = False
    last_attempt_us: int | None = None
    last_success_us: int | None = None
    counts: dict[str, int] = field(default_factory=dict)
    last_error: ListenBrainzCheckError | None = None
    retry_at_us: int | None = None
    catch_up_remaining: bool = False

    @classmethod
    def activated_at(cls, now_us):
        active_from_s = (now_us + SECOND_US - 1) // SECOND_US
        return cls(active_from_s=active_from_s, covered_through_s=active_from_s - 1)

    def stored(self):
        return asdict(self)


def _iso_optional(value):
    return iso_time(value) if value is not None else None


def _status(session, source):
    if source is None:
        return ListenBrainzStatus(connected=False)
    checkpoint = ListenBrainzCheckpoint(**source.checkpoint_json)
    newest = SongEventRepository(session).newest_from_source(
        source.user_id, source.id, since_us=checkpoint.active_from_s * SECOND_US,
    )
    return ListenBrainzStatus(
        connected=True, username=source.account_key, active_from=iso_time(checkpoint.active_from_s * SECOND_US),
        covered_through=_iso_optional(checkpoint.covered_through_s * SECOND_US
                                      if checkpoint.covered_through_s >= checkpoint.active_from_s else None),
        last_attempt_at=_iso_optional(checkpoint.last_attempt_us),
        last_success_at=_iso_optional(checkpoint.last_success_us), newest_accepted_at=_iso_optional(newest),
        counts=checkpoint.counts, last_error=checkpoint.last_error,
        retry_at=_iso_optional(checkpoint.retry_at_us), catch_up_remaining=checkpoint.catch_up_remaining,
    )


@observed("connection_verification", trigger="manual", context=lambda profile, **_: {
    "user_id": profile.profile_id, "source_kind": "connection", "source_provider": PROVIDER,
    "source_transport": "poll",
})
def connect_owned(profile, *, token, open_session):
    """Verify the one-time proof off-lock and commit against the observed lifecycle."""
    with open_session() as session:
        user = auth.read_profile_snapshot(session, profile)
        observed_state = IngestionSourceRepository(session).polling_account_state(user.id, PROVIDER)

    try:
        username = listenbrainz.validate_token(token.get_secret_value())
    except listenbrainz.ListenBrainzError as exc:
        set_fields(failure_category=exc.code)
        raise
    with open_session() as session, listening_write(session):
        user = auth.require_current_profile(session, profile)
        sources = IngestionSourceRepository(session)
        if sources.polling_account_state(user.id, PROVIDER) != observed_state:
            raise SourceConflict("ListenBrainz connection changed. Please try again.")
        now_us = utc_us()
        current = sources.polling_connection(user.id, PROVIDER)
        if current is not None and current.account_key == username:
            snapshot = SourceSnapshot.capture(current)
            checkpoint = ListenBrainzCheckpoint(**snapshot.checkpoint)
            if checkpoint.last_error == "account_not_found":
                checkpoint = replace(checkpoint, last_error=None, retry_at_us=None)
            source = sources.checkpoint_snapshot(snapshot, checkpoint=checkpoint.stored(), now_us=now_us)
        else:
            source = sources.connect_polling_account(
                user.id, PROVIDER, username, now_us=now_us,
                activation_checkpoint=ListenBrainzCheckpoint.activated_at(now_us).stored(),
            )
        set_fields(source_id=source.id)
        return _status(session, source)


def status_owned(session, profile):
    """Read connection status from the owner's authorized snapshot."""
    user = auth.require_current_profile(session, profile)
    source = IngestionSourceRepository(session).polling_connection(user.id, PROVIDER)
    return _status(session, source)


def disconnect_owned(profile, *, open_session):
    """Stop new acquisition while retaining source history and pending work."""
    with open_session() as session, listening_write(session):
        user = auth.require_current_profile(session, profile)
        IngestionSourceRepository(session).disconnect_polling_account(user.id, PROVIDER, now_us=utc_us())
