"""Database setup helpers for tests."""

from datetime import datetime, timezone

from backend.app.database.engine import get_engine
from backend.app.database.models import User
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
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
    spotify_tracking_state.stage_progress(session, user_id, cursor=cursor, partials=partials)
    session.commit()


def connect_spotify_fixture(session, *, user_id, refresh_token, spotify_user_id=None):
    begin_write(session)
    SpotifyCredentialsRepository(session).connect_profile(
        user_id=user_id, refresh_token=refresh_token, spotify_user_id=spotify_user_id,
        scope=None, connected_at=datetime.now(timezone.utc).isoformat(),
    )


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
