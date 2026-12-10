"""Stream, resume and checkpoint native Spotify archive entries."""

from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from backend.app.observability import stage, count, cache_lookup
from backend.app.observability.measurements import measured

from backend.app.clients.spotify_catalog import SpotifyCatalogTrack, SpotifyCatalogUnavailable, resolve_tracks_by_uri
from backend.app.config import get_settings
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceConflict
from backend.app.database.repositories.listening.acquisition_batch import ReplayRecheckRequired
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services.imports.acquisition_receipts import change_progress
from backend.app.services.imports.spotify_archive import (
    iter_spotify_history_events_with_provenance, spotify_history_entries_from_zip, spotify_zip_member_count,
)
from backend.app.services.imports.spotify_source import file_sha256
from backend.app.services.listening.resolution import DUE_BATCH_SIZE
from backend.app.services.listening.ingestion import AcquisitionBatch, StagedAcquisition, stage_acquisition
from backend.app.services.listening.plays import PlayCandidate, RecheckOriginal, iso_time, utc_us, validate_play
from backend.app.services.listening.adapters.spotify import ParsedZipPlay, prepare_zip_play


# Bounds on memory and how many raw report writes one lock can cover.
ZIP_BATCH_ROWS = 1000
HYDRATION_CACHE_TRACKS = 4096


def _stream_rows(artifact, entries):
    """Yield each raw item with its stable checkpoint position.

    Args:
        artifact: Filesystem path to the temporary ZIP.
        entries: Validated streamable members ordered as they appear in the ZIP.
    """
    for member_index, member in enumerate(entries):
        for item in iter_spotify_history_events_with_provenance(artifact, member.filename):
            yield (member_index, item.source_index), item


@dataclass(frozen=True)
class ArchivePosition:
    """Last consumed ZIP member and source row, including skipped rows."""

    coordinates: tuple[int, int]

    @classmethod
    def from_checkpoint(cls, checkpoint):
        """Decode the last committed position, defaulting to before the first row.

        Args:
            checkpoint: Persisted archive checkpoint, if a batch has committed.

        Returns:
            Archive position from which the next batch resumes.
        """
        return cls(tuple((checkpoint or {}).get("position", (-1, 0))))

    def checkpoint(self):
        """Encode the archive cursor for the source checkpoint."""
        return {"position": list(self.coordinates)}


class ZipBatchPreparer:
    """Run-scoped ZIP replay discovery and bounded catalog hydration."""

    def __init__(self, probe_replays, resolve):
        """Compose a run-scoped ZIP batch preparer.

        Args:
            probe_replays: Short-read callback returning untrusted replay hints.
            resolve: Catalog client returning an entry per requested track URI.
        """
        self.probe_replays = probe_replays
        self.resolve = resolve
        self.catalog_cache = OrderedDict()

    @measured("prepare_source")
    def prepare(self, snapshot, items, now_us):
        """Produce accepted plays, skips or replay checks before taking a write lock.

        Args:
            snapshot: Expected source owner and generation.
            items: Original streamed items with archive positions.
            now_us: Acquisition timestamp used for validation.
        """
        prepared = [
            prepare_zip_play(row.event, member=row.source_file, index=row.source_index, now_us=now_us)
            for _, row in items
        ]
        missing_uris = set()
        # A recognized replay does not repeat Spotify requests, including reuploads
        # with different receipt IDs. The writer repeats this lookup under its lock.
        originals = [item.original for item in prepared
                     if isinstance(item, ParsedZipPlay) and item.requires_names]
        hints = self.probe_replays(snapshot, originals)
        for index, item in enumerate(prepared):
            if not isinstance(item, ParsedZipPlay) or not item.requires_names:
                continue
            if item.original.item_key in hints:
                prepared[index] = RecheckOriginal(item.original, now_us=now_us)
            elif item.uri:
                missing_uris.add(item.uri)
        catalog_cache = self.catalog_cache
        for uri in missing_uris & catalog_cache.keys():
            catalog_cache.move_to_end(uri)
        for _uri in missing_uris:
            cache_lookup("spotify_zip_hydration", "memo_hit" if _uri in catalog_cache else "miss")
        uncached = sorted(missing_uris - catalog_cache.keys())
        if uncached:
            # A transport failure leaves the batch uncommitted and the artifact
            # resumable. An authoritative absent track is a bounded item diagnostic.
            resolved = self.resolve(uncached)
            if not isinstance(resolved, dict) or set(uncached) != resolved.keys() or any(
                track is not None and (not isinstance(track, SpotifyCatalogTrack) or track.track_uri != uri)
                for uri, track in resolved.items()
            ):
                raise SpotifyCatalogUnavailable("Spotify returned an incomplete catalog batch.")
            catalog_cache.update((uri, resolved[uri]) for uri in uncached)
            while len(catalog_cache) > HYDRATION_CACHE_TRACKS:
                catalog_cache.popitem(last=False)
        candidates = [
            item.candidate(catalog_cache.get(item.uri)) if isinstance(item, ParsedZipPlay) else item
            for item in prepared
        ]
        return AcquisitionBatch([
            validate_play(item, now_us) if isinstance(item, PlayCandidate) else item
            for item in candidates
        ])


