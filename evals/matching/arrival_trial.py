"""Replay identical listening timelines with different provider arrival orders."""

import os
from dataclasses import replace
from unittest.mock import patch

from sqlalchemy.orm import Session

from backend.app.database.engine import get_engine
from backend.app.database.models import Base
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceSnapshot
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.observability import operation
from backend.app.services.listening.ingestion import AcquisitionBatch, stage_acquisition
from backend.app.services.listening.plays import SECOND_US, validate_play
from backend.app.services.listening.resolution import resolve_due_events
from backend.app.services.listening.scheduling import BUDGET_RETRY_US

from evals.matching.fixtures.controls import NINE, _sequence, cases
from evals.matching.provider import offline_catalog
from evals.matching.replay import ACCOUNT, START, _observe, _parse, replay


def _scenarios():
    controls = {case.name: case for case in cases()}
    mirror = controls["mixed-mirror"]
    yield "mirror", mirror
    yield "overlap", replace(
        mirror, name="five-overlap", rationale="Ten reports cover five distinct positions.",
        plays=mirror.plays[:10], listens=(),
    )
    yield "repeat", replace(
        mirror, name="repeat", rationale="A second pass starts after nine full tracks.",
        plays=_sequence(NINE) + tuple(
            replace(p, seconds=p.seconds + 1620) for p in _sequence(NINE, "lastfm")
        ), listens=(1440, 3060),
    )
    yield "split", controls["mixed-completion"]
    yield "one-track", controls["one-track-mirror"]


def _delayed(case, order):
    """Finish resolving one provider before the other is even staged."""
    now = (START + case.plays[-1].seconds + 1) * SECOND_US
    engine = get_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with (
            offline_catalog(case), Session(engine, autoflush=False) as session,
            patch.dict(os.environ, ALBUMARY_OPERATION_LOGGING_ENABLED="false"),
            operation("metadata_resolution"),
        ):
            with listening_write(session):
                user_id = UserRepository(session).stage_user(slug="fixture", display_name="Fixture").id
            for provider in order:
                items = [validate_play(_parse(case, p), now) for p in case.plays if p.provider == provider]
                imported = provider == "lastfm"
                with listening_write(session):
                    source = IngestionSourceRepository(session).create(
                        user_id, provider=provider, kind="import" if imported else "connection",
                        transport="poll", account_key=ACCOUNT, now_us=now,
                    )
                    stage_acquisition(
                        session, SourceSnapshot.capture(source), AcquisitionBatch(items), now_us=now,
                        checkpoint={}, import_status="completed" if imported else None,
                    )
                for _ in range(len(items) + 1):
                    batch = resolve_due_events(session, now_us=now)
                    now += BUDGET_RETRY_US
                    if not batch.selected:
                        break
                else:
                    raise RuntimeError(f"{case.name}: resolution failed to drain")
            return _observe(session, case)[1]
    finally:
        engine.dispose()


def arrival_results():
    rows = []
    for name, case in _scenarios():
        for label, listens in (
            ("together", replay(case).listens),
            ("spotify-first", _delayed(case, ("spotify", "lastfm"))),
            ("lastfm-first", _delayed(case, ("lastfm", "spotify"))),
        ):
            # A completed earlier arrival keeps its original crossing after the mirror arrives.
            times = (1444,) if name == "mirror" and label == "lastfm-first" else case.listens
            expected = tuple((case.group["id"], t) for t in times)
            rows.append({"name": f"{name}-{label}", "expected": len(expected), "actual": len(listens),
                         "matches": listens == expected, "policy": case.policy})
    return rows
