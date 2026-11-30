from datetime import timedelta
from unittest.mock import call, patch

from dateutil.parser import isoparse
from structlog.contextvars import merge_contextvars
from structlog.testing import capture_logs

from backend.app.database.models import User
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.spotify_tracking_records import TrackingCompletion
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_write
from backend.app.services.spotify_tracking import preparation
from backend.app.services.spotify_tracking.models import TrackingConflict
from tests.database_helpers import connect_spotify_fixture
from tests.spotify_tracking_fixture import SpotifyTrackingFixture


class SpotifyCatalogAmbiguityTests(SpotifyTrackingFixture):
    def add_competing_catalog_albums(self):
        with self.sessions() as session:
            other = UserRepository(session).ensure_user(slug="other")
            session.commit()
            self.add_album(session, group="first-group")
            return self.add_album(session, user_id=other.id, group="second-group")

    def test_mixed_page_retains_distinct_listens_until_resolved_on_an_empty_page(self):
        self.add_competing_catalog_albums()
        self.spotify.fetch_album_facts.side_effect = lambda album_id: {
            "album_type": "album", "total_tracks": 10 if album_id == "partial" else 1,
        }
        self.spotify.fetch_recent_tracks.side_effect = [
            [
                self.play(self.first),
                self.play(self.second, spotify_album_id="valid", title="Valid"),
                self.play(self.second, spotify_album_id="partial", title="Partial"),
            ],
            [self.play(self.third)],
            [],
            [],
        ]
        with capture_logs(processors=[merge_contextvars]) as events:
            self.assertEqual(self.run_sync(manual=True), {
                "tracks_fetched": 3, "completed_albums": 1,
                "deferred_completions": 1, "net_album_count_change": 1,
            })
        deferred_event = next(event for event in events if event["event"] == "spotify_sync_catalog_ambiguity")
        self.assertEqual(deferred_event["log_level"], "warning")
        self.assertTrue(deferred_event["checkpoint_committed"])
        self.assertEqual(deferred_event["deferred_completions"], 1)
        self.assertEqual(self.snapshot().cursor, self.second)
        self.assertEqual(self.state()["completed_albums"]["Artist - Valid"]["listen_history"], [self.second])
        self.assertEqual(self.state()["completed_albums"]["Artist - Record"]["listen_history"], [self.old])
        self.assertEqual(set(self.snapshot().partials), {"partial"})

        self.metadata.reset_mock()
        self.assertEqual(self.run_sync()["deferred_completions"], 2)
        self.metadata.assert_called_once_with("Artist", "Record")
        self.assertEqual(self.snapshot().deferred_completions, (
            TrackingCompletion("record", "Artist", "Record", self.first),
            TrackingCompletion("record", "Artist", "Record", self.third),
        ))
        self.assertEqual(self.snapshot().cursor, self.third)

        self.metadata.return_value = {"release_group_mbid": "second-group"}
        with patch.object(preparation, "datetime") as clock:
            clock.now.return_value = isoparse(self.third) + timedelta(hours=49)
            self.assertEqual(self.run_sync(), {
                "tracks_fetched": 0, "completed_albums": 2,
                "deferred_completions": 0, "net_album_count_change": 1,
            })
        self.assertEqual(self.snapshot().cursor, self.third)
        self.assertEqual(self.snapshot().partials, {})
        self.assertEqual(self.snapshot().deferred_completions, ())
        self.assertEqual(self.state()["completed_albums"]["Artist - Record [second-g]"]["listen_history"], [
            self.first, self.third,
        ])
        self.metadata.reset_mock()
        self.assertEqual(self.run_sync()["completed_albums"], 0)
        self.metadata.assert_not_called()
        self.assertEqual(self.spotify.fetch_recent_tracks.call_args_list, [
            call(None), call(self.second), call(self.third), call(self.third),
        ])

    def test_weak_provider_identity_cannot_resolve_competing_releases(self):
        second_id = self.add_competing_catalog_albums()
        self.spotify.fetch_recent_tracks.side_effect = [[self.play(self.first)], []]
        self.metadata.return_value = {
            "release_group_mbid": "second-group", "artist": "Wrong artist", "name": "Wrong title",
            "_musicbrainz_match": {"confidence": 55},
        }

        self.assertEqual(self.run_sync()["deferred_completions"], 1)
        self.assertEqual(self.snapshot().deferred_completions, (
            TrackingCompletion("record", "Artist", "Record", self.first),
        ))
        self.assertEqual(self.state()["completed_albums"]["Artist - Record"]["listen_history"], [self.old])

        self.metadata.return_value = {
            "release_group_mbid": "second-group", "artist": "Artist", "name": "Record",
            "_musicbrainz_match": {"confidence": 95},
        }
        self.assertEqual(self.run_sync()["completed_albums"], 1)
        resolved = self.state()["completed_albums"]["Artist - Record [second-g]"]
        self.assertEqual((resolved["id"], resolved["listen_history"]), (second_id, [self.first]))
        self.assertEqual(self.snapshot().deferred_completions, ())

    def test_metadata_miss_or_weak_result_preserves_a_deferred_release_group(self):
        with self.sessions() as session:
            other = UserRepository(session).ensure_user(slug="other")
            session.commit()
            self.add_album(session, user_id=other.id, group="first-group")
            reserved_id = self.add_album(session, title="Record [second-g]", group="unrelated-group")

        self.spotify.fetch_recent_tracks.side_effect = [[self.play(self.first)], [], [], []]
        self.metadata.return_value = {
            "release_group_mbid": "second-group", "artist": "Artist", "name": "Record",
            "_musicbrainz_match": {"confidence": 95},
        }
        self.assertEqual(self.run_sync()["deferred_completions"], 1)
        pending = self.snapshot().deferred_completions
        self.assertEqual(pending[0].musicbrainz_identity["release_group_mbid"], "second-group")

        with self.sessions() as session:
            self.add_album(session, group="first-group")
        for result in ({}, {
            "release_group_mbid": "first-group", "artist": "Wrong artist", "name": "Wrong title",
            "_musicbrainz_match": {"confidence": 55},
        }):
            self.metadata.return_value = result
            self.assertEqual(self.run_sync()["deferred_completions"], 1)
            self.assertEqual(self.snapshot().deferred_completions, pending)
        self.assertEqual(self.state()["completed_albums"]["Artist - Record"]["listen_history"], [self.old])

        with self.sessions() as session:
            AlbumLibrary(session, session.get(User, self.user_id)).remove_album(reserved_id)
        self.assertEqual(self.run_sync()["completed_albums"], 1)
        second_group = self.state()["completed_albums"]["Artist - Record [second-g]"]
        self.assertEqual(second_group["release_group_mbid"], "second-group")
        self.assertEqual(second_group["listen_history"], [self.first])
        self.assertEqual(self.snapshot().deferred_completions, ())

    def test_competing_membership_removed_during_fetch_rejects_entire_checkpoint(self):
        removed_id = self.add_competing_catalog_albums()
        with self.sessions() as session:
            self.add_album(session, group="second-group")

        def remove_membership(_cursor):
            with self.sessions() as session:
                AlbumLibrary(session, session.get(User, self.user_id)).remove_album(removed_id)
            return [self.play(self.first, spotify_album_id="valid", title="Valid"), self.play(self.second)]

        self.spotify.fetch_recent_tracks.side_effect = remove_membership
        with self.assertRaises(TrackingConflict):
            self.run_sync()
        self.assertIsNone(self.snapshot().cursor)
        self.assertEqual(self.snapshot().deferred_completions, ())
        self.assertEqual(set(self.state()["completed_albums"]), {"Artist - Record"})

    def test_reconnect_retains_pending_only_with_proven_same_account(self):
        self.add_competing_catalog_albums()
        for replacement in ("provider-b", None):
            with self.subTest(replacement=replacement):
                with self.sessions() as session:
                    connect_spotify_fixture(
                        session, user_id=self.user_id, refresh_token="original", spotify_user_id="provider-a",
                    )
                self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
                self.assertEqual(self.run_sync()["deferred_completions"], 1)
                with self.sessions() as session:
                    begin_write(session)
                    SpotifyCredentialsRepository(session).delete_for_user(self.user_id)
                    connect_spotify_fixture(
                        session, user_id=self.user_id, refresh_token="reconnect", spotify_user_id="provider-a",
                    )
                self.assertEqual(self.snapshot().cursor, self.first)
                self.assertEqual(len(self.snapshot().deferred_completions), 1)

                with self.sessions() as session:
                    connect_spotify_fixture(
                        session, user_id=self.user_id, refresh_token="replacement", spotify_user_id=replacement,
                    )
                self.assertIsNone(self.snapshot().cursor)
                self.assertEqual(self.snapshot().deferred_completions, ())
                self.spotify.fetch_recent_tracks.return_value = []
                self.assertEqual(self.run_sync()["completed_albums"], 0)
