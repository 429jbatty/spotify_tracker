import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.app.config import get_settings


class ImportRecoveryStartupTests(unittest.TestCase):
    def test_boolean_configuration(self):
        for value, expected in (("true", True), ("YES", True), ("on", True), ("1", True),
                                ("false", False), ("NO", False), ("off", False), ("0", False)):
            with self.subTest(value=value), patch.dict(os.environ, {"IMPORT_RECOVERY_ENABLED": value}):
                self.assertEqual(get_settings().import_recovery_enabled, expected)
        with patch.dict(os.environ, {"IMPORT_RECOVERY_ENABLED": "invalid"}):
            with self.assertRaisesRegex(ValueError, "IMPORT_RECOVERY_ENABLED"):
                get_settings()

    def test_lifespan_obeys_recovery_setting_and_disposes_engine(self):
        for setting, expected in ((None, True), ("true", True), ("false", False)):
            with self.subTest(setting=setting), tempfile.TemporaryDirectory() as temp_dir:
                env = {"DATA_DIR": temp_dir, "DATABASE_URL": f"sqlite:///{Path(temp_dir) / 'test.sqlite'}"}
                if setting is not None:
                    env["IMPORT_RECOVERY_ENABLED"] = setting
                with patch.dict(os.environ, env, clear=True):
                    from backend.app.main import create_app
                    from backend.app.routers import imports

                    app = create_app()
                    factory = app.state.session_factory
                    engine = factory.kw["bind"]
                    with patch.object(imports, "resume_interrupted_imports") as resume, \
                         patch.object(engine, "dispose", wraps=engine.dispose) as dispose:
                        with TestClient(app) as client:
                            self.assertEqual(client.get("/api/health").json(), {"status": "healthy"})
                            with factory() as session:
                                self.assertIsNotNone(session.execute(text("SELECT name FROM sqlite_master WHERE name='album_listens'")).scalar())
                            if expected:
                                resume.assert_called_once_with(factory)
                            else:
                                resume.assert_not_called()
                        dispose.assert_called_once_with()
