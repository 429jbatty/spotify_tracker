import argparse

from backend.app.logging_config import configure_logging
from backend.app.job_database import job_session_factory
from backend.app.services.tracking.entrypoints import poll_connections


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll listening connections for an existing profile.")
    parser.add_argument("--user-slug", required=True)
    args = parser.parse_args()
    configure_logging()
    with job_session_factory() as sessions:
        results = poll_connections(user_slug=args.user_slug, open_session=sessions)
    if any(result.failure is not None for result in results):
        raise SystemExit("One or more listening connections could not be polled.")


if __name__ == "__main__":
    main()
