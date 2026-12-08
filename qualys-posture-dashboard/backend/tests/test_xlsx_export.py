from io import BytesIO
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

import db
import xlsx_export


class XlsxExportTests(unittest.TestCase):
    def test_preserves_literal_placeholders_in_remediation(self):
        snapshot = "2026-11-19"
        control = {
            "account": "example",
            "csp": "AWS",
            "control_id": "123",
            "control_name": "<b>Example control</b>",
            "failed": 1,
            "total": 1,
        }
        resource = {**control, "resource_id": "example", "resource_type": "example",
                    "region": "example", "result": "FAIL"}
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"QPD_DATA_DIR": directory}):
            db.init_db()
            db.replace_day(snapshot, [control], [resource])
            db.upsert_control_meta("AWS", {"123": {
                "manual_remediation": "<p>Enter &lt;team-name&gt; in the Owner field.</p>"
            }})
            for view in ("controls", "findings", "resources"):
                with self.subTest(view=view):
                    data, _ = xlsx_export.build(view, {"as_of": snapshot})
                    workbook = load_workbook(BytesIO(data), read_only=True)
                    try:
                        rows = list(workbook.active.values)
                        rem = rows[1][rows[0].index("Manual remediation")]
                        self.assertIn("Enter <team-name> in the Owner field.", rem)
                        if view == "resources":
                            self.assertIn("[123] Example control —", rem)
                        else:
                            self.assertEqual(rows[1][rows[0].index("Control")], "Example control")
                    finally:
                        workbook.close()
