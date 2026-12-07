"""Prepare owner-entered album metadata with bounded off-lock provider calls."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextvars import copy_context
from threading import BoundedSemaphore

import structlog

from backend.app.services.listening.resolution_inputs import CatalogFacts
from backend.app.services.metadata.listening_lookup import IdentityConflict
from backend.app.services.metadata.manual_lookup import find_manual_metadata, manual_identity

# Preserve responsiveness when the public catalog is slow or unavailable.
MANUAL_METADATA_TIMEOUT_SECONDS = 8
_metadata_slots = BoundedSemaphore(4)
_metadata_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="manual-metadata")
logger = structlog.get_logger(__name__)


def prepare_manual_metadata(sessions, fields, now_us):
    """Run shared metadata lookup in an independent session before the write lock.

    Args:
        sessions: Application session factory safe for a worker thread.
        fields: Validated manual album fields.
        now_us: Request time used for bounded metadata work.
    """
    context = manual_identity(fields)
    if not _metadata_slots.acquire(blocking=False):
        logger.info("manual_metadata_fallback", reason="workers_busy")
        return None
    try:
        execution = copy_context()
        future = _metadata_executor.submit(execution.run, _read_metadata, sessions, context, now_us)
    except RuntimeError as exc:
        _metadata_slots.release()
        logger.warning("manual_metadata_fallback", reason="lookup_failed", error_type=type(exc).__name__)
        return None
    except BaseException:
        _metadata_slots.release()
        raise
    future.add_done_callback(lambda _: _metadata_slots.release())
    try:
        metadata = future.result(timeout=MANUAL_METADATA_TIMEOUT_SECONDS)
    except IdentityConflict:
        raise
    except TimeoutError:
        logger.warning("manual_metadata_fallback", reason="timeout", timeout_seconds=MANUAL_METADATA_TIMEOUT_SECONDS)
        return None
    except Exception as exc:
        logger.warning("manual_metadata_fallback", reason="lookup_failed", error_type=type(exc).__name__)
        return None
    if metadata is None:
        logger.info("manual_metadata_fallback", reason="no_unique_match")
    return metadata


def _read_metadata(sessions, context, now_us):
    with sessions() as session:
        facts = CatalogFacts(session)
        result = find_manual_metadata(facts, context, now_us)
        return (*result, facts.dependencies()) if result else None
