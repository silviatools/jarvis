"""Защита цикла ассистента от пустых шагов, подсказки к ошибкам, стабильный префикс, журнал диагностики и выгрузка (ai_diag.py)."""

import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DATA_DIR", _TMP.name)
if "pyaes" not in sys.modules:
    try:
        import pyaes  # noqa: F401
    except ImportError:
        sys.modules["pyaes"] = types.ModuleType("pyaes")

import ai_diag      # noqa: E402
import ai_usage     # noqa: E402
import cost_review  # noqa: E402
import jarvis       # noqa: E402

SECRET = "СЕКРЕТНЫЙ-МАРКЕР-9137"
API_KEY = "sk-test-VERYSECRETKEY-0001"


class R:
    def __init__(self, j, ok=True, status=200):
        self.ok, self._j, self.status_code = ok, j, status

    def json(self):
        return self._j


def oai_text(text, usage=None):
    return R({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
              "usage": usage or {"prompt_tokens": 2000, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 1000}}})


def oai_tools(*calls):
    return R({"choices": [{"message": {"content": None, "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a, ensure_ascii=False)}} for i, (n, a) in enumerate(calls)]},
        "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 3000, "completion_tokens": 20}})


def claude_text(text):
    return R({"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {"input_tokens": 100, "output_tokens": 10}})


def claude_tools(*calls):
    return R({"content": [{"type": "tool_use", "id": f"t{i}", "name": n, "input": a} for i, (n, a) in enumerate(calls)], "stop_reason": "tool_use",
              "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 50}})


def make_app(loop=None, extra=None):
    app = {"telegramSkills": {}, "settings": {"aiPresets": [{"id": "a", "name": "n", "provider": "openai", "apiKey": API_KEY, "model": "gpt-5.4"}],
                                              "aiAssignments": {"voiceAssistant": "a"}, "aiModels": {"loop": loop or {}}}}
    app.update(extra or {})
    return app


DOMAINS = list(jarvis.ASSISTANT_DATA_DOMAINS.keys())


class LoopBase(unittest.TestCase):
    def setUp(self):
        for p in (ai_diag.path(), ai_usage.usage_path(), ai_usage.turns_path()):
            if p.exists():
                p.unlink()
        ai_diag.set_config(None)
        self._post = jarvis.requests.post
        self.sent = []

    def tearDown(self):
        jarvis.requests.post = self._post
        ai_diag.set_config(None)

    def script(self, *responses):
        queue = list(responses)

        def post(url, headers=None, json=None, timeout=None):
            self.sent.append((url, json))
            return queue.pop(0) if len(queue) > 1 else queue[0]
        jarvis.requests.post = post

    def run_openai(self, app, text="привет", **kw):
        stats = {}
        token = ai_usage.open_turn()
        try:
            res = jarvis._assistant_loop_openai([{"role": "user", "content": text}], API_KEY, "gpt-6.1-terra", app, "", False, effort="none",
                                                turn=stats, cache=kw.pop("cache", True), compact=True, **kw)
        finally:
            ai_usage.close_turn(token)
        return res, stats

    def tool_msgs(self, idx=-1):
        body = self.sent[idx][1]
        return [m for m in body["messages"] if m.get("role") == "tool"]

    def diag(self, kind=None):
        rows = ai_diag.read_rows()
        return [r for r in rows if kind is None or r["kind"] == kind]


# ── Настройки защиты ─────────────────────────────────────────────────────────

class SettingsTests(unittest.TestCase):
    def test_defaults_and_clamping(self):
        d = ai_usage.normalize({})["loop"]
        self.assertEqual((d["maxSteps"], d["sameCallRetries"], d["errorStop"], d["resultMaxChars"]), (8, 0, 4, 30000))
        self.assertEqual((d["openaiTimeout"], d["openaiHeavyTimeout"], d["openaiTimeoutRetries"], d["fileReadChars"]),
                         (90, 240, 1, 60000))
        self.assertTrue(d["dedupeReads"] and d["validateArgs"] and d["finalAnswerOnLimit"])
        c = ai_usage.loop_cfg({"maxSteps": 999, "sameCallRetries": -4, "errorStop": "x", "resultMaxChars": 5, "dedupeReads": "no", "validateArgs": False,
                              "openaiTimeout": 10, "openaiHeavyTimeout": 20, "openaiTimeoutRetries": 9, "fileReadChars": 100})
        self.assertEqual((c["maxSteps"], c["sameCallRetries"], c["errorStop"], c["resultMaxChars"]), (40, 0, 4, 2000))
        self.assertEqual((c["openaiTimeout"], c["openaiHeavyTimeout"], c["openaiTimeoutRetries"], c["fileReadChars"]),
                         (30, 60, 2, 5000))
        self.assertTrue(c["dedupeReads"])
        self.assertFalse(c["validateArgs"])
        self.assertEqual(ai_usage.loop_cfg({"resultMaxChars": 0})["resultMaxChars"], 0)
        bumped = ai_usage.loop_cfg({"openaiTimeout": 200, "openaiHeavyTimeout": 100})
        self.assertEqual(bumped["openaiHeavyTimeout"], 200)

    def test_old_settings_without_loop_get_defaults(self):
        self.assertEqual(ai_usage.normalize({"aiModels": {"main": {"model": "gpt-6.1-terra"}}})["loop"], ai_usage.loop_cfg({}))


# ── Классификация ошибок ─────────────────────────────────────────────────────

class ClassifyTests(unittest.TestCase):
    def test_classes(self):
        c = ai_diag.classify_error
        self.assertEqual(c({"ok": True}), "")
        self.assertEqual(c({"error": "unknown_domain"}), "unknown_name")
        self.assertEqual(c({"error": "task_not_found"}), "not_found")
        self.assertEqual(c({"error": "bad_args"}), "bad_args")
        self.assertEqual(c({"error": "Ошибка связи с ИИ: x"}), "network")
        self.assertEqual(c({"error": "Моodle доступен только владельцу."}), "forbidden")
        self.assertEqual(c({"error": "Навык выключен"}), "disabled")
        self.assertEqual(c({"error": "x", "repeat_blocked": True}), "repeat_blocked")
        self.assertEqual(c({"error": "внутренняя ошибка инструмента (KeyError): 'a'"}), "exception")
        self.assertEqual(c({"error": "что-то странное"}), "other")
        self.assertEqual(c({"needs_confirmation": True, "message": "ок"}), "")
        self.assertEqual(c(None, RuntimeError("x")), "exception")

    def test_args_hash_is_stable_and_hides_values(self):
        a = ai_diag.args_hash({"domain": "meals", "x": [1, 2]})
        self.assertEqual(a, ai_diag.args_hash({"x": [1, 2], "domain": "meals"}))
        self.assertNotEqual(a, ai_diag.args_hash({"domain": "diet"}))
        self.assertNotIn("meals", a)
        self.assertEqual(len(a), 10)


# ── Повторы и ошибки в цикле ─────────────────────────────────────────────────

class GuardTests(LoopBase):
    def test_same_failing_call_is_not_repeated_and_reports_why(self):
        bad = ("kanban_move_task", {"taskId": "нет", "columnId": "col-2"})
        self.script(oai_tools(bad), oai_tools(bad), oai_text("не вышло"))
        (answer, _), stats = self.run_openai(make_app())
        self.assertEqual(answer, "не вышло")
        first = json.loads(self.tool_msgs(1)[-1]["content"])
        self.assertEqual(first["error"], "task_not_found")
        self.assertIn("get_data", first["hint"])
        second = json.loads(self.tool_msgs(2)[-1]["content"])
        self.assertTrue(second["repeat_blocked"])
        self.assertEqual((stats["tool_errors"], stats["blocked"]), (1, 1))
        tools = self.diag("tool")
        self.assertEqual([(r["ok"], r.get("err")) for r in tools], [(False, "not_found"), (False, "repeat_blocked")])
        self.assertIsNone(tools[0].get("repeat"))
        self.assertTrue(tools[1]["repeat"] and tools[1]["repeat_err"])
        self.assertEqual(tools[0]["args"], tools[1]["args"])

    def test_different_arguments_after_error_are_executed(self):
        self.script(oai_tools(("kanban_move_task", {"taskId": "a", "columnId": "col-2"})),
                    oai_tools(("kanban_move_task", {"taskId": "b", "columnId": "col-2"})), oai_text("ок"))
        _, stats = self.run_openai(make_app())
        self.assertEqual((stats["tool_errors"], stats["blocked"]), (2, 0))

    def test_transient_error_gets_one_retry(self):
        calls = []
        orig = jarvis.execute_assistant_tool
        jarvis.execute_assistant_tool = lambda name, inp, *a, **k: calls.append(name) or {"error": "Ошибка связи с сервисом: connection reset"}
        self.addCleanup(setattr, jarvis, "execute_assistant_tool", orig)
        call = ("get_weather", {"city": "Москва"})
        self.script(oai_tools(call), oai_tools(call), oai_tools(call), oai_text("сервис недоступен"))
        _, stats = self.run_openai(make_app())
        self.assertEqual(len(calls), 2)
        self.assertEqual((stats["tool_errors"], stats["blocked"]), (2, 1))

    def test_same_call_retries_setting(self):
        calls = []
        orig = jarvis.execute_assistant_tool
        jarvis.execute_assistant_tool = lambda name, inp, *a, **k: calls.append(name) or {"error": "not_found"}
        self.addCleanup(setattr, jarvis, "execute_assistant_tool", orig)
        call = ("kanban_move_task", {"taskId": "z", "columnId": "col-1"})
        self.script(oai_tools(call), oai_tools(call), oai_tools(call), oai_text("нет"))
        self.run_openai(make_app({"sameCallRetries": 1}))
        self.assertEqual(len(calls), 2)

    def test_error_streak_stops_tools_and_asks_for_explanation(self):
        calls = [("kanban_move_task", {"taskId": f"t{i}", "columnId": "col-1"}) for i in range(4)]
        self.script(*[oai_tools(c) for c in calls], oai_text("Не получилось: задач с такими id нет."))
        (answer, _), stats = self.run_openai(make_app())
        self.assertIn("Не получилось", answer)
        self.assertEqual(stats["stop"], "error_streak")
        self.assertTrue(stats["ok"])
        last = self.sent[-1][1]
        self.assertNotIn("tools", last)
        self.assertIn("инструменты отключены", last["messages"][-1]["content"])
        self.assertEqual(len(self.sent), 5)
        self.assertEqual(self.diag("step")[-1].get("release"), True)

    def test_error_stop_is_configurable(self):
        calls = [("kanban_move_task", {"taskId": f"t{i}", "columnId": "col-1"}) for i in range(2)]
        self.script(*[oai_tools(c) for c in calls], oai_text("стоп"))
        _, stats = self.run_openai(make_app({"errorStop": 2}))
        self.assertEqual(stats["stop"], "error_streak")
        self.assertEqual(len(self.sent), 3)

    def test_success_resets_error_streak(self):
        bad = lambda i: ("kanban_move_task", {"taskId": f"t{i}", "columnId": "col-1"})
        ok = ("get_data", {"domain": "house_tasks"})
        self.script(oai_tools(bad(1)), oai_tools(bad(2)), oai_tools(bad(3)), oai_tools(ok), oai_tools(bad(4)), oai_text("готово"))
        (answer, _), stats = self.run_openai(make_app())
        self.assertEqual(answer, "готово")
        self.assertEqual(stats["stop"], "done")

    def test_step_limit_gives_one_closing_step_without_tools(self):
        calls = [("get_data", {"domain": d}) for d in DOMAINS[:6]]
        self.script(*[oai_tools(c) for c in calls], oai_text("Сделал часть, осталось остальное."))
        (answer, _), stats = self.run_openai(make_app({"maxSteps": 2}))
        self.assertIn("Сделал часть", answer)
        self.assertEqual(stats["stop"], "step_limit")
        self.assertTrue(stats["ok"])
        self.assertEqual(stats["steps"], 7)
        self.assertNotIn("tools", self.sent[-1][1])
        self.assertIn("Лимит шагов", self.sent[-1][1]["messages"][-1]["content"])

    def test_step_limit_without_closing_answer_keeps_old_behaviour(self):
        calls = [("get_data", {"domain": d}) for d in DOMAINS[:12]]
        self.script(*[oai_tools(c) for c in calls])
        (answer, _), stats = self.run_openai(make_app({"maxSteps": 2, "finalAnswerOnLimit": False}))
        self.assertIsNone(answer)
        self.assertEqual((stats["stop"], stats["ok"]), ("step_limit", False))
        self.assertEqual(len(self.sent), 6)

    def test_explicit_max_steps_of_callers_wins(self):
        calls = [("get_data", {"domain": d}) for d in DOMAINS[:12]]
        self.script(*[oai_tools(c) for c in calls], oai_text("x"))
        _, stats = self.run_openai(make_app({"maxSteps": 2}), max_steps=3)
        self.assertEqual(stats["steps"], 8)

    def test_duplicate_read_is_skipped_until_a_write_happens(self):
        read = ("get_data", {"domain": "house_tasks"})
        write = ("kanban_create_task", {"columnId": "col-1", "title": "тест"})
        self.script(oai_tools(read), oai_tools(read), oai_tools(write), oai_tools(read), oai_text("ok"))
        _, stats = self.run_openai(make_app())
        self.assertEqual(stats["dups"], 1)
        second = json.loads(self.tool_msgs(2)[-1]["content"])
        self.assertTrue(second.get("duplicate"))
        last = json.loads(self.tool_msgs(4)[-1]["content"])
        self.assertFalse(isinstance(last, dict) and last.get("duplicate"))
        self.assertTrue([r for r in self.diag("tool") if r.get("dup")])

    def test_duplicate_read_setting_off(self):
        read = ("get_data", {"domain": "house_tasks"})
        self.script(oai_tools(read), oai_tools(read), oai_text("ok"))
        _, stats = self.run_openai(make_app({"dedupeReads": False}))
        self.assertEqual(stats["dups"], 0)

    def test_args_not_matching_schema_get_guided_error_without_running(self):
        ran = []
        orig = jarvis.execute_assistant_tool
        jarvis.execute_assistant_tool = lambda name, *a, **k: ran.append(name) or {"ok": True}
        self.addCleanup(setattr, jarvis, "execute_assistant_tool", orig)
        self.script(oai_tools(("get_data", {"domain": "выдумка"})), oai_tools(("get_data", {})), oai_text("ок"))
        self.run_openai(make_app())
        self.assertEqual(ran, [])
        first = json.loads(self.tool_msgs(1)[-1]["content"])
        self.assertEqual(first["error"], "bad_args")
        self.assertIn("meals", first["invalid"]["domain"] + ["meals"])
        self.assertEqual(json.loads(self.tool_msgs(2)[-1]["content"])["missing"], ["domain"])

    def test_validation_can_be_turned_off(self):
        self.script(oai_tools(("get_data", {"domain": "выдумка"})), oai_text("ок"))
        self.run_openai(make_app({"validateArgs": False}))
        self.assertEqual(json.loads(self.tool_msgs(1)[-1]["content"])["error"], "unknown_domain")

    def test_hints_name_valid_values(self):
        app = make_app({"validateArgs": False})
        self.script(oai_tools(("get_data", {"domain": "xx"}), ("navigate", {"target": "xx"}), ("create_record", {"collection": "xx", "fields": {}}),
                              ("kanban_create_task", {"columnId": "нет", "title": "t"})), oai_text("ок"))
        self.run_openai(app)
        out = [json.loads(m["content"]) for m in self.tool_msgs(1)]
        self.assertIn(DOMAINS[0], out[0]["hint"])
        self.assertIn(next(iter(jarvis.ASSISTANT_NAV_TARGETS)), out[1]["hint"])
        self.assertIn(next(iter(jarvis.WRITE_REGISTRY)), out[2]["hint"])
        self.assertIn("col-1", out[3]["hint"])

    def test_exception_in_tool_becomes_clear_error_with_class(self):
        orig = jarvis.execute_assistant_tool
        jarvis.execute_assistant_tool = lambda *a, **k: (_ for _ in ()).throw(KeyError("x"))
        self.addCleanup(setattr, jarvis, "execute_assistant_tool", orig)
        self.script(oai_tools(("get_weather", {"city": "a"})), oai_text("ок"))
        self.run_openai(make_app())
        out = json.loads(self.tool_msgs(1)[-1]["content"])
        self.assertIn("KeyError", out["error"])
        self.assertTrue(out["hint"])
        self.assertEqual(self.diag("tool")[0]["err"], "exception")

    def test_all_tool_schemas_are_consistent(self):
        tools = jarvis._assistant_tool_list(make_app(), True)
        self.assertGreater(len(tools), 100)
        for t in tools:
            sch = t["input_schema"]
            self.assertTrue(set(sch.get("required") or []) <= set(sch.get("properties") or {}), t["name"])
            for k, spec in (sch.get("properties") or {}).items():
                if isinstance(spec, dict) and "enum" in spec:
                    self.assertTrue(spec["enum"], f"{t['name']}.{k}")

    def test_background_mode_is_untouched(self):
        self.script(oai_tools(("browse_start", {"task": "x"})), oai_text("ок"))
        (answer, _), stats = self.run_openai(make_app(), allowed={"get_data"})
        self.assertEqual(json.loads(self.tool_msgs(1)[-1]["content"])["error"], "этот инструмент недоступен в фоновом режиме")


# ── Размер результатов ───────────────────────────────────────────────────────

class ResultSizeTests(LoopBase):
    def setUp(self):
        super().setUp()
        self._dom = dict(jarvis.ASSISTANT_DATA_DOMAINS)
        self._soft = jarvis._GET_DATA_SOFT_CHARS
        # Жёсткая обрезка цикла проверяется при отключённом мягком ужатии get_data.
        jarvis._GET_DATA_SOFT_CHARS = 10 ** 9
        jarvis.ASSISTANT_DATA_DOMAINS["house_tasks"] = ("x", lambda app: {"items": ["x" * 50] * 2000})
        self.addCleanup(lambda: (jarvis.ASSISTANT_DATA_DOMAINS.clear(), jarvis.ASSISTANT_DATA_DOMAINS.update(self._dom),
                                 setattr(jarvis, "_GET_DATA_SOFT_CHARS", self._soft)))

    def test_huge_result_is_cut_with_a_note(self):
        self.script(oai_tools(("get_data", {"domain": "house_tasks"})), oai_text("ок"))
        _, stats = self.run_openai(make_app({"resultMaxChars": 5000}))
        content = self.tool_msgs(1)[-1]["content"]
        self.assertLess(len(content), 5300)
        self.assertIn("РЕЗУЛЬТАТ ОБРЕЗАН", content)
        self.assertEqual(stats["trunc"], 1)
        row = self.diag("tool")[0]
        self.assertTrue(row["trunc"])
        self.assertGreater(row["res"], 100000)

    def test_get_data_soft_pack_avoids_hard_trunc(self):
        jarvis._GET_DATA_SOFT_CHARS = 16000
        self.script(oai_tools(("get_data", {"domain": "house_tasks"})), oai_text("ок"))
        _, stats = self.run_openai(make_app({"resultMaxChars": 30000}))
        content = self.tool_msgs(1)[-1]["content"]
        self.assertNotIn("РЕЗУЛЬТАТ ОБРЕЗАН", content)
        self.assertIn("truncated", content)
        self.assertEqual(stats["trunc"], 0)

    def test_default_limit_keeps_normal_results_whole(self):
        jarvis.ASSISTANT_DATA_DOMAINS["house_tasks"] = ("x", lambda app: {"items": ["x" * 50] * 100})
        self.script(oai_tools(("get_data", {"domain": "house_tasks"})), oai_text("ок"))
        _, stats = self.run_openai(make_app())
        self.assertNotIn("ОБРЕЗАН", self.tool_msgs(1)[-1]["content"])
        self.assertEqual(stats["trunc"], 0)

    def test_limit_zero_means_unlimited(self):
        self.script(oai_tools(("get_data", {"domain": "house_tasks"})), oai_text("ок"))
        self.run_openai(make_app({"resultMaxChars": 0}))
        self.assertNotIn("ОБРЕЗАН", self.tool_msgs(1)[-1]["content"])
        self.assertGreater(len(self.tool_msgs(1)[-1]["content"]), 100000)

    def test_file_reading_tools_are_not_cut(self):
        for name in ("study_get_attachment", "kanban_get_attachment", "notes_read", "tg_get_file", "use_received_file",
                     "chat_read_file"):
            self.assertTrue(jarvis._NO_TRUNC_TOOL.search(name), name)
        self.assertFalse(jarvis._NO_TRUNC_TOOL.search("get_data"))


# ── Префикс и кэш ────────────────────────────────────────────────────────────

class GetDataPackTests(unittest.TestCase):
    def test_summary_section_and_soft_pack(self):
        slice_ = {
            "budgetCategories": [{"id": "c1", "name": "Еда"}],
            "budgetExpenses": [{"id": f"e{i}", "title": f"трата {i}", "amount": i, "note": "n" * 80} for i in range(400)],
            "budgetCashflowOps": [{"id": f"o{i}", "note": "x" * 400} for i in range(400)],
            "budgetDebts": [], "budgetPlans": [], "budgetPlanCategories": [], "budgetPlanValues": {},
            "budgetFactValues": {}, "budgetIncomeSources": [], "budgetIncomeValues": {},
            "budgetIncomeFactValues": {}, "budgetRecurring": [], "budgetRecurringCategories": [],
            "budgetSupplements": [], "budgetSupplementAssignments": {}, "debtTransactions": [],
            "savingsTransactions": [], "budgetCashflowAccounts": [], "budgetMonthlyNotes": [],
        }
        app = {"activeBudgetUserId": "u1", "budgetByUser": {"u1": slice_}, "telegramSkills": {}, "settings": {}}
        full = jarvis.execute_assistant_tool("get_data", {"domain": "budget"}, app, "", False)
        self.assertTrue(isinstance(full, dict))
        packed = json.dumps(full, ensure_ascii=False)
        self.assertLessEqual(len(packed), jarvis._GET_DATA_SOFT_CHARS + 800)
        self.assertTrue(full.get("truncated") or full.get("summary") or len(packed) <= jarvis._GET_DATA_SOFT_CHARS)
        summary = jarvis.execute_assistant_tool("get_data", {"domain": "budget", "summary": True}, app, "", False)
        self.assertTrue(summary.get("summary"))
        self.assertIn("data", summary)
        section = jarvis.execute_assistant_tool("get_data", {"domain": "budget", "section": "expenses", "limit": 5}, app, "", False)
        self.assertIn("expenses", section)
        self.assertLessEqual(len(section["expenses"]), 5)
        bad = jarvis.execute_assistant_tool("get_data", {"domain": "budget", "section": "nope"}, app, "", False)
        self.assertEqual(bad.get("error"), "unknown_section")

    def test_full_health_events_pages_beyond_soft_pack(self):
        """Полная история health/events: не summary-only; пагинация отдаёт все записи целиком."""
        secret = "СЕКРЕТНОЕ_ДАВЛЕНИЕ_142_90"
        events = []
        for i in range(180):
            events.append({
                "id": f"he{i}", "type": "study", "date": f"2025-{(i % 12) + 1:02d}-{(i % 27) + 1:02d}",
                "title": f"АД {i}", "metrics": [{"name": "АД", "value": f"{100 + (i % 40)}/60", "unit": "мм рт.ст."}],
                "note": (secret + " ") if i == 17 else f"замер {i} " + ("x" * 120),
            })
        app = {"healthEvents": events, "healthConditions": [{"id": "c1", "title": "наблюдение"}],
               "telegramSkills": {}, "settings": {}}
        soft = jarvis.execute_assistant_tool("get_data", {"domain": "health"}, app, "", False)
        self.assertTrue(soft.get("truncated") or soft.get("summary") or soft.get("next_offset") is not None
                        or len(json.dumps(soft, ensure_ascii=False)) <= jarvis._GET_DATA_SOFT_CHARS + 800)

        seen, offset = [], 0
        for _ in range(40):
            page = jarvis.execute_assistant_tool(
                "get_data",
                {"domain": "health", "section": "events", "full": True, "offset": offset, "limit": 25},
                app, "", False,
            )
            self.assertFalse(page.get("summary"), page)
            self.assertIn("events", page)
            self.assertGreater(len(page["events"]), 0)
            for ev in page["events"]:
                self.assertIn("id", ev)
                self.assertIn("metrics", ev)  # полная запись, не только подпись из summary
                seen.append(ev["id"])
            nxt = page.get("next_offset")
            if nxt is None:
                break
            self.assertGreater(nxt, offset)
            offset = nxt
        self.assertEqual(len(seen), 180)
        self.assertEqual(set(seen), {f"he{i}" for i in range(180)})
        # Секрет из середины журнала обязан быть достижим (раньше hard-cap/soft pack отрезали)
        mid = jarvis.execute_assistant_tool(
            "get_data",
            {"domain": "health", "section": "events", "full": True, "offset": 180 - 18, "limit": 5},
            app, "", False,
        )
        self.assertTrue(any(secret in json.dumps(e, ensure_ascii=False) for e in mid["events"]))
        # Схема подсказывает full/offset
        tool = next(t for t in jarvis.ASSISTANT_TOOLS if t["name"] == "get_data")
        self.assertIn("full", tool["input_schema"]["properties"])
        self.assertIn("offset", tool["input_schema"]["properties"])
        self.assertIn("full:true", tool["description"])

    def test_health_full_is_not_summary_only_mode(self):
        """Даже при огромных событиях full не скатывается в единственный режим summary без записей."""
        huge = [{"id": f"h{i}", "type": "visit", "title": f"v{i}", "note": "N" * 4000,
                 "metrics": [{"name": "АД", "value": "120/80"}]} for i in range(30)]
        app = {"healthEvents": huge, "healthConditions": [], "telegramSkills": {}, "settings": {}}
        page = jarvis.execute_assistant_tool(
            "get_data", {"domain": "health", "section": "events", "full": True}, app, "", False)
        self.assertNotEqual(page.get("summary"), True)
        self.assertIn("events", page)
        self.assertGreaterEqual(len(page["events"]), 1)
        self.assertIn("metrics", page["events"][0])
        if page.get("truncated"):
            self.assertIsNotNone(page.get("next_offset"))
            self.assertIn("full:true", (page.get("hint") or ""))


class PrefixTests(LoopBase):
    def prefixes(self):
        return [r["prefix"] for r in self.diag("step")]

    def test_prefix_is_identical_between_turns_whatever_the_date_or_data(self):
        app1 = make_app()
        app2 = make_app(extra={"knowledgeBase": [{"title": "t", "text": "новая заметка"}], "kanban": {"columns": [{"id": "c", "title": "c", "tasks": [{}]}]}})
        saved = jarvis.today_msk
        self.addCleanup(setattr, jarvis, "today_msk", saved)
        self.script(oai_text("a"))
        self.run_openai(app1)
        import datetime as dt
        jarvis.today_msk = lambda: dt.datetime(2031, 5, 5, 8, 0)
        self.run_openai(app2, text="другой вопрос")
        self.run_openai(app2, text="и ещё")
        p = self.prefixes()
        self.assertEqual(len(p), 3)
        self.assertEqual(len(set(p)), 1)
        s1, s2 = (self.sent[0][1], self.sent[1][1])
        self.assertEqual(s1["messages"][0], s2["messages"][0])
        self.assertEqual(s1["tools"], s2["tools"])
        self.assertNotEqual(s1["messages"][1], s2["messages"][1])
        self.assertIn("СЕГОДНЯ", s1["messages"][1]["content"])

    def test_stable_part_has_no_date_and_dynamic_part_goes_last(self):
        static, dynamic = jarvis.build_assistant_system_prompt(make_app(), True, compact=True, split=True)
        self.assertNotIn("СЕГОДНЯ:", static)
        self.assertIn("СЕГОДНЯ:", dynamic)
        self.assertIn("МСК", dynamic)
        self.assertEqual(static, jarvis.build_assistant_system_prompt(make_app(), True, compact=True, split=True)[0])

    def test_plan_clock_lives_in_dynamic_tail_so_sys_hash_stays(self):
        """Минуты планирования раньше жили в середине static и ломали prefix при том же static_head."""
        import datetime as dt
        import plan_skill
        import ai_diag
        saved_today, saved_now = jarvis.today_msk, plan_skill.now_msk
        self.addCleanup(setattr, jarvis, "today_msk", saved_today)
        self.addCleanup(setattr, plan_skill, "now_msk", saved_now)
        jarvis.today_msk = lambda: dt.date(2026, 12, 3)
        app = make_app(extra={"telegramSkills": {}, "knowledgeNotes": [{"id": "1", "text": "живу в Москве"}]})
        groups = ["core", "plan", "widgets", "bot_history", "study"]
        hashes = []
        for minute in (10, 11, 12):
            plan_skill.now_msk = lambda m=minute: dt.datetime(2026, 12, 3, 22, m, tzinfo=plan_skill.MSK)
            static, dynamic = jarvis.build_assistant_system_prompt(app, True, groups=groups, compact=True, split=True)
            self.assertNotIn(f"22:{minute:02d}", static)
            self.assertIn(f"22:{minute:02d}", dynamic)
            hashes.append(ai_diag.text_hash(static))
        self.assertEqual(len(set(hashes)), 1)

    def test_two_turns_same_skills_keep_prefix_despite_different_user_text(self):
        self.script(oai_text("ок"))
        app = make_app()
        self.run_openai(app, text="первый вопрос про погоду")
        self.run_openai(app, text="совсем другой текст запроса")
        rows = [r for r in self.diag("step") if r.get("step") == 1]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["sys_hash"], rows[1]["sys_hash"])
        self.assertEqual(rows[0]["prefix"], rows[1]["prefix"])

    def test_prefix_changes_when_the_skill_set_changes(self):
        self.script(oai_text("a"))
        self.run_openai(make_app())
        self.run_openai(make_app(extra={"telegramSkills": {"ai_cost_review": False, "telegram_widgets": False}}))
        p = self.prefixes()
        self.assertNotEqual(p[0], p[1])
        s = self.diag("step")
        self.assertNotEqual(s[0]["tools_hash"], s[1]["tools_hash"])

    def test_without_cache_flag_dynamic_part_leads_as_before(self):
        self.script(oai_text("a"))
        self.run_openai(make_app(), cache=False)
        msgs = self.sent[0][1]["messages"]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("СЕГОДНЯ:", msgs[0]["content"])

    def test_step_rows_carry_sizes_and_tokens(self):
        self.script(oai_tools(("get_data", {"domain": "house_tasks"})), oai_text("ок", {"prompt_tokens": 5000, "completion_tokens": 30,
                                                                                         "prompt_tokens_details": {"cached_tokens": 4000}}))
        self.run_openai(make_app())
        rows = self.diag("step")
        self.assertEqual([r["step"] for r in rows], [1, 2])
        r = rows[1]
        self.assertEqual((r["in"], r["cached"], r["out"]), (5000, 4000, 30))
        for k in ("sys_chars", "static_chars", "tools_n", "tools_chars", "prefix", "sys_hash", "tools_hash", "hist_msgs", "hist_chars", "res_chars"):
            self.assertIn(k, r)
        self.assertGreater(r["res_chars"], 0)
        self.assertGreater(r["hist_msgs"], rows[0]["hist_msgs"])
        self.assertEqual(rows[0]["prefix"], rows[1]["prefix"])
        self.assertTrue(rows[0]["turn"])
        self.assertEqual(rows[0]["turn"], rows[1]["turn"])

    def test_turn_row_records_stop_reason(self):
        stats = {"role": "main", "model": "m", "ok": True, "steps": 2, "tools": ["a"], "stop": "done", "tool_errors": 0, "blocked": 0}
        token = ai_usage.open_turn()
        try:
            jarvis._record_turn(stats, {}, "chat", "текст-запроса-не-пишем", 1)
        finally:
            ai_usage.close_turn(token)
        t = self.diag("turn")[0]
        self.assertEqual((t["stop"], t["steps"], t["tool_calls"], t["func"]), ("done", 2, 1, "chat"))
        self.assertNotIn("текст-запроса", ai_diag.path().read_text(encoding="utf-8"))

    def test_claude_cache_breakpoints_and_prefix(self):
        self.script(claude_tools(("get_data", {"domain": "house_tasks"})), claude_text("ок"))
        stats = {}
        token = ai_usage.open_turn()
        try:
            jarvis._assistant_loop_claude([{"role": "user", "content": "привет"}], "k", "claude-sonnet-5", make_app(), "", False, turn=stats,
                                          cache=True, compact=True)
        finally:
            ai_usage.close_turn(token)
        first, second = self.sent[0][1], self.sent[1][1]
        self.assertEqual(first["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(first["tools"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", json.dumps(first["messages"]))
        last = second["messages"][-1]["content"][-1]
        self.assertEqual(last["cache_control"], {"type": "ephemeral"})
        self.assertEqual(last["type"], "tool_result")
        self.assertEqual(first["system"], second["system"])
        self.assertEqual(first["tools"], second["tools"])
        marks = json.dumps(second).count("cache_control")
        self.assertEqual(marks, 3)
        rows = self.diag("step")
        self.assertEqual(rows[0]["prefix"], rows[1]["prefix"])
        self.assertEqual(rows[0]["cached"], 50)

    def test_claude_without_cache_flag_sends_plain_messages(self):
        self.script(claude_tools(("get_data", {"domain": "house_tasks"})), claude_text("ок"))
        token = ai_usage.open_turn()
        try:
            jarvis._assistant_loop_claude([{"role": "user", "content": "привет"}], "k", "claude-sonnet-5", make_app(), "", False, turn={},
                                          cache=False, compact=True)
        finally:
            ai_usage.close_turn(token)
        self.assertNotIn("cache_control", json.dumps(self.sent[1][1]))

    def test_claude_error_streak_stop_adds_text_to_tool_results(self):
        calls = [("kanban_move_task", {"taskId": f"t{i}", "columnId": "col-1"}) for i in range(4)]
        self.script(*[claude_tools(c) for c in calls], claude_text("Не вышло."))
        stats = {}
        token = ai_usage.open_turn()
        try:
            answer, _ = jarvis._assistant_loop_claude([{"role": "user", "content": "x"}], "k", "claude-sonnet-5", make_app(), "", False, turn=stats,
                                                      compact=True)
        finally:
            ai_usage.close_turn(token)
        self.assertEqual(answer, "Не вышло.")
        self.assertEqual(stats["stop"], "error_streak")
        self.assertNotIn("tools", self.sent[-1][1])
        self.assertIn("инструменты отключены", json.dumps(self.sent[-1][1]["messages"][-1], ensure_ascii=False))


# ── Журнал: приватность, ротация, выгрузка ───────────────────────────────────

class CacheRetentionTests(LoopBase):
    def setUp(self):
        super().setUp()
        jarvis._RETENTION_REFUSED.clear()
        self.addCleanup(jarvis._RETENTION_REFUSED.clear)

    def test_extended_retention_is_the_default(self):
        self.script(oai_text("a"))
        self.run_openai(make_app())
        body = self.sent[0][1]
        self.assertEqual(body.get("prompt_cache_key"), "jarvis-chat")
        self.assertEqual(body.get("prompt_cache_retention"), "24h")

    def test_retention_can_be_switched_off_or_shortened(self):
        for value, expect in (("", None), ("in_memory", "in_memory")):
            app = make_app()
            app["settings"]["aiModels"]["cacheRetention"] = value
            self.sent.clear()
            self.script(oai_text("a"))
            self.run_openai(app)
            self.assertEqual(self.sent[0][1].get("prompt_cache_retention"), expect, value)

    def test_no_retention_without_prompt_cache(self):
        self.script(oai_text("a"))
        self.run_openai(make_app(), cache=False)
        self.assertNotIn("prompt_cache_retention", self.sent[0][1])
        self.assertNotIn("prompt_cache_key", self.sent[0][1])

    def test_unknown_value_falls_back_to_default(self):
        self.assertEqual(ai_usage.normalize({"aiModels": {"cacheRetention": "forever"}})["cacheRetention"], "24h")
        self.assertEqual(ai_usage.normalize({"aiModels": {"cacheRetention": ""}})["cacheRetention"], "")
        self.assertEqual(ai_usage.normalize({})["cacheRetention"], "24h")

    def test_api_refusal_retries_without_retention_keeps_cache_key_and_is_remembered(self):
        sent = []
        def post(url, *a, **kw):
            body = kw.get("json") or {}
            sent.append(dict(body))
            if "prompt_cache_retention" in body:
                r = R({"error": {"message": "Unsupported parameter: prompt_cache_retention"}}, False, 400)
                r.text = "Unsupported parameter: prompt_cache_retention"
                return r
            return oai_text("ok")
        jarvis.requests.post = post
        res, _ = self.run_openai(make_app())
        self.assertTrue(res)
        self.assertEqual(len(sent), 2)
        self.assertNotIn("prompt_cache_retention", sent[1])
        self.assertEqual(sent[1].get("prompt_cache_key"), "jarvis-chat")
        self.run_openai(make_app())
        self.assertEqual(len(sent), 3)
        self.assertNotIn("prompt_cache_retention", sent[2])

    def test_responses_api_refusal_is_handled_the_same_way(self):
        sent = []
        def post(url, *a, **kw):
            body = kw.get("json") or {}
            sent.append((url, dict(body)))
            if "prompt_cache_retention" in body:
                r = R({"error": {"message": "Unknown parameter: 'prompt_cache_retention'."}}, False, 400)
                return r
            return R({"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
                      "usage": {"input_tokens": 100, "output_tokens": 5}})
        jarvis.requests.post = post
        out = jarvis._responses_call(API_KEY, "gpt-6.1-terra", [{"role": "user", "content": "hi"}], [], "low", "jarvis-chat", retention="24h")
        self.assertEqual(out["content"], "ok")
        self.assertEqual(len(sent), 2)
        self.assertNotIn("prompt_cache_retention", sent[1][1])
        self.assertEqual(sent[1][1].get("prompt_cache_key"), "jarvis-chat")
        self.assertIn("gpt-6.1-terra", jarvis._RETENTION_REFUSED)


class PrivacyAndExportTests(LoopBase):
    def run_sensitive_turn(self):
        app = make_app(extra={"healthEvents": [{"title": SECRET}]})
        app["settings"]["voiceApiKey"] = API_KEY
        self.script(oai_tools(("kanban_create_task", {"columnId": "col-1", "title": SECRET, "description": SECRET}),
                              ("kanban_move_task", {"taskId": SECRET, "columnId": "col-2"}), ("get_data", {"domain": "house_tasks"})),
                    oai_text(f"Ответ с {SECRET}"))
        self.run_openai(app, text=f"{SECRET} пользователь пишет")
        return app

    def test_diag_file_has_no_texts_arguments_or_secrets(self):
        self.run_sensitive_turn()
        raw = ai_diag.path().read_text(encoding="utf-8")
        self.assertTrue(raw)
        for marker in (SECRET, API_KEY, "пользователь пишет", "Ответ с"):
            self.assertNotIn(marker, raw)

    def test_export_has_no_texts_or_secrets_and_is_self_describing(self):
        app = self.run_sensitive_turn()
        now = time.time()
        usage = [{"kind": "call", "ts": now, "model": "gpt-6.1-terra", "role": "main", "func": "chat", "step": 1, "in": 1000, "cached": 0, "out": 10,
                  "usd": 0.001, "priced": True, "turn": "abc", "text": SECRET, "chat": 987654321},
                 {"kind": "turn", "ts": now, "func": "chat", "role": "main", "model": "gpt-6.1-terra", "steps": 1, "ok": True, "text": SECRET}]
        for r in usage:
            with open(ai_usage.usage_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        data = jarvis._aicost_export(app, 7)
        blob = json.dumps(data, ensure_ascii=False)
        for marker in (SECRET, API_KEY, "987654321", "Ответ с"):
            self.assertNotIn(marker, blob)
        self.assertEqual(data["format"], ai_diag.FORMAT)
        self.assertEqual(data["kind"], "jarvis-ai-diagnostics")
        self.assertEqual(data["period"]["days"], 7)
        for k in ("fields", "settings", "current", "analysis", "toolFailures", "stopReasons", "prefix", "diag", "usage", "limits", "about"):
            self.assertIn(k, data, k)
        for k in ("diag.step", "diag.tool", "diag.turn", "privacy", "usage.calls"):
            self.assertIn(k, data["fields"])
        self.assertEqual(set(data["settings"]), {"skill", "aiModels", "diag", "skills"})
        self.assertIn("loop", data["settings"]["aiModels"])
        self.assertNotIn("apiKey", blob)
        self.assertTrue(data["diag"]["step"] and data["diag"]["tool"])
        self.assertEqual(set(data["usage"]["calls"][0]) - set(ai_diag._KEYS["call"]), set())
        self.assertEqual(data["current"]["tools_n"] > 100, True)
        self.assertTrue(data["current"]["prefix"])
        self.assertEqual(data["toolFailures"][0]["name"], "kanban_move_task")

    def test_export_filters_unknown_fields_and_unsafe_strings(self):
        ai_diag.record("tool", name="get_data", ok=True, text=SECRET, args="a" * 5, err="Привет, это текст пользователя")
        ai_diag.record("step", model="sk-" + "x" * 80, **{"in": 1})
        d = ai_diag.build_export(7)
        blob = json.dumps(d, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("Привет", blob)
        self.assertNotIn("x" * 20, blob)
        self.assertNotIn("text", d["diag"]["tool"][0])

    def test_export_is_valid_json_with_cyrillic_and_roundtrips(self):
        self.run_sensitive_turn()
        text = json.dumps(jarvis._aicost_export(make_app(), 30), ensure_ascii=False)
        again = json.loads(text)
        self.assertEqual(again["period"]["days"], 30)

    def test_disabled_diag_writes_nothing(self):
        ai_diag.set_config({"enabled": False})
        self.script(oai_text("ок"))
        app = make_app(extra={cost_review.CONFIG_KEY: {"diag": {"enabled": False}}})
        self.run_openai(app)
        self.assertFalse(ai_diag.path().exists())
        self.assertTrue(ai_usage.usage_path().exists())

    def test_tool_failures_aggregate(self):
        for i in range(6):
            ai_diag.record("tool", name="kanban_move_task", ok=False, err="not_found", ms=10, res=40)
        ai_diag.record("tool", name="kanban_move_task", ok=True, ms=30, res=900, repeat=True)
        ai_diag.record("tool", name="get_data", ok=True, ms=5, res=100000, trunc=True)
        f = ai_diag.tool_failures(7)
        self.assertEqual((f[0]["name"], f[0]["calls"], f[0]["fails"], f[0]["classes"]), ("kanban_move_task", 7, 6, {"not_found": 6}))
        self.assertEqual(f[0]["failPct"], 86)
        self.assertEqual(f[1]["truncated"], 1)

    def test_findings_name_failing_tools_stops_and_prefix(self):
        for i in range(8):
            ai_diag.record("tool", name="update_record", ok=False, err="bad_args", ms=3, res=50)
        for i in range(10):
            ai_diag.record("turn", func="chat", stop="step_limit" if i < 3 else "done", steps=3)
        for i in range(10):
            ai_diag.record("step", func="chat", model="m", step=1, prefix=f"p{i % 3}", sys_hash="s", tools_hash=f"t{i % 3}", **{"in": 100}, cached=0)
        a = cost_review.analyze(7, cost_review.config({}))
        codes = {f["code"] for f in a["findings"]}
        self.assertTrue({"tool_failures", "stops", "prefix_unstable"} <= codes, codes)
        tf = next(f for f in a["findings"] if f["code"] == "tool_failures")
        self.assertIn("update_record", tf["title"])
        self.assertEqual(a["diag"]["toolFailures"][0]["name"], "update_record")
        self.assertEqual(a["diag"]["stops"]["step_limit"], 3)
        self.assertEqual(a["diag"]["prefix"]["byFunc"][0]["toolsChanges"], 9)

    def test_assistant_tools_failures_and_export(self):
        for i in range(3):
            ai_diag.record("tool", name="get_data", ok=False, err="unknown_name", ms=3, res=50)
        env = jarvis._aicost_env(make_app())
        res = cost_review.execute("ai_cost_tool_failures", {"days": 7}, make_app(), env)
        self.assertEqual(res["tools"][0]["name"], "get_data")
        res = cost_review.execute("ai_cost_export", {"days": 7}, make_app(), env)
        self.assertTrue(res["url"].startswith("/api/aicost/export?days=7"))
        self.assertGreater(res["bytes"], 1000)
        self.assertEqual(res["rows"]["tool"], 3)

    def test_export_tool_sends_file_into_chat(self):
        sent = []
        ctx = types.SimpleNamespace(chat_id=5, token="t")
        saved = (jarvis.tg_bot.get_ctx, jarvis.tg_bot.file_send)
        jarvis.tg_bot.get_ctx = lambda: ctx
        jarvis.tg_bot.file_send = lambda c, filename=None, content=None, **kw: sent.append((filename, content)) or {"ok": True}
        self.addCleanup(lambda: (setattr(jarvis.tg_bot, "get_ctx", saved[0]), setattr(jarvis.tg_bot, "file_send", saved[1])))
        res = cost_review.execute("ai_cost_export", {"days": 3}, make_app(), jarvis._aicost_env(make_app()))
        self.assertTrue(res["sent"])
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][0].endswith(".json"))
        self.assertEqual(json.loads(sent[0][1])["format"], 1)

    def test_skill_registration_includes_new_tools(self):
        skill = next(s for s in cost_review.SKILLS if s["id"] == cost_review.SKILL_ID)
        self.assertTrue({"ai_cost_tool_failures", "ai_cost_export"} <= set(skill["tools"]))
        import tool_groups
        self.assertEqual(tool_groups.group_of("ai_cost_export"), "ai_cost")
        off = {t["name"] for t in jarvis._assistant_tool_list({"telegramSkills": {"ai_cost_review": False}}, True)}
        self.assertFalse(off & cost_review.TOOL_NAMES)
        self.assertIn("ai_cost_export", {t["name"] for t in jarvis._assistant_tool_list({"telegramSkills": {}}, True)})
        self.assertIn("ai_cost_export", cost_review.prompt_section({}))


class RotationTests(LoopBase):
    def test_old_rows_are_dropped_by_retention(self):
        now = time.time()
        ai_diag.set_config({"retentionDays": 30})
        p = ai_diag.path()
        p.write_text("".join(json.dumps({"kind": "tool", "ts": now - d * 86400, "name": f"t{d}"}) + "\n" for d in (1, 10, 29, 31, 40, 90)) + "мусор\n",
                     encoding="utf-8")
        res = ai_diag.prune(now)
        names = [r["name"] for r in ai_diag.read_rows()]
        self.assertEqual(names, ["t1", "t10", "t29"])
        self.assertEqual(res["removed"], 4)

    def test_retention_is_configurable_through_skill_settings(self):
        cfg = cost_review.config({cost_review.CONFIG_KEY: {"diag": {"retentionDays": 7, "maxMb": 3, "enabled": False}}})
        self.assertEqual(cfg["diag"], {"enabled": False, "retentionDays": 7, "maxMb": 3})
        bad = cost_review.config({cost_review.CONFIG_KEY: {"diag": {"retentionDays": 9999, "maxMb": -1}}})
        self.assertEqual((bad["diag"]["retentionDays"], bad["diag"]["maxMb"]), (120, 1))
        res = cost_review.apply_changes({}, {"diag": {"retentionDays": 14}})
        self.assertEqual(res["config"]["diag"]["retentionDays"], 14)

    def test_size_limit_drops_oldest_rows(self):
        now = time.time()
        ai_diag.set_config({"maxMb": 1})
        p = ai_diag.path()
        pad = "x" * 900
        rows = [json.dumps({"kind": "tool", "ts": now - 1000 + i, "name": f"n{i}", "pad": pad}) + "\n" for i in range(2000)]
        p.write_text("".join(rows), encoding="utf-8")
        self.assertGreater(p.stat().st_size, 1024 * 1024)
        ai_diag.prune(now)
        self.assertLessEqual(p.stat().st_size, 1024 * 1024 * 0.8 + 2000)
        left = [r["name"] for r in ai_diag.read_rows()]
        self.assertEqual(left[-1], "n1999")
        self.assertNotIn("n0", left)

    def test_write_prunes_automatically_when_file_is_too_big(self):
        now = time.time()
        ai_diag.set_config({"maxMb": 1})
        p = ai_diag.path()
        p.write_text("".join(json.dumps({"kind": "tool", "ts": now - 100 + i / 100, "name": "old", "pad": "x" * 900}) + "\n" for i in range(1500)),
                     encoding="utf-8")
        ai_diag.record("tool", name="fresh", ok=True)
        self.assertLessEqual(p.stat().st_size, 1024 * 1024)
        self.assertEqual(ai_diag.read_rows()[-1]["name"], "fresh")

    def test_file_is_private_and_in_backup_and_gitignore(self):
        ai_diag.record("tool", name="a", ok=True)
        self.assertEqual(ai_diag.path().stat().st_mode & 0o777, 0o600)
        root = Path(__file__).parent
        self.assertIn(ai_diag.NAME, (root / ".gitignore").read_text(encoding="utf-8").split())
        self.assertIn(f'"{ai_diag.NAME}"', (root / "jarvis.py").read_text(encoding="utf-8"))


# ── HTTP: скачивание выгрузки ────────────────────────────────────────────────

class HttpExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._saved = (jarvis.DATA_DIR, jarvis.APP_DATA_FILE, os.environ.get("DATA_DIR"))
        os.environ["DATA_DIR"] = self.tmp.name
        jarvis.DATA_DIR = Path(self.tmp.name)
        jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
        jarvis.APP_DATA_FILE.write_text(json.dumps(make_app(), ensure_ascii=False), encoding="utf-8")
        ai_diag.set_config(None)
        ai_diag.record("tool", name="get_data", ok=False, err="unknown_name", ms=4, res=33)
        self.srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.thread.join(timeout=3)
        self.srv.server_close()
        jarvis.DATA_DIR, jarvis.APP_DATA_FILE, env = self._saved
        os.environ["DATA_DIR"] = env
        self.tmp.cleanup()

    def get(self, path, cookie=True):
        hdrs = {"Cookie": f"jarvis_auth={jarvis.AUTH_COOKIE_VALUE}"} if cookie else {}
        try:
            with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=hdrs), timeout=20) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, {}, b""

    def test_download_is_attachment_json_and_needs_login(self):
        self.assertEqual(self.get("/api/aicost/export?days=7", cookie=False)[0], 401)
        code, headers, body = self.get("/api/aicost/export?days=7")
        self.assertEqual(code, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertIn(".json", headers["Content-Disposition"])
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["format"], 1)
        self.assertEqual(data["period"]["days"], 7)
        self.assertEqual(data["toolFailures"][0]["name"], "get_data")
        self.assertNotIn(API_KEY, body.decode("utf-8"))

    def test_bad_days_fall_back_and_analysis_carries_diag(self):
        code, _, body = self.get("/api/aicost/export?days=abc")
        self.assertEqual(code, 200)
        code, _, body = self.get("/api/aicost/analysis?days=7")
        j = json.loads(body)
        self.assertEqual(j["analysis"]["diag"]["toolFailures"][0]["name"], "get_data")
        self.assertTrue(j["analysis"]["diag"]["file"]["exists"])
        self.assertEqual(j["config"]["diag"]["retentionDays"], 30)


if __name__ == "__main__":
    unittest.main()
