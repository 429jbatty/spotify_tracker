"""Exercise durable MusicBrainz matching through the migrated worker entry points."""

from contextlib import nullcontext
import json
from unittest.mock import patch
from uuid import UUID

from sqlalchemy import func, select

from backend.app.clients import listenbrainz as lb, musicbrainz as mb
from backend.app.clients.lastfm import LastfmFetchResult
from backend.app.database.models.listening import (
    AlbumAttempt, AlbumLookupCache, ListeningAlbum, ListeningAlbumListen, RecordingAutoMapping, SongEvent,
)
from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import CacheResult, ListeningCatalogRepository
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.recording_mapping_repository import RecordingMappingRepository
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.schemas import ImportPreviewRequest
from backend.app.services.imports import entrypoints as imports, lastfm
from backend.app.services.listening import resolution
from backend.app.services.listening.plays import stable_key, utc_us
from backend.app.services.metadata import entrypoints as metadata
from backend.app.services.metadata.refresh import AlbumChanged, RefreshUnavailable
from backend.app.services.tracking import entrypoints as tracking, spotify
from backend.app.authorization import ProfileAuthorityChanged
from tests.test_listening_ingestion import Interrupted, ListeningIngestionFixture, poll_play, scrobble


def mbid(number):
    return str(UUID(int=number))


GROUP, OTHER_GROUP = mbid(1000), mbid(1001)
STANDARD, EXPANDED, REISSUE = mbid(200), mbid(201), mbid(202)
SONG, SECOND, THIRD = mbid(300), mbid(301), mbid(302)


def artist_credit(artist):
    return [{"name": artist, "artist": {"id": mbid(400), "name": artist}}]


def release_group(group_id=GROUP, title="Record", artist="Artist", primary="Album", secondary=()):
    return {"id": group_id, "title": title, "artist-credit": artist_credit(artist),
            "primary-type": primary, "secondary-type-list": list(secondary), "ext:score": "100",
            "first-release-date": "2000-04-01"}


def track(position, title, recording, artist="Artist", length=60_000):
    return {"position": str(position), "title": title, "length": str(length),
            "artist-credit": artist_credit(artist), "recording": {"id": recording, "title": title}}


def medium(position, *tracks, format="CD"):
    return {"position": str(position), "format": format, "track-count": len(tracks), "track-list": list(tracks)}


def release(release_id=STANDARD, group_id=GROUP, *, title="Record", date="2000", media=None):
    media = media or [medium(1, track(1, "Song", SONG), track(2, "Second", SECOND))]
    return {"id": release_id, "status": "Official", "date": date, "title": title,
            "release-group": {"id": group_id}, "medium-list": media, "medium-count": len(media)}


def album_scrobble(title="Song", *, album="Record", recording=None, release_id=None, timestamp="1767355200"):
    return scrobble(title, timestamp=timestamp, album={"#text": album, "mbid": release_id or ""}, mbid=recording or "")


class ListeningResolutionFixture(ListeningIngestionFixture):
    mock_resolution = False

    def setUp(self):
        super().setUp()
        self.groups = {GROUP: release_group(), OTHER_GROUP: release_group(OTHER_GROUP, title="Other")}
        self.releases = {STANDARD: release()}
        self.page = lambda items: mb.Page(tuple(items), True)
        self.provider = {
            "find_album_groups": patch.object(mb, "find_album_groups", side_effect=self.find_groups).start(),
            "album_group": patch.object(mb, "album_group", side_effect=self.groups.get).start(),
            "album_releases": patch.object(mb, "album_releases", side_effect=self.find_releases).start(),
            "album_release": patch.object(mb, "album_release", side_effect=self.releases.get).start(),
            "find_recordings": patch.object(mb, "find_recordings", return_value=self.page([])).start(),
            "spotify_album_links": patch.object(mb, "spotify_album_links", return_value=self.page([])).start(),
        }
        patch.object(lb, "lookup_recordings", return_value={}).start()
        self.now = utc_us()
        patch.object(resolution, "utc_us", side_effect=lambda: self.now).start()

    def find_groups(self, artist, title, *, broad=False):
        return self.page(group for group in self.groups.values()
                         if group["title"] == title and (not artist or group["artist-credit"][0]["name"] == artist))

    def find_releases(self, group):
        return self.page(row for row in self.releases.values() if row["release-group"]["id"] == group)

    def import_scrobbles(self, rows, *, profile=None):
        with self.sessions() as session:
            receipt = imports.commit_import(
                session, profile or self.profile,
                ImportPreviewRequest(source="lastfm", lastfm_username="Fixture"),
            ).import_session_id
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult(rows, len(rows))):
            self.assertEqual(self.run_import(receipt).status, "completed")
        return receipt

    def scheduled(self):
        with patch.object(tracking, "job_session_factory", return_value=nullcontext(self.sessions)):
            return tracking.run_tracking_for_all_users()

    def albums(self):
        with self.sessions() as session:
            return list(session.scalars(select(ListeningAlbum).where(
                ListeningAlbum.release_group_mbid.in_(self.groups),
            ).order_by(ListeningAlbum.id)))

    def count(self, entity):
        with self.sessions() as session:
            return session.scalar(select(func.count()).select_from(entity))

