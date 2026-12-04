"""Frozen listening windows, position evidence and library history."""

import sqlalchemy as sa

from .common import check, fk, integer, integer_checks, json_column, json_object, text, typed_int, uuid_check


def define(metadata):
    attempts = sa.Table("album_attempts", metadata,
        integer("id", primary_key=True), integer("user_id"), integer("album_id"), text("release_mbid"),
        json_column("tracklist_json"), text("rule_version"), integer("window_start_us"), integer("window_end_us"),
        integer("created_at_us"), integer("published_at_us", nullable=True), integer("removed_at_us", nullable=True),
        fk(["user_id"], ["users.id"]), fk(["album_id"], ["albums.id"]),
        sa.UniqueConstraint("id", "user_id"), sa.UniqueConstraint("id", "user_id", "album_id"),
        check(uuid_check("release_mbid"), "ck_attempt_release"),
        check(json_object("tracklist_json"), "ck_attempt_list"),
        check("json_type(tracklist_json,'$.media') IS NOT NULL AND json_type(tracklist_json,'$.media')='array' AND json_array_length(tracklist_json,'$.media')>0", "ck_attempt_media"),
        check("length(trim(rule_version))>0", "ck_attempt_rule"),
        *integer_checks("window_start_us", "window_end_us", "created_at_us"),
        check(typed_int("published_at_us", nullable=True), "ck_attempt_published"),
        check(typed_int("removed_at_us", nullable=True), "ck_attempt_removed"),
        check("window_end_us=window_start_us+172800000000", "ck_attempt_window"),
        check("removed_at_us IS NULL OR (published_at_us IS NOT NULL AND removed_at_us>=published_at_us)", "ck_attempt_removal"))
    sa.Index("ix_attempts_owner_album_window", attempts.c.user_id, attempts.c.album_id, attempts.c.window_start_us)
    links = sa.Table("attempt_events", metadata,
        sa.Column("attempt_id", sa.Integer, primary_key=True), integer("user_id"),
        sa.Column("event_id", sa.Integer, primary_key=True), integer("disc_position"), integer("track_position"), text("match_method"),
        fk(["attempt_id", "user_id"], ["album_attempts.id", "album_attempts.user_id"]),
        fk(["event_id", "user_id"], ["song_events.id", "song_events.user_id"]),
        sa.UniqueConstraint("user_id", "event_id"), sa.UniqueConstraint("attempt_id", "disc_position", "track_position"),
        *integer_checks("disc_position", "track_position"),
        check("disc_position>0 AND track_position>0", "ck_match_positions"),
        check("match_method IN ('position','recording','title')", "ck_match_method"))
    sa.Index("ix_attempt_events_event", links.c.event_id)
    sa.Table("user_albums", metadata,
        integer("id", primary_key=True), integer("user_id"), integer("album_id"), json_column("your_tags"),
        integer("rating", nullable=True), text("notes", nullable=True), integer("added_at_us", nullable=True),
        json_column("initial_origin_json"), fk(["user_id"], ["users.id"]), fk(["album_id"], ["albums.id"]),
        sa.UniqueConstraint("user_id", "album_id"), check(json_object("your_tags", kind="array"), "ck_library_tags"),
        check(json_object("initial_origin_json"), "ck_library_origin"),
        check("json_extract(initial_origin_json,'$.kind') IN ('manual','ingestion','legacy') "
              "AND json_type(initial_origin_json,'$.kind') IS NOT NULL "
              "AND json_type(initial_origin_json,'$.kind')='text'", "ck_library_origin_kind"),
        check("added_at_us IS NOT NULL OR json_extract(initial_origin_json,'$.kind')='legacy'", "ck_library_added"),
        check(typed_int("rating", nullable=True), "ck_library_rating"),
        check(typed_int("added_at_us", nullable=True), "ck_library_added_type"))
    listens = sa.Table("album_listens", metadata,
        integer("id", primary_key=True), integer("user_id"), integer("album_id"), integer("listened_at_us"),
        text("source"), integer("attempt_id", nullable=True), json_column("legacy_context_json", nullable=True),
        fk(["user_id", "album_id"], ["user_albums.user_id", "user_albums.album_id"]),
        fk(["attempt_id", "user_id", "album_id"], ["album_attempts.id", "album_attempts.user_id", "album_attempts.album_id"]),
        *integer_checks("listened_at_us"),
        check("(source='automatic' AND attempt_id IS NOT NULL AND legacy_context_json IS NULL) OR "
              "(source='manual' AND attempt_id IS NULL AND legacy_context_json IS NULL) OR "
              "(source='legacy' AND attempt_id IS NULL AND legacy_context_json IS NOT NULL)", "ck_listen_source"),
        check(json_object("legacy_context_json", nullable=True), "ck_listen_legacy_context"))
    sa.Index("uq_listen_attempt", listens.c.attempt_id, unique=True, sqlite_where=listens.c.attempt_id.is_not(None))
    sa.Index("ix_listens_owner_time", listens.c.user_id, listens.c.listened_at_us)
