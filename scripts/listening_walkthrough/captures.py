"""Capture/replay real public MusicBrainz HTTP responses, never matching decisions."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

import requests

from backend.app.clients import musicbrainz as mb

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / 'data/review/phase4'
INPUTS = DATA_DIR / 'real-inputs.json'
RESPONSES = DATA_DIR / 'musicbrainz-captures.json'
# Bound one explicit capture run even if later client changes add more lookups.
MAX_CAPTURE_REQUESTS = 32
# Device/network/account details are unnecessary for demonstrating song matching.
PRIVATE_FIELDS = {'ip_addr', 'ip_addr_decrypted', 'ip_address', 'ipAddress', 'ipAddr',
                  'username', 'device_id', 'deviceId', 'platform'}


def redact(value, omitted=None):
    """Omit private fields without altering remaining provider values.

    Args:
        value: Native provider data or retained envelope being copied locally.
        omitted: Optional set collecting the names of omitted fields.
    """
    omitted = omitted if omitted is not None else set()
    if isinstance(value, dict):
        omitted.update(key for key in value if key in PRIVATE_FIELDS)
        return {key: redact(item, omitted) for key, item in value.items() if key not in PRIVATE_FIELDS}
    if isinstance(value, list):
        return [redact(item, omitted) for item in value]
    return value


def select_inputs(history):
    """Select actual Spotify rows for review, preserving dates, titles and IDs.

    Args:
        history: Directory containing the user's original audio-history JSON files.
    """
    records = []
    for path in sorted(history.glob('Streaming_History_Audio*.json')):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        for index, row in enumerate(json.loads(path.read_text())):
            artist, album = row.get('master_metadata_album_artist_name'), row.get('master_metadata_album_album_name')
            if row.get('ms_played', 0) < 30_000:
                continue
            if not ((artist == 'Radiohead' and album == 'In Rainbows') or
                    (artist == 'Green Day' and album == 'American Idiot - Deluxe')):
                continue
            omitted = set()
            records.append({'payload': redact(row, omitted), 'provenance': {
                'file': path.name, 'row_index': index, 'file_sha256': digest,
                'omitted_fields': sorted(omitted), 'selection': 'Unchanged source values; private fields omitted',
            }})
    rainbows = [row for row in records if row['payload']['master_metadata_album_artist_name'] == 'Radiohead']
    last_day = max(row['payload']['ts'][:10] for row in rainbows)
    session = sorted((row for row in rainbows if row['payload']['ts'].startswith(last_day)), key=lambda row: row['payload']['ts'])
    deluxe = next(row for row in reversed(records) if row['payload']['master_metadata_track_name'] == 'American Idiot')
    bonus = next(row for row in reversed(records) if row['payload']['master_metadata_track_name'] == 'Shoplifter')
    result = {'captured_at': datetime.now(timezone.utc).isoformat(), 'rainbows': session,
              'deluxe': [deluxe, bonus], 'limits': [
                  'No native Last.fm reports in the saved backup. The configured key returned API error 33 (Pro required).',
                  'Existing attempts are explicitly seeded through the real repository for the advanced example.',
                  'No catalog change is invented: explicit refresh replays the same captured real MusicBrainz data.',
              ]}
    live_file = DATA_DIR / 'spotify-recent-real.json'
    if live_file.exists():
        live = json.loads(live_file.read_text())
        omitted = set()
        native = redact(live['payload']['items'][0], omitted)
        if native.get('context'):
            native.pop('context'); omitted.add('context')
        result['live'] = {'account_id': live['account_id'], 'payload': native, 'provenance': {
            'endpoint': 'GET /v1/me/player/recently-played', 'response_item_index': 0,
            'file': live_file.name, 'file_sha256': hashlib.sha256(live_file.read_bytes()).hexdigest(),
            'omitted_fields': sorted(omitted), 'selection': 'One unchanged actual item from the captured Spotify page',
        }}
    result['limits'].append('Sandbox profiles and inert credentials are setup only, not captured user accounts or OAuth tokens.')
    INPUTS.parent.mkdir(parents=True, exist_ok=True)
    INPUTS.write_text(json.dumps(result, indent=2))
    INPUTS.chmod(0o600)
    return result


class MusicBrainzTape:
    """An exact-request HTTP cassette with an explicit opt-in live capture mode."""

    def __init__(self, *, capture=False):
        self.capture = capture
        self.records = json.loads(RESPONSES.read_text()) if RESPONSES.exists() else []
        self.used = []
        self.replay_outage = False
        self.network_calls = 0

    @staticmethod
    def key(method, url, params):
        """Use the complete public request identity, including includes and limits.

        Args:
            method: HTTP method supplied by requests.
            url: Actual MusicBrainz URL.
            params: Actual application query parameters.
        """
        return method.upper(), url, json.dumps(params or {}, sort_keys=True)

    @contextmanager
    def transport(self):
        """Replay through the actual client parser; block all other HTTP destinations."""
        original = requests.sessions.Session.request
        pace = mb._rate_limited_request

        def request(session, method, url, **kwargs):
            if method.upper() != 'GET' or urlsplit(url).netloc != 'musicbrainz.org' or not url.startswith('https://'):
                raise AssertionError('Review capture permits only public MusicBrainz GET requests')
            key = self.key(method, url, kwargs.get('params'))
            choices = [r for r in self.records if self.key(r['method'], r['url'], r.get('params')) == key]
            failure = next((r for r in choices if r['status'] == 503), None)
            record = failure if self.replay_outage and failure else next((r for r in choices if r['status'] in (200, 404)), None)
            if record is None and choices and not self.capture:
                record = choices[-1]  # A recorded real failure is valid replay evidence too.
            if record is None:
                if not self.capture:
                    raise AssertionError(f'Uncaptured MusicBrainz request: {url}; regenerate with --capture-musicbrainz')
                if self.network_calls >= MAX_CAPTURE_REQUESTS:
                    raise AssertionError(f'Review capture reached its {MAX_CAPTURE_REQUESTS}-request safety bound')
                pace()
                response = original(session, method, url, **kwargs)
                self.network_calls += 1
                record = {'method': method, 'url': url, 'params': kwargs.get('params', {}),
                          'status': response.status_code, 'content_type': response.headers.get('Content-Type'),
                          'captured_at': datetime.now(timezone.utc).isoformat(), 'body': response.text}
                self.records.append(record)
                RESPONSES.parent.mkdir(parents=True, exist_ok=True)
                RESPONSES.write_text(json.dumps(self.records, indent=2))
            self.used.append({'operation': url.split('/ws/2/')[-1], 'url': url, 'params': kwargs.get('params', {}),
                              'status': record['status'], 'response_sha256': hashlib.sha256(record['body'].encode()).hexdigest(),
                              'transport': 'Captured real HTTP response'})
            response = requests.Response()
            response.status_code, response._content, response.url = record['status'], record['body'].encode(), url
            response.headers['Content-Type'] = record.get('content_type') or 'application/xml'
            return response

        with patch.object(requests.sessions.Session, 'request', request), patch.object(mb, '_rate_limited_request', lambda: None):
            yield self

    def catalog(self):
        """Project actual captured response bodies for the HTML evidence panel."""
        groups, releases = {}, {}
        for row in self.records:
            if row['status'] != 200 or not row['body'].lstrip().startswith('<'):
                continue
            parsed = mb.musicbrainzngs.mb_parser_xml(row['body'].encode())
            for group in parsed.get('release-group-list', []):
                groups[group['id']] = group
            if 'release-group' in parsed:
                group = parsed['release-group']; groups[group['id']] = group
            if 'release' in parsed:
                release = parsed['release']; releases[release['id']] = release
        return {'groups': groups, 'releases': releases, 'note': 'Decoded real HTTP responses, no invented catalog IDs or tracklists'}
