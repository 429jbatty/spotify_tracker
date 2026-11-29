from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Event
from unittest.mock import Mock, patch

from sqlalchemy import select, text
from structlog.testing import capture_logs

from backend.app.database.models import Album, AlbumListen, ImportedListeningEvent, ImportSession, User
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.spotify_tracking.models import TrackingConflict, TrackingFailed
from tests.spotify_tracking_fixture import SpotifyTrackingFixture


class SpotifyCheckpointTests(SpotifyTrackingFixture):
    def test_checkpoint_preserves_parallel_library_and_import_writes(self):
        with self.sessions() as session:
            album_id = self.add_album(session, group="group-a")

        def change_library(_cursor):
            with self.sessions() as session:
                library = AlbumLibrary(session, session.get(User, self.user_id))
                library.add_listen(album_id, self.first)
                library.set_feedback(album_id, rating=4, notes="Added during Spotify fetch")
                library.patch_metadata(album_id, {
                    "name": "Renamed", "label": "Updated label", "local_image_path": "cached.webp",
                })
                imported_id = self.add_album(session, title="Imported", source="lastfm")
                item = ImportSession(user_id=self.user_id, source="lastfm", started_at=self.first)
                session.add(item)
                session.flush()
                session.add(ImportedListeningEvent(
                    user_id=self.user_id, import_session_id=item.id, album_id=imported_id,
                    source="lastfm", event_fingerprint="scrobble", listened_at=self.old, artist="Artist",
                    album="Imported", match_status="matched",
                ))
                session.commit()
            return [self.play(self.second)]

        self.spotify.fetch_recent_tracks.side_effect = change_library
        self.assertEqual(self.run_sync()["net_album_count_change"], 0)
        self.metadata.assert_not_called()
        records = self.state()["completed_albums"]
        self.assertEqual(set(records), {"Artist - Imported", "Artist - Renamed"})
        renamed = records["Artist - Renamed"]
        self.assertEqual(renamed["listen_history"], [self.old, self.first, self.second])
        self.assertEqual((renamed["rating"], renamed["notes"]), (4, "Added during Spotify fetch"))
        self.assertEqual((renamed["label"], renamed["local_image_path"]), ("Updated label", "cached.webp"))
        with self.sessions() as session:
            event = session.scalar(select(ImportedListeningEvent))
            self.assertEqual(event.album_id, records["Artist - Imported"]["id"])

    def test_repeat_removal_or_merge_cannot_restore_membership(self):
        for operation in ("remove", "merge"):
            with self.subTest(operation=operation):
                title = f"Source {operation}"
                group = f"group-{operation}"
                with self.sessions() as session:
                    other = UserRepository(session).ensure_user(slug="other")
                    session.commit()
                    album_id = self.add_album(session, user_id=other.id, title=title, group=group)
                    self.add_album(session, title=title, group=group)
                    target_id = self.add_album(session, title="Target", group="target-group")

                def remove_or_merge(_cursor):
                    with self.sessions() as session:
                        library = AlbumLibrary(session, session.get(User, self.user_id))
                        if operation == "remove":
                            library.remove_album(album_id)
                        else:
                            library.merge(album_id, target_id)
                    return [self.play(self.second, title=title)]

                self.spotify.fetch_recent_tracks.side_effect = remove_or_merge
                with self.assertRaises(TrackingConflict):
                    self.run_sync()
                self.assertIsNone(self.state()["last_checked"])
                self.assertNotIn(f"Artist - {title}", self.state()["completed_albums"])
                self.metadata.assert_not_called()

    def test_new_same_name_group_conflicts_with_repeat_then_resolves_by_group(self):
        with self.sessions() as session:
            self.add_album(session, group="first-group")

        def add_competitor(_cursor):
            with self.sessions() as session:
                user = UserRepository(session).ensure_user(slug="other")
                session.commit()
                self.add_album(session, user_id=user.id, group="second-group")
            return [self.play(self.first)]

        self.spotify.fetch_recent_tracks.side_effect = add_competitor
        with self.assertRaises(TrackingConflict):
            self.run_sync()
        self.metadata.assert_not_called()
        self.assertIsNone(self.state()["last_checked"])

        self.spotify.fetch_recent_tracks.side_effect = None
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.assertEqual(self.run_sync()["deferred_completions"], 1)
        self.assertEqual(self.state()["last_checked"], self.first)
        self.spotify.fetch_recent_tracks.return_value = []
        self.metadata.return_value = {"artist": "Artist", "name": "Record", "release_group_mbid": "second-group"}
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)
        membership = self.state()["completed_albums"]["Artist - Record [second-g]"]
        self.assertEqual(membership["listen_history"], [self.first])

    def test_suffixed_legacy_group_blocks_repeat_until_resolved_by_release_group(self):
        with self.sessions() as session:
            self.add_album(session, group="first-group")

        def add_legacy_competitor(_cursor):
            with self.sessions() as session:
                other = UserRepository(session).ensure_user(slug="other")
                session.commit()
                album_id = self.add_album(session, user_id=other.id, group="second-group")
                session.get(Album, album_id).normalized_identity = None
                session.commit()
            return [self.play(self.first)]

        self.spotify.fetch_recent_tracks.side_effect = add_legacy_competitor
        with self.assertRaises(TrackingConflict):
            self.run_sync()
        self.metadata.assert_not_called()
        self.assertIsNone(self.state()["last_checked"])

        self.spotify.fetch_recent_tracks.side_effect = None
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.metadata.return_value = {"artist": "Artist", "name": "Record", "release_group_mbid": "second-group"}
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)
        self.metadata.assert_called_once_with("Artist", "Record")
        records = self.state()["completed_albums"]
        self.assertEqual(records["Artist - Record"]["listen_history"], [self.old])
        self.assertEqual(records["Artist - Record [second-g]"]["listen_history"], [self.first])

    def test_catalog_created_during_provider_work_is_reused_without_enrichment(self):
        def enrich_while_catalog_changes(_artist, _title):
            with self.sessions() as session:
                other = UserRepository(session).ensure_user(slug="other")
                session.commit()
                self.add_album(session, user_id=other.id, title="Canonical", group="same-group")
            return {
                "artist": "Different artist", "name": "Provider Title",
                "release_group_mbid": "same-group", "label": "Provider label",
            }

        self.metadata.side_effect = enrich_while_catalog_changes
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)
        record = self.state()["completed_albums"]["Artist - Canonical"]
        self.assertEqual(record["listen_history"], [self.first])
        self.assertIsNone(record["label"])
        with self.sessions() as session:
            listen = session.scalar(select(AlbumListen).where(AlbumListen.user_id == self.user_id))
            self.assertEqual(listen.source, "manual")

    def test_newer_sync_wins_even_with_empty_fetch_and_other_user_is_independent(self):
        with self.sessions() as session:
            other_id = self.create_connected_user(session, "other")
        first_fetch_started, release_first_fetch = Event(), Event()
        slow = Mock()
        slow.fetch_album_facts.return_value = {"album_type": "album", "total_tracks": 1}

        def wait_for_newer_sync(_cursor):
            first_fetch_started.set()
            self.assertTrue(release_first_fetch.wait(5))
            return [self.play(self.first)]

        slow.fetch_recent_tracks.side_effect = wait_for_newer_sync
        faster = Mock()
        faster.fetch_recent_tracks.return_value = []
        self.spotify_client.side_effect = [slow, faster, faster]
        old_generation = self.snapshot().guard.generation
        with ThreadPoolExecutor(max_workers=1) as executor:
            older = executor.submit(self.run_sync)
            try:
                self.assertTrue(first_fetch_started.wait(5))
                self.assertEqual(self.run_sync("other")["tracks_fetched"], 0)
                self.assertEqual(self.snapshot().guard.generation, old_generation)
                self.assertEqual(self.run_sync()["tracks_fetched"], 0)
            finally:
                release_first_fetch.set()
            with self.assertRaises(TrackingConflict):
                older.result(timeout=5)
        self.assertNotEqual(self.snapshot().guard.generation, old_generation)
        self.assertEqual(self.state()["completed_albums"], {})
        self.assertEqual(self.state(other_id)["completed_albums"], {})
        with self.sessions() as session:
            self.assertIsNone(SpotifyCredentialsRepository(session).get_for_user(self.user_id).last_sync_error)

    def test_checkpoint_locks_out_concurrent_writer_before_reading_guard(self):
        read_guard = SpotifyTrackingRepository.read_guard

        def try_invalidate_guard(repository, slug):
            if self.spotify.fetch_recent_tracks.called:
                with closing(sqlite3.connect(self.engine.url.database, timeout=0)) as competitor:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                        competitor.execute("UPDATE users SET spotify_sync_enabled = 0 WHERE id = ?", (self.user_id,))
                locked_guard_reads.append(slug)
            return read_guard(repository, slug)

        locked_guard_reads = []
        with patch.object(SpotifyTrackingRepository, "read_guard", autospec=True, side_effect=try_invalidate_guard):
            self.assertEqual(self.run_sync()["tracks_fetched"], 0)
        self.assertEqual(locked_guard_reads, ["listener"])
        self.assertTrue(self.snapshot().guard.spotify_sync_enabled)

    def test_read_snapshot_does_not_mix_credential_and_progress_versions(self):
        self.restore_progress({"partial": self.partial(self.first)}, cursor=self.first)
        read_guard, release_snapshot = Event(), Event()
        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(
            spotify_tracking_state, "read_partials",
            autospec=True, side_effect=self._pause_partials(read_guard, release_snapshot),
        ):
            future = executor.submit(self.snapshot)
            try:
                self.assertTrue(read_guard.wait(5))
                with self.sessions() as session:
                    SpotifyCredentialsRepository(session).upsert_credentials(
                        user_id=self.user_id, refresh_token="next-credential", spotify_user_id="provider-b",
                    )
            finally:
                release_snapshot.set()
            original = future.result(timeout=5)
        latest = self.snapshot()
        self.assertEqual((original.guard.spotify_user_id, original.account.spotify_user_id), ("provider-a", "provider-a"))
        self.assertEqual(original.cursor, self.first)
        self.assertEqual(original.partials, {"partial": self.partial(self.first)})
        self.assertEqual((latest.guard.spotify_user_id, latest.account.spotify_user_id), ("provider-b", "provider-b"))
        self.assertEqual((latest.cursor, latest.partials), (None, {}))
        self.assertNotIn("fixture-secret", repr(original))
        self.assertNotIn("next-credential", repr(latest))

    def _pause_partials(self, reached, release):
        read_partials = spotify_tracking_state.read_partials

        def pause(session, user_id):
            if not reached.is_set():
                reached.set()
                self.assertTrue(release.wait(5))
            return read_partials(session, user_id)

        return pause

    def test_restore_while_fetching_fences_checkpoint(self):
        def restore(_cursor):
            self.restore_progress({"partial": self.partial(self.second)}, cursor=self.second)
            return [self.play(self.third)]

        self.spotify.fetch_recent_tracks.side_effect = restore
        with self.assertRaises(TrackingConflict):
            self.run_sync()
        state = self.state()
        self.assertEqual((state["last_checked"], state["albums_in_progress"]), (
            self.second, {"partial": self.partial(self.second)},
        ))
        self.assertEqual(state["completed_albums"], {})

    def test_later_writes_survive_a_stale_error(self):
        def fetch(_cursor):
            self.spotify.fetch_recent_tracks.side_effect = None
            self.run_sync()
            raise RuntimeError("raw-provider-secret")

        stale_token = self.snapshot().guard.generation
        with capture_logs() as events:
            self.spotify.fetch_recent_tracks.side_effect = fetch
            with self.assertRaises(TrackingFailed) as failed:
                self.run_sync()
        self.assertNotIn("raw-provider-secret", str(failed.exception))
        self.assertNotIn("raw-provider-secret", repr(events))
        self.assertNotEqual(stale_token, self.snapshot().guard.generation)
        with self.sessions() as session:
            credentials = SpotifyCredentialsRepository(session).get_for_user(self.user_id)
            self.assertIsNotNone(credentials.last_successful_sync_at)
            self.assertIsNone(credentials.last_sync_error)

    def test_album_fact_failure_does_not_commit_progress_or_completions(self):
        self.restore_progress({"partial": self.partial(self.first)}, cursor=self.first)
        before = self.snapshot()
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.second)]
        self.spotify.fetch_album_facts.side_effect = RuntimeError("provider unavailable")

        with self.assertRaises(TrackingFailed):
            self.run_sync()

        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.state()["completed_albums"], {})
        self.metadata.assert_not_called()
        with self.sessions() as session:
            credentials = SpotifyCredentialsRepository(session).get_for_user(self.user_id)
            self.assertIsNone(credentials.last_successful_sync_at)
            self.assertEqual(credentials.last_sync_error, str(TrackingFailed()))

    def test_duplicate_timestamps_preserve_distinct_listens_and_candidate_count(self):
        plays = [
            self.play(self.first, spotify_album_id="edition-one"),
            self.play(self.first, spotify_album_id="edition-two"),
            self.play(self.second, spotify_album_id="edition-three"),
        ]
        self.spotify.fetch_recent_tracks.return_value = plays
        self.assertEqual(self.run_sync(), {
            "tracks_fetched": 3, "completed_albums": 3, "net_album_count_change": 1, "deferred_completions": 0,
        })
        record = self.state()["completed_albums"]["Artist - Record"]
        self.assertEqual(record["listen_history"], [self.first, self.second])
        self.assertEqual((record["source"], record["entry_source"]), ("unknown", "spotify_sync"))
        self.metadata.reset_mock()
        self.assertEqual(self.run_sync(), {
            "tracks_fetched": 3, "completed_albums": 3, "net_album_count_change": 0, "deferred_completions": 0,
        })
        self.metadata.assert_not_called()
        self.assertEqual(self.state()["completed_albums"]["Artist - Record"]["listen_history"], [
            self.first, self.second,
        ])

    def test_empty_fetch_completes_eligible_partials_and_removes_stale_ones(self):
        self.restore_progress({
            "stale": self.partial(self.old, title="Stale"),
            "just-under": self.partial(self.first, title="Below Threshold", total_tracks=2),
            "complete": {
                **self.partial(self.second, title="Threshold", total_tracks=10),
                "played_tracks": [f"track-{i}" for i in range(9)],
            },
            "already-logged": {
                **self.partial(self.first, title="Already Logged"),
                "completion_logged": True,
            },
        }, cursor=self.first)
        self.assertEqual(self.run_sync(), {
            "tracks_fetched": 0, "completed_albums": 1, "net_album_count_change": 1, "deferred_completions": 0,
        })
        state = self.state()
        self.assertEqual(state["last_checked"], self.first)
        self.assertEqual(set(state["albums_in_progress"]), {"just-under"})
        self.assertEqual(set(state["completed_albums"]), {"Artist - Threshold"})
        self.assertEqual(state["completed_albums"]["Artist - Threshold"]["listen_history"], [self.second])
        self.spotify.fetch_album_facts.assert_not_called()

    def test_single_is_excluded_and_a_duplicate_track_does_not_complete_an_album(self):
        self.spotify.fetch_album_facts.side_effect = lambda album_id: {
            "album_type": "single" if album_id == "single" else "album",
            "total_tracks": 2,
        }
        self.spotify.fetch_recent_tracks.return_value = [
            self.play(self.third, spotify_album_id="single"),
            self.play(self.second),
            self.play(self.first),
        ]
        self.assertEqual(self.run_sync()["completed_albums"], 0)
        state = self.state()
        self.assertEqual(state["last_checked"], self.third)
        self.assertEqual(state["albums_in_progress"], {
            "record": {**self.partial(self.first, total_tracks=2), "last_played": self.second},
        })
        self.metadata.assert_not_called()

    def test_reuses_legacy_album_with_missing_normalized_identity_and_different_spelling(self):
        with self.sessions() as session:
            other = UserRepository(session).ensure_user(slug="other")
            session.commit()
            album_id = self.add_album(session, title="Record!", user_id=other.id)
            session.get(Album, album_id).normalized_identity = None
            session.commit()
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)
        self.assertEqual(self.state()["completed_albums"]["Artist - Record!"]["id"], album_id)

    def test_enriched_edition_cannot_recreate_removed_membership(self):
        with self.sessions() as session:
            album_id = self.add_album(session, group="canonical-group")

        def remove_album(_cursor):
            with self.sessions() as session:
                AlbumLibrary(session, session.get(User, self.user_id)).remove_album(album_id)
            return [self.play(self.first, title="Record (Deluxe Edition)")]

        self.spotify.fetch_recent_tracks.side_effect = remove_album
        self.metadata.return_value = {
            "artist": "Artist", "name": "Record", "release_group_mbid": "canonical-group",
        }
        with self.assertRaises(TrackingConflict):
            self.run_sync()
        self.assertEqual(self.state()["completed_albums"], {})
        self.assertIsNone(self.state()["last_checked"])

    def test_snapshot_round_trip_keeps_same_name_release_groups_and_histories(self):
        with self.sessions() as session:
            self.add_album(session, group="first-group")
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first, title="Record (Second Edition)")]
        self.metadata.return_value = {
            "artist": "Artist", "name": "Record", "release_group_mbid": "second-group",
        }
        self.run_sync()
        before = self.state()
        self.assertEqual({
            record["release_group_mbid"]: record["listen_history"]
            for record in before["completed_albums"].values()
        }, {"first-group": [self.old], "second-group": [self.first]})

        with self.sessions() as session:
            AlbumStateRepository(session, session.get(User, self.user_id)).replace(before)
        self.assertEqual(self.state()["completed_albums"], before["completed_albums"])

    def test_exact_group_wins_over_an_unchanged_ungrouped_membership(self):
        with self.sessions() as session:
            other = UserRepository(session).ensure_user(slug="other")
            session.commit()
            group_id = self.add_album(session, title="Alternative Key", group="identified-group", user_id=other.id)
            self.add_album(session)
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first, title="Record (Edition)")]
        self.metadata.return_value = {
            "artist": "Artist", "name": "Record", "release_group_mbid": "identified-group",
        }
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)
        records = self.state()["completed_albums"]
        self.assertEqual(records["Artist - Record"]["listen_history"], [self.old])
        self.assertEqual(records["Artist - Alternative Key"]["id"], group_id)
        self.assertEqual(records["Artist - Alternative Key"]["listen_history"], [self.first])

    def test_identity_lookup_handles_padded_group_and_corrupt_metadata(self):
        with self.sessions() as session:
            album_id = self.add_album(session, title="Renamed Record", group=" \tCANONICAL-GROUP\r\n")
            session.execute(text("UPDATE albums SET metadata_json = 'broken' WHERE id = :id"), {"id": album_id})
            session.commit()

        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.metadata.return_value = {
            "artist": "Artist", "name": "Record", "release_group_mbid": "canonical-group",
        }
        self.assertEqual(self.run_sync()["net_album_count_change"], 0)
        self.metadata.reset_mock()
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.second, title="Renamed Record")]
        self.assertEqual(self.run_sync()["net_album_count_change"], 0)
        self.metadata.assert_not_called()
        self.assertEqual(self.state()["completed_albums"]["Artist - Renamed Record"]["listen_history"], [
            self.old, self.first, self.second,
        ])
