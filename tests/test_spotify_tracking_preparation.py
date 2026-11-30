from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, call, patch

from structlog.contextvars import bound_contextvars

from backend.app.database.repositories.spotify_tracking_records import (
    CheckpointAccount, TrackingGuard, TrackingSnapshot,
)
from backend.app.services.spotify_tracking import preparation


NOW = datetime(2026, 4, 19, 10, tzinfo=timezone.utc)
CURSOR = "2026-04-19T09:00:00Z"


def snapshot(*, recorded=True, cursor=CURSOR, partials=None):
    return TrackingSnapshot(
        TrackingGuard(1, "profile-id", "listener", None, True, True, True, None, "generation"),
        "fixture-token", CheckpointAccount(recorded, None), cursor, partials or {}, {}, (),
    )


def play(album_id, track_id, played_at):
    return {
        "album_id": album_id, "track_spid": track_id, "played_at": played_at,
        "album_name": album_id, "artist": "Artist",
    }


def partial(last_played):
    return {
        "album_name": "Record", "artist": "Artist", "total_tracks": 4,
        "played_tracks": ["old-track"], "first_played": last_played, "last_played": last_played,
    }


class TrackingPreparationTests(unittest.TestCase):
    def test_fetches_each_missing_album_once_in_play_order_after_expiry(self):
        started = NOW - timedelta(seconds=1)
        expired = (started - timedelta(hours=48)).isoformat()
        survives = (NOW - timedelta(hours=48)).isoformat()
        saved = snapshot(partials={"expired": partial(expired), "survives": partial(survives)})
        before = deepcopy(saved)
        spotify = Mock()
        spotify.fetch_album_facts.side_effect = [
            {"album_type": "single", "total_tracks": 1},
            {"album_type": "album", "total_tracks": 4},
            {"album_type": "album", "total_tracks": 4},
        ]

        with bound_contextvars(sync_phase=None), patch.object(preparation, "datetime") as clock:
            clock.now.return_value = started

            def fetch(_cursor):
                clock.now.return_value = NOW
                return [
                    play("expired", "new-track", "2026-04-19T09:05:00Z"),
                    play("single", "another-single", "2026-04-19T09:04:00Z"),
                    play("new", "new-album-track", "2026-04-19T09:03:00Z"),
                    play("expired", "new-track", "2026-04-19T09:02:00Z"),
                    play("survives", "another-track", "2026-04-19T09:01:30Z"),
                    play("single", "single-track", "2026-04-19T09:01:00Z"),
                ]

            spotify.fetch_recent_tracks.side_effect = fetch
            prepared = preparation.prepare_tracking(saved, spotify)

        self.assertEqual(spotify.fetch_album_facts.call_args_list, [call("single"), call("expired"), call("new")])
        spotify.fetch_recent_tracks.assert_called_once_with(CURSOR)
        self.assertEqual(prepared.tracks_fetched, 6)
        self.assertEqual(prepared.cursor, "2026-04-19T09:05:00Z")
        self.assertEqual(set(prepared.partials), {"expired", "survives", "new"})
        self.assertEqual(prepared.partials["expired"]["first_played"], "2026-04-19T09:02:00Z")
        self.assertEqual(prepared.partials["expired"]["last_played"], "2026-04-19T09:05:00Z")
        self.assertEqual(prepared.partials["expired"]["played_tracks"], ["new-track"])
        self.assertEqual(prepared.partials["survives"]["played_tracks"], ["old-track", "another-track"])
        self.assertEqual(prepared.completions, [])
        self.assertEqual(saved, before)

    def test_baseline_uses_the_time_before_an_empty_fetch(self):
        saved = snapshot(recorded=False, cursor=None, partials={"unattributed": partial(CURSOR)})
        spotify = Mock()

        with bound_contextvars(sync_phase=None), patch.object(preparation, "datetime") as clock:
            clock.now.return_value = NOW

            def fetch(_cursor):
                clock.now.return_value = NOW + timedelta(seconds=1)
                return []

            spotify.fetch_recent_tracks.side_effect = fetch
            prepared = preparation.prepare_tracking(saved, spotify)

        self.assertEqual(prepared.cursor, NOW.isoformat())
        self.assertEqual((prepared.tracks_fetched, prepared.partials, prepared.completions), (0, {}, []))
        spotify.fetch_recent_tracks.assert_called_once_with(None)
        spotify.fetch_album_facts.assert_not_called()


if __name__ == "__main__":
    unittest.main()
