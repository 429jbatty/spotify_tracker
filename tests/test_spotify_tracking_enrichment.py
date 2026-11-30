from unittest.mock import patch

from sqlalchemy import select

from backend.app.database.models import Album, AlbumCreditFact, AlbumListen
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.credit_repository import CreditRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.spotify_tracking.models import TrackingFailed
from tests.spotify_tracking_fixture import SpotifyTrackingFixture


class SpotifyMetadataFillTests(SpotifyTrackingFixture):
    def setUp(self):
        super().setUp()
        with self.sessions() as session:
            other = UserRepository(session).ensure_user(slug="other")
            self.other_id = other.id
            library = AlbumLibrary(session, other)
            self.album_id = library.add_album({
                "artist": "Artist", "name": "Record", "source": "manual", "release_year": 1999,
                "label": "Existing label", "local_image_path": "cached.webp",
                "_manual_input_identity": "manual-edition",
            }, self.old).change.album_id
            library.set_feedback(self.album_id, rating=4, notes="Other listener's note")
        self.match = {
            "artist": "Artist", "name": "Record", "source": "musicbrainz",
            "artist_mbid": "artist-id", "release_group_mbid": "record-group", "release_mbid": "record-release",
            "image_url": "https://example.test/cover.jpg", "label": "Provider label", "release_year": 2001,
            "release_month": 6, "release_day": 12,
            "tracklist": [{"title": "Track", "credits": [["Producer", "producer"]]}],
            "_musicbrainz_match": {"confidence": 95},
        }

    def test_new_membership_fills_missing_metadata_and_rebuilds_credits(self):
        self.metadata.return_value = self.match
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)

        record = self.state()["completed_albums"]["Artist - Record"]
        self.assertEqual(record["id"], self.album_id)
        self.assertEqual(record["release_group_mbid"], "record-group")
        self.assertEqual(record["release_mbid"], "record-release")
        self.assertEqual(record["artist_mbid"], "artist-id")
        self.assertEqual(record["image_url"], "/media/artwork/cached.webp")
        self.assertEqual(record["remote_image_url"], self.match["image_url"])
        self.assertEqual(record["label"], "Existing label")
        self.assertEqual((record["release_year"], record["release_month"], record["release_day"]), (1999, None, None))
        self.assertEqual((record["source"], record["entry_source"]), ("manual", "manual"))
        self.assertEqual((record["listen_history"], record["rating"], record["notes"]), ([self.first], None, None))
        other = self.state(self.other_id)["completed_albums"]["Artist - Record"]
        self.assertEqual((other["listen_history"], other["rating"], other["notes"]), (
            [self.old], 4, "Other listener's note",
        ))
        with self.sessions() as session:
            album = session.get(Album, self.album_id)
            self.assertEqual(album.metadata_json["_manual_input_identity"], "manual-edition")
            credit = session.scalar(select(AlbumCreditFact).where(AlbumCreditFact.album_id == self.album_id))
            self.assertEqual(credit.person_name, "Producer")
            listen = session.scalar(select(AlbumListen).where(AlbumListen.user_id == self.user_id))
            self.assertEqual(listen.source, "manual")

    def test_matching_release_year_allows_filling_month_and_day(self):
        self.metadata.return_value = {**self.match, "release_year": 1999}
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.run_sync()

        record = self.state()["completed_albums"]["Artist - Record"]
        self.assertEqual((record["release_year"], record["release_month"], record["release_day"]), (1999, 6, 12))

    def test_conflicting_release_month_preserves_existing_date_precision(self):
        with self.sessions() as session:
            album = session.get(Album, self.album_id)
            album.release_month = 5
            session.commit()
        self.metadata.return_value = {**self.match, "release_year": 1999}
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.run_sync()

        record = self.state()["completed_albums"]["Artist - Record"]
        self.assertEqual((record["release_year"], record["release_month"], record["release_day"]), (1999, 5, None))

    def test_existing_remote_artwork_is_preserved_even_when_only_one_url_is_present(self):
        with self.sessions() as session:
            album = session.get(Album, self.album_id)
            album.remote_image_url = "https://example.test/edited.jpg"
            session.commit()
        self.metadata.return_value = self.match
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.run_sync()
        with self.sessions() as session:
            album = session.get(Album, self.album_id)
            self.assertEqual(album.remote_image_url, "https://example.test/edited.jpg")
            self.assertIsNone(album.image_url)
            self.assertEqual(album.release_group_mbid, "record-group")

    def test_title_alias_without_an_existing_group_keeps_shared_metadata(self):
        self.metadata.return_value = self.match
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first, title="Record (Alternate Spotify Edition)")]
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)
        record = self.state()["completed_albums"]["Artist - Record"]
        self.assertEqual(record["id"], self.album_id)
        self.assertIsNone(record["release_group_mbid"])
        self.assertIsNone(record["remote_image_url"])

    def test_low_confidence_lookup_keeps_shared_metadata(self):
        self.metadata.return_value = {**self.match, "_musicbrainz_match": {"confidence": 55}}
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.assertEqual(self.run_sync()["net_album_count_change"], 1)
        record = self.state()["completed_albums"]["Artist - Record"]
        self.assertEqual(record["id"], self.album_id)
        self.assertIsNone(record["release_group_mbid"])
        self.assertIsNone(record["remote_image_url"])

    def test_projection_failure_rolls_back_metadata_membership_and_progress(self):
        self.metadata.return_value = self.match
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        project = CreditRepository.stage_changed_album_credits

        def stage_then_fail(repository, album_ids):
            project(repository, album_ids)
            raise RuntimeError("projection failure")

        with patch.object(CreditRepository, "stage_changed_album_credits", autospec=True, side_effect=stage_then_fail):
            with self.assertRaises(TrackingFailed):
                self.run_sync()

        self.assertEqual(self.state()["completed_albums"], {})
        self.assertIsNone(self.snapshot().cursor)
        other = self.state(self.other_id)["completed_albums"]["Artist - Record"]
        self.assertIsNone(other["release_group_mbid"])
        self.assertIsNone(other["remote_image_url"])
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(AlbumCreditFact).where(AlbumCreditFact.album_id == self.album_id)))
