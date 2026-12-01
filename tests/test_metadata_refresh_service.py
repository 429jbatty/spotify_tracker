import unittest
import os
import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from one_time_scripts import _refresh_metadata as refresh
from backend.app.album_identity import normalized_artist_title_identity
from backend.app.database.models import Album, AlbumCreditFact
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.credit_repository import CreditRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.job_database import job_session, job_session_factory
from tests.database_helpers import load_profile_album_state, seed_profile_album_state


def state_with_album():
    return {
        "last_checked": None,
        "albums_in_progress": {},
        "most_recently_listened": [],
        "completed_albums": {
            "Artist - Old Title": {
                "artist": "Artist",
                "name": "Old Title",
                "release_year": 1999,
                "listen_history": ["2026-04-01T10:00:00.000Z"],
                "source": "musicbrainz",
            }
        },
    }


class MetadataRefreshServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        url = f"sqlite:///{Path(directory.name) / 'tracker.sqlite'}"
        env = patch.dict(os.environ, {"DATABASE_URL": url})
        env.start()
        self.addCleanup(env.stop)

    def _refresh_one(self, *, user_slug, key=None, artist=None, album=None):
        with (
            patch.object(refresh, "REFRESH_ALL", False),
            patch.object(refresh, "CONTINUE_ON_ERROR", False),
            patch.object(refresh, "ALBUM_KEYS", [key] if key else []),
            patch.object(refresh, "ALBUMS", [] if key else [{"artist": artist, "album": album}]),
        ):
            return refresh.refresh_configured_albums(user_slug)[0]

    def test_refresh_album_preserves_listen_history_and_replaces_metadata(self):
        state = state_with_album()

        seed_profile_album_state(state, user_slug="sample-profile")
        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            return_value={
                "artist": "Artist",
                "name": "Old Title",
                "release_year": 2001,
                "image_url": "https://example.test/cover.jpg",
                "source": "musicbrainz",
            },
        ) as get_album_metadata:
            result = self._refresh_one(
                user_slug="sample-profile",
                artist="Artist",
                album="Old Title",
            )

        album = load_profile_album_state("sample-profile")["completed_albums"]["Artist - Old Title"]

        get_album_metadata.assert_called_once_with(
            "Artist",
            "Old Title",
            spotify_url=None,
        )
        self.assertTrue(result.refreshed)
        self.assertEqual(album["release_year"], 2001)
        self.assertEqual(album["image_url"], "https://example.test/cover.jpg")
        self.assertEqual(album["listen_history"], ["2026-04-01T10:00:00.000Z"])

    def test_refresh_album_preserves_existing_values_when_refreshed_values_are_null(self):
        state = state_with_album()
        state["completed_albums"]["Artist - Old Title"].update(
            {
                "label": "Existing Label",
                "image_url": "https://example.test/existing.jpg",
                "remote_image_url": "https://example.test/existing.jpg",
            }
        )

        seed_profile_album_state(state, user_slug="sample-profile")
        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            return_value={
                "artist": "Artist",
                "name": "Old Title",
                "label": None,
                "image_url": None,
                "release_year": 2001,
                "source": "musicbrainz",
            },
        ):
            result = self._refresh_one(
                user_slug="sample-profile",
                artist="Artist",
                album="Old Title",
            )

        album = load_profile_album_state("sample-profile")["completed_albums"]["Artist - Old Title"]

        self.assertEqual(result.status, "refreshed_with_warnings")
        self.assertEqual(album["label"], "Existing Label")
        self.assertEqual(album["image_url"], "https://example.test/existing.jpg")
        self.assertEqual(album["release_year"], 2001)
        self.assertNotIn("_refresh_warnings", album)

    def test_refresh_album_updates_remote_artwork_when_new_artwork_is_found(self):
        state = state_with_album()
        state["completed_albums"]["Artist - Old Title"].update(
            {
                "image_url": "/media/artwork/existing.jpg",
                "remote_image_url": "https://example.test/old.jpg",
                "local_image_path": "artwork/existing.jpg",
            }
        )

        seed_profile_album_state(state, user_slug="sample-profile")
        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            return_value={
                "artist": "Artist",
                "name": "Old Title",
                "image_url": "https://example.test/new.jpg",
                "source": "musicbrainz",
            },
        ):
            self._refresh_one(
                user_slug="sample-profile",
                artist="Artist",
                album="Old Title",
            )

        album = load_profile_album_state("sample-profile")["completed_albums"]["Artist - Old Title"]

        self.assertEqual(album["image_url"], "/media/artwork/existing.jpg")
        self.assertEqual(album["remote_image_url"], "https://example.test/new.jpg")
        self.assertEqual(album["local_image_path"], "artwork/existing.jpg")

    def test_refresh_album_updates_key_when_canonical_metadata_changes(self):
        state = state_with_album()

        seed_profile_album_state(state, user_slug="sample-profile")
        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            return_value={
                "artist": "Artist",
                "name": "Canonical Title",
                "source": "musicbrainz",
            },
        ):
            result = self._refresh_one(
                user_slug="sample-profile",
                key="Artist - Old Title",
            )

        state = load_profile_album_state("sample-profile")
        self.assertEqual(result.key, "Artist - Canonical Title")
        self.assertNotIn("Artist - Old Title", state["completed_albums"])
        self.assertIn("Artist - Canonical Title", state["completed_albums"])
        self.assertEqual(
            state["completed_albums"]["Artist - Canonical Title"]["listen_history"],
            ["2026-04-01T10:00:00.000Z"],
        )

    def test_refresh_all_records_failures_when_continuing(self):
        state = {
            "completed_albums": {
                "Artist - Album": {
                    "artist": "Artist",
                    "name": "Album",
                    "listen_history": ["2026-04-01T10:00:00.000Z"],
                },
                "Missing - Album": {
                    "artist": "Missing",
                    "name": "Album",
                    "listen_history": ["2026-04-02T10:00:00.000Z"],
                },
            }
        }

        def fake_metadata(artist, album, spotify_url=None):
            if artist == "Missing":
                return {}
            return {
                "artist": artist,
                "name": album,
                "source": "musicbrainz",
            }

        seed_profile_album_state(state, user_slug="sample-profile")
        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            side_effect=fake_metadata,
        ):
            results = refresh.refresh_configured_albums("sample-profile")

        self.assertEqual(len(results), 2)
        self.assertEqual([result.refreshed for result in results], [True, False])
        self.assertEqual(results[1].status, "skipped_no_match")
        self.assertIn("No metadata returned", results[1].error)

    def test_refresh_all_skips_low_confidence_metadata_without_overwriting(self):
        state = state_with_album()

        seed_profile_album_state(state, user_slug="sample-profile")
        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            return_value={
                "artist": "Wrong Artist",
                "name": "Wrong Album",
                "release_year": 2026,
                "source": "musicbrainz",
                "_musicbrainz_match": {"confidence": 60},
            },
        ):
            results = refresh.refresh_configured_albums("sample-profile")

        album = load_profile_album_state("sample-profile")["completed_albums"]["Artist - Old Title"]

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].refreshed)
        self.assertEqual(results[0].status, "skipped_low_confidence")
        self.assertEqual(album["artist"], "Artist")
        self.assertEqual(album["name"], "Old Title")
        self.assertEqual(album["release_year"], 1999)

    def test_refresh_album_and_save_uses_direct_sqlite_update(self):
        seed_profile_album_state(state_with_album(), user_slug="sample-profile")

        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            return_value={
                "artist": "Artist",
                "name": "Canonical Title",
                "release_year": 2001,
                "source": "musicbrainz",
            },
        ), patch(
            "backend.app.database.repositories.album_state.AlbumStateRepository.load",
            side_effect=AssertionError("load_state should not be called"),
        ):
            result = self._refresh_one(user_slug="sample-profile", key="Artist - Old Title")

        loaded = load_profile_album_state("sample-profile")

        self.assertEqual(result.key, "Artist - Canonical Title")
        self.assertNotIn("Artist - Old Title", loaded["completed_albums"])
        self.assertEqual(
            loaded["completed_albums"]["Artist - Canonical Title"]["listen_history"],
            ["2026-04-01T10:00:00.000Z"],
        )
        self.assertEqual(
            loaded["completed_albums"]["Artist - Canonical Title"]["release_year"],
            2001,
        )

    def test_key_refresh_rejects_a_concurrent_rename_during_remote_lookup(self):
        seed_profile_album_state(state_with_album(), user_slug="sample-profile")

        def rename_during_lookup(*_args, **_kwargs):
            with job_session(initialize=False) as other_session:
                other_session.execute(
                    text(
                        "UPDATE albums "
                        "SET album_key = :key, name = :title, normalized_identity = :identity "
                        "WHERE album_key = :original_key"
                    ),
                    {
                        "key": "Artist - Concurrent Title",
                        "title": "Concurrent Title",
                        "identity": normalized_artist_title_identity("Artist", "Concurrent Title"),
                        "original_key": "Artist - Old Title",
                    },
                )
                other_session.commit()
            return {
                "artist": "Artist", "name": "Remote Title", "release_year": 2001,
                "source": "musicbrainz",
            }

        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            side_effect=rename_during_lookup,
        ):
            with self.assertRaisesRegex(ValueError, "album changed during metadata lookup"):
                self._refresh_one(user_slug="sample-profile", artist="artist", album="old title")

        completed = load_profile_album_state("sample-profile")["completed_albums"]
        self.assertEqual(list(completed), ["Artist - Concurrent Title"])
        self.assertEqual(completed["Artist - Concurrent Title"]["release_year"], 1999)
        self.assertEqual(
            completed["Artist - Concurrent Title"]["listen_history"],
            ["2026-04-01T10:00:00.000Z"],
        )

    def test_key_refresh_preserves_concurrent_values_when_provider_omits_fields(self):
        state = state_with_album()
        key = "Artist - Old Title"
        state["completed_albums"][key]["_manual_input_identity"] = "original"
        seed_profile_album_state(state, user_slug="sample-profile")

        def update_identity_during_lookup(*_args, **_kwargs):
            with job_session(initialize=False) as other_session:
                album = other_session.scalars(select(Album).where(Album.album_key == key)).one()
                album.label = "Concurrent label"
                album.metadata_json = {**album.metadata_json, "_manual_input_identity": "concurrent"}
                other_session.commit()
            return {
                "artist": "Artist", "name": "Old Title", "release_year": 2001, "label": None,
                "source": "musicbrainz",
            }

        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            side_effect=update_identity_during_lookup,
        ):
            result = self._refresh_one(user_slug="sample-profile", key=key)

        self.assertTrue(result.refreshed)
        with job_session(initialize=False) as session:
            album = session.scalars(select(Album).where(Album.album_key == key)).one()
            self.assertEqual(album.release_year, 2001)
            self.assertEqual(album.label, "Concurrent label")
            self.assertEqual(album.metadata_json["_manual_input_identity"], "concurrent")

    def test_refresh_all_albums_and_save_uses_direct_sqlite_updates(self):
        state = state_with_album()
        state["completed_albums"]["Second Artist - Album"] = {
            "artist": "Second Artist",
            "name": "Album",
            "listen_history": ["2026-04-02T10:00:00.000Z"],
            "source": "musicbrainz",
        }

        def fake_metadata(artist, album, spotify_url=None):
            return {
                "artist": artist,
                "name": f"{album} Refreshed",
                "source": "musicbrainz",
            }

        seed_profile_album_state(state, user_slug="sample-profile")

        with patch(
            "backend.app.services.metadata.lookup.get_album_metadata",
            side_effect=fake_metadata,
        ), patch(
            "backend.app.database.repositories.album_state.AlbumStateRepository.load",
            side_effect=AssertionError("load_state should not be called"),
        ):
            results = refresh.refresh_configured_albums("sample-profile")

        loaded = load_profile_album_state("sample-profile")

        self.assertEqual([result.refreshed for result in results], [True, True])
        self.assertIn("Artist - Old Title Refreshed", loaded["completed_albums"])
        self.assertIn("Second Artist - Album Refreshed", loaded["completed_albums"])
        self.assertEqual(
            loaded["completed_albums"]["Artist - Old Title Refreshed"][
                "listen_history"
            ],
            ["2026-04-01T10:00:00.000Z"],
        )


    def test_configured_batch_rejects_changed_candidate_before_its_lookup(self):
        state = state_with_album()
        state["completed_albums"]["Second Artist - Album"] = {
            "artist": "Second Artist", "name": "Album", "release_year": 1998,
        }
        seed_profile_album_state(state, user_slug="sample-profile")

        with job_session_factory(initialize=False) as sessions:
            pool = sessions.kw["bind"].pool

            def refresh_first(*_args, **_kwargs):
                self.assertEqual(pool.checkedout(), 0)
                with sessions() as other:
                    library = AlbumLibrary(other, UserRepository(other).require_user_by_slug("sample-profile"))
                    target = library.find_for_refresh(key="Second Artist - Album")
                    library.patch_metadata(target.id, {"name": "Different Title"})
                return {"release_year": 2001}

            with (
                patch.object(refresh, "job_session_factory", return_value=nullcontext(sessions)),
                patch.object(refresh, "REFRESH_ALL", False),
                patch.object(refresh, "ALBUM_KEYS", ["Artist - Old Title", "Second Artist - Album"]),
                patch.object(refresh, "ALBUMS", []),
                patch("backend.app.services.metadata.lookup.get_album_metadata", side_effect=refresh_first) as remote,
            ):
                results = refresh.refresh_configured_albums("sample-profile")

        remote.assert_called_once_with("Artist", "Old Title", spotify_url=None)
        self.assertEqual([result.refreshed for result in results], [True, False])
        self.assertEqual((results[1].key, results[1].album), ("Second Artist - Album", "Album"))
        self.assertIn("album changed", results[1].error)
        records = load_profile_album_state("sample-profile")["completed_albums"]
        self.assertEqual(records["Second Artist - Different Title"]["release_year"], 1998)

    def test_batch_rolls_back_metadata_and_credit_facts_then_continues(self):
        state = state_with_album()
        state["completed_albums"]["Artist - Old Title"]["tracklist"] = [
            {"title": "Original", "credits": [["Original Producer", "producer"]]},
        ]
        state["completed_albums"]["Second Artist - Album"] = {
            "artist": "Second Artist", "name": "Album", "release_year": 1998,
        }
        seed_profile_album_state(state, user_slug="sample-profile")
        with job_session(initialize=False) as session:
            failed_id = session.scalar(select(Album.id).where(Album.album_key == "Artist - Old Title"))

        stage = CreditRepository.stage_changed_album_credits

        def fail_after_projection(repository, ids):
            stage(repository, ids)
            if ids == [failed_id]:
                raise IntegrityError("UPDATE private_record", ("private-token",), RuntimeError("private-body"))

        with (
            patch.object(CreditRepository, "stage_changed_album_credits", fail_after_projection),
            patch("backend.app.services.metadata.lookup.get_album_metadata", return_value={
                "release_year": 2001,
                "tracklist": [{"title": "Updated", "credits": [["New Producer", "producer"]]}],
            }),
        ):
            results = refresh.refresh_configured_albums("sample-profile")

        self.assertEqual([result.refreshed for result in results], [False, True])
        self.assertEqual(results[0].error, "Metadata refresh failed (IntegrityError).")
        with job_session(initialize=False) as session:
            self.assertEqual(session.get(Album, failed_id).release_year, 1999)
            producer = session.scalar(select(AlbumCreditFact.person_name).where(AlbumCreditFact.album_id == failed_id))
            self.assertEqual(producer, "Original Producer")
            second = session.scalar(select(Album).where(Album.album_key == "Second Artist - Album"))
            self.assertEqual(second.release_year, 2001)


if __name__ == "__main__":
    unittest.main()
