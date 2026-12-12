"""Create a private, verified SQLite backup before a deployment."""

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import tempfile

from backend.app.config import get_settings
from deploy.listening_cutover import database


def backup_database():
    source_path = database()
    backup_dir = Path(get_settings().data_dir) / "deployment-backups"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if backup_dir.stat().st_mode & 0o077:
        raise PermissionError("Deployment backup directory must be private")
    prefix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".sqlite", dir=backup_dir)
    os.close(fd)
    destination = Path(name)
    try:
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(destination)) as target:
                source.backup(target)
                if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Backup integrity check failed")
                if target.execute("PRAGMA foreign_key_check").fetchall():
                    raise ValueError("Backup foreign key check failed")
        return destination
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    print(f"Verified deployment backup: {backup_database()}")
