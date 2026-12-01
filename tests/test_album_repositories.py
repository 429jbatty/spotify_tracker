import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import create_schema, ensure_test_profile, seed_album_state
from backend.app.database.models import Album, AlbumCreditFact, AlbumListen, UserAlbum
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository


def sample_album_state():
    return {
        "last_checked": "2026-04-18T16:14:25.872Z",
        "albums_in_progress": {
            "spotify-album-id": {
                "album_name": "Album In Progress",
                "artist": "Artist",
                "total_tracks": 10,
                "played_tracks": ["track-1", "track-2"],
                "first_played": "2026-04-18T15:00:00.000Z",
                "last_played": "2026-04-18T15:08:00.000Z",
            }
        },
        "completed_albums": {
            "Artist - Finished Album": {
                "artist": "Artist",
                "name": "Finished Album",
                "artist_mbid": "artist-mbid",
                "release_group_mbid": "release-group-mbid",
                "release_mbid": "release-mbid",
                "label": "Label",
                "release_year": 2026,
                "release_month": 4,
                "release_day": 18,
                "tracklist": [
                    {
                        "position": "1",
                        "title": "Opening Track",
                        "credits": [["Producer", "producer", ""]],
                        "recording_mbid": "recording-mbid",
                    }
                ],
                "genres": ["rock"],
                "tags": ["indie"],
                "image_url": "https://example.test/cover.jpg",
                "source": "musicbrainz",
                "listen_history": [
                    "2026-04-18T15:45:00.000Z",
                    "2026-04-18T16:45:00.000Z",
                ],
            },
            "Sparse Artist - Sparse Album": {
                "artist": "Sparse Artist",
                "name": "Sparse Album",
                "listen_history": ["2026-04-17T15:45:00.000Z"],
            },
        },
        "most_recently_listened": ["Artist - Finished Album"],
    }


