"""Планы готовки (Питание → Готовка): сохранение в app-data, merge, ingredients."""

import json
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP.name

import jarvis  # noqa: E402


def plan(pid, name="Готовка", updated_at=100, ingredients=None, **extra):
    row = {
        "id": pid,
        "name": name,
        "ingredients": [] if ingredients is None else ingredients,
        "updatedAt": updated_at,
    }
    row.update(extra)
    return row


class CookingPlansPersistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._paths = (jarvis.DATA_DIR, jarvis.APP_DATA_FILE)
        jarvis.DATA_DIR = Path(self.tmp.name)
        jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"

    def tearDown(self):
        jarvis.DATA_DIR, jarvis.APP_DATA_FILE = self._paths
        self.tmp.cleanup()

    def test_save_reload_keeps_cooking_plan(self):
        app = {
            "cookingPlans": [
                plan(
                    "cp1",
                    name="Неделя",
                    updated_at=10,
                    ingredients=[
                        {
                            "id": "i1",
                            "name": "Курица",
                            "portions": "4",
                            "portionSize": "150",
                            "actualRaw": None,
                            "actualCooked": None,
                        }
                    ],
                )
            ]
        }
        jarvis.save_app_data(app)
        loaded = jarvis.load_app_data()
        self.assertEqual(len(loaded["cookingPlans"]), 1)
        self.assertEqual(loaded["cookingPlans"][0]["name"], "Неделя")
        self.assertEqual(loaded["cookingPlans"][0]["ingredients"][0]["name"], "Курица")

        loaded["cookingPlans"][0] = {
            **loaded["cookingPlans"][0],
            "name": "Неделя 2",
            "updatedAt": 20,
            "ingredients": [
                {
                    **loaded["cookingPlans"][0]["ingredients"][0],
                    "actualRaw": "600",
                }
            ],
        }
        jarvis.save_app_data(loaded)
        again = jarvis.load_app_data()
        self.assertEqual(again["cookingPlans"][0]["name"], "Неделя 2")
        self.assertEqual(again["cookingPlans"][0]["ingredients"][0]["actualRaw"], "600")
        self.assertEqual(again["cookingPlans"][0]["updatedAt"], 20)

    def test_disk_json_keeps_cooking_plans_key(self):
        jarvis.save_app_data({"cookingPlans": [plan("cp1", updated_at=9)]})
        raw = json.loads(jarvis.APP_DATA_FILE.read_text(encoding="utf-8"))
        self.assertIn("cookingPlans", raw)
        self.assertEqual(raw["cookingPlans"][0]["id"], "cp1")

    def test_push_merge_keeps_new_plan(self):
        server = {"cookingPlans": [plan("old", name="Старый", updated_at=50)]}
        incoming = {
            "cookingPlans": [
                plan("old", name="Старый", updated_at=50),
                plan("new", name="Новый", updated_at=200),
            ]
        }
        merged = jarvis.merge_app_data(incoming, server, mode="push")
        by_id = {p["id"]: p for p in merged["cookingPlans"]}
        self.assertIn("old", by_id)
        self.assertIn("new", by_id)
        self.assertEqual(by_id["new"]["name"], "Новый")

    def test_push_empty_list_does_not_wipe_server_plans(self):
        server = {"cookingPlans": [plan("cp1", name="Живой", updated_at=100)]}
        incoming = {"cookingPlans": [], "meals": [{"id": "m1", "name": "R", "updatedAt": 1}]}
        merged = jarvis.merge_app_data(incoming, server, mode="push")
        self.assertEqual([p["id"] for p in merged["cookingPlans"]], ["cp1"])

    def test_newer_edit_wins_on_merge(self):
        server = {"cookingPlans": [plan("cp1", name="Сервер", updated_at=100)]}
        incoming = {"cookingPlans": [plan("cp1", name="Клиент", updated_at=300)]}
        merged = jarvis.merge_app_data(incoming, server, mode="push")
        self.assertEqual(merged["cookingPlans"][0]["name"], "Клиент")
        self.assertEqual(merged["cookingPlans"][0]["updatedAt"], 300)

    def test_create_record_null_ingredients_becomes_list(self):
        app = {}
        result = jarvis.create_record_generic(
            app, "cookingPlans", {"name": "От модели", "ingredients": None}
        )
        self.assertTrue(result.get("ok"))
        row = app["cookingPlans"][0]
        self.assertIsInstance(row["ingredients"], list)
        self.assertEqual(row["ingredients"], [])
        jarvis.save_app_data(app)
        loaded = jarvis.load_app_data()
        self.assertEqual(loaded["cookingPlans"][0]["ingredients"], [])

    def test_normalize_repairs_missing_ingredients(self):
        fixed = jarvis._normalize_cooking_plan({"id": "x", "name": "Битый"})
        self.assertEqual(fixed["ingredients"], [])
        fixed_null = jarvis._normalize_cooking_plan(
            {"id": "y", "name": "Null", "ingredients": None}
        )
        self.assertEqual(fixed_null["ingredients"], [])

    def test_add_ingredient_on_plan_with_null_ingredients(self):
        app = {
            "cookingPlans": [
                {"id": "cp1", "name": "План", "ingredients": None, "updatedAt": 1}
            ]
        }
        result = jarvis.cooking_plan_add_ingredient(app, "cp1", {"name": "Рис"})
        self.assertTrue(result.get("ok"))
        self.assertIsInstance(app["cookingPlans"][0]["ingredients"], list)
        self.assertEqual(app["cookingPlans"][0]["ingredients"][0]["name"], "Рис")


if __name__ == "__main__":
    unittest.main()
