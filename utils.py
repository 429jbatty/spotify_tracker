import os
from dotenv import load_dotenv

from backend.app.job_database import job_session
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository

load_dotenv()


def load_state():
    with job_session() as session:
        user = UserRepository(session).ensure_default_user()
        return AlbumStateRepository(session, user).load()


def save_state(state):
    with job_session() as session:
        user = UserRepository(session).ensure_default_user()
        AlbumStateRepository(session, user).replace(state)


def get_local_credentials():
    return {
        "client_id": os.environ.get("SPOTIFY_CLIENT_ID"),
        "client_secret": os.environ.get("SPOTIFY_CLIENT_SECRET"),
        "redirect_uri": os.environ.get("SPOTIFY_REDIRECT_URI"),
        "refresh_token": None,
    }
