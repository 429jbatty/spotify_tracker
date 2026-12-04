"""Immutable 0005 table definitions; runtime models take a separate metadata copy."""

import sqlalchemy as sa

from . import acquisition, attempts, shared

CORE_TABLES = (
    "submitted_metadata", "recording_auto_mapping", "recording_manual_mapping", "albums",
    "album_lookup_cache", "ingestion_sources", "song_events", "album_attempts", "attempt_events",
    "user_albums", "album_listens",
)
PRESERVED_TABLES = (
    "accounts", "account_sessions", "google_oauth_states", "profile_ownership_assignments",
    "spotify_oauth_states", "users", "user_app_state", "user_spotify_credentials", "album_credit_facts",
)


def metadata():
    result = sa.MetaData()
    # Reference only: 0001–0004 own this table; never CREATE this stub in migrations.
    sa.Table("users", result, sa.Column("id", sa.Integer, primary_key=True))
    shared.define(result)
    acquisition.define(result)
    attempts.define(result)
    return result


def create_tables(connection):
    schema = metadata()
    for table in schema.sorted_tables:
        if table.name != "users":
            table.create(connection)
