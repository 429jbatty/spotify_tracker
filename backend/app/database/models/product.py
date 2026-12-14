"""Historical actor IDs are snapshots, independent of current profile ownership."""
from sqlalchemy import JSON, Column, Index, Integer, String, Table

from .base import Base

product_events = Table(
    "product_events", Base.metadata,
    Column("id", Integer, primary_key=True),
    Column("event_name", String, nullable=False),
    Column("occurred_at_us", Integer, nullable=False),
    Column("visitor_id", String),
    Column("account_id", Integer),
    Column("user_id", Integer),
    Column("properties_json", JSON, nullable=False),
    Column("deduplication_key", String, unique=True),
    Index("ix_product_time", "event_name", "occurred_at_us"),
)
