"""Discard completed tracking partials and retire their marker."""

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.execute("DELETE FROM albums_in_progress WHERE completion_logged = 1")
    with op.batch_alter_table("albums_in_progress") as batch:
        batch.drop_column("completion_logged")


def downgrade() -> None:
    # The schema is reversible, but discarded completed partials cannot be recovered.
    op.add_column("albums_in_progress", sa.Column("completion_logged", sa.Boolean(), nullable=True))
