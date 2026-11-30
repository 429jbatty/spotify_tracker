"""Check every application API route and verify its initial authorization policy."""

from dataclasses import FrozenInstanceError, asdict
from pathlib import Path
import re
from unittest.mock import patch

from fastapi.routing import APIRoute

from backend.app.database.models import User
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.dependencies import detached_owned_profile
from backend.app.services.manual_album_service import album_metadata_service
from tests.authorization_fixture import AuthorizationFixture


INVENTORY = Path(__file__).resolve().parents[1] / "docs/authorization-route-inventory.md"
INVENTORY_ROWS = re.compile(r"^\| `(GET|POST|PATCH|PUT|DELETE) ([^`]+)` \| ([^|]+) \|", re.MULTILINE)

BODIES = {
    ("POST", "albums"): {"artist": "Artist", "name": "Album"},
    ("POST", "listens"): {"listened_at": "2026-01-01"},
    ("DELETE", "listens"): {"listened_at": "2026-01-01"},
    ("POST", "merge"): {"target_album_id": 2},
    ("POST", "preview"): {"source": "lastfm", "lastfm_username": "listener"},
    ("POST", "commit"): {"source": "lastfm", "lastfm_username": "listener"},
    ("POST", "resolve"): {"existing_album_id": 1},
}


class AuthorizationRouteInventoryTests(AuthorizationFixture):
    def test_registered_route_inventory_and_owner_denials(self):
        rows = INVENTORY_ROWS.findall(INVENTORY.read_text())
        inventory = {(method, path) for method, path, _policy in rows}
        routes = {
            (method, route.path.removeprefix("/api"))
            for route in self.app.routes if isinstance(route, APIRoute)
            for method in route.methods
        }
        self.assertEqual(len(rows), 50)
        self.assertEqual(inventory, routes)

        for method, path, policy in rows:
            if policy not in ("Profile owner", "Default-profile owner"):
                continue
            concrete = path.format(user_slug="listener", album_id=1, import_session_id=1, review_item_id=1)
            options = {}
            if concrete.endswith("/upload"):
                options["files"] = {"file": ("history.zip", b"fixture archive", "application/zip")}
            elif concrete.endswith("/diagnostics"):
                options["params"] = {"artist": "Artist", "album": "Album"}
            elif method in ("POST", "PATCH", "PUT", "DELETE") and (method, path.rsplit("/", 1)[-1]) in BODIES:
                options["json"] = BODIES[method, path.rsplit("/", 1)[-1]]
            elif method in ("PATCH", "PUT"):
                options["json"] = {}
            for headers, status in (
                ({}, 401), ({"Authorization": "Bearer invalid"}, 401), (self.outside_headers, 403),
            ):
                with self.subTest(method=method, path=path, expected=status):
                    response = self.client.request(method, f"/api{concrete}", headers=headers, **options)
                    self.assertEqual(response.status_code, status, response.text)
            if "{user_slug}" in path:
                missing = concrete.replace("/listener/", "/missing/", 1)
                if missing == concrete:
                    missing = concrete.removesuffix("/listener") + "/missing"
                with self.subTest(method=method, path=path, expected=404):
                    response = self.client.request(method, f"/api{missing}", **options)
                    self.assertEqual(response.status_code, 404, response.text)

    def test_public_account_and_special_routes_keep_their_policies(self):
        for url in ("/api/health", "/api/album-state", "/api/users", "/api/users/listener/album-state",
                    "/api/public/recent-listens", "/api/public/splash", "/openapi.json", "/docs",
                    "/docs/oauth2-redirect", "/redoc"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)
        base = "/api/users/listener/connections"
        for path in ("recurring", "contributors", "graph", "album-pairs"):
            with self.subTest(connections=path):
                self.assertEqual(self.client.get(f"{base}/{path}").status_code, 200)
        self.assertEqual(self.client.get(f"{base}/album-connection?album_a_id=1&album_b_id=2").status_code, 404)
        self.assertEqual(self.client.get(f"{base}/people/missing/contributor").status_code, 404)
        artwork = self.directory / "media/artwork/fixture.jpg"
        artwork.write_bytes(b"test artwork")
        self.assertEqual(self.client.get("/media/artwork/fixture.jpg").content, b"test artwork")

        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me", headers=self.account_headers).json()["profiles"], [])
        payload = {"slug": "new-profile", "display_name": "New Profile"}
        self.assertEqual(self.client.post("/api/users", json=payload).status_code, 401)
        profile = self.client.post("/api/users", headers=self.account_headers, json=payload)
        self.assertEqual(profile.status_code, 201, profile.text)
        self.assertNotIn("profile_uuid", profile.json())
        self.assertEqual(self.client.post("/api/users", headers=self.account_headers, json=payload).status_code, 409)

        for headers in ({}, {"Authorization": "Bearer invalid"}, self.listener_headers, self.listener_headers):
            self.assertEqual(self.client.post("/api/auth/logout", headers=headers).status_code, 204)
        self.assertEqual(self.client.get("/api/auth/me", headers=self.listener_headers).status_code, 401)
        self.assertEqual(self.client.get("/api/spotify/callback").status_code, 400)
        self.assertEqual(
            self.client.get("/api/auth/google/callback", follow_redirects=False).status_code, 303,
        )

    def test_owner_adapters_use_the_override_and_close_before_provider_work(self):
        profile = detached_owned_profile(self.tracked_session, "  LiStEnEr  ", self.listener_headers["Authorization"])
        with self.sessions() as session:
            user = session.get(User, self.listener_id)
            self.assertEqual(asdict(profile), {
                "profile_id": user.id, "profile_uuid": user.profile_uuid, "user_slug": "listener",
                "actor_account_id": user.owner_account_id,
            })
        self.assertEqual(self.open_request_sessions, 0)
        with self.assertRaises(FrozenInstanceError):
            profile.user_slug = "other"

        old_opened = self.opened_sessions
        original_load = AlbumStateRepository.load

        def load_while_authorized(repository):
            self.assertEqual(self.open_request_sessions, 1)
            self.assertEqual(self.opened_sessions, old_opened + 1)
            return original_load(repository)

        with patch.object(AlbumStateRepository, "load", autospec=True, side_effect=load_while_authorized):
            response = self.client.get("/api/users/listener/export", headers=self.listener_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.open_request_sessions, 0)

        def lookup(*args, **kwargs):
            self.assertEqual(self.open_request_sessions, 0)
            return {}

        with patch.object(album_metadata_service, "get_album_metadata", side_effect=lookup) as provider:
            response = self.client.post(
                "/api/albums", headers=self.default_headers, json={"artist": "Artist", "name": "Album"},
            )
        provider.assert_called_once()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.open_request_sessions, 0)
