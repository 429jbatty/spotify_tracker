"""Frozen shared identities and catalog definitions."""

import sqlalchemy as sa

from .common import check, fk, integer, integer_checks, json_column, json_object, nonblank, text, typed_int, uuid_check


def define(metadata):
    sa.Table("submitted_metadata", metadata,
             sa.Column("id", sa.Text, primary_key=True), text("title"), text("artist"),
             text("release_name", nullable=True), text("track_number", nullable=True),
             integer("duration_ms", nullable=True), sa.Column("identity_key", sa.LargeBinary, nullable=False, unique=True),
             integer("created_at_us"), check(uuid_check("id"), "ck_submission_uuid"),
             check(nonblank("title"), "ck_submission_title"), check(nonblank("artist"), "ck_submission_artist"),
             check("typeof(identity_key)='blob' AND length(identity_key)=32", "ck_submission_key"),
             check("duration_ms IS NULL OR (typeof(duration_ms)='integer' AND duration_ms>=0)", "ck_catalog_duration"),
             *integer_checks("created_at_us"))
    sa.Table("recording_auto_mapping", metadata,
             sa.Column("submitted_id", sa.Text, primary_key=True), text("recording_mbid", nullable=True),
             text("match_type"), integer("updated_at_us"), integer("next_check_us", nullable=True),
             integer("miss_count", default="0"), fk(["submitted_id"], ["submitted_metadata.id"]),
             check(uuid_check("recording_mbid", nullable=True), "ck_auto_recording_uuid"),
             check("match_type IN ('no_match','low_quality','med_quality','high_quality','exact_match')", "ck_match_type"),
             check("(match_type='no_match' AND recording_mbid IS NULL AND miss_count>0) OR "
                   "(match_type!='no_match' AND recording_mbid IS NOT NULL AND miss_count=0)", "ck_match_result"),
             *integer_checks("updated_at_us", "miss_count"),
             check(typed_int("next_check_us", nullable=True), "ck_auto_next_check"))
    sa.Table("recording_manual_mapping", metadata,
             sa.Column("user_id", sa.Integer, primary_key=True), sa.Column("submitted_id", sa.Text, primary_key=True),
             text("recording_mbid"), integer("updated_at_us"), fk(["user_id"], ["users.id"]),
             fk(["submitted_id"], ["submitted_metadata.id"]),
             check(uuid_check("recording_mbid"), "ck_manual_recording_uuid"), *integer_checks("updated_at_us"))
    albums = sa.Table("albums", metadata,
             integer("id", primary_key=True), integer("owner_user_id", nullable=True), text("album_key"),
             text("artist"), text("name"), text("normalized_identity", nullable=True),
             text("artist_mbid", nullable=True), text("release_group_mbid", nullable=True), text("release_mbid", nullable=True),
             text("label", nullable=True), integer("release_year", nullable=True), integer("release_month", nullable=True),
             integer("release_day", nullable=True), text("image_url", nullable=True), text("remote_image_url", nullable=True),
             text("local_image_path", nullable=True), text("source"), text("entry_source"), json_column("metadata_json"),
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
    cache = sa.Table("album_lookup_cache", metadata,
             sa.Column("kind", sa.Text, primary_key=True), sa.Column("query_key", sa.LargeBinary, primary_key=True),
             text("status"), integer("album_id", nullable=True), text("release_mbid", nullable=True),
             json_column("result_json"), integer("updated_at_us"), integer("next_check_us", nullable=True),
             fk(["album_id"], ["albums.id"]),
             check("kind IN ('provider_album','text_search')", "ck_cache_kind"),
             check("typeof(query_key)='blob' AND length(query_key)>0", "ck_cache_key"),
             check("(status='verified' AND kind='provider_album' AND album_id IS NOT NULL) OR "
                   "(status='candidates' AND kind='text_search' AND album_id IS NULL) OR "
                   "(status='no_match' AND album_id IS NULL AND release_mbid IS NULL)", "ck_cache_result"),
             check(json_object("result_json"), "ck_cache_json"),
             check(uuid_check("release_mbid", nullable=True), "ck_cache_release"),
             *integer_checks("updated_at_us"), check(typed_int("next_check_us", nullable=True), "ck_cache_next"))
    sa.Index("ix_recording_auto_mapping_next_check", metadata.tables["recording_auto_mapping"].c.next_check_us)
