"""Preview and acquire a finite Last.fm scrobble history."""

from dataclasses import dataclass

from backend.app.observability import observed, stage, count
from backend.app.observability.measurements import measured

from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile
from backend.app.config import get_settings
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.schemas import ImportCommitResponse, ImportPreviewRequest, ImportPreviewResponse, ImportPreviewRow
from backend.app.services.auth.entrypoints import read_profile_snapshot, require_current_profile
from backend.app.services.imports.acquisition_receipts import change_progress, empty_summary, queue_response
from backend.app.clients.lastfm import fetch_lastfm_recent_tracks
from backend.app.services.listening.ingestion import AcquisitionBatch, stage_acquisition
from backend.app.services.listening.plays import AcceptedPlay, PlayCandidate, SkipReason, iso_time, utc_us, validate_play
from backend.app.services.listening.adapters.lastfm import parse_scrobble


def _username(request):
    """Validate the provider and find the requested Last.fm username.

    Args:
        request: Preview or commit request.
    """
    if request.source.strip().casefold() != "lastfm":
        raise ValueError("Unsupported import source. Only Last.fm imports are enabled.")
    username = (request.lastfm_username or "").strip()
    if not username:
        raise ValueError("Last.fm username is required.")
    return username


def lastfm_api_key():
    """Read the configured server-side token or raise a public availability error."""
    key = get_settings().lastfm_api_key
    if not key:
        raise ValueError("Last.fm imports are temporarily unavailable. Please try again later.")
    return key


def _trusted_boundary(session, user_id, account_key):
    """Find a boundary backed by a committed acquisition checkpoint.

    Args:
        session: Session for the source snapshot read.
        user_id: Authorized profile ID.
        account_key: Casefolded Last.fm username.
    """
    # A completed legacy receipt is insufficient evidence of a complete raw fetch.
    # Only use watermarks installed atomically with a new acquisition marker.
    return IngestionSourceRepository(session).lastfm_watermark(user_id, account_key)


@observed("import_preview", context=lambda profile, sessions, request: {"user_id": profile.profile_id, "source_provider": "lastfm", "source_kind": "import", "source_transport": "poll"})
def preview_import(profile: AuthorizedProfile, sessions: SessionFactory,
                   request: ImportPreviewRequest) -> ImportPreviewResponse:
    """Preview valid/unresolved plays without writing or contacting MusicBrainz.

    Args:
        profile: Authorized destination profile.
        sessions: Application session factory.
        request: Last.fm account and optional session label.
    """
    username = _username(request)
    account_key = username.casefold()
    with stage("read_snapshot", detail=True):
        with sessions() as session:
            user = read_profile_snapshot(session, profile)
            boundary = _trusted_boundary(session, user.id, account_key)

    with stage("fetch_source", detail=True):
        result = fetch_lastfm_recent_tracks(
            username, lastfm_api_key(), iso_time(boundary) if boundary is not None else None,
            max_pages=5, max_rows=1000,
        )
    now_us = utc_us()
    summary = empty_summary()
    summary.total_rows = result.total_available if result.total_available is not None else len(result.rows)
    summary.preview_rows = len(result.rows)
    summary.reported_total = result.reported_total
    preview = []
    seen = set()
    with stage("prepare_source", detail=True):
        with sessions() as session:
            user = read_profile_snapshot(session, profile)
            events = SongEventRepository(session)
            for raw in result.rows:
                item = _validate_scrobble(parse_scrobble(raw, account_key=account_key), now_us)
                if not isinstance(item, AcceptedPlay):
                    if item.reason is SkipReason.INVALID:
                        summary.failed_rows += 1
                    continue
                moment = item.original.listened_at_us
                key = (moment, item.identity_key())
                duplicate = key in seen or events.playback_exists(user.id, *key)
                seen.add(key)
                if duplicate:
                    summary.duplicate_rows += 1
                else:
                    summary.new_event_rows += 1
                    summary.missing_album_rows += item.release_name is None
                if len(preview) < 100:
                    preview.append(ImportPreviewRow(
                        listened_at=iso_time(moment), artist=item.artist, album=item.release_name, track=item.title,
                        source_label="lastfm", status="duplicate" if duplicate else "pending",
                        status_detail="This scrobble is already stored." if duplicate else "Ready to acquire.",
                    ))
    summary.valid_rows = summary.new_event_rows + summary.duplicate_rows
    summary.unresolved_rows = summary.new_event_rows
    count("source_rows_seen", len(result.rows))
    count("preview_new_rows", summary.new_event_rows)
    count("preview_duplicate_rows", summary.duplicate_rows)
    count("preview_invalid_rows", summary.failed_rows)
    return ImportPreviewResponse(
        source="lastfm", source_user_id=username, session_name=request.session_name, summary=summary, rows=preview,
    )


