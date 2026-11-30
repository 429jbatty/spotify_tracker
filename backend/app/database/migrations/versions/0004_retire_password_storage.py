"""Retire unused password storage and the redundant profile owner index."""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    with op.batch_alter_table("accounts") as batch:
        batch.drop_column("password_hash")
    op.execute("DROP INDEX IF EXISTS ix_users_owner_account_id")


def downgrade() -> None:
    # Restore the old schema with a placeholder for deliberately discarded hashes.
    op.add_column("accounts", sa.Column("password_hash", sa.String(), nullable=True))
    op.execute("UPDATE accounts SET password_hash = 'retired'")
    with op.batch_alter_table("accounts") as batch:
        batch.alter_column("password_hash", existing_type=sa.String(), nullable=False)
    op.create_index("ix_users_owner_account_id", "users", ["owner_account_id"], unique=True)
