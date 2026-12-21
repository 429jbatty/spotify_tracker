"""Cold-start an isolated SQLite catalog for each offline scenario."""

from collections import defaultdict
import os
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.database.engine import get_engine
from backend.app.database.models import Base
from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen, SongEvent
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceSnapshot
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.observability import operation
from backend.app.services.listening.adapters.lastfm import parse_scrobble
from backend.app.services.listening.adapters.spotify import parse_recent_play
from backend.app.services.listening.ingestion import AcquisitionBatch, stage_acquisition
from backend.app.services.listening.plays import SECOND_US, SkippedPlay, iso_time, validate_play
from backend.app.services.listening.resolution import resolve_due_events
from backend.app.services.listening.scheduling import BUDGET_RETRY_US
from backend.app.services.metadata.reference import credit_names

from .provider import SPOTIFY_ALBUM_ID, offline_catalog
from .schema import Case, Outcome, Play


START = 1_767_355_200
ACCOUNT = "fixture"


def _parse(case: Case, play: Play):
    """Construct provider payloads from input fields only, never expected outcomes."""
    album = play.album or case.group["title"]
    seconds = START + play.seconds
    if play.provider == "lastfm":
        return parse_scrobble({
            "name": play.title, "artist": {"#text": play.artist}, "mbid": play.recording,
            "album": {"#text": album, "mbid": play.release}, "date": {"uts": str(seconds)},
        }, account_key=ACCOUNT)
    if play.provider != "spotify":
        raise ValueError(f"Unsupported provider: {play.provider}")
    disc, track = play.position or (None, None)
    source = case.source or case.reference
    total = sum(len(m["track-list"]) for m in source["medium-list"])
    return parse_recent_play({
        "played_at": iso_time(seconds * SECOND_US),
        "track": {
            "id": f"track{disc}x{track}", "name": play.title,
            "artists": [{"name": name} for name in (play.artists or (play.artist,))],
            "track_number": track, "disc_number": disc, "duration_ms": play.duration_ms,
            "album": {
                "id": SPOTIFY_ALBUM_ID, "name": album,
                "artists": [{"name": name} for name in (case.album_artists or credit_names(case.group))],
                "album_type": case.group["primary-type"].lower(), "total_tracks": total,
            },
        },
    }, account_key=ACCOUNT)


def _ingest(session, case, now):
    batches = defaultdict(list)
    for play in case.plays:
        item = _parse(case, play)
        if not isinstance(item, SkippedPlay):
            item = validate_play(item, now)
        if isinstance(item, SkippedPlay):
            raise ValueError(f"{case.name}: play at {play.seconds}s skipped: {item.reason}")
        batches[play.provider].append(item)

    with listening_write(session):
        user = UserRepository(session).stage_user(slug="fixture", display_name="Fixture")
        for provider, items in batches.items():
            imported = provider == "lastfm"
            source = IngestionSourceRepository(session).create(
                user.id, provider=provider, kind="import" if imported else "connection",
                transport="poll", account_key=ACCOUNT, now_us=now,
            )
            stage_acquisition(
                session, SourceSnapshot.capture(source), AcquisitionBatch(items), now_us=now,
                checkpoint={}, import_status="completed" if imported else None,
            )


def _observe(session, case):
    events = list(session.scalars(select(SongEvent).order_by(SongEvent.listened_at_us)))
    if [row.listened_at_us for row in events] != [(START + p.seconds) * SECOND_US for p in case.plays]:
        raise ValueError(f"{case.name}: stored events differ from submitted timeline")
    listens = session.execute(
        select(ListeningAlbum.release_group_mbid, ListeningAlbumListen.listened_at_us)
        .join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
        .order_by(ListeningAlbumListen.listened_at_us)
    )
    return (
        tuple(row.resolution_json for row in events),
        tuple((group, stamp // SECOND_US - START) for group, stamp in listens),
    )


def replay(case: Case) -> Outcome:
    """Run production adapters, staging, matcher and completion with a fixed virtual clock."""
    now = (START + case.plays[-1].seconds + 1) * SECOND_US
    engine = get_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with (
            offline_catalog(case) as requests,
            Session(engine, autoflush=False) as session,
            patch.dict(os.environ, ALBUMARY_OPERATION_LOGGING_ENABLED="false"),
            operation("metadata_resolution"),
        ):
            start = perf_counter()
            _ingest(session, case, now)
            # Drain worker pages and short budget deferrals without waiting for
            # ordinary day-long negative-cache retries or retrying indefinitely.
            for _ in range(len(case.plays) + 1):
                batch = resolve_due_events(session, now_us=now)
                if not batch.selected:
                    break
                now += BUDGET_RETRY_US
            else:
                raise RuntimeError(f"{case.name}: resolution failed to drain")
            elapsed = (perf_counter() - start) * 1000
            events, listens = _observe(session, case)
            return Outcome(events, listens, dict(requests), elapsed)
    finally:
        engine.dispose()
