"""Exercise explicit transactions against separate connections to WAL SQLite."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from backend.app.database.engine import session_factory_for
from backend.app.database.models import User
from backend.app.database.transactions import begin_read, begin_write
from tests.database_helpers import create_schema


class DatabaseTransactionTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.database = Path(temp_dir.name) / "transactions.sqlite"
        self.engine = create_schema(f"sqlite:///{self.database}")
        self.addCleanup(self.engine.dispose)
        self.sessions = session_factory_for(self.engine)
        with self.sessions() as session:
            session.add(User(slug="listener", display_name="Original"))
            session.commit()

    def test_repeated_read_preserves_snapshot_across_concurrent_commit(self):
        name = select(User.display_name).where(User.slug == "listener")
        with self.sessions() as reader, self.sessions() as writer:
            # A query without an explicit BEGIN gives sqlite3 no read snapshot.
            self.assertEqual(reader.scalar(name), "Original")
            begin_read(reader)
            self.assertEqual(reader.scalar(name), "Original")
            begin_write(writer)
            writer.execute(update(User).where(User.slug == "listener").values(display_name="Changed"))
            writer.commit()

            begin_read(reader)
            self.assertEqual(reader.scalar(name), "Original")
            with self.assertRaisesRegex(OperationalError, "database is locked"):
                begin_write(reader)
            self.assertEqual(reader.scalar(name), "Original")
            reader.rollback()

            begin_read(reader)
            self.assertEqual(reader.scalar(name), "Changed")

    def test_repeated_write_and_promotion_take_lock_after_commit_and_rollback(self):
        with self.sessions() as session, closing(sqlite3.connect(self.database, timeout=0)) as competitor:
            begin_write(session)
            begin_write(session)
            begin_read(session)
            self.assert_write_locked(competitor)
            session.commit()

            for end_transaction in (session.rollback, session.commit):
                with self.subTest(end=end_transaction.__name__):
                    begin_read(session)
                    session.scalar(select(User.id).where(User.slug == "listener"))
                    begin_write(session)
                    begin_write(session)
                    self.assert_write_locked(competitor)
                    end_transaction()

            competitor.execute("UPDATE users SET display_name = 'Unlocked' WHERE slug = 'listener'")
            competitor.commit()

    def test_write_begin_preserves_already_staged_or_flushed_work(self):
        for flush in (False, True):
            with self.subTest(flush=flush), self.sessions() as session:
                first = User(slug=f"first-{flush}", display_name="First")
                second = User(slug=f"second-{flush}", display_name="Second")
                session.add(first)
                if flush:
                    session.flush()
                session.add(second)

                begin_write(session)
                self.assertIn(second, session.new)
                if flush:
                    self.assertEqual(session.get(User, first.id), first)
                else:
                    self.assertIn(first, session.new)
                with self.sessions() as observer:
                    self.assertEqual(observer.scalars(
                        select(User.slug).where(User.slug.in_((first.slug, second.slug)))
                    ).all(), [])
                session.commit()

                with self.sessions() as observer:
                    self.assertCountEqual(observer.scalars(
                        select(User.slug).where(User.slug.in_((first.slug, second.slug)))
                    ), [first.slug, second.slug])

    def assert_write_locked(self, competitor):
        with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
            competitor.execute("UPDATE users SET display_name = 'Bypassed lock' WHERE slug = 'listener'")
        competitor.rollback()
