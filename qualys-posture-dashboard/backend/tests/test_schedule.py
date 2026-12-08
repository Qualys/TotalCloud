from contextlib import ExitStack
from datetime import datetime
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import app
import db
import scheduler


class DailyScheduleTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(TemporaryDirectory())
        contexts.enter_context(patch.dict("os.environ", {"QPD_DATA_DIR": directory}))
        db.init_db()

    def test_rejects_invalid_daily_times_without_replacing_schedule(self):
        saved = app.set_schedule(app.Schedule(enabled=True, time="08:30"))
        for value in ("25:00", "08:60", "bad", ""):
            with self.subTest(value=value):
                with self.assertRaises(HTTPException) as error:
                    app.set_schedule(app.Schedule(enabled=True, time=value))
                self.assertEqual(error.exception.status_code, 422)
                self.assertEqual(app.get_schedule(), saved)

    def test_existing_single_digit_hour_is_respected(self):
        db.set_setting("schedule", json.dumps({"enabled": True, "time": "8:30"}))
        cfg = scheduler.get_schedule()
        self.assertFalse(scheduler._due_daily(cfg, datetime(2026, 1, 1, 8, 29)))
        self.assertTrue(scheduler._due_daily(cfg, datetime(2026, 1, 1, 8, 30)))

    def test_invalid_saved_time_uses_default_and_respects_last_run(self):
        db.set_setting("schedule", json.dumps({"enabled": True, "time": "25:00"}))
        cfg = scheduler.get_schedule()
        self.assertFalse(scheduler._due_daily(cfg, datetime(2026, 1, 1, 5, 59)))
        self.assertTrue(scheduler._due_daily(cfg, datetime(2026, 1, 1, 6)))
        db.set_setting("schedule_last_run", "2026-01-01")
        self.assertFalse(scheduler._due_daily(cfg, datetime(2026, 1, 1, 6)))

    def test_unused_daily_time_does_not_block_interval_mode_or_disabling(self):
        interval = app.set_schedule(app.Schedule(enabled=True, mode="interval", time="25:00"))
        self.assertEqual(interval["mode"], "interval")
        self.assertFalse(app.set_schedule(app.Schedule(enabled=False, time="25:00"))["enabled"])
