"""Record bounded facts in the transaction that owns each business change."""
from time import time_ns

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from backend.app.database.models import User, product_events


def record(session, name, *, user_id=None, account_id=None, visitor_id=None,
           now_us=None, key=None, **properties):
    # Use Core so a failed analytics statement does not poison an ORM flush.
    connection = session.connection()
    try:
        if account_id is None and user_id is not None:
            account_id = connection.scalar(select(User.owner_account_id).where(User.id == user_id))
            if account_id is None:
                return
        connection.execute(insert(product_events).values(
            event_name=name, occurred_at_us=time_ns() // 1000 if now_us is None else now_us,
            account_id=account_id, user_id=user_id, visitor_id=visitor_id,
            deduplication_key=key, properties_json=properties,
        ).on_conflict_do_nothing(index_elements=["deduplication_key"]))
    except SQLAlchemyError:
        # Only statement-local failures are optional. SQLite may have rolled
        # back the entire transaction (for example, if the disk filled).
        if connection.invalidated or not connection.connection.driver_connection.in_transaction:
            raise


def record_import(session, row, *, finished=False):
    details = {}
    if finished:
        counts = row.progress_json.get("counts", {})
        details = dict(success=row.import_status == "completed", accepted=counts.get("accepted", 0),
                       duplicates=counts.get("duplicate", 0), duration_us=row.finished_at_us - row.created_at_us)
    name = "import_completed" if finished else "import_started"
    record(session, name, user_id=row.user_id, source=row.provider, source_id=row.id,
           now_us=row.finished_at_us if finished else row.created_at_us,
           key=f"{name}:{row.incarnation}:{row.generation}", **details)
