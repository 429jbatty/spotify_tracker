"""Generate a Phase 4 review from real reports and captured real MusicBrainz HTTP.

Rebuild offline: python -m scripts.listening_walkthrough
Capture missing public metadata: python -m scripts.listening_walkthrough --capture-musicbrainz
Check source/data freshness: python -m scripts.listening_walkthrough --check

Selected private input reports and the HTTP cassette remain in ignored data/review.
The generated HTML contains selected listening history, with private fields omitted.
"""

import argparse
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
from io import StringIO
import json
import logging
from pathlib import Path
import re
import socket
import subprocess
from unittest.mock import patch

from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.metadata import entrypoints as metadata

from .captures import INPUTS, RESPONSES, MusicBrainzTape, select_inputs
from .fixtures import Example, stored_event
from .trace import nude_trace

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'docs/review/listening-phase4.html'
TEMPLATE = Path(__file__).with_name('template.html')


def boundaries(example, rows):
    """Run actual acquisition and matching, photographing the four boundaries.

    Args:
        example: Disposable database and sandbox profile.
        rows: Actual captured native reports, with privacy omissions documented.
    """
    example.capture('Real source reports', 'These are selected rows from your actual Spotify export. Their dates, track IDs and music text have not been changed. Private fields are omitted.', stage='source')
    example.acquire(rows)
    example.capture('Raw plays saved', 'The actual ZIP importer committed the selected native reports and its receipt. Matching has not run yet.', stage='acquired')
    example.match()


def examples(inputs, tape):
    """Execute and assert real-data journeys without inventing catalog outcomes.

    Args:
        inputs: Selected actual report values and file/row provenance.
        tape: Exact HTTP capture/replay boundary consumed by the real MB client.
    """
    output = []
    nude = next(row for row in inputs['rainbows'] if row['payload']['master_metadata_track_name'] == 'Nude')
    reckoner = next(row for row in inputs['rainbows'] if row['payload']['master_metadata_track_name'] == 'Reckoner')
    with Example('spotify', 'Your real play of Nude', 'What does the actual March 4 Spotify report become?', tape) as ex:
        boundaries(ex, ex.reports([nude]))
        row = stored_event(ex)
        ex.fixture.assertEqual(row['resolution_status'], 'resolved')
        ex.fixture.assertEqual(row['resolution_json']['matched_position'], [1, 3])
        output.append(ex.data)

    if inputs.get('live'):
        with Example('live', 'Your actual Spotify live report', 'Does the ongoing connection use the same matching pipeline?', tape) as ex:
            ex.acquire_live(inputs['live'])
            ex.fixture.assertEqual(stored_event(ex)['resolution_status'], 'resolved')
            evidence = stored_event(ex)['resolution_json']
            ex.fixture.assertEqual(evidence['matched_position'], [1, 8])
            ex.fixture.assertEqual(evidence['reference_release_mbid'], '66970091-71ab-47a6-a62a-30ee44109fae')
            ex.data['limits'] = ['The selected original US CD reference places Electric Relaxation at disc 1, track 8.']
            output.append(ex.data)

    with Example('session', 'Your actual In Rainbows session', 'What gets saved when all ten real song reports arrive together?', tape) as ex:
        boundaries(ex, ex.reports(inputs['rainbows']))
        rows = ex.data['steps'][-1]['tables']['song_events']
        ex.fixture.assertEqual(len(rows), 10)
        ex.fixture.assertEqual({row['resolution_status'] for row in rows}, {'resolved'})
        ex.fixture.assertEqual(len({tuple(row['resolution_json']['matched_position']) for row in rows}), 10)
        output.append(ex.data)

    with Example('deluxe', 'A real deluxe report', 'What happens when an album and a single share the same artist and title?', tape) as ex:
        boundaries(ex, ex.reports(inputs['deluxe']))
        first, bonus = ex.data['steps'][-1]['tables']['song_events']
        ex.fixture.assertEqual(first['resolution_status'], 'resolved')
        ex.fixture.assertEqual(first['resolution_json']['matched_position'], [1, 1])
        # Do not manufacture an edition ID to force the old synthetic bonus case.
        # The actual export does not supply it; surface the real result instead.
        ex.fixture.assertEqual(bonus['resolution_status'], 'pending')
        ex.fixture.assertEqual(bonus['resolution_json']['reason'], 'album_track_not_corroborated')
        ex.fixture.assertIsNone(bonus['resolution_json'].get('matched_position'))
        ex.data['limits'] = ['MusicBrainz returned a plain Album and Single with the same canonical title and artist. The confirmed Album supplies the standard position for American Idiot; Shoplifter remains pending without sufficient track evidence.', 'The ZIP supplies no Spotify album ID. No ID is invented to force the expected standard/bonus outcome.']
        output.append(ex.data)

    with Example('outage', 'An observed MusicBrainz outage', 'Can the same real report recover after a recorded real HTTP 503?', tape) as ex:
        tape.replay_outage = True
        boundaries(ex, ex.reports([nude]))
        pending = stored_event(ex)
        ex.fixture.assertEqual(pending['resolution_status'], 'pending')
        ex.fixture.assertEqual(pending['resolution_json']['reason'], 'provider_unavailable')
        tape.replay_outage = False
        ex.fixture.now = pending['next_check_us']
        ex.fixture.assertEqual(ex.retry(), [])
        ex.capture('The actual scheduler retries', 'Replay now returns the subsequently captured real successful response. The original event ID and native report remain unchanged; no Spotify connection is present.', stage='saved')
        recovered = stored_event(ex)
        ex.fixture.assertEqual(recovered['id'], pending['id'])
        ex.fixture.assertEqual(recovered['original_report_json'], pending['original_report_json'])
        ex.fixture.assertEqual(recovered['resolution_json']['matched_position'], [1, 3])
        output.append(ex.data)

    with Example('refresh', 'A real refresh and a real late play', 'Does explicit refresh preserve an existing attempt while an older report arrives?', tape) as ex:
        boundaries(ex, ex.reports([nude]))
        f = ex.fixture
        album_id = stored_event(ex)['album_id']
        with f.sessions() as session, listening_write(session):
            ListeningLibraryRepository(session, 1).ensure(album_id, now_us=f.now, origin={'kind': 'manual'})
            attempt = AlbumAttemptRepository(session, 1).create(
                album_id, start_us=stored_event(ex)['listened_at_us'], now_us=f.now, rule_version='review-setup',
            )
            attempt_id = attempt.id
        ex.capture('Existing attempt — explicit setup', 'Only this setup is seeded: the real repository copies the real standard list into an existing attempt. Phase 4 did not automatically create it.', stage='saved')
        pinned = ex.data['steps'][-1]['tables']['album_attempts'][0]['tracklist_json']
        metadata.refresh_owned_album(f.profile, f.sessions, album_id)
        ex.capture('You explicitly refresh metadata', 'This executes the real refresh against the same captured real catalog. No MusicBrainz tracklist change is invented; the attempt keeps its saved copy.', stage='saved')
        native = ex.reports([reckoner])
        ex.capture('Your older Reckoner report arrives', 'This actual report was played inside that March 4 window, but is now imported after the window expired.', stage='source')
        ex.acquire(native)
        ex.capture('The late native report is saved', 'The same real ZIP acquisition path stores this report before matching.', stage='acquired')
        ex.match()
        late = stored_event(ex, 1)
        ex.fixture.assertEqual(late['resolution_json']['pinned_attempt_id'], attempt_id)
        ex.fixture.assertEqual(late['resolution_json']['matched_position'], [1, 7])
        ex.fixture.assertEqual(ex.data['steps'][-1]['tables']['album_attempts'][0]['tracklist_json'], pinned)
        ex.data['limits'] = ['The capture contains no actual catalog change. This example proves the explicit refresh and late-play paths, not behavior under an invented reordered catalog.']
        output.append(ex.data)
    return output


