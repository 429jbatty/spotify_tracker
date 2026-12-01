"""Prepare manual album records with a bounded foreground metadata wait."""

import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextvars import copy_context
from typing import Any

import structlog

from backend.app.services.metadata import entrypoints as metadata_lookup

logger = structlog.get_logger(__name__)

# Manual creation is a foreground first-use flow.  Metadata is useful, but it
# must never keep a user's own album and listen from being saved.
MANUAL_METADATA_TIMEOUT_SECONDS = 8
_metadata_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="manual-metadata")
_metadata_slots = threading.BoundedSemaphore(value=2)


def manual_record(fields: dict[str, Any]) -> dict[str, Any]:
    return {
        **fields,
        "source": "manual",
        "entry_source": "manual",
        "_manual_input_identity": f"{fields['artist']}\0{fields['name']}".casefold(),
    }


def enrich_manual_record(record: dict[str, Any]) -> dict[str, Any]:
    metadata = _lookup_metadata(record["artist"], record["name"], spotify_url=record.get("spotify_url"))
    if metadata is None:
        return record
    return {**metadata, "entry_source": "manual", "_manual_input_identity": record["_manual_input_identity"]}


def _lookup_metadata(artist: str, title: str, *, spotify_url: str | None = None) -> dict[str, Any] | None:
    slots = _metadata_slots
    if not slots.acquire(blocking=False):
        logger.info("manual_metadata_fallback", reason="workers_busy")
        return None

    try:
        # ThreadPoolExecutor does not propagate request context automatically.
        future = _metadata_executor.submit(
            copy_context().run, metadata_lookup.get_album_metadata,
            artist, title, spotify_url=spotify_url,
        )
    except RuntimeError as exc:
        slots.release()
        logger.warning("manual_metadata_fallback", reason="lookup_failed", error_type=type(exc).__name__)
        return None
    except BaseException:
        slots.release()
        raise
    future.add_done_callback(lambda _completed: slots.release())
    try:
        metadata = future.result(timeout=MANUAL_METADATA_TIMEOUT_SECONDS)
    except TimeoutError:
        # The lookup can continue harmlessly in the bounded executor, but the
        # request must return so the manually supplied album is persisted.
        logger.warning("manual_metadata_fallback", reason="timeout", timeout_seconds=MANUAL_METADATA_TIMEOUT_SECONDS)
        return None
    except Exception as exc:
        logger.warning("manual_metadata_fallback", reason="lookup_failed", error_type=type(exc).__name__)
        return None

    confidence = metadata_lookup.metadata_match_confidence(metadata)
    if confidence < metadata_lookup.CANONICAL_AUTO_APPLY_CONFIDENCE:
        logger.info("manual_metadata_fallback", reason="low_confidence" if metadata else "no_match")
        return None

    logger.info("manual_metadata_accepted", match_confidence=confidence)
    return metadata
