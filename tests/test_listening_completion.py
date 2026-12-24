"""Behavioral coverage for the shared listening completion writer."""

from sqlalchemy import select

from backend.app.database.models.listening import AlbumAttempt, AttemptEvent, ListeningAlbumListen, SongEvent
from backend.app.listening_rules import WINDOW_US
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.listening.completion import rebuild_affected
from tests.listening_persistence_fixture import ListeningPersistenceFixture, NOW


class CompletionTests(ListeningPersistenceFixture):
    def rebuild(self, session):
        rebuild_affected(session, {(1, self.album_id)}, NOW + WINDOW_US * 4)

    def listens(self, session):
        return list(session.scalars(select(ListeningAlbumListen).order_by(ListeningAlbumListen.listened_at_us)))

    def test_date_only_manual_holds_one_cross_midnight_session(self):
        day = WINDOW_US // 2
        midnight = NOW - NOW % day
        with self.sessions() as s, listening_write(s):
            manual = ListeningLibraryRepository(s, 1).manual_listen(
                self.album_id, listened_at_us=midnight, now_us=NOW)
            self.plays(s, times=[midnight + day - 4_000_000 + i * 1_000_000 for i in range(9)])
            self.rebuild(s)
            self.assertEqual(self.listens(s), [manual])
            events = list(s.scalars(select(SongEvent)))
            self.assertEqual({e.resolution_json["manual_overlap"]["listen_id"] for e in events}, {manual.id})
            self.rebuild(s)
            self.assertEqual(self.listens(s), [manual])

    def test_reused_manual_id_does_not_erase_prior_reservation(self):
        day = WINDOW_US // 2
        day_a = NOW - NOW % day
        with self.sessions() as s, listening_write(s):
            library = ListeningLibraryRepository(s, 1)
            first = library.manual_listen(self.album_id, listened_at_us=day_a, now_us=NOW)
            self.plays(s, count=9, start=day_a + 10_000_000)
            self.rebuild(s)
            old_id = first.id
            library.remove_listen(first.id, now_us=NOW + 1)
            second = library.manual_listen(self.album_id, listened_at_us=day_a + day, now_us=NOW + 2)
            self.assertEqual(second.id, old_id)
            self.plays(s, count=9, start=day_a + day + 10_000_000)
            self.rebuild(s)
            self.assertEqual([row.id for row in self.listens(s)], [second.id])
            self.assertEqual({e.resolution_json["reason"] for e in s.scalars(select(SongEvent))}, {"manual_overlap"})

    def test_date_only_manual_does_not_suppress_second_same_day_session(self):
        day = WINDOW_US // 2
        midnight = NOW - NOW % day
        with self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).manual_listen(self.album_id, listened_at_us=midnight, now_us=NOW)
            self.plays(s, count=9, start=midnight + 10_000_000)
            self.plays(s, count=9, start=midnight + 30_000_000)
            self.rebuild(s)
            self.rebuild(s)
            self.assertEqual([r.listened_at_us for r in self.listens(s)], [midnight, midnight + 38_000_000])

    def test_manual_entry_cannot_reserve_another_profiles_session(self):
        with self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 2).manual_listen(self.album_id, listened_at_us=NOW, now_us=NOW)
            self.plays(s, count=9)
            self.rebuild(s)
            self.assertEqual([(r.user_id, r.source) for r in self.listens(s)], [(2, "manual"), (1, "automatic")])

    def test_precise_manual_before_session_allows_automatic_listen(self):
        with self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).manual_listen(self.album_id, listened_at_us=NOW - 1, now_us=NOW)
            self.plays(s, count=9)
            self.rebuild(s)
            self.assertEqual([r.source for r in self.listens(s)], ["manual", "automatic"])

    def test_inclusive_boundary_and_first_crossing(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, times=[NOW + i for i in range(8)] + [NOW + WINDOW_US])
            self.rebuild(s)
            listens = self.listens(s)
            self.assertEqual([row.listened_at_us for row in listens], [NOW + WINDOW_US])

    def test_tail_does_not_restart_and_later_first_position_can_complete(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, count=10)
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 1)
            self.assertEqual(len(list(s.scalars(select(AlbumAttempt)))), 1)
            restart = NOW + 20_000_000
            self.plays(s, count=8, start=restart)
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 1)
            self.plays(s, count=9, start=restart)
            self.rebuild(s)
            self.assertEqual([row.listened_at_us for row in self.listens(s)],
                             [NOW + 8_000_000, restart + 8_000_000])

    def test_first_position_restart_at_previous_inclusive_end(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, count=10)
            self.rebuild(s)
            self.plays(s, start=NOW + WINDOW_US)
            self.rebuild(s)
            self.assertEqual([row.listened_at_us for row in self.listens(s)],
                             [NOW + 8_000_000, NOW + WINDOW_US + 8_000_000])

    def test_late_ninth_track_publishes_expired_window(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, count=8)
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 0)
            self.plays(s, count=9, times=[NOW + i * 1_000_000 for i in range(8)] + [NOW + WINDOW_US])
            self.rebuild(s)
            self.assertEqual([row.listened_at_us for row in self.listens(s)], [NOW + WINDOW_US])

    def test_one_microsecond_outside_window_does_not_complete(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, count=9, times=[NOW + i for i in range(8)] + [NOW + WINDOW_US + 1])
            self.rebuild(s)
            self.assertEqual(self.listens(s), [])
            row = s.scalars(select(AlbumAttempt)).one()
            self.assertEqual(row.window_start_us, NOW + 1)
            self.assertEqual(len(list(s.scalars(select(AttemptEvent)))), 8)

    def test_late_earlier_play_cannot_split_a_live_window(self):
        from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
        with self.sessions() as s, listening_write(s):
            start = NOW + WINDOW_US - 5_000_000
            self.plays(s, count=8, start=start)
            self.rebuild(s)
            self.plays(s, count=1, start=NOW)
            self.rebuild(s)
            row = s.scalars(select(AlbumAttempt)).one()
            self.assertEqual(row.window_start_us, start)
            repo = AlbumAttemptRepository(s, 1)
            self.assertEqual(repo.progress(row.id, as_of_us=start + WINDOW_US).matched_tracks, 8)
            self.assertEqual(self.listens(s), [])

    def test_close_repeat_requires_first_position_and_deletion_is_final(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s)
            self.rebuild(s)
            first = self.listens(s)[0]
            ListeningLibraryRepository(s, 1).remove_listen(first.id, now_us=NOW + WINDOW_US * 4)
            self.rebuild(s)
            self.assertEqual(self.listens(s), [])
            self.plays(s, start=NOW + 20_000_000)
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 1)

    def test_late_event_reanchors_working_window(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, count=8, start=NOW + 1_000_000)
            self.rebuild(s)
            row = s.scalar(select(AlbumAttempt))
            self.assertEqual(row.window_start_us, NOW + 1_000_000)
            self.plays(s, count=1, start=NOW)
            self.rebuild(s)
            self.assertEqual(row.window_start_us, NOW)
            self.assertEqual(len(self.listens(s)), 0)

    def test_equal_timestamps_do_not_start_close_repeat(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, times=[NOW] * 9)
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 1)
            self.assertEqual(len(list(s.scalars(select(AlbumAttempt)))), 1)

    def test_failure_rolls_back_all_publication(self):
        from unittest.mock import patch
        with self.sessions() as s, listening_write(s):
            self.plays(s)
        with self.sessions() as s:
            with self.assertRaisesRegex(RuntimeError, "failure"):
                with listening_write(s), patch.object(ListeningLibraryRepository, "publish_automatic", side_effect=RuntimeError("failure")):
                    self.rebuild(s)
        with self.sessions() as s:
            self.assertEqual(self.listens(s), [])
            self.assertEqual(list(s.scalars(select(AlbumAttempt))), [])

    def test_legacy_overlap_is_durable_and_does_not_block_later_window(self):
        from backend.app.database.models.listening import IngestionSource
        from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
        with self.sessions() as s, listening_write(s):
            IngestionSourceRepository(s).create(1, provider="albumary_legacy", kind="import", transport="upload", now_us=NOW,
                receipt={"legacy_guard": {"anchors": [{"album_id": self.album_id,
                    "lower_us": NOW, "upper_us": NOW + 20_000_000}]}})
            self.plays(s)
            self.plays(s, start=NOW + 10 * 60 * 60 * 1_000_000)
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 1)
            conflicts = list(s.scalars(select(SongEvent).where(SongEvent.resolution_status == "conflict")))
            self.assertEqual(len(conflicts), 9)
            self.assertTrue(all(event.resolution_json.get("legacy_overlap") for event in conflicts))

    def test_mixed_sources_share_coverage_and_provenance(self):
        from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
        with self.sessions() as s, listening_write(s):
            source = IngestionSourceRepository(s).create(1, provider="lastfm", kind="import", transport="poll", account_key="other", now_us=NOW)
            self.plays(s, count=5)
            ids = self.plays(s, count=9, start=NOW + 10_000_000, source_id=source.id)
            # The first five positions repeat; the ninth new position completes the album.
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 1)
            record = ListeningLibraryRepository(s, 1).record(self.album_id)
            self.assertEqual(record["listens"][0]["origins"], ["lastfm_import", "spotify_import"])
            self.assertEqual(self.listens(s)[0].listened_at_us, NOW + 18_000_000)
            sync = IngestionSourceRepository(s).connect_polling_account(1, "spotify", "fixture", now_us=NOW)
            self.plays(s, start=NOW + 20_000_000, source_id=sync.id)
            self.plays(s, user_id=2, source_id=self.other_source_id)
            rebuild_affected(s, {(1, self.album_id), (2, self.album_id)}, NOW + WINDOW_US * 4)
            library = ListeningLibraryRepository(s, 1)
            library.manual_listen(self.album_id, listened_at_us=NOW + 40_000_000, now_us=NOW)
            record = library.record(self.album_id)
            self.assertEqual([listen["origins"] for listen in record["listens"]],
                             [["lastfm_import", "spotify_import"], ["spotify_sync"], ["manual"]])
            self.assertEqual(ListeningLibraryRepository(s, 2).record(self.album_id)["listens"][0]["origins"], ["lastfm_import"])

    def test_refresh_does_not_replace_working_reference(self):
        from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
        from tests.listening_persistence_fixture import OTHER_RELEASE, reference
        with self.sessions() as s, listening_write(s):
            self.plays(s, count=8)
            self.rebuild(s)
            attempt = s.scalar(select(AlbumAttempt))
            previous = attempt.tracklist_json
            new_list = reference()
            new_list["media"][0]["tracks"][8]["title"] = "Different"
            ListeningCatalogRepository(s).set_reference(self.album_id, user_id=1, release_mbid=OTHER_RELEASE,
                                                         tracklist=new_list, now_us=NOW + 1)
            # A delayed ninth song belongs to the old, pinned standard.
            ids = self.plays(s, count=9, start=NOW + 20_000_000)
            self.rebuild(s)
            self.assertEqual(len(self.listens(s)), 1)
            self.assertEqual(attempt.tracklist_json, previous)
            self.assertEqual(self.listens(s)[0].attempt_id, attempt.id)

    def test_earliest_compatible_provisional_window_keeps_its_reference(self):
        from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
        from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
        from tests.listening_persistence_fixture import OTHER_RELEASE, reference
        with self.sessions() as s, listening_write(s):
            repo = AlbumAttemptRepository(s, 1)
            older = repo.create(self.album_id, start_us=NOW, now_us=NOW, rule_version="1")
            revised = reference()
            revised["media"][0]["tracks"][1]["title"] = "Different"
            ListeningCatalogRepository(s).set_reference(self.album_id, user_id=1, release_mbid=OTHER_RELEASE,
                                                         tracklist=revised, now_us=NOW + 1)
            newer = repo.create(self.album_id, start_us=NOW + 10, now_us=NOW + 1, rule_version="1")
            self.plays(s, count=1, start=NOW + 11)
            self.rebuild(s)
            rows = list(s.scalars(select(AlbumAttempt)))
            self.assertEqual([row.id for row in rows], [older.id])
            self.assertNotEqual(older.release_mbid, newer.release_mbid)

    def test_concurrent_publication_is_idempotent(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        with self.sessions() as s, listening_write(s):
            self.plays(s)
        barrier = Barrier(2)
        def publish():
            with self.sessions() as s:
                barrier.wait()
                with listening_write(s):
                    self.rebuild(s)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(publish) for _ in range(2)]
            for future in futures:
                future.result()
        with self.sessions() as s:
            self.assertEqual(len(self.listens(s)), 1)

    def test_corrected_same_release_mbid_does_not_reuse_stale_position(self):
        from backend.app.database.models.listening import AttemptEvent
        from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
        from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
        from tests.listening_persistence_fixture import RELEASE, reference
        with self.sessions() as s, listening_write(s):
            attempt = AlbumAttemptRepository(s, 1).create(self.album_id, start_us=NOW, now_us=NOW, rule_version="1")
            corrected = reference()
            tracks = corrected["media"][0]["tracks"]
            tracks[0]["title"], tracks[1]["title"] = tracks[1]["title"], tracks[0]["title"]
            ListeningCatalogRepository(s).set_reference(self.album_id, user_id=1, release_mbid=RELEASE,
                                                         tracklist=corrected, now_us=NOW + 1)
            event_id = self.plays(s, count=1)[0]
            event = s.get(SongEvent, event_id)
            event.resolution_json = {"reason": "matched_position", "reference_release_mbid": RELEASE,
                                     "reference_basis": "representative_default", "matched_position": [1, 2],
                                     "position_method": "title"}
            s.flush()
            self.rebuild(s)
            credit = s.scalar(select(AttemptEvent).where(AttemptEvent.attempt_id == attempt.id))
            self.assertEqual((credit.disc_position, credit.track_position), (1, 1))

    def test_stale_hint_before_first_attempt_rematches_corrected_release(self):
        from backend.app.database.models.listening import AttemptEvent
        from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
        from backend.app.services.listening.plays import stable_key
        from tests.listening_persistence_fixture import RELEASE, reference
        with self.sessions() as s, listening_write(s):
            old_list = reference()
            event_id = self.plays(s, count=1)[0]
            event = s.get(SongEvent, event_id)
            event.resolution_json = {"reason": "matched_position", "reference_release_mbid": RELEASE,
                "reference_digest": stable_key(old_list).hex(), "matched_position": [1, 1], "position_method": "title"}
            corrected = reference()
            tracks = corrected["media"][0]["tracks"]
            tracks[0]["title"], tracks[1]["title"] = tracks[1]["title"], tracks[0]["title"]
            ListeningCatalogRepository(s).set_reference(self.album_id, user_id=1, release_mbid=RELEASE,
                                                         tracklist=corrected, now_us=NOW + 1)
            s.flush()
            self.rebuild(s)
            credit = s.scalar(select(AttemptEvent))
            self.assertEqual((credit.disc_position, credit.track_position), (1, 2))

    def test_legacy_provider_album_anchor_blocks_different_names(self):
        import hashlib
        from backend.app.database.listening_validation import submission_key
        from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
        from backend.app.database.repositories.listening.acquisition_batch import StagedReport
        from backend.app.database.repositories.song_event_repository import SongEventRepository
        with self.sessions() as s, listening_write(s):
            IngestionSourceRepository(s).create(1, provider="albumary_legacy", kind="import", transport="upload", now_us=NOW,
                receipt={"legacy_guard": {"anchors": [{"provider_album_id": "provider123", "reported_artist": "Other",
                    "reported_album": "Different", "lower_us": NOW, "upper_us": NOW + 20_000_000}]}})
            repo = SongEventRepository(s)
            source = IngestionSourceRepository(s).require(1, self.source_id)
            for index in range(1, 10):
                title = f"Song {index}"
                identity = dict(title=title, artist="Artist", release_name="Album", track_number=None, duration_ms=None,
                                identity_key=submission_key(title, "Artist", "Album"))
                moment = NOW + index * 1_000_000
                report = StagedReport(identity=identity, event={"listened_at_us": moment, "item_key": f"provider:{index}",
                    "replay_key": hashlib.sha256(title.encode()).digest(), "source_time": str(moment),
                    "time_semantics": "end", "precision": "second", "original_report_json": {
                        "source_payload": {"song": title}, "supplied_ids": {"spotify": {"album_id": "provider123"}}}})
                _, ids = repo.stage_batch(source, [report], now_us=NOW)
                repo.resolve(1, next(iter(ids)), album_id=self.album_id, status="resolved")
            self.rebuild(s)
            self.assertEqual(self.listens(s), [])
            self.assertEqual(len(list(s.scalars(select(SongEvent).where(SongEvent.resolution_status == "conflict")))), 9)

    def test_verified_source_position_survives_unrelated_same_release_correction(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from backend.app.services.listening.completion import _match
        from backend.app.services.listening.plays import stable_key
        from tests.database_helpers import fixture_mbid
        from tests.listening_persistence_fixture import RELEASE, OTHER_RELEASE

        recording = fixture_mbid("repeated-performance")
        original = {"media": [{"position": 1, "tracks": [
            {"position": 1, "title": "Repeated", "recording_mbid": recording},
            {"position": 2, "title": "Repeated", "recording_mbid": recording},
            {"position": 3, "title": "Unrelated"},
        ]}]}
        corrected = deepcopy(original)
        corrected["media"][0]["tracks"][2]["title"] = "Unrelated correction"
        attempt = SimpleNamespace(id=1, release_mbid=RELEASE, tracklist_json=corrected)
        album = SimpleNamespace(artist="Artist")
        submitted = SimpleNamespace(title="Repeated", artist="Artist", duration_ms=None)
        for source, expected in [(RELEASE, ((1, 2), "position")), (OTHER_RELEASE, None)]:
            with self.subTest(source=source):
                event = SimpleNamespace(resolution_json={
                    "reason": "matched_position", "reference_release_mbid": RELEASE,
                    "reference_digest": stable_key(original).hex(), "matched_position": [1, 2],
                    "reported_position": [1, 2], "verified_release_mbid": source,
                    "recording_mbid": recording,
                })
                self.assertEqual(_match(event, submitted, album, attempt), expected)
