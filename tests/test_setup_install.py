"""Exercise installer validation without modifying the host or its services."""
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "setup.sh").read_text()


class InstallerValidationTests(unittest.TestCase):
    def test_ports_use_decimal_and_reject_out_of_range_or_overflow(self):
        function = SCRIPT[SCRIPT.index("validate_port() {"):SCRIPT.index("\npublish_config_link()")]
        program = ('set -e\nfail() { printf "%s\\n" "$*" >&2; exit 1; }\n'
                   + function + '\nvalidate_port "$1" port\nprintf "%s" "$((10#$1))"')
        for value, expected in (("08080", "8080"), ("00009", "9"), ("65535", "65535")):
            with self.subTest(value=value):
                result = subprocess.run(["bash", "-c", program, "audit", value], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)
        for value in ("0", "00000", "65536", "999999999999999999999999", "not-a-port", "-1"):
            with self.subTest(value=value):
                result = subprocess.run(["bash", "-c", program, "audit", value], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("value too great for base", result.stderr)

    def test_skip_packages_reports_missing_virtual_printer_commands(self):
        start = SCRIPT.index("for command in python3")
        loop = SCRIPT[start:SCRIPT.index("\npython3 - <<'PY'", start)]
        names = re.sub(r"\\\n", " ", loop.split("; do", 1)[0]).split()[3:]
        with tempfile.TemporaryDirectory() as directory:
            for name in names:
                if name != "dhclient":
                    (Path(directory) / name).symlink_to("/bin/true")
            result = subprocess.run(["/bin/bash", "-c",
                'set -e\nfail() { echo "$*" >&2; exit 1; }\n' + loop],
                env={**os.environ, "PATH": directory}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Required command not found: dhclient", result.stderr)

    def test_inactive_apache_starts_before_helper_reload(self):
        start = SCRIPT.index("apache2ctl configtest\nsystemctl enable apache2")
        section = SCRIPT[start:SCRIPT.index('info "Reconciling Apache proxy configuration..."', start)]
        for active in (True, False):
            with self.subTest(active=active):
                program = '''set -e
apache2ctl() { echo "apache $*"; }
info() { :; }
systemctl() {
    if [[ "$1" == is-active ]]; then return ACTIVE; fi
    echo "systemctl $*"
}
'''.replace("ACTIVE", "0" if active else "1") + section
                result = subprocess.run(["bash", "-c", program], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("apache configtest", result.stdout)
                self.assertEqual("systemctl start apache2" in result.stdout, not active)

    def _health_program(self):
        section = SCRIPT.split('FARM_HEALTH_PORT="$WEB_PORT" python3 <<\'PY\'\n', 1)[1]
        return section.split("\nPY\n", 1)[0]

    def _check_health(self, payload):
        with (patch.dict(os.environ, {"FARM_HEALTH_PORT": "5000"}),
              patch("subprocess.run", return_value=SimpleNamespace(returncode=0)),
              patch("socket.create_connection"),
              patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())),
              patch("time.monotonic", side_effect=[0, 0, 46]),
              patch("time.sleep")):
            exec(compile(self._health_program(), "setup-health", "exec"), {})

    def test_health_checks_the_farm_http_response_not_only_a_listening_port(self):
        self._check_health({"authenticated": False, "auth_enabled": True, "has_local_users": True})
        with self.assertRaisesRegex(SystemExit, "unexpected health response"):
            self._check_health({"unrelated_service": "listening on the same port"})


if __name__ == "__main__":
    unittest.main()
