"""Check profile creation and explicit selection through application entry points."""

import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.job_database import job_session, job_session_factory
from backend.app.main import create_app
from backend.app.services.metadata import entrypoints as metadata_refresh
from backend.app.services.tracking import entrypoints
from one_time_scripts import _refresh_metadata
from tests.listening_persistence_fixture import upgrade


class ExplicitProfileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict("os.environ", {
            "DATABASE_URL": f"sqlite:///{Path(directory.name) / 'profiles.sqlite'}",
            "DATA_DIR": directory.name,
            "MEDIA_DIR": directory.name,
        })
        env.start()
        self.addCleanup(env.stop)

    def test_empty_startup_and_repeated_listing_do_not_create_profiles(self):
        for _ in range(2):
            with TestClient(create_app()) as client:
                for _ in range(2):
                    self.assertEqual(client.get("/api/users").json(), [])
                self.assertEqual(client.get("/api/users/missing/album-state").status_code, 404)
                self.assertEqual(client.get("/api/users").json(), [])

    def test_metadata_refresh_requires_an_existing_profile(self):
        with job_session() as session:
            UserRepository(session).stage_user(slug="listener", display_name="Listener")
            session.commit()

        with patch("backend.app.services.metadata.lookup.get_album_metadata") as remote:
            with self.assertRaises(KeyError):
                _refresh_metadata.refresh_configured_albums("missing")
            remote.assert_not_called()

        with job_session() as session:
            self.assertEqual([user.slug for user in UserRepository(session).list_users()], ["listener"])

    def test_tracking_command_requires_and_passes_the_profile_slug(self):
        from backend.app.jobs import track_user

        with patch("sys.argv", ["track_user"]), self.assertRaises(SystemExit) as error:
            track_user.main()
        self.assertEqual(error.exception.code, 2)

        sessions = object()
        with (
            patch("sys.argv", ["track_user", "--user-slug", "listener"]),
            patch.object(track_user, "job_session_factory", return_value=nullcontext(sessions)),
            patch.object(track_user, "poll_connections") as sync,
            patch.object(track_user, "configure_logging"),
        ):
            track_user.main()
        sync.assert_called_once_with(user_slug="listener", open_session=sessions)

    def test_all_profile_worker_handles_empty_database(self):
        with job_session_factory(initialize=False) as sessions:
            with sessions() as session:
                upgrade(session.get_bind())
            with patch.object(entrypoints, "job_session_factory", return_value=nullcontext(sessions)):
                self.assertEqual(entrypoints.run_tracking_for_all_users(), [])
            with sessions() as session:
                self.assertEqual(UserRepository(session).list_users(), [])

    def test_maintenance_commands_require_profile_before_opening_database(self):
        from one_time_scripts import _dedupe_albums, _refresh_metadata

        for module in (_dedupe_albums, _refresh_metadata):
            with self.subTest(module=module.__name__), patch("sys.argv", [module.__name__]):
                with self.assertRaises(SystemExit) as error:
                    module.main()
                self.assertEqual(error.exception.code, 2)

    def test_maintenance_refreshes_only_selected_library(self):
        from one_time_scripts import _dedupe_albums

        with job_session() as session:
            users = UserRepository(session)
            selected = users.stage_user(slug="selected", display_name="Selected")
            other = users.stage_user(slug="other", display_name="Other")
            AlbumLibrary(session, selected).add_album({
                "artist": "Artist", "name": "Selected", "source": "manual",
                "release_group_mbid": "selected-group",
            }, listen_date="2026-01-01")
            AlbumLibrary(session, other).add_album({
                "artist": "Artist", "name": "Selected", "source": "manual",
                "release_group_mbid": "other-group",
            })
            foreign = AlbumLibrary(session, other).add_album({
                "artist": "Artist", "name": "Other", "source": "manual",
            }, listen_date="2026-01-02")
            foreign_selection = metadata_refresh.RefreshSelection.from_album(
                AlbumLibrary(session, other).require_member(foreign.record["id"]),
            )
            profile = metadata_refresh.pin_operator_profile(session, "selected")
            with self.assertRaises(KeyError):
                metadata_refresh.select_operator_album(session, profile, key="Artist - Other")
            selection = metadata_refresh.select_operator_album(session, profile, artist="artist", title="selected")

        with job_session_factory(initialize=False) as sessions:
            with patch("backend.app.services.metadata.lookup.get_album_metadata") as remote:
                actions = _dedupe_albums.refresh_candidates(sessions, profile, [foreign_selection])
                self.assertIn("skipped", actions[0])
                remote.assert_not_called()

            with patch("backend.app.services.metadata.lookup.get_album_metadata", return_value={"release_year": 2020}) as remote:
                result = metadata_refresh.refresh_operator_album(sessions, profile, selection)
                self.assertEqual(result.record["album_key"], "Artist - Selected")
                remote.assert_called_once_with("Artist", "Selected", spotify_url=None)
