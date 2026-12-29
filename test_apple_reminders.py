"""Напоминания Apple идут через Shortcuts даже при leftover CalDAV VTODO."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP.name

import jarvis  # noqa: E402


LEFTOVER = {
    "calendars": [{"name": "Питание", "href": "https://calendar.test/food/"}],
    "todoLists": [{"name": "Питание", "href": "https://calendar.test/todo-food/"}],
}


class AppleRemindersBridgeTest(unittest.TestCase):
    def setUp(self):
        self.bridge = Path(_TMP.name) / "apple_bridge.json"
        if self.bridge.exists():
            self.bridge.unlink()
        self.env = patch.dict(os.environ, {
            "ICLOUD_APPLE_ID": "user@icloud.com",
            "ICLOUD_APP_PASSWORD": "app-pass",
            "APPLE_BRIDGE_TOKEN": "",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.file = patch.object(jarvis, "APPLE_BRIDGE_FILE", self.bridge)
        self.file.start()
        self.addCleanup(self.file.stop)
        self.discover = patch.object(jarvis, "apple_discover", lambda force=False: dict(LEFTOVER))
        self.discover.start()
        self.addCleanup(self.discover.stop)
        self.reports = []

        def report(url, body):
            self.reports.append((url, body))
            raise AssertionError("CalDAV VTODO не должен читаться")

        self.report = patch.object(jarvis, "_apple_report", report)
        self.report.start()
        self.addCleanup(self.report.stop)

    def _token(self, value="bridge-token"):
        os.environ["APPLE_BRIDGE_TOKEN"] = value

    def _seed_bridge(self, pulled=True, reminders=None):
        data = {
            "reminders": reminders if reminders is not None else [
                {"id": "r1", "title": "Купить молоко", "list": "Покупки",
                 "due": "2026-12-31 10:00", "notes": "", "done": False},
            ],
            "lists": ["Покупки"],
            "queue": [],
            "updatedAt": 1_800_000_000_000,
            "lastPullAt": 1_800_000_000_000 if pulled else 0,
        }
        self.bridge.write_text(json.dumps(data), encoding="utf-8")

    def test_leftover_vtodo_is_not_icloud_backend(self):
        self.assertEqual(jarvis.apple_reminders_backend(), "")
        status = jarvis.apple_status()
        self.assertEqual(status["todoLists"], ["Питание"])
        self.assertNotEqual(status["remindersBackend"], "caldav")
        self.assertEqual(status["remindersBackend"], "")
        self.assertIn("APPLE_BRIDGE_TOKEN", status["remindersHint"])
        self.assertIn("не показывает", status["remindersHint"])
        self.assertNotIn("через iCloud", status.get("remindersHint", ""))

    def test_list_without_bridge_does_not_read_leftover(self):
        result = jarvis.execute_apple_tool("reminders_list", {})
        self.assertIn("APPLE_BRIDGE_TOKEN", result["error"])
        self.assertEqual(self.reports, [])

    def test_create_without_bridge_does_not_write_caldav(self):
        result = jarvis.execute_apple_tool(
            "reminders_create", {"title": "Молоко", "confirmed": True})
        self.assertIn("APPLE_BRIDGE_TOKEN", result["error"])
        with self.assertRaises(jarvis.AppleError):
            jarvis.apple_reminders_create({"title": "Молоко"})
        self.assertEqual(self.reports, [])
        self.assertFalse(self.bridge.exists())

    def test_configured_bridge_reads_phone_list_not_leftover(self):
        self._token()
        self._seed_bridge()
        self.assertEqual(jarvis.apple_reminders_backend(), "bridge")
        listed = jarvis.apple_reminders_list()
        self.assertEqual(listed["source"], "shortcuts")
        self.assertEqual([r["title"] for r in listed["reminders"]], ["Купить молоко"])
        self.assertEqual(listed["lists"], ["Покупки"])
        self.assertEqual(self.reports, [])
        status = jarvis.apple_status()
        self.assertEqual(status["remindersBackend"], "bridge")
        self.assertNotIn("remindersHint", status)

    def test_configured_bridge_creates_via_queue(self):
        self._token()
        self._seed_bridge()
        created = jarvis.execute_apple_tool("reminders_create", {
            "title": "Позвонить", "due": "2026-12-31 09:00", "confirmed": True,
        })
        self.assertTrue(created.get("queued"), created)
        self.assertEqual(self.reports, [])
        saved = json.loads(self.bridge.read_text(encoding="utf-8"))
        self.assertEqual(saved["queue"][0]["action"], "create")
        self.assertEqual(saved["queue"][0]["title"], "Позвонить")

    def test_token_without_pull_is_pending_and_create_refuses(self):
        self._token()
        status = jarvis.apple_status()
        self.assertEqual(status["remindersBackend"], "bridge_pending")
        self.assertIn("Jarvis Напоминания", status["remindersHint"])
        listed = jarvis.apple_reminders_list()
        self.assertEqual(listed["source"], "shortcuts")
        self.assertEqual(listed["reminders"], [])
        with self.assertRaises(jarvis.AppleError) as err:
            jarvis.apple_reminders_create({"title": "Молоко"})
        self.assertIn("не синхронизировался", str(err.exception))
        self.assertEqual(self.reports, [])

    def test_status_card_has_no_icloud_reminders_label(self):
        page = (jarvis.DIR / "index (9).html").read_text(encoding="utf-8")
        self.assertNotIn("через iCloud", page)
        self.assertIn("через Быструю команду", page)
        self.assertIn("мост ждёт Shortcuts", page)


if __name__ == "__main__":
    unittest.main()
