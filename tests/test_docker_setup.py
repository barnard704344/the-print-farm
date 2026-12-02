import contextlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.security import check_password_hash
import yaml


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("docker_init", ROOT / "docker/init-config.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


class DockerSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config/config.yaml"
        shutil.copyfile(ROOT / "config/config.example.yaml", self.root / "config.example.yaml")

    def initialize(self, username="admin", passwords=None):
        passwords = passwords or ["A-new-password-2026", "A-new-password-2026"]
        with (patch.dict(os.environ, {"FARM_CONFIG": str(self.config)}),
              patch.object(bootstrap, "__file__", str(self.root / "init-config.py")),
              patch("builtins.input", return_value=username),
              patch("getpass.getpass", side_effect=passwords),
              contextlib.redirect_stdout(io.StringIO())):
            bootstrap.main()

    def test_initializes_private_config_and_hashed_admin(self):
        self.initialize()
        config = yaml.safe_load(self.config.read_text())
        user = config["local_users"][0]
        self.assertEqual(user["role"], "staff")
        self.assertTrue(check_password_hash(user["password_hash"], "A-new-password-2026"))
        self.assertNotIn("A-new-password-2026", self.config.read_text())
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(config["web"]["admin_api_key"], config["web"]["orca_api_key"])
        self.assertNotEqual(config["web"]["admin_api_key"], "CHANGE_ME")

    def test_existing_credentials_cannot_be_reset(self):
        self.initialize()
        before = self.config.read_bytes()
        with self.assertRaisesRegex(SystemExit, "already exist"):
            self.initialize(username="replacement")
        self.assertEqual(self.config.read_bytes(), before)

    def test_invalid_input_never_writes_configuration(self):
        for username, passwords in (("bad/name", None), ("admin", ["short"]),
                                    ("admin", ["A-new-password-2026", "does-not-match"])):
            with self.subTest(username=username, passwords=passwords):
                with self.assertRaises(SystemExit):
                    self.initialize(username, passwords)
                self.assertFalse(self.config.exists())

    def test_entrypoint_dispatches_explicit_setup_command(self):
        result = subprocess.run(["sh", str(ROOT / "docker/entrypoint.sh"), "/bin/echo", "setup command"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "setup command")


if __name__ == "__main__":
    unittest.main()
