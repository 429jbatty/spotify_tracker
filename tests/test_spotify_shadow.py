"""Integration checks for the standalone read-only job on real retained reports."""

import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.job_database import read_only_job_database
from backend.app.jobs.spotify_shadow import run
from backend.app.services.listening.spotify_shadow import compare
from evals.matching import replay as r
from evals.matching.fixtures.controls import cases


def report(number, *, time=None, listen=None):
    track = f"song{number}"
    return dict(event_id=number if time is None else time, time_us=number if time is None else time,
                excluded=False, listen=listen, status="pending", reason="provider_unavailable",
                report=dict(source_payload=dict(track=dict(id=track, disc_number=1, track_number=number,
                            album=dict(id="record", album_type="album", total_tracks=2))),
                            source_metadata=dict(format="recent_play", disc_number=1),
                            supplied_ids=dict(spotify=dict(track_id=track, album_id="record"))))


class ShadowEvidenceTests(unittest.TestCase):
    def test_pending_and_contradictory_identity_cannot_manufacture_an_overlap(self):
        rows = [report(1), report(2)]
        self.assertEqual(compare(rows)["dispositions"], {"unresolved": 1})
        rows[1].update(status="conflict")
        hold, = compare(rows, include_holds=True)["holds"]
        self.assertEqual((hold["action"], hold["retry_ids"]), ("review", []))
        self.assertEqual(compare(rows)["dispositions"], {"conflicting_or_bonus": 1})
        rows[1]["report"]["supplied_ids"]["spotify"]["album_id"] = "other"
        self.assertEqual(compare(rows)["candidates"], 0)

    def test_reject_invalid_reports_and_conflicting_editions(self):
        for changes in (dict(is_local=True), dict(type="episode"), dict(id="bad"),
                        dict(uri="spotify:track:wrong"), dict(track_number=True), dict(disc_number=2)):
            rows = [report(1), report(2)]
            rows[1]["report"]["source_payload"]["track"].update(changes)
            self.assertEqual(compare(rows)["candidates"], 0)
        for changes in (dict(total_tracks=3), dict(album_type="single")):
            rows = [report(1), report(2), report(1, time=3)]
            rows[2]["report"]["source_payload"]["track"]["album"].update(changes)
            self.assertEqual(compare(rows)["conflicting_reports"], 3)

    def test_many_to_one_and_one_to_many_are_ambiguous(self):
        rows = [report(1, listen=1), report(2, listen=2)]
        self.assertEqual(compare(rows)["dispositions"], {"ambiguous": 1})
        rows[1]["listen"] = 1
        rows.extend([report(1, time=3, listen=1), report(2, time=4)])
        self.assertEqual(compare(rows)["dispositions"], {"ambiguous": 2})


class ShadowJobTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ALBUMARY_OPERATION_LOGGING_ENABLED="false"))
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "shadow #1.sqlite"
        self.engine = r.get_engine(f"sqlite:///{self.path}")
        self.addCleanup(self.engine.dispose)
        r.Base.metadata.create_all(self.engine)

    def test_read_only_even_without_query_only_and_no_bootstrap(self):
        missing = self.path.with_name("absent.sqlite")
        with self.assertRaises(FileNotFoundError):
            run(missing, 1)
        self.assertFalse(missing.exists())
        with read_only_job_database(self.path) as db:
            self.assertEqual(db.execute("pragma query_only").fetchone(), (1,))
            db.execute("pragma query_only=off")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("create table forbidden(n)")

    def test_job_before_after_retry_and_removal_preserves_history(self):
        case = next(c for c in cases() if c.name == "exact-threshold")
        now = (r.START + 2000) * r.SECOND_US
        with r.offline_catalog(case), r.Session(self.engine, autoflush=False) as session, r.operation("metadata_resolution"):
            r._ingest(session, case, now)
            self.assertEqual(run(self.path, 1)["dispositions"], {"unresolved": 1})
            hold, = run(self.path, 1, include_holds=True)["holds"]
            self.assertEqual(hold["action"], "retry")
            self.assertEqual(hold["retry_ids"], list(hold["event_ids"]))
            self.assertEqual(run(self.path, 2, include_holds=True)["holds"], [])
            r.resolve_due_events(session, user_id=1, requested_ids=hold["retry_ids"], now_us=now)
            self.assertEqual(run(self.path, 1, include_holds=True)["holds"], [])
            with read_only_job_database(self.path) as db:
                before = list(db.iterdump())
            result = run(self.path, 1)
            self.assertEqual(result["dispositions"], {"paired": 1})
            self.assertEqual(run(self.path, 1), result)
            self.assertNotIn("track1", json.dumps(result))
            with read_only_job_database(self.path) as db:
                self.assertEqual(list(db.iterdump()), before)
            with r.listening_write(session):
                listen = session.scalars(r.select(r.ListeningAlbumListen)).one()
                ListeningLibraryRepository(session, 1).remove_listen(listen.id, now_us=now + 1)
            self.assertEqual(run(self.path, 1)["candidates"], 0)

    def test_split_mixed_source_completion_remains_standard_only(self):
        case = next(c for c in cases() if c.name == "mixed-completion")
        now = (r.START + 2000) * r.SECOND_US
        with r.offline_catalog(case), r.Session(self.engine, autoflush=False) as session, r.operation("metadata_resolution"):
            r._ingest(session, case, now)
            for _ in range(10):
                if not r.resolve_due_events(session, now_us=now).selected:
                    break
                now += r.BUDGET_RETRY_US
            else:
                self.fail("Mixed-source resolution did not drain")
        result = run(self.path, 1)
        self.assertEqual((result["polls"], result["candidates"], result["standard_only"]), (5, 0, 1))

    def test_partial_progress_is_unchanged(self):
        case = next(c for c in cases() if c.name == "below-threshold")
        now = (r.START + 2000) * r.SECOND_US
        with r.offline_catalog(case), r.Session(self.engine, autoflush=False) as session, r.operation("metadata_resolution"):
            r._ingest(session, case, now)
            r.resolve_due_events(session, now_us=now)
        with read_only_job_database(self.path) as db:
            before = list(db.iterdump())
            self.assertEqual(db.execute("select count(*) from attempt_events").fetchone(), (8,))
        self.assertEqual(run(self.path, 1)["candidates"], 0)
        with read_only_job_database(self.path) as db:
            self.assertEqual(list(db.iterdump()), before)
