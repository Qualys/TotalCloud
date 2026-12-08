from contextlib import ExitStack
from datetime import date
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import db
import qualys
import sync


class PaginationTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(TemporaryDirectory())
        contexts.enter_context(patch.dict("os.environ", {"QPD_DATA_DIR": directory}))
        contexts.enter_context(patch.object(qualys, "_MAX_PAGES", 2))
        contexts.enter_context(patch.object(db, "get_creds", return_value={
            "gateway_url": "https://example.invalid", "username": "sample", "password": "sample",
        }))
        contexts.enter_context(patch.object(qualys, "mint_jwt", return_value=("https://example.invalid", "sample")))
        db.init_db()
        control = {"account": "sample", "csp": "AWS", "control_id": "123", "control_name": "Saved control"}
        resource = {**control, "resource_id": "saved-resource"}
        db.replace_day(date.today().isoformat(), [control], [resource])

    def refresh(self, overflowing_endpoint=None):
        def fetch(_gateway, _token, path):
            url = urlsplit(path)
            page = int(parse_qs(url.query)["pageNo"][0])
            if url.path.endswith("/aws/connectors"):
                endpoint, rows = "connectors", [{"awsAccountId": "sample"}]
            elif url.path.endswith("/metadata/list"):
                endpoint, rows = "catalog", [{"cid": "123", "controlName": "Refreshed control"}]
            elif url.path.endswith("/evaluations/sample"):
                endpoint, rows = "posture", [{"controlId": "123", "failedResources": 1}]
            elif url.path.endswith("/resources/123"):
                endpoint, rows = "resources", [{"resourceId": f"new-{page}"}]
            else:
                return []
            pages = 3 if endpoint == overflowing_endpoint else (2 if endpoint == "resources" else 1)
            return {"content": rows, "number": page, "totalPages": pages, "last": page == pages - 1}

        with patch.object(qualys, "_get", side_effect=fetch):
            return sync.run_sync()

    def snapshot(self):
        with db.connect() as connection:
            controls = connection.execute("SELECT control_name FROM posture_daily").fetchall()
            resources = connection.execute("SELECT resource_id FROM resource_findings ORDER BY resource_id").fetchall()
        return [row[0] for row in controls], [row[0] for row in resources]

    def test_incomplete_fetch_leaves_saved_account_data_intact(self):
        for endpoint in ("connectors", "catalog", "posture", "resources"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaisesRegex(qualys.QualysError, "pagination limit"):
                    self.refresh(overflowing_endpoint=endpoint)
                self.assertIn("pagination limit", sync.sync_state()["error"])
                self.assertEqual(self.snapshot(), (["Saved control"], ["saved-resource"]))
        self.assertTrue(self.refresh()["ok"])

    def test_final_page_at_the_limit_is_saved(self):
        result = self.refresh()
        self.assertTrue(result["ok"])
        self.assertIsNone(sync.sync_state()["error"])
        self.assertEqual(self.snapshot(), (["Refreshed control"], ["new-0", "new-1"]))
