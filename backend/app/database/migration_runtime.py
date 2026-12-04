"""Shared SQLite migration locking for application and Alembic entry points."""

import errno
import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from weakref import WeakKeyDictionary

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine

from backend.app.config import ROOT_DIR
from backend.app.database.engine import sqlite_file_path

# Fail startup rather than wait indefinitely for another migration process.
LOCK_TIMEOUT_SECONDS = 60
# Temporary integration boundary: legacy routes/workers cannot read 0005 yet.
APPLICATION_SCHEMA_REVISION = "0004"
_engine_locks: WeakKeyDictionary[Engine, Lock] = WeakKeyDictionary()
_engine_locks_guard = Lock()
# Alembic installs process-wide context and operations proxies while it runs.
_alembic_guard = Lock()


@contextmanager
def _file_lock(database: Path) -> Iterator[None]:
    """Hold the shared migration lock for a file-backed SQLite database.

    The retained sidecar inode coordinates cooperating processes on this host.

    Args:
        database: Filesystem path to the SQLite database.

    Yields:
        None while the sidecar file lock is held.

    Raises:
        TimeoutError: Another process holds the lock beyond the configured deadline.
        OSError: Opening or locking the sidecar fails for a non-contention reason.
    """
    lock_file = database.with_name(f"{database.name}.migration.lock")
    deadline = monotonic() + LOCK_TIMEOUT_SECONDS
    # Retain the lock file so a waiting process always locks the same inode.
    with lock_file.open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for the SQLite migration lock at {lock_file}."
                    ) from exc
                # Poll at most every 100 ms without sleeping past the lock deadline.
                sleep(min(0.1, remaining))
        yield


@contextmanager
def _memory_lock(engine: Engine) -> Iterator[None]:
    """Serialize migrations for a shared in-memory SQLite engine.

    Args:
        engine: Engine whose migration operations must be serialized.

    Yields:
        None while the engine's process-local lock is held.

    Raises:
        TimeoutError: The per-engine lock cannot be acquired before the deadline.
    """
    with _engine_locks_guard:
        lock = _engine_locks.get(engine)
        if lock is None:
            lock = Lock()
            _engine_locks[engine] = lock
    if not lock.acquire(timeout=LOCK_TIMEOUT_SECONDS):
        raise TimeoutError("Timed out waiting for the in-memory SQLite migration lock.")
    try:
        yield
    finally:
        lock.release()


@contextmanager
def migration_connection(engine: Engine) -> Iterator[Connection]:
    """Open a connection while holding the appropriate SQLite migration lock.

    Args:
        engine: SQLite engine for the database to inspect or upgrade.

    Yields:
        Connection protected from concurrent cooperating migration entry points.

    Raises:
        TimeoutError: The file or in-memory migration lock cannot be acquired.
    """
    database = sqlite_file_path(engine.url)
    lock = _file_lock(database) if database is not None else _memory_lock(engine)
    with lock, engine.connect() as connection:
        yield connection


def alembic_config() -> Config:
    """Load this repository's Alembic configuration.

    Returns:
        A new Config pointing at the repository-root alembic.ini.
    """
    return Config(str(ROOT_DIR / "alembic.ini"))


def upgrade_database(connection: Connection) -> None:
    """Upgrade an existing connection through the current application schema boundary.

    The process-wide guard protects Alembic's global context proxies. The current
    0004 boundary is temporary integration scaffolding, not dual-schema support.
    The caller owns the connection lifetime and outer migration lock.

    Args:
        connection: Locked connection supplied by migration_connection.

    Raises:
        CommandError: The database revision is unknown or newer than this application supports.
    """
    config = alembic_config()
    with _alembic_guard:
        # End the revision read before migration or seeding opens a new transaction.
        with connection.begin():
            current_revisions = MigrationContext.configure(connection).get_current_heads()
        if current_revisions == (APPLICATION_SCHEMA_REVISION,):
            return
        scripts = ScriptDirectory.from_config(config)
        supported = {r.revision for r in scripts.iterate_revisions(APPLICATION_SCHEMA_REVISION, "base")}
        if len(current_revisions) > 1 or any(revision not in supported for revision in current_revisions):
            from alembic.util import CommandError
            for revision in current_revisions:
                scripts.get_revision(revision)
            raise CommandError("This application build supports schema 0004; the listening schema requires later application integration.")

        config.attributes["connection"] = connection
        command.upgrade(config, APPLICATION_SCHEMA_REVISION)
