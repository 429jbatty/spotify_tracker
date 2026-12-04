"""Frozen 0005 invariants. Authorized profile erasure deletes children explicitly."""


def _guard(connection, name, table, event, condition, message):
    connection.exec_driver_sql(
        f"CREATE TRIGGER {name} BEFORE {event} ON {table} WHEN {condition} "
        f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
    )


def _changed(*names):
    return " OR ".join(f"NEW.{name} IS NOT OLD.{name}" for name in names)


def install(connection):
    _guard(connection, "listening_submission_immutable", "submitted_metadata", "UPDATE", "1",
           "submitted identity is immutable")
    _guard(connection, "listening_source_identity", "ingestion_sources", "UPDATE",
           _changed("id", "user_id", "provider", "kind", "transport", "account_key", "incarnation", "created_at_us"),
           "source identity is immutable")
    _guard(connection, "listening_source_generation", "ingestion_sources", "UPDATE",
           "NEW.generation < OLD.generation OR ((NEW.checkpoint_json IS NOT OLD.checkpoint_json "
           "OR NEW.connection_state IS NOT OLD.connection_state) AND NEW.generation!=OLD.generation+1)",
           "source checkpoint requires a new generation")
    _guard(connection, "listening_legacy_receipt", "ingestion_sources", "UPDATE",
           "OLD.provider='albumary_legacy' AND NEW.receipt_json IS NOT OLD.receipt_json",
           "migration evidence is immutable")
    _guard(connection, "listening_event_original", "song_events", "UPDATE",
           _changed("id", "user_id", "listened_at_us", "submitted_id", "received_at_us", "ingestion_source_id",
                    "item_key", "replay_key", "source_time", "time_semantics", "precision", "original_report_json"),
           "original playback report is immutable")
    _guard(connection, "listening_event_exclusion", "song_events", "UPDATE",
           "OLD.excluded_from_completion=1 AND NEW.excluded_from_completion!=1",
           "excluded play cannot be restored by replay")
    _guard(connection, "listening_shared_identity", "albums", "UPDATE",
           "OLD.release_group_mbid IS NOT NULL AND (NEW.release_group_mbid IS NOT OLD.release_group_mbid "
           "OR NEW.owner_user_id IS NOT OLD.owner_user_id)", "shared album cannot be reassigned")
    _guard(connection, "listening_private_owner", "albums", "UPDATE",
           "OLD.owner_user_id IS NOT NULL AND NEW.owner_user_id IS NOT NULL "
           "AND NEW.owner_user_id IS NOT OLD.owner_user_id", "private album cannot change profile")
    for table in ("song_events", "user_albums"):
        for operation in ("INSERT", "UPDATE"):
            _guard(connection, f"listening_{table}_{operation.lower()}_owner", table, operation,
                   "NEW.album_id IS NOT NULL AND EXISTS (SELECT 1 FROM albums a WHERE a.id=NEW.album_id "
                   "AND a.owner_user_id IS NOT NULL AND a.owner_user_id!=NEW.user_id)",
                   "private album belongs to another profile")
    for operation in ("INSERT", "UPDATE"):
        _guard(connection, "listening_cache_" + operation.lower(), "album_lookup_cache", operation,
               "NEW.status='verified' AND EXISTS (SELECT 1 FROM albums WHERE id=NEW.album_id AND owner_user_id IS NOT NULL)",
               "private associations cannot enter shared cache")
        _guard(connection, "listening_attempt_album_" + operation.lower(), "album_attempts", operation,
               ("" if operation == "INSERT" else "OLD.published_at_us IS NULL AND ") +
               "EXISTS (SELECT 1 FROM albums WHERE id=NEW.album_id AND "
               "(release_group_mbid IS NULL OR coalesce(lower(json_extract(metadata_json,'$.primary_type')),'')!='album'))",
               "automatic attempts require a verified Album group")
    _guard(connection, "listening_membership_origin", "user_albums", "UPDATE",
           _changed("id", "user_id", "album_id", "added_at_us", "initial_origin_json"),
           "initial library origin is immutable")
    _guard(connection, "listening_attempt_reference", "album_attempts", "UPDATE",
           _changed("id", "user_id", "album_id", "release_mbid", "tracklist_json", "rule_version", "created_at_us"),
           "attempt reference is immutable")
    _guard(connection, "listening_attempt_initial_state", "album_attempts", "INSERT",
           "NEW.published_at_us IS NOT NULL", "create an unpublished attempt before publication")
    _guard(connection, "listening_attempt_sealed", "album_attempts", "UPDATE",
           "OLD.published_at_us IS NOT NULL AND (" + _changed("window_start_us", "window_end_us", "published_at_us") + ")",
           "published attempt is immutable")
    _guard(connection, "listening_attempt_removal_final", "album_attempts", "UPDATE",
           "OLD.removed_at_us IS NOT NULL AND NEW.removed_at_us IS NOT OLD.removed_at_us",
           "attempt removal is final")
    for operation in ("INSERT", "UPDATE"):
        _guard(connection, "listening_match_" + operation.lower(), "attempt_events", operation,
               "NOT EXISTS (SELECT 1 FROM album_attempts a JOIN song_events e "
               "ON e.id=NEW.event_id AND e.user_id=NEW.user_id "
               "WHERE a.id=NEW.attempt_id AND a.user_id=NEW.user_id AND a.published_at_us IS NULL "
               "AND e.excluded_from_completion=0 AND e.resolution_status='resolved' AND e.album_id=a.album_id "
               "AND e.listened_at_us BETWEEN a.window_start_us AND a.window_end_us "
               "AND NOT EXISTS (SELECT 1 FROM album_attempts p WHERE p.user_id=a.user_id AND p.album_id=a.album_id "
               "AND p.published_at_us IS NOT NULL AND p.window_start_us>a.window_start_us "
               "AND e.listened_at_us>=p.window_start_us) "
               "AND EXISTS (SELECT 1 FROM json_each(a.tracklist_json,'$.media') m, json_each(m.value,'$.tracks') t "
               "WHERE json_extract(m.value,'$.position')=NEW.disc_position "
               "AND json_extract(t.value,'$.position')=NEW.track_position "
               "AND coalesce(json_extract(t.value,'$.eligible'),1)!=0))",
               "match must credit an eligible position in its working window")
    _guard(connection, "listening_match_move_sealed", "attempt_events", "UPDATE",
           "EXISTS (SELECT 1 FROM album_attempts WHERE id=OLD.attempt_id AND published_at_us IS NOT NULL)",
           "published matches are immutable")
    _guard(connection, "listening_bounds_links", "album_attempts", "UPDATE",
           "EXISTS (SELECT 1 FROM attempt_events l JOIN song_events e ON e.id=l.event_id "
           "WHERE l.attempt_id=OLD.id AND (e.listened_at_us<NEW.window_start_us OR e.listened_at_us>NEW.window_end_us))",
           "remove working links before reanchoring")
    _guard(connection, "listening_publish_qualifies", "album_attempts", "UPDATE",
           "OLD.published_at_us IS NULL AND NEW.published_at_us IS NOT NULL AND "
           "((SELECT count(*) FROM json_each(NEW.tracklist_json,'$.media') m, json_each(m.value,'$.tracks') t "
           "WHERE coalesce(json_extract(t.value,'$.eligible'),1)!=0)=0 OR "
           "(SELECT count(*)*10 FROM attempt_events l JOIN song_events e ON e.id=l.event_id "
           "WHERE l.attempt_id=OLD.id AND e.excluded_from_completion=0 AND e.resolution_status='resolved' "
           "AND e.album_id=OLD.album_id)<(SELECT count(*)*9 FROM json_each(NEW.tracklist_json,'$.media') m, "
           "json_each(m.value,'$.tracks') t WHERE coalesce(json_extract(t.value,'$.eligible'),1)!=0) OR "
           "EXISTS (SELECT 1 FROM attempt_events l JOIN song_events e ON e.id=l.event_id "
           "JOIN album_attempts p ON p.user_id=OLD.user_id AND p.album_id=OLD.album_id "
           "WHERE l.attempt_id=OLD.id AND p.published_at_us IS NOT NULL AND p.window_start_us>NEW.window_start_us "
           "AND e.listened_at_us>=p.window_start_us))",
           "attempt is not qualified")
    _guard(connection, "listening_automatic_insert", "album_listens", "INSERT",
           "NEW.source='automatic' AND NOT EXISTS (SELECT 1 FROM album_attempts a WHERE a.id=NEW.attempt_id "
           "AND a.user_id=NEW.user_id AND a.album_id=NEW.album_id AND a.published_at_us IS NOT NULL "
           "AND a.removed_at_us IS NULL AND NEW.listened_at_us=(SELECT max(e.listened_at_us) "
           "FROM attempt_events l JOIN song_events e ON e.id=l.event_id WHERE l.attempt_id=a.id))",
           "automatic listen must reference its published crossing")
    _guard(connection, "listening_automatic_immutable", "album_listens", "UPDATE",
           "OLD.source='automatic'", "automatic listen is immutable")
    _guard(connection, "listening_listen_identity", "album_listens", "UPDATE",
           _changed("id", "user_id", "album_id", "source", "attempt_id"), "listen identity is immutable")
    _guard(connection, "listening_automatic_remove", "album_listens", "DELETE",
           "OLD.source='automatic' AND EXISTS (SELECT 1 FROM album_attempts WHERE id=OLD.attempt_id AND removed_at_us IS NULL)",
           "mark attempt removed before deleting listen")
