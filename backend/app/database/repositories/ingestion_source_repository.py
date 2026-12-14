"""Owned acquisition sources and guarded local checkpoints."""

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import func, or_, select, update

from backend.app.database.repositories.product_events import record_import
from backend.app.database.listening_validation import integer, nonblank, object_json
from backend.app.database.models.listening import IngestionSource, ListeningImportLog
from .listening.transaction import require_write


class SourceConflict(RuntimeError):
    """Acquisition cannot commit against a stale, disconnected, or conflicting source."""

    pass


@dataclass(frozen=True)
class SourceSnapshot:
    """Source fencing fields captured before leaving the database."""

    user_id: int
    source_id: int
    incarnation: str
    generation: int
    checkpoint: dict | None

    @classmethod
    def capture(cls, source):
        """Capture the identity and checkpoint of an acquisition source.

        Args:
            source: An owned IngestionSource loaded in a read or write unit.
        """
        return cls(source.user_id, source.id, source.incarnation, source.generation, source.checkpoint_json)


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

    def require_snapshot(self, snapshot):
        """Recheck source eligibility and captured checkpoint before staging events.

        Args:
            snapshot: Source state captured before acquisition.
        """
        require_write(self.session)
        row = self.require_acquiring(snapshot.user_id, snapshot.source_id)
        if SourceSnapshot.capture(row) != snapshot:
            raise SourceConflict("Stale source checkpoint")
        return row

    def checkpoint_snapshot(self, snapshot, *, checkpoint, now_us, **state):
        """Advance a captured acquisition snapshot with optional state changes.

        Args:
            snapshot: Source state captured before acquisition.
            checkpoint: New checkpoint object or None.
            now_us: UTC epoch microseconds.
            **state: Optional progress or lifecycle fields for checkpoint().
        """
        return self.checkpoint(
            snapshot.user_id, snapshot.source_id, incarnation=snapshot.incarnation,
            generation=snapshot.generation, expected_checkpoint=snapshot.checkpoint,
            checkpoint=checkpoint, now_us=now_us, **state,
        )

    def polling_connections(self, providers, *, user_id=None):
        """List connected polling sources supported by the caller's dispatch table.

        Args:
            providers: Eligible provider names.
            user_id: Optional owning profile ID.
        """
        query = select(IngestionSource).where(
            IngestionSource.kind == "connection",
            IngestionSource.transport == "poll",
            IngestionSource.connection_state == "connected",
            IngestionSource.provider.in_(providers),
        )
        if user_id is not None:
            query = query.where(IngestionSource.user_id == user_id)
        return list(self.session.scalars(query.order_by(IngestionSource.user_id, IngestionSource.id)))

    def _polling_accounts(self, user_id, provider):
        return select(IngestionSource).where(
            IngestionSource.user_id == user_id, IngestionSource.provider == provider,
            IngestionSource.kind == "connection", IngestionSource.transport == "poll",
        )

    def polling_account_state(self, user_id, provider):
        """Capture retained lifecycle versions to fence off-lock account validation."""
        rows = self.session.scalars(self._polling_accounts(user_id, provider).order_by(IngestionSource.id))
        return tuple((row.id, row.incarnation, row.generation) for row in rows)

    def polling_connection(self, user_id, provider, account_key=None):
        """Find the active provider connection or a named account's retained source."""
        condition = (
            IngestionSource.connection_state == "connected" if account_key is None
            else IngestionSource.account_key == account_key
        )
        return self.session.scalar(self._polling_accounts(user_id, provider).where(condition))

    def connect_polling_account(self, user_id, provider, account_key, *, now_us, activation_checkpoint=None):
        """Activate one account per provider and fence workers while retaining history.

        A supplied activation checkpoint replaces retained coverage only when
        entering a new active period. Existing clients can retain their cursor.
        """
        require_write(self.session)
        nonblank(account_key)
        current = self.polling_connection(user_id, provider)
        if current is not None and current.account_key != account_key:
            self.disconnect_polling_account(user_id, provider, now_us=now_us)
        named = self.polling_connection(user_id, provider, account_key)
        if named is None:
            return self.create(user_id, provider=provider, kind="connection", transport="poll",
                               now_us=now_us, account_key=account_key, checkpoint=activation_checkpoint)
        snapshot = SourceSnapshot.capture(named)
        checkpoint = snapshot.checkpoint
        if named.connection_state == "disconnected" and activation_checkpoint is not None:
            checkpoint = activation_checkpoint
        return self.checkpoint_snapshot(snapshot, checkpoint=checkpoint, now_us=now_us, connection_state="connected")

    def disconnect_polling_account(self, user_id, provider, *, now_us):
        """Fence the active provider connection while retaining its reports and cursor."""
        require_write(self.session)
        current = self.polling_connection(user_id, provider)
        if current is not None:
            snapshot = SourceSnapshot.capture(current)
            self.checkpoint_snapshot(snapshot, checkpoint=snapshot.checkpoint, now_us=now_us,
                                     connection_state="disconnected")

    def imports(self, *, user_id=None, provider=None, account_key=None, active=False):
        """Select import receipts in stable newest-first order.

        Args:
            user_id: Optional owner ID. Only background recovery uses all users.
            provider: Optional provider namespace.
            account_key: Optional source account namespace.
            active: Limit to queued or interrupted running work.
        """
        query = select(IngestionSource).where(IngestionSource.kind == "import")
        for column, value in ((IngestionSource.user_id, user_id), (IngestionSource.provider, provider),
                              (IngestionSource.account_key, account_key)):
            if value is not None:
                query = query.where(column == value)
        if active:
            query = query.where(IngestionSource.import_status.in_(("queued", "running")))
        return self.session.scalars(query.order_by(IngestionSource.id.desc()))

    def import_for_worker(self, source_id):
        """Find a receipt previously scheduled by an authorized application path.

        Args:
            source_id: Application-issued receipt ID from the worker queue.
        """
        return self.session.scalar(select(IngestionSource).where(
            IngestionSource.id == source_id, IngestionSource.kind == "import",
        ))

    def import_logs(self, user_id, source_id, *, limit, order):
        """Read the existing log stream only for an owned public receipt.

        Args:
            user_id: Owning profile.
            source_id: Import receipt identifier.
            limit: Requested size, clamped to the range 1–500.
            order: Chronological sort direction.
        """
        row = self.require(user_id, source_id)
        if row.kind != "import" or row.provider not in ("spotify", "lastfm"):
            raise KeyError("Import receipt not found.")
        query = select(ListeningImportLog).where(ListeningImportLog.import_session_id == source_id)
        columns = (ListeningImportLog.created_at, ListeningImportLog.id)
        if order == "desc":
            columns = tuple(column.desc() for column in columns)
        return self.session.scalars(query.order_by(*columns).limit(max(1, min(limit, 500))))

    def log_import(self, source_id, *, timestamp, level, phase, message, metadata=None):
        """Stage one bounded receipt lifecycle log in the caller's write unit.

        Args:
            source_id: Import source whose owned state was already checked.
            timestamp: UTC ISO timestamp.
            level: Severity classification.
            phase: Source phase for the log entry.
            message: Application-controlled explanation.
            metadata: Optional safe counters or diagnostic codes.
        """
        require_write(self.session)
        self.session.add(ListeningImportLog(import_session_id=source_id, created_at=timestamp,
            level=level, stage=phase, message=message, metadata_json=metadata or {}))

    def spotify_archive_duplicate(self, user_id, file_sha256):
        """Find the first owned receipt with the same archived file hash.

        Args:
            user_id: Owning profile.
            file_sha256: Original file's SHA-256 hex digest.
        """
        receipt = IngestionSource.receipt_json
        return self.session.scalar(select(IngestionSource.id).where(
            IngestionSource.user_id == user_id, IngestionSource.kind == "import",
            IngestionSource.provider == "spotify", IngestionSource.transport == "upload",
            or_(receipt["file_sha256"].as_string() == file_sha256,
                receipt["legacy_receipt"]["file_sha256"].as_string() == file_sha256),
        ).order_by(IngestionSource.id).limit(1))

    def lastfm_watermark(self, user_id, account_key):
        """Return the last trusted finite-poll boundary, including acquired resumes.

        Args:
            user_id: Owning profile.
            account_key: Casefolded Last.fm account name.
        """
        value = IngestionSource.checkpoint_json["acquired_through_us"].as_integer()
        return self.session.scalar(select(func.max(value)).where(
            IngestionSource.user_id == user_id, IngestionSource.kind == "import",
            IngestionSource.provider == "lastfm", IngestionSource.transport == "poll",
            IngestionSource.account_key == account_key,
            IngestionSource.progress_json["phase"].as_string() == "acquired",
        ))

    def create(self, user_id, *, provider, kind, transport, now_us, account_key=None, receipt=None, checkpoint=None):
        """Create an import receipt or ongoing acquisition connection.

        Args:
            user_id: Owning profile identifier.
            provider: Provider namespace, such as spotify or lastfm.
            kind: Acquisition lifecycle: import or connection.
            transport: Acquisition mode: upload, poll, or push.
            now_us: Creation time in UTC epoch microseconds.
            account_key: Provider account identity, required for poll and push.
            receipt: Initial import-only provenance object, or None for an empty receipt.
            checkpoint: Optional initial acquisition checkpoint.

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
            connection_state="connected" if kind == "connection" else None,
            checkpoint_json=object_json(checkpoint) if checkpoint is not None else None)
        self.session.add(row)
        self.session.flush()
        if kind == "import":
            record_import(self.session, row)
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
        saved = self.require(user_id, source_id)
        if import_status in ("completed", "failed"):
            record_import(self.session, saved, finished=True)
        return saved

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
