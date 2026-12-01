"""An isolated app plus a separately tracked, overridden factory for request boundaries."""

from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.database.engine import get_engine, session_factory_for
from backend.app.database.models import User
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.schema import initialize_database
from backend.app.dependencies import get_session_factory
from backend.app.main import create_app
from backend.app.services.auth import entrypoints as auth
from tests.google_account_fixture import create_google_account, stage_google_session


class AuthorizationFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        application_db = f"sqlite:///{self.directory / 'application.sqlite'}"
        environment = patch.dict("os.environ", {
            "DATABASE_URL": application_db,
            "API_PREFIX": "/api",
            "DATA_DIR": str(self.directory / "data"),
            "MEDIA_DIR": str(self.directory / "media"),
            "LASTFM_API_KEY": "fixture-key",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.app = create_app()
        self.addCleanup(self.app.state.session_factory.kw["bind"].dispose)
        self.app.dependency_overrides[get_session_factory] = lambda: self.tracked_session
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

        engine = get_engine(f"sqlite:///{self.directory / 'request.sqlite'}")
        self.addCleanup(engine.dispose)
        initialize_database(engine)
        self.sessions = session_factory_for(engine)
        self.open_request_sessions = 0
        self.opened_sessions = 0
        with self.sessions() as session:
            users = UserRepository(session)
            self.sample_id = users.stage_user(slug="sample-profile", display_name="Sample Profile").id
            self.listener_id = users.stage_user(slug="listener", display_name="Listener").id
            self.outside_id = users.stage_user(slug="outside", display_name="Outside").id
            self.sample_headers = self.assign_account(session, profile_id=self.sample_id, name="sample")
            self.listener_headers = self.assign_account(session, profile_id=self.listener_id, name="listener")
            self.outside_headers = self.assign_account(session, profile_id=self.outside_id, name="outside")
            self.account_headers = self.assign_account(session, name="unowned")

    def assign_account(self, session, *, name, profile_id=None):
        account = create_google_account(session, email=f"{name}@fixture.test")
        if profile_id is not None:
            session.get(User, profile_id).owner_account_id = account.id
        token = stage_google_session(session, account=account)
        session.commit()
        return {"Authorization": f"Bearer {token}"}

    @contextmanager
    def tracked_session(self):
        with self.sessions() as session:
            self.open_request_sessions += 1
            self.opened_sessions += 1
            try:
                yield session
            finally:
                self.open_request_sessions -= 1

    def unbind_listener(self):
        with self.sessions() as session:
            auth.unbind_profile_owner(session, user_slug="listener")

    def replace_listener(self):
        with self.sessions() as session:
            user = session.get(User, self.listener_id)
            profile_id, slug, account_id, original_uuid = user.id, user.slug, user.owner_account_id, user.profile_uuid
            session.delete(user)
            session.flush()
            replacement = User(id=profile_id, slug=slug, display_name="Replacement", owner_account_id=account_id)
            session.add(replacement)
            session.commit()
            self.assertNotEqual(replacement.profile_uuid, original_uuid)
