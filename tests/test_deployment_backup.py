"""Verify deployment backups use isolated, private SQLite copies."""

import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.deployment_backup import backup_database


class DeploymentBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.sqlite"
        with sqlite3.connect(self.source) as connection:
            connection.executescript("CREATE TABLE albums (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO albums VALUES (1, 'fixture');")
        self.database_patch = patch("deploy.deployment_backup.database", return_value=self.source)
        self.settings_patch = patch("deploy.deployment_backup.get_settings", return_value=SimpleNamespace(data_dir=str(self.root)))
        self.database_patch.start(); self.addCleanup(self.database_patch.stop)
        self.settings_patch.start(); self.addCleanup(self.settings_patch.stop)

    def test_backup_preserves_data_and_is_private(self):
        backup = backup_database()
        self.assertNotEqual(backup, self.source)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(backup.parent.stat().st_mode), 0o700)
        with sqlite3.connect(backup) as connection:
            self.assertEqual(connection.execute("SELECT name FROM albums").fetchall(), [("fixture",)])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_invalid_foreign_keys_fail_and_remove_copy(self):
        with sqlite3.connect(self.source) as connection:
            connection.executescript("CREATE TABLE children (album_id INTEGER REFERENCES albums(id)); INSERT INTO children VALUES (999);")
        with self.assertRaisesRegex(ValueError, "foreign key"):
            backup_database()
        self.assertEqual(list((self.root / "deployment-backups").iterdir()), [])

    def test_nonprivate_backup_directory_is_rejected(self):
        directory = self.root / "deployment-backups"
        directory.mkdir(mode=0o755)
        os.chmod(directory, 0o755)
        with self.assertRaises(PermissionError):
            backup_database()
