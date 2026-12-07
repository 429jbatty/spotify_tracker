"""Offline full chain from a reviewed gzip backup; never starts API/workers."""

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

from alembic import command

from backend.app.database.engine import get_engine
from backend.app.database.migration_runtime import alembic_config, migration_connection
from backend.app.database.schema import initialize_database
from one_time_scripts.listening_migration.adoption import reconcile
from one_time_scripts.listening_migration.reconcile_checks import capture, verify


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--expected-model", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    args.work_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    source, target = args.work_dir / "original.sqlite", args.work_dir / "listening.sqlite"
    report = {"scope": "real populated target-schema migration; application workflows remain later phases"}
    source_root = Path(__file__).resolve().parents[1]
    frozen_root = source_root / "backend/app/database/migrations/listening_v1"
    report["frozen_migration_sources"] = {str(p.relative_to(source_root)): hashlib.sha256(p.read_bytes()).hexdigest()
                                          for p in sorted(frozen_root.rglob("*.py"))}
    engine = None
    try:
        print("Decompressing fresh original backup", flush=True)
        with args.backup.open("rb") as stream:
            digest = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        report["original_backup_sha256"] = digest.hexdigest()
        with gzip.open(args.backup, "rb") as src, source.open("wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        print("Reconciling unversioned snapshot into exact frozen 0001", flush=True)
        reconcile(source, target, args.work_dir / "legacy-extra-tables.sqlite")
        engine = get_engine("sqlite:///" + str(target.resolve()))
        config = alembic_config()
        with migration_connection(engine) as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0004")
        before = capture(target)
        print("Running explicit 0004 -> 0005 conversion", flush=True)
        config.attributes["allow_listening_schema"] = True
        started = time.monotonic()
        with migration_connection(engine) as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        report["target_migration_seconds"] = round(time.monotonic() - started, 3)
        engine.dispose()
        expected = json.loads(args.expected_model.read_text()) if args.expected_model else None
        print("Checking actual target rows, original history and protected infrastructure", flush=True)
        verified = verify(target, before, expected)
        report.update(verified)
        # Exercise the current application's normal startup twice against the
        # disposable migrated copy, rechecking migration invariants each time.
        for _ in range(2):
            initialize_database(engine)
            assert verify(target, before, expected) == verified
        report["repeated_app_initialization"] = "passed"
        with migration_connection(engine) as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        report["repeated_explicit_upgrade"] = "passed"
        report["status"] = "passed"
        print(json.dumps(report, indent=2), flush=True)
        return 0
    except Exception as exc:
        report.update(status="failed", error_type=type(exc).__name__)
        # Database exceptions can contain bound private reports. Keep them out of
        # terminal logs; the protected copies remain available for local diagnosis.
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}), flush=True)
        return 1
    finally:
        if engine:
            engine.dispose()
        (args.work_dir / "report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
