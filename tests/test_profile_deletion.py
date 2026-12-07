"""Purge owned listening evidence without affecting the shared catalog or another profile."""

from sqlalchemy import select

from backend.app.database.models import User
from backend.app.database.models.listening import (
    AlbumAttempt, AttemptEvent, IngestionSource, ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum, SongEvent,
)
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.listening.completion import rebuild_affected
from tests.listening_persistence_fixture import ListeningPersistenceFixture, NOW


class ProfileDeletionTests(ListeningPersistenceFixture):
    def test_purge_removes_owned_evidence_in_dependency_order(self):
        with self.sessions() as session, listening_write(session):
            private = ListeningCatalogRepository(session).create(
                artist="Private", name="Owned album", album_key="Private - Owned album", user_id=1,
            )
            private_id = private.id
            ListeningLibraryRepository(session, 1).manual_listen(private_id, listened_at_us=NOW, now_us=NOW)
            self.plays(session, count=9)
            self.plays(session, count=9, source_id=self.other_source_id, user_id=2)
            rebuild_affected(session, {(1, self.album_id), (2, self.album_id)}, NOW + 10_000_000)
            self.assertEqual(len(list(session.scalars(select(ListeningAlbumListen)))), 3)

        with self.sessions() as session, listening_write(session):
            result = UserRepository(session).delete_profile("profile-1", now_us=NOW + 20_000_000)
            self.assertEqual(result.counts["album_listens"], 2)
            self.assertEqual(result.counts["attempt_events"], 9)
            self.assertEqual(result.counts["song_events"], 9)

        with self.sessions() as session:
            self.assertIsNone(session.get(User, 1))
            self.assertIsNone(session.get(ListeningAlbum, private_id))
            self.assertIsNotNone(session.get(ListeningAlbum, self.album_id))
            self.assertEqual(session.scalars(select(ListeningAlbumListen)).one().user_id, 2)
            for table in (AlbumAttempt, AttemptEvent, IngestionSource, ListeningUserAlbum, SongEvent):
                self.assertEqual(set(session.scalars(select(table.user_id))), {2})
            self.assertEqual(session.connection().exec_driver_sql("PRAGMA foreign_key_check").all(), [])
