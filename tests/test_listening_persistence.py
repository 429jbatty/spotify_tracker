import hashlib
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError

from backend.app.database.models.listening import (
    AlbumAttempt, AttemptEvent, IngestionSource, ListeningAlbumListen, ListeningUserAlbum, SongEvent, SubmittedMetadata,
)
from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.listening_rules import WINDOW_US
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceConflict
from backend.app.database.repositories.listening.legacy_guard import LegacyOverlap
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository, CacheCandidate, CacheResult
from backend.app.database.repositories.listening.acquisition_batch import StagedReport
from backend.app.database.listening_validation import submission_key
from backend.app.services.listening.adapters.spotify import prepare_zip_play
from backend.app.services.listening.ingestion import _stage_report
from backend.app.services.listening.plays import validate_play
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.recording_mapping_repository import RecordingMappingRepository
from backend.app.database.repositories.song_event_repository import SongEventRepository
from tests.listening_persistence_fixture import GROUP, NOW, OTHER_RELEASE, RELEASE, ListeningPersistenceFixture, reference


class ListeningPersistenceTests(ListeningPersistenceFixture):
    def ready_attempt(self, *, count=9, start=NOW):
        with self.sessions() as s, listening_write(s):
            ids = self.plays(s, count, start=start)
            repo = AlbumAttemptRepository(s, 1)
            row = repo.create(self.album_id, start_us=start, now_us=NOW, rule_version="v1")
            repo.replace_matches(row.id, self.matches(ids))
            return row.id, ids

    def test_identity_is_shared_but_every_distinct_play_is_kept(self):
        with self.sessions() as s, listening_write(s):
            repo = SongEventRepository(s)
            one = repo.submitted(title="Song", artist="ARTIST", release_name="Album", now_us=NOW)
            two = repo.submitted(title="song", artist="artist", release_name="album", now_us=NOW)
            self.assertEqual(one.id, two.id)
            self.assertNotEqual(one.id, repo.submitted(title="Song", artist="Artist", release_name=None, now_us=NOW).id)
            self.assertNotEqual(one.id, repo.submitted(title="Song", artist="Artist", release_name="", now_us=NOW).id)
            ids = self.plays(s, 1)
            later = self.plays(s, 1, start=NOW + 1_000_000)
            other = self.plays(s, 1, source_id=self.other_source_id, user_id=2)
            self.assertEqual(len(set(ids + later + other)), 3)

    def test_duplicate_keeps_first_report_origin_and_exclusion(self):
        with self.sessions() as s, listening_write(s):
            ids = self.plays(s, 1)
            original = s.get(SongEvent, ids[0]); original.excluded_from_completion = 1
            source = IngestionSourceRepository(s).create(1, provider="lastfm", kind="import", transport="poll", account_key="account", now_us=NOW)
            identity = dict(title="Song 1", artist="Artist", release_name="Album", track_number=None,
                            duration_ms=None, identity_key=submission_key("Song 1", "Artist", "Album"))
            report = StagedReport(event=dict(listened_at_us=NOW, item_key="different", replay_key=b"z" * 32,
                source_time="different report", time_semantics="unspecified", precision="second",
                original_report_json={"source_payload": {"other": "claim"}}), identity=identity)
            outcomes, retained = SongEventRepository(s).stage_batch(source, [report], now_us=NOW + 1)
            self.assertEqual(outcomes, ["duplicate"])
            self.assertEqual(retained, set())
            self.assertEqual(original.ingestion_source_id, self.source_id)
            self.assertEqual(original.original_report_json["source_payload"]["song"], "Song 1")
            self.assertEqual(original.excluded_from_completion, 1)

    def test_source_key_conflict_and_stale_checkpoint_roll_back_the_entire_unit(self):
        with self.sessions() as s, listening_write(s):
            source = IngestionSourceRepository(s).require(1, self.source_id)
            incarnation = source.incarnation
            IngestionSourceRepository(s).checkpoint(1, source.id, incarnation=incarnation, generation=0,
                expected_checkpoint=None, checkpoint={"page": 1}, now_us=NOW)
        with self.assertRaises(SourceConflict), self.sessions() as s, listening_write(s):
            self.plays(s, 1)
            IngestionSourceRepository(s).checkpoint(1, self.source_id, incarnation=incarnation, generation=0,
                expected_checkpoint=None, checkpoint={"page": 2}, now_us=NOW)
        with self.sessions() as s:
            self.assertEqual(s.scalar(select(func.count()).select_from(SongEvent)), 0)
        with self.sessions() as s, listening_write(s):
            ids = self.plays(s, 1)
        with self.sessions() as s, listening_write(s):
            source = IngestionSourceRepository(s).require(1, self.source_id)
            report = StagedReport(event=dict(listened_at_us=NOW, item_key=f"{NOW}:1", replay_key=b"n" * 32,
                source_time="x", time_semantics="end", precision="second",
                original_report_json={"source_payload": {"changed": True}}), identity=None)
            outcomes, _ = SongEventRepository(s).stage_batch(source, [report], now_us=NOW)
            self.assertEqual(outcomes, ["conflicting_key"])

    def test_same_receipt_replay_and_local_key_conflicts_are_strict(self):
        raw = {"ts": "2026-01-02T12:00:00Z", "ms_played": 50000,
               "spotify_track_uri": "spotify:track:abc", "master_metadata_track_name": "Song",
               "master_metadata_album_artist_name": "Artist", "offline": False}

        def report(payload, member="a.json", index=1):
            parsed = prepare_zip_play(payload, member=member, index=index, now_us=NOW)
            return _stage_report(validate_play(parsed.candidate(), NOW))

        with self.sessions() as s, listening_write(s):
            source = IngestionSourceRepository(s).require(1, self.source_id)
            repo = SongEventRepository(s)
            outcomes, _ = repo.stage_batch(source, [report(raw)], now_us=NOW)
            self.assertEqual(outcomes, ["accepted"])
            # The exact item is strict, including normally incidental fields.
            changed = report(dict(raw, offline=True))
            self.assertEqual(repo.stage_batch(source, [changed], now_us=NOW)[0], ["conflicting_key"])
            # Reusing the local key with a changed native digest is a conflict.
            changed_key = report(dict(raw, master_metadata_track_name="Another"))
            self.assertEqual(repo.stage_batch(source, [changed_key], now_us=NOW)[0], ["conflicting_key"])
            for item in (changed, changed_key):
                event = item.event
                with self.assertRaises(SourceConflict):
                    repo.replayed(1, source.id, event["item_key"], event["replay_key"],
                                  event["listened_at_us"], event["original_report_json"]["source_payload"],
                                  native_replay_ignored_fields=item.native_replay_ignored_fields)

    def test_staging_requires_an_owned_active_acquisition(self):
        with self.sessions() as s, listening_write(s):
            sources = IngestionSourceRepository(s)
            queued = sources.create(1, provider="lastfm", kind="import", transport="upload", now_us=NOW)
            running = sources.create(1, provider="lastfm", kind="import", transport="upload", now_us=NOW)
            completed = sources.create(1, provider="lastfm", kind="import", transport="upload", now_us=NOW)
            failed = sources.create(1, provider="lastfm", kind="import", transport="upload", now_us=NOW)
            connected = sources.create(1, provider="spotify", kind="connection", transport="poll", account_key="active", now_us=NOW)
            disconnected = sources.create(1, provider="lastfm", kind="connection", transport="poll", account_key="inactive", now_us=NOW)
            for source, state in ((running, "running"), (completed, "completed"), (failed, "failed")):
                sources.checkpoint(1, source.id, incarnation=source.incarnation, generation=0,
                    expected_checkpoint=None, checkpoint=None, now_us=NOW, import_status=state)
            sources.checkpoint(1, disconnected.id, incarnation=disconnected.incarnation, generation=0,
                expected_checkpoint=None, checkpoint=None, now_us=NOW, connection_state="disconnected")
            for index, source in enumerate((queued, running, connected)):
                self.assertEqual(len(self.plays(s, 1, source_id=source.id, start=NOW + index * 1000000)), 1)
            for source in (completed, failed, disconnected):
                with self.assertRaises(SourceConflict):
                    self.plays(s, 1, source_id=source.id, start=NOW + 5000000)
            with self.assertRaises(KeyError):
                self.plays(s, 1, user_id=2, source_id=queued.id, start=NOW + 6000000)
            # Admission checks must not prevent a disconnected source from reconnecting.
            sources.checkpoint(1, disconnected.id, incarnation=disconnected.incarnation, generation=disconnected.generation,
                expected_checkpoint=None, checkpoint=None, now_us=NOW, connection_state="connected")
            self.assertEqual(len(self.plays(s, 1, source_id=disconnected.id, start=NOW + 7000000)), 1)

    def test_completed_import_without_spotify_still_has_due_work(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, 1, source_id=self.other_source_id, user_id=2)
            row = s.scalar(select(SongEvent).where(SongEvent.user_id == 2))
            SongEventRepository(s).resolve(2, row.id, album_id=None, status="no_match", next_check_us=NOW + 100)
            source = IngestionSourceRepository(s).require(2, self.other_source_id)
            IngestionSourceRepository(s).checkpoint(2, source.id, incarnation=source.incarnation, generation=0,
                expected_checkpoint=None, checkpoint=None, now_us=NOW, import_status="completed", progress={"phase": "acquired"})
        with self.sessions() as s:
            repo = SongEventRepository(s)
            self.assertEqual(repo.due(now_us=NOW, user_id=2), [])
            self.assertEqual(len(repo.due(now_us=NOW + 100, user_id=2)), 1)
            self.assertEqual(repo.due(now_us=NOW + 100, user_id=1), [])

    def test_owner_isolation_private_visibility_and_shared_cache(self):
        with self.sessions() as s, listening_write(s):
            private = ListeningCatalogRepository(s).create(artist="Private", name="Album", album_key="same", user_id=1)
            private_id = private.id
        with self.assertRaises(KeyError), self.sessions() as s:
            ListeningCatalogRepository(s).get(private_id, user_id=2)
        with self.assertRaises(IntegrityError), self.engine.begin() as c:
            c.exec_driver_sql("UPDATE albums SET owner_user_id=2 WHERE id=?", (private_id,))
        with self.assertRaises(KeyError), self.sessions() as s, listening_write(s):
            self.plays(s, 1, user_id=2, source_id=self.source_id)
        with self.assertRaises(IntegrityError), self.sessions() as s, listening_write(s):
            ListeningCatalogRepository(s).cache(kind="provider_album", query_key=b"key", status="verified", result=CacheResult(),
                                                now_us=NOW, album_id=private_id)

    def test_progress_is_derived_and_inclusive_and_removed_history_is_explainable(self):
        attempt_id, ids = self.ready_attempt(count=8)
        with self.sessions() as s:
            repo = AlbumAttemptRepository(s, 1)
            self.assertEqual(repo.progress(attempt_id, as_of_us=NOW).matched_tracks, 8)
            self.assertEqual(repo.progress(attempt_id, as_of_us=NOW + WINDOW_US).status, "open")
            self.assertEqual(repo.progress(attempt_id, as_of_us=NOW + WINDOW_US + 1).status, "expired")
        with self.sessions() as s, listening_write(s):
            ninth = self.plays(s, 9)[8]
            ids.append(ninth)
            repo = AlbumAttemptRepository(s, 1); repo.replace_matches(attempt_id, self.matches(ids))
            listen_id = ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000).id
        with self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).remove_listen(listen_id, now_us=NOW + 30_000_000)
            row = AlbumAttemptRepository(s, 1).progress(attempt_id, as_of_us=NOW + 40_000_000)
            self.assertEqual((row.status, row.matched_tracks, row.eligible_tracks), ("removed", 9, 10))
            self.assertEqual(s.scalar(select(func.sum(SongEvent.excluded_from_completion))), 9)
        with self.assertRaises(ValueError), self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 50_000_000)

    def test_attempts_pin_current_standard_and_same_name_album_ids_are_independent(self):
        attempt_id, ids = self.ready_attempt()
        with self.sessions() as s, listening_write(s):
            catalog = ListeningCatalogRepository(s)
            catalog.set_reference(self.album_id, user_id=1, release_mbid=OTHER_RELEASE, tracklist=reference(11), now_us=NOW)
            old = AlbumAttemptRepository(s, 1).require(attempt_id)
            self.assertEqual(old.release_mbid, RELEASE)
            self.assertEqual(len(old.tracklist_json["media"][0]["tracks"]), 10)
            current = AlbumAttemptRepository(s, 1).create(
                self.album_id, start_us=NOW + WINDOW_US + 1, now_us=NOW, rule_version="v1",
            )
            self.assertEqual(current.release_mbid, OTHER_RELEASE)
            self.assertEqual(len(current.tracklist_json["media"][0]["tracks"]), 11)
            other = catalog.create(artist="Artist", name="Album", album_key="Artist - Album", release_group_mbid=str(UUID(int=200)))
            library = ListeningLibraryRepository(s, 1)
            library.manual_listen(self.album_id, listened_at_us=NOW, now_us=NOW)
            library.manual_listen(other.id, listened_at_us=NOW, now_us=NOW)
            library.manual_listen(other.id, listened_at_us=NOW, now_us=NOW)
            self.assertEqual(set(library.records()), {self.album_id, other.id})

    def test_failed_publication_is_atomic_and_concurrent_retry_creates_one_listen(self):
        attempt_id, _ = self.ready_attempt()
        def fail(*args):
            raise RuntimeError("injected publication failure")
        event.listen(ListeningAlbumListen, "after_insert", fail)
        try:
            with self.assertRaises(RuntimeError), self.sessions() as s, listening_write(s):
                ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000)
        finally:
            event.remove(ListeningAlbumListen, "after_insert", fail)
        with self.sessions() as s:
            self.assertIsNone(s.get(AlbumAttempt, attempt_id).published_at_us)
            self.assertEqual(s.scalar(select(func.count()).select_from(ListeningUserAlbum)), 0)
        def publish():
            with self.sessions() as s, listening_write(s):
                return ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000).id
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(len(set(pool.map(lambda _: publish(), range(2)))), 1)
        with self.sessions() as s:
            self.assertEqual(s.scalar(select(func.count()).select_from(ListeningAlbumListen)), 1)

    def test_same_start_disjoint_automatic_attempts_cannot_both_publish(self):
        first, _ = self.ready_attempt()
        with self.sessions() as s, listening_write(s):
            source = IngestionSourceRepository(s).create(1, provider="lastfm", kind="import", transport="poll",
                                                        account_key="second-feed", now_us=NOW)
            ids = self.plays(s, source_id=source.id, prefix="Alternate")
            repo = AlbumAttemptRepository(s, 1)
            second = repo.create(self.album_id, start_us=NOW, now_us=NOW, rule_version="v1").id
            repo.replace_matches(second, self.matches(ids))
            self.assertTrue(repo.progress(first, as_of_us=NOW).qualifies)
            self.assertTrue(repo.progress(second, as_of_us=NOW).qualifies)
            published = ListeningLibraryRepository(s, 1).publish_automatic(first, now_us=NOW + 20_000_000)
            crossing = published.listened_at_us
        with self.assertRaisesRegex(ValueError, "sealed"), self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).publish_automatic(second, now_us=NOW + 20_000_000)
        with self.sessions() as s, listening_write(s):
            self.assertIsNone(s.get(AlbumAttempt, second).published_at_us)
            self.assertEqual(s.scalar(select(func.count()).select_from(ListeningAlbumListen)), 1)
            # The automatic guard does not prohibit an intentional manual entry.
            ListeningLibraryRepository(s, 1).manual_listen(self.album_id, listened_at_us=crossing, now_us=NOW)
            self.assertEqual(s.scalar(select(func.count()).select_from(ListeningAlbumListen)), 2)

    def test_frozen_legacy_guard_blocks_ambiguous_new_history(self):
        attempt_id, _ = self.ready_attempt()
        with self.sessions() as s, listening_write(s):
            IngestionSourceRepository(s).create(1, provider="albumary_legacy", kind="import", transport="upload", now_us=NOW,
                receipt={"legacy_guard": {"anchors": [{"album_id": self.album_id, "lower_us": NOW - WINDOW_US, "upper_us": NOW + WINDOW_US}]}})
        with self.assertRaises(LegacyOverlap), self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000)

    def test_original_reports_and_published_references_reject_updates(self):
        attempt_id, ids = self.ready_attempt()
        with self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000)
        for sql in (f"UPDATE song_events SET original_report_json='{{\"source_payload\":{{}}}}' WHERE id={ids[0]}",
                    f"UPDATE album_attempts SET tracklist_json='{{\"media\":[]}}' WHERE id={attempt_id}",
                    f"UPDATE attempt_events SET track_position=10 WHERE attempt_id={attempt_id} AND track_position=1"):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError), self.engine.begin() as c:
                c.exec_driver_sql(sql)
        with self.assertRaises(ValueError), self.sessions() as s, listening_write(s):
            AlbumAttemptRepository(s, 1).replace_matches(attempt_id, [])

    def test_recording_precedence_votes_and_bounded_backoff(self):
        rec_a, rec_b = str(UUID(int=300)), str(UUID(int=301))
        with self.sessions() as s, listening_write(s):
            sub = SongEventRepository(s).submitted(title="Song", artist="Artist", now_us=NOW)
            repo = RecordingMappingRepository(s)
            for voter in (2, 3):
                repo.record_manual(voter, sub.id, recording_mbid=rec_a, now_us=NOW)
            self.assertIsNone(repo.recording_for(1, sub.id))
            repo.record_manual(4, sub.id, recording_mbid=rec_a, now_us=NOW)
            self.assertEqual(repo.recording_for(1, sub.id), rec_a)
            repo.record_auto(sub.id, recording_mbid=rec_b, match_type="high_quality", now_us=NOW)
            self.assertEqual(repo.recording_for(1, sub.id), rec_b)
            repo.record_manual(1, sub.id, recording_mbid=rec_a, now_us=NOW)
            self.assertEqual(repo.recording_for(1, sub.id), rec_a)
            self.assertEqual(repo.recording_for(1, sub.id, supplied_mbid=rec_b), rec_b)
            for _ in range(8):
                repo.record_auto(sub.id, recording_mbid=None, match_type="no_match", now_us=NOW)
            from backend.app.database.models.listening import RecordingAutoMapping
            mapping = s.get(RecordingAutoMapping, sub.id)
            self.assertEqual(mapping.next_check_us - NOW, 32 * 86_400_000_000)
            repo.record_manual(1, sub.id, recording_mbid=rec_b, now_us=NOW + 1)
            self.assertEqual(repo.recording_for(1, sub.id), rec_b)

    def test_expired_working_window_can_publish_late_evidence_at_inclusive_end(self):
        times = [NOW + i * 1_000_000 for i in range(8)] + [NOW + WINDOW_US]
        with self.sessions() as s, listening_write(s):
            ids = self.plays(s, 9, times=times)
            repo = AlbumAttemptRepository(s, 1)
            attempt = repo.create(self.album_id, start_us=NOW, now_us=NOW, rule_version="v1")
            repo.replace_matches(attempt.id, self.matches(ids))
            progress = repo.progress(attempt.id, as_of_us=NOW + WINDOW_US + 1)
            self.assertEqual((progress.status, progress.crossing_us), ("expired", NOW + WINDOW_US))
            self.assertEqual(ListeningLibraryRepository(s, 1).publish_automatic(attempt.id, now_us=NOW + WINDOW_US + 2).listened_at_us, NOW + WINDOW_US)

    def test_reanchoring_keeps_snapshot_and_rejects_cross_profile_credits(self):
        with self.sessions() as s, listening_write(s):
            late = self.plays(s, 2, start=NOW + 47 * 3_600_000_000)
            repo = AlbumAttemptRepository(s, 1)
            row = repo.create(self.album_id, start_us=NOW + 47 * 3_600_000_000, now_us=NOW, rule_version="v1")
            repo.replace_matches(row.id, self.matches(late))
            first = self.plays(s, 1)[0]
            repo.replace_matches(row.id, self.matches([first, late[0]]), start_us=NOW)
            self.assertEqual((row.window_start_us, row.release_mbid), (NOW, RELEASE))
            attempt_id = row.id
        with self.assertRaises(KeyError), self.sessions() as s:
            AlbumAttemptRepository(s, 2).require(attempt_id)
        with self.assertRaises(IntegrityError), self.sessions() as s, listening_write(s):
            other = self.plays(s, 1, user_id=2, source_id=self.other_source_id)[0]
            AlbumAttemptRepository(s, 1).replace_matches(attempt_id, self.matches([other]))

    def test_invalid_source_branch_and_non_album_completion_are_rejected(self):
        with self.assertRaises(IntegrityError), self.sessions() as s, listening_write(s):
            IngestionSourceRepository(s).create(1, provider="spotify", kind="connection", transport="upload", now_us=NOW)
        with self.assertRaises(ValueError), self.sessions() as s, listening_write(s):
            catalog = ListeningCatalogRepository(s)
            other = catalog.create(artist="Artist", name="EP", album_key="EP", release_group_mbid=str(UUID(int=600)),
                                   metadata={"primary_type": "EP"})
            catalog.set_reference(other.id, user_id=1, release_mbid=RELEASE, tracklist=reference(), now_us=NOW)
            AlbumAttemptRepository(s, 1).create(other.id, start_us=NOW, now_us=NOW, rule_version="v1")
        with self.assertRaises(ValueError), self.sessions() as s, listening_write(s):
            SongEventRepository(s).submitted(title=" ", artist="Artist", now_us=NOW)

    def test_shared_cache_refresh_is_visible_in_the_same_unit(self):
        with self.sessions() as s, listening_write(s):
            repo = ListeningCatalogRepository(s)
            repo.cache(kind="text_search", query_key=b"versioned-key", status="candidates", result=CacheResult((CacheCandidate(GROUP),)), now_us=NOW)
            cached = repo.cached("text_search", b"versioned-key")
            self.assertEqual(cached.status, "candidates")
            repo.cache(kind="text_search", query_key=b"versioned-key", status="no_match", result=CacheResult(), now_us=NOW + 1)
            self.assertEqual(repo.cached("text_search", b"versioned-key").status, "no_match")

    def test_shared_cache_accepts_only_typed_public_results(self):
        with self.sessions() as s, listening_write(s):
            repo = ListeningCatalogRepository(s)
            repo.cache(kind="provider_album", query_key=b"provider", status="verified", result=CacheResult(),
                       album_id=self.album_id, release_mbid=RELEASE, now_us=NOW)
            repo.cache(kind="provider_album", query_key=b"miss", status="no_match", result=CacheResult(), now_us=NOW)
            repo.cache(kind="text_search", query_key=b"candidates", status="candidates",
                       result=CacheResult((CacheCandidate(GROUP, RELEASE),)), now_us=NOW)
            self.assertEqual(repo.cached("text_search", b"candidates").result_json,
                             {"candidates": [{"group_mbid": GROUP, "release_mbid": RELEASE}]})
            for invalid in ({"candidates": [{"group_mbid": GROUP, "source_payload": {"user_id": 1}}]},
                            CacheResult(({"group_mbid": GROUP, "private_override": True},)),
                            CacheResult((CacheCandidate("bad"),))):
                with self.assertRaises((ValueError, TypeError)):
                    repo.cache(kind="text_search", query_key=b"bad", status="candidates", result=invalid, now_us=NOW)
            with self.assertRaises(TypeError):
                CacheCandidate(GROUP, source_payload={"access_token": "secret"})
            with self.assertRaises(ValueError):
                repo.cache(kind="provider_album", query_key=b"bad", status="candidates",
                           result=CacheResult((CacheCandidate(GROUP),)), now_us=NOW)

    def test_reported_names_hold_unknown_legacy_overlap_without_changing_canonical_metadata(self):
        attempt_id, ids = self.ready_attempt()
        with self.sessions() as s, listening_write(s):
            album = ListeningCatalogRepository(s).get(self.album_id, user_id=1)
            album.name = "Canonical Album Name"
            IngestionSourceRepository(s).create(1, provider="albumary_legacy", kind="import", transport="upload", now_us=NOW,
                receipt={"legacy_guard": {"anchors": [{"reported_artist": " ARTIST ", "reported_album": " album ",
                           "lower_us": NOW - WINDOW_US, "upper_us": NOW + WINDOW_US}]}})
        with self.assertRaises(LegacyOverlap), self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000)
        with self.sessions() as s:
            self.assertEqual(ListeningCatalogRepository(s).get(self.album_id, user_id=1).name, "Canonical Album Name")
            self.assertIsNone(s.get(AlbumAttempt, attempt_id).published_at_us)
            self.assertEqual(s.scalar(select(func.count()).select_from(ListeningAlbumListen)), 0)
            self.assertEqual(s.get(SubmittedMetadata, s.get(SongEvent, ids[0]).submitted_id).release_name, "Album")

    def test_reported_name_fallback_respects_profile_and_time_bounds(self):
        attempt_id, _ = self.ready_attempt()
        with self.sessions() as s, listening_write(s):
            ListeningCatalogRepository(s).get(self.album_id, user_id=1).name = "Canonical Album Name"
            for user, lower, upper in ((1, NOW - 2 * WINDOW_US, NOW - 1), (2, NOW - WINDOW_US, NOW + WINDOW_US)):
                IngestionSourceRepository(s).create(user, provider="albumary_legacy", kind="import", transport="upload", now_us=NOW,
                    receipt={"legacy_guard": {"anchors": [{"reported_artist": "Artist", "reported_album": "Album",
                               "lower_us": lower, "upper_us": upper}]}})
            self.assertIsNotNone(ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000).id)

    def test_same_name_different_verified_album_is_not_a_legacy_overlap(self):
        attempt_id, _ = self.ready_attempt()
        with self.sessions() as s, listening_write(s):
            other = ListeningCatalogRepository(s).create(artist="Artist", name="Album", album_key="Artist - Album",
                release_group_mbid=str(UUID(int=999)), metadata={"primary_type": "Album"})
            IngestionSourceRepository(s).create(1, provider="albumary_legacy", kind="import", transport="upload", now_us=NOW,
                receipt={"legacy_guard": {"anchors": [{"album_id": other.id, "reported_artist": "Artist",
                           "reported_album": "Album", "lower_us": NOW - WINDOW_US, "upper_us": NOW + WINDOW_US}]}})
            self.assertIsNotNone(ListeningLibraryRepository(s, 1).publish_automatic(attempt_id, now_us=NOW + 20_000_000).id)
