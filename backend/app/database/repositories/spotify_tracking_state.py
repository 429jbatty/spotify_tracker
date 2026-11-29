"""Read and stage per-profile Spotify tracking state in the caller's transaction."""

from dataclasses import asdict
import json
from typing import Any
from uuid import uuid4

from sqlalchemy import Row, SQLColumnExpression, Select, delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import ScalarSelect

from backend.app.database.models import AlbumInProgress, UserAppState
from backend.app.database.repositories.spotify_tracking_records import CheckpointAccount, TrackingCompletion


LAST_CHECKED = "last_checked"
TRACKING_GENERATION = "spotify_tracking_generation"
CHECKPOINT_ACCOUNT = "spotify_tracking_account"
DEFERRED_COMPLETIONS = "spotify_tracking_deferred_completions"


def generation_value(user_id: SQLColumnExpression[int]) -> ScalarSelect[str | None]:
    """Project the opaque generation alongside a profile guard in one query."""
    return _app_state_value(user_id, TRACKING_GENERATION).scalar_subquery()


def read_checkpoint_account(session: Session, user_id: int) -> CheckpointAccount:
    row = _app_state_row(session, user_id, CHECKPOINT_ACCOUNT)
    return CheckpointAccount(row is not None, row[0] if row is not None else None)


def read_cursor(session: Session, user_id: int) -> str | None:
    row = _app_state_row(session, user_id, LAST_CHECKED)
    return row[0] if row is not None else None


def read_deferred_completions(session: Session, user_id: int) -> tuple[TrackingCompletion, ...]:
    row = _app_state_row(session, user_id, DEFERRED_COMPLETIONS)
    return tuple(TrackingCompletion(**record) for record in json.loads(row[0])) if row and row[0] else ()


def _app_state_row(session: Session, user_id: int, key: str) -> Row[tuple[str | None]] | None:
    return session.execute(_app_state_value(user_id, key)).one_or_none()


def _app_state_value(user_id: int | SQLColumnExpression[int], key: str) -> Select[tuple[str | None]]:
    return select(UserAppState.value).where(UserAppState.user_id == user_id, UserAppState.key == key)


def read_partials(session: Session, user_id: int) -> dict[str, Any]:
    albums = session.scalars(
        select(AlbumInProgress).where(AlbumInProgress.user_id == user_id)
        .order_by(AlbumInProgress.spotify_album_id)
    )
    partials = {}
    for album in albums:
        partials[album.spotify_album_id] = {
            "album_name": album.album_name,
            "artist": album.artist,
            "total_tracks": album.total_tracks,
            "played_tracks": list(album.played_tracks or []),
            "first_played": album.first_played,
            "last_played": album.last_played,
        }
    return partials


def stage_generation(session: Session, user_id: int) -> None:
    """Invalidate prior snapshots when a sync commits or credentials change."""
    _stage_app_state(session, user_id, TRACKING_GENERATION, uuid4().hex)


def stage_checkpoint_account(session: Session, user_id: int, spotify_user_id: str | None) -> None:
    _stage_app_state(session, user_id, CHECKPOINT_ACCOUNT, spotify_user_id)


def _stage_app_state(session: Session, user_id: int, key: str, value: str | None) -> None:
    statement = insert(UserAppState).values(user_id=user_id, key=key, value=value)
    session.execute(statement.on_conflict_do_update(
        index_elements=[UserAppState.user_id, UserAppState.key],
        set_={"value": statement.excluded.value},
    ))


def stage_progress(
    session: Session, user_id: int, *, cursor: str | None, partials: dict[str, Any],
    deferred_completions: tuple[TrackingCompletion, ...] = (),
) -> None:
    """Replace Spotify tracking progress while preserving the listen history."""
    _stage_app_state(session, user_id, LAST_CHECKED, cursor)
    if deferred_completions:
        _stage_app_state(session, user_id, DEFERRED_COMPLETIONS, json.dumps([
            asdict(completion) for completion in deferred_completions
        ]))
    else:
        session.execute(delete(UserAppState).where(
            UserAppState.user_id == user_id, UserAppState.key == DEFERRED_COMPLETIONS,
        ))
    existing = {
        album.spotify_album_id: album
        for album in session.scalars(
            select(AlbumInProgress).where(AlbumInProgress.user_id == user_id)
        )
    }
    stale_ids = existing.keys() - partials.keys()
    if stale_ids:
        session.execute(delete(AlbumInProgress).where(
            AlbumInProgress.user_id == user_id,
            AlbumInProgress.spotify_album_id.in_(stale_ids),
        ))

    for spotify_album_id, record in partials.items():
        album = existing.get(spotify_album_id)
        if album is None:
            album = AlbumInProgress(user_id=user_id, spotify_album_id=spotify_album_id)
            session.add(album)
        album.album_name = record.get("album_name") or "Unknown Album"
        album.artist = record.get("artist") or "Unknown Artist"
        album.total_tracks = record.get("total_tracks") or 0
        album.played_tracks = record.get("played_tracks") or []
        album.first_played = record.get("first_played")
        album.last_played = record.get("last_played")
