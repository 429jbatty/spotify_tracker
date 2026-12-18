"""Persistence behavior of the shared MusicBrainz release cache."""

import tempfile
import unittest
from pathlib import Path

from backend.app.database.engine import session_factory_for
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.release_tracklist_cache import get_tracklist, prune_tracklists, put_tracklist
from tests.database_helpers import create_schema, fixture_mbid


class ReleaseTracklistCacheTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = create_schema(f"sqlite:///{Path(directory.name) / 'tracker.sqlite'}")
        self.addCleanup(engine.dispose)
        self.sessions = session_factory_for(engine)
        self.release = fixture_mbid("Edition")
        self.group = fixture_mbid("Group")

    @staticmethod
    def _tracklist(title):
        return {"media": [{"position": 1, "format": "CD", "tracks": [
            {
                "position": 1,
                "title": title,
                "recording_title": title,
                "recording_disambiguation": "",
                "recording_mbid": fixture_mbid("Recording"),
                "artist": "Artist",
                "artist_names": ["Artist"],
                "duration_ms": 93_000,
                "eligible": True,
            }
        ]}]}

    def test_cache_persists_public_matching_fields_across_sessions_without_catalog_album(self):
        expected = self._tracklist("One")
        supplied = self._tracklist("One")
        supplied["report"] = {"username": "profile"}
        supplied["media"][0]["tracks"][0]["credits"] = [{"artist": "Contributor"}]
        supplied["media"][0]["tracks"][0]["source_event"] = {"username": "profile"}
        with self.sessions() as session:
            self.assertIsNone(get_tracklist(session, self.release))
        with self.sessions() as session, listening_write(session):
            put_tracklist(session, self.release, self.group, supplied, 30)

        with self.sessions() as reader:
            self.assertEqual(get_tracklist(reader, self.release), (self.group, expected, 30))

    def test_older_and_equal_fetches_cannot_replace_newer_snapshot(self):
        refreshed_group = fixture_mbid("Refreshed group")
        for group, title, fetched_at in (
            (self.group, "First", 10),
            (refreshed_group, "Refreshed", 30),
            (self.group, "Older", 20),
            (self.group, "Same time", 30),
        ):
            with self.sessions() as session, listening_write(session):
                put_tracklist(session, self.release, group, self._tracklist(title), fetched_at)
        with self.sessions() as reader:
            self.assertEqual(get_tracklist(reader, self.release), (refreshed_group, self._tracklist("Refreshed"), 30))

    def test_pruning_is_exclusive_and_respects_refresh(self):
        cutoff = 40
        old, boundary, refreshed = (fixture_mbid(name) for name in ("Old", "Boundary", "Refreshed"))
        tracks = self._tracklist("One")
        with self.sessions() as session, listening_write(session):
            put_tracklist(session, old, self.group, tracks, 20)
            put_tracklist(session, boundary, self.group, tracks, cutoff)
            put_tracklist(session, refreshed, self.group, tracks, 25)
        with self.sessions() as session, listening_write(session):
            put_tracklist(session, refreshed, self.group, tracks, 50)
            prune_tracklists(session, cutoff)
        with self.sessions() as reader:
            self.assertIsNone(get_tracklist(reader, old))
            self.assertEqual(get_tracklist(reader, boundary), (self.group, tracks, cutoff))
            self.assertEqual(get_tracklist(reader, refreshed), (self.group, tracks, 50))

    def test_mutations_require_listening_transaction_and_reject_invalid_data(self):
        valid = self._tracklist("One")
        bad_artist = self._tracklist("One")
        bad_artist["media"][0]["tracks"][0]["artist_names"] = [{"username": "profile"}]
        with self.sessions() as session:
            with self.assertRaisesRegex(RuntimeError, "requires listening_write"):
                put_tracklist(session, self.release, self.group, valid, 30)
            with self.assertRaisesRegex(RuntimeError, "requires listening_write"):
                prune_tracklists(session, 30)
        for release, group, tracks, fetched_at in (
            ("invalid", self.group, valid, 30),
            (self.release, "invalid", valid, 30),
            (self.release, self.group, {"media": []}, 30),
            (self.release, self.group, bad_artist, 30),
            (self.release, self.group, valid, True),
            (self.release, self.group, valid, -1),
        ):
            with self.subTest(release=release, group=group, tracks=tracks, fetched_at=fetched_at):
                with self.assertRaises(ValueError), self.sessions() as session, listening_write(session):
                    put_tracklist(session, release, group, tracks, fetched_at)
        with self.sessions() as reader:
            self.assertIsNone(get_tracklist(reader, self.release))
