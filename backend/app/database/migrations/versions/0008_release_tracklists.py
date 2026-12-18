"""Add a reusable cache of public MusicBrainz release tracklists."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.create_table(
        "release_tracklists",
        sa.Column("release_mbid", sa.Text(), primary_key=True),
        sa.Column("group_mbid", sa.Text(), nullable=False),
        sa.Column("tracklist_json", sa.JSON(none_as_null=True), nullable=False),
        sa.Column("fetched_at_us", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "CASE WHEN json_valid(tracklist_json) THEN json_type(tracklist_json) = 'object' ELSE 0 END",
            name="ck_release_tracklists_json",
        ),
        sa.CheckConstraint(
            "typeof(fetched_at_us) = 'integer' AND fetched_at_us >= 0",
            name="ck_release_tracklists_fetched_at",
        ),
    )
    op.create_index("ix_release_tracklists_fetched_at", "release_tracklists", ["fetched_at_us"])


def downgrade():
    op.drop_table("release_tracklists")