def commit_import(session: Session, profile: AuthorizedProfile, request: ImportPreviewRequest) -> ImportCommitResponse:
    """Queue a fresh receipt for the existing Last.fm background worker.

    Args:
        session: Request session, possibly holding an authorization read snapshot.
        profile: Authorized destination profile.
        request: Validated Last.fm import parameters.
    """
    username = _username(request)
    lastfm_api_key()
    session.rollback()
    with listening_write(session):
        user = require_current_profile(session, profile)
        row = IngestionSourceRepository(session).create(
            user.id, provider="lastfm", kind="import", transport="poll", account_key=username.casefold(),
            now_us=utc_us(), receipt={"username": username,
                                      "session_name": request.session_name or f"Last.fm import for {username}"},
        )
        return queue_response(row)


def _validate_scrobble(candidate, now_us):
    """Apply counted-play checks to a parsed scrobble.

    Args:
        candidate: Parsed scrobble or an existing bounded skip.
        now_us: Acquisition timestamp in UTC microseconds.

    Returns:
        Validated evidence or the play's bounded skip diagnostic.
    """
    return validate_play(candidate, now_us) if isinstance(candidate, PlayCandidate) else candidate


@dataclass(frozen=True)
class LastfmRange:
    """Watermark from a fully committed Last.fm acquisition."""

    acquired_through_us: int | None

    def request_boundary(self):
        """Return the timestamp used by the fetch client's exclusive-bound encoder."""
        return iso_time(self.acquired_through_us) if self.acquired_through_us is not None else None

    def checkpoint(self):
        """Encode the last fully retained range for the source checkpoint."""
        return {"acquired_through_us": self.acquired_through_us}


class LastfmImport:
    """Fetch, parse, and atomically retain a finite Last.fm history."""

    def __init__(self, session, fetch, parse, writer):
        """Compose a fresh Last.fm worker.

        Args:
            session: Worker session for short, independent transaction units.
            fetch: Client operation that fetches the complete history range.
            parse: I/O-free recenttracks parser.
            writer: Shared writer that stages acquisition in the active transaction.
        """
        self.session = session
        self.fetch = fetch
        self.parse = parse
        self.writer = writer

    def acquire(self, receipt, snapshot):
        """Fetch all pages outside SQL and retain the whole range in one write.

        Args:
            receipt: Private Last.fm receipt including the provider username.
            snapshot: Source state captured by the dispatcher.

        Returns:
            Current event IDs and source snapshot with the acquired marker committed.
        """
        session = self.session
        username = receipt["username"]
        account_key = username.casefold()
        with listening_write(session):
            snapshot = change_progress(session, snapshot, now_us=utc_us(), phase="fetching")
            boundary = _trusted_boundary(session, snapshot.user_id, account_key)

        with stage("fetch_source", detail=True):
            result = self.fetch(
                username, lastfm_api_key(), LastfmRange(boundary).request_boundary(),
            )
        count("source_rows_seen", len(result.rows))
        with stage("prepare_source", detail=True):
            now_us = utc_us()
            prepared = [_validate_scrobble(self.parse(raw, account_key=account_key), now_us) for raw in result.rows]
            high = max((item.original.listened_at_us for item in prepared if isinstance(item, AcceptedPlay)), default=boundary)
            if high is not None and boundary is not None:
                high = max(high, boundary)

        # The acquired marker and all raw rows have one commit. Recovery can detect
        # that marker without interpreting the import's overall terminal status.
        with stage("persist_acquisition", detail=True):
            with listening_write(session):
                staged = self.writer(
                    session, snapshot, AcquisitionBatch(prepared), now_us=now_us,
                    checkpoint=LastfmRange(high).checkpoint(),
                    progress={"phase": "acquired", "source_rows_reported": result.total_available,
                              "provider_reported_total": result.reported_total}, import_status="running",
                )
                return staged

    def release_artifact(self, receipt):
        """Complete the cleanup step for a receipt with no local artifact.

        Args:
            receipt: Private Last.fm acquisition receipt.
        """


def lastfm_import(session):
    """Build one finite Last.fm acquisition workflow.

    Args:
        session: Worker session for the receipt's transaction units.

    Returns:
        A fresh Last.fm workflow with its fetch client, parser and shared writer.
    """
    return LastfmImport(session, fetch_lastfm_recent_tracks, parse_scrobble, stage_acquisition)
