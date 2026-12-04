"""Read-only Phase 1 inventory of an explicitly frozen backup; no app initialization."""

import argparse
import json
import os
from pathlib import Path

from one_time_scripts.listening_migration.preflight import inventory
from one_time_scripts.listening_migration.replay import check_mapping_replay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="New private directory for the row crosswalk and aggregate report")
    parser.add_argument("--frozen-copy", action="store_true", required=True,
                        help="Confirm the supplied file is an offline copy, never the live database")
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("database must be an existing frozen copy")
    os.umask(0o077)
    report = inventory(args.database, args.output_dir)
    replay = check_mapping_replay(args.output_dir)
    print(json.dumps({"revision": report["revision"], "counters": report["counters"],
                      "replay_model": replay,
                      "output_directory": str(args.output_dir)}, indent=2))
    return int(bool(report["blocking_exceptions"] or report["fk_violations"]
                    or report["quick_check"] != ["ok"]))


if __name__ == "__main__":
    raise SystemExit(main())
