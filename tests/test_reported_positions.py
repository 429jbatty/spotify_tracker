"""Secondary position evidence stays local to one corroborated album."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from backend.app.database.models.listening import RecordingAutoMapping
from backend.app.services.metadata.reference import SongEvidence, reference_from_release, standard_position
from backend.app.services.tracking import spotify
from tests.test_listening_ingestion import poll_play
from tests.test_listening_resolution import (
    EXPANDED, SECOND, SONG, STANDARD, THIRD, ListeningResolutionFixture, medium, release, track,
)


def edition(*rows, release_id=STANDARD):
    return reference_from_release(release(release_id, media=[medium(1, *rows)]))


def duet(number, title, recording, join=" & "):
    row = track(number, title, recording)
    row["artist-credit"] = [{"name": "Artist"}, join, {"name": "Guest"}]
    return row


class ReportedPositionTests(TestCase):
    def setUp(self):
        self.source = edition(duet(1, "Song", SONG), release_id=EXPANDED)
        self.ref = edition(track(1, "Other", SECOND), track(2, "Song", SONG))
        self.play = SongEvidence("Song (feat. Guest)", "Artist, Guest", 60000, (1, 1))

    def match(self, play, *, source=None, ref=None, verified=True, title="Record"):
        return standard_position(play, ref or self.ref, source or self.source, album_artist="Artist",
                                 verified_same_group=verified, album_title=title)[0]

    def test_guest_requires_reconciled_credit_then_follows_recording_across_slots(self):
        match = self.match(self.play)
        self.assertEqual((match.position, match.recording_mbid, match.basis), ((1, 2), SONG, "featured_credit"))
        for fields in [
            dict(title="Song (feat. Stranger)"), dict(artist="Artist, Stranger"),
            dict(title="Song (Remix) (feat. Guest)"), dict(duration_ms=None), dict(duration_ms=63001),
            dict(reported_position=None), dict(reported_position=(1, 2)), dict(recording_mbid=THIRD),
        ]:
            with self.subTest(fields=fields):
                self.assertIsNone(self.match(replace(self.play, **fields)))
        self.assertIsNone(self.match(self.play, verified=False))
        self.assertIsNone(self.match(self.play, ref=edition(track(1, "Song", SECOND))))
        self.assertIsNone(self.match(self.play, ref=edition(track(1, "Song", SONG), track(2, "Song", SONG))))
        self.assertIsNone(self.match(self.play, ref=edition(track(1, "Song / Other", SONG))))

    def test_remaster_does_not_strip_a_performance_or_edit(self):
        for title in ("Song - 2014 Remaster", "Song - Remastered 2011"):
            self.assertEqual(self.match(replace(self.play, title=title)).basis, "remaster_suffix")
        for title in ("Song - Remixed", "Song - Radio Edit - Remaster", "Song (Acoustic) - Remaster"):
            self.assertIsNone(self.match(replace(self.play, title=title)))

    def test_concert_label_needs_the_same_venue_on_the_album_and_recording(self):
        play = replace(self.play, title="Song - Live at Town Hall", artist="Artist")
        row = track(1, "Song", SONG)
        for venue, album, matches in [
            ("live, Town Hall", "Live at Town Hall", True),
            ("live, Town Hall", "Live at Another Venue", False),
            ("live, Another Venue", "Live at Town Hall", False),
            ("", "Live at Town Hall", False),
        ]:
            row["recording"]["disambiguation"] = venue
            self.assertEqual(bool(self.match(play, source=edition(row), title=album)), matches)

    def test_joint_credit_must_recur_and_cannot_override_a_guest(self):
        play = replace(self.play, title="Song")
        solo = track(1, "Song", SONG)
        other = duet(2, "Other", SECOND)
        third = duet(3, "Third", THIRD)
        self.assertIsNone(self.match(play, source=edition(solo, other)))
        source = edition(solo, other, third)
        self.assertEqual(self.match(play, source=source).basis, "shared_album_credit")
        self.assertIsNone(self.match(replace(play, artist="Artist, Stranger"), source=source))
        lead = replace(play, artist="Artist")
        self.assertIsNone(self.match(lead, source=edition(duet(1, "Song", SONG, " feat. "), other, third)))
        self.assertEqual(self.match(lead, source=edition(duet(1, "Song", SONG), other)).basis,
                         "shared_album_credit")

    def test_full_length_requires_unambiguous_duration_and_credit(self):
        play = replace(self.play, title="Song", artist="Artist")
        ref = edition(track(1, "Song (full length)", SONG))
        for fields in [dict(duration_ms=61001), dict(reported_position=None), dict(artist="Other"),
                       dict(recording_mbid=SECOND), dict(title="Song (Edit)")]:
            self.assertEqual(standard_position(replace(play, **fields), ref, None, album_artist="Artist"),
                             (None, False))
        duplicate = edition(track(1, "Song (full length)", SONG), track(2, "Song (full length)", THIRD))
        self.assertEqual(standard_position(play, duplicate, None, album_artist="Artist"), (None, False))
        ambiguous = edition(track(1, "Song (full length)", SONG), track(2, "Song", SECOND), track(3, "Song", THIRD))
        self.assertEqual(standard_position(play, ambiguous, None, album_artist="Artist"), (None, False))


class LocalPositionTests(ListeningResolutionFixture):
    def test_text_lookup_does_not_promote_full_length_credit_to_shared_mapping(self):
        self.connect()
        self.releases[STANDARD] = release(media=[medium(1, track(1, "Song (full length)", SONG),
                                                      track(2, "Song", SECOND, length=42000))])
        play = poll_play("Song")
        play["track"].update(album={"id": "fixturealbum", "name": "Record", "artists": [{"name": "Artist"}]},
                             disc_number=1, track_number=1)
        with patch.object(spotify, "create_user_spotify_client") as factory:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            self.scheduled()
        evidence = self.events()[0].resolution_json
        self.assertEqual(evidence["album_basis"], "album_text")
        self.assertEqual(evidence["matched_position"], [1, 1])
        self.assertEqual(evidence["position_basis"], "full_length")
        self.assertEqual(self.count(RecordingAutoMapping), 0)
