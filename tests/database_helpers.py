"""Database setup helpers for tests."""

from datetime import datetime, timezone

from backend.app.database.engine import get_engine
from sqlalchemy import delete
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.models import AlbumInProgress, User, UserAppState, UserSpotifyCredentials
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.schema import initialize_database
from backend.app.database.transactions import begin_write
from backend.app.job_database import job_session


def create_schema(database_url):
    engine = get_engine(database_url)
    try:
        initialize_database(engine)
    except Exception:
        engine.dispose()
        raise
    return engine


def ensure_test_profile(session, *, slug: str, display_name: str | None = None) -> User:
    profile = UserRepository(session).get_user_by_slug(slug)
    if profile is None:
        profile = User(slug=slug, display_name=display_name or slug, is_active=True)
        session.add(profile)
        session.flush()
    return profile


def load_profile_album_state(user_slug):
    with job_session() as session:
        user = UserRepository(session).require_user_by_slug(user_slug)
        return AlbumStateRepository(session, user).load()


def seed_tracking_progress(session, user_id, *, cursor, partials):
    begin_write(session)
    statement = insert(UserAppState).values(user_id=user_id, key="last_checked", value=cursor)
    session.execute(statement.on_conflict_do_update(
        index_elements=[UserAppState.user_id, UserAppState.key], set_={"value": statement.excluded.value},
    ))
    session.execute(delete(AlbumInProgress).where(AlbumInProgress.user_id == user_id))
    session.add_all(AlbumInProgress(user_id=user_id, spotify_album_id=album_id, **values)
                    for album_id, values in partials.items())
    session.commit()


def connect_spotify_fixture(session, *, user_id, refresh_token, spotify_user_id=None):
    # Legacy-schema fixtures populate credentials directly. The real connect
    # workflow requires a 0005 ingestion source and is covered there.
    begin_write(session)
    credentials = session.get(UserSpotifyCredentials, user_id)
    if credentials is None:
        credentials = UserSpotifyCredentials(user_id=user_id, refresh_token=refresh_token)
        session.add(credentials)
    credentials.refresh_token = refresh_token
    credentials.spotify_user_id = spotify_user_id
    credentials.connected_at = datetime.now(timezone.utc).isoformat()
    session.commit()


def seed_album_state(session, user, state):
    """Populate a fixture using ordinary album additions and tracking progress."""
    library = AlbumLibrary(session, user)
    for record in state.get("completed_albums", {}).values():
        library.add_album(record)
    seed_tracking_progress(
        session, user.id, cursor=state.get("last_checked"), partials=state.get("albums_in_progress", {}),
    )


def seed_profile_album_state(state, *, user_slug):
    with job_session() as session:
        user = ensure_test_profile(session, slug=user_slug)
        seed_album_state(session, user, state)
