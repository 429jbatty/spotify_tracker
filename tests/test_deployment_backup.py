"""Verify deployment backups use isolated, private SQLite copies."""

from contextlib import closing
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy import deployment_backup as backup
from deploy.deployment_backup import backup_database


class DeploymentBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "deployment-backups"
        usage = patch("deploy.deployment_backup.shutil.disk_usage", return_value=SimpleNamespace(free=8 * 1024**3))
        self.disk_usage = usage.start()
        self.addCleanup(usage.stop)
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

    def test_preflight_accounts_for_uncheckpointed_pages_and_reserve(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO albums VALUES (2, zeroblob(500000))")
            db.commit()
            size = db.execute("SELECT page_count*page_size FROM pragma_page_count,pragma_page_size").fetchone()[0]
            self.assertGreater(size, self.source.stat().st_size)
            self.disk_usage.return_value.free = size + backup.RESERVE - 1
            with self.assertRaisesRegex(backup.BackupDestinationError, "Insufficient backup space"):
                backup.preflight()
            self.disk_usage.assert_called_with(self.directory.resolve())
            self.assertFalse(list(self.directory.iterdir()))
            self.disk_usage.return_value.free += 1
            backup.preflight()
            snapshot = backup_database()
            with closing(sqlite3.connect(snapshot)) as copy:
                self.assertEqual(copy.execute("SELECT count(*) FROM albums").fetchone()[0], 2)
            self.assertEqual({p.name for p in snapshot.parent.iterdir()}, {"backup.sqlite", "manifest.json"})

    def test_recovery_needs_healthy_source_and_operational_reserve(self):
        self.disk_usage.return_value.free = backup.RESERVE - 1
        with self.assertRaisesRegex(ValueError, "operating space"):
            backup.recovery_check()
        self.disk_usage.return_value.free += 1
        backup.recovery_check()
        with sqlite3.connect(self.source) as db:
            db.executescript("CREATE TABLE bad (ref REFERENCES albums(id)); INSERT INTO bad VALUES (999);")
        with self.assertRaisesRegex(ValueError, "foreign key"):
            backup.recovery_check()

    def test_only_destination_capacity_failures_are_recoverable_during_backup(self):
        with patch("sys.argv", ["deployment_backup"]):
            for error in (errno.ENOSPC, errno.EDQUOT):
                with patch("tempfile.TemporaryFile", side_effect=OSError(error, "full")):
                    self.assertEqual(backup.main(), 75)
            with patch.object(backup, "publish", side_effect=OSError(errno.ENOSPC, "no space")):
                self.assertEqual(backup.main(), 75)
            with patch.object(backup, "_copy", side_effect=sqlite3.OperationalError("read failure")):
                with self.assertRaises(sqlite3.OperationalError):
                    backup.main()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_rotation_keeps_two_successes_and_protects_failed_and_unmanaged_snapshots(self):
        with sqlite3.connect(self.source) as db:
            db.executescript("CREATE TABLE alembic_version(version_num); INSERT INTO alembic_version VALUES ('0007');")
        failed = backup_database()
        failed_bytes = failed.read_bytes()
        legacy = self.directory / "20261216T051022Z-984px425.sqlite"
        legacy.write_bytes(b"legacy")
        manual = self.directory / "manual.sqlite"
        manual.write_bytes(b"manual")
        successes = []
        for i in range(2, 5):
            with sqlite3.connect(self.source) as db:
                db.execute("INSERT INTO albums VALUES (?, 'fixture')", (i,))
            snapshot = backup_database()
            metadata_path = snapshot.parent / "manifest.json"
            self.assertEqual(stat.S_IMODE(metadata_path.stat().st_mode), 0o600)
            metadata = json.loads(metadata_path.read_text())
            self.assertEqual(metadata["schema_revision"], "0007")
            self.assertRegex(metadata["previous_commit"], r"^[0-9a-f]{40}$")
            self.assertEqual(metadata["sha256"], hashlib.sha256(snapshot.read_bytes()).hexdigest())
            if i == 4:
                self.assertTrue(successes[0].exists())
            successes.append(backup.rotate(self.directory))
        self.assertEqual([path.exists() for path in successes], [False, True, True])
        protected, = self.directory.glob("protected-*/backup.sqlite")
        self.assertEqual(protected.read_bytes(), failed_bytes)
        self.assertEqual(manual.read_bytes(), b"manual")
        self.assertEqual(legacy.read_bytes(), b"legacy")

    def test_rotation_refuses_modified_snapshot_and_preserves_all_copies(self):
        backup_database()
        oldest = backup.rotate(self.directory)
        backup_database()
        retained = backup.rotate(self.directory)
        latest = backup_database()
        retained.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            backup.rotate(self.directory)
        self.assertTrue(all(path.exists() for path in (oldest, retained, latest)))

    def test_rotation_refuses_symlink_in_place_of_verified_snapshot(self):
        backup_database()
        managed = backup.rotate(self.directory)
        manual = managed.rename(self.directory / "manual.sqlite")
        managed.symlink_to(manual)
        backup_database()
        with self.assertRaisesRegex(ValueError, "layout"):
            backup.rotate(self.directory)
        self.assertTrue(manual.exists())

    def test_sqlite_full_when_copying_read_only_source_is_destination_failure(self):
        connect = sqlite3.connect

        def limit_destination(path, **kwargs):
            db = connect(path, **kwargs)
            if Path(path).name == "backup.sqlite":
                db.execute("PRAGMA max_page_count=1")
            return db

        with patch("sqlite3.connect", side_effect=limit_destination), patch("sys.argv", ["deployment_backup"]):
            self.assertEqual(backup.main(), 75)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_damaged_pending_detected_before_downtime(self):
        pending = backup_database()
        pending.write_bytes(b"changed")
        with patch("sys.argv", ["deployment_backup", "preflight"]), self.assertRaisesRegex(ValueError, "checksum"):
            backup.main()
        self.assertEqual(pending.read_bytes(), b"changed")
