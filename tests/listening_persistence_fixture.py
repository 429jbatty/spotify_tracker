"""File-backed, opt-in target schema fixtures; no providers or app startup."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from uuid import UUID

from alembic import command
from sqlalchemy.orm import sessionmaker

from backend.app.database.engine import get_engine
from backend.app.database.migration_runtime import alembic_config
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening.acquisition_batch import StagedReport
from backend.app.database.listening_validation import submission_key
from backend.app.database.models.listening import SongEvent
from sqlalchemy import select
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
from backend.app.database.repositories.song_event_repository import SongEventRepository

NOW = 1_800_000_000_000_000
GROUP = str(UUID(int=101))
RELEASE = str(UUID(int=102))
OTHER_RELEASE = str(UUID(int=103))


def upgrade(engine, revision="head", *, allow=True):
    config = alembic_config(); config.attributes["allow_listening_schema"] = allow
    with engine.connect() as c:
        config.attributes["connection"] = c
        command.upgrade(config, revision)


def reference(count=10):
    return {"media": [{"position": 1, "tracks": [{"position": i, "title": f"Song {i}"} for i in range(1, count + 1)]}]}


class ListeningPersistenceFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "target.sqlite"
        self.engine = get_engine("sqlite:///" + str(self.path)); self.addCleanup(self.engine.dispose)
        upgrade(self.engine)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)
        with self.engine.begin() as c:
            for user in (1, 2, 3, 4):
                c.exec_driver_sql("INSERT INTO users (id,slug,display_name,is_active,spotify_sync_enabled,profile_uuid) VALUES (?,?,?,1,0,?)",
                                  (user, f"profile-{user}", f"Profile {user}", str(UUID(int=user))))
        with self.sessions() as s, listening_write(s):
            catalog = ListeningCatalogRepository(s)
            album = catalog.create(artist="Artist", name="Album", album_key="Artist - Album", release_group_mbid=GROUP,
                                   metadata={"primary_type": "Album"})
            self.album_id = album.id
            catalog.set_reference(album.id, user_id=1, release_mbid=RELEASE, tracklist=reference(), now_us=NOW)
            self.source_id = IngestionSourceRepository(s).create(1, provider="spotify", kind="import", transport="upload", now_us=NOW).id
            self.other_source_id = IngestionSourceRepository(s).create(2, provider="lastfm", kind="import", transport="poll", account_key="fixture-account", now_us=NOW).id

    def plays(self, session, count=9, *, start=NOW, source_id=None, user_id=1, prefix="Song", times=None):
        repo = SongEventRepository(session); result = []
        source_id = source_id or self.source_id
        for i in range(1, count + 1):
            title = f"{prefix} {i}"
            moment = times[i - 1] if times is not None else start + (i - 1) * 1_000_000
            identity = dict(title=title, artist="Artist", release_name="Album", track_number=None, duration_ms=None,
                            identity_key=submission_key(title, "Artist", "Album"))
            report = StagedReport(event=dict(listened_at_us=moment, item_key=f"{start}:{i}",
                replay_key=hashlib.sha256(f"{title}:{moment}".encode()).digest(), source_time=str(moment),
                time_semantics="end", precision="second", original_report_json={"source_payload": {"song": title, "time": moment}}), identity=identity)
            source = IngestionSourceRepository(session).require(user_id, source_id)
            _, ids = repo.stage_batch(source, [report], now_us=NOW)
            event = session.get(SongEvent, next(iter(ids)))
            repo.resolve(user_id, event.id, album_id=self.album_id, status="resolved")
            result.append(event.id)
        return result

    @staticmethod
    def matches(ids):
        return [{"event_id": event, "disc_position": 1, "track_position": i, "match_method": "title"}
                for i, event in enumerate(ids, 1)]