def fingerprint():
    """Hash application code, this runner and reused integration-fixture sources."""
    paths = list((ROOT / 'backend/app').rglob('*.py')) + list(Path(__file__).parent.glob('*.py')) + [TEMPLATE]
    paths += [ROOT / 'tests' / name for name in ('test_listening_ingestion.py', 'listening_persistence_fixture.py')]
    hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(paths)}
    return {'digest': hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(), 'files': hashes}


def data_fingerprint():
    """Identify the exact real-input selection and raw HTTP cassette used."""
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in (INPUTS, RESPONSES)}


def main():
    """Build the local review or verify that its source and input captures are current."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--capture-musicbrainz', action='store_true', help='Fetch only missing public MB responses; default replay is offline')
    parser.add_argument('--select-spotify-history', type=Path, help='Reselect the review reports from a local export directory')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if args.select_spotify_history:
        select_inputs(args.select_spotify_history)
    if not INPUTS.exists():
        raise SystemExit('Real local captures are missing: data/review/phase4/real-inputs.json')
    before = fingerprint()
    if args.check:
        match = re.search(r'<script id="run-data" type="application/json">(.*?)</script>', args.output.read_text(), re.S)
        data = json.loads(match[1]) if match else {}
        if data.get('source') != before or data.get('data_fingerprint') != data_fingerprint():
            raise SystemExit('Walkthrough is stale. Regenerate with: python -m scripts.listening_walkthrough')
        print('Walkthrough matches the current source and real-data captures.')
        return
    inputs = json.loads(INPUTS.read_text())
    tape = MusicBrainzTape(capture=args.capture_musicbrainz)
    logs = StringIO()
    previous_disable = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with redirect_stdout(logs), redirect_stderr(logs), ExitStack() as stack:
            if not args.capture_musicbrainz:
                stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('Offline review attempted network access')))
            stack.enter_context(patch.dict('os.environ', {'ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN': ''}))
            stack.enter_context(tape.transport())
            runs = examples(inputs, tape)
    except BaseException:
        print(logs.getvalue()[-6000:])
        raise
    finally:
        logging.disable(previous_disable)
    assert fingerprint() == before, 'Source changed during capture; regenerate against a stable working tree'
    manifest = {'source': before, 'data_fingerprint': data_fingerprint(), 'capture_limits': inputs['limits'],
                'generated_at': datetime.now(timezone.utc).isoformat(),
                'git_head': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                'examples': runs, 'musicbrainz_http': tape.records, 'provider_catalog': tape.catalog(),
                'nude_trace': nude_trace(next(run for run in runs if run['id'] == 'spotify'), tape.records)}
    payload = json.dumps(manifest, default=lambda value: value.hex() if isinstance(value, bytes) else str(value)).replace('<', '\\u003c')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(TEMPLATE.read_text().replace('__RUN_DATA__', payload))
    args.output.chmod(0o600)  # This local artifact contains selected actual listening history.
    print(f'Generated {args.output}: {len(runs)} real-data examples, {sum(len(run["steps"]) for run in runs)} captured steps; {tape.network_calls} live public MB requests.')


if __name__ == '__main__':
    main()
