import argparse
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from backend.app.config import get_settings
from backend.app.job_database import job_session_factory
from backend.app.logging_config import configure_logging
from backend.app.observability import observed, stage, set_fields, count
from backend.app.services.metadata import entrypoints as refresh

# Edit these values, then run:
# ./.venv/bin/python -m one_time_scripts._refresh_metadata

REFRESH_ALL = True

ALBUM_IDS = [
    #
]

ALBUMS = [
    # {
    #     "artist": "Bridget St. John",
    #     "album": "Songs for the Gentle Man",
    #     "spotify_url": None,
    # },
]

CONTINUE_ON_ERROR = True


def _print_summary(results):
    statuses = {}
    for result in results:
        statuses[result.status] = statuses.get(result.status, 0) + 1

    for status, count in sorted(statuses.items()):
        print(f"{status}: {count}")

    for result in results:
        if result.refreshed and not result.warnings:
            continue

        detail = f": {result.error}" if result.error else ""
        warning_detail = (
            f" ({len(result.warnings)} warning{'s' if len(result.warnings) != 1 else ''})"
            if result.warnings
            else ""
        )
        print(f"[{result.status}] {result.key}{warning_detail}{detail}")


def _write_report(results):
    report_dir = Path(get_settings().data_dir) / "refresh_reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / (
        f"metadata_refresh_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    )
    payload = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "summary": _status_counts(results),
        "results": [asdict(result) for result in results],
    }
    report_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return report_path


def _status_counts(results):
    counts = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    return counts


@dataclass
class RefreshResult:
    key: str
    artist: str
    album: str
    refreshed: bool
    error: str | None = None
    status: str = ""
    warnings: list[str] = field(default_factory=list)
    album_id: int | None = None


@dataclass
class SelectionFailure:
    result: RefreshResult
    error: Exception


def _failure(key: str, artist: str, title: str, error: Exception) -> RefreshResult:
    status, detail = refresh.refresh_failure(error)
    return RefreshResult(key, artist, title, False, error=detail, status=status)


def _configured_selections(session, profile):
    selectors = [(album_id, None, None, None) for album_id in ALBUM_IDS]
    selectors.extend((None, row["artist"], row["album"], row.get("spotify_url")) for row in ALBUMS)
    for album_id, artist, title, spotify_url in selectors:
        try:
            selection = refresh.select_operator_album(session, profile, album_id=album_id, artist=artist, title=title)
        except (KeyError, ValueError) as exc:
            result = _failure(str(album_id) if album_id else f"{artist} - {title}", artist or "", title or "", exc)
            yield SelectionFailure(result, exc), None
        else:
            yield selection, spotify_url


@observed("metadata_refresh_batch", trigger="operator")
def refresh_configured_albums(user_slug: str):
    results = []
    with job_session_factory() as sessions:
        with sessions() as session:
            profile = refresh.pin_operator_profile(session, user_slug)
            set_fields(user_id=profile.id)
            if REFRESH_ALL:
                planned = [(selection, None) for selection in refresh.select_operator_library(session, profile)]
            else:
                planned = list(_configured_selections(session, profile))

        for selection, spotify_url in planned:
            if isinstance(selection, SelectionFailure):
                if not CONTINUE_ON_ERROR:
                    raise selection.error
                count("refresh_selection_failed_count")
                results.append(selection.result)
                continue
            try:
                result = refresh.refresh_operator_album(sessions, profile, selection, spotify_url=spotify_url)
            except Exception as exc:
                if not CONTINUE_ON_ERROR:
                    raise
                failed = _failure(selection.target.album_key, selection.artist, selection.title, exc)
                failed.album_id = selection.target.album_id
                count("refresh_failed_album_count")
                results.append(failed)
            else:
                count("refresh_succeeded_album_count")
                record = result.record
                results.append(RefreshResult(
                    record["album_key"], record["artist"], record["name"], True,
                    status="refreshed_with_warnings" if result.warnings else "refreshed",
                    warnings=result.warnings, album_id=record["id"],
                ))

    return results


def main():
    parser = argparse.ArgumentParser(description="Refresh metadata for a profile library.")
    parser.add_argument("--user-slug", required=True)
    args = parser.parse_args()
    configure_logging()

    if not REFRESH_ALL and not ALBUM_IDS and not ALBUMS:
        raise SystemExit("Set REFRESH_ALL=True or add entries to ALBUM_IDS/ALBUMS.")

    results = refresh_configured_albums(args.user_slug)
    _print_summary(results)
    report_path = _write_report(results)
    print(f"Report: {report_path}")


if __name__ == "__main__":
    main()
