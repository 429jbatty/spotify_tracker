import os
from uuid import uuid4
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from google.auth.exceptions import TransportError
from sqlalchemy import select

from backend.app.clients import google_auth
from backend.app.database.models import Account, AccountSession, GoogleOAuthState, product_events
from backend.app.main import create_app
from backend.app.services.auth import google_sign_in
from tests.google_account_fixture import create_google_account, stage_google_session


class GoogleAuthCallbackApiTests(unittest.TestCase):
    def _client(self, temp_dir):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        patcher = patch.dict(
            os.environ,
            {
                "DATABASE_URL": database_url,
                "DATA_DIR": temp_dir,
                "MEDIA_DIR": temp_dir,
                "FRONTEND_ORIGIN": "http://frontend.test",
                "GOOGLE_CLIENT_ID": "client-id",
                "GOOGLE_CLIENT_SECRET": "secret",
                "GOOGLE_REDIRECT_URI": "http://backend.test/api/auth/google/callback",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        app = create_app()
        client = TestClient(app)
        self.addCleanup(client.close)
        self.addCleanup(app.state.session_factory.kw["bind"].dispose)
        return client, app.state.session_factory

    def _start_sign_in(self, client):
        response = client.get("/api/auth/google/start")
        self.assertEqual(response.status_code, 200)
        return parse_qs(urlsplit(response.json()["authorize_url"]).query)["state"][0]

    @contextmanager
    def _google_identity(self):
        claims = {"sub": "google-subject", "email": "person@example.com", "email_verified": True}
        token_response = httpx.Response(200, json={"id_token": "token"})
        with patch.object(google_auth.httpx, "post", return_value=token_response), patch.object(
            google_auth.id_token, "verify_oauth2_token", return_value=claims,
        ):
            yield

    def test_oauth_preserves_visitor_only_on_initial_signup(self):
        visitor = str(uuid4())
        with tempfile.TemporaryDirectory() as temp_dir, self._google_identity():
            client, sessions = self._client(temp_dir)
            for browser in (visitor, str(uuid4())):
                response = client.get("/api/auth/google/start", headers={"X-Visitor-Id": browser})
                state = parse_qs(urlsplit(response.json()["authorize_url"]).query)["state"][0]
                result = client.get("/api/auth/google/callback", params={"code": "code", "state": state},
                                    follow_redirects=False)
                self.assertIn("session_token", result.headers["location"])
            with sessions() as session:
                signup = session.execute(select(product_events)).one()
                self.assertEqual((signup.event_name, signup.visitor_id), ("account_created", visitor))
                self.assertEqual(signup.account_id, session.scalar(select(Account.id)))

    def test_cancelled_google_sign_in_returns_to_the_app_and_consumes_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)
            response = client.get(
                "/api/auth/google/callback", params={"error": "access_denied", "state": state},
                follow_redirects=False,
            )
            with sessions() as session:
                self.assertIsNone(session.scalar(select(GoogleOAuthState)))

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "http://frontend.test/auth/callback?auth_error=cancelled")

    def test_invalid_callback_returns_a_recoverable_app_error_without_consuming_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)
            response = client.get("/api/auth/google/callback", params={"state": state}, follow_redirects=False)
            with sessions() as session:
                self.assertIsNotNone(session.scalar(select(GoogleOAuthState)))

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "http://frontend.test/auth/callback?auth_error=invalid_request")

    def test_google_service_failure_consumes_state_and_returns_a_recoverable_app_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)
            with patch.object(google_auth.httpx, "post", side_effect=httpx.ConnectError("offline")):
                response = client.get(
                    "/api/auth/google/callback", params={"code": "code", "state": state}, follow_redirects=False,
                )
            with sessions() as session:
                self.assertIsNone(session.scalar(select(GoogleOAuthState)))
                self.assertIsNone(session.scalar(select(Account)))
                self.assertIsNone(session.scalar(select(AccountSession)))

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "http://frontend.test/auth/callback?auth_error=unavailable")

    def test_google_identity_conflict_consumes_state_and_returns_an_operator_help_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)
            with sessions() as session:
                create_google_account(session, email="person@example.com", google_subject="existing-subject")
                session.commit()
            with self._google_identity():
                response = client.get(
                    "/api/auth/google/callback", params={"code": "code", "state": state}, follow_redirects=False,
                )
            with sessions() as session:
                self.assertIsNone(session.scalar(select(GoogleOAuthState)))
                self.assertEqual(session.scalars(select(Account.google_subject)).one(), "existing-subject")
                self.assertIsNone(session.scalar(select(AccountSession)))

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "http://frontend.test/auth/callback?auth_error=identity_conflict")

    def test_invalid_or_expired_state_returns_a_recoverable_app_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _ = self._client(temp_dir)
            response = client.get(
                "/api/auth/google/callback?code=code&state=unknown", follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "http://frontend.test/auth/callback?auth_error=invalid_or_expired")

    def test_successful_callback_session_can_create_a_profile_and_log_out(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)
            with self._google_identity():
                response = client.get(
                    "/api/auth/google/callback", params={"code": "code", "state": state}, follow_redirects=False,
                )
            self.assertEqual(response.status_code, 303)
            redirect = urlsplit(response.headers["location"])
            self.assertEqual((redirect.netloc, redirect.path), ("frontend.test", "/auth/callback"))
            fragment = parse_qs(redirect.fragment)
            self.assertEqual(set(fragment), {"session_token"})
            token = fragment["session_token"][0]
            headers = {"Authorization": f"Bearer {token}"}
            account_response = client.get("/api/auth/me", headers=headers)
            self.assertEqual(account_response.json(), {"email": "person@example.com", "profiles": []})
            with sessions() as session:
                self.assertEqual(session.scalar(select(Account.google_subject)), "google-subject")
                self.assertIsNone(session.scalar(select(GoogleOAuthState)))

            profile = client.post(
                "/api/users", headers=headers, json={"slug": "listener", "display_name": "Listener"},
            )
            self.assertEqual(profile.status_code, 201)
            self.assertEqual(client.get("/api/auth/me", headers=headers).json(), {
                "email": "person@example.com",
                "profiles": [{"slug": "listener", "display_name": "Listener"}],
            })
            self.assertEqual(client.post("/api/auth/logout", headers=headers).status_code, 204)
            self.assertEqual(client.get("/api/auth/me", headers=headers).status_code, 401)

    def test_unexpected_issuance_error_rolls_back_account_and_session_but_not_claim(self):
        stage_session = google_sign_in.stage_session

        def fail_after_session_flush(repository, *, account_id):
            stage_session(repository, account_id=account_id)
            raise RuntimeError("injected sign-in failure")

        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)
            params = {"code": "code", "state": state}
            with self._google_identity(), patch.object(google_sign_in, "stage_session", fail_after_session_flush):
                with self.assertRaisesRegex(RuntimeError, "injected sign-in failure"):
                    client.get("/api/auth/google/callback", params=params)
            with sessions() as session:
                self.assertIsNone(session.scalar(select(GoogleOAuthState)))
                self.assertIsNone(session.scalar(select(Account)))
                self.assertIsNone(session.scalar(select(AccountSession)))

            with patch.object(google_auth.httpx, "post") as exchange:
                replay = client.get("/api/auth/google/callback", params=params, follow_redirects=False)
            self.assertTrue(replay.headers["location"].endswith("?auth_error=invalid_or_expired"))
            exchange.assert_not_called()

            with self._google_identity():
                new_state = self._start_sign_in(client)
                fresh = client.get(
                    "/api/auth/google/callback", params={"code": "new-code", "state": new_state},
                    follow_redirects=False,
                )
            self.assertIn("#session_token=", fresh.headers["location"])

    def test_expired_state_is_consumed_without_provider_work(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)
            with sessions() as session:
                session.scalar(select(GoogleOAuthState)).created_at = (
                    datetime.now(timezone.utc) - timedelta(minutes=11)
                ).isoformat()
                session.commit()
            with patch.object(google_auth.httpx, "post") as exchange:
                response = client.get(
                    "/api/auth/google/callback", params={"code": "code", "state": state},
                    follow_redirects=False,
                )
            with sessions() as session:
                self.assertIsNone(session.scalar(select(GoogleOAuthState)))
        exchange.assert_not_called()
        self.assertTrue(response.headers["location"].endswith("?auth_error=invalid_or_expired"))

    def test_concurrent_google_callbacks_claim_state_before_provider_work(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            engine = sessions.kw["bind"]
            state = self._start_sign_in(client)
            fetching = Event()
            release = Event()

            def exchange(*args, **kwargs):
                fetching.set()
                if not release.wait(10):
                    raise RuntimeError("test did not release the provider call")
                return httpx.Response(200, json={"id_token": "token"})

            def callback():
                return client.get(
                    "/api/auth/google/callback", params={"code": "code", "state": state},
                    follow_redirects=False,
                )

            claims = {"sub": "google-subject", "email": "person@example.com", "email_verified": True}
            with (
                patch.object(google_auth.httpx, "post", side_effect=exchange) as post,
                patch.object(google_auth.id_token, "verify_oauth2_token", return_value=claims),
                ThreadPoolExecutor(1) as executor,
            ):
                first = executor.submit(callback)
                try:
                    self.assertTrue(fetching.wait(5))
                    self.assertEqual(engine.pool.checkedout(), 0)
                    with sessions.begin() as session:
                        self.assertIsNone(session.scalar(select(GoogleOAuthState)))
                        create_google_account(session, email="other@example.com")
                    replay = callback()
                    self.assertTrue(replay.headers["location"].endswith("?auth_error=invalid_or_expired"))
                finally:
                    release.set()
                self.assertIn("#session_token=", first.result(timeout=5).headers["location"])
                post.assert_called_once()
            with sessions() as session:
                self.assertEqual(len(session.scalars(select(AccountSession.id)).all()), 1)

    def test_certificate_fetch_has_its_own_timeout_and_preserves_error_mapping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            state = self._start_sign_in(client)

            def verify(_token, request, _audience):
                request("https://certs.example.test", method="GET")

            with (
                patch.object(google_auth.httpx, "post", return_value=httpx.Response(200, json={"id_token": "token"})),
                patch.object(google_auth.id_token, "verify_oauth2_token", side_effect=verify),
                patch.object(google_auth, "GoogleRequest") as request,
            ):
                request.return_value.side_effect = TransportError("offline")
                response = client.get(
                    "/api/auth/google/callback", params={"code": "code", "state": state},
                    follow_redirects=False,
                )
            request.return_value.assert_called_once_with(
                "https://certs.example.test", method="GET", timeout=10,
            )
            self.assertTrue(response.headers["location"].endswith("?auth_error=invalid_or_expired"))
            with sessions() as session:
                self.assertIsNone(session.scalar(select(AccountSession)))

    def test_malformed_or_unverified_provider_identity_does_not_create_an_account(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            for claims in (
                {"sub": 123, "email": "person@example.com", "email_verified": True},
                {"sub": "subject", "email": None, "email_verified": True},
                {"sub": "subject", "email": "person@example.com", "email_verified": "true"},
                {"sub": "subject", "email": "invalid", "email_verified": True},
            ):
                with self.subTest(claims=claims):
                    state = self._start_sign_in(client)
                    with (
                        patch.object(google_auth.httpx, "post", return_value=httpx.Response(200, json={"id_token": "token"})),
                        patch.object(google_auth.id_token, "verify_oauth2_token", return_value=claims),
                    ):
                        response = client.get(
                            "/api/auth/google/callback", params={"code": "code", "state": state},
                            follow_redirects=False,
                        )
                    self.assertTrue(response.headers["location"].endswith("?auth_error=invalid_or_expired"))
            with sessions() as session:
                self.assertIsNone(session.scalar(select(GoogleOAuthState)))
                self.assertIsNone(session.scalar(select(Account)))
                self.assertIsNone(session.scalar(select(AccountSession)))

    def test_logout_is_idempotent_and_revokes_only_the_supplied_session(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, sessions = self._client(temp_dir)
            with sessions.begin() as session:
                account = create_google_account(session, email="person@example.com")
                revoked = {"Authorization": f"Bearer {stage_google_session(session, account=account)}"}
                other = {"Authorization": f"Bearer {stage_google_session(session, account=account)}"}
            for headers in (revoked, revoked, {}, {"Authorization": "Basic invalid"}):
                self.assertEqual(client.post("/api/auth/logout", headers=headers).status_code, 204)

            self.assertEqual(client.get("/api/auth/me", headers=revoked).status_code, 401)
            self.assertEqual(client.get("/api/auth/me", headers=other).status_code, 200)
