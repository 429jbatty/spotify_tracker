"""Opt-in target ORM registry; legacy app models remain on 0004 until integration.

The initial tables are copies of the immutable 0005 contract. Future runtime
changes must use this registry/new revisions, never edit the frozen contract.
"""

from sqlalchemy.orm import registry

from backend.app.database.migrations.listening_v1.schema import PRESERVED_TABLES, metadata
from backend.app.database.models import Base as LegacyBase

# Copy the frozen contract into a separate runtime registry; preserved tables
# supply the real account/profile foreign-key targets instead of the schema stub.
target_metadata = metadata()
target_metadata.remove(target_metadata.tables["users"])
for name in PRESERVED_TABLES:
    LegacyBase.metadata.tables[name].to_metadata(target_metadata)
mapper_registry = registry(metadata=target_metadata)
ListeningBase = mapper_registry.generate_base()


class SubmittedMetadata(ListeningBase):
    """Immutable reported song fields shared by exact five-field identity."""

    __table__ = target_metadata.tables["submitted_metadata"]


class RecordingAutoMapping(ListeningBase):
    """Shared automatic recording result and genuine-miss retry state."""

    __table__ = target_metadata.tables["recording_auto_mapping"]


class RecordingManualMapping(ListeningBase):
    """One profile's correction for a shared submitted identity."""

    __table__ = target_metadata.tables["recording_manual_mapping"]


class ListeningAlbum(ListeningBase):
    """Shared identified album or profile-private unresolved catalog row."""

    __table__ = target_metadata.tables["albums"]


class AlbumLookupCache(ListeningBase):
    """Typed shared lookup result, separate from private reports and corrections."""

    __table__ = target_metadata.tables["album_lookup_cache"]


class IngestionSource(ListeningBase):
    """Owned import receipt or ongoing acquisition connection and checkpoint."""

    __table__ = target_metadata.tables["ingestion_sources"]


class SongEvent(ListeningBase):
    """One retained playback with immutable original evidence and derived resolution."""

    __table__ = target_metadata.tables["song_events"]


class AlbumAttempt(ListeningBase):
    """Pinned completion reference and bounds for one candidate album performance."""

    __table__ = target_metadata.tables["album_attempts"]


class AttemptEvent(ListeningBase):
    """One event credited to one eligible position of an album attempt."""

    __table__ = target_metadata.tables["attempt_events"]


class ListeningUserAlbum(ListeningBase):
    """Profile membership with immutable initial addition provenance."""

    __table__ = target_metadata.tables["user_albums"]


class ListeningAlbumListen(ListeningBase):
    """Completed manual, automatic, or migrated legacy listening-history entry."""

    __table__ = target_metadata.tables["album_listens"]


class ListeningImportLog(ListeningBase):
    """Preserved import diagnostic attached to its owned ingestion source."""

    __table__ = target_metadata.tables["import_session_logs"]
