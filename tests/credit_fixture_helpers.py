"""Credit fixtures in the current listening schema, with deterministic identities."""

from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum
from backend.app.database.repositories.album_records import listen_time
from tests.database_helpers import fixture_mbid


def credit_album(**values):
    key = values["album_key"]
    return ListeningAlbum(release_group_mbid=fixture_mbid(key), **values)


def credit_membership(*, user_id, album_id):
    return ListeningUserAlbum(user_id=user_id, album_id=album_id, your_tags=[], added_at_us=1)


def credit_listen(*, user_id, album_id, listened_at, source):
    at_us, _, _ = listen_time(listened_at)
    return ListeningAlbumListen(user_id=user_id, album_id=album_id, listened_at_us=at_us,
                                source="manual", legacy_context_json=None)
