"""Owned acquisition sources and guarded local checkpoints."""

from uuid import uuid4

from sqlalchemy import select, update

from backend.app.database.listening_validation import integer, nonblank, object_json
from backend.app.database.models.listening import IngestionSource
from .listening.transaction import require_write


class SourceConflict(RuntimeError):
    """Acquisition cannot commit against a stale, disconnected, or conflicting source."""

    pass


class IngestionSourceRepository:
    """Persist owned acquisition lifecycles with fenced checkpoint updates."""

    def __init__(self, session):
        """Bind source operations to a caller-owned session.

        Args:
            session: SQLAlchemy session for reads and listening_write mutations.
        """
        self.session = session

    def require(self, user_id, source_id):
        """Load a source only when it belongs to the requested profile.

        Args:
            user_id: Owning profile identifier.
            source_id: Ingestion source identifier.

        Returns:
            The owned source.

        Raises:
            KeyError: The source is missing or belongs to another profile.
        """
        row = self.session.scalar(select(IngestionSource).where(IngestionSource.id == source_id,
                                                               IngestionSource.user_id == user_id))
        if row is None:
            raise KeyError("Source not found for profile")
        return row

    def require_acquiring(self, user_id, source_id):
        """Load an owned source that can accept new acquisition events.

        Args:
            user_id: Owning profile identifier.
            source_id: Ingestion source identifier.

        Returns:
            The owned, actively acquiring source.

        Raises:
            KeyError: The source is missing or belongs to another profile.
            SourceConflict: The connection is disconnected or import is finished.
        """
        row = self.require(user_id, source_id)
        if row.kind == "connection" and row.connection_state != "connected":
            raise SourceConflict("Source is disconnected")
        if row.kind == "import" and row.import_status not in ("queued", "running"):
            raise SourceConflict("Acquisition is not active")
        return row

    def create(self, user_id, *, provider, kind, transport, now_us, account_key=None, receipt=None):
        """Create an import receipt or ongoing acquisition connection.

        Args:
            user_id: Owning profile identifier.
            provider: Provider namespace, such as spotify or lastfm.
            kind: Acquisition lifecycle: import or connection.
            transport: Acquisition mode: upload, poll, or push.
            now_us: Creation time in UTC epoch microseconds.
            account_key: Provider account identity, required for poll and push.
            receipt: Initial import-only provenance object, or None for an empty receipt.

        Returns:
            The flushed source with a new incarnation and initial generation.

        Raises:
            ValueError: Acquisition fields or receipt shape are invalid.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        integer(now_us)
        nonblank(provider)
        if kind not in ("import", "connection") or transport not in ("upload", "poll", "push"):
            raise ValueError("Invalid acquisition branch")
        if transport != "upload":
            nonblank(account_key)
        row = IngestionSource(user_id=user_id, provider=provider, kind=kind, transport=transport,
            account_key=account_key, incarnation=str(uuid4()), generation=0, created_at_us=now_us, updated_at_us=now_us,
            import_status="queued" if kind == "import" else None, finished_at_us=None,
            receipt_json=object_json(receipt or {}) if kind == "import" else None,
            progress_json={"phase": "queued"} if kind == "import" else None,
            connection_state="connected" if kind == "connection" else None, checkpoint_json=None)
        self.session.add(row)
        self.session.flush()
        return row

    def checkpoint(self, user_id, source_id, *, incarnation, generation, expected_checkpoint,
                   checkpoint, now_us, progress=None, import_status=None, connection_state=None):
        """Advance acquisition state only if the caller still owns its snapshot.

        Commit this in the same listening_write transaction as accepted events so a
        cursor cannot advance without the corresponding retained reports.

        Args:
            user_id: Owning profile identifier.
            source_id: Source whose state is being committed.
            incarnation: Source incarnation captured before acquisition.
            generation: Expected generation captured before acquisition.
            expected_checkpoint: Checkpoint object observed before acquisition, including None.
            checkpoint: New checkpoint object, or None to clear it.
            now_us: Commit time in UTC epoch microseconds.
            progress: New import-only progress object, or None to leave it unchanged.
            import_status: New import status, or None to leave it unchanged.
            connection_state: New connection state, or None to leave it unchanged.

        Returns:
            The updated source with its generation incremented.

        Raises:
            SourceConflict: Snapshot is stale or the connection is disconnected.
            ValueError: State fields do not apply to this source kind or are malformed.
            KeyError: The source is missing or inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        row = self.require(user_id, source_id)
        if row.incarnation != incarnation or row.generation != generation or row.checkpoint_json != expected_checkpoint:
            raise SourceConflict("Stale source checkpoint")
        if checkpoint is not None:
            object_json(checkpoint)
        if row.kind == "connection" and row.connection_state != "connected" and connection_state != "connected":
            raise SourceConflict("Source is disconnected")
        values = {"checkpoint_json": checkpoint, "generation": generation + 1, "updated_at_us": integer(now_us)}
        if progress is not None:
            if row.kind != "import":
                raise ValueError("Connection has no import progress")
            values["progress_json"] = object_json(progress)
        if import_status is not None:
            if row.kind != "import":
                raise ValueError("Connection has no import status")
            values.update(import_status=import_status, finished_at_us=now_us if import_status in ("completed", "failed") else None)
        if connection_state is not None:
            if row.kind != "connection":
                raise ValueError("Import has no connection state")
            values["connection_state"] = connection_state
        # Compare-and-swap guards the write as well as the preceding in-memory
        # check, so a stale acquisition cannot advance a replacement source.
        result = self.session.execute(update(IngestionSource).where(IngestionSource.id == source_id,
            IngestionSource.user_id == user_id, IngestionSource.incarnation == incarnation,
            IngestionSource.generation == generation).values(**values))
        if result.rowcount != 1:
            raise SourceConflict("Stale source generation")
        self.session.flush()
        return self.require(user_id, source_id)

    @staticmethod
    def public_origin(row):
        # Explicit whitelist: never expose receipt artifacts, raw reports or credentials.
        """Return the source fields safe to expose as listening provenance.

        Args:
            row: IngestionSource row to describe.

        Returns:
            A dictionary containing only id, provider, kind, and transport.
        """
        return {"id": row.id, "provider": row.provider, "kind": row.kind, "transport": row.transport}
