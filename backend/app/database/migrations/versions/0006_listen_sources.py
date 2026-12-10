"""Remove album and library-membership source attribution."""

from alembic import op
from alembic.util import CommandError

revision = "0006"
down_revision = "0005"


def upgrade():
    connection = op.get_bind()
    # Batch replacement drops attached triggers. Preserve the unaffected guards;
    # external guards continue to refer to the final table names.
    triggers = connection.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
        "AND tbl_name IN ('albums','user_albums')"
    ).all()
    connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
    try:
        with op.batch_alter_table("albums", recreate="always") as batch:
            batch.drop_column("source")
            batch.drop_column("entry_source")
        with op.batch_alter_table("user_albums", recreate="always") as batch:
            for name in ("ck_library_origin", "ck_library_origin_kind", "ck_library_added"):
                batch.drop_constraint(name, type_="check")
            batch.drop_column("initial_origin_json")
        for name, sql in triggers:
            if name != "listening_membership_origin":
                connection.exec_driver_sql(sql)
        connection.exec_driver_sql(
            "CREATE TRIGGER listening_membership_identity BEFORE UPDATE ON user_albums "
            "WHEN NEW.id IS NOT OLD.id OR NEW.user_id IS NOT OLD.user_id "
            "OR NEW.album_id IS NOT OLD.album_id OR NEW.added_at_us IS NOT OLD.added_at_us "
            "BEGIN SELECT RAISE(ABORT, 'library identity and addition time are immutable'); END"
        )
        connection.exec_driver_sql(
            "CREATE TRIGGER listening_membership_added BEFORE INSERT ON user_albums "
            "WHEN NEW.added_at_us IS NULL "
            "BEGIN SELECT RAISE(ABORT, 'new library membership requires an addition time'); END"
        )
    finally:
        connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")


def downgrade():
    raise CommandError("0006 removes album attribution that cannot be reconstructed. Restore the matching database and code backup.")
