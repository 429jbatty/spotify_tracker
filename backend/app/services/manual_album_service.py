import structlog
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextvars import copy_context
from typing import Any

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.album_library import AlbumChange, AlbumLibrary
from backend.app.database.repositories.album_operation_targets import AlbumTarget, member_targets
from backend.app.services.auth.entrypoints import begin_profile_write, read_profile_snapshot
from backend.app.services.metadata import entrypoints as metadata_lookup
from backend.app.services.user_activity_logging import AlbumActivity, emit_activity
from backend.app.schemas import ManualAlbumCreate

logger = structlog.get_logger(__name__)

# Manual creation is a foreground first-use flow.  Metadata is useful, but it
# must never keep a user's own album and listen from being saved.
MANUAL_METADATA_TIMEOUT_SECONDS = 8
_metadata_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="manual-metadata")
_metadata_slots = threading.BoundedSemaphore(value=2)


def _manual_record(request: ManualAlbumCreate) -> dict[str, Any]:
    record = request.model_dump(exclude={"listen_date"}, exclude_none=True)
    record["source"] = "manual"
    record["entry_source"] = "manual"
    record["_manual_input_identity"] = f"{request.artist}\0{request.name}".casefold()
    return record


def _metadata_record(request: ManualAlbumCreate) -> dict[str, Any] | None:
    if not _metadata_slots.acquire(blocking=False):
        logger.info("manual_metadata_fallback", reason="workers_busy")
        return None

    try:
        # ThreadPoolExecutor does not propagate request context automatically.
        future = _metadata_executor.submit(
            copy_context().run, metadata_lookup.get_album_metadata,
            request.artist,
            request.name,
            spotify_url=request.spotify_url,
        )
    except Exception:
        _metadata_slots.release()
        raise
    future.add_done_callback(lambda _completed: _metadata_slots.release())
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
    metadata["entry_source"] = "manual"
    metadata["_manual_input_identity"] = f"{request.artist}\0{request.name}".casefold()
    return metadata


def create_manual_album(
    profile: AuthorizedProfile,
    sessions: SessionFactory,
    request: ManualAlbumCreate,
) -> dict[str, Any]:
    manual = _manual_record(request)
    with sessions() as session:
        user = read_profile_snapshot(session, profile)
        repository = AlbumLibrary(session, user)
        initial = _album_target(repository, manual)
        previous_members = member_targets(session, user.id)

    prepared = _metadata_record(request) or manual

    with sessions() as session:
        user = begin_profile_write(session, profile)
        repository = AlbumLibrary(session, user)
        if initial is not None and initial != _album_target(repository, manual):
            raise ValueError("The album changed during metadata lookup. Please try again.")
        target = _album_target(repository, prepared)
        _require_current_members(repository, previous_members, target, manual, prepared)
        identity = user.id, user.slug
        result = repository.add_album(prepared, listen_date=request.listen_date)
    _emit_change(identity, result.change, _added_events(result.change))
    return result.record


def _album_target(repository: AlbumLibrary, record: dict[str, Any]) -> AlbumTarget | None:
    album = repository.find_album_to_add(record)
    return AlbumTarget.from_album(album) if album is not None else None


def _require_current_members(
    repository: AlbumLibrary, previous: list[AlbumTarget], current: AlbumTarget | None,
    manual: dict[str, Any], prepared: dict[str, Any],
) -> None:
    for target in previous:
        if target == current or target.matches_input(manual) or target.matches_input(prepared):
            try:
                album = repository.require_member(target.album_id)
            except KeyError:
                album = None
            if album is None or AlbumTarget.from_album(album) != target:
                raise ValueError("The album changed during metadata lookup. Please try again.")


def _emit_change(user: tuple[int, str], change: AlbumChange, events: list[tuple[str, dict]]) -> None:
    activity = AlbumActivity(
        user_id=user[0], profile_slug=user[1],
        album_id=change.album_id, album_artist=change.artist, album_title=change.title,
    )
    emit_activity(activity, events)


def _added_events(change: AlbumChange) -> list[tuple[str, dict]]:
    events = [("album_manually_added", {})] if change.membership_added else []
    events.extend(("album_listen_added", {"listened_at": date}) for date in change.listens_added)
    return events


def add_manual_album_listen(repository: AlbumLibrary, album_id: int, listened_at: str) -> dict[str, Any]:
    user = repository.user.id, repository.user.slug
    result = repository.add_listen(album_id, listened_at)
    _emit_change(user, result.change, _added_events(result.change))
    return result.record


def delete_manual_album_listen(repository: AlbumLibrary, album_id: int, listened_at: str) -> dict[str, Any]:
    user = repository.user.id, repository.user.slug
    result = repository.remove_listen(album_id, listened_at)
    _emit_change(user, result.change, [("album_listen_removed", {"listened_at": listened_at})])
    return result.record


def delete_manual_album(repository: AlbumLibrary, album_id: int) -> None:
    user = repository.user.id, repository.user.slug
    change = repository.remove_album(album_id)
    _emit_change(user, change, [("album_removed", {})])


def update_manual_album_feedback(
    repository: AlbumLibrary, album_id: int, *, rating: int | None, notes: str | None,
) -> dict[str, Any]:
    user = repository.user.id, repository.user.slug
    result = repository.set_feedback(
        album_id, rating=rating, notes=notes,
    )
    events = []
    if result.rating_change == "removed":
        events.append(("album_rating_removed", {}))
    elif result.rating_change:
        events.append(("album_rating_changed", {"rating": rating, "change": result.rating_change}))
    if result.note_change == "removed":
        events.append(("album_note_removed", {}))
    elif result.note_change:
        events.append(("album_note_changed", {"change": result.note_change}))
    _emit_change(user, result.change, events)
    return result.record


def update_manual_album_tags(
    repository: AlbumLibrary, album_id: int, your_tags: list[str],
) -> dict[str, Any]:
    user = repository.user.id, repository.user.slug
    result = repository.set_tags(album_id, your_tags)
    events = []
    if result.tags_added or result.tags_removed:
        events.append(("album_tags_changed", {
            "added_tags": result.tags_added, "removed_tags": result.tags_removed,
        }))
    _emit_change(user, result.change, events)
    return result.record