class ListeningResolutionTests(ListeningResolutionFixture):
    def test_publication_failure_rolls_back_resolution_and_can_retry(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble("Song"), album_scrobble("Second", timestamp="1767355201")])
        before = [(e.resolution_status, e.resolution_json) for e in self.events()]
        with patch.object(ListeningLibraryRepository, "publish_automatic", side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.scheduled()
        self.assertEqual([(e.resolution_status, e.resolution_json) for e in self.events()], before)
        self.assertEqual(self.count(AlbumAttempt), 0)
        self.assertEqual(self.count(ListeningAlbumListen), 0)
        self.scheduled()
        self.assertEqual(self.count(ListeningAlbumListen), 1)

    def test_completed_lastfm_outage_restart_and_crash_leave_due_events(self):
        def outage(*_args, **_kwargs):
            self.assertEqual(self.count(SongEvent), 1)
            origin = self.source(self.events()[0].ingestion_source_id)
            self.assertEqual(origin.import_status, "completed")
            raise mb.MetadataUnavailable("provider fixture")
        self.provider["find_album_groups"].side_effect = outage
        self.provider["find_recordings"].side_effect = mb.MetadataUnavailable("provider fixture")
        self.import_scrobbles([album_scrobble()])
        pending = self.events()[0]
        self.assertEqual(pending.resolution_status, "pending")
        self.assertEqual(pending.resolution_json["reason"], "provider_unavailable")
        self.assertEqual(self.count(AlbumLookupCache), 0)
        self.assertEqual(self.count(RecordingAutoMapping), 0)
        self.assertEqual(self.count(ListeningAlbumListen), 0)

        self.now = pending.next_check_us
        self.provider["find_album_groups"].side_effect = self.find_groups
        write = SongEventRepository.resolve

        def interrupted(repo, *args, **kwargs):
            write(repo, *args, **kwargs)
            raise Interrupted
        with patch.object(SongEventRepository, "resolve", interrupted):
            with self.assertRaises(Interrupted):
                self.scheduled()
        self.assertEqual(self.events()[0].resolution_json, pending.resolution_json)
        self.assertEqual(self.count(AlbumLookupCache), 0)
        self.assertEqual(self.count(RecordingAutoMapping), 0)
        self.assertEqual(self.albums(), [])

        self.assertEqual(self.scheduled(), [])
        resolved = self.events()[0]
        self.assertEqual(resolved.resolution_status, "resolved")
        self.assertEqual(resolved.original_report_json, pending.original_report_json)
        self.assertEqual(resolved.resolution_json["reference_release_mbid"], STANDARD)
        self.assertEqual(resolved.resolution_json["matched_position"], [1, 1])
        self.assertEqual(self.count(RecordingAutoMapping), 1)
        dispatched = self.provider["find_album_groups"].call_count
        self.assertEqual(self.scheduled(), [])
        self.assertEqual(self.provider["find_album_groups"].call_count, dispatched)
        self.assertEqual(self.count(ListeningAlbumListen), 0)

    def test_compilation_fallback_corroborates_the_track_artist(self):
        self.groups[GROUP] = release_group(artist="Various Artists", secondary=("Compilation",))
        self.import_scrobbles([album_scrobble()])
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["matched_position"], [1, 1])
        self.assertEqual(self.albums()[0].artist, "Various Artists")
        self.provider["find_album_groups"].assert_any_call("", "Record", broad=True)

    def test_same_album_name_competitors_do_not_fall_through_to_group_with_list(self):
        self.groups[OTHER_GROUP] = release_group(group_id=OTHER_GROUP)
        self.import_scrobbles([album_scrobble()])
        self.assertEqual(self.events()[0].resolution_json["reason"], "competing_release_groups")
        self.provider["album_releases"].assert_not_called()
        self.assertEqual(self.albums(), [])

    def test_plain_album_wins_same_identity_single_and_cached_candidates(self):
        self.groups[OTHER_GROUP] = release_group(OTHER_GROUP, primary="Single")
        self.import_scrobbles([album_scrobble()])
        first = self.events()[0]
        self.assertEqual(first.resolution_status, "resolved")
        self.assertEqual(first.resolution_json["matched_position"], [1, 1])
        self.assertEqual(first.original_report_json["source_payload"]["album"]["#text"], "Record")
        with self.sessions() as session:
            cache = session.scalar(select(AlbumLookupCache).where(AlbumLookupCache.kind == "text_search"))
            self.assertEqual({c["group_mbid"] for c in cache.result_json["candidates"]}, {GROUP, OTHER_GROUP})
        self.provider["find_album_groups"].reset_mock()
        self.import_scrobbles([album_scrobble(timestamp="1767355201")])
        self.assertEqual(self.events()[1].resolution_status, "resolved")
        self.provider["find_album_groups"].assert_not_called()

    def test_single_collision_guards_keep_ambiguous_groups(self):
        variants = [
            release_group(OTHER_GROUP, primary=None),
            release_group(OTHER_GROUP, primary="Single", secondary=("Live",)),
            release_group(OTHER_GROUP, primary="Album", secondary=("Live",)),
        ]
        distinct_artist = release_group(OTHER_GROUP, primary="Single")
        distinct_artist["artist-credit"][0]["artist"]["id"] = mbid(401)
        variants.append(distinct_artist)
        for group in variants:
            with self.subTest(group=group):
                self.groups[OTHER_GROUP] = group
                self.import_scrobbles([album_scrobble(timestamp=str(1767355200 + variants.index(group)))])
                self.assertEqual(self.events()[-1].resolution_json["reason"], "competing_release_groups")

    def test_exact_single_is_not_replaced_by_fuzzy_album(self):
        self.groups[GROUP] = release_group(title="Records")
        self.groups[OTHER_GROUP] = release_group(OTHER_GROUP, primary="Single")
        self.provider["find_album_groups"].side_effect = None
        self.provider["find_album_groups"].return_value = self.page(self.groups.values())
        self.import_scrobbles([album_scrobble()])
        self.assertNotEqual(self.events()[0].resolution_json.get("group_mbid"), GROUP)
        self.provider["album_releases"].assert_any_call(OTHER_GROUP)

    def test_full_title_single_alias_precedes_base_album(self):
        title = "Record (Deluxe)"
        self.groups[OTHER_GROUP] = release_group(OTHER_GROUP, title="Different", primary="Single")
        self.groups[OTHER_GROUP]["alias-list"] = [{"alias": title}]
        self.provider["find_album_groups"].side_effect = None
        self.provider["find_album_groups"].return_value = self.page(self.groups.values())
        self.import_scrobbles([album_scrobble(album=title)])
        self.assertNotEqual(self.events()[0].resolution_json.get("group_mbid"), GROUP)
        self.provider["album_releases"].assert_any_call(OTHER_GROUP)

    def test_alias_match_with_different_canonical_title_remains_ambiguous(self):
        self.groups[OTHER_GROUP] = release_group(OTHER_GROUP, title="Different", primary="Single")
        self.groups[OTHER_GROUP]["alias-list"] = [{"alias": "Record"}]
        self.provider["find_album_groups"].side_effect = None
        self.provider["find_album_groups"].return_value = self.page(self.groups.values())
        self.import_scrobbles([album_scrobble()])
        self.assertEqual(self.events()[0].resolution_json["reason"], "competing_release_groups")

    def test_changed_group_detail_does_not_hide_a_competitor(self):
        single = release_group(OTHER_GROUP, primary="Single")
        self.groups[OTHER_GROUP] = single
        self.provider["album_group"].side_effect = lambda group: (
            release_group(OTHER_GROUP) if group == OTHER_GROUP else self.groups.get(group)
        )
        self.import_scrobbles([album_scrobble()])
        self.assertEqual(self.events()[0].resolution_json["reason"], "competing_release_groups")

    def test_standard_and_expanded_releases_share_multidisc_positions(self):
        self.releases[STANDARD] = release(media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND)),
            medium(2, track(1, "Third", THIRD)),
        ])
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", date="1999", media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND), track(3, "Third", THIRD),
                   track(4, "Bonus", mbid(303))),
        ])
        self.releases[REISSUE] = release(REISSUE, date="2010", media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND), track(3, "Third", THIRD)),
        ])
        with patch.object(mb, "get_cover_art_url") as cover:
            self.import_scrobbles([
                album_scrobble("Third", album="Record (Deluxe)", release_id=EXPANDED),
                album_scrobble("Third", release_id=REISSUE, timestamp="1767355201"),
                album_scrobble("Third", timestamp="1767355202"),
            ])
        cover.assert_not_called()
        alt, reissue, standard = self.events()
        self.assertEqual(self.albums()[0].release_mbid, STANDARD)
        self.assertEqual(len(self.albums()[0].tracklist_json["media"]), 2)
        for event in (alt, reissue, standard):
            self.assertEqual(event.resolution_status, "resolved")
            self.assertEqual(event.resolution_json["reference_release_mbid"], STANDARD)
            self.assertEqual(event.resolution_json["matched_position"], [2, 1])
        self.assertEqual(alt.original_report_json["source_payload"]["album"]["#text"], "Record (Deluxe)")
        self.assertEqual(alt.original_report_json["supplied_ids"]["lastfm"]["release_mbid"], EXPANDED)
        self.assertEqual(alt.resolution_json["verified_release_mbid"], EXPANDED)
        self.assertEqual(reissue.resolution_json["verified_release_mbid"], REISSUE)
        self.assertEqual(self.provider["album_release"].call_count, 3)

    def test_verified_standard_spotify_release_can_place_a_repeated_recording(self):
        self.releases[STANDARD] = release(media=[medium(1, track(1, "Song", SONG), track(2, "Song", SONG))])
        self.import_scrobbles([album_scrobble(recording=SONG, release_id=STANDARD)])
        pending = self.events()[0]
        self.assertEqual(pending.resolution_json["reason"], "position_not_established")
        self.connect()
        play = poll_play("Song", when="2026-01-02T12:00:01Z")
        play["track"].update({"album": {"id": "fixturealbum", "name": "Record", "artists": [{"name": "Artist"}]},
                              "disc_number": 1, "track_number": 2})
        self.provider["spotify_album_links"].return_value = self.page([{"target-type": "release", "release": {"id": STANDARD}}])
        with patch.object(spotify, "create_user_spotify_client") as factory:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            self.assertEqual(len(self.scheduled()), 1)
        placed = self.events()[1]
        self.assertEqual(placed.resolution_json["matched_position"], [1, 2])
        self.assertEqual(placed.resolution_json["position_method"], "position")
        self.assertEqual(placed.resolution_json["verified_release_mbid"], STANDARD)
        with self.sessions() as session:
            caches = list(session.scalars(select(AlbumLookupCache)))
            provider = next(row for row in caches if row.kind == "provider_album")
            self.assertEqual((provider.status, provider.release_mbid, provider.result_json), ("verified", STANDARD, {}))

    def test_provider_and_supplied_release_conflict_is_terminal(self):
        self.releases[EXPANDED] = release(EXPANDED, OTHER_GROUP, title="Other")
        self.connect()
        play = poll_play("Song")
        play["track"].update({"album": {"id": "fixturealbum", "name": "Other", "artists": [{"name": "Artist"}]},
                              "disc_number": 1, "track_number": 1})
        self.provider["spotify_album_links"].return_value = self.page([{"target-type": "release", "release": {"id": EXPANDED}}])
        native = spotify.parse_recent_play

        def add_musicbrainz(raw, **kwargs):
            candidate = native(raw, **kwargs)
            candidate.supplied_ids["musicbrainz"] = {"release_mbid": STANDARD}
            return candidate
        with patch.object(spotify, "create_user_spotify_client") as factory, patch.object(spotify, "parse_recent_play", add_musicbrainz):
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            self.scheduled()
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "conflict")
        self.assertEqual(event.resolution_json["reason"], "conflicting_album_claims")
        self.assertEqual(self.count(AlbumLookupCache), 0)
        self.assertEqual(self.albums(), [])

    def test_truncated_search_does_not_cache_a_false_negative(self):
        self.provider["find_album_groups"].side_effect = None
        self.provider["find_album_groups"].return_value = mb.Page((), False)
        self.provider["find_recordings"].return_value = mb.Page((), False)
        self.import_scrobbles([album_scrobble()])
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "pending")
        self.assertEqual(event.resolution_json["reason"], "album_search_truncated")
        self.assertEqual(self.count(AlbumLookupCache), 0)
        self.assertEqual(self.count(RecordingAutoMapping), 0)

    def test_recording_alone_does_not_infer_album_context(self):
        self.import_scrobbles([scrobble("Song", mbid=SONG)])
        event = self.events()[0]
        self.assertEqual(event.resolution_json["recording_mbid"], SONG)
        self.assertEqual(event.resolution_json["reason"], "album_context_missing")
        self.assertIsNone(event.album_id)
        self.provider["find_album_groups"].assert_not_called()
        self.provider["album_release"].assert_not_called()

    def test_non_album_group_is_resolved_without_polluting_miss_cache(self):
        self.groups[GROUP] = release_group(primary="Single")
        self.import_scrobbles([album_scrobble(release_id=STANDARD, recording=SONG)])
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["reason"], "non_album_group")
        self.assertIsNone(event.next_check_us)
        self.assertEqual(self.count(AlbumLookupCache), 0)

    def test_mapping_changes_during_remote_work_leave_the_event_due(self):
        def correct_mapping(*args, **kwargs):
            event = self.events()[0]
            with self.sessions() as session, listening_write(session):
                RecordingMappingRepository(session).record_manual(1, event.submitted_id, recording_mbid=SONG, now_us=self.now)
            return self.find_groups(*args, **kwargs)
        self.provider["find_album_groups"].side_effect = correct_mapping
        self.import_scrobbles([album_scrobble()])
        self.assertIsNone(self.events()[0].resolution_json)
        self.assertEqual(self.count(AlbumLookupCache), 0)
        self.assertEqual(self.count(RecordingAutoMapping), 0)

        self.provider["find_album_groups"].side_effect = self.find_groups
        self.assertEqual(self.scheduled(), [])
        self.assertEqual(self.events()[0].resolution_json["recording_basis"], "personal")
        self.assertEqual(self.count(RecordingAutoMapping), 0)
        search_count = self.provider["find_album_groups"].call_count
        self.import_scrobbles([album_scrobble()], profile=self.owned(2))
        first, other = self.events()
        self.assertEqual(first.album_id, other.album_id)
        self.assertEqual(other.resolution_json["recording_basis"], "automatic")
        self.assertEqual(self.provider["find_album_groups"].call_count, search_count)
        with self.sessions() as session:
            for cache in session.scalars(select(AlbumLookupCache)):
                self.assertEqual(cache.result_json, {"candidates": [{"group_mbid": GROUP, "release_mbid": None}]})

    def _owned_album_with_attempt(self):
        self.import_scrobbles([album_scrobble()])
        album = self.albums()[0]
        with self.sessions() as session, listening_write(session):
            library = ListeningLibraryRepository(session, 1)
            library.manual_listen(album.id, listened_at_us=self.now - 5_000, now_us=self.now)
            membership = library.membership(album.id)
            membership.rating, membership.notes = 8, "Profile note"
            attempt = session.scalar(select(AlbumAttempt).where(AlbumAttempt.user_id == 1, AlbumAttempt.album_id == album.id))
            return album.id, attempt.id

    def _attempt_snapshot(self, attempt_id):
        with self.engine.connect() as connection:
            return tuple(connection.exec_driver_sql(
                "SELECT release_mbid, tracklist_json FROM album_attempts WHERE id=?", (attempt_id,),
            ).one())

    def test_owner_refresh_updates_the_future_default_and_keeps_pinned_snapshot(self):
        album_id, attempt_id = self._owned_album_with_attempt()
        prior = self._attempt_snapshot(attempt_id)
        self.releases.clear()
        self.releases[REISSUE] = release(REISSUE, media=[medium(1, track(1, "Second", SECOND), track(2, "Song", SONG))])
        self.groups[GROUP] = release_group(title="Canonical Record Title")
        updated = metadata.refresh_owned_album(self.profile, self.sessions, album_id)
        self.assertEqual((updated["id"], updated["name"], updated["release_mbid"]), (album_id, "Canonical Record Title", REISSUE))
        self.assertEqual(updated["rating"], 8)
        self.assertEqual(updated["notes"], "Profile note")
        self.assertEqual(len(updated["listens"]), 1)
        self.assertEqual(updated["tracklist"][0]["title"], "Second")
        self.assertEqual(self._attempt_snapshot(attempt_id), prior)

    def test_failed_refresh_and_conflicting_spotify_url_preserve_current_album(self):
        album_id, attempt_id = self._owned_album_with_attempt()
        prior = self._attempt_snapshot(attempt_id)
        self.provider["album_group"].side_effect = mb.MetadataUnavailable("secret-url")
        with self.assertRaises(RefreshUnavailable):
            metadata.refresh_owned_album(self.profile, self.sessions, album_id)
        self.provider["album_group"].side_effect = self.groups.get
        self.releases[EXPANDED] = release(EXPANDED, OTHER_GROUP, title="Other")
        self.provider["spotify_album_links"].return_value = self.page([{"target-type": "release", "release": {"id": EXPANDED}}])
        with self.assertRaisesRegex(ValueError, "provider_album_metadata_conflict"):
            metadata.refresh_owned_album(self.profile, self.sessions, album_id,
                                         spotify_url="https://open.spotify.com/album/OtherAlbum")
        self.assertEqual(self.albums()[0].release_mbid, STANDARD)
        self.assertEqual(self._attempt_snapshot(attempt_id), prior)

    def test_refresh_rechecks_owner_and_reference_after_provider_work(self):
        album_id, attempt_id = self._owned_album_with_attempt()
        prior = self._attempt_snapshot(attempt_id)
        self.releases[REISSUE] = release(REISSUE, date="1999")
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)")

        def changed_reference(group):
            from backend.app.services.metadata.reference import reference_from_release

            replacement = reference_from_release(self.releases[EXPANDED])
            with self.sessions() as session, listening_write(session):
                ListeningCatalogRepository(session).set_reference(
                    album_id, user_id=1, release_mbid=EXPANDED, tracklist=replacement.tracklist, now_us=self.now + 1,
                )
            return self.find_releases(group)
        self.provider["album_releases"].side_effect = changed_reference
        with self.assertRaises(AlbumChanged):
            metadata.refresh_owned_album(self.profile, self.sessions, album_id)
        self.assertEqual(self.albums()[0].release_mbid, EXPANDED)

        def changed_owner(group):
            with self.engine.begin() as connection:
                connection.exec_driver_sql("UPDATE users SET owner_account_id=NULL WHERE id=1")
            return self.find_releases(group)
        self.provider["album_releases"].side_effect = changed_owner
        with self.assertRaises(ProfileAuthorityChanged):
            metadata.refresh_owned_album(self.profile, self.sessions, album_id)
        self.assertEqual(self.albums()[0].release_mbid, EXPANDED)
        self.assertEqual(self._attempt_snapshot(attempt_id), prior)

    def test_late_event_uses_its_saved_origin_and_reference_after_window_expiry(self):
        album_id, attempt_id = self._owned_album_with_attempt()
        prior = self._attempt_snapshot(attempt_id)
        self.now += 3 * resolution.DAY_US
        self.import_scrobbles([album_scrobble("Second", timestamp="1767355201")])
        first, late = self.events()
        self.assertEqual(late.album_id, first.album_id)
        self.assertEqual(late.album_id, album_id)
        self.assertEqual(late.resolution_json["matched_position"], [1, 2])
        self.assertEqual(self._attempt_snapshot(attempt_id), prior)
        with self.sessions() as session:
            attempt = session.get(AlbumAttempt, attempt_id)
            self.assertLess(attempt.window_end_us, self.now)
            self.assertIsNotNone(attempt.published_at_us)

    def test_matcher_stops_after_two_distinct_temporary_throttles(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble(f"Track {i}", album=f"Record {i}") for i in range(3)])
        self.provider["find_album_groups"].side_effect = mb.TemporaryThrottle("busy")
        self.scheduled()
        self.assertEqual(self.provider["find_album_groups"].call_count, 2)
        self.assertCountEqual([event.resolution_json["reason"] for event in self.events()],
                              ["provider_unavailable", "provider_unavailable", "provider_cooldown"])

    def test_outage_preserves_overdue_time_for_retries_that_never_ran(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble(), album_scrobble("Other", album="Another")])
        first, second = self.events()
        with self.sessions() as session, listening_write(session):
            for item in (first, second):
                SongEventRepository(session).resolve(
                    item.user_id, item.id, album_id=None, status="pending",
                    next_check_us=self.now - resolution.DAY_US, explanation={"reason": "batch_budget"})
        self.provider["find_album_groups"].side_effect = mb.ProviderOutage("offline")
        self.scheduled()
        attempted, waiting = self.events()
        self.assertEqual(attempted.resolution_json["reason"], "provider_unavailable")
        self.assertGreater(attempted.next_check_us, self.now)
        self.assertEqual(waiting.next_check_us, self.now - resolution.DAY_US)
        self.assertEqual(self.provider["find_album_groups"].call_count, 1)

    def test_explicit_recheck_uses_normal_resolution_without_reopening_history(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble(), album_scrobble("Second")])
        first, second = self.events()
        with self.sessions() as session, listening_write(session):
            for item in (first, second):
                SongEventRepository(session).resolve(
                    item.user_id, item.id, album_id=None, status="no_match",
                    explanation={"parked": True, "parked_at_us": self.now})
        with self.sessions() as session:
            result = resolution.resolve_due_events(session, user_id=first.user_id, requested_ids=[first.id])
        self.assertEqual(result.applied, 1)
        self.scheduled()
        self.assertEqual(self.events()[0].resolution_status, "resolved")
        self.assertTrue(self.events()[1].resolution_json["parked"])

    def test_worker_counts_failed_fetches_against_a_global_budget(self):
        from backend.app.services.metadata.listening_lookup import BatchBudget

        self.provider["find_album_groups"].side_effect = mb.MetadataUnavailable("provider fixture")
        self.provider["find_recordings"].side_effect = mb.MetadataUnavailable("provider fixture")
        with patch.object(resolution, "BatchBudget", side_effect=lambda **kw: BatchBudget(limit=4, **kw)):
            self.import_scrobbles([album_scrobble(f"Track {i}", album=f"Record {i}") for i in range(8)])
        self.assertEqual(self.provider["find_album_groups"].call_count + self.provider["find_recordings"].call_count, 4)
        self.assertEqual(len(self.events()), 8)
        self.assertEqual({event.resolution_status for event in self.events()}, {"pending"})
        self.assertIn("batch_budget", {event.resolution_json["reason"] for event in self.events()})
        self.assertEqual(self.count(AlbumLookupCache), 0)

    def test_incomplete_browse_never_selects_a_winner(self):
        self.provider["album_releases"].side_effect = None
        self.provider["album_releases"].return_value = mb.Page((self.releases[STANDARD],), False)
        self.import_scrobbles([album_scrobble()])
        self.assertEqual(self.events()[0].resolution_status, "pending")
        self.assertIsNone(self.events()[0].resolution_json.get("matched_position"))
        self.provider["album_release"].assert_not_called()

    def test_later_page_earlier_release_wins(self):
        later = release(REISSUE, date="2004-01-01")
        earlier = release(STANDARD, date="2003-01-01")
        self.releases.update({REISSUE: later, STANDARD: earlier})
        self.provider["album_releases"].side_effect = lambda group, **kw: (
            mb.Page((earlier,), True) if kw.get("offset") == 1 else mb.Page((later,), False))
        self.import_scrobbles([album_scrobble()])
        self.assertEqual(self.events()[0].resolution_status, "resolved")
        self.assertEqual(self.albums()[0].release_mbid, STANDARD)
        self.provider["album_releases"].assert_any_call(GROUP, offset=1)

    def test_changed_total_invalidates_even_a_disjoint_final_page(self):
        self.provider["album_releases"].side_effect = [
            mb.Page((self.releases[STANDARD],), False, 3),
            mb.Page((release(REISSUE),), True, 2),
        ]
        self.import_scrobbles([album_scrobble()])
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "pending")
        self.assertEqual(event.resolution_json["reason"], "reference_browse_changed")
        self.assertNotIn("reference_scan", event.resolution_json)
        self.provider["album_release"].assert_not_called()

    def test_resumed_browse_restarts_after_count_shrinks(self):
        from backend.app.services.metadata.listening_lookup import BatchBudget, ListeningAlbumLookup, LookupDeferred
        lookup = ListeningAlbumLookup(lambda *args: None, BatchBudget(), self.now)
        lookup.reference_scan = {"group_mbid": GROUP, "version": 1, "offset": 3,
                                 "candidates": [], "seen": [mbid(800)], "rejected": [], "complete": False}
        self.provider["album_releases"].side_effect = mb.InconsistentPage("count shrank")
        with self.assertRaisesRegex(LookupDeferred, "reference_browse_changed"):
            lookup.representative(self.groups[GROUP])
        self.assertEqual(lookup.reference_scan, {})
        with self.assertRaises(mb.InconsistentPage):
            mb._page({"release-count": 2, "release-list": []}, "release", 100, offset=3)

    def test_video_disc_bundle_and_video_recording_cannot_set_the_audio_reference(self):
        live_disc = release(mbid(880), date="1990", media=[
            medium(1, track(1, "Song", SONG)), medium(2, track(1, "From the Basement", THIRD), format="DVD"),
        ])
        music_video = release(mbid(881), date="1991")
        music_video["medium-list"][0]["track-list"][0]["recording"]["video"] = "true"
        audio = release(STANDARD, date="1992", media=[medium(1, track(1, "Song", SONG), format="DVD-Audio")])
        self.releases.update({row["id"]: row for row in (live_disc, music_video, audio)})
        # A browse summary lacks recording data. Only the full lookup exposes the video.
        self.provider["album_releases"].side_effect = lambda group: self.page([
            live_disc, release(music_video["id"], date="1991"), audio,
        ])
        self.import_scrobbles([album_scrobble()])
        self.assertEqual(self.events()[0].resolution_status, "resolved")
        self.assertEqual(self.albums()[0].release_mbid, STANDARD)
        self.assertNotIn(live_disc["id"], [args.args[0] for args in self.provider["album_release"].call_args_list])

    def test_partial_dates_and_published_format_order(self):
        from backend.app.services.metadata.reference_order import representative_order
        def key(date, fmt):
            return representative_order(release(date=date, media=[medium(1, track(1, "Song", SONG), format=fmt)]))
        self.assertLess(key("2007-10-10", "Digital Media"), key("2007", "CD"))
        self.assertLess(key("2007-12-31", "Vinyl"), key("2007", "CD"))
        self.assertLess(key("2007-10-10", "DVD"), key("2007-10-10", "Vinyl"))
        self.assertLess(key("2007-10-10", "CD-R"), key("2007-10-10", "DVD"))

    def test_combined_and_split_tracks_remain_pending_in_both_directions(self):
        from backend.app.services.metadata.reference import SongEvidence, reference_from_release, standard_position
        pairs = [("Holiday", "Boulevard of Broken Dreams"), ("Are We the Waiting", "St. Jimmy"),
                 ("Give Me Novacaine", "She’s a Rebel"), ("Extraordinary Girl", "Letterbomb")]
        for i, (first, second) in enumerate(pairs):
            combined = reference_from_release(release(STANDARD, media=[medium(1, track(1, first + " / " + second, mbid(500+i)))]))
            split = reference_from_release(release(REISSUE, media=[medium(1, track(1, first, mbid(600+i)), track(2, second, mbid(700+i)))]))
            for title, recording, source, target in [(first + " / " + second, mbid(500+i), combined, split),
                                                       (first, mbid(600+i), split, combined),
                                                       (second, mbid(700+i), split, combined)]:
                with self.subTest(title=title):
                    song = SongEvidence(title, "Artist", 60000, None, recording)
                    self.assertEqual(standard_position(song, target, source, album_artist="Artist", verified_same_group=True), (None, False))

    def test_resumed_browse_and_rejections_apply_across_three_passes(self):
        from backend.app.services.metadata.listening_lookup import BatchBudget
        bad = [release(mbid(800+i), date="1999") for i in range(6)]
        for row in bad:
            row["medium-count"] = 2
            self.releases[row["id"]] = row
        self.provider["album_releases"].side_effect = lambda group, **kw: (
            mb.Page(tuple(bad[3:] + [self.releases[STANDARD]]), True) if kw.get("offset") == 3
            else mb.Page(tuple(bad[:3]), False))
        with patch.object(resolution, "BatchBudget", side_effect=lambda **kw: BatchBudget(limit=2, **kw)):
            self.import_scrobbles([album_scrobble(release_id=STANDARD)])
        # Make the next pass finish the browse and exhaust the six full checks.
        self.now = self.events()[0].next_check_us
        self.scheduled()
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "pending")
        self.assertEqual(len(event.resolution_json["reference_scan"]["rejected"]), 6)
        self.now = event.next_check_us
        self.scheduled()
        self.assertEqual(self.events()[0].resolution_status, "resolved")

    def test_deluxe_text_falls_back_to_standard_despite_old_negative_cache(self):
        title = "Record (Deluxe)"
        old_key = stable_key(["album-text-v1", "artist", title.casefold(), False])
        with self.sessions() as session, listening_write(session):
            ListeningCatalogRepository(session).cache(
                kind="text_search", query_key=old_key, status="no_match", result=CacheResult(),
                now_us=self.now, next_check_us=self.now + resolution.DAY_US,
            )
        self.import_scrobbles([album_scrobble(album=title)])
        event = self.events()[0]
        self.assertEqual(event.original_report_json["source_payload"]["album"]["#text"], title)
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["reference_release_mbid"], STANDARD)
        self.assertEqual(event.resolution_json["matched_position"], [1, 1])
        self.provider["find_album_groups"].assert_any_call("Artist", title)
        self.provider["find_album_groups"].assert_any_call("Artist", "Record")

    def test_exact_album_title_with_marketing_words_beats_base_title(self):
        title = "Record (Special Edition)"
        self.groups[OTHER_GROUP] = release_group(OTHER_GROUP, title=title)
        self.releases[REISSUE] = release(REISSUE, OTHER_GROUP, title=title)
        self.provider["find_album_groups"].side_effect = None
        self.provider["find_album_groups"].return_value = self.page(self.groups.values())
        self.import_scrobbles([album_scrobble(album=title)])
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["group_mbid"], OTHER_GROUP)
        self.assertEqual(event.resolution_json["reference_release_mbid"], REISSUE)
        self.provider["find_album_groups"].assert_called_once_with("Artist", title)

    def test_live_remix_and_rerecorded_titles_do_not_collapse_to_studio_album(self):
        self.provider["find_album_groups"].side_effect = None
        self.provider["find_album_groups"].return_value = self.page([self.groups[GROUP]])
        self.import_scrobbles([
            album_scrobble(album="Record (Live)"),
            album_scrobble(album="Record (Remix) [Deluxe]", timestamp="1767355201"),
            album_scrobble(album="Record (Re-recorded) - Expanded Edition", timestamp="1767355202"),
        ])
        self.assertTrue(all(event.album_id is None for event in self.events()))
        self.provider["album_releases"].assert_not_called()

    def test_late_deluxe_play_uses_old_pinned_reference_after_requested_refresh(self):
        album_id, attempt_id = self._owned_album_with_attempt()
        prior = self._attempt_snapshot(attempt_id)
        self.releases.clear()
        # The new default no longer has Second at all, rather than merely reordering it.
        self.releases[REISSUE] = release(REISSUE, media=[medium(1, track(1, "Song", SONG), track(2, "Third", THIRD))])
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", date="1998", media=[
            medium(1, track(1, "Second", SECOND), track(2, "Song", SONG), track(3, "Third", THIRD)),
        ])
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": EXPANDED}},
        ])
        metadata.refresh_owned_album(
            self.profile, self.sessions, album_id, spotify_url="https://open.spotify.com/album/fixturealbum",
        )
        self.now += 3 * resolution.DAY_US
        self.import_scrobbles([album_scrobble("Second", album="Record (Deluxe)", release_id=EXPANDED, timestamp="1767355201")])
        late = self.events()[-1]
        self.assertEqual(late.resolution_status, "resolved")
        self.assertEqual(late.resolution_json["reference_release_mbid"], STANDARD)
        self.assertEqual(late.resolution_json["pinned_attempt_id"], attempt_id)
        self.assertEqual(late.resolution_json["matched_position"], [1, 2])
        self.assertEqual(self.albums()[0].release_mbid, REISSUE)
        self.assertEqual(self._attempt_snapshot(attempt_id), prior)

    def test_attempt_created_after_planning_invalidates_reference_selection(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble()])
        with self.sessions() as session:
            plans = resolution.prepare_resolution_batch(session, now_us=self.now)
            # A concurrent worker created the working reference after the network read.
            with self.sessions() as other, listening_write(other):
                catalog = ListeningCatalogRepository(other)
                album_id = resolution._persist_album(catalog, plans[0].selection, self.now)
                AlbumAttemptRepository(other, 1).create(
                    album_id, start_us=plans[0].event.listened_at_us, now_us=self.now, rule_version="fixture",
                )
            with listening_write(session):
                result = resolution.apply_resolution_batch(session, plans, now_us=self.now)
        self.assertEqual(result.applied, 0)
        self.assertIsNone(self.events()[0].resolution_json)
        self.assertEqual(self.count(RecordingAutoMapping), 0)

    def test_retained_orm_event_is_reloaded_before_commit_fence(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble()])
        with self.sessions() as session:
            retained = session.get(SongEvent, self.events()[0].id)
            session.commit()
            plans = resolution.prepare_resolution_batch(session, now_us=self.now)
            with self.sessions() as other, listening_write(other):
                changed = other.get(SongEvent, retained.id)
                changed.excluded_from_completion = True
            with listening_write(session):
                result = resolution.apply_resolution_batch(session, plans, now_us=self.now)
            self.assertTrue(retained.excluded_from_completion)
        self.assertEqual(result.applied, 0)
        self.assertIsNone(self.events()[0].resolution_json)
        self.assertEqual(self.count(RecordingAutoMapping), 0)

    def test_album_derived_recording_is_not_reused_by_another_plan(self):
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble()])
            self.import_scrobbles([album_scrobble(release_id=REISSUE)], profile=self.owned(2))
        self.releases[REISSUE] = release(REISSUE, OTHER_GROUP, media=[medium(1, track(1, "Song", SECOND))])
        with self.sessions() as session:
            plans = resolution.prepare_resolution_batch(session, now_us=self.now)
            self.assertEqual(len(plans), 2)
            plans.sort(key=lambda plan: plan.event.user_id)
            self.assertEqual(plans[0].recording.mbid, SONG)
            # B's independently verified edition uses a different recording for this title.
            self.assertNotEqual(plans[1].explanation["recording_mbid"], SONG)
            # Invalidate A's group snapshot, leaving B's unrelated group valid.
            with self.sessions() as other, listening_write(other):
                resolution._persist_album(ListeningCatalogRepository(other), plans[0].selection, self.now)
            with listening_write(session):
                result = resolution.apply_resolution_batch(session, plans, now_us=self.now)
        self.assertEqual(result.applied, 1)
        with self.sessions() as session:
            mappings = list(session.scalars(select(RecordingAutoMapping)))
            self.assertFalse(any(row.recording_mbid == SONG for row in mappings))

    def test_marketing_wording_resolves_with_or_without_a_verified_release(self):
        self.import_scrobbles([
            album_scrobble(album="Record (Deluxe)", release_id=STANDARD),
            album_scrobble(album="Record (Collector's Edition)", timestamp="1767355201"),
            album_scrobble(album="Record - Special Edition", timestamp="1767355202"),
        ])
        for event in self.events():
            self.assertEqual(event.resolution_status, "resolved")
            self.assertEqual(event.resolution_json["reference_release_mbid"], STANDARD)
            self.assertEqual(event.resolution_json["matched_position"], [1, 1])

    def test_bonus_only_play_is_retained_without_coverage_or_retry(self):
        # A release need not have a deluxe label to supply corroboration of a bonus.
        self.releases[EXPANDED] = release(EXPANDED, media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND), track(3, "Third", THIRD)),
        ])
        self.import_scrobbles([album_scrobble("Third", album="Record (Deluxe)", release_id=EXPANDED)])
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["reason"], "bonus_track")
        self.assertEqual(event.resolution_json["reference_release_mbid"], STANDARD)
        self.assertEqual(event.resolution_json["verified_release_mbid"], EXPANDED)
        self.assertIsNone(event.resolution_json["matched_position"])
        self.assertIsNone(event.next_check_us)
        self.assertEqual(self.albums()[0].release_mbid, STANDARD)
        self.assertEqual(self.count(AlbumAttempt), 0)
        self.assertEqual(self.count(ListeningAlbumListen), 0)
        self.provider["find_recordings"].assert_not_called()
        self.now += 31 * resolution.DAY_US
        self.provider["album_release"].reset_mock()
        self.scheduled()
        self.provider["album_release"].assert_not_called()

    def test_unknown_and_repeated_tracks_are_not_mistaken_for_bonus_tracks(self):
        self.releases[STANDARD] = release(media=[medium(1, track(1, "Song", SONG), track(2, "Song", SONG))])
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", media=[
            medium(1, track(1, "Song", SONG), track(2, "Third", THIRD)),
        ])
        self.import_scrobbles([
            album_scrobble("Song", album="Record (Deluxe)", release_id=EXPANDED),
            album_scrobble("Unrelated", album="Record (Deluxe)", release_id=EXPANDED, timestamp="1767355201"),
        ])
        for event in self.events():
            self.assertEqual(event.resolution_status, "pending")
            self.assertEqual(event.resolution_json["reason"], "position_not_established")
            self.assertIsNone(event.resolution_json["matched_position"])
            self.assertIsNotNone(event.next_check_us)

    def test_verified_expanded_release_does_not_substitute_for_missing_standard(self):
        self.releases.clear()
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND), track(3, "Third", THIRD)),
        ])
        self.import_scrobbles([album_scrobble(release_id=EXPANDED)])
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "pending")
        self.assertEqual(event.resolution_json["reason"], "group_tracklist_unavailable")
        self.assertIsNone(event.resolution_json["matched_position"])
        self.assertIsNone(self.albums()[0].release_mbid)

    def test_reference_search_moves_past_a_full_batch_of_unusable_editions(self):
        for index in range(6):
            bad = release(mbid(800 + index), date="1999")
            bad["medium-count"] = 2
            self.releases[bad["id"]] = bad
        self.import_scrobbles([album_scrobble()])
        pending = self.events()[0]
        self.assertEqual(pending.resolution_status, "pending")
        self.assertEqual(pending.resolution_json["reason"], "reference_candidates_truncated")
        self.assertEqual(len(pending.resolution_json["reference_scan"]["rejected"]), 6)
        self.now = pending.next_check_us
        self.scheduled()
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["reference_release_mbid"], STANDARD)

    def test_repeated_formats_do_not_hide_later_standard_reference(self):
        for index in range(6):
            self.releases[mbid(900 + index)] = release(mbid(900 + index), date="1999", media=[
                medium(1, track(1, "Song", SONG), format="CD"),
                medium(2, track(1, "Song", SONG), format="Vinyl"),
            ])
        self.import_scrobbles([album_scrobble()])
        pending = self.events()[0]
        self.assertEqual(pending.resolution_status, "pending")
        self.assertEqual(len(pending.resolution_json["reference_scan"]["rejected"]), 6)
        self.now = pending.next_check_us
        self.scheduled()
        self.assertEqual(self.events()[0].resolution_status, "resolved")
        self.assertEqual(self.albums()[0].release_mbid, STANDARD)

    def test_reanchored_working_attempt_invalidates_off_lock_selection(self):
        _, attempt_id = self._owned_album_with_attempt()
        with patch.object(imports, "run_due_resolution"):
            self.import_scrobbles([album_scrobble("Second", timestamp="1767355201")])
        with self.sessions() as session:
            retained = session.get(AlbumAttempt, attempt_id)
            session.commit()
            plans = resolution.prepare_resolution_batch(session, now_us=self.now)
            self.assertEqual(plans[0].selection.working.attempt_id, attempt_id)
            with self.sessions() as other, listening_write(other):
                changed = other.get(AlbumAttempt, attempt_id)
                changed.window_start_us -= 1
                changed.window_end_us -= 1
            with listening_write(session):
                result = resolution.apply_resolution_batch(session, plans, now_us=self.now)
            self.assertNotEqual(retained.window_start_us, plans[0].selection.working.window_start_us)
        self.assertEqual(result.applied, 0)
        self.assertIsNone(self.events()[-1].resolution_json)

    def test_spotify_deluxe_label_with_same_group_links_uses_standard(self):
        self.connect()
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", media=[
            medium(1, track(1, "Third", THIRD), track(2, "Song", SONG), track(3, "Second", SECOND)),
        ])
        play = poll_play("Song")
        play["track"].update({"album": {"id": "fixturealbum", "name": "Record (Deluxe)",
                                       "artists": [{"name": "Artist"}]}, "disc_number": 1, "track_number": 2})
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": STANDARD}},
            {"target-type": "release", "release": {"id": EXPANDED}},
        ])
        with patch.object(spotify, "create_user_spotify_client") as factory:
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            self.scheduled()
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["reference_release_mbid"], STANDARD)
        self.assertEqual(event.resolution_json["matched_position"], [1, 1])
        self.assertIsNone(event.resolution_json["verified_release_mbid"])
        with self.sessions() as session:
            cache = session.scalar(select(AlbumLookupCache).where(AlbumLookupCache.kind == "provider_album"))
            self.assertEqual(cache.status, "verified")
            self.assertIsNone(cache.release_mbid)

    def test_different_verified_releases_in_one_group_can_agree_on_album_identity(self):
        self.connect()
        self.releases[EXPANDED] = release(EXPANDED, title="Record (Deluxe)", media=[
            medium(1, track(1, "Third", THIRD), track(2, "Song", SONG), track(3, "Second", SECOND)),
        ])
        play = poll_play("Song")
        play["track"].update({"album": {"id": "fixturealbum", "name": "Record (Deluxe)",
                                       "artists": [{"name": "Artist"}]}, "disc_number": 1, "track_number": 2})
        self.provider["spotify_album_links"].return_value = self.page([
            {"target-type": "release", "release": {"id": EXPANDED}},
        ])
        native = spotify.parse_recent_play

        def add_musicbrainz(raw, **kwargs):
            candidate = native(raw, **kwargs)
            candidate.supplied_ids["musicbrainz"] = {"release_mbid": STANDARD}
            return candidate

        with patch.object(spotify, "create_user_spotify_client") as factory, patch.object(spotify, "parse_recent_play", add_musicbrainz):
            factory.return_value.account_id.return_value = "spotify-fixture"
            factory.return_value.fetch_recent_plays.return_value = [play]
            self.scheduled()
        event = self.events()[0]
        self.assertEqual(event.resolution_status, "resolved")
        self.assertEqual(event.resolution_json["reference_release_mbid"], STANDARD)
        self.assertEqual(event.resolution_json["matched_position"], [1, 1])
        self.assertIsNone(event.resolution_json["verified_release_mbid"])

    def test_late_evidence_between_two_working_windows_selects_earliest_reference(self):
        start = 1767355200
        self.import_scrobbles([album_scrobble(timestamp=str(start))])
        self.import_scrobbles([album_scrobble(timestamp=str(start + 94 * 3600))])
        self.import_scrobbles([album_scrobble("Second", timestamp=str(start + 47 * 3600))])
        late = next(event for event in self.events() if event.listened_at_us == (start + 47 * 3600) * 1_000_000)
        self.assertEqual(late.resolution_status, "resolved")
        with self.sessions() as session:
            attempts = list(session.scalars(select(AlbumAttempt).order_by(AlbumAttempt.window_start_us)))
            self.assertEqual(len(attempts), 2)
            self.assertIsNotNone(attempts[0].published_at_us)
            self.assertIsNone(attempts[1].published_at_us)

    def test_positive_working_position_takes_priority_over_an_earlier_bonus(self):
        from backend.app.services.metadata.listening_lookup import BatchBudget, ListeningAlbumLookup, SourceRelease
        from backend.app.services.metadata.reference import SongEvidence, WorkingReference, reference_from_release

        earlier = reference_from_release(release(media=[medium(1, track(1, "Song", SONG))]))
        later = reference_from_release(release(EXPANDED, media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND)),
        ]))
        candidates = [WorkingReference(1, 0, 48, earlier), WorkingReference(2, 94, 142, later)]
        lookup = ListeningAlbumLookup(lambda *_: candidates, BatchBudget(), self.now)
        source = SourceRelease(REISSUE, GROUP, reference_from_release(release(REISSUE, media=[
            medium(1, track(1, "Song", SONG), track(2, "Second", SECOND)),
        ])))
        selected = lookup._working(release_group(), (1, 47),
                                   SongEvidence("Second", "Artist", 60_000, (1, 2), SECOND), source)
        self.assertEqual(selected.attempt_id, 2)
