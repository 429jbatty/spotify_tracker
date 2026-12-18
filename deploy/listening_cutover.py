"""Offline listening-model cutover evidence. Run only with all writers stopped."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from backend.app.database.engine import get_engine, sqlite_file_path
from one_time_scripts.listening_migration.preflight import inventory
from one_time_scripts.listening_migration.reconcile_checks import capture, verify
from one_time_scripts.listening_migration.replay import check_mapping_replay

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / 'data' / 'listening-cutover'


def database():
    """Return the configured existing SQLite file without creating it."""
    engine = get_engine()
    try:
        path = sqlite_file_path(engine.url)
    finally:
        engine.dispose()
    if path is None or not path.is_file():
        raise ValueError('Expected an existing file-backed database')
    return path.resolve()


def digest(path):
    """Hash a file without loading it into memory.

    Args:
        path: File to hash.
    """
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def code():
    """Identify a clean tracked checkout and its service configuration."""
    subprocess.run(['git', 'diff', '--quiet', 'HEAD', '--'], cwd=ROOT, check=True)
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    return {'commit': commit, 'environment': digest(ROOT / '.env')}


def load():
    """Read the durable checkpoint; a missing or damaged file fails closed."""
    return json.loads((STATE / 'state.json').read_text())


def save(state):
    """Replace checkpoint atomically while retaining private permissions.

    Args:
        state: Checkpoint data to persist.
    """
    path = STATE / 'state.tmp'
    path.write_text(json.dumps(state, indent=2))
    os.chmod(path, 0o600)
    path.replace(STATE / 'state.json')


def revision(path):
    """Read the current Alembic revision without changing the database.

    Args:
        path: Database file to inspect.
    """
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as connection:
        row = connection.execute("SELECT name FROM sqlite_master WHERE name='alembic_version'").fetchone()
        return connection.execute('SELECT version_num FROM alembic_version').fetchone()[0] if row else 'unversioned'


def prepare():
    """Back up and inventory the frozen 0001 database before migration."""
    db = database()
    identity = code()
    if revision(db) != '0001':
        raise ValueError('Cutover requires the reviewed 0001 database; see adoption procedure')
    STATE.mkdir(mode=0o700, parents=True, exist_ok=False)
    backup = STATE / 'before.sqlite'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
    os.chmod(backup, 0o600)
    with closing(sqlite3.connect(backup)) as check:
        if check.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or check.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Fresh 0001 backup failed integrity or foreign-key checks')
    save({'stage': 'backed_up', 'database': str(db), 'backup_hash': digest(backup), 'code': identity})
    print('Fresh 0001 backup captured; services remain stopped.')


def capture_baseline():
    """Capture and inventory the actual target after its 0004 upgrade."""
    state = load()
    if state['stage'] != 'backed_up':
        raise ValueError('No fresh 0001 backup')
    db = binding(state)
    if revision(db) != '0004':
        raise ValueError('Expected the target at revision 0004')
    baseline = STATE / 'baseline-0004.sqlite'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as source, closing(sqlite3.connect(baseline)) as target:
        source.backup(target)
    os.chmod(baseline, 0o600)
    summary = inventory(baseline, STATE / 'preflight')
    if summary['quick_check'] != ['ok'] or summary['fk_violations'] or summary['blocking_exceptions']:
        raise ValueError('Preflight failed; inspect private reports and keep services stopped')
    if not __debug__:
        raise RuntimeError('Preflight requires Python assertions enabled')
    replay = check_mapping_replay(STATE / 'preflight')
    state.update(stage='prepared', baseline_hash=digest(baseline), replay=replay,
                 legacy_listens=summary['counters'].get('legacy_listens', 0),
                 legacy_memberships=summary['counters'].get('legacy_memberships_unknown_added_at', 0))
    save(state)
    print('Fresh 0004 baseline and preflight passed; services remain stopped.')


def binding(state):
    """Reject a different database, backup, checkout, or environment.

    Args:
        state: Previously saved checkpoint binding.
    """
    db = database()
    if str(db) != state['database'] or digest(STATE / 'before.sqlite') != state['backup_hash'] or ('baseline_hash' in state and digest(STATE / 'baseline-0004.sqlite') != state['baseline_hash']) or code() != state['code']:
        raise ValueError('Checkpoint inputs changed; services must remain stopped')
    return db


def verify_cutover():
    """Compare migrated records against the fresh pre-migration backup."""
    if not __debug__:
        raise RuntimeError('Reconciliation requires Python assertions enabled')
    state = load()
    if state['stage'] not in ('prepared', 'verified'):
        raise ValueError('No prepared checkpoint')
    state['stage'] = 'prepared'
    save(state)
    db = binding(state)
    result = verify(db, capture(STATE / 'baseline-0004.sqlite'), {'legacy_listens': state['legacy_listens'],
                    'legacy_memberships': state['legacy_memberships'], 'replay_model': state['replay']})
    # Include WAL contents before hashing; no other writer may be running.
    with closing(sqlite3.connect(db)) as connection:
        busy, _, _ = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if busy:
            raise ValueError('Cannot checkpoint database WAL')
    state.update(stage='verified', database_hash=digest(db), result=result)
    save(state)
    print('Reconciliation passed; services remain stopped until explicit resume.')


def check_resume():
    """Require a verified, unchanged checkpoint before starting any service."""
    state = load()
    if state['stage'] != 'verified':
        raise ValueError('Checkpoint is not verified')
    db = binding(state)
    wal = Path(str(db) + '-wal')
    if (wal.exists() and wal.stat().st_size) or digest(db) != state['database_hash']:
        raise ValueError('Database changed after verification')


def resumed():
    """Record successful startup so subsequent routine deploys are allowed."""
    state = load()
    if state['stage'] != 'verified':
        raise ValueError('Checkpoint is not verified')
    state['stage'] = 'resumed'
    save(state)


def routine():
    """Block routine deploys until this cutover has completed."""
    state = load()
    if state['stage'] != 'resumed' or str(database()) != state['database'] or revision(database()) not in ('0005', '0006', '0007', '0008'):
        raise ValueError('Use the listening cutover checkpoint before deploying')


if __name__ == '__main__':
    try:
        {'prepare': prepare, 'capture-baseline': capture_baseline, 'verify': verify_cutover, 'check-resume': check_resume,
         'resumed': resumed, 'routine': routine}[sys.argv[1]]()
    except Exception as error:
        print(f'Cutover checkpoint failed ({type(error).__name__}). Keep services stopped and inspect private checkpoint reports where available.', file=sys.stderr)
        sys.exit(1)
