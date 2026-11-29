from backend.app.logging_config import configure_logging

from backend.app.services.spotify_tracking.entrypoints import run_tracking_for_default_user


def main() -> None:
    configure_logging()
    run_tracking_for_default_user()


if __name__ == "__main__":
    main()
