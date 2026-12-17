"""Exercise Last.fm position recovery through ingestion, matching, and completion."""

from unittest.mock import patch

from sqlalchemy import select

from backend.app.database.models.listening import AttemptEvent, ListeningAlbumListen, RecordingAutoMapping
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.recording_mapping_repository import RecordingMappingRepository
from backend.app.services.imports import entrypoints as imports
from backend.app.services.tracking import spotify
from tests.test_listening_ingestion import poll_play, scrobble
from tests.test_listening_resolution import (
    EXPANDED, GROUP, SECOND, SONG, STANDARD, THIRD,
    ListeningResolutionFixture, album_scrobble, mbid, medium, release, release_group, track,
)


STALE = mbid(100)
IN_RAINBOWS = (
    "15 Step", "Bodysnatchers", "Nude", "Weird Fishes / Arpeggi", "All I Need",
    "Faust Arp", "Reckoner", "House of Cards", "Jigsaw Falling Into Place", "Videotape",
)


class LastfmPositionResolutionTests(ListeningResolutionFixture):
    def set_source(self, *tracks, title="Record"):
        self.releases[EXPANDED] = release(EXPANDED, title=title, media=[medium(1, *tracks)])
        self.releases[EXPANDED]["status"] = "Promotion"

    def assert_unplaced(self, event, *, reason="position_not_established"):
        self.assertEqual(event.resolution_status, "pending")
        self.assertIsNotNone(event.resolution_json)
        self.assertEqual(event.resolution_json["reason"], reason)
        self.assertIsNone(event.resolution_json.get("matched_position"))

    def test_nine_in_rainbows_scrobbles_use_standard_positions_and_complete(self):
        self.groups[GROUP] = release_group(title="In Rainbows", artist="Radiohead")
        standard = [
            track(position, title, mbid(500 + position), artist="Radiohead", length=180_000 + position * 1_000)
            for position, title in enumerate(IN_RAINBOWS, start=1)
        ]
        self.releases[STANDARD] = release(STANDARD, title="In Rainbows", date="2007-10-10", media=[
            medium(1, *standard, format="Digital Media"),
        ])
        alternate_positions = {2, 7, 9, 10}
        main_program = [
            track(position, "Weird Fishes/Arpeggi" if position == 4 else title,
                  mbid((550 if position in alternate_positions else 500) + position),
                  artist="Radiohead", length=180_000 + position * 1_000
                  + (1_500 if position in alternate_positions else 0))
            for position, title in enumerate(IN_RAINBOWS, start=1)
        ]
        repeated_program = [
            track(position + 9, title, mbid(508 if position == 8 else 600 + position),
                  artist="Radiohead", length=180_000 + position * 1_000)
            for position, title in enumerate(IN_RAINBOWS[1:9], start=2)
        ]
        self.set_source(*main_program, *repeated_program, title="In Rainbows")
        rows = [
            scrobble(
                title, timestamp=str(1767355200 + position * 180),
                artist={"#text": "Radiohead", "mbid": ""},
                album={"#text": "In Rainbows", "mbid": EXPANDED},
                mbid=mbid((500 if position in (5, 8) else 700) + position),
            )
            for position, title in enumerate(IN_RAINBOWS[1:], start=2)
        ]

        self.import_scrobbles(rows)

        events = sorted(self.events(), key=lambda event: event.listened_at_us)
        self.assertEqual(len(events), 9)
        for position, (event, raw) in enumerate(zip(events, rows, strict=True), start=2):
            with self.subTest(title=raw["name"]):
                self.assertEqual(event.original_report_json["source_payload"], raw)
                self.assertEqual(event.resolution_status, "resolved")
                evidence = event.resolution_json
                self.assertEqual(evidence["reason"], "matched_position")
                self.assertEqual(evidence["verified_release_mbid"], EXPANDED)
                self.assertEqual(evidence["reference_release_mbid"], STANDARD)
                self.assertEqual(evidence["matched_position"], [1, position])
                self.assertEqual(evidence["recording_mbid"], raw["mbid"])
                self.assertEqual(evidence["recording_basis"], "supplied")
                self.assertEqual(evidence["reference_recording_mbid"], mbid(500 + position))
                if position != 5:
                    self.assertEqual(evidence["position_basis"], "lastfm_release_track")
                    expected_source = {8: mbid(508), 10: mbid(560)}.get(position)
                    self.assertEqual(evidence["source_recording_mbid"], expected_source)
                else:
                    self.assertEqual(evidence["position_method"], "recording")

        self.assertEqual(self.albums()[0].release_mbid, STANDARD)
        self.assertEqual(self.count(ListeningAlbumListen), 1)
        self.assertEqual(self.count(RecordingAutoMapping), 0)
        with self.sessions() as session:
            credits = session.execute(
                select(AttemptEvent.disc_position, AttemptEvent.track_position).order_by(AttemptEvent.track_position)
            )
            self.assertEqual(list(credits), [(1, position) for position in range(2, 11)])
        self.provider["album_group"].assert_called_once_with(GROUP)
        self.provider["album_releases"].assert_called_once_with(GROUP)
        self.assertCountEqual(
            [request.args for request in self.provider["album_release"].call_args_list],
            [(EXPANDED,), (STANDARD,)],
        )
        self.provider["find_album_groups"].assert_not_called()
        self.provider["find_recordings"].assert_not_called()

    def test_recording_elsewhere_in_either_edition_cannot_be_demoted_to_a_title(self):
        self.set_source(track(1, "Song", SONG), track(2, "Third", THIRD))
        self.import_scrobbles([
            album_scrobble(recording=SECOND, release_id=EXPANDED),
            album_scrobble(recording=THIRD, release_id=EXPANDED, timestamp="1767355201"),
        ])

        for event in self.events():
            with self.subTest(recording=event.original_report_json["source_payload"]["mbid"]):
                self.assert_unplaced(event)
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_variant_or_incompatible_source_duration_cannot_corroborate(self):
        variant = track(1, "Song", SONG)
        variant["recording"]["disambiguation"] = "live at the venue"
        self.set_source(variant, track(2, "Second", SECOND, length=70_000))
        self.import_scrobbles([
            album_scrobble(recording=STALE, release_id=EXPANDED),
            album_scrobble("Second", recording=STALE, release_id=EXPANDED, timestamp="1767355201"),
        ])

        for event in self.events():
            self.assert_unplaced(event)

    def test_duplicate_source_title_needs_the_complete_standard_program(self):
        self.set_source(track(1, "Song", SONG), track(2, "Unrelated", THIRD),
                        track(3, "Song", mbid(900)))
        self.import_scrobbles([album_scrobble(recording=STALE, release_id=EXPANDED)])

        self.assert_unplaced(self.events()[0])

    def test_wrong_album_title_cannot_borrow_a_matching_position(self):
        self.set_source(track(1, "Song", SONG), track(2, "Second", SECOND))
        self.import_scrobbles([album_scrobble(album="Different", recording=STALE, release_id=EXPANDED)])

        self.assert_unplaced(self.events()[0])

    def test_repeated_standard_title_cannot_establish_a_unique_position(self):
        self.releases[STANDARD] = release(media=[medium(1, track(1, "Song", SONG), track(2, "Song", SECOND))])
        self.set_source(track(1, "Song", SONG), track(2, "Song", SECOND))
        self.import_scrobbles([album_scrobble(recording=STALE, release_id=EXPANDED)])

        self.assert_unplaced(self.events()[0])

    def test_missing_source_release_or_source_track_cannot_corroborate(self):
        self.set_source(track(1, "Other song", SONG), track(2, "Second", SECOND))
        self.import_scrobbles([
            album_scrobble(recording=STALE),
            album_scrobble(recording=STALE, release_id=EXPANDED, timestamp="1767355201"),
        ])

        no_release, no_track = self.events()
        self.assert_unplaced(no_release, reason="album_track_not_corroborated")
        self.assert_unplaced(no_track)

    def test_personal_mapping_prevents_lastfm_position_fallback(self):
        self.set_source(track(1, "Song", SONG), track(2, "Second", SECOND))
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([
                album_scrobble(recording=STALE, release_id=EXPANDED),
                album_scrobble(release_id=EXPANDED, timestamp="1767355201"),
            ])
        event = self.events()[0]
        with self.sessions() as session, listening_write(session):
            RecordingMappingRepository(session).record_manual(
                event.user_id, event.submitted_id, recording_mbid=THIRD, now_us=self.now,
            )

        self.scheduled()

        for event in self.events():
            self.assert_unplaced(event)
        self.assertEqual(self.events()[1].resolution_json["recording_basis"], "personal")

    def test_spotify_with_a_verified_release_and_stale_recording_stays_unplaced(self):
        self.set_source(track(1, "Song", SONG), track(2, "Second", SECOND))
        self.connect()
        play = poll_play("Song")
        play["track"]["album"] = {"id": "fixturealbum", "name": "Record", "artists": [{"name": "Artist"}]}
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": EXPANDED}},
        ])
        parse_spotify = spotify.parse_recent_play

        def add_musicbrainz_recording(raw, **kwargs):
            candidate = parse_spotify(raw, **kwargs)
            candidate.supplied_ids["musicbrainz"] = {"recording_mbid": STALE}
            return candidate

        with (
            patch.object(spotify, "create_user_spotify_client") as factory,
            patch.object(spotify, "parse_recent_play", side_effect=add_musicbrainz_recording),
        ):
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            self.scheduled()

        event = self.events()[0]
        self.assertEqual(event.resolution_json["verified_release_mbid"], EXPANDED)
        self.assert_unplaced(event)
