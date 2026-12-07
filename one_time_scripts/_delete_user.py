import argparse
import sys

from backend.app.job_database import job_session

from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.listening.plays import utc_us


def main() -> int:
    parser = argparse.ArgumentParser(description="Delete a user and dependent rows.")
    parser.add_argument("user_slug", help="User slug to delete")
    args = parser.parse_args()

    with job_session(initialize=False) as session:
        try:
            with listening_write(session):
                result = UserRepository(session).delete_profile(args.user_slug, now_us=utc_us())
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    if not result.found:
        print(f"User not found: {args.user_slug}")
        return 1

    print(f"Deleted user: {result.deleted_user_slug} (id={result.deleted_user_id})")
    for table, count in result.counts.items():
        print(f"{table}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
