"""Reuse only an exact, validated release tracklist when resolving later plays."""

from unittest.mock import patch

from backend.app.database.models.listening import AlbumLookupCache
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
from backend.app.services.imports import entrypoints as imports
from backend.app.services.listening import resolution
from backend.app.services.tracking import spotify
from tests.test_listening_ingestion import poll_play
from tests.test_listening_resolution import (
    EXPANDED, OTHER_GROUP, SECOND, SONG, STANDARD, THIRD, ListeningResolutionFixture,
    album_scrobble, medium, release, track,
)


class SharedSourceReferenceTests(ListeningResolutionFixture):
    def test_later_lastfm_play_reuses_exact_shared_release_across_users(self):
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        self.provider["album_release"].reset_mock()
        self.import_scrobbles(
            [album_scrobble("Second", recording=SECOND, release_id=STANDARD, timestamp="1767355201")],
            profile=self.owned(2),
        )
        event = self.events()[-1]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["verified_release_mbid"], STANDARD)
        self.assertEqual(event.resolution_json["matched_position"], [1, 2])
        self.provider["album_release"].assert_not_called()

    def test_verified_spotify_release_reuses_shared_reference(self):
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        self.provider["album_release"].reset_mock()
        self.connect()
        play = poll_play("Second", when="2026-01-02T12:00:01Z")
        play["track"].update({"album": {"id": "fixturealbum", "name": "Record", "artists": [{"name": "Artist"}]},
                              "disc_number": 1, "track_number": 2})
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": STANDARD}},
        ])
        with patch.object(spotify, "create_user_spotify_client") as factory:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            self.scheduled()
        event = self.events()[-1]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["verified_release_mbid"], STANDARD)
        self.assertEqual(event.resolution_json["matched_position"], [1, 2])
        self.provider["album_release"].assert_not_called()

    def test_different_edition_still_fetches_detail_and_does_not_invent_a_match(self):
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", media=[
            medium(1, track(1, "Song", SONG), track(2, "Third", THIRD)),
        ])
        self.provider["album_release"].reset_mock()
        self.import_scrobbles([album_scrobble("Unrelated", album="Record (Deluxe)",
                                               release_id=EXPANDED, timestamp="1767355201")])
        event = self.events()[-1]
        self.provider["album_release"].assert_any_call(EXPANDED)
        self.assertEqual(event.resolution_status, "pending")
        self.assertIsNone(event.resolution_json["matched_position"])

    def test_unknown_lastfm_recording_can_match_a_unique_cached_release_track(self):
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        self.provider["album_release"].reset_mock()
        self.import_scrobbles([album_scrobble("Second", recording=THIRD, release_id=STANDARD,
                                               timestamp="1767355201")], profile=self.owned(2))
        event = self.events()[-1]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["matched_position"], [1, 2])
        self.assertEqual(event.resolution_json["recording_mbid"], THIRD)
        self.assertEqual(event.resolution_json["reference_recording_mbid"], SECOND)
        self.assertEqual(event.resolution_json["position_basis"], "lastfm_release_track")
        self.provider["album_release"].assert_not_called()

    def test_later_spotify_play_reuses_cached_relationship_and_shared_reference(self):
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        self.connect()
        def play(title, number, when):
            result = poll_play(title, when=when)
            result["track"].update({"album": {"id": "fixturealbum", "name": "Record", "artists": [{"name": "Artist"}]},
                                    "disc_number": 1, "track_number": number})
            return result
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": STANDARD}},
        ])
        with patch.object(spotify, "create_user_spotify_client") as factory:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play("Song", 1, "2026-01-02T12:00:01Z")]
            self.scheduled()
            self.provider["album_release"].reset_mock()
            self.provider["spotify_album_links"].reset_mock()
            factory.return_value.fetch_recent_plays.return_value = [play("Second", 2, "2026-01-02T12:00:02Z")]
            self.scheduled()
        event = self.events()[-1]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["verified_release_mbid"], STANDARD)
        self.assertEqual(event.resolution_json["matched_position"], [1, 2])
        self.provider["spotify_album_links"].assert_not_called()
        self.provider["album_release"].assert_not_called()

    def test_new_ambiguous_reference_invalidates_plan_and_forces_remote_verification(self):
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble("Second", recording=SECOND, release_id=STANDARD,
                                                   timestamp="1767355201")])
        self.provider["album_release"].reset_mock()
        with self.sessions() as session:
            plans = resolution.prepare_resolution_batch(session, now_us=self.now)
            self.assertEqual([plan.status for plan in plans], ["resolved"])
            self.provider["album_release"].assert_not_called()
            with listening_write(session):
                catalog = ListeningCatalogRepository(session)
                original, = catalog.shared_release(STANDARD)
                other = catalog.create(artist="Artist", name="Other", album_key="other", release_group_mbid=OTHER_GROUP)
                catalog.set_reference(other.id, user_id=None, release_mbid=STANDARD,
                                      tracklist=original.tracklist_json, now_us=self.now)
            with listening_write(session):
                result = resolution.apply_resolution_batch(session, plans, now_us=self.now)
            self.assertEqual(result.applied, 0)
        self.scheduled()
        self.provider["album_release"].assert_called_once_with(STANDARD)
        self.assertEqual(self.events()[-1].resolution_status, "resolved")

    def test_later_missing_release_blocks_earlier_local_spotify_match_in_same_pass(self):
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        del self.releases[STANDARD]
        self.provider["album_release"].reset_mock()
        self.connect()
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": STANDARD}},
        ])
        plays = []
        for name, album, number in [("Second", "Record", 2), ("Song", "Record (Deluxe)", 1)]:
            play = poll_play(name, spotify_id=f"track{number}", when=f"2026-01-02T12:01:0{number}Z")
            play["track"].update({"disc_number": 1, "track_number": number,
                                  "album": {"id": "fixturealbum", "name": album, "artists": [{"name": "Artist"}]}})
            plays.append(play)
        with patch.object(spotify, "create_user_spotify_client") as factory:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = plays
            self.scheduled()
        self.provider["album_release"].assert_called_once_with(STANDARD)
        self.assertEqual([event.resolution_status for event in self.events()[-2:]], ["pending", "pending"])
        self.assertEqual(self.count(AlbumLookupCache), 0)
