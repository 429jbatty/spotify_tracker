"""Exercise the offline cutover with a real populated legacy database."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import listening_cutover as cutover
from backend.app.database.engine import get_engine
from tests.listening_persistence_fixture import upgrade


class DeploymentCutoverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'old.sqlite'
        self.engine = get_engine('sqlite:///' + str(self.db))
        self.addCleanup(self.engine.dispose)
        upgrade(self.engine, '0001')
        with self.engine.begin() as c:
            c.exec_driver_sql("INSERT INTO users (id,slug,display_name,is_active,spotify_sync_enabled) VALUES (1,'fixture','Fixture',1,0)")
            c.exec_driver_sql("INSERT INTO albums (id,album_key,artist,name,release_group_mbid,source,entry_source,metadata_json) VALUES (1,'Artist - Album','Artist','Album','e41116e8-b689-4215-b0fe-38724aa385f4','musicbrainz','manual','{}')")
            c.exec_driver_sql("INSERT INTO user_albums (id,user_id,album_id,your_tags,rating,notes) VALUES (1,1,1,'[]',4,'Keep')")
            c.exec_driver_sql("INSERT INTO album_listens (id,user_id,album_id,listened_at,source) VALUES (1,1,1,'2026-01-01','manual')")
        self.state = self.root / 'checkpoint'
        self.patches = [patch.object(cutover, 'STATE', self.state), patch.object(cutover, 'database', return_value=self.db),
                        patch.object(cutover, 'code', return_value={'commit': 'fixture', 'environment': 'fixture'})]
        for item in self.patches:
            item.start(); self.addCleanup(item.stop)

    def test_cli_does_not_print_exception_payload(self):
        import subprocess
        import sys

        secret = 'private-row-example'
        result = subprocess.run([sys.executable, '-m', 'deploy.listening_cutover', secret],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('KeyError', result.stderr)
        self.assertNotIn(secret, result.stderr)
        self.assertNotIn(secret, result.stdout)

    def test_real_reconciliation_and_stale_database_block_resume(self):
        cutover.prepare()
        with self.assertRaises(ValueError):
            cutover.check_resume()
        upgrade(self.engine, '0004')
        cutover.capture_baseline()
        upgrade(self.engine)
        cutover.verify_cutover()
        cutover.check_resume()
        with self.engine.begin() as c:
            c.exec_driver_sql("UPDATE user_albums SET notes='changed'")
        with self.assertRaises(ValueError):
            cutover.check_resume()
        with self.assertRaises(AssertionError):
            cutover.verify_cutover()
        with self.assertRaises(ValueError):
            cutover.check_resume()

    def test_missing_state_and_changed_backup_fail_closed(self):
        with self.assertRaises(FileNotFoundError):
            cutover.routine()
        cutover.prepare()
        upgrade(self.engine, '0004')
        cutover.capture_baseline()
        upgrade(self.engine)
        cutover.verify_cutover()
        with (self.state / 'before.sqlite').open('ab') as backup:
            backup.write(b'changed')
        with self.assertRaises(ValueError):
            cutover.check_resume()
        (self.state / 'state.json').unlink()
        with self.assertRaises(FileNotFoundError):
            cutover.check_resume()

    def test_resume_consumes_verification(self):
        cutover.prepare()
        upgrade(self.engine, '0004')
        cutover.capture_baseline()
        upgrade(self.engine)
        cutover.verify_cutover()
        cutover.check_resume()
        cutover.resumed()
        cutover.routine()
        with self.assertRaises(ValueError):
            cutover.check_resume()
        self.assertEqual(json.loads((self.state / 'state.json').read_text())['stage'], 'resumed')


class DeploymentServiceBoundaryTests(unittest.TestCase):
    def test_verify_never_starts_services_and_failed_resume_stays_stopped(self):
        import os
        import subprocess

        script = Path(__file__).resolve().parents[1] / 'deploy/deploy.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / 'commands'
            for name, body in {
                'sudo': 'if [[ "$1" == -n ]]; then shift; fi; exec "$@"',
                'curl': 'echo curl >> "$COMMAND_LOG"; exit "${FAIL_HEALTH:-0}"',
                'sleep': 'exit 0',
                'systemctl': '''echo "systemctl $*" >> "$COMMAND_LOG"
if [[ "$1" == show && "$*" == *ActiveState* ]]; then echo inactive; fi
if [[ "$1" == show && "$*" == *User* ]]; then echo fixture; fi
if [[ "$1" == start && "$*" == *api* ]]; then echo consumed > "$QUEUED_IMPORT"; fi
exit 0''',
                'systemd-run': '''echo "systemd-run $*" >> "$COMMAND_LOG"
if [[ "${FAIL_CHECK:-0}" == 1 && ( "$*" == *check-resume* || "$*" == *listening_cutover\\ verify* ) ]]; then exit 1; fi
exit 0''',
            }.items():
                path = root / name
                path.write_text('#!/usr/bin/env bash\n' + body + '\n')
                path.chmod(0o755)
            env = {**os.environ, 'PATH': str(root) + ':' + os.environ['PATH'],
                   'COMMAND_LOG': str(log), 'QUEUED_IMPORT': str(root / 'queued'), 'FAIL_CHECK': '1'}
            for mode in ('verify', 'resume'):
                result = subprocess.run(['bash', str(script), mode], env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('systemctl start', log.read_text())
            self.assertFalse((root / 'queued').exists())
            log.write_text('')
            env['FAIL_CHECK'] = '0'
            env['FAIL_HEALTH'] = '1'
            result = subprocess.run(['bash', str(script), 'resume'], env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            commands = log.read_text()
            self.assertNotIn('systemctl start spotify-tracker-worker.timer', commands)
            self.assertIn('systemctl stop spotify-tracker-worker.timer spotify-tracker-api.service spotify-tracker-worker.service', commands)
            log.write_text('')
            env['FAIL_HEALTH'] = '0'
            result = subprocess.run(['bash', str(script), 'resume'], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            commands = log.read_text()
            self.assertLess(commands.index('check-resume'), commands.index('systemctl start spotify-tracker-api.service'))
            self.assertLess(commands.index('curl'), commands.index('systemctl start spotify-tracker-worker.timer'))
