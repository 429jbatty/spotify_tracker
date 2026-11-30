import argparse

from backend.app.logging_config import configure_logging
from backend.app.job_database import job_session_factory
from backend.app.services.spotify_tracking.entrypoints import sync_scheduled_profile


def main() -> None:
    parser = argparse.ArgumentParser(description="Track Spotify plays for an existing profile.")
    parser.add_argument("--user-slug", required=True)
    args = parser.parse_args()
    configure_logging()
    with job_session_factory() as sessions:
        sync_scheduled_profile(args.user_slug, open_session=sessions)


if __name__ == "__main__":
    main()
