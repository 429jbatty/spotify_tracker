"""First-party product events and anonymous attribution across OAuth."""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.add_column("google_oauth_states", sa.Column("visitor_id", sa.String()))
    op.create_table(
        "product_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_name", sa.String(), nullable=False),
        sa.Column("occurred_at_us", sa.Integer(), nullable=False),
        sa.Column("visitor_id", sa.String()),
        sa.Column("account_id", sa.Integer()),
        sa.Column("user_id", sa.Integer()),
        sa.Column("properties_json", sa.JSON(), nullable=False),
        sa.Column("deduplication_key", sa.String(), unique=True),
    )
    op.create_index("ix_product_time", "product_events", ["event_name", "occurred_at_us"])


def downgrade():
    op.drop_table("product_events")
    op.drop_column("google_oauth_states", "visitor_id")
