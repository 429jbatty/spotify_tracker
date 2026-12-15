import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.app.database.repositories.product_events import record

from backend.app.database.models import product_events
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceSnapshot
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from scripts.product.export import export
from tests.authorization_fixture import AuthorizationFixture
from tests.database_helpers import stage_shared_album


class ProductEventsTests(AuthorizationFixture):
    def test_optional_event_failure_must_not_mask_transaction_rollback(self):
        for action in ("ABORT", "ROLLBACK"):
            with self.subTest(action=action), self.sessions() as session:
                connection = session.connection()
                connection.exec_driver_sql("DROP TRIGGER IF EXISTS reject_product")
                connection.exec_driver_sql(f"""
                    CREATE TRIGGER reject_product BEFORE INSERT ON product_events
                    BEGIN SELECT RAISE({action}, 'analytics unavailable'); END
                """)
                connection.exec_driver_sql("UPDATE users SET display_name='Updated' WHERE slug='listener'")
                if action == "ROLLBACK":
                    with self.assertRaises(IntegrityError):
                        record(session, "profile_created", account_id=1)
                else:
                    record(session, "profile_created", account_id=1)
                    session.commit()
                    self.assertEqual(session.connection().exec_driver_sql(
                        "SELECT display_name FROM users WHERE slug='listener'").scalar(), "Updated")

    def test_views_are_bounded_and_actor_is_server_derived(self):
        visitor = str(uuid4())
        post = self.client.post
        landing = "/api/product/landing"
        for extra in ({"account_id": 1}, {"utm_source": "x" * 65}, {"referrer_domain": "example.org/?token=x"}):
            self.assertEqual(post(landing, json={"visitor_id": visitor, **extra}).status_code, 422)
        self.assertEqual(post(landing, json={"visitor_id": visitor, "utm_source": "blog"}).status_code, 204)
        path = "/api/users/listener/product/view"
        for section, status in [("admin", 422), ("discovery", 204)]:
            self.assertEqual(post(path, json={"section": section}, headers=self.listener_headers).status_code, status)
        with self.sessions() as session:
            landing, page = session.execute(select(product_events).order_by(product_events.c.id))
            self.assertEqual((landing.visitor_id, landing.account_id), (visitor, None))
            self.assertEqual((page.user_id, page.properties_json), (self.listener_id, {"section": "discovery"}))
            self.assertIsNotNone(page.account_id)

    def test_import_and_backdated_manual_listen_use_transaction_time(self):
        with self.sessions() as session, listening_write(session):
            sources = IngestionSourceRepository(session)
            source = sources.create(self.listener_id, provider="spotify", kind="import", transport="upload", now_us=1)
            sources.checkpoint_snapshot(SourceSnapshot.capture(source), checkpoint=None, now_us=30,
                                        import_status="completed", progress={"counts": {"accepted": 12}})
            album = stage_shared_album(session, artist="A", name="B")
            session.flush()
            album_id = album.id
            ListeningLibraryRepository(session, self.listener_id).manual_listen(album_id, listened_at_us=2, now_us=80)
        with self.assertRaisesRegex(RuntimeError, "abort"), self.sessions() as session, listening_write(session):
            ListeningLibraryRepository(session, self.listener_id).manual_listen(album_id, listened_at_us=4, now_us=90)
            raise RuntimeError("abort")
        with self.sessions() as session:
            rows = session.execute(select(product_events).order_by(product_events.c.id)).all()
            self.assertEqual([(r.event_name, r.occurred_at_us) for r in rows],
                             [("import_started", 1), ("import_completed", 30), ("album_logged", 80)])
            self.assertEqual(rows[1].properties_json["accepted"], 12)
            self.assertTrue(rows[1].properties_json["success"])
            self.assertEqual(rows[2].properties_json["method"], "manual")


