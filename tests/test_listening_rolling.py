"""Event-time coverage, expiry and restart behavior shared by both projections."""

from sqlalchemy import select

from backend.app.database.models.listening import AlbumAttempt, AttemptEvent, ListeningAlbumListen
from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
from backend.app.listening_rules import WINDOW_US
from backend.app.services.listening.completion import rebuild_affected
from backend.app.services.listening.qualification import Credit, qualify
from tests.listening_persistence_fixture import GROUP, NOW, OTHER_RELEASE, RELEASE, ListeningPersistenceFixture, reference


class RollingTests(ListeningPersistenceFixture):
    def rebuild(self, session):
        rebuild_affected(session, {(1, self.album_id)}, NOW + WINDOW_US * 5)

    def test_sliding_crossing_preserves_pin_and_earliest_in_range_per_slot(self):
        with self.sessions() as s, listening_write(s):
            first = self.plays(s, count=8, times=[NOW + i for i in range(8)])
            repeat = self.plays(s, count=2, start=NOW + 10)
            self.rebuild(s)
            attempt = s.scalars(select(AlbumAttempt)).one()
            self.assertIsNone(attempt.published_at_us)
            changed = reference()
            changed["media"][0]["tracks"][8]["title"] = "Different"
            ListeningCatalogRepository(s).set_reference(self.album_id, user_id=1, release_mbid=OTHER_RELEASE,
                                                        tracklist=changed, now_us=NOW + 20)
            end = NOW + WINDOW_US + 1
            pins = AlbumAttemptRepository(s, 1).working_references(GROUP, end)
            self.assertEqual([row.id for row in pins], [attempt.id])
            ids = self.plays(s, times=[NOW + i for i in range(8)] + [end])
            self.rebuild(s)
            self.rebuild(s)
            listen = s.scalars(select(ListeningAlbumListen)).one()
            self.assertEqual((listen.listened_at_us, listen.attempt_id), (end, attempt.id))
            self.assertEqual((attempt.release_mbid, attempt.window_start_us), (RELEASE, NOW + 1))
            linked = set(s.scalars(select(AttemptEvent.event_id).where(AttemptEvent.attempt_id == attempt.id)))
            self.assertEqual(linked, {repeat[0], *first[1:], ids[-1]})

    def test_distinct_suffix_finishes_after_stale_first_position(self):
        with self.sessions() as s, listening_write(s):
            times = [NOW] + [NOW + i for i in range(2, 9)] + [NOW + WINDOW_US + 1, NOW + WINDOW_US + 2]
            self.plays(s, count=10, times=times)
            self.rebuild(s)
            self.assertEqual(s.scalars(select(ListeningAlbumListen.listened_at_us)).one(), times[-1])

    def test_working_progress_ages_each_slot_and_retains_repeats(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, count=3, times=[NOW, NOW + 1, NOW + 2])
            self.plays(s, count=1, start=NOW + 5)
            self.rebuild(s)
            state = AlbumStateRepository(s, 1)
            for delta, count in ((1, 3), (2, 2), (5, 1), (6, 0)):
                current = state.load(as_of_us=NOW + WINDOW_US + delta, include_private=True)["albums_in_progress"]
                self.assertEqual(current.get(str(self.album_id), {}).get("matched_tracks", 0), count)

    def test_expiring_restart_requires_another_valid_start(self):
        with self.sessions() as s, listening_write(s):
            self.plays(s, times=[NOW + i for i in range(9)])
            times = [NOW + 10, NOW + 11] + [NOW + WINDOW_US + i for i in range(6, 14)]
            self.plays(s, count=10, start=NOW + 10, times=times)
            self.rebuild(s)
            self.assertEqual(list(s.scalars(select(ListeningAlbumListen.listened_at_us))), [NOW + 8])
            credits = [Credit(i, NOW + i, (1, i + 1)) for i in range(9)]
            credits.extend(Credit(i + 9, t, (1, i + 1)) for i, t in enumerate(times))
            self.assertEqual([p.crossing_us for p in qualify(credits, total=10, first=(1, 1))], [NOW + 8])

    def test_pin_survives_replay_after_several_rollovers_and_catalog_refresh(self):
        with self.sessions() as s, listening_write(s):
            step = WINDOW_US * 3 // 4
            for index in range(4):
                self.plays(s, count=1, start=NOW + step * index)
            self.rebuild(s)
            pin = s.scalars(select(AlbumAttempt)).one()
            self.assertGreater(pin.window_start_us, NOW + WINDOW_US)
            changed = reference()
            changed["media"][0]["tracks"][8]["title"] = "Different"
            ListeningCatalogRepository(s).set_reference(self.album_id, user_id=1, release_mbid=OTHER_RELEASE,
                                                        tracklist=changed, now_us=NOW + 4 * step)
            self.rebuild(s)
            self.assertEqual(s.scalars(select(AlbumAttempt.id)).one(), pin.id)
            self.plays(s, start=NOW + 4 * step)
            self.rebuild(s)
            self.assertEqual(s.scalars(select(ListeningAlbumListen.attempt_id)).one(), pin.id)
