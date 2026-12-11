"""Exercise the shared acquisition, mapping, completion and origin paths."""

from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from backend.app.clients import musicbrainz as mb
from backend.app.clients.lastfm import LastfmFetchResult
from backend.app.database.models.listening import ListeningAlbumListen
from backend.app.main import create_app
from backend.app.services.imports import lastfm
from backend.app.services.listening.plays import SECOND_US, iso_time
from backend.app.services.tracking import spotify
from tests.listenbrainz_fixture import START, history_play
from tests.test_listenbrainz_workflow import ListenBrainzWorkflowFixture
from tests.test_listening_ingestion import poll_play, scrobble, zip_play
from tests.test_listening_resolution import (
    EXPANDED, OTHER_GROUP, SECOND, SONG, STANDARD, THIRD, ListeningResolutionFixture,
    medium, release, release_group, track,
)


class ListenBrainzResolutionTests(ListenBrainzWorkflowFixture, ListeningResolutionFixture):
    def test_album_spans_polls_and_same_day_restart_can_publish_a_second_listen(self):
        self.link()
        self.rows = [history_play(START, position=1, recording_mbid=SONG)]
        self.assertEqual(self.sync().accepted_plays, 1)
        self.assertEqual(self.count(ListeningAlbumListen), 0)

        self.now_us += SECOND_US
        self.rows.append(history_play(START + 1, "Second", position=2, recording_mbid=SECOND))
        self.assertEqual(self.sync().accepted_plays, 1)
        self.assertEqual(self.count(ListeningAlbumListen), 1)

        self.rows.extend([
            history_play(START + 2, "Second", position=2, recording_mbid=SECOND),
            history_play(START + 3, position=1, recording_mbid=SONG),
            history_play(START + 4, "Second", position=2, recording_mbid=SECOND),
        ])
        self.now_us = (START + 5) * SECOND_US
        self.assertEqual(self.sync().accepted_plays, 3)
        self.assertEqual(self.count(ListeningAlbumListen), 2)
        self.sync()
        with patch.dict("os.environ", {
            "DATABASE_URL": f"sqlite:///{self.path}", "DATA_DIR": self.temp.name, "MEDIA_DIR": self.temp.name,
            "IMPORT_RECOVERY_ENABLED": "false",
        }), TestClient(create_app()) as client:
            state = client.get("/api/users/profile-1/album-state")
            self.assertEqual(state.status_code, 200)
        record = state.json()["completed_albums"][str(self.albums()[0].id)]
        self.assertEqual({listen["listened_at"] for listen in record["listens"]},
                         {iso_time((START + 1) * SECOND_US), iso_time((START + 4) * SECOND_US)})
        self.assertTrue(all(listen["origins"] == ["listenbrainz_sync"] for listen in record["listens"]))
        self.assertEqual(len(self.events()), 5)

    def test_hundred_event_selector_and_delayed_metadata_resume_after_disconnect(self):
        self.link()
        self.groups[OTHER_GROUP] = release_group(OTHER_GROUP, title="Late Album")
        self.releases[EXPANDED] = release(EXPANDED, OTHER_GROUP, title="Late Album", media=[
            medium(1, track(1, "Late Track", THIRD)),
        ])

        def unavailable(artist, title, *, broad=False):
            if title == "Late Album":
                raise mb.MetadataUnavailable("fixture outage")
            return self.find_groups(artist, title, broad=broad)

        self.provider["find_album_groups"].side_effect = unavailable
        self.rows = [history_play(START + index, position=1, recording_mbid=SONG) for index in range(106)]
        self.rows.append(history_play(START + 106, "Late Track", album="Late Album", position=1, recording_mbid=THIRD))
        self.now_us = (START + 107) * SECOND_US

        result = self.sync()
        self.assertEqual((result.accepted_plays, result.resolution_selected_events), (107, 100))
        events = self.events()
        self.assertTrue(all(event.resolution_json is None for event in events[:7]))
        self.assertTrue(all(event.resolution_status == "resolved" for event in events[7:-1]))
        self.assertEqual(events[-1].resolution_json["reason"], "provider_unavailable")
        delayed_until = events[-1].next_check_us

        self.unlink()
        self.assertEqual(self.scheduled(), [])
        self.assertTrue(all(event.resolution_status == "resolved" for event in self.events()[:-1]))
        self.assertEqual(self.events()[-1].resolution_status, "pending")
        self.provider["find_album_groups"].side_effect = self.find_groups
        self.now = delayed_until
        self.assertEqual(self.scheduled(), [])
        self.assertTrue(all(event.resolution_status == "resolved" for event in self.events()))
        self.assertEqual(self.count(ListeningAlbumListen), 1)

    def test_missing_album_and_inferred_release_cannot_create_album_context(self):
        self.link()
        self.groups[OTHER_GROUP] = release_group(OTHER_GROUP, title="Unrelated")
        self.releases[EXPANDED] = release(EXPANDED, OTHER_GROUP, title="Unrelated")
        inferred = {"recording_mbid": SONG, "release_mbid": EXPANDED, "release_group_mbid": OTHER_GROUP}
        self.rows = [
            history_play(START, mapping=inferred),
            history_play(START + 1, "Second", album=None, mapping=inferred),
        ]
        self.now_us += SECOND_US
        self.assertEqual(self.sync().counts["missing_album"], 1)
        matched, missing = self.events()
        self.assertEqual(matched.resolution_json["reference_release_mbid"], STANDARD)
        self.assertEqual(missing.resolution_json["reason"], "album_context_missing")
        self.assertEqual(self.count(ListeningAlbumListen), 0)
        self.assertTrue(all(album.release_group_mbid != OTHER_GROUP for album in self.albums()))

    def test_verified_expanded_edition_cannot_stand_in_for_missing_standard(self):
        self.link()
        self.releases.clear()
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND), track(3, "Third", THIRD)),
        ])
        self.rows = [history_play(START, recording_mbid=SONG, release_mbid=EXPANDED, position=1)]
        self.sync()
        retained = self.events()[0]
        self.assertEqual(retained.resolution_status, "pending")
        self.assertEqual(retained.resolution_json["reason"], "group_tracklist_unavailable")
        self.assertEqual(self.count(ListeningAlbumListen), 0)