class ProductReportTests(unittest.TestCase):
    def test_cohort_boundaries_exclusions_and_dashboard_queries(self):
        with tempfile.TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ("source", "target"))
            day = 86400
            now = 100 * day
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE product_events(event_name, occurred_at_us, visitor_id, account_id, properties_json)")

                def event(name, at, actor=None, visitor=None, **props):
                    db.execute("INSERT INTO product_events VALUES(?,?,?,?,?)",
                               (name, at * 1000000, visitor, actor, json.dumps(props)))

                for actor in [1, 2, 3]:
                    event("landing_page_viewed", day, visitor=str(actor), utm_source="blog")
                    event("landing_page_viewed", day + 10, visitor=str(actor), utm_source="late")
                    event("account_created", day * (8 if actor == 2 else 2), actor, str(actor))
                event("album_logged", 2 * day + 1, 1, source_ids=[42])
                event("import_completed", 2 * day, 1, source_id=42, source="spotify", accepted=4, success=True)
                event("album_logged", 9 * day, 2)  # Exactly 24 hours is outside the window.
                event("page_viewed", 8 * day + 1, 1, section="library")
                event("page_viewed", 8 * day + 2, 1, section="library")
                event("tracking_working", 32 * day, 1)
                event("page_viewed", 35 * day + 1, 1, section="discovery")
                event("account_created", now - 10, 4, "3")  # Shares the excluded operator browser.
            db.close()
            export(source, target, exclude=3, now=now)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            with sqlite3.connect(target) as report:
                self.assertEqual(report.execute("SELECT channel,sum(converted),count(*) FROM acquisition").fetchone(),
                                 ("blog", 1, 2))
                self.assertEqual(report.execute("SELECT d7,d30 FROM cohorts WHERE activated IS NOT NULL").fetchall(),
                                 [(1, 0)])
                self.assertEqual(report.execute("SELECT views FROM sections WHERE section='library'").fetchone(), (2,))
                self.assertEqual(report.execute("SELECT albums FROM imports").fetchone(), (1,))
                dashboard = Path("deploy/observability/grafana/dashboards/albumary-product.json")
                values = {}
                for panel in json.loads(dashboard.read_text())["panels"]:
                    sql = panel["targets"][0]["rawQueryText"]
                    values[panel["title"]] = report.execute(sql, {"__from": 0, "__to": now * 1000}).fetchall()
                self.assertEqual(values["Acquisition"], [(2, 3)])
                self.assertEqual(values["Onboarding"], [(50.0, 50.0)])
                self.assertEqual(values["Retention"], [(100.0, 0.0)])
                self.assertEqual(values["Automatic tracking"], [(0.0, 0.0)])
                self.assertEqual(values["First touch  /  acquisition and retention"],
                                 [("blog", 2, 1, 50.0, 100.0, 0.0)])
            report.close()

    def test_source_rates_follow_separate_maturity_windows(self):
        day = 86400
        with tempfile.TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ("source", "target"))
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE product_events(event_name, occurred_at_us, visitor_id, account_id, properties_json)")
                for actor, start in [(1, 1), (2, 28), (3, 34)]:
                    for name, offset in [("landing_page_viewed", 0), ("account_created", 1),
                                         ("album_logged", 2), ("page_viewed", 30 * day)]:
                        if actor != 1 and offset > 1:
                            continue
                        db.execute("INSERT INTO product_events VALUES(?,?,?,?,?)",
                                   (name, (start * day + offset) * 1000000, str(actor),
                                    None if offset == 0 else actor, "{}"))
            db.close()
            export(source, target, now=35 * day)
            panels = json.loads(Path("deploy/observability/grafana/dashboards/albumary-product.json").read_text())["panels"]
            query = next(p["targets"][0]["rawQueryText"] for p in panels if p["title"].startswith("First touch"))
            with sqlite3.connect(target) as report:
                def results(start, end):
                    return report.execute(query, {"__from": start * day * 1000, "__to": end * day * 1000}).fetchall()

                self.assertEqual(results(0, 40), [("Direct / Unknown", 1, 1, 100.0, 50.0, 100.0)])
                self.assertEqual(results(33, 35), [("Direct / Unknown", 0, 0, None, None, 100.0)])
                self.assertEqual(results(0, 10), [("Direct / Unknown", 1, 1, 100.0, 100.0, None)])
            report.close()
