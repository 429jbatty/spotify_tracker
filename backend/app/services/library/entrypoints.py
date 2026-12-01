"""Apply owner-driven library changes and report committed activity."""

from typing import Any

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_operation_targets import AlbumTarget, member_targets
from backend.app.services.auth.entrypoints import begin_profile_write, read_profile_snapshot

from .activity import added_events, emit_activity
from .manual import enrich_manual_record, manual_record


def create_manual_album(
    profile: AuthorizedProfile,
    sessions: SessionFactory,
    fields: dict[str, Any],
    *,
    listen_date: str | None = None,
) -> dict[str, Any]:
    manual = manual_record(fields)
    with sessions() as session:
        user = read_profile_snapshot(session, profile)
        repository = AlbumLibrary(session, user)
        initial = _album_target(repository, manual)
        previous_members = member_targets(session, user.id)

    prepared = enrich_manual_record(manual)

    with sessions() as session:
        user = begin_profile_write(session, profile)
        repository = AlbumLibrary(session, user)
        if initial is not None and initial != _album_target(repository, manual):
            raise ValueError("The album changed during metadata lookup. Please try again.")
        target = _album_target(repository, prepared)
        _require_current_members(repository, previous_members, target, manual, prepared)
        identity = user.id, user.slug
        result = repository.add_album(prepared, listen_date=listen_date)
    emit_activity(identity, result.change, added_events(result.change))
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


def add_listen(repository: AlbumLibrary, album_id: int, listened_at: str) -> dict[str, Any]:
    user = repository.user.id, repository.user.slug
    result = repository.add_listen(album_id, listened_at)
    emit_activity(user, result.change, added_events(result.change))
    return result.record


def remove_listen(repository: AlbumLibrary, album_id: int, listened_at: str) -> dict[str, Any]:
    user = repository.user.id, repository.user.slug
    result = repository.remove_listen(album_id, listened_at)
    emit_activity(user, result.change, [("album_listen_removed", {"listened_at": listened_at})])
    return result.record


def remove_album(repository: AlbumLibrary, album_id: int) -> None:
    user = repository.user.id, repository.user.slug
    change = repository.remove_album(album_id)
    emit_activity(user, change, [("album_removed", {})])


def update_feedback(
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
    emit_activity(user, result.change, events)
    return result.record


def update_tags(
    repository: AlbumLibrary, album_id: int, your_tags: list[str],
) -> dict[str, Any]:
    user = repository.user.id, repository.user.slug
    result = repository.set_tags(album_id, your_tags)
    events = []
    if result.tags_added or result.tags_removed:
        events.append(("album_tags_changed", {
            "added_tags": result.tags_added, "removed_tags": result.tags_removed,
        }))
    emit_activity(user, result.change, events)
    return result.record
