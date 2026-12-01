import argparse

import structlog

from backend.app.job_database import job_session
from backend.app.config import get_settings
from backend.app.logging_config import configure_logging
from backend.app.persistence_logging import database_error_fields
from backend.app.services.artwork.entrypoints import cache_catalog_artwork

logger = structlog.get_logger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Cache and optimize album artwork.")
    parser.add_argument(
        "--existing-only",
        action="store_true",
        help="Optimize already-cached local artwork without downloading remote covers.",
    )
    args = parser.parse_args()

    configure_logging()
    try:
        settings = get_settings()
        with job_session() as session:
            results = cache_catalog_artwork(
                session, media_dir=settings.media_dir, existing_only=args.existing_only,
            )
    except Exception as exc:
        logger.error("artwork_cache_batch_failed", mode="optimize" if args.existing_only else "cache", error_type=type(exc).__name__, partial_commits_possible=True, **database_error_fields(exc))
        raise
    cached = [result for result in results if result.cached]
    optimized = [result for result in results if result.optimized]
    preserved = [result for result in cached if not result.optimized]
    failed = [result for result in results if not result.cached]

    logger.info("artwork_cache_batch_completed", mode="optimize" if args.existing_only else "cache", total=len(results), cached=len(cached), optimized=len(optimized), preserved=len(preserved), failed=len(failed))
    print(f"Cached locally: {len(cached)}")
    print(f"Optimized: {len(optimized)}")
    print(f"Preserved without optimization: {len(preserved)}")
    print(f"Failed: {len(failed)}")

    for result in preserved:
        print(f"[PRESERVED] {result.album_key}: {result.error}")

    for result in failed:
        print(f"[FAILED] {result.album_key}: {result.error}")


if __name__ == "__main__":
    main()
