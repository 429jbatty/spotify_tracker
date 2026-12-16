"""Preflight, capture and rotate SQLite backups under the automated deployment lock."""

import argparse
from contextlib import closing, contextmanager
import errno
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from backend.app.config import get_settings
from deploy.backup_retention import check_pending, publish, rotate
from deploy.listening_cutover import ROOT, database

RESERVE = 3 * 1024**3
DESTINATION_FAILURE = 75


class BackupDestinationError(Exception):
    """A destination-only failure for which the old release can be checked."""


def backup_directory():
    directory = Path(get_settings().data_dir).resolve() / "deployment-backups"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise PermissionError("Deployment backup directory must be private")
    return directory


def _readonly(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))


def _verify(connection):
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Database integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Database foreign key check failed")


@contextmanager
def _destination_capacity():
    try:
        yield
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise BackupDestinationError("Insufficient space for backup files") from exc
        raise


def _require_source_reserve(source):
    if shutil.disk_usage(source.parent).free < RESERVE:
        raise ValueError("Insufficient operating space on database volume")


def _check_space(destination, size):
    free = shutil.disk_usage(destination).free
    if free < size + RESERVE:
        raise BackupDestinationError(
            f"Insufficient backup space: {free} bytes available, need {size} + {RESERVE} bytes reserve"
        )


def preflight():
    """Include pages committed to the WAL without blocking writes for a full scan."""
    source = database()
    with _readonly(source) as db:
        size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
    with _destination_capacity():
        directory = backup_directory()
        _check_space(directory, size)
        with tempfile.TemporaryFile(dir=directory):
            pass
    if directory.stat().st_dev != source.stat().st_dev:
        _require_source_reserve(source)
    return source, directory


def recovery_check():
    """Independently validate the live database and operational disk reserve."""
    source = database()
    _require_source_reserve(source)
    with _readonly(source) as db:
        db.execute("BEGIN")
        _verify(db)


def _copy(source, destination):
    with closing(sqlite3.connect(destination)) as target:
        try:
            source.backup(target)
        except sqlite3.Error as exc:
            # The source is read-only. Never treat generic I/O or corruption
            # errors as capacity failures, even when the volume is nearly full.
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                raise BackupDestinationError("SQLite backup destination full") from exc
            raise
        # A WAL source can leave the destination in WAL mode. Publish one
        # standalone file, without a dependency on any companion files.
        if target.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise ValueError("Backup could not be made standalone")
        _verify(target)


def backup_database():
    """Recheck capacity after drain, then publish only the validated copy."""
    source_path, directory = preflight()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    with _readonly(source_path) as source, _destination_capacity():
        with tempfile.TemporaryDirectory(dir=directory, prefix=".partial-") as staging:
            destination = Path(staging) / "backup.sqlite"
            destination.touch(mode=0o600, exist_ok=False)
            _copy(source, destination)
            return publish(destination, commit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("preflight", "recovery-check", "backup", "rotate"),
                        default="backup")
    action = parser.parse_args().action
    try:
        if action == "preflight":
            _, directory = preflight()
            check_pending(directory)
        elif action == "recovery-check":
            recovery_check()
        elif action == "rotate":
            print(f"Retained deployment backup: {rotate(backup_directory())}")
        else:
            print(f"Verified deployment backup: {backup_database()}")
    except BackupDestinationError as exc:
        print(exc, file=sys.stderr)
        return DESTINATION_FAILURE if action == "backup" else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