class SpotifyZipImport:
    """Resume and checkpoint Spotify ZIP archive batches."""

    def __init__(self, session, reader, preparer, writer):
        """Compose a worker for one Spotify ZIP receipt.

        Args:
            session: Worker session for short reads and atomic batch writes.
            reader: Archive iterator factory yielding rows with their positions.
            preparer: Run-local replay and hydration preparer.
            writer: Shared writer that stages acquisition in the active transaction.
        """
        self.session = session
        self.reader = reader
        self.preparer = preparer
        self.writer = writer

    def acquire(self, receipt, snapshot):
        """Resume an owned upload from its last committed archive position.

        Args:
            receipt: Private archive provenance and artifact handle.
            snapshot: Source state captured by the dispatcher.

        Returns:
            Staged acquisition with the committed source snapshot and bounded current event IDs.
        """
        session = self.session
        settings = get_settings()
        artifact = Path(receipt["artifact_path"])
        with listening_write(session):
            snapshot = change_progress(session, snapshot, now_us=utc_us(), phase="storing")
        work_ids, counts = set(), {}
        try:
            with stage("validate_archive", detail=True):
                if file_sha256(artifact) != receipt["file_sha256"]:
                    raise ValueError("Uploaded archive has changed.")
                entries = spotify_history_entries_from_zip(
                    artifact, max_entries=settings.spotify_import_max_zip_entries,
                    max_uncompressed_bytes=settings.spotify_import_max_uncompressed_bytes,
                )
                member_count = spotify_zip_member_count(artifact)
            resume_after = ArchivePosition.from_checkpoint(snapshot.checkpoint)
            with closing(self.reader(artifact, entries)) as rows:
                remaining = (entry for entry in rows if entry[0] > resume_after.coordinates)
                while True:
                    with stage("read_archive"):
                        items = list(islice(remaining, ZIP_BATCH_ROWS))
                    if not items:
                        break
                    count("source_rows_seen", len(items))
                    staged = self._store_batch(snapshot, items, member_count)
                    snapshot, counts = staged.snapshot, staged.counts
                    work_ids.update(staged.current_event_ids)
                    work_ids = set(sorted(work_ids)[-DUE_BATCH_SIZE:])
        except SpotifyCatalogUnavailable:
            # Keep the artifact and last committed position for startup recovery.
            # Store only an application-controlled diagnostic code.
            with listening_write(session):
                change_progress(session, snapshot, now_us=utc_us(), phase="awaiting_spotify_catalog")
            raise
        except (ValueError, OSError) as exc:
            now_us = utc_us()
            with listening_write(session):
                change_progress(session, snapshot, now_us=now_us, phase="failed",
                                status="failed", error_type=type(exc).__name__)
                IngestionSourceRepository(session).log_import(
                    snapshot.source_id, timestamp=iso_time(now_us), level="error", phase="failed",
                    message="Could not read the uploaded Spotify archive.",
                    metadata={"error_type": type(exc).__name__},
                )
            with stage("release_artifact"):
                self.release_artifact(receipt)
            raise

        with listening_write(session):
            snapshot = change_progress(session, snapshot, now_us=utc_us(), phase="acquired", zip_member_count=member_count)
        return StagedAcquisition(snapshot, frozenset(work_ids), counts)

    def _store_batch(self, snapshot, items, member_count):
        """Commit one bounded batch, re-preparing if a replay vanished off-lock.

        Args:
            snapshot: Source identity and checkpoint before this batch.
            items: Streamed source rows with their archive positions.
            member_count: Number of members in the validated archive.

        Returns:
            Current event IDs and source snapshot carrying the committed archive position.

        Raises:
            ReplayRecheckRequired: Replay evidence also disappeared on retry.
        """
        now_us = utc_us()
        for attempt in range(2):
            prepared = self.preparer.prepare(snapshot, items, now_us)
            try:
                with stage("persist_acquisition"):
                    with listening_write(self.session):
                        staged = self.writer(
                            self.session, snapshot, prepared, now_us=now_us,
                            checkpoint=ArchivePosition(items[-1][0]).checkpoint(),
                            progress={"phase": "storing", "zip_member_count": member_count},
                        )
                        return staged
            except ReplayRecheckRequired:
                if attempt:
                    raise

    def release_artifact(self, receipt):
        """Remove the upload idempotently after acquisition or terminal failure.

        Args:
            receipt: Private archive receipt carrying the artifact path.
        """
        Path(receipt["artifact_path"]).unlink(missing_ok=True)


def spotify_zip_import(session):
    """Build one Spotify ZIP workflow and one fresh hydration cache.

    Args:
        session: Worker session for the receipt's read and write units.

    Returns:
        Fresh archive workflow with its reader, run-local preparer and shared writer.
    """
    def probe_replays(snapshot, originals):
        """Read replay hints in an owned short transaction before provider calls.

        Args:
            snapshot: Source owner and identifier.
            originals: Parsed originals requiring catalog hydration.

        Returns:
            Item keys that matched or conflicted; the writer rechecks each hint.

        Raises:
            RuntimeError: The worker session already owns a transaction or pending work.
        """
        if session.in_transaction() or session.new or session.dirty or session.deleted:
            raise RuntimeError("Replay probe requires an idle worker session")
        hints = set()
        try:
            events = SongEventRepository(session)
            for original in originals:
                try:
                    replay = events.replayed(snapshot.user_id, snapshot.source_id, original.item_key,
                                             original.replay_key, original.listened_at_us, original.payload,
                                             native_replay_ignored_fields=original.native_replay_ignored_fields)
                except SourceConflict:
                    hints.add(original.item_key)
                else:
                    if replay is not None:
                        hints.add(original.item_key)
            return hints
        finally:
            session.rollback()

    preparer = ZipBatchPreparer(probe_replays, resolve_tracks_by_uri)
    return SpotifyZipImport(session, _stream_rows, preparer, stage_acquisition)