class ListenBrainzDedupeTests(ListenBrainzWorkflowFixture):
    def test_direct_spotify_archive_and_lastfm_share_exact_playback_key(self):
        self.link()
        self.rows = [
            history_play(START, "Direct", position=1),
            history_play(START + 1, "Archive", duration_ms=None),
            history_play(START + 2, "Scrobble", duration_ms=None),
            history_play(START + 3, "Different precision", position=1),
            history_play(START + 4, "Different text", position=1),
        ]
        self.now_us = (START + 10) * SECOND_US
        self.assertEqual(self.sync().accepted_plays, 5)
        source_id = self.sources()[0].id
        spotify_id = self.connect()

        def spotify_row(name, moment, track_id):
            report = poll_play(name, spotify_id=track_id, when=iso_time(moment))
            report["track"].update(track_number=1, album={"name": "Record"})
            return report

        spotify_provider = Mock()
        spotify_provider.account_id.return_value = "spotify-fixture"
        spotify_provider.fetch_recent_plays.return_value = [
            spotify_row("Direct", START * SECOND_US, "direct"),
            spotify_row("Different precision", (START + 3) * SECOND_US + 123_000, "precision"),
            spotify_row("Different text (Live)", (START + 4) * SECOND_US, "text"),
        ]
        with patch.object(spotify, "create_user_spotify_client", return_value=spotify_provider):
            direct = spotify.sync_owned_spotify(self.profile, open_session=self.sessions)
        zip_receipt, _ = self.queue_zip([zip_play(
            "Archive", ts=iso_time((START + 1) * SECOND_US), master_metadata_album_album_name="Record",
        )])
        lastfm_receipt = self.queue_lastfm()
        lastfm_rows = [scrobble("Scrobble", timestamp=str(START + 2), album={"#text": "Record"})]
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult(lastfm_rows, 1)):
            scrobbles = self.run_import(lastfm_receipt).summary
        archive = self.run_import(zip_receipt.import_session_id).summary
        self.assertEqual((direct["accepted_plays"], direct["duplicate_plays"]), (2, 1))
        self.assertEqual((archive.new_event_rows, scrobbles.new_event_rows), (0, 0))
        self.assertEqual([row.ingestion_source_id for row in self.events()], [source_id] * 5 + [spotify_id] * 2)
