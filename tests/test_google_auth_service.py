import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.app.clients import google_auth
from backend.app.config import Settings
from tests.database_helpers import create_schema
from tests.google_account_fixture import create_google_account
from backend.app.database.models import Account, ProfileOwnershipAssignment, User
from backend.app.services.auth import entrypoints as auth, profiles


class GoogleAuthServiceTests(unittest.TestCase):
    def setUp(self):
        self.session_factory = sessionmaker(bind=create_schema("sqlite:///:memory:"))
        self.settings = Settings(google_client_id="client-id", google_client_secret="secret", google_redirect_uri="http://localhost/api/auth/google/callback")

    def test_operator_can_bind_only_google_authenticated_account(self):
        with self.session_factory() as session:
            account = create_google_account(session, email="person@example.com", google_subject="google-subject", created_at="2026-01-01T00:00:00+00:00")
            user = User(slug="existing-listener", display_name="Existing Listener", is_active=True)
            session.add(user)
            session.commit()
            bound = auth.bind_profile_owner(session, user_slug="existing-listener", account_email="person@example.com")
            self.assertEqual(bound.owner_account_id, account.id)

    def test_operator_cannot_bind_an_account_without_google_identity(self):
        with self.session_factory() as session:
            session.add_all((Account(email="person@example.com", created_at="2026-01-01T00:00:00+00:00"), User(slug="existing-listener", display_name="Existing Listener", is_active=True)))
            session.commit()
            with self.assertRaisesRegex(ValueError, "has not signed in with Google"):
                auth.bind_profile_owner(session, user_slug="existing-listener", account_email="person@example.com")

    def test_operator_can_prebind_a_profile_before_first_google_sign_in(self):
        with self.session_factory() as session:
            user = User(slug="existing-listener", display_name="Existing Listener", is_active=True)
            session.add(user)
            session.commit()

            prebound = auth.prebind_profile_owner(
                session,
                user_slug="existing-listener",
                account_email="person@example.com",
            )

            account = session.get(Account, prebound.owner_account_id)
            self.assertEqual(account.email, "person@example.com")
            self.assertIsNone(account.google_subject)

    def test_google_callback_claims_prebound_profile_by_normalized_email(self):
        with self.session_factory() as session:
            session.add(User(slug="existing-listener", display_name="Existing Listener", is_active=True))
            session.commit()
            owner_id = auth.prebind_profile_owner(
                session, user_slug="existing-listener", account_email=" PERSON@example.com ",
            ).owner_account_id
        with self.session_factory() as session:
            url = auth.begin_google_sign_in(session, settings=self.settings)
        state = parse_qs(urlsplit(url).query)["state"][0]

        claims = {"sub": "google-subject", "email": "Person@EXAMPLE.com", "email_verified": True}
        with (
            patch.object(google_auth.httpx, "post", return_value=httpx.Response(200, json={"id_token": "token"})),
            patch.object(google_auth.id_token, "verify_oauth2_token", return_value=claims),
        ):
            account_id, token = auth.complete_google_sign_in(
                self.session_factory, code="code", state=state, settings=self.settings,
            )

        self.assertEqual(account_id, owner_id)
        with self.session_factory() as session:
            self.assertEqual(session.get(Account, account_id).google_subject, "google-subject")
            self.assertEqual(session.query(Account).count(), 1)
            account = auth.require_account(session, authorization=f"Bearer {token}")
            self.assertEqual(auth.account_payload(session, account), {
                "email": "person@example.com",
                "profiles": [{"slug": "existing-listener", "display_name": "Existing Listener"}],
            })

    def test_prebinding_is_idempotent_for_the_same_profile_and_email(self):
        with self.session_factory() as session:
            user = User(slug="existing-listener", display_name="Existing Listener", is_active=True)
            session.add(user)
            session.commit()

            auth.prebind_profile_owner(session, user_slug="existing-listener", account_email="person@example.com")
            auth.prebind_profile_owner(session, user_slug="existing-listener", account_email="person@example.com")

            self.assertEqual(session.query(Account).count(), 1)

    def test_prebinding_an_owned_profile_does_not_create_an_unused_account(self):
        with self.session_factory() as session:
            owner = create_google_account(session, email="owner@example.com", google_subject="owner-subject", created_at="2026-01-01T00:00:00+00:00")
            user = User(slug="existing-listener", display_name="Existing Listener", is_active=True, owner_account=owner)
            session.add(user)
            session.commit()

            with self.assertRaisesRegex(ValueError, "already assigned"):
                auth.prebind_profile_owner(
                    session,
                    user_slug="existing-listener",
                    account_email="other@example.com",
                )

            self.assertEqual(session.query(Account).count(), 1)

    def test_operator_cannot_bind_an_account_to_a_second_profile(self):
        with self.session_factory() as session:
            account = create_google_account(session, email="person@example.com", google_subject="google-subject", created_at="2026-01-01T00:00:00+00:00")
            first_user = User(slug="first-profile", display_name="First", is_active=True)
            second_user = User(slug="second-profile", display_name="Second", is_active=True)
            session.add_all((first_user, second_user))
            session.commit()
            auth.bind_profile_owner(session, user_slug="first-profile", account_email="person@example.com")

            with self.assertRaisesRegex(ValueError, "already owns profile first-profile"):
                auth.bind_profile_owner(session, user_slug="second-profile", account_email="person@example.com")

    def test_database_rejects_second_profile_for_the_same_account(self):
        with self.session_factory() as session:
            account = create_google_account(session, email="person@example.com", google_subject="google-subject", created_at="2026-01-01T00:00:00+00:00")
            session.add(User(slug="first-profile", display_name="First", is_active=True, owner_account=account))
            session.commit()
            session.add(User(slug="second-profile", display_name="Second", is_active=True, owner_account=account))

            with self.assertRaises(IntegrityError):
                session.commit()

    def test_repeating_an_owner_binding_does_not_create_another_audit_entry(self):
        with self.session_factory() as session:
            account = create_google_account(session, email="person@example.com", google_subject="google-subject", created_at="2026-01-01T00:00:00+00:00")
            user = User(slug="existing-listener", display_name="Existing Listener", is_active=True)
            session.add(user)
            session.commit()
            auth.bind_profile_owner(session, user_slug="existing-listener", account_email="person@example.com")
            auth.bind_profile_owner(session, user_slug="existing-listener", account_email="person@example.com")
            self.assertEqual(session.query(ProfileOwnershipAssignment).count(), 1)

    def test_competing_bindings_preserve_the_first_owner_and_one_audit_record(self):
        with TemporaryDirectory() as directory:
            engine = create_schema(f"sqlite:///{Path(directory) / 'owners.sqlite'}")
            self.addCleanup(engine.dispose)
            sessions = sessionmaker(bind=engine)
            emails = ("first@example.com", "second@example.com")
            with sessions.begin() as session:
                for email in emails:
                    create_google_account(session, email=email)
                session.add(User(slug="listener", display_name="Listener"))

            ready = Barrier(2, timeout=5)
            begin_write = profiles.begin_write

            def start_write(session):
                ready.wait()
                begin_write(session)

            def bind(email):
                with sessions() as session:
                    try:
                        auth.bind_profile_owner(session, user_slug="listener", account_email=email)
                    except ValueError as exc:
                        return str(exc)
                    return email

            with patch.object(profiles, "begin_write", side_effect=start_write), ThreadPoolExecutor(2) as pool:
                results = list(pool.map(bind, emails))

            self.assertIn("Profile listener is already assigned to another account.", results)
            with sessions() as session:
                owner = session.query(User).one().owner_account
                audit = session.query(ProfileOwnershipAssignment).one()
                self.assertIn(owner.email, results)
                self.assertEqual(audit.account_id, owner.id)

    def test_operator_can_unbind_a_profile_without_deleting_its_account(self):
        with self.session_factory() as session:
            account = create_google_account(session, email="person@example.com", google_subject="google-subject", created_at="2026-01-01T00:00:00+00:00")
            user = User(slug="existing-listener", display_name="Existing Listener", is_active=True, owner_account=account)
            session.add(user)
            session.commit()

            unbound = auth.unbind_profile_owner(session, user_slug="existing-listener")

            self.assertIsNone(unbound.owner_account_id)
            self.assertEqual(session.get(Account, account.id).email, "person@example.com")

    def test_repeating_an_owner_unbinding_is_safe(self):
        with self.session_factory() as session:
            user = User(slug="existing-listener", display_name="Existing Listener", is_active=True)
            session.add(user)
            session.commit()

            unbound = auth.unbind_profile_owner(session, user_slug="existing-listener")

            self.assertIsNone(unbound.owner_account_id)
