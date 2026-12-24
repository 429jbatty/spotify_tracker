"""Measure direct Spotify qualifications against published history for one profile."""

import argparse
import json
from pathlib import Path

from backend.app.database.repositories.listening.spotify_shadow import poll_rows
from backend.app.job_database import read_only_job_database
from backend.app.services.listening.spotify_shadow import compare


def run(database, user_id, *, include_holds=False):
    with read_only_job_database(database) as db:
        return compare(poll_rows(db, user_id), include_holds=include_holds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--user-id", type=int, required=True)
    parser.add_argument("--holds", action="store_true", help="Include private unpaired prefixes and retry event IDs")
    args = parser.parse_args()
    print(json.dumps(run(args.database, args.user_id, include_holds=args.holds), sort_keys=True))


if __name__ == "__main__":
    main()
