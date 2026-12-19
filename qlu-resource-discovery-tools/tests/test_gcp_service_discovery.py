from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "resource-count-gcp-v2.py"


class GcpServiceDiscoveryTests(unittest.TestCase):
    def setUp(self):
        with patch("google.auth.default", return_value=(None, None)):
            with patch("sys.argv", [str(SCRIPT), "--id", "sample-project"]):
                self.counter = runpy.run_path(str(SCRIPT))
        self.lookup = self.counter["get_gcp_enabled_services"]

    def test_client_creation_failure_keeps_original_diagnostic(self):
        with patch("googleapiclient.discovery.build", side_effect=RuntimeError("SDK initialization failed")):
            self.assertEqual(self.lookup("sample-project"), [])
        self.assertIn("SDK initialization failed", self.counter["errors_log"][-1])

    def test_service_request_failure_closes_client(self):
        client = Mock()
        client.services.return_value.list.return_value.execute.side_effect = RuntimeError("Request failed")
        with patch("googleapiclient.discovery.build", return_value=client):
            self.assertEqual(self.lookup("sample-project"), [])
        self.assertIn("Request failed", self.counter["errors_log"][-1])
        client.close.assert_called_once_with()

    def test_lists_all_pages_and_closes_client(self):
        client, second_page = Mock(), Mock()
        services = client.services.return_value
        services.list.return_value.execute.return_value = {
            "services": [{"config": {"name": "storage.googleapis.com"}}],
            "nextPageToken": "next",
        }
        services.list_next.return_value = second_page
        second_page.execute.return_value = {
            "services": [{"config": {"name": "compute.googleapis.com"}}],
        }
        with patch("googleapiclient.discovery.build", return_value=client):
            self.assertEqual(self.lookup("sample-project"), ["compute.googleapis.com", "storage.googleapis.com"])
        client.close.assert_called_once_with()
