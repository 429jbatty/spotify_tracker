"""Persistent fixtures for tests using the current application schema."""

from uuid import NAMESPACE_URL, uuid5

from backend.app.database.engine import get_engine
from backend.app.database.models import User, UserSpotifyCredentials
from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen
from backend.app.database.repositories.album_records import album_display_key, listen_time
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.credit_repository import CreditRepository
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.schema import initialize_database
from backend.app.job_database import job_session
from backend.app.services.listening.plays import iso_time, utc_us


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


def fixture_mbid(label):
    """Turn descriptive fixture names into distinct canonical UUIDs."""
    return str(uuid5(NAMESPACE_URL, f"albumary-test:{label}"))


def load_profile_album_state(user_slug):
    with job_session() as session:
        user = UserRepository(session).require_user_by_slug(user_slug)
        return AlbumStateRepository(session, user.id).load(as_of_us=utc_us(), include_private=True)


def connect_spotify_fixture(session, *, user_id, refresh_token, spotify_user_id=None):
    session.commit()
    with listening_write(session):
        credentials = session.get(UserSpotifyCredentials, user_id)
        if credentials is None:
            credentials = UserSpotifyCredentials(user_id=user_id, refresh_token=refresh_token)
            session.add(credentials)
        credentials.refresh_token = refresh_token
        credentials.spotify_user_id = spotify_user_id
        now = utc_us()
        credentials.connected_at = iso_time(now)
        if spotify_user_id:
            IngestionSourceRepository(session).connect_spotify(user_id, spotify_user_id, now_us=now)


def stage_shared_album(session, *, artist, name, group_mbid=None, release_mbid=None, **fields):
    """Stage a verified test catalog row with distinct identity unless specified."""
    album_key = fields.pop("album_key", album_display_key(artist, name))
    album = ListeningAlbum(
        artist=artist, name=name, album_key=album_key, release_group_mbid=group_mbid or fixture_mbid(album_key),
        release_mbid=release_mbid, source=fields.pop("source", "musicbrainz"),
        entry_source=fields.pop("entry_source", "manual"), metadata_json=fields.pop("metadata_json", {}),
        **fields,
    )
    session.add(album)
    return album


def seed_album_state(session, user, state):
    """Set up albums and migrated display evidence without a provider call."""
    user_id = user.id
    session.commit()
    with listening_write(session):
        library = ListeningLibraryRepository(session, user_id)
        for record in state.get("completed_albums", {}).values():
            artist, name = record["artist"], record["name"]
            group = record.get("release_group_mbid") or fixture_mbid(album_display_key(artist, name))
            existing = ListeningCatalogRepository(session).shared_group(group)
            field_names = ("artist_mbid", "label", "release_year", "release_month", "release_day",
                           "image_url", "remote_image_url", "local_image_path")
            fields = {field: record[field] for field in field_names if field in record}
            if "image_url" in fields:
                fields.setdefault("remote_image_url", fields["image_url"])
            album = existing or stage_shared_album(
                session, artist=artist, name=name, group_mbid=group, release_mbid=record.get("release_mbid"),
                metadata_json={field: record[field] for field in ("tracklist", "genres", "tags", "primary_type")
                               if field in record}, source=record.get("source", "musicbrainz"),
                entry_source=record.get("entry_source", "manual"), **fields,
            )
            session.flush()
            membership = library.ensure(album.id, now_us=utc_us(), origin={"kind": "manual"})
            membership.rating = record.get("rating")
            membership.notes = record.get("notes")
            membership.your_tags = record.get("your_tags", [])
            for display in record.get("listen_history", []):
                at_us, _, precision = listen_time(display)
                session.add(ListeningAlbumListen(user_id=user_id, album_id=album.id, source="legacy",
                          listened_at_us=at_us, legacy_context_json={"original_listened_at": display,
                          "precision": precision, "original_source": record.get("entry_source", "manual")}))
            CreditRepository(session).stage_changed_album_credits([album.id])


def seed_profile_album_state(state, *, user_slug):
    with job_session() as session:
        user = ensure_test_profile(session, slug=user_slug)
        seed_album_state(session, user, state)
