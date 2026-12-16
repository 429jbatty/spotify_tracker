"""Exercise the split scheduler with real durable plays and offline providers."""

from contextlib import nullcontext
from unittest.mock import patch

from backend.app.jobs import match_plays, track_all_users
from backend.app.services.imports import entrypoints as imports
from backend.app.services.tracking import entrypoints, spotify
from tests.test_listening_ingestion import poll_play
from tests.test_listening_resolution import ListeningResolutionFixture, album_scrobble
from tests.test_operation_observability import events, finished


class MatchingJobTests(ListeningResolutionFixture):
    def setUp(self):
        super().setUp()
        for module in (match_plays, track_all_users):
            patch.object(module, "configure_logging").start()
        for module in (match_plays, entrypoints):
            patch.object(module, "job_session_factory", return_value=nullcontext(self.sessions)).start()

    def test_poll_only_commits_before_independent_matcher_and_never_claims_matcher_health(self):
        self.connect()
        play = poll_play("Song")
        play["track"]["album"] = {"name": "Record", "artists": [{"name": "Artist"}]}
        with patch.object(spotify, "create_user_spotify_client") as factory, events() as logs:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            track_all_users.main(["--poll-only"])
            self.assertEqual(self.events()[0].resolution_status, "pending")
            self.assertFalse(finished(logs, "metadata_resolution"))
            self.assertFalse(any(row["event"] == "listening_backlog_snapshot" for row in logs))
            match_plays.main()
            self.assertEqual(self.events()[0].resolution_status, "resolved")
            match_plays.main()
            self.assertEqual(factory.return_value.fetch_recent_plays.call_count, 1)
        runs = finished(logs, "metadata_resolution")
        self.assertEqual([run["outcome"] for run in runs], ["succeeded", "no_work"])
        self.assertTrue(all(run["trigger"] == "scheduled" for run in runs))
        self.assertEqual(sum(row["event"] == "listening_backlog_snapshot" for row in logs), 2)

    def test_matcher_needs_no_connections_and_shares_one_pass_across_profiles(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble("Song", timestamp=str(1767355200 + i)) for i in range(105)])
            self.import_scrobbles([album_scrobble("Second")], profile=self.owned(2))
        match_plays.main()
        resolved = [event for event in self.events() if event.resolution_status == "resolved"]
        self.assertEqual(len(resolved), 100)
        self.assertEqual({event.user_id for event in resolved}, {1, 2})

    def test_failed_matcher_exits_unsuccessfully_and_still_measures_backlog(self):
        with patch.object(match_plays, "resolve_due_events", side_effect=RuntimeError("fixture")), events() as logs:
            with self.assertRaises(RuntimeError):
                match_plays.main()
        self.assertEqual(finished(logs, "metadata_resolution")[0]["outcome"], "failed")
        self.assertEqual(logs[-1]["event"], "listening_backlog_snapshot")
