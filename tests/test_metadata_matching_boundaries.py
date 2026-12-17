"""Validate public metadata client responses and MusicBrainz tracklist projection."""

from contextlib import nullcontext
import os
import unittest
from unittest.mock import Mock, patch

import requests

from backend.app.clients import listenbrainz as lb, musicbrainz as mb
from backend.app.services.metadata.recording_lookup import upstream_recordings
from backend.app.services.metadata.reference import Reference, SongEvidence, match_position, reference_from_release, standard_position
from tests.test_listening_resolution import EXPANDED, SONG, SECOND, STANDARD, THIRD, medium, release, track


class MetadataClientTests(unittest.TestCase):
    def test_xml_count_distinguishes_complete_and_truncated_results(self):
        def response(count):
            content = f'<metadata xmlns="http://musicbrainz.org/ns/mmd-2.0#"><release-group-list count="{count}"/></metadata>'
            return Mock(status_code=200, content=content.encode())
        with patch.object(mb, "_rate_limited_request"), patch.object(mb.requests, "get") as get:
            get.side_effect = [response(8), response(0), Mock(status_code=503, headers={})]
            self.assertEqual(mb.find_album_groups("Artist", "Record"), mb.Page((), False, 8))
            self.assertEqual(mb.find_album_groups("Artist", "Record"), mb.Page((), True, 0))
            with self.assertRaises(mb.MetadataUnavailable):
                mb.find_album_groups("Artist", "Record")
        args, kwargs = get.call_args
        self.assertEqual(args, ("https://musicbrainz.org/ws/2/release-group",))
        self.assertEqual(kwargs["params"]["query"], 'releasegroup:"Record" AND artist:"Artist"')
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(get.call_count, 3)

    def test_malformed_positive_search_rows_cannot_be_cached_as_misses(self):
        with patch.object(mb, "_listening_request") as request:
            for entity, lookup in (("recording", mb.find_recordings), ("release-group", mb.find_album_groups)):
                request.return_value = {f"{entity}-count": 1, f"{entity}-list": [{}]}
                with self.subTest(entity=entity), self.assertRaises(mb.MetadataUnavailable):
                    lookup("Artist", "Record")

    def test_spotify_album_url_requires_actual_bounded_relationships(self):
        url = "https://open.spotify.com/album/Fixture"
        relation = {"target-type": "release", "release": {"id": STANDARD}}
        success = Mock(status_code=200)
        success.json.return_value = {"resource": url, "relations": [relation] * 9}
        bad = Mock(status_code=200)
        bad.json.return_value = {"resource": f"{url}wrong", "relations": [relation]}
        with patch.object(mb, "_rate_limited_request"), patch.object(mb.requests, "get") as get:
            get.side_effect = [success, bad, Mock(status_code=404), requests.Timeout("private music data")]
            result = mb.spotify_album_links(url)
            self.assertEqual(result.items, (relation,) * 8)
            self.assertFalse(result.complete)
            with self.assertRaises(mb.MetadataUnavailable):
                mb.spotify_album_links(url)
            self.assertEqual(mb.spotify_album_links(url), mb.Page((), True))
            with self.assertRaisesRegex(mb.MetadataUnavailable, "response unavailable"):
                mb.spotify_album_links(url)

    def test_recording_batch_associates_echoed_fields_and_ignores_inconclusive_misses(self):
        first = lb.RecordingQuery("Artist", "Song", "Record")
        second = lb.RecordingQuery("Other", "Second", None)
        hit = {"index": 0, "artist_name_arg": first.artist, "recording_name_arg": first.title,
               "release_name_arg": first.release, "recording_mbid": SONG,
               "artist_credit_name": first.artist, "recording_name": first.title}
        empty = {"index": 1, "artist_name_arg": second.artist, "recording_name_arg": second.title,
                 "release_name_arg": None}
        response = Mock(status_code=200, headers={})
        response.json.side_effect = [[empty, hit], [hit], [hit, hit], [empty, {**hit, "artist_name_arg": "Wrong"}]]
        with patch.dict(os.environ, {"ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN": "fixture"}), patch.object(lb, "request_slot", return_value=nullcontext(Mock())):
            with patch.object(lb.requests, "post", return_value=response) as post:
                self.assertEqual(lb.lookup_recordings([first, second]), {first: (hit, "exact_match")})
                self.assertEqual(post.call_args.kwargs["json"], {"recordings": [first.payload(), second.payload()]})
                self.assertFalse(post.call_args.kwargs["allow_redirects"])
                for _ in range(3):
                    with self.assertRaises(mb.MetadataUnavailable):
                        lb.lookup_recordings([first, second])

    def test_cleaned_recording_keys_do_not_share_a_batch(self):
        first = lb.RecordingQuery("Ab", "C", "DE")
        colliding_artist_title = lb.RecordingQuery("A", "Bc", "Other")
        colliding_release_key = lb.RecordingQuery("A", "BcD", "E")
        remaining = lb.RecordingQuery("Artist", "Song", None)
        with patch.object(lb, "lookup_recordings", return_value={}) as lookup:
            self.assertEqual(upstream_recordings([first, colliding_artist_title, colliding_release_key, remaining]), {})
        lookup.assert_called_once_with((first, remaining))

    def test_optional_recording_token_absence_requires_no_request(self):
        with patch.dict(os.environ, {"ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN": ""}), patch.object(lb.requests, "post") as post:
            self.assertEqual(lb.lookup_recordings([lb.RecordingQuery("Artist", "Song", None)]), {})
        post.assert_not_called()


