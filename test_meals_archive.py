"""Архив рационов (Питание → План): флаг archived в app-data и при merge."""

import json
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP.name

import jarvis  # noqa: E402


def meal(mid, name="Рацион", archived=False, updated_at=100, **extra):
    row = {
        "id": mid,
        "name": name,
        "breakfast": [],
        "snack": [],
        "lunch": [],
        "dinner": [],
        "calories": "2000",
        "protein": "150",
        "fat": "60",
        "carbs": "200",
        "archived": archived,
        "updatedAt": updated_at,
    }
    row.update(extra)
    return row


class MealsArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._paths = (jarvis.DATA_DIR, jarvis.APP_DATA_FILE)
        jarvis.DATA_DIR = Path(self.tmp.name)
        jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"

    def tearDown(self):
        jarvis.DATA_DIR, jarvis.APP_DATA_FILE = self._paths
        self.tmp.cleanup()

    def test_archive_flag_survives_save_and_reload(self):
        app = {"meals": [meal("m1", archived=False, updated_at=10)]}
        jarvis.save_app_data(app)

        loaded = jarvis.load_app_data()
        self.assertEqual(len(loaded["meals"]), 1)
        self.assertFalse(loaded["meals"][0].get("archived"))

        loaded["meals"][0] = {**loaded["meals"][0], "archived": True, "updatedAt": 20}
        jarvis.save_app_data(loaded)

        again = jarvis.load_app_data()
        self.assertTrue(again["meals"][0]["archived"])
        self.assertEqual(again["meals"][0]["updatedAt"], 20)
        self.assertEqual(again["meals"][0]["name"], "Рацион")

    def test_archive_wins_on_push_merge_by_updated_at(self):
        server = {"meals": [meal("m1", archived=False, updated_at=100)]}
        incoming = {"meals": [meal("m1", archived=True, updated_at=200)]}
        merged = jarvis.merge_app_data(incoming, server, mode="push")
        self.assertEqual(len(merged["meals"]), 1)
        self.assertTrue(merged["meals"][0]["archived"])
        self.assertEqual(merged["meals"][0]["updatedAt"], 200)

    def test_restore_wins_on_push_merge_by_updated_at(self):
        server = {"meals": [meal("m1", archived=True, updated_at=100)]}
        incoming = {"meals": [meal("m1", archived=False, updated_at=300)]}
        merged = jarvis.merge_app_data(incoming, server, mode="push")
        self.assertFalse(merged["meals"][0]["archived"])
        self.assertEqual(merged["meals"][0]["updatedAt"], 300)

    def test_stale_archive_does_not_overwrite_fresher_active(self):
        server = {"meals": [meal("m1", archived=False, updated_at=500)]}
        incoming = {"meals": [meal("m1", archived=True, updated_at=100)]}
        merged = jarvis.merge_app_data(incoming, server, mode="push")
        self.assertFalse(merged["meals"][0]["archived"])
        self.assertEqual(merged["meals"][0]["updatedAt"], 500)

    def test_active_and_archived_coexist_after_reload(self):
        app = {
            "meals": [
                meal("active", name="Активный", archived=False, updated_at=1),
                meal("arch", name="В архиве", archived=True, updated_at=2),
            ]
        }
        jarvis.save_app_data(app)
        loaded = jarvis.load_app_data()
        by_id = {m["id"]: m for m in loaded["meals"]}
        self.assertFalse(by_id["active"]["archived"])
        self.assertTrue(by_id["arch"]["archived"])

        # Как на вкладке «План»: архивные не в обычном списке.
        active = [m for m in loaded["meals"] if not m.get("archived")]
        archived = [m for m in loaded["meals"] if m.get("archived")]
        self.assertEqual([m["id"] for m in active], ["active"])
        self.assertEqual([m["id"] for m in archived], ["arch"])

    def test_disk_json_keeps_archived_key(self):
        jarvis.save_app_data({"meals": [meal("m1", archived=True, updated_at=9)]})
        raw = json.loads(jarvis.APP_DATA_FILE.read_text(encoding="utf-8"))
        self.assertIn("archived", raw["meals"][0])
        self.assertTrue(raw["meals"][0]["archived"])


if __name__ == "__main__":
    unittest.main()
