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
    @staticmethod
    def mock_service_control():
        # Use the real fixed-operation allowlist with local command stubs.
        helper = Path(__file__).resolve().parents[1] / 'deploy/privileged-service-control.sh'
        return '\n'.join(line.replace('exec /usr/bin/', 'exec ') for line in helper.read_text().splitlines()
                         if not line.startswith('export PATH='))

    def fake_commands(self, root):
        """Isolate service, package and login-shell commands from the host."""
        log = root / 'commands'
        for name, body in {
                'sudo': '''if [[ "$1" == -n ]]; then shift; fi
if [[ "$1" == /usr/local/sbin/albumary-service-control ]]; then shift; exec service-control "$@"; fi
exec "$@"''',
                'service-control': self.mock_service_control(),
                'runuser': 'shift 2; [[ "$1" != -- ]] || shift; exec "$@"',
                'bash': 'if [[ "$1" == -lc ]]; then shift; exec /bin/bash -c "$@"; fi; exec /bin/bash "$@"',
                'git': '''echo "git $*" >> "$COMMAND_LOG"
if [[ "$1" == branch ]]; then echo main; fi
if [[ "$1" == rev-parse ]]; then
    if [[ -f "$COMMAND_LOG.updated" ]]; then echo "$TARGET_SHA"; else echo "$OLD_SHA"; fi
fi
if [[ "$1" == merge ]]; then
    touch "$COMMAND_LOG.updated"
    exit "${FAIL_UPDATE:-0}"
fi''',
                'npm': '''if [[ "$*" == 'run build' ]]; then
mkdir -p dist/assets
printf '<html>fixture</html>' > dist/index.html
printf 'body {}' > dist/assets/new.css
fi''',
                'curl': '''echo "curl $*" >> "$COMMAND_LOG"
if [[ -f "$QUEUED_IMPORT" && "$*" == *recent-listens* ]]; then exit "${FAIL_READ:-0}"; fi
exit "${FAIL_HEALTH:-0}"''',
                'sleep': 'exit 0',
                'systemctl': '''echo "systemctl $*" >> "$COMMAND_LOG"
if [[ "$1" == show && "$*" == *LoadState* ]]; then
    if [[ "$*" == *matcher.service || "$*" == *matcher.timer ]]; then echo "${MATCHER_LOAD:-loaded}"; else echo loaded; fi
fi
if [[ "$1" == list-jobs && "$*" == *matcher.service && "${MATCHER_JOB:-0}" == 1 ]]; then echo queued; fi
if [[ "$1" == show && "$*" == *ActiveState* ]]; then
    case "$*" in
        *matcher.timer) echo "${MATCHER_TIMER_STATE:-inactive}" ;;
        *worker.timer) echo "${TIMER_STATE:-active}" ;;
        *api.service) echo "${API_STATE:-active}" ;;
        *matcher.service) echo "${MATCHER_STATE:-inactive}" ;;
        *worker.service)
            if [[ "${SIGNAL_DRAIN:-0}" == 1 ]]; then kill -TERM "$DEPLOY_PID"; fi
            echo "${WORKER_STATE:-inactive}" ;;
    esac
fi
if [[ "$1" == show && "$*" == *User* ]]; then echo fixture; fi
if [[ "$1" == start && "$*" == *api* ]]; then echo consumed > "$QUEUED_IMPORT"; fi
if [[ "$1" == start && "$*" == *timer* ]]; then exit "${FAIL_TIMER:-0}"; fi
exit 0''',
                'systemd-run': '''echo "systemd-run $*" >> "$COMMAND_LOG"
if [[ -n "${PRIVATE_MARKER:-}" ]]; then : > "$PRIVATE_MARKER"; fi
case "$*" in
    *deployment_backup)
        if [[ "${SIGNAL_BACKUP:-0}" == 1 ]]; then kill -TERM "$DEPLOY_PID"; fi
        if [[ "${CHANGE_HEAD:-0}" == 1 ]]; then touch "$COMMAND_LOG.updated"; fi
        touch "$COMMAND_LOG.backup"
        exit "${FAIL_BACKUP:-0}" ;;
    *deployment_backup*preflight) exit "${FAIL_SPACE:-0}" ;;
    *deployment_backup*recovery-check) exit "${FAIL_RECOVERY_CHECK:-0}" ;;
    *deployment_backup*rotate) exit "${FAIL_ROTATE:-0}" ;;
    *listening_cutover*routine)
        if [[ -f "$COMMAND_LOG.backup" ]]; then exit "${FAIL_RECHECK:-0}"; fi
        exit "${FAIL_ROUTINE:-0}" ;;
esac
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

    def deploy_commit(self, **overrides):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        log, env = self.fake_commands(root)
        env.update(FAIL_CHECK='0', TARGET_SHA='a' * 40, OLD_SHA='b' * 40, **overrides)
        if not shutil.which('flock'):
            # macOS lacks the Linux flock executable.
            lock = root / 'flock'
            lock.write_text('#!/bin/bash\n[[ "$*" == "-n 9" ]]\n')
            lock.chmod(0o755)
        repo = root / 'repo'
        (repo / 'deploy').mkdir(parents=True)
        scripts = Path(__file__).resolve().parents[1] / 'deploy'
        shutil.copy2(scripts / 'recovery.sh', repo / 'deploy')
        # Fail the drain deadline immediately if a worker remains active.
        script = repo / 'deploy/deploy.sh'
        script.write_text((scripts / 'deploy.sh').read_text().replace('WORKER_DRAIN_SECONDS=300',
                                                                      'WORKER_DRAIN_SECONDS=0'))
        (repo / '.venv/bin').mkdir(parents=True)
        python = repo / '.venv/bin/python'
        python.write_text('#!/bin/bash\nexit 0\n')
        python.chmod(0o755)
        (repo / 'frontend').mkdir()
        result = subprocess.run(['/bin/bash', '-c', 'export DEPLOY_PID=$$; exec /bin/bash "$@"', '_',
                                 str(script), 'deploy-commit', env['TARGET_SHA']],
                                env=env, capture_output=True, text=True, timeout=15)
        return result, log.read_text()

    def test_deploy_commit_orders_preflight_backup_startup_and_rotation(self):
        result, commands = self.deploy_commit()
        self.assertEqual(result.returncode, 0, result.stderr)
        cursor = 0
        for step in (
                'listening_cutover routine', 'deployment_backup preflight', '/api/public/recent-listens',
                'systemctl stop spotify-tracker-worker.timer', 'list-jobs', 'systemctl stop spotify-tracker-api',
                'listening_cutover routine', 'deploy.deployment_backup\n', 'git merge --ff-only',
                'alembic upgrade head', 'systemctl start spotify-tracker-api', 'curl',
                '/api/public/recent-listens', 'systemctl start spotify-tracker-worker.timer',
                'deployment_backup rotate'):
            cursor = commands.index(step, cursor) + len(step)

    def test_preflight_failure_does_not_stop_services(self):
        for option in ('FAIL_SPACE', 'FAIL_ROUTINE', 'FAIL_HEALTH', 'API_STATE'):
            with self.subTest(option=option):
                result, commands = self.deploy_commit(**{option: '1' if option != 'API_STATE' else 'inactive'})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('systemctl stop', commands)
                self.assertNotIn('systemctl start', commands)
                self.assertNotIn('git merge --ff-only', commands)

    def test_destination_failure_validates_and_recovers_previous_release_but_fails_deploy(self):
        result, commands = self.deploy_commit(FAIL_BACKUP='75')
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn('ALBUMARY_DEPLOY_RECOVERED', result.stderr)
        self.assertNotIn('git merge --ff-only', commands)
        self.assertNotIn('deployment_backup rotate', commands)
        recovery = commands.split('deploy.deployment_backup\n')[1]
        self.assertLess(recovery.index('listening_cutover routine'), recovery.index('recovery-check'))
        self.assertLess(recovery.index('recovery-check'), recovery.index('systemctl start spotify-tracker-api'))
        self.assertLess(recovery.index('/api/public/recent-listens'), recovery.index('systemctl start spotify-tracker-worker.timer'))

    def test_restore_only_services_that_were_active(self):
        for api in ('active', 'inactive'):
            with self.subTest(api=api):
                result, commands = self.deploy_commit(FAIL_BACKUP='75', API_STATE=api, TIMER_STATE='inactive')
                self.assertEqual(result.returncode, 75)
                self.assertNotIn('systemctl start spotify-tracker-worker.timer', commands)
                self.assertEqual('systemctl start spotify-tracker-api' in commands, api == 'active')

    def test_drain_timeout_and_cancel_keep_api_running_and_restore_timer(self):
        for prompt in ({'WORKER_STATE': 'active'}, {'SIGNAL_DRAIN': '1'}):
            with self.subTest(prompt=prompt):
                result, commands = self.deploy_commit(**prompt)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ALBUMARY_DEPLOY_RECOVERED', result.stderr)
                self.assertNotIn('systemctl stop spotify-tracker-api', commands)
                self.assertIn('systemctl start spotify-tracker-worker.timer', commands)
                self.assertNotIn('git merge --ff-only', commands)

    def test_matcher_drains_before_api_stop_and_backup(self):
        result, commands = self.deploy_commit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(commands.index('list-jobs --no-pager --no-legend spotify-tracker-matcher.service'),
                        commands.index('systemctl stop spotify-tracker-api'))
        for option in ('MATCHER_STATE', 'MATCHER_JOB'):
            with self.subTest(option=option):
                result, commands = self.deploy_commit(**{option: 'active' if option == 'MATCHER_STATE' else '1'})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('systemctl stop spotify-tracker-api', commands)
                self.assertNotIn('deploy.deployment_backup\n', commands)

    def test_running_matcher_timer_fails_closed(self):
        result, commands = self.deploy_commit(MATCHER_TIMER_STATE='active')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('systemctl start', commands)
        self.assertNotIn('deploy.deployment_backup\n', commands)

    def test_matcher_absent_is_compatible_but_unknown_load_fails_closed(self):
        result, commands = self.deploy_commit(MATCHER_LOAD='not-found')
        self.assertEqual(result.returncode, 0, result.stderr)
        result, commands = self.deploy_commit(MATCHER_LOAD='error')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('systemctl start', commands)
        self.assertNotIn('deploy.deployment_backup\n', commands)

    def test_uncertain_backup_and_partial_update_do_not_restart(self):
        for option in ('FAIL_BACKUP', 'SIGNAL_BACKUP', 'FAIL_UPDATE'):
            with self.subTest(option=option):
                result, commands = self.deploy_commit(**{option: '1'})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('systemctl start', commands)
                self.assertNotIn('recovery-check', commands)
                self.assertNotIn('ALBUMARY_DEPLOY_RECOVERED', result.stderr)

    def test_recovery_guards_prevent_unsafe_restart(self):
        for option in ('CHANGE_HEAD', 'FAIL_RECHECK', 'FAIL_RECOVERY_CHECK', 'FAIL_READ'):
            with self.subTest(option=option):
                result, commands = self.deploy_commit(FAIL_BACKUP='75', **{option: '1'})
                self.assertEqual(result.returncode, 75)
                self.assertIn('ALBUMARY_DEPLOY_RECOVERY_FAILED', result.stderr)
                self.assertNotIn('systemctl start spotify-tracker-worker.timer', commands)
                if option == 'FAIL_READ':
                    self.assertEqual(commands.count('systemctl stop spotify-tracker-api'), 2)
                else:
                    self.assertNotIn('systemctl start', commands)

    def test_recovery_timer_failure_reports_failure_and_preserves_restored_api(self):
        result, commands = self.deploy_commit(FAIL_BACKUP='75', FAIL_TIMER='1')
        self.assertEqual(result.returncode, 75)
        self.assertIn('ALBUMARY_DEPLOY_RECOVERY_FAILED', result.stderr)
        self.assertIn('systemctl start spotify-tracker-api', commands)
        self.assertNotIn('systemctl stop', commands.split('systemctl start spotify-tracker-api')[1])

    def test_failed_database_read_after_update_stops_new_api_without_rotation(self):
        result, commands = self.deploy_commit(FAIL_READ='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('systemctl stop spotify-tracker-worker.timer spotify-tracker-api.service', commands)
        self.assertNotIn('systemctl start spotify-tracker-worker.timer', commands)
        self.assertNotIn('deployment_backup rotate', commands)

    def test_rotation_failure_does_not_take_down_healthy_new_release(self):
        result, commands = self.deploy_commit(FAIL_ROTATE='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('systemctl stop', commands.split('deployment_backup rotate')[1])
        self.assertNotIn('recovery-check', commands)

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
