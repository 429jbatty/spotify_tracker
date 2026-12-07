"""Project and persist contributor facts from the current catalog."""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.credit_projection import AlbumCreditSource, ProjectedCreditFact, project_credit_facts
from backend.app.database.models import AlbumCreditFact
from backend.app.database.models.listening import ListeningAlbum

from .album_records import display_tracks


@dataclass(frozen=True)
class RebuildResult:
    album_ids: list[int]
    deleted_count: int
    inserted_count: int
    skipped_parse_error_count: int = 0


class CreditRepository:
    def __init__(self, session: Session):
        self.session = session

    def stage_changed_album_credits(self, album_ids: list[int]) -> None:
        """Flush pending album changes and their projected facts in the caller's transaction."""
        album_ids = list(dict.fromkeys(album_ids))
        if not album_ids:
            return

        try:
            # The source query must see pending metadata with autoflush disabled.
            self.session.flush()
            sources = self.album_credit_sources(album_ids=album_ids)
            if sources:
                _, facts = self.clear_and_project_facts(sources)
                self.stage_facts(facts)
                self.session.flush()
        except Exception as exc:
            # Keep the existing logger name for projection failures during album writes.
            logging.getLogger("backend.app.repositories.sqlite_state_repository").error(
                "Credit fact rebuild failed for %d albums (%s)",
                len(album_ids), type(exc).__name__,
            )
            raise

    def clear_and_project_facts(
        self, sources: list[AlbumCreditSource],
    ) -> tuple[RebuildResult, list[ProjectedCreditFact]]:
        """Delete existing facts in the current transaction and calculate replacements."""
        album_ids = [source.album_id for source in sources]
        if not album_ids:
            return RebuildResult(album_ids=[], deleted_count=0, inserted_count=0), []

        deleted_count = self.session.execute(
            delete(AlbumCreditFact).where(AlbumCreditFact.album_id.in_(album_ids))
        ).rowcount or 0
        now = datetime.now(timezone.utc).isoformat()
        facts = project_credit_facts(sources, now=now)
        result = RebuildResult(
            album_ids=album_ids,
            deleted_count=deleted_count,
            inserted_count=len(facts),
            skipped_parse_error_count=sum(source.metadata_parse_error for source in sources),
        )
        return result, facts

    def stage_facts(self, facts: list[ProjectedCreditFact]) -> None:
        """Add calculated facts for the caller to flush or commit."""
        self.session.add_all(AlbumCreditFact(**vars(fact)) for fact in facts)

    def album_credit_sources(self, *, album_ids: Iterable[int] | None = None) -> list[AlbumCreditSource]:
        stmt = select(ListeningAlbum).order_by(ListeningAlbum.id)
        if album_ids is not None:
            requested_ids = list(dict.fromkeys(album_ids))
            if not requested_ids:
                return []
            stmt = stmt.where(ListeningAlbum.id.in_(requested_ids))
        return [
            AlbumCreditSource(
                album_id=album.id, artist=album.artist, artist_mbid=album.artist_mbid,
                metadata_json={**album.metadata_json,
                               "tracklist": display_tracks(album.metadata_json, album.tracklist_json)},
            )
            for album in self.session.scalars(stmt)
        ]
