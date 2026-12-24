"""Exercise the existing worker against migrated SQLite and simulated Spotify polls."""

import os
from unittest.mock import patch

from sqlalchemy import select

from backend.app.database.models.listening import AlbumAttempt, AttemptEvent, ListeningAlbumListen
from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.listening.resolution import resolve_due_events
from backend.app.services.tracking import spotify
from tests.test_listening_resolution import (
    GROUP, STANDARD, ListeningResolutionFixture, album_scrobble, mbid, medium, poll_play, release, track,
)


class NativePublicationTests(ListeningResolutionFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED="true"))
        self.connect()
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": STANDARD}},
        ])

    def poll(self, *, title="Second", artist="Artist", minute=0, total=2, names=None, order=None):
        reports = []
        for n, name in enumerate(names or ("Song", title), 1):
            item = poll_play(name, f"song{n}", f"2026-01-02T12:{minute + n:02}:00Z")
            item["track"].update(track_number=n, disc_number=1, album={
                "id": "record", "name": "Record", "artists": [{"name": "Artist"}],
                "album_type": "album", "total_tracks": total,
            })
            if n == 2:
                item["track"].update(duration_ms=66_000, artists=[{"name": artist}])
            reports.append(item)
        if order:
            from copy import deepcopy
            reports = [deepcopy(reports[n - 1]) for n in order]
            for i, item in enumerate(reports):
                item["played_at"] = f"2026-01-02T12:{minute + i:02}:00Z"
        with patch.object(spotify, "create_user_spotify_client") as factory:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = reports
            self.scheduled()

    def test_native_position_does_not_invent_a_standard_match(self):
        self.poll()
        events = sorted(self.events(), key=lambda e: e.listened_at_us)
        self.assertEqual(events[-1].resolution_json["reason"], "spotify_native_position")
        self.assertIsNone(events[-1].resolution_json["matched_position"])
        with self.sessions() as s:
            attempt = s.scalars(select(AlbumAttempt)).one()
            self.assertEqual(attempt.tracklist_json["provider"], "spotify")
            self.assertEqual(s.scalars(select(ListeningAlbumListen.listened_at_us)).one(), events[-1].listened_at_us)
            self.assertEqual(set(s.scalars(select(AttemptEvent.event_id))), {e.id for e in events})
            self.assertEqual(AlbumAttemptRepository(s, 1).progress(attempt.id, as_of_us=self.now).eligible_tracks, 2)
        self.import_scrobbles([album_scrobble("Song", timestamp="1767355264"),
                               album_scrobble("Second", timestamp="1767355324")])
        self.assertEqual(self.count(ListeningAlbumListen), 1)
        self.poll(minute=10)
        self.assertEqual(self.count(ListeningAlbumListen), 2)

    def test_pending_retry_publishes_original_crossing_and_removal_is_final(self):
        with patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED="false"):
            self.poll()
        self.assertEqual(self.count(ListeningAlbumListen), 0)
        pending = next(e for e in self.events() if e.resolution_status == "pending")
        with self.sessions() as s:
            resolve_due_events(s, now_us=pending.next_check_us)
        with self.sessions() as s, listening_write(s):
            listen = s.scalars(select(ListeningAlbumListen)).one()
            self.assertEqual(listen.listened_at_us, pending.listened_at_us)
            ListeningLibraryRepository(s, 1).remove_listen(listen.id, now_us=pending.next_check_us)
        self.poll()
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def linked_bonus_edition(self, length=66_000):
        from tests.test_listening_resolution import EXPANDED, SONG, THIRD
        self.releases[EXPANDED] = release(EXPANDED, date="2002", media=[
            medium(1, track(1, "Song", SONG), track(2, "Third", THIRD, length=length)),
        ])
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": EXPANDED}},
        ])

    def test_bonus_credit_stays_on_verified_edition(self):
        self.linked_bonus_edition()
        self.poll(title="Third")
        self.assertEqual(self.count(ListeningAlbumListen), 1)
        bonus = next(e for e in self.events() if e.resolution_json["reason"] == "bonus_track")
        self.assertIsNone(bonus.resolution_json["matched_position"])
        self.assertEqual(self.albums()[0].release_mbid, STANDARD)
        with self.sessions() as s:
            self.assertEqual(s.scalars(select(AlbumAttempt)).one().tracklist_json["provider"], "spotify")

    def test_bonus_with_inconsistent_length_is_held(self):
        self.linked_bonus_edition(length=64_000)
        self.poll(title="Third")
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_bonus_on_standard_path_does_not_publish(self):
        self.linked_bonus_edition()
        with patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED="false"):
            self.poll(title="Third")
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_variant_is_not_a_duration_mismatch(self):
        self.poll(title="Second (Live)")
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_participant_conflict_stays_unpublished(self):
        self.poll(artist="Another Singer")
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_ambiguous_group_link_cannot_validate_unplaced_program(self):
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release-group", "release-group": {"id": GROUP}},
        ])
        self.poll()
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_denominator_includes_unheard_tracks_without_inventing_slots(self):
        names = [f"Music {n}" for n in range(10)]
        self.releases[STANDARD] = release(media=[medium(1, *(
            track(n, name, mbid(300 + n)) for n, name in enumerate(names, 1)
        ))])
        self.poll(total=10, names=names[:9])
        with self.sessions() as s:
            attempt = s.scalars(select(AlbumAttempt)).one()
            self.assertIsNotNone(attempt.published_at_us)
            self.assertEqual(len(attempt.tracklist_json["media"][0]["tracks"]), 9)
            progress = AlbumAttemptRepository(s, 1).progress(attempt.id, as_of_us=self.now)
            self.assertEqual((progress.matched_tracks, progress.eligible_tracks), (9, 10))

    def test_manual_listen_inside_pending_session_prevents_duplicate(self):
        with patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED="false"):
            self.poll()
        pending = next(e for e in self.events() if e.resolution_status == "pending")
        with self.sessions() as s, listening_write(s):
            ListeningLibraryRepository(s, 1).manual_listen(
                pending.album_id, listened_at_us=pending.listened_at_us, now_us=self.now)
        with self.sessions() as s:
            resolve_due_events(s, now_us=pending.next_check_us)
        with self.sessions() as s:
            self.assertEqual(s.scalars(select(ListeningAlbumListen.source)).one(), "manual")

        self.assertEqual({e.resolution_json["reason"] for e in self.events()}, {"manual_overlap"})
        self.poll(minute=10)
        self.assertEqual(self.count(ListeningAlbumListen), 2)

    def test_two_workers_preparing_same_retry_publish_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from backend.app.services.listening import resolution

        with patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED="false"):
            self.poll()
        due = next(e.next_check_us for e in self.events() if e.resolution_status == "pending")
        ready = Barrier(2, timeout=10)
        prepare = resolution.prepare_resolution_batch

        def simultaneous(*args, **kwargs):
            plans = prepare(*args, **kwargs)
            ready.wait()
            return plans

        def retry():
            with self.sessions() as session:
                return resolve_due_events(session, user_id=1, now_us=due).applied

        with patch.object(resolution, "prepare_resolution_batch", simultaneous), ThreadPoolExecutor(2) as pool:
            workers = [pool.submit(retry) for _ in range(2)]
            self.assertEqual(sorted(worker.result() for worker in workers), [0, 1])
        self.assertEqual(self.count(ListeningAlbumListen), 1)

    def test_mapped_and_unplaced_reports_cannot_both_credit_second_song(self):
        self.poll(names=["Second", "Second"])
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_tail_after_standard_listen_cannot_consume_next_native_opener(self):
        self.import_scrobbles([album_scrobble("Song"), album_scrobble("Second", timestamp="1767355260")])
        self.assertEqual(self.count(ListeningAlbumListen), 1)
        self.poll(minute=10, order=[2, 1, 2])
        self.assertEqual(self.count(ListeningAlbumListen), 2)

    def test_turning_off_publication_protects_existing_native_listens(self):
        self.releases[STANDARD] = release(media=[medium(1, track(1, "Song", mbid(300), length=66000))])
        self.poll(total=1, names=["Song"])
        self.assertEqual(self.count(ListeningAlbumListen), 1)
        with patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED="false"):
            self.import_scrobbles([album_scrobble("Song", timestamp="1767355264")])
        self.assertEqual(self.count(ListeningAlbumListen), 1)

    def import_song(self):
        from tests.test_listening_ingestion import zip_play

        receipt, _ = self.queue_zip([zip_play("Song", ts="2026-01-02T12:01:00.500Z",
                                             master_metadata_album_album_name="Record",
                                             spotify_track_uri="spotify:track:song1")])
        self.assertEqual(self.run_import(receipt.import_session_id).status, "completed")

    def test_single_track_zip_mirror_of_direct_poll(self):
        self.releases[STANDARD] = release(media=[medium(1, track(1, "Song", mbid(300)))])
        self.poll(total=1, names=["Song"])
        self.import_song()
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.count(ListeningAlbumListen), 1)

    def test_single_track_direct_poll_mirror_of_zip(self):
        self.releases[STANDARD] = release(media=[medium(1, track(1, "Song", mbid(300)))])
        self.import_song()
        self.poll(total=1, names=["Song"])
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.count(ListeningAlbumListen), 1)

    def test_reissue_without_recording_ids_must_still_confirm_each_source_slot(self):
        from tests.test_listening_resolution import REISSUE

        edition = release(REISSUE, date="2001")
        for song in edition["medium-list"][0]["track-list"]:
            song.pop("recording")
        self.releases[REISSUE] = edition
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": REISSUE}},
        ])
        self.poll(names=["Second", "Second"])
        self.assertEqual(self.count(ListeningAlbumListen), 0)
