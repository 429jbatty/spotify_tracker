"""Database setup helpers for tests."""

from backend.app.database.engine import get_engine
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.schema import initialize_database
from backend.app.job_database import job_session


def create_schema(database_url):
    engine = get_engine(database_url)
    try:
        initialize_database(engine)
    except Exception:
        engine.dispose()
        raise
    return engine


def load_default_album_state():
    with job_session() as session:
        user = UserRepository(session).ensure_default_user()
        return AlbumStateRepository(session, user).load()


def restore_default_album_state(state):
    with job_session() as session:
        user = UserRepository(session).ensure_default_user()
        AlbumStateRepository(session, user).replace(state)
