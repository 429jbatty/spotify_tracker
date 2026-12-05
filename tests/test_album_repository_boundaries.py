import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.app.database.models import Album, AlbumCreditFact, UserAlbum
from backend.app.database.repositories.album_catalog import AlbumCatalog
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository
from tests.database_helpers import create_schema, ensure_test_profile


class AlbumRepositoryBoundaryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enter_directory()
        self.engine = create_schema(f"sqlite:///{directory / 'tracker.sqlite'}")
        self.addCleanup(self.engine.dispose)
        self.sessions = sessionmaker(bind=self.engine, autoflush=False)

    def enter_directory(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def test_shared_lookup_keeps_exact_and_normalized_slug_contracts(self):
        with self.sessions() as session:
            users = UserRepository(session)
            user = users.stage_user(slug=" Listening Friend ", display_name="Listening Friend")
            self.assertIs(users.find_by_slug("listening-friend"), user)
            self.assertIsNone(users.find_by_slug(" Listening Friend "))
            self.assertIs(users.get_user_by_slug(" Listening Friend "), user)

    def test_omitted_artwork_scope_uses_missing_art_filter_and_empty_scope_selects_nothing(self):
        with self.sessions() as session:
            library = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
            complete = library.add_album({
                "artist": "Artist", "name": "Complete", "release_mbid": "release-a",
                "image_url": "https://example.test/complete.jpg",
            }).record
            missing = library.add_album({
                "artist": "Artist", "name": "Missing", "release_mbid": "release-b",
            }).record
            unidentified = library.add_album({"artist": "Artist", "name": "Unidentified"}).record
            catalog = AlbumCatalog(session)

            self.assertEqual(
                [row["id"] for row in catalog.artwork_inventory()],
                [complete["id"], missing["id"], unidentified["id"]],
            )
            self.assertEqual([row["id"] for row in catalog.artwork_backfill_candidates()], [missing["id"]])
            self.assertEqual(catalog.artwork_backfill_candidates(ids=[]), [])
            self.assertEqual(
                [row["id"] for row in catalog.artwork_backfill_candidates(ids=[unidentified["id"], complete["id"]])],
                [complete["id"], unidentified["id"]],
            )

    def test_refresh_cannot_update_an_album_outside_the_maintenance_profile(self):
        with self.sessions() as session:
            users = UserRepository(session)
            owner = users.stage_user(slug="owner", display_name="Owner")
            timestamp = "2026-01-01T00:00:00Z"
            created = AlbumLibrary(session, owner).add_album(
                {"artist": "Artist", "name": "Original"}, listen_date=timestamp,
            ).record
            sample_user = ensure_test_profile(session, slug="sample-profile")
            sample_library = AlbumLibrary(session, sample_user)

            with patch.object(session, "commit", wraps=session.commit) as commit:
                with self.assertRaisesRegex(KeyError, "Album is not available for user"):
                    sample_library.replace_metadata(created["id"], {"artist": "Artist", "name": "Renamed"})
            commit.assert_not_called()

        with self.sessions() as session:
            users = UserRepository(session)
            self.assertEqual(AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile")).list_records(), {})
            record = AlbumLibrary(session, users.require_user_by_slug("owner")).list_records()[created["album_key"]]
            self.assertEqual(record["id"], created["id"])
            self.assertEqual(record["listen_history"], [timestamp])

    def test_refresh_checks_target_membership_before_staging_credits(self):
        with self.sessions() as session:
            users = UserRepository(session)
            library = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
            other_library = AlbumLibrary(session, users.stage_user(slug="other", display_name="Other"))
            source = library.add_album({"artist": "Artist", "name": "Source"}).record
            target = other_library.add_album({
                "artist": "Artist", "name": "Target", "release_group_mbid": "target-group",
                "tracklist": [{"title": "Original", "credits": [["Original Producer", "producer"]]}],
            }).record
            refreshed = {
                "artist": "Artist", "name": "Target", "release_group_mbid": "target-group",
                "tracklist": [{"title": "Refreshed", "credits": [["New Producer", "producer"]]}],
            }
            contributor = select(AlbumCreditFact.person_name).where(AlbumCreditFact.album_id == target["id"])

            with patch.object(session, "commit", wraps=session.commit) as commit:
                with self.assertRaisesRegex(KeyError, "Album is not available for user"):
                    library.replace_metadata(source["id"], refreshed)
                self.assertEqual(session.scalars(contributor).one(), "Original Producer")
            commit.assert_not_called()
            session.rollback()

        with self.sessions() as session:
            self.assertEqual(session.scalars(contributor).one(), "Original Producer")
            self.assertEqual(session.get(Album, source["id"]).album_key, source["album_key"])

    def test_refresh_commits_a_scoped_merge_and_its_credit_facts_together(self):
        with self.sessions() as session:
            user = ensure_test_profile(session, slug="sample-profile")
            library = AlbumLibrary(session, user)
            source = library.add_album(
                {"artist": "Artist", "name": "Source"}, listen_date="2026-01-01",
            ).record
            target = library.add_album(
                {"artist": "Artist", "name": "Target", "release_group_mbid": "target-group"},
                listen_date="2026-01-02",
            ).record
            with patch.object(session, "commit", wraps=session.commit) as commit:
                updated = library.replace_metadata(source["id"], {
                    "artist": "Artist", "name": "Target", "release_group_mbid": "target-group",
                    "tracklist": [{"title": "Refreshed", "credits": [["New Producer", "producer"]]}],
                })
            commit.assert_called_once_with()

        with self.sessions() as session:
            library = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
            record = library.list_records()[updated["album_key"]]
            self.assertEqual((updated["album_key"], record["id"]), (target["album_key"], target["id"]))
            self.assertEqual(record["listen_history"], ["2026-01-01", "2026-01-02"])
            self.assertIsNone(session.get(Album, source["id"]))
            fact = session.scalars(select(AlbumCreditFact)).one()
            self.assertEqual((fact.album_id, fact.person_name), (record["id"], "New Producer"))

    def test_credit_insert_failure_rolls_back_metadata_and_previous_facts(self):
        original_tracks = [{"title": "Original", "credits": [["Original Producer", "producer"]]}]
        with self.sessions() as session:
            library = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
            album_id = library.add_album({
                "artist": "Artist", "name": "Album", "tracklist": original_tracks,
            }).change.album_id
            original_fact = session.scalars(select(AlbumCreditFact)).one()
            persisted_fact = (original_fact.id, original_fact.person_name, original_fact.updated_at)
            self.assertEqual(original_fact.person_name, "Original Producer")

        with self.engine.begin() as connection:
            # Raise only after the old credit facts have been cleared.
            connection.exec_driver_sql("""
                CREATE TRIGGER reject_replacement_credit BEFORE INSERT ON album_credit_facts
                WHEN NEW.person_name = 'Rejected Producer' AND NOT EXISTS (
                    SELECT 1 FROM album_credit_facts WHERE album_id = NEW.album_id
                )
                BEGIN
                    SELECT RAISE(ABORT, 'injected credit projection failure');
                END
            """)

        with self.sessions() as session:
            library = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
            with self.assertLogs("backend.app.repositories.sqlite_state_repository", level="ERROR") as logs:
                with self.assertRaisesRegex(IntegrityError, "injected credit projection failure"):
                    library.patch_metadata(album_id, {
                        "tracklist": [{"title": "Changed", "credits": [["Rejected Producer", "producer"]]}],
                    })
            self.assertEqual(logs.records[0].getMessage(), "Credit fact rebuild failed for 1 albums (IntegrityError)")
            session.rollback()

        with self.sessions() as session:
            album = session.get(Album, album_id)
            self.assertEqual(album.metadata_json["tracklist"], original_tracks)
            fact = session.scalars(select(AlbumCreditFact)).one()
            self.assertEqual((fact.id, fact.person_name, fact.updated_at), persisted_fact)

    def test_bulk_reads_keep_profile_data_order_and_constant_statement_counts(self):
        with self.sessions() as session:
            user = ensure_test_profile(session, slug="sample-profile")
            other = UserRepository(session).stage_user(slug="other", display_name="Other")
            library = AlbumLibrary(session, user)
            first = library.add_album({
                "artist": "Artist", "name": "Same Name", "release_group_mbid": "first-group",
                "_manual_input_identity": "manual-alias", "image_url": "https://example.test/cover.jpg",
                "local_image_path": "artwork/local.jpg", "tracklist": [{"title": "First"}],
                "listen_history": ["2026-01-03", "2026-01-01"],
            }).record
            second = library.add_album({
                "artist": "Artist", "name": "Same Name", "release_group_mbid": "second-group",
                "tracklist": [{"title": "Second"}],
            }).record
            library.set_tags(first["id"], ["cohesive"])
            library.set_feedback(first["id"], rating=9, notes="My notes")
            other_library = AlbumLibrary(session, other)
            other_library.add_listen(first["id"], "2026-01-02")
            other_library.set_feedback(first["id"], rating=3, notes="Another profile")

        small_state, small_state_statements = self.measure_reads()
        first_record = small_state["completed_albums"][first["album_key"]]
        second_record = small_state["completed_albums"][second["album_key"]]
        self.assertEqual(first_record["listen_history"], ["2026-01-01", "2026-01-03"])
        self.assertEqual((first_record["your_tags"], first_record["rating"], first_record["notes"]), (["cohesive"], 9, "My notes"))
        self.assertEqual(first_record["image_url"], "/media/artwork/local.jpg")
        self.assertEqual(first_record["remote_image_url"], "https://example.test/cover.jpg")
        self.assertNotIn("_manual_input_identity", first_record)
        self.assertEqual(second_record["listen_history"], [])

        with self.sessions() as session:
            user_id = ensure_test_profile(session, slug="sample-profile").id
            albums = [
                Album(album_key=f"Other - Album {index:02}", artist="Other", name=f"Album {index:02}")
                for index in range(40)
            ]
            session.add_all(albums)
            session.flush()
            session.add_all(UserAlbum(user_id=user_id, album_id=album.id) for album in albums)
            session.commit()

        large_state, large_state_statements = self.measure_reads()
        self.assertEqual(len(large_state["completed_albums"]), 42)
        self.assertEqual(list(large_state["completed_albums"]), sorted(large_state["completed_albums"]))
        self.assertEqual((len(small_state_statements), len(large_state_statements)), (5, 5))

        with self.sessions() as session:
            session.execute(text("UPDATE albums SET metadata_json = x'80' WHERE id = :id"), {"id": first["id"]})
            session.commit()
        with self.sessions() as session:
            state = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile")).load()
            corrupt = state["completed_albums"][first["album_key"]]
            self.assertNotIn("tracklist", corrupt)
            self.assertEqual(corrupt["listen_history"], first_record["listen_history"])
            self.assertEqual(corrupt["image_url"], first_record["image_url"])
            self.assertEqual(corrupt["notes"], first_record["notes"])

    def measure_reads(self):
        statements = []

        def collect(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        with self.sessions() as session:
            user = ensure_test_profile(session, slug="sample-profile")
            event.listen(self.engine, "before_cursor_execute", collect)
            try:
                state = AlbumStateRepository(session, user).load()
                return state, statements.copy()
            finally:
                event.remove(self.engine, "before_cursor_execute", collect)
