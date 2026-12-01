import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from fastapi import HTTPException

import httpx
import musicbrainzngs
from spotipy.exceptions import SpotifyException

from structlog.testing import capture_logs
from structlog.contextvars import bound_contextvars, get_contextvars

from backend.app.authorization import AuthorizedProfile
from backend.app.clients import musicbrainz as musicbrainz_client
from backend.app.schemas import ManualAlbumCreate
from backend.app.services import lastfm_import_client, manual_album_service
from backend.app.services.metadata import entrypoints as metadata_entrypoints, refresh as metadata_refresh
from backend.app.services.metadata import lookup as metadata_lookup
from backend.app.services.auth import entrypoints as auth_operations, profiles
from backend.app.routers import auth, spotify
from backend.app.services.artwork.cache import ArtworkCacheService
from backend.app.services.spotify_tracking import entrypoints
from backend.app.services.spotify_tracking.models import TrackingFailed


class DiagnosticLoggingTests(unittest.TestCase):
    def test_concurrent_manual_lookups_keep_request_context_and_album_identity(self):
        barrier = threading.Barrier(2)
        observed = []
        class Capture:
            def info(self, event, **fields):
                observed.append((event, fields, get_contextvars()))
        def no_candidate(*args, **kwargs):
            barrier.wait(timeout=5)
            return None
        def lookup(request_id, artist):
            with bound_contextvars(request_id=request_id):
                manual_album_service._metadata_record(ManualAlbumCreate(artist=artist, name='Fixture Album'))
        with patch.object(metadata_lookup, 'resolve_musicbrainz_candidate', side_effect=no_candidate), \
             patch.object(metadata_lookup, 'metadata_logger', Capture()):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(lookup, 'request-a', 'Artist A'), pool.submit(lookup, 'request-b', 'Artist B')]
                for future in futures:
                    future.result(timeout=10)
        self.assertEqual({(fields['album_artist'], context['request_id']) for _, fields, context in observed}, {('Artist A', 'request-a'), ('Artist B', 'request-b')})
        self.assertTrue(all(fields['album_title'] == 'Fixture Album' for _, fields, _ in observed))

    def test_manual_metadata_reports_no_match_without_user_input(self):
        with patch.object(manual_album_service, '_metadata_slots') as slots, \
             patch.object(metadata_entrypoints, 'get_album_metadata', return_value={}), \
             capture_logs() as events:
            slots.acquire.return_value = True
            self.assertIsNone(manual_album_service._metadata_record(ManualAlbumCreate(artist='Private Artist', name='Private Album')))
        event = next(e for e in events if e['event'] == 'manual_metadata_fallback')
        self.assertEqual(event['reason'], 'no_match')
        self.assertNotIn('Private', repr(event))

    def test_refresh_reports_committed_success_and_classified_failure(self):
        repository = Mock()
        album = SimpleNamespace(id=4, album_key="A - B", artist="A", name="B", release_group_mbid=None, local_image_path=None)
        profile = AuthorizedProfile(1, "profile-uuid", "listener", 5)
        repository.require_member.return_value = album
        repository.replace_metadata.return_value = {"id": 4}
        with (
            patch.object(metadata_entrypoints, "AlbumLibrary", return_value=repository),
            patch.object(metadata_refresh, "AlbumLibrary", return_value=repository),
            patch.object(metadata_entrypoints, "read_profile_snapshot"),
            patch.object(metadata_refresh, "begin_profile_write"),
            patch.object(metadata_refresh, "catalog_record", return_value={"artist": "A", "name": "B", "label": "Existing"}),
            patch("backend.app.services.metadata.lookup.get_album_metadata") as refresh,
        ):
            refresh.return_value = {"label": None}
            with capture_logs() as events:
                self.assertEqual(metadata_entrypoints.refresh_owned_album(profile, nullcontext, 4), {"id": 4})
            self.assertEqual([(e["event"], e["warning_count"]) for e in events], [("album_metadata_refreshed", 1)])
            repository.replace_metadata.side_effect = RuntimeError("secret URL")
            refresh.return_value = {"artist": "A", "name": "B"}
            with capture_logs() as events:
                with self.assertRaises(RuntimeError):
                    metadata_entrypoints.refresh_owned_album(profile, nullcontext, 4)
        self.assertEqual(events[0]["event"], "album_metadata_refresh_failed")
        self.assertNotIn("secret", repr(events))

    def test_artwork_download_failure_logs_stage_without_url(self):
        with tempfile.TemporaryDirectory() as directory, capture_logs() as events:
            def fail(url):
                raise OSError('https://example.test/?secret=123')
            result = ArtworkCacheService(directory, downloader=fail).cache_album_artwork({'id': 4, 'album_key': 'A - B', 'image_url': 'https://example.test/cover'})
        self.assertFalse(result.cached)
        self.assertEqual((events[0]['event'], events[0]['stage']), ('artwork_cache_failed', 'download'))
        self.assertNotIn('secret', repr(events))


    def test_lastfm_timeout_logged_once_after_retries_without_credentials(self):
        client = Mock()
        client.get.side_effect = httpx.ReadTimeout('secret-value')
        with patch.object(lastfm_import_client.time, 'sleep'), capture_logs() as events:
            with self.assertRaises(ValueError):
                lastfm_import_client._fetch_lastfm_page(client=client, username='private-user', api_key='secret-value', page=3, from_timestamp=None)
        self.assertEqual(client.get.call_count, lastfm_import_client.LASTFM_FETCH_RETRIES)
        self.assertEqual([(e['event'], e['reason'], e['attempts']) for e in events], [('lastfm_request_failed', 'timeout', 3)])
        self.assertNotIn('secret-value', repr(events))
        self.assertNotIn('private-user', repr(events))

    def test_auth_failure_logs_category_without_callback_credentials(self):
        session = Mock()
        with patch.object(auth, 'get_settings', return_value=SimpleNamespace(frontend_origin='https://frontend.test')), \
             patch.object(auth_operations, 'complete_google_sign_in', side_effect=auth_operations.AuthRejected("unavailable", "private")), \
             capture_logs() as events:
            response = auth.google_callback(session, code='secret-code', state='secret-state', error=None)
        self.assertEqual(response.status_code, 303)
        self.assertEqual((events[0]['event'], events[0]['reason']), ('sign_in_failed', 'unavailable'))
        self.assertNotIn('secret', repr(events))
        with capture_logs() as events:
            with self.assertRaises(HTTPException):
                spotify.spotify_callback(Mock(), code='secret-code', state=None)
        self.assertEqual(events[0]['reason'], 'invalid_request')
        self.assertNotIn('secret', repr(events))

    def test_google_success_logs_the_account_id_without_the_bearer(self):
        sessions = Mock()
        with patch.object(auth, 'get_settings', return_value=SimpleNamespace(frontend_origin='https://frontend.test')), \
             patch.object(auth_operations, 'complete_google_sign_in', return_value=(42, 'secret-token')), \
             capture_logs() as events:
            response = auth.google_callback(sessions, code='secret-code', state='secret-state', error=None)
        self.assertEqual(response.status_code, 303)
        self.assertEqual((events[0]['event'], events[0]['account_id']), ('sign_in_succeeded', 42))
        self.assertNotIn('secret', repr(events))

    def test_profile_denial_logs_resolved_ids_without_token(self):
        session = Mock()
        session.scalars.return_value.first.return_value = SimpleNamespace(id=10, owner_account_id=1)
        with patch.object(profiles, 'require_account', return_value=SimpleNamespace(id=2)), capture_logs() as events:
            with self.assertRaises(auth_operations.AuthRejected):
                profiles.require_profile_owner(session, user_slug='private-slug', authorization='Bearer secret')
        self.assertEqual((events[0]['event'], events[0]['user_id'], events[0]['actor_account_id']), ('profile_access_denied', 10, 2))
        self.assertNotIn('secret', repr(events))
        self.assertNotIn('private-slug', repr(events))

    def test_spotify_sync_failure_classifies_rate_limit_on_existing_event(self):
        with patch.object(entrypoints, 'run_tracking', side_effect=SpotifyException(429, -1, 'rate limit')), capture_logs() as events:
            with self.assertRaises(TrackingFailed):
                entrypoints.sync_scheduled_profile('fixture', open_session=nullcontext)
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]['event'], events[0]['failure_category'], events[0]['status_code']), ('spotify_sync_failed', 'rate_limited', 429))

    def test_musicbrainz_exhausted_retries_emit_once(self):
        operation = Mock(side_effect=musicbrainzngs.NetworkError('secret'))
        with patch.object(musicbrainz_client, '_rate_limited_request'), patch.object(musicbrainz_client.time, 'sleep'), capture_logs() as events:
            with self.assertRaises(musicbrainzngs.NetworkError):
                musicbrainz_client._with_retries(operation)
        self.assertEqual(operation.call_count, musicbrainz_client.MAX_RETRIES)
        self.assertEqual([e['event'] for e in events], ['musicbrainz_request_failed'])
        self.assertNotIn('secret', repr(events))

    def test_musicbrainz_spotify_lookup_logs_one_fallback_without_url(self):
        with (
            patch.object(musicbrainzngs, 'search_releases', side_effect=musicbrainzngs.NetworkError('secret')) as search,
            patch.object(musicbrainz_client, '_rate_limited_request') as pace,
            patch.object(musicbrainz_client.time, 'sleep') as sleep,
            capture_logs() as events,
        ):
            self.assertIsNone(musicbrainz_client.search_release_by_spotify_url('https://example.test/?secret=123'))
        self.assertEqual(search.call_count, musicbrainz_client.MAX_RETRIES)
        self.assertEqual(pace.call_count, search.call_count)
        self.assertEqual(sleep.call_count, search.call_count - 1)
        search.assert_called_with(query='url:"https://example.test/?secret=123"', limit=1)
        self.assertEqual([e['event'] for e in events], ['musicbrainz_lookup_fallback'])
        self.assertNotIn('secret', repr(events))


if __name__ == '__main__':
    unittest.main()
