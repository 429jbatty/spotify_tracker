"""Frozen same-owner acquisition origins and immutable playback reports."""

import sqlalchemy as sa

from .common import check, fk, integer, integer_checks, json_column, json_object, nonblank, text, typed_int, uuid_check


def define(metadata):
    sources = sa.Table("ingestion_sources", metadata,
        integer("id", primary_key=True), integer("user_id"), text("provider"), text("kind"), text("transport"),
        text("account_key", nullable=True), text("incarnation"), integer("generation", default="0"),
        integer("created_at_us"), integer("updated_at_us"), text("import_status", nullable=True),
        integer("finished_at_us", nullable=True), json_column("receipt_json", nullable=True),
        json_column("progress_json", nullable=True), text("connection_state", nullable=True),
        json_column("checkpoint_json", nullable=True),
        fk(["user_id"], ["users.id"]), sa.UniqueConstraint("id", "user_id"), sa.UniqueConstraint("incarnation"),
        check(uuid_check("incarnation"), "ck_source_incarnation"), check(nonblank("provider"), "ck_source_provider"),
        *integer_checks("generation", "created_at_us", "updated_at_us"),
        check("generation>=0 AND updated_at_us>=created_at_us", "ck_source_generation"),
        check(typed_int("finished_at_us", nullable=True), "ck_source_finished"),
        check(json_object("receipt_json", nullable=True), "ck_source_receipt_json"),
        check(json_object("progress_json", nullable=True), "ck_source_progress_json"),
        check(json_object("checkpoint_json", nullable=True), "ck_source_checkpoint_json"),
        check("(kind='import' AND transport IN ('upload','poll') AND import_status IS NOT NULL "
              "AND import_status IN ('queued','running','completed','failed') AND receipt_json IS NOT NULL "
              "AND progress_json IS NOT NULL AND connection_state IS NULL "
              "AND ((import_status IN ('completed','failed') AND finished_at_us IS NOT NULL AND finished_at_us>=created_at_us) "
              "OR (import_status IN ('queued','running') AND finished_at_us IS NULL))) OR "
              "(kind='connection' AND transport IN ('poll','push') AND import_status IS NULL "
              "AND finished_at_us IS NULL AND receipt_json IS NULL AND progress_json IS NULL "
              "AND connection_state IS NOT NULL AND connection_state IN ('connected','disconnected') "
              "AND (transport!='push' OR checkpoint_json IS NULL))", "ck_source_branch"),
        check("transport='upload' OR (account_key IS NOT NULL AND " + nonblank("account_key") + ")", "ck_source_account"))
    sa.Index("uq_source_account", sources.c.user_id, sources.c.provider, sources.c.transport,
             sources.c.account_key, unique=True, sqlite_where=sources.c.kind == "connection")
    sa.Index("uq_active_spotify_poll", sources.c.user_id, sources.c.provider, sources.c.transport,
             unique=True, sqlite_where=sa.and_(sources.c.kind == "connection", sources.c.provider == "spotify",
                                              sources.c.transport == "poll", sources.c.connection_state == "connected"))
    sa.Index("ix_sources_owner_provider", sources.c.user_id, sources.c.provider)
    events = sa.Table("song_events", metadata,
        integer("id", primary_key=True), integer("user_id"), integer("listened_at_us"), text("submitted_id"),
        integer("received_at_us"), integer("excluded_from_completion", default="0"), integer("ingestion_source_id"),
        text("item_key"), sa.Column("replay_key", sa.LargeBinary, nullable=False), text("source_time"),
        text("time_semantics"), text("precision"), json_column("original_report_json"),
        integer("album_id", nullable=True), sa.Column("resolution_status", sa.Text, nullable=False, server_default="pending"),
        json_column("resolution_json", nullable=True), integer("next_check_us", nullable=True),
        fk(["user_id"], ["users.id"]), fk(["submitted_id"], ["submitted_metadata.id"]),
        fk(["ingestion_source_id", "user_id"], ["ingestion_sources.id", "ingestion_sources.user_id"]),
        fk(["album_id"], ["albums.id"]), sa.UniqueConstraint("id", "user_id"),
        sa.UniqueConstraint("user_id", "listened_at_us", "submitted_id"),
        sa.UniqueConstraint("ingestion_source_id", "item_key"), sa.UniqueConstraint("user_id", "replay_key"),
        *integer_checks("listened_at_us", "received_at_us", "excluded_from_completion"),
        check("excluded_from_completion IN (0,1)", "ck_event_exclusion"),
        check("time_semantics IN ('start','end','unspecified')", "ck_event_semantics"),
        check(nonblank("item_key") + " AND " + nonblank("source_time") + " AND " + nonblank("precision"), "ck_event_source_fields"),
        check("typeof(replay_key)='blob' AND length(replay_key)=32", "ck_event_replay"),
        check("resolution_status IN ('pending','resolved','conflict','no_match')", "ck_event_resolution"),
        check("resolution_status!='resolved' OR album_id IS NOT NULL", "ck_resolved_album"),
        check(json_object("original_report_json"), "ck_event_report"),
        check("json_type(original_report_json,'$.source_payload')='object' AND "
              "json_type(original_report_json,'$.source_payload') IS NOT NULL", "ck_event_native_payload"),
        check(json_object("resolution_json", nullable=True), "ck_event_resolution_json"),
        check(typed_int("next_check_us", nullable=True), "ck_event_next_check"))
    sa.Index("ix_events_owner_time", events.c.user_id, events.c.listened_at_us)
    sa.Index("ix_events_due", events.c.user_id, events.c.resolution_status, events.c.next_check_us)
    sa.Index("ix_events_source", events.c.ingestion_source_id)
    # Existing log infrastructure survives receipt consolidation, with the same IDs.
    logs = sa.Table("import_session_logs", metadata,
        integer("id", primary_key=True), integer("import_session_id"), text("created_at"), text("level"),
        text("stage", nullable=True), text("message"), text("artist", nullable=True), text("album", nullable=True),
        integer("current", nullable=True), integer("total", nullable=True),
        sa.Column("elapsed_seconds", sa.Float, nullable=True), json_column("metadata_json"),
        fk(["import_session_id"], ["ingestion_sources.id"]))
    for field in ("import_session_id", "created_at", "level", "stage"):
        sa.Index("ix_import_session_logs_" + field, logs.c[field])
