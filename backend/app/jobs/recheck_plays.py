"""Run one bounded recovery pass without enabling scheduled history backfill."""

import argparse

from backend.app.job_database import job_session
from backend.app.logging_config import configure_logging
from backend.app.services.listening.resolution import resolve_due_events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, required=True)
    parser.add_argument("event_ids", type=int, nargs="+", help="1 to 100 song event IDs")
    args = parser.parse_args()
    configure_logging()
    with job_session(initialize=False) as session:
        result = resolve_due_events(session, user_id=args.user_id, requested_ids=args.event_ids)
    print(f"Selected {result.selected} plays, applied {result.applied} decisions.")


if __name__ == "__main__":
    main()
