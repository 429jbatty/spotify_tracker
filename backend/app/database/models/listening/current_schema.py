"""Current catalog and membership definitions, independent of frozen 0005 tables."""

import sqlalchemy as sa

from backend.app.database.migrations.listening_v1.schema import metadata as baseline_metadata
from backend.app.database.migrations.listening_v1.schema.common import (
    check, fk, integer, json_column, json_object, nonblank, text, typed_int, uuid_check,
)


def metadata():
    """Retain unchanged baseline tables and replace the two evolved runtime tables."""
    schema = baseline_metadata()
    schema.remove(schema.tables["albums"])
    schema.remove(schema.tables["user_albums"])
    _define(schema)
    return schema


def _define(metadata):
    albums = sa.Table("albums", metadata,
             integer("id", primary_key=True), integer("owner_user_id", nullable=True), text("album_key"),
             text("artist"), text("name"), text("normalized_identity", nullable=True),
             text("artist_mbid", nullable=True), text("release_group_mbid", nullable=True), text("release_mbid", nullable=True),
             text("label", nullable=True), integer("release_year", nullable=True), integer("release_month", nullable=True),
             integer("release_day", nullable=True), text("image_url", nullable=True), text("remote_image_url", nullable=True),
             text("local_image_path", nullable=True), json_column("metadata_json"),
             json_column("tracklist_json", nullable=True), integer("metadata_updated_at_us", nullable=True),
             fk(["owner_user_id"], ["users.id"]),
             check("(owner_user_id IS NULL AND release_group_mbid IS NOT NULL) OR "
                   "(owner_user_id IS NOT NULL AND release_group_mbid IS NULL)", "ck_album_identity"),
             check(uuid_check("release_group_mbid", nullable=True), "ck_group_uuid"),
             check(uuid_check("release_mbid", nullable=True), "ck_release_uuid"),
             check(nonblank("artist") + " AND " + nonblank("name"), "ck_album_names"),
             check(json_object("metadata_json"), "ck_album_metadata"),
             check(json_object("tracklist_json", nullable=True), "ck_album_tracklist"),
             check("tracklist_json IS NULL OR release_mbid IS NOT NULL", "ck_tracklist_release"),
             check(typed_int("metadata_updated_at_us", nullable=True), "ck_metadata_time"))
    sa.Index("uq_albums_release_group_mbid", albums.c.release_group_mbid, unique=True,
             sqlite_where=albums.c.release_group_mbid.is_not(None))
    sa.Index("ix_albums_album_key", albums.c.album_key)
    sa.Index("ix_albums_normalized_identity", albums.c.normalized_identity)
    sa.Table("user_albums", metadata,
        integer("id", primary_key=True), integer("user_id"), integer("album_id"), json_column("your_tags"),
        integer("rating", nullable=True), text("notes", nullable=True), integer("added_at_us", nullable=True),
        fk(["user_id"], ["users.id"]), fk(["album_id"], ["albums.id"]),
        sa.UniqueConstraint("user_id", "album_id"), check(json_object("your_tags", kind="array"), "ck_library_tags"),
        check(typed_int("rating", nullable=True), "ck_library_rating"),
        check(typed_int("added_at_us", nullable=True), "ck_library_added_type"))