class AlbumStateRepositoryTests(unittest.TestCase):
    def _session_factory(self, temp_dir):
        database_path = Path(temp_dir) / "tracker.sqlite"
        database_url = f"sqlite:///{database_path}"
        engine = create_schema(database_url)
        return sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def test_staging_the_same_listen_twice_counts_once_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                user = ensure_test_profile(session, slug="sample-profile")
                library = AlbumLibrary(session, user)
                created = library.add_album({"artist": "Artist", "name": "Record"})
                album_id = created.change.album_id
                album = library.catalog.require_by_id(album_id)
                listened_at = "2026-04-18T18:00:00Z"

                self.assertEqual(library.stage_album_listen(album, listened_at).listens_added, (listened_at,))
                self.assertEqual(library.stage_album_listen(album, listened_at).listens_added, ())
                self.assertEqual(library.listen_timestamps(album_id), [listened_at])
                session.rollback()

            with session_factory() as session:
                library = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
                self.assertEqual(library.listen_timestamps(album_id), [])

    def test_load_album_state_includes_progress_listens_and_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
                seed_album_state(session, repository.user, sample_album_state())
                loaded = repository.load()

        self.assertEqual(loaded["last_checked"], "2026-04-18T16:14:25.872Z")
        self.assertEqual(
            loaded["albums_in_progress"]["spotify-album-id"]["played_tracks"],
            ["track-1", "track-2"],
        )

        album = loaded["completed_albums"]["Artist - Finished Album"]
        self.assertEqual(album["artist"], "Artist")
        self.assertEqual(album["name"], "Finished Album")
        self.assertEqual(album["release_group_mbid"], "release-group-mbid")
        self.assertEqual(album["image_url"], "https://example.test/cover.jpg")
        self.assertEqual(album["remote_image_url"], "https://example.test/cover.jpg")
        self.assertIsNone(album["local_image_path"])
        self.assertEqual(album["tracklist"][0]["title"], "Opening Track")
        self.assertEqual(
            album["listen_history"],
            ["2026-04-18T15:45:00.000Z", "2026-04-18T16:45:00.000Z"],
        )
        self.assertEqual(album["your_tags"], [])
        self.assertIsNone(album["rating"])
        self.assertIsNone(album["notes"])
        self.assertEqual(loaded["most_recently_listened"][0], "Artist - Finished Album")


    def test_adding_the_same_album_and_listens_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                library = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
                for record in sample_album_state()["completed_albums"].values():
                    library.add_album(record)
                    library.add_album(record)

                album_count = len(session.scalars(select(Album)).all())
                listen_count = len(session.scalars(select(AlbumListen)).all())

        self.assertEqual(album_count, 2)
        self.assertEqual(listen_count, 3)

    def test_adding_an_album_projects_credit_facts_from_persisted_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                seed_album_state(session, ensure_test_profile(session, slug="sample-profile"), sample_album_state())

                facts = session.scalars(
                    select(AlbumCreditFact).order_by(AlbumCreditFact.person_name)
                ).all()

        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].person_name, "Producer")
        self.assertEqual(facts[0].raw_role, "producer")
        self.assertEqual(facts[0].track_count, 1)

    def test_removing_an_unowned_album_removes_credit_facts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                user = ensure_test_profile(session, slug="sample-profile")
                seed_album_state(session, user, sample_album_state())
                library = AlbumLibrary(session, user)
                album_id = library.catalog.require_by_key("Artist - Finished Album").id
                library.remove_album(album_id)

                album_count = len(session.scalars(select(Album)).all())
                credit_fact_count = len(session.scalars(select(AlbumCreditFact)).all())

        self.assertEqual(album_count, 1)
        self.assertEqual(credit_fact_count, 0)

    def test_replace_completed_album_metadata_preserves_listens_and_renames_key(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
                seed_album_state(session, repository.user, sample_album_state())
                library = AlbumLibrary(session, repository.user)
                target = library.find_for_refresh(key="Artist - Finished Album")
                updated = library.replace_metadata(
                    target.id,
                    {
                        "artist": "Artist",
                        "name": "Canonical Album",
                        "release_year": 2027,
                        "source": "musicbrainz",
                    },
                )
                loaded = repository.load()

                album_count = len(session.scalars(select(Album)).all())
                listen_count = len(session.scalars(select(AlbumListen)).all())

        self.assertEqual(updated["album_key"], "Artist - Canonical Album")
        self.assertEqual(album_count, 2)
        self.assertEqual(listen_count, 3)
        self.assertNotIn("Artist - Finished Album", loaded["completed_albums"])
        self.assertEqual(
            loaded["completed_albums"]["Artist - Canonical Album"]["listen_history"],
            ["2026-04-18T15:45:00.000Z", "2026-04-18T16:45:00.000Z"],
        )
        self.assertEqual(
            loaded["completed_albums"]["Artist - Canonical Album"]["release_year"],
            2027,
        )

    def test_replacing_metadata_replaces_existing_credit_facts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
                seed_album_state(session, repository.user, sample_album_state())
                library = AlbumLibrary(session, repository.user)
                target = library.find_for_refresh(key="Artist - Finished Album")
                library.replace_metadata(
                    target.id,
                    {
                        "artist": "Artist",
                        "name": "Finished Album",
                        "source": "musicbrainz",
                        "tracklist": [
                            {
                                "position": "1",
                                "title": "Replacement Track",
                                "credits": [["New Producer", "producer", ""]],
                            }
                        ],
                    },
                )
                facts = session.scalars(
                    select(AlbumCreditFact).order_by(AlbumCreditFact.person_name)
                ).all()

        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].person_name, "New Producer")
        self.assertEqual(facts[0].raw_role, "producer")

    def test_find_completed_album_key_supports_exact_and_casefolded_lookup(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
                seed_album_state(session, repository.user, sample_album_state())

                library = AlbumLibrary(session, repository.user)
                exact = library.find_for_refresh(
                    artist="Artist",
                    title="Finished Album",
                ).album_key
                casefolded = library.find_for_refresh(
                    artist="artist",
                    title="finished album",
                ).album_key

        self.assertEqual(exact, "Artist - Finished Album")
        self.assertEqual(casefolded, "Artist - Finished Album")

    def test_update_user_album_tags_persists_per_user_tags(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
                seed_album_state(session, repository.user, sample_album_state())
                album_id = repository.load()["completed_albums"][
                    "Artist - Finished Album"
                ]["id"]

                result = AlbumLibrary(session, repository.user).set_tags(
                    album_id, ["atmospheric", "cohesive"],
                )

        self.assertEqual(result.record["your_tags"], ["atmospheric", "cohesive"])
        self.assertEqual(result.tags_added, ["atmospheric", "cohesive"])
        self.assertEqual(result.tags_removed, [])

    def test_update_user_album_feedback_persists_rating_and_notes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
                seed_album_state(session, repository.user, sample_album_state())
                album_id = repository.load()["completed_albums"][
                    "Artist - Finished Album"
                ]["id"]

                result = AlbumLibrary(session, repository.user).set_feedback(
                    album_id, rating=8, notes="Huge low end and great pacing.",
                )

        self.assertEqual(result.record["rating"], 8)
        self.assertEqual(result.record["notes"], "Huge low end and great pacing.")
        self.assertEqual((result.rating_change, result.note_change), ("added", "added"))

    def test_replace_completed_album_metadata_preserves_existing_local_image_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)

            with session_factory() as session:
                repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
                seed_album_state(session, repository.user, sample_album_state())

                album = session.scalars(
                    select(Album).where(Album.album_key == "Artist - Finished Album")
                ).one()
                album.local_image_path = "artwork/release-group-mbid.jpg"
                session.commit()

                library = AlbumLibrary(session, repository.user)
                target = library.find_for_refresh(key="Artist - Finished Album")
                library.replace_metadata(
                    target.id,
                    {
                        "artist": "Artist",
                        "name": "Finished Album",
                        "image_url": "https://example.test/new-cover.jpg",
                        "source": "musicbrainz",
                    },
                )
                loaded = repository.load()

        album = loaded["completed_albums"]["Artist - Finished Album"]
        self.assertEqual(album["image_url"], "/media/artwork/release-group-mbid.jpg")
        self.assertEqual(
            album["remote_image_url"],
            "https://example.test/new-cover.jpg",
        )
        self.assertEqual(album["local_image_path"], "artwork/release-group-mbid.jpg")

    def test_canonical_identity_reuses_release_group_across_sources(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                repository = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
                imported = repository.add_album(
                    {
                        "artist": "Charli XCX",
                        "name": "how i’m feeling now",
                        "release_group_mbid": "e6f8d52b-3b24-4546-b86d-99d79b0df209",
                        "source": "spotify_import",
                    },
                    listen_date="2025-01-01T00:00:00Z",
                ).record
                repository.set_tags(imported["id"], ["cohesive"])
                repository.set_feedback(
                    imported["id"], rating=9, notes="Keep this note"
                )
                synced = repository.add_album(
                    {
                        "artist": "Charli xcx",
                        "name": "how i'm feeling now",
                        "release_group_mbid": "e6f8d52b-3b24-4546-b86d-99d79b0df209",
                        "source": "spotify_sync",
                    },
                    listen_date="2026-01-01T00:00:00Z",
                ).record

                albums = session.scalars(select(Album)).all()

        self.assertEqual(len(albums), 1)
        self.assertEqual(synced["id"], imported["id"])
        self.assertEqual(synced["listen_history"], ["2025-01-01T00:00:00Z", "2026-01-01T00:00:00Z"])
        self.assertEqual(synced["your_tags"], ["cohesive"])
        self.assertEqual(synced["rating"], 9)
        self.assertEqual(synced["notes"], "Keep this note")

    def test_canonical_identity_normalizes_punctuation_without_mbids(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                repository = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
                first = repository.add_album(
                    {"artist": "Beyoncé", "name": "Lemonade", "source": "manual"},
                    listen_date="2025-01-01T00:00:00Z",
                ).record
                second = repository.add_album(
                    {"artist": "beyonce", "name": "LEMONADE", "source": "spotify_import"},
                    listen_date="2026-01-01T00:00:00Z",
                ).record

        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(second["listen_history"]), 2)

    def test_canonical_identity_reuses_release_groups_in_each_source_order(self):
        source_pairs = [
            ("spotify_import", "spotify_sync"),
            ("spotify_sync", "spotify_import"),
            ("manual", "spotify_sync"),
            ("spotify_import", "manual"),
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            for index, (first_source, second_source) in enumerate(source_pairs):
                with self.subTest(first=first_source, second=second_source):
                    with session_factory() as session:
                        repository = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
                        first = repository.add_album(
                            {
                                "artist": "Artist Name",
                                "name": f"Album Name {index}",
                                "release_group_mbid": f"{index}-pair-rg",
                                "source": first_source,
                                "entry_source": first_source,
                            },
                            listen_date="2025-01-01T00:00:00Z",
                        ).record
                        second = repository.add_album(
                            {
                                "artist": "artist name",
                                "name": f"album name {index}",
                                "release_group_mbid": f"{index}-pair-rg",
                                "source": second_source,
                                "entry_source": second_source,
                            },
                            listen_date="2026-01-01T00:00:00Z",
                        ).record

                    self.assertEqual(first["id"], second["id"])

    def test_conflicting_release_groups_are_not_merged_by_text_identity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                repository = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
                first = repository.add_album(
                    {"artist": "Artist", "name": "Album", "release_group_mbid": "rg-one"},
                    listen_date="2025-01-01T00:00:00Z",
                ).record
                second = repository.add_album(
                    {"artist": "Artist", "name": "Album", "release_group_mbid": "rg-two"},
                    listen_date="2026-01-01T00:00:00Z",
                ).record

        self.assertNotEqual(first["id"], second["id"])

    def test_metadata_refresh_merges_existing_release_group_identity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                repository = AlbumLibrary(session, ensure_test_profile(session, slug="sample-profile"))
                source = repository.add_album(
                    {"artist": "Source Artist", "name": "Source Album"},
                    listen_date="2025-01-01T00:00:00Z",
                ).record
                target = repository.add_album(
                    {
                        "artist": "Target Artist",
                        "name": "Target Album",
                        "release_group_mbid": "refreshed-rg",
                    },
                    listen_date="2026-01-01T00:00:00Z",
                ).record
                refreshed = repository.replace_metadata(
                    source["id"],
                    {
                        "artist": "Source Artist",
                        "name": "Source Album",
                        "release_group_mbid": "refreshed-rg",
                    },
                )

        self.assertEqual(refreshed["id"], target["id"])
        self.assertEqual(len(refreshed["listen_history"]), 2)


if __name__ == "__main__":
    unittest.main()
