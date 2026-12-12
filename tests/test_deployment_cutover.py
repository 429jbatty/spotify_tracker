"""Exercise the offline cutover with a real populated legacy database."""
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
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
    def fake_commands(self, root):
        """Isolate service, package and login-shell commands from the host."""
        log = root / 'commands'
        for name, body in {
                'sudo': '''if [[ "$1" == -n ]]; then shift; fi
if [[ "$1" == /usr/local/sbin/albumary-service-control ]]; then shift; exec service-control "$@"; fi
exec "$@"''',
                'service-control': '''case "$1" in
stop-timer) exec systemctl stop spotify-tracker-worker.timer ;;
stop-api) exec systemctl stop spotify-tracker-api.service ;;
stop-all) exec systemctl stop spotify-tracker-worker.timer spotify-tracker-api.service spotify-tracker-worker.service ;;
start-api) exec systemctl start spotify-tracker-api.service ;;
start-timer) exec systemctl start spotify-tracker-worker.timer ;;
routine) exec systemd-run -m deploy.listening_cutover routine ;;
backup) if [[ "${FAIL_BACKUP:-0}" == 1 ]]; then echo 'backup failed' >&2; exit 1; fi
        exec systemd-run -m deploy.deployment_backup ;;
migrate) exec systemd-run -m alembic upgrade head ;;
artwork) exec systemd-run -m one_time_scripts._cache_artwork --existing-only ;;
*) exit 2 ;;
esac''',
                'runuser': 'shift 2; [[ "$1" != -- ]] || shift; exec "$@"',
                'bash': 'if [[ "$1" == -lc ]]; then shift; exec /bin/bash -c "$@"; fi; exec /bin/bash "$@"',
                'git': 'exit 0',
                'npm': '''if [[ "$*" == 'run build' ]]; then
mkdir -p dist/assets
printf '<html>fixture</html>' > dist/index.html
printf 'body {}' > dist/assets/new.css
fi''',
                'curl': 'echo curl >> "$COMMAND_LOG"; exit "${FAIL_HEALTH:-0}"',
                'sleep': 'exit 0',
                'systemctl': '''echo "systemctl $*" >> "$COMMAND_LOG"
if [[ "$1" == show && "$*" == *ActiveState* ]]; then echo inactive; fi
if [[ "$1" == show && "$*" == *User* ]]; then echo fixture; fi
if [[ "$1" == start && "$*" == *api* ]]; then echo consumed > "$QUEUED_IMPORT"; fi
exit 0''',
                'systemd-run': '''echo "systemd-run $*" >> "$COMMAND_LOG"
if [[ -n "${PRIVATE_MARKER:-}" ]]; then : > "$PRIVATE_MARKER"; fi
if [[ "${FAIL_CHECK:-0}" == 1 && ( "$*" == *check-resume* || "$*" == *listening_cutover\\ verify* ) ]]; then exit 1; fi
exit 0''',
            }.items():
            path = root / name
            path.write_text('#!/bin/bash\n' + body + '\n')
            path.chmod(0o755)
        env = {**os.environ, 'PATH': str(root) + ':' + os.environ['PATH'],
                   'COMMAND_LOG': str(log), 'QUEUED_IMPORT': str(root / 'queued'), 'FAIL_CHECK': '1'}
        return log, env

    def test_deploy_commit_rejects_invalid_sha_before_service_changes(self):
        script = Path(__file__).resolve().parents[1] / 'deploy/deploy.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log, env = self.fake_commands(root)
            for value in ('main', 'a' * 39, 'A' * 40, 'a' * 40 + ';id'):
                with self.subTest(value=value):
                    result = subprocess.run(['bash', str(script), 'deploy-commit', value],
                                            env=env, capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
            self.assertFalse(log.exists())

    def test_privileged_helpers_reject_unapproved_commands(self):
        root = Path(__file__).resolve().parents[1] / 'deploy'
        for script, arguments in (
            ('privileged-deploy-entrypoint.sh', ['main']),
            ('privileged-deploy-entrypoint.sh', ['a' * 40, 'extra']),
            ('privileged-service-control.sh', ['systemctl', 'start', 'other.service']),
            ('privileged-service-control.sh', ['migrate', '--extra']),
            ('privileged-service-control.sh', ['unknown']),
        ):
            with self.subTest(script=script, arguments=arguments):
                result = subprocess.run(['/bin/bash', str(root / script), *arguments],
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'deployment uses Linux flock and systemd')
    def test_deploy_commit_backs_up_before_updating_and_restarts_after_health(self):
        script = Path(__file__).resolve().parents[1] / 'deploy/deploy.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log, env = self.fake_commands(root)
            target = 'a' * 40
            git = root / 'git'
            git.write_text('''#!/bin/bash
echo "git $*" >> "$COMMAND_LOG"
if [[ "$1" == branch ]]; then echo main; fi
if [[ "$1" == rev-parse ]]; then echo "$TARGET_SHA"; fi
''')
            git.chmod(0o755)
            env.update(FAIL_CHECK='0', TARGET_SHA=target)
            repo = root / 'repo'
            (repo / 'deploy').mkdir(parents=True)
            shutil.copy2(script, repo / 'deploy/deploy.sh')
            (repo / '.venv/bin').mkdir(parents=True)
            python = repo / '.venv/bin/python'
            python.write_text('#!/bin/bash\nexit 0\n')
            python.chmod(0o755)
            (repo / 'frontend').mkdir()
            result = subprocess.run(['bash', str(repo / 'deploy/deploy.sh'), 'deploy-commit', target],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            commands = log.read_text()
            self.assertLess(commands.index('systemctl stop spotify-tracker-api.service'), commands.index('deploy.deployment_backup'))
            self.assertLess(commands.index('deploy.deployment_backup'), commands.index('git merge --ff-only'))
            self.assertLess(commands.index('git merge --ff-only'), commands.index('alembic upgrade head'))
            self.assertLess(commands.index('curl'), commands.index('systemctl start spotify-tracker-worker.timer'))
            log.write_text('')
            env['FAIL_BACKUP'] = '1'
            result = subprocess.run(['bash', str(repo / 'deploy/deploy.sh'), 'deploy-commit', target],
                                    env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('git merge --ff-only', log.read_text())
            self.assertNotIn('systemctl start', log.read_text())

    def test_verify_never_starts_services_and_failed_resume_stays_stopped(self):
        script = Path(__file__).resolve().parents[1] / 'deploy/deploy.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log, env = self.fake_commands(root)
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

    def test_executable_prepare_repairs_public_build_without_relaxing_private_files(self):
        script = Path(__file__).resolve().parents[1] / 'deploy/deploy.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log, env = self.fake_commands(root)
            repo = root / 'repo'
            (repo / 'deploy').mkdir(parents=True)
            shutil.copy2(script, repo / 'deploy/deploy.sh')
            (repo / '.venv/bin').mkdir(parents=True)
            python = repo / '.venv/bin/python'
            python.write_text('#!/bin/bash\nexit 0\n')
            python.chmod(0o755)
            assets = repo / 'frontend/dist/assets'
            assets.mkdir(parents=True)
            for path in (assets.parent, assets):
                path.chmod(0o700)
            old_asset = assets / 'old.css'
            old_asset.write_text('old fixture')
            old_asset.chmod(0o600)
            private = repo / '.env'
            private.write_text('PRIVATE_FIXTURE=true\n')
            private.chmod(0o600)
            marker = root / 'private-checkpoint'
            env.update(FAIL_CHECK='0', PRIVATE_MARKER=str(marker))
            # Execute the actual entry point, with an operator's restrictive mask.
            result = subprocess.run(['/bin/bash', '-c', 'umask 077; exec "$@"', '_',
                                     str(repo / 'deploy/deploy.sh'), 'prepare'],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            for path in (assets.parent, assets):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
            for path in (old_asset, assets / 'new.css', assets.parent / 'index.html'):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            for path in (private, marker):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn('systemctl start', log.read_text())
