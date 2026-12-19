from contextlib import ExitStack
from datetime import date
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import db
import qualys
import sync

TODAY = date.today().isoformat()


class PaginationLimitTests(unittest.TestCase):
    """A list longer than the page limit must never be saved as if it were complete."""

    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(TemporaryDirectory())
        contexts.enter_context(patch.dict("os.environ", {"QPD_DATA_DIR": directory}))
        contexts.enter_context(patch.object(qualys, "_MAX_PAGES", 2))
        contexts.enter_context(patch.object(qualys, "CSPS", ["AWS"]))
        contexts.enter_context(patch.object(db, "get_creds", return_value={
            "gateway_url": "https://example.invalid", "username": "sample", "password": "sample"}))
        contexts.enter_context(patch.object(qualys, "mint_jwt",
                                            return_value=("https://example.invalid", "sample")))
        contexts.enter_context(patch.object(sync, "_attach_qualys_tags", return_value=0))
        db.init_db()
        saved = []
        for account in ("acct-a", "acct-b"):
            control = {"account": account, "csp": "AWS", "control_id": "123",
                       "control_name": "Saved control"}
            saved.append((control, {**control, "resource_id": f"saved-{account}"}))
        db.replace_day(TODAY, [c for c, _ in saved], [r for _, r in saved])

    def refresh(self, overflow=None, overflow_account="acct-a"):
        """overflow: which list returns more pages than the limit allows."""
        def fetch(_gateway, _token, path):
            url = urlsplit(path)
            page = int(parse_qs(url.query)["pageNo"][0])
            if url.path.endswith("/aws/connectors"):
                kind, account = "connectors", None
                rows = [{"awsAccountId": "acct-a"}, {"awsAccountId": "acct-b"}]
            elif url.path.endswith("/metadata/list"):
                kind, account = "catalog", None
                rows = [{"cid": "123", "controlName": "Refreshed control"}]
            elif "/resources/" in url.path:
                kind, account = "resources", url.path.split("/evaluations/")[1].split("/")[0]
                rows = [{"resourceId": f"new-{account}-{page}"}]
            elif "/evaluations/" in url.path:
                kind, account = "posture", url.path.rsplit("/", 1)[1]
                rows = [{"controlId": "123", "failedResources": 1, "totalResources": 1}]
            else:
                return []
            hit = kind == overflow and (account is None or account == overflow_account)
            pages = 3 if hit else (2 if kind == "resources" else 1)
            return {"content": rows, "number": page, "totalPages": pages, "last": page == pages - 1}

        with patch.object(qualys, "_get", side_effect=fetch):
            return sync.run_sync()

    def snapshot(self, account):
        with db.connect() as c:
            controls = [r[0] for r in c.execute(
                "SELECT control_name FROM posture_daily WHERE account=?", (account,))]
            resources = [r[0] for r in c.execute(
                "SELECT resource_id FROM resource_findings WHERE account=? ORDER BY resource_id",
                (account,))]
        return controls, resources

    def test_limit_raises_instead_of_returning_a_partial_list(self):
        with patch.object(qualys, "_get", return_value={"content": [{"x": 1}], "number": 0,
                                                        "totalPages": 9, "last": False}):
            with self.assertRaisesRegex(qualys.PaginationLimitError, "pagination limit"):
                qualys._get_paged("https://example.invalid", "t", "/some/list")

    def test_connector_list_over_limit_aborts_and_keeps_everything(self):
        with self.assertRaisesRegex(qualys.PaginationLimitError, "pagination limit"):
            self.refresh(overflow="connectors")
        self.assertIn("pagination limit", sync.sync_state()["error"])
        self.assertEqual(self.snapshot("acct-a"), (["Saved control"], ["saved-acct-a"]))
        self.assertEqual(self.snapshot("acct-b"), (["Saved control"], ["saved-acct-b"]))

    def test_catalog_over_limit_keeps_every_account_of_that_cloud(self):
        result = self.refresh(overflow="catalog")
        self.assertEqual(len(result["incomplete"]), 2)
        self.assertEqual(self.snapshot("acct-a"), (["Saved control"], ["saved-acct-a"]))
        self.assertEqual(self.snapshot("acct-b"), (["Saved control"], ["saved-acct-b"]))
        self.assertIn("Refresh incomplete for 2 account(s)", db.get_setting("last_sync_note"))

    def test_posture_over_limit_keeps_only_that_account_and_refreshes_the_rest(self):
        result = self.refresh(overflow="posture")
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["incomplete"]), 1)
        self.assertIn("acct-a", result["incomplete"][0])
        self.assertEqual(self.snapshot("acct-a"), (["Saved control"], ["saved-acct-a"]))
        self.assertEqual(self.snapshot("acct-b"),
                         (["Refreshed control"], ["new-acct-b-0", "new-acct-b-1"]))

    def test_resources_over_limit_keep_that_accounts_saved_resources(self):
        result = self.refresh(overflow="resources")
        self.assertEqual(len(result["incomplete"]), 1)
        self.assertIn("resources", result["incomplete"][0])
        self.assertEqual(self.snapshot("acct-a")[1], ["saved-acct-a"])
        self.assertEqual(self.snapshot("acct-b")[1], ["new-acct-b-0", "new-acct-b-1"])
        self.assertIn("acct-a", db.get_setting("last_sync_note"))

    def test_last_page_exactly_at_the_limit_is_complete(self):
        result = self.refresh()
        self.assertEqual(result["incomplete"], [])
        self.assertIsNone(sync.sync_state()["error"])
        self.assertEqual(db.get_setting("last_sync_note"), "")
        for account in ("acct-a", "acct-b"):
            self.assertEqual(self.snapshot(account),
                             (["Refreshed control"], [f"new-{account}-0", f"new-{account}-1"]))


if __name__ == "__main__":
    unittest.main()
