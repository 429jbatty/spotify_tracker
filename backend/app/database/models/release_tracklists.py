"""Shared cache of verified public MusicBrainz release tracklists."""

from sqlalchemy import JSON, CheckConstraint, Column, Index, Integer, Table, Text

from .base import Base

release_tracklists = Table(
    "release_tracklists",
    Base.metadata,
    Column("release_mbid", Text, primary_key=True),
    Column("group_mbid", Text, nullable=False),
    Column("tracklist_json", JSON(none_as_null=True), nullable=False),
    Column("fetched_at_us", Integer, nullable=False),
    CheckConstraint(
        "CASE WHEN json_valid(tracklist_json) THEN json_type(tracklist_json) = 'object' ELSE 0 END",
        name="ck_release_tracklists_json",
    ),
    CheckConstraint(
        "typeof(fetched_at_us) = 'integer' AND fetched_at_us >= 0",
        name="ck_release_tracklists_fetched_at",
    ),
    Index("ix_release_tracklists_fetched_at", "fetched_at_us"),
)
