from copy import deepcopy
from datetime import datetime, timezone
import unittest

from backend.app.database.repositories.spotify_tracking_records import TrackingCompletion
from backend.app.services.spotify_tracking.completion import active_partials, calculate_progress


class TrackingCompletionTests(unittest.TestCase):
    def test_stale_cutoff_is_inclusive_and_compares_instants(self):
        partials = {
            "before": {"last_played": "2026-04-17T09:59:59.999999Z"},
            "at-cutoff": {"last_played": "2026-04-17T11:00:00+01:00"},
            "after": {"last_played": "2026-04-17T10:00:01"},
        }
        before = deepcopy(partials)
        self.assertEqual(
            set(active_partials(partials, now=datetime(2026, 4, 19, 10, tzinfo=timezone.utc))),
            {"at-cutoff", "after"},
        )
        self.assertEqual(partials, before)

    def test_completion_uses_distinct_tracks_and_the_last_play_in_the_batch(self):
        first = "2026-04-19T10:00:00Z"
        second = "2026-04-19T10:05:00Z"
        last = "2026-04-19T10:10:00Z"
        active = {
            "record": {
                "album_name": "Record", "artist": "Artist", "total_tracks": 2,
                "played_tracks": ["one"], "first_played": first, "last_played": first,
            }
        }
        before = deepcopy(active)
        record = {"album_id": "record", "album_name": "Record", "artist": "Artist"}
        plays = [
            {**record, "track_spid": "two", "played_at": second},
            {**record, "track_spid": "one", "played_at": last},
        ]

        progress, completed = calculate_progress(active, plays, {}, threshold=1)

        self.assertEqual(progress, {})
        self.assertEqual(completed, [TrackingCompletion("record", "Artist", "Record", last)])
        self.assertEqual(active, before)

    def test_repeated_ids_in_restored_progress_do_not_meet_the_threshold(self):
        partials = {"record": {"total_tracks": 2, "played_tracks": ["one", "one"]}}
        remaining, completed = calculate_progress(partials, [], {}, threshold=1)
        self.assertEqual(remaining, partials)
        self.assertEqual(completed, [])


if __name__ == "__main__":
    unittest.main()
