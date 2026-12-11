"""Cover the ListenBrainz wire boundary and original evidence in isolation."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time
import unittest
from unittest.mock import Mock, patch

import requests

from backend.app.clients import listenbrainz, listenbrainz_rate
from backend.app.services.listening.adapters.listenbrainz import parse_history_play
from backend.app.services.listening.plays import AcceptedPlay, SECOND_US, SkipReason, validate_play
from tests.listenbrainz_fixture import START, history_play, mbid


def _pacing_probe(queue):
    try:
        with listenbrainz_rate.request_slot("history", monotonic() + 3):
            queue.put(None)
    except listenbrainz_rate.ListenBrainzRateLimited as exc:
        queue.put(exc.retry_at)


class ListenBrainzClientTests(unittest.TestCase):
    @staticmethod
    def response(body, *, status=200, headers=None):
        result = Mock(status_code=status, headers=headers or {})
        result.json.return_value = body
        return result

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = patch.dict("os.environ", {"DATA_DIR": folder.name})
        settings.start()
        self.addCleanup(settings.stop)
        self.rate_file = Path(folder.name) / ".listenbrainz-rate"

    def test_validity_and_request_header_separation(self):
        @contextmanager
        def unpaced(*_args):
            yield Mock()

        history = self.response({"payload": {"user_id": "A User+/Fan", "count": 0, "listens": []}})
        with (
            patch.object(listenbrainz, "request_slot", side_effect=unpaced) as slot,
            patch.object(listenbrainz.requests, "get", side_effect=[
                self.response({"valid": True, "user_name": "A User+/Fan"}), history, self.response({"valid": False}),
                self.response({"valid": 1, "user_name": "A User+/Fan"}),
            ]) as get,
            patch.object(listenbrainz.requests, "post", return_value=self.response([
                {"index": 0, "artist_name_arg": "Artist", "recording_name_arg": "Song", "release_name_arg": None},
            ])) as post,
            patch.dict("os.environ", {"ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN": "application-lookup-token"}),
        ):
            username = listenbrainz.validate_token("proof-only-secret")
            self.assertEqual(username, "A User+/Fan")
            self.assertEqual(listenbrainz.fetch_history(username, min_ts=START, deadline=monotonic() + 7), [])
            self.assertEqual(listenbrainz.lookup_recordings([listenbrainz.RecordingQuery("Artist", "Song", None)]), {})
            with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "invalid_token"):
                listenbrainz.validate_token("proof-only-secret")
            with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "invalid_response"):
                listenbrainz.validate_token("proof-only-secret")

        proof, reads = get.call_args_list[:2]
        self.assertTrue(proof.args[0].endswith("/validate-token"))
        self.assertEqual(proof.kwargs["headers"]["Authorization"], "Token proof-only-secret")
        self.assertNotIn("proof-only-secret", repr(proof.kwargs["params"]))
        self.assertFalse(proof.kwargs["allow_redirects"])
        self.assertTrue(reads.args[0].endswith("/user/A%20User%2B%2FFan/listens"))
        self.assertEqual(reads.kwargs["params"], {"min_ts": START, "count": 1_000})
        self.assertNotIn("Authorization", reads.kwargs["headers"])
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Token application-lookup-token")
        self.assertEqual([call.args[0] for call in slot.call_args_list],
                         ["validate_token", "history", "recording_lookup", "validate_token", "validate_token"])
        self.assertIn("User-Agent", reads.kwargs["headers"])

    def test_history_retries_transient_failure_and_validates_envelope(self):
        valid = self.response({"payload": {"user_id": "fixture", "count": 0, "listens": []}})
        with (
            patch.object(listenbrainz.requests, "get", side_effect=[
                requests.Timeout("untrusted and private"), valid,
                self.response({"payload": {"user_id": "other", "count": 0, "listens": []}}),
                self.response({}, status=404),
            ]) as get,
            patch.object(listenbrainz_rate, "MIN_REQUEST_INTERVAL", 0),
            patch.object(listenbrainz, "sleep"),
        ):
            self.assertEqual(listenbrainz.fetch_history("fixture", min_ts=START, deadline=monotonic() + 7), [])
            with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "invalid_response"):
                listenbrainz.fetch_history("fixture", min_ts=START, deadline=monotonic() + 7)
            with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "account_not_found"):
                listenbrainz.fetch_history("fixture", min_ts=START, deadline=monotonic() + 7)
        self.assertEqual(get.call_count, 4)

    def test_429_persists_shared_cooldown_without_another_attempt(self):
        retry = self.response({}, status=429, headers={"X-RateLimit-Reset-In": "30", "Retry-After": "45"})
        with patch.object(listenbrainz.requests, "get", return_value=retry) as get:
            with self.assertRaises(listenbrainz.ListenBrainzError) as first:
                listenbrainz.fetch_history("fixture", min_ts=START, deadline=monotonic() + 7)
            with self.assertRaises(listenbrainz.ListenBrainzError) as second:
                listenbrainz.validate_token("proof-only-secret")
        self.assertEqual(first.exception.code, "rate_limited")
        self.assertGreater(first.exception.retry_at, time() + 40)
        self.assertEqual(second.exception.retry_at, first.exception.retry_at)
        self.assertFalse(first.exception.local_deferral)
        self.assertTrue(second.exception.local_deferral)
        self.assertEqual(get.call_count, 1)
        self.assertNotIn("proof-only-secret", self.rate_file.read_text())

    def test_pacing_deferral_after_a_failed_attempt_is_an_acquisition_failure(self):
        with (
            patch.object(listenbrainz, "request_slot", side_effect=[
                nullcontext(Mock()), listenbrainz_rate.ListenBrainzRateLimited(time() + 30),
            ]),
            patch.object(listenbrainz, "sleep"),
            patch.object(listenbrainz.requests, "get", side_effect=requests.Timeout("protected")) as get,
            self.assertRaises(listenbrainz.ListenBrainzError) as error,
        ):
            listenbrainz.fetch_history("fixture", min_ts=START, deadline=monotonic() + 7)
        self.assertEqual(error.exception.code, "rate_limited")
        self.assertFalse(error.exception.local_deferral)
        self.assertNotIn("protected", str(error.exception))
        get.assert_called_once()

    def test_last_quota_response_sets_cooldown_for_another_process(self):
        response = self.response({"valid": True, "user_name": "fixture"}, headers={
            "X-RateLimit-Remaining": "0", "X-RateLimit-Reset-In": "30",
        })
        with patch.object(listenbrainz.requests, "get", return_value=response):
            self.assertEqual(listenbrainz.validate_token("fixture-proof"), "fixture")
        ctx = get_context("spawn")
        queue = ctx.Queue()
        process = ctx.Process(target=_pacing_probe, args=(queue,))
        process.start()
        try:
            self.assertGreater(queue.get(timeout=7), time() + 20)
        finally:
            process.join(3)
            if process.is_alive():
                process.terminate()
                process.join()
            queue.close()
        self.assertEqual(process.exitcode, 0)

    def test_shared_request_starts_are_one_second_apart(self):
        clock = [START]

        def advance(delay):
            clock[0] += delay

        with (
            patch.object(listenbrainz_rate, "time", side_effect=lambda: clock[0]),
            patch.object(listenbrainz_rate, "sleep", side_effect=advance) as sleep,
        ):
            with listenbrainz_rate.request_slot("validate_token", monotonic() + 7):
                pass
            with listenbrainz_rate.request_slot("history", monotonic() + 7):
                pass
        sleep.assert_called_once_with(1.0)
        self.assertEqual(float(self.rate_file.read_text()), START + 2)

    def test_rate_reset_absolute_and_http_date_fallbacks(self):
        now = START
        retry_date = datetime.fromtimestamp(now + 50, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(listenbrainz_rate.response_cooldown({
            "X-RateLimit-Reset": str(now + 40), "Retry-After": retry_date,
        }, 429, now), now + 50)


class ListenBrainzAdapterTests(unittest.TestCase):
    @staticmethod
    def parse(row):
        return parse_history_play(row, account_key="fixture", active_from_s=START)

    def test_native_projection_and_returned_mapping_keep_separate_provenance(self):
        supplied = mbid(1)
        inferred = {"recording_mbid": mbid(2), "release_mbid": mbid(3)}
        row = history_play(
            START, track_id="TrackABC", position=2, mapping=inferred,
            spotify_album_id="http://open.spotify.com/album/AlbumABC?si=fixture",
            release_artist_name="Album Artist", recording_mbid=supplied,
        )
        row["recording_msid"] = mbid(4)
        event = validate_play(self.parse(row), START * SECOND_US)
        self.assertIsInstance(event, AcceptedPlay)
        self.assertEqual(event.original.listened_at_us, START * SECOND_US)
        self.assertEqual((event.original.precision, event.original.time_semantics), ("second", "unspecified"))
        self.assertEqual((event.track_number, event.duration_ms), ("2", 60_000))
        self.assertEqual(event.report["supplied_ids"], {
            "spotify": {"track_id": "TrackABC", "track_uri": "spotify:track:TrackABC", "album_id": "AlbumABC"},
            "musicbrainz": {"recording_mbid": supplied}, "listenbrainz": {"recording_msid": mbid(4)},
        })
        self.assertEqual(event.report["source_metadata"]["release_artist"], "Album Artist")
        self.assertEqual(event.report["source_metadata"]["listenbrainz_inferred_mbid_mapping"], inferred)
        self.assertNotIn("played_ms", event.report["source_metadata"])
        self.assertNotIn("mbid_mapping", event.report["source_payload"]["track_metadata"])
        self.assertNotIn("inserted_at", event.report["source_payload"])

    def test_origin_and_timestamp_boundaries_and_missing_fields(self):
        for service in (None, "youtube.com", "open.spotify.com", "Spotify"):
            row = history_play(START, track_id="TrackABC", music_service=service)
            self.assertEqual(self.parse(row).reason, SkipReason.SOURCE_FILTERED)
        self.assertEqual(self.parse(history_play(START - 1)).reason, SkipReason.BEFORE_ACTIVATION)
        self.assertEqual(self.parse({"playing_now": True}).reason, SkipReason.NOW_PLAYING)
        for bad in (None, "1800000000", True, 1):
            self.assertEqual(self.parse(history_play(bad)).reason, SkipReason.INVALID)
        missing_album = validate_play(self.parse(history_play(START, album=None)), START * SECOND_US)
        self.assertIsInstance(missing_album, AcceptedPlay)
        self.assertIsNone(missing_album.release_name)
        self.assertEqual(validate_play(self.parse(history_play(START, None)), START * SECOND_US).reason, SkipReason.INVALID)

    def test_repeats_change_playback_key_and_inferred_metadata_does_not(self):
        first = self.parse(history_play(START, track_id="Fixture"))
        mapped = self.parse(history_play(START, track_id="Fixture", mapping={"recording_mbid": mbid(1)}))
        later = self.parse(history_play(START + 1, track_id="Fixture"))
        self.assertEqual(first.original, mapped.original)
        self.assertNotEqual(first.original.replay_key, later.original.replay_key)
