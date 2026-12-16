import argparse

import structlog

from backend.app.logging_config import configure_logging
from backend.app.services.tracking.entrypoints import run_tracking_for_all_users


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Poll all active listening connections.")
    parser.add_argument("--poll-only", action="store_true", help="Leave matching to the separate matcher timer.")
    args = parser.parse_args(argv)
    configure_logging()
    results = run_tracking_for_all_users(poll_only=args.poll_only)
    structlog.get_logger(__name__).info(
        "poll_batch_completed", user_count=len({result.user_id for result in results}),
        source_count=len(results), failed_source_count=sum(result.failure is not None for result in results),
    )


if __name__ == "__main__":
    main()
