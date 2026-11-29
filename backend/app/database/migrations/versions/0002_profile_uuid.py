"""Add a permanent identity to each listening profile."""

from uuid import uuid4

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.add_column("users", sa.Column("profile_uuid", sa.String(36), nullable=True))
    users = sa.table("users", sa.column("id", sa.Integer), sa.column("profile_uuid", sa.String(36)))
    connection = op.get_bind()
    ids = connection.scalars(sa.select(users.c.id)).all()
    if ids:
        connection.execute(
            users.update().where(users.c.id == sa.bindparam("profile_id")),
            [{"profile_id": profile_id, "profile_uuid": str(uuid4())} for profile_id in ids],
        )
    with op.batch_alter_table("users", recreate="always") as batch:
        batch.alter_column("profile_uuid", nullable=False)
        batch.create_unique_constraint("uq_users_profile_uuid", ["profile_uuid"])
    op.execute("""
        CREATE TRIGGER users_profile_uuid_immutable
        BEFORE UPDATE OF profile_uuid ON users
        WHEN NEW.profile_uuid IS NOT OLD.profile_uuid
        BEGIN
            SELECT RAISE(ABORT, 'profile UUID is immutable');
        END
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER users_profile_uuid_immutable")
    with op.batch_alter_table("users", recreate="always") as batch:
        batch.drop_constraint("uq_users_profile_uuid", type_="unique")
        batch.drop_column("profile_uuid")
