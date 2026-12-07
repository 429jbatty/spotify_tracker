"""Runtime listening mappings derived from the frozen initial table contract."""

from backend.app.database.migrations.listening_v1.schema import metadata
from backend.app.database.models.base import Base

# Copy only listening tables. Preserved infrastructure is already registered on
# Base, including the real users foreign-key target.
for table in metadata().sorted_tables:
    if table.name != "users":
        table.to_metadata(Base.metadata)


class SubmittedMetadata(Base):
    """Immutable reported song fields shared by exact five-field identity."""

    __table__ = Base.metadata.tables["submitted_metadata"]


class RecordingAutoMapping(Base):
    """Shared automatic recording result and genuine-miss retry state."""

    __table__ = Base.metadata.tables["recording_auto_mapping"]


class RecordingManualMapping(Base):
    """One profile's correction for a shared submitted identity."""

    __table__ = Base.metadata.tables["recording_manual_mapping"]


class ListeningAlbum(Base):
    """Shared identified album or profile-private unresolved catalog row."""

    __table__ = Base.metadata.tables["albums"]


class AlbumLookupCache(Base):
    """Typed shared lookup result, separate from private reports and corrections."""

    __table__ = Base.metadata.tables["album_lookup_cache"]


class IngestionSource(Base):
    """Owned import receipt or ongoing acquisition connection and checkpoint."""

    __table__ = Base.metadata.tables["ingestion_sources"]


class SongEvent(Base):
    """One retained playback with immutable original evidence and derived resolution."""

    __table__ = Base.metadata.tables["song_events"]


class AlbumAttempt(Base):
    """Pinned completion reference and bounds for one candidate album performance."""

    __table__ = Base.metadata.tables["album_attempts"]


class AttemptEvent(Base):
    """One event credited to one eligible position of an album attempt."""

    __table__ = Base.metadata.tables["attempt_events"]


class ListeningUserAlbum(Base):
    """Profile membership with immutable initial addition provenance."""

    __table__ = Base.metadata.tables["user_albums"]


class ListeningAlbumListen(Base):
    """Completed manual, automatic, or migrated legacy listening-history entry."""

    __table__ = Base.metadata.tables["album_listens"]


class ListeningImportLog(Base):
    """Preserved import diagnostic attached to its owned ingestion source."""

    __table__ = Base.metadata.tables["import_session_logs"]
