import unittest
from unittest.mock import patch

from src.bambu_errors import describe_bambu_alerts


class BambuErrorTests(unittest.TestCase):
    def test_misaligned_plate_incident(self):
        alerts = describe_bambu_alerts(50348032, [{"attr": 50334976, "code": 131077}])
        self.assertEqual([a["code"] for a in alerts], ["0300-4000", "0300-0D00-0002-0005"])
        self.assertIn("Z axis homing failed", alerts[0]["message"])
        self.assertIn("build plate may not be properly placed", alerts[1]["message"])
        self.assertTrue(all(a["known"] for a in alerts))
        self.assertIn("e=03000D0000020005&s=device_hms", alerts[1]["url"])

    def test_unknown_codes_survive_without_a_catalogue(self):
        with patch("src.bambu_errors._catalog", return_value={}):
            alert = describe_bambu_alerts(0xDEADBEEF)[0]
        self.assertEqual(alert["code"], "DEAD-BEEF")
        self.assertFalse(alert["known"])
        self.assertIn("e=DEADBEEF&s=device_error", alert["url"])

    def test_cleared_malformed_and_duplicate_entries(self):
        self.assertEqual(describe_bambu_alerts(), [])
        self.assertEqual(describe_bambu_alerts("invalid", [None, {}, {"attr": "bad", "code": 1}]), [])
        entry = {"attr": 50334976, "code": 131077, "msg": "Message supplied by printer"}
        alerts = describe_bambu_alerts("0", [entry, entry])
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["message"], entry["msg"])


if __name__ == "__main__":
    unittest.main()