class ReferenceProjectionTests(unittest.TestCase):
    def test_data_only_medium_preserves_real_audio_disc_positions(self):
        source = release(media=[
            medium(1, track(1, "Song", SONG)),
            {"position": "2", "format": "DVD", "track-count": 0, "data-track-list": [{"title": "Video"}]},
            medium(3, track(1, "Second", SECOND)),
        ])
        reference = reference_from_release(source)
        self.assertEqual([disc["position"] for disc in reference.tracklist["media"]], [1, 3])
        self.assertIsNone(reference_from_release({**source, "medium-count": 4}))

    def test_duration_and_ordered_artist_credits_disambiguate_title_positions(self):
        duet = track(1, "Song", SONG, length=60_000)
        duet["artist-credit"] = [{"name": "Artist"}, " feat. ", {"name": "Guest"}]
        same_title = {**duet, "position": "2", "length": "90000", "recording": {"id": SECOND}}
        reference = reference_from_release(release(media=[medium(1, duet, same_title)]))
        song = SongEvidence("Song", "Artist, Guest", 90_000, (1, 1))
        match = match_position(song, reference, album_artist="Artist")
        self.assertEqual((match.position, match.method, match.recording_mbid), ((1, 2), "title", SECOND))
        self.assertIsNone(match_position(SongEvidence("Song", "Other", 90_000, None), reference, album_artist="Artist"))
        self.assertIsNone(match_position(SongEvidence("Song", "Artist, Guest", None, None), reference, album_artist="Artist"))


    def test_shifted_or_incorrect_source_position_requires_song_evidence(self):
        reference = reference_from_release(release())
        source = reference_from_release(release(EXPANDED, media=[
            medium(1, track(1, "Third", THIRD), track(2, "Second", SECOND), track(3, "Song", SONG)),
        ]))
        for reported_position in [(1, 2), (1, 3)]:
            with self.subTest(reported_position=reported_position):
                match, bonus = standard_position(
                    SongEvidence("Song", "Artist", 60_000, reported_position),
                    reference, source, album_artist="Artist",
                )
                self.assertEqual((match.position, match.recording_mbid), ((1, 1), SONG))
                self.assertFalse(bonus)
        self.assertEqual(standard_position(
            SongEvidence("Unrelated", "Artist", 60_000, (1, 2)), reference, source, album_artist="Artist",
        ), (None, False))

    def test_electric_relaxation_on_a_previously_pinned_vinyl_reference(self):
        # Project the relevant track from each captured Midnight Marauders edition.
        artist, title = "A Tribe Called Quest", "Electric Relaxation"
        source_recording = "b569357e-7aa3-46ff-9318-cbc4a3a0b691"
        vinyl_recording = "23733c55-a2a1-478f-952c-177b3d54b6ee"

        def position(release_id, disc, number, recording, duration_ms):
            item = {"position": number, "title": title, "artist": artist,
                    "recording_mbid": recording, "recording_title": title,
                    "recording_disambiguation": "", "duration_ms": duration_ms}
            return Reference.saved(release_id, {"media": [{"position": disc, "tracks": [item]}]})

        source = position("86161831-18e0-4a23-8b10-67b7ef26486e", 1, 8, source_recording, 243000)
        vinyl = position("122cca36-a80d-47a7-9bfc-b4d395d86345", 2, 1, vinyl_recording, 244000)
        match, bonus = standard_position(SongEvidence(title, artist, 243000, (1, 8), source_recording),
                                         vinyl, source, album_artist=artist, verified_same_group=True)
        self.assertFalse(bonus)
        self.assertEqual((match.position, match.source_recording_mbid, match.recording_mbid, match.cross_release),
                         ((2, 1), source_recording, vinyl_recording, True))

    def test_cross_release_requires_unique_verified_catalog_correspondence(self):
        source_track = track(1, "Clean", SONG, length=60_000)
        target_track = track(1, "Clean", SECOND, length=61_000)
        source = reference_from_release(release(EXPANDED, media=[medium(1, source_track)]))
        reference = reference_from_release(release(media=[medium(1, target_track)]))
        song = SongEvidence("Clean", "Artist", 60_000, (1, 1), SONG)
        match, bonus = standard_position(song, reference, source, album_artist="Artist", verified_same_group=True)
        self.assertEqual((match.position, match.recording_mbid, match.source_recording_mbid, match.cross_release),
                         ((1, 1), SECOND, SONG, True))
        self.assertFalse(bonus)
        self.assertEqual(standard_position(song, reference, source, album_artist="Artist"), (None, False))

        for mutation in ("missing", "duration", "variant", "duplicate_source", "duplicate_reference", "medley", "named_mixes", "hidden_medley", "unknown_source_competitor", "unknown_reference_competitor", "rerecorded", "edited", "edit_then_remaster"):
            with self.subTest(mutation=mutation):
                import copy
                left, right = copy.deepcopy(source_track), copy.deepcopy(target_track)
                lefts, rights = [left], [right]
                if mutation == "missing":
                    del right["length"]
                elif mutation == "duration":
                    right["length"] = "90000"
                elif mutation == "variant":
                    right["recording"]["disambiguation"] = "clean version"
                elif mutation == "duplicate_source":
                    lefts.append({**copy.deepcopy(left), "position": "2", "recording": {"id": THIRD, "title": "Clean"}})
                elif mutation == "duplicate_reference":
                    rights.append({**copy.deepcopy(right), "position": "2", "recording": {"id": THIRD, "title": "Clean"}})
                elif mutation == "unknown_source_competitor":
                    duplicate = {**copy.deepcopy(left), "position": "2", "recording": {"id": THIRD, "title": "Clean"}}
                    del duplicate["length"]
                    lefts.append(duplicate)
                elif mutation == "unknown_reference_competitor":
                    duplicate = {**copy.deepcopy(right), "position": "2", "recording": {"id": THIRD, "title": "Clean"}}
                    del duplicate["length"]
                    rights.append(duplicate)
                elif mutation in ("rerecorded", "edited"):
                    right["recording"]["disambiguation"] = ("re‑recorded" if mutation == "rerecorded" else "edited")
                elif mutation == "edit_then_remaster":
                    right["recording"]["title"] = "Clean (radio edit) (2011 remaster)"
                elif mutation == "named_mixes":
                    left["recording"]["title"] = "Clean (Alice remix)"
                    right["recording"]["title"] = "Clean (Bob remix)"
                elif mutation == "hidden_medley":
                    left["recording"]["title"] = "Clean / Other"
                else:
                    left["title"] = right["title"] = "Clean / Other"
                src = reference_from_release(release(EXPANDED, media=[medium(1, *lefts)]))
                ref = reference_from_release(release(media=[medium(1, *rights)]))
                actual_song = SongEvidence(left["title"], "Artist", 60_000, (1, 1), SONG)
                result, bonus = standard_position(actual_song, ref, src, album_artist="Artist", verified_same_group=True)
                self.assertIsNone(result)
                self.assertFalse(bonus)

    def test_explicit_source_contradiction_cannot_fall_back_to_reference(self):
        source = reference_from_release(release(EXPANDED, media=[medium(1, track(1, "Other", SECOND))]))
        reference = reference_from_release(release())
        self.assertEqual(standard_position(SongEvidence("Song", "Artist", 60_000, (1, 1)), reference,
                                           source, album_artist="Artist", verified_same_group=True), (None, False))

    def test_cross_release_does_not_rescue_duplicate_exact_recording(self):
        source = reference_from_release(release(EXPANDED, media=[medium(1, track(1, "Song", SONG))]))
        reference = reference_from_release(release(media=[medium(1, track(1, "Song", SONG),
                                                                  track(2, "Other", SONG))]))
        match, bonus = standard_position(SongEvidence("Song", "Artist", 60_000, (1, 1), SONG),
                                         reference, source, album_artist="Artist", verified_same_group=True)
        self.assertIsNone(match)
        self.assertFalse(bonus)
