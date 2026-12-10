"""Listen attribution comes from its own evidence, never its album or profile peers."""

from types import SimpleNamespace

from sqlalchemy import event

from backend.app.database.repositories.album_records import listen_record
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.listening.completion import rebuild_affected
from tests.listening_persistence_fixture import ListeningPersistenceFixture, NOW


class ListenOriginTests(ListeningPersistenceFixture):
    def test_sources_are_per_listen_and_scoped_to_the_profile(self):
        with self.sessions() as s, listening_write(s):
            sync = IngestionSourceRepository(s).connect_spotify(1, "private-account", now_us=NOW)
            self.plays(s)
            self.plays(s, start=NOW + 20_000_000, source_id=sync.id)
            self.plays(s, user_id=2, source_id=self.other_source_id)
            rebuild_affected(s, {(1, self.album_id), (2, self.album_id)}, NOW + 100_000_000)
            library = ListeningLibraryRepository(s, 1)
            library.manual_listen(self.album_id, listened_at_us=NOW + 40_000_000, now_us=NOW)
            record = library.record(self.album_id)
            self.assertNotIn("source", record)
            self.assertNotIn("entry_source", record)
            self.assertEqual([listen["origins"] for listen in record["listens"]],
                             [["spotify_import"], ["spotify_sync"], ["manual"]])
            other = ListeningLibraryRepository(s, 2).record(self.album_id)
            self.assertEqual(other["listens"][0]["origins"], ["lastfm_import"])
            for private in (False, True):
                state = AlbumStateRepository(s, 1).load(as_of_us=NOW, include_private=private)
                self.assertEqual(state["completed_albums"][str(self.album_id)]["listens"], record["listens"])

    def test_uncredited_plays_do_not_contribute_origins(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s)
            # Same positions reported later do not contribute to the sealed prefix.
            other = IngestionSourceRepository(s).create(1, provider="lastfm", kind="import", transport="poll",
                                                       account_key="private-account", now_us=NOW)
            self.plays(s, start=NOW + 10_000_000, source_id=other.id)
            rebuild_affected(s, {(1, self.album_id)}, NOW + 100_000_000)
            record = ListeningLibraryRepository(s, 1).record(self.album_id)
            self.assertEqual(record["listens"][0]["origins"], ["spotify_import"])

    def test_library_read_uses_one_origin_query_for_many_listens(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s)
            rebuild_affected(s, {(1, self.album_id)}, NOW + 100_000_000)
            for i in range(30):
                ListeningLibraryRepository(s, 1).manual_listen(self.album_id, listened_at_us=NOW + i, now_us=NOW)
        queries = []
        def capture(connection, cursor, statement, parameters, context, many):
            if "ingestion_sources" in statement and "SELECT" in statement:
                queries.append(statement)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            with self.sessions() as s:
                AlbumStateRepository(s, 1).load(as_of_us=NOW)
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)
        self.assertEqual(len(queries), 1)

    def test_legacy_origins_preserve_raw_evidence_but_only_publish_known_codes(self):
        for raw, expected in (("spotify_export_upload", "spotify_import"), ("lastfm", "lastfm_import"),
                              ("csv", "csv_upload"), ("manual", "manual"), ("musicbrainz", "unknown"),
                              ("private-unrecognized-value", "unknown"), (None, "unknown")):
            with self.subTest(raw=raw):
                context = {"original_source": raw, "original_listened_at": "2020", "precision": "year"}
                listen = SimpleNamespace(id=1, source="legacy", listened_at_us=NOW, legacy_context_json=context)
                record = listen_record(listen)
                self.assertEqual(record["origins"], [expected])
                self.assertEqual(record["listened_at"], "2020")
                self.assertEqual(context["original_source"], raw)
