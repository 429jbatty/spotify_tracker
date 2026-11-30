import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker

from backend.app.database.models import Album, ImportSession, ImportSessionLog, ImportedListeningEvent
from backend.app.database.repositories.album_catalog import AlbumCatalog
from backend.app.services import import_service
from tests.database_helpers import create_schema, ensure_test_profile


_TIMESTAMP = "2026-04-01T10:00:00+00:00"


class PostImportArtworkTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        engine = create_schema(f"sqlite:///{root / 'tracker.sqlite'}")
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(bind=engine, autoflush=False)
        settings_patch = patch.object(import_service, "get_settings", return_value=SimpleNamespace(media_dir=root))
        settings_patch.start()
        self.addCleanup(settings_patch.stop)

    def _seed(self, album_count):
        with self.sessions.begin() as session:
            owner = ensure_test_profile(session, slug="listener")
            other = ensure_test_profile(session, slug="other-listener")
            completed = ImportSession(user_id=owner.id, source="lastfm", status="completed", started_at=_TIMESTAMP)
            another = ImportSession(user_id=owner.id, source="lastfm", status="completed", started_at=_TIMESTAMP)
            session.add_all((completed, another))
            session.flush()

            albums = [
                Album(album_key=f"Artist - Album {i:03d}", artist="Artist", name=f"Album {i:03d}", release_mbid=f"release-{i}")
                for i in reversed(range(album_count))
            ]
            other_album = Album(album_key="Artist - 000 Other", artist="Artist", name="Other", release_mbid="other-release")
            session.add_all([*albums, other_album])
            session.flush()

            def link(album, import_record, user_id, fingerprint):
                return ImportedListeningEvent(
                    user_id=user_id, import_session_id=import_record.id, album_id=album.id,
                    source="lastfm", event_fingerprint=fingerprint, listened_at=_TIMESTAMP,
                    artist=album.artist, match_status="processed_album_listen",
                )

            session.add_all(
                link(album, completed, owner.id, str(album.id)) for album in albums
            )
            if albums:
                session.add(link(albums[0], completed, owner.id, "duplicate-album"))
            session.add_all((
                link(other_album, completed, other.id, "different-user"),
                link(other_album, another, owner.id, "different-import"),
            ))
            return completed.id

    def test_selects_at_most_one_hundred_distinct_albums_in_title_order(self):
        import_id = self._seed(103)
        with (
            self.sessions() as session,
            patch("musicbrainz_client.get_cover_art_url", return_value=None) as lookup,
        ):
            import_service._run_post_import_artwork_backfill(session, session.get(ImportSession, import_id))
            logs = session.scalars(select(ImportSessionLog).order_by(ImportSessionLog.id)).all()

        self.assertEqual([call.args[0] for call in lookup.call_args_list], [f"release-{i}" for i in range(100)])
        self.assertEqual(logs[0].metadata_json["album_count"], 103)
        self.assertEqual(logs[0].metadata_json["selected_album_count"], 100)
        self.assertEqual(logs[1].metadata_json["unchanged"], 100)

    def test_empty_scope_does_not_start_backfill(self):
        import_id = self._seed(0)
        with (
            self.sessions() as session,
            patch.object(import_service, "ArtworkBackfillService") as backfill,
        ):
            import_service._run_post_import_artwork_backfill(session, session.get(ImportSession, import_id))
            self.assertFalse(session.in_transaction())
            self.assertEqual(session.scalars(select(ImportSessionLog)).all(), [])
        backfill.assert_not_called()

    def test_failed_checkpoint_and_warning_allow_completed_import_summary(self):
        import_id = self._seed(1)

        def fail_checkpoint(catalog, *_args, **_kwargs):
            catalog.session.add(Album(album_key="invalid", artist="Artist"))
            catalog.session.flush()

        def fail_warning(session, *_args):
            for record in session.new:
                if isinstance(record, ImportSessionLog) and record.level == "warning":
                    record.message = None

        class RemoteOnlyBackfill(import_service.ArtworkBackfillService):
            def backfill_missing_artwork(self, *args, **kwargs):
                return super().backfill_missing_artwork(*args, **kwargs, cache_local=False)

        with (
            self.sessions() as session,
            patch.object(import_service, "run_lastfm_import_session"),
            patch.object(import_service, "ArtworkBackfillService", RemoteOnlyBackfill),
            patch.object(AlbumCatalog, "stage_artwork", fail_checkpoint),
            patch("musicbrainz_client.get_cover_art_url", return_value="https://example.test/cover.jpg"),
        ):
            event.listen(session, "before_flush", fail_warning)
            summary = import_service.run_import_session(session, import_id)
            album = session.scalars(select(Album).where(Album.release_mbid == "release-0")).one()
            logs = session.scalars(select(ImportSessionLog)).all()

        self.assertEqual(summary.status, "completed")
        self.assertIsNone(album.image_url)
        self.assertIsNone(album.remote_image_url)
        self.assertEqual([record.level for record in logs], ["info"])
