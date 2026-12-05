"""Validate Spotify ZIP entries and stream their original JSON array items."""

import stat
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Iterable
from itertools import chain

import ijson

SPOTIFY_HISTORY_PATTERNS = (
    "streaming_history_audio_",
    "streaminghistory",
    "endsong_",
)
SPOTIFY_ZIP_MAX_COMPRESSION_RATIO = 100


@dataclass
class SpotifyZipHistoryEntry:
    """Validated history member recorded in archive order."""

    filename: str
    file_size: int


@dataclass
class SpotifyHistoryEventWithProvenance:
    """Raw array item and its one-based position within the member."""

    event: Any
    source_file: str
    source_index: int


def spotify_history_entries_from_zip(
    artifact_path: str,
    *,
    max_entries: int,
    max_uncompressed_bytes: int,
) -> list[SpotifyZipHistoryEntry]:
    """Validate every member before returning supported history entries.

    Args:
        artifact_path: Path to the private staged Spotify ZIP.
        max_entries: Maximum entries allowed in the archive.
        max_uncompressed_bytes: Maximum combined uncompressed size.
    """
    try:
        with zipfile.ZipFile(artifact_path) as archive:
            infos = archive.infolist()
            if len(infos) > max_entries:
                raise ValueError("Spotify ZIP contains too many files.")

            total_size = 0
            names = set()
            history_entries: list[SpotifyZipHistoryEntry] = []
            for info in infos:
                _validate_zip_member(info)
                if info.filename in names:
                    raise ValueError("Spotify ZIP contains duplicate member names.")
                names.add(info.filename)
                total_size += info.file_size
                if total_size > max_uncompressed_bytes:
                    raise ValueError("Spotify ZIP is too large after decompression.")
                if _is_spotify_history_json(info.filename):
                    history_entries.append(
                        SpotifyZipHistoryEntry(
                            filename=info.filename,
                            file_size=info.file_size,
                        )
                    )
            if not history_entries:
                raise ValueError("No Spotify streaming-history JSON files were found.")
            return history_entries
    except zipfile.BadZipFile as exc:
        raise ValueError("Uploaded file is not a valid ZIP archive.") from exc


def spotify_zip_member_count(artifact_path: str) -> int:
    """Read the complete member count for receipt provenance.

    Args:
        artifact_path: Path to the validated staged Spotify ZIP.
    """
    try:
        with zipfile.ZipFile(artifact_path) as archive:
            return len(archive.infolist())
    except zipfile.BadZipFile as exc:
        raise ValueError("Uploaded file is not a valid ZIP archive.") from exc


def iter_spotify_history_events_with_provenance(
    artifact_path: str,
    filename: str,
) -> Iterable[SpotifyHistoryEventWithProvenance]:
    """Yield raw objects and their original member and row positions.

    Args:
        artifact_path: Path to the validated staged Spotify ZIP.
        filename: History member to stream.
    """
    try:
        with zipfile.ZipFile(artifact_path) as archive:
            with archive.open(filename) as file_obj:
                events = ijson.parse(file_obj, use_float=True)
                first = next(events, None)
                if first != ("", "start_array", None):
                    raise ValueError("Spotify history must contain an array")
                for index, item in enumerate(ijson.items(chain([first], events), "item"), start=1):
                    yield SpotifyHistoryEventWithProvenance(
                        event=item, source_file=filename, source_index=index,
                    )
    except zipfile.BadZipFile as exc:
        raise ValueError("Uploaded file is not a valid ZIP archive.") from exc
    except (ijson.JSONError, ValueError) as exc:
        raise ValueError(f"Spotify history file is invalid JSON: {filename}") from exc


def _validate_zip_member(info: zipfile.ZipInfo) -> None:
    """Reject unsafe names, links and excessive expansion.

    Args:
        info: Central-directory metadata for one ZIP member.
    """
    filename = info.filename
    path = PurePosixPath(filename)
    if (
        not filename
        or "\\" in filename
        or filename.startswith("/")
        or path.is_absolute()
        or ".." in path.parts
    ):
        raise ValueError("Spotify ZIP contains an unsafe file path.")

    mode = info.external_attr >> 16
    if stat.S_IFMT(mode) == stat.S_IFLNK:
        raise ValueError("Spotify ZIP contains an unsupported symlink.")

    if (
        info.compress_size
        and info.file_size / info.compress_size > SPOTIFY_ZIP_MAX_COMPRESSION_RATIO
    ):
        raise ValueError("Spotify ZIP appears to be over-compressed.")


def _is_spotify_history_json(filename: str) -> bool:
    """Recognize supported audio-history JSON filenames.

    Args:
        filename: Validated ZIP member path.
    """
    path = PurePosixPath(filename)
    name = path.name.casefold()
    if not name.endswith(".json"):
        return False
    return any(name.startswith(pattern) for pattern in SPOTIFY_HISTORY_PATTERNS)
