"""Exercise release-tracklist reuse through separate Last.fm resolution passes."""

from unittest.mock import call, patch

from sqlalchemy import select

from backend.app.clients import musicbrainz as mb
from backend.app.database.models.listening import AttemptEvent
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.release_tracklist_cache import get_tracklist, put_tracklist
from backend.app.services.imports import entrypoints as imports
from backend.app.services.listening import resolution
from backend.app.services.metadata import entrypoints as metadata, listening_lookup, refresh
from tests.test_listening_resolution import (
    EXPANDED, OTHER_GROUP, REISSUE, SECOND, SONG, STANDARD, THIRD, ListeningResolutionFixture,
    album_scrobble, mbid, medium, release, track,
)


STALE_RECORDING = mbid(100)
DAY_US = 24 * 60 * 60 * 1_000_000


class LastfmReleaseTracklistReuseTests(ListeningResolutionFixture):
    def setUp(self):
        super().setUp()
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        self.source_release = release(EXPANDED, media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND), track(3, "Bonus", THIRD)),
        ])
        self.source_release["status"] = "Promotion"
        self.releases[EXPANDED] = self.source_release
        self.fetch_release = self.provider["album_release"]
        self.fetch_release.reset_mock()

    def resolve_lastfm(self, *titles, start=1767614400, profile_id=1, album="Record"):
        profile = self.owned(profile_id)
        rows = [
            album_scrobble(title, album=album, recording=STALE_RECORDING, release_id=EXPANDED,
                           timestamp=str(start + 180 * index))
            for index, title in enumerate(titles)
        ]
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles(rows, profile=profile)
        with self.sessions() as session:
            result = resolution.resolve_due_events(session, user_id=profile_id, now_us=self.now)
        self.assertEqual(result.applied, len(titles))
        return self.events()[-len(titles):]

    def assert_resolved(self, events, positions, *, standard=STANDARD):
        for event, position in zip(events, positions, strict=True):
            self.assertEqual(event.resolution_status, "resolved")
            evidence = event.resolution_json
            self.assertEqual(evidence["verified_release_mbid"], EXPANDED)
            self.assertEqual(evidence["reference_release_mbid"], standard)
            self.assertEqual(evidence["matched_position"], [1, position])
            self.assertEqual(evidence["position_basis"], "lastfm_release_track")

    @staticmethod
    def release_metrics(metric):
        return [lookup for lookup in metric.call_args_list if lookup.args[0] == "release_tracklist"]

    def test_later_profile_credits_the_same_positions_from_one_cached_lookup(self):
        with patch.object(listening_lookup, "cache_lookup", wraps=listening_lookup.cache_lookup) as metric:
            first = self.resolve_lastfm("Song", "Second")
        self.fetch_release.assert_called_once_with(EXPANDED)
        self.assertEqual(self.release_metrics(metric), [call("release_tracklist", "miss")])
        self.assert_resolved(first, [1, 2])

        self.fetch_release.reset_mock()
        with patch.object(listening_lookup, "cache_lookup", wraps=listening_lookup.cache_lookup) as metric:
            second = self.resolve_lastfm("Song", "Second", profile_id=2)
        self.fetch_release.assert_not_called()
        self.assertEqual(self.release_metrics(metric), [call("release_tracklist", "hit")])
        self.assert_resolved(second, [1, 2])

        with self.sessions() as session:
            self.assertEqual(list(session.execute(
                select(AttemptEvent.user_id, AttemptEvent.disc_position, AttemptEvent.track_position)
                .where(AttemptEvent.event_id.in_([event.id for event in first + second]))
                .order_by(AttemptEvent.user_id, AttemptEvent.track_position)
            )), [(1, 1, 1), (1, 1, 2), (2, 1, 1), (2, 1, 2)])

    def test_newer_tracklist_invalidates_prepared_position_before_commit(self):
        self.resolve_lastfm("Song")
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble("Second", recording=STALE_RECORDING,
                                                  release_id=EXPANDED, timestamp="1767614580")])
        with self.sessions() as session:
            plans = resolution.prepare_resolution_batch(session, now_us=self.now)
            self.assertEqual([plan.status for plan in plans], ["resolved"])
            with listening_write(session):
                group, tracks, fetched = get_tracklist(session, EXPANDED)
                tracks["media"][0]["tracks"][1]["title"] = "Different"
                put_tracklist(session, EXPANDED, group, tracks, fetched + 1)
            with listening_write(session):
                applied = resolution.apply_resolution_batch(session, plans, now_us=self.now)
            self.assertEqual(applied.applied, 0)

    def test_release_tracklist_expires_after_thirty_days(self):
        self.assert_resolved(self.resolve_lastfm("Song"), [1])
        self.fetch_release.reset_mock()

        self.now += 30 * DAY_US - 1
        self.assert_resolved(self.resolve_lastfm("Song", profile_id=2), [1])
        self.fetch_release.assert_not_called()

        self.now += 1
        self.assert_resolved(self.resolve_lastfm("Second", profile_id=2, start=1767614580), [2])
        self.fetch_release.assert_called_once_with(EXPANDED)

    def assert_retries_release(self, first_result, reason):
        self.fetch_release.side_effect = [first_result]
        pending, = self.resolve_lastfm("Song")
        self.assertEqual(pending.resolution_status, "pending")
        self.assertEqual(pending.resolution_json["reason"], reason)
        self.fetch_release.assert_called_once_with(EXPANDED)

        self.now = pending.next_check_us
        self.fetch_release.reset_mock()
        self.fetch_release.side_effect = self.releases.get
        with self.sessions() as session:
            result = resolution.resolve_due_events(session, now_us=self.now)
        self.assertEqual(result.applied, 1)
        self.fetch_release.assert_called_once_with(EXPANDED)
        self.assert_resolved(self.events()[-1:], [1])

    def test_temporary_release_failure_is_retried(self):
        self.assert_retries_release(mb.MetadataUnavailable("fixture outage"), "provider_unavailable")

    def test_missing_release_is_retried(self):
        self.assert_retries_release(None, "supplied_release_unavailable")

    def test_invalid_release_tracklist_is_retried(self):
        incomplete = {**self.source_release, "medium-count": 2}
        self.assert_retries_release(incomplete, "position_not_established")

    def test_verified_source_survives_a_later_group_lookup_outage(self):
        self.source_release["title"] = "Other"
        self.source_release["release-group"] = {"id": OTHER_GROUP}
        self.releases[REISSUE] = release(REISSUE, OTHER_GROUP, title="Other")
        fetch_group = self.provider["album_group"]
        fetch_group.side_effect = mb.MetadataUnavailable("fixture outage")

        pending, = self.resolve_lastfm("Song", album="Other")
        self.assertEqual(pending.resolution_status, "pending")
        self.assertEqual(pending.resolution_json["reason"], "provider_unavailable")
        self.fetch_release.assert_called_once_with(EXPANDED)

        self.now = pending.next_check_us
        fetch_group.side_effect = self.groups.get
        self.fetch_release.reset_mock()
        with self.sessions() as session:
            result = resolution.resolve_due_events(session, now_us=self.now)

        self.assertEqual(result.applied, 1)
        self.fetch_release.assert_called_once_with(REISSUE)
        self.assert_resolved(self.events()[-1:], [1], standard=REISSUE)

    def test_manual_refresh_fetches_a_release_even_if_it_is_cached(self):
        self.assert_resolved(self.resolve_lastfm("Song", "Second"), [1, 2])
        album, = self.albums()
        self.releases.pop(STANDARD)
        self.releases[EXPANDED] = release(EXPANDED, media=[
            medium(1, track(1, "Second", SECOND), track(2, "Song", SONG)),
        ])
        self.fetch_release.reset_mock()

        with patch.object(refresh, "utc_us", return_value=self.now):
            updated = metadata.refresh_owned_album(self.profile, self.sessions, album.id)

        self.fetch_release.assert_called_once_with(EXPANDED)
        self.assertEqual(updated["release_mbid"], EXPANDED)
        self.assertEqual([track["title"] for track in updated["tracklist"]], ["Second", "Song"])
