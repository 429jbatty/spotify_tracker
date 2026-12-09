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
from backend.app.clients import lastfm as lastfm_import_client
from backend.app.services.library import manual
from backend.app.services.metadata import entrypoints as metadata_entrypoints, refresh as metadata_refresh
from backend.app.services.auth import entrypoints as auth_operations, profiles
from backend.app.routers import auth, spotify
from backend.app.services.artwork.cache import ArtworkCacheService
from backend.app.services.tracking import spotify as tracking_spotify
from backend.app.services.tracking.spotify import TrackingFailed


class DiagnosticLoggingTests(unittest.TestCase):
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
        with patch.object(tracking_spotify.SpotifyPoll, '_acquire', side_effect=SpotifyException(429, -1, 'rate limit')), capture_logs() as events:
            with self.assertRaises(TrackingFailed):
                tracking_spotify.sync_owned_spotify(AuthorizedProfile(1, 'uuid', 'fixture', 1), open_session=nullcontext)
        failures = [event for event in events if event['event'] == 'spotify_sync_failed']
        self.assertEqual(len(failures), 1)
        self.assertEqual((failures[0]['failure_category'], failures[0]['status_code']), ('rate_limited', 429))
        terminal = next(event for event in events if event['event'] == 'operation_finished')
        self.assertEqual((terminal['failure_category'], terminal['status_code'], terminal['error_type']),
                         ('rate_limited', 429, 'SpotifyException'))

    def test_musicbrainz_exhausted_retries_emit_once(self):
        operation = Mock(side_effect=musicbrainzngs.NetworkError('secret'))
        with patch.object(musicbrainz_client, '_rate_limited_request'), patch.object(musicbrainz_client.time, 'sleep'), capture_logs() as events:
            with self.assertRaises(musicbrainzngs.NetworkError):
                musicbrainz_client._with_retries(operation)
        self.assertEqual(operation.call_count, musicbrainz_client.MAX_RETRIES)
        self.assertEqual([e['event'] for e in events], ['musicbrainz_request_failed'])
        self.assertNotIn('secret', repr(events))

if __name__ == '__main__':
    unittest.main()
