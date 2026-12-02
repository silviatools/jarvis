"""Анализ расходов ИИ (cost_review.py): журнал с turn_id, объяснения, отчёт, комментарий ИИ, навык и API.
Модель и Telegram подменены, настоящие запросы не уходят."""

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
from datetime import datetime, timezone
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP.name
if "pyaes" not in sys.modules:
    try:
        import pyaes  # noqa: F401
    except ImportError:
        sys.modules["pyaes"] = types.ModuleType("pyaes")

import ai_usage      # noqa: E402
import cost_review   # noqa: E402
import access_testing  # noqa: E402
import jarvis        # noqa: E402
import tool_groups   # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=cost_review.MSK).timestamp()
DAY = 86400


def write_rows(rows):
    with open(ai_usage.usage_path(), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def call(ts, tid, step=1, model="gpt-6.1-terra", role="main", func="chat", inp=3000, cached=0, out=100, reasoning=0, usd=None, **extra):
    row = {"kind": "call", "ts": ts, "provider": "openai", "model": model, "role": role, "func": func, "effort": "low", "step": step,
           "in": inp, "cached": cached, "out": out, "reasoning": reasoning, "src": "server"}
    row["usd"] = ai_usage.cost(model, inp, cached, out) if usd is None else usd
    row["priced"] = ai_usage.model_info(model) is not None
    if tid:
        row["turn"] = tid
    row.update(extra)
    return row


def turn(ts, tid, func="chat", role="main", model="gpt-6.1-terra", steps=1, **extra):
    row = {"kind": "turn", "ts": ts + 0.5, "func": func, "role": role, "model": model, "steps": steps, "ok": True, "tool_errors": 0,
           "esc": "", "groups": [], "tools_more": 0, "confirm": False, "tool_calls": 0, "turn": tid, "grp": True}
    row.update(extra)
    return row


def expensive_turn(ts, tid, n=8, **kw):
    rows = [call(ts + i, tid, step=i + 1, inp=24000, cached=0, out=300, tools_n=90, sys_n=30000, grp=False, cache=False) for i in range(n)]
    return rows + [turn(ts, tid, steps=n, grp=False, **kw)]


class Base(unittest.TestCase):
    def setUp(self):
        for p in (ai_usage.usage_path(), ai_usage.turns_path(), cost_review.state_path()):
            if p.exists():
                p.unlink()
        cost_review._recent.clear()
        self.cfg = cost_review.config({})


class ConfigTests(Base):
    def test_defaults_and_clamping(self):
        cfg = cost_review.config({})
        self.assertFalse(cfg["report"]["enabled"])
        self.assertEqual(cfg["report"]["mode"], "template")
        self.assertFalse(cfg["repeatFlag"])
        self.assertFalse(cfg["sendText"])
        self.assertFalse(cfg["report"]["sendIfNoChange"])
        bad = cost_review.config({"aiCostReview": {"report": {"weekday": 99, "time": "25:61", "mode": "магия", "periodDays": -3},
                                                 "thresholds": {"expensiveTurnUsd": "x", "manySteps": 1}, "view": {"top": 999}}})
        self.assertEqual(bad["report"]["weekday"], 7)
        self.assertEqual(bad["report"]["time"], "09:00")
        self.assertEqual(bad["report"]["mode"], "template")
        self.assertEqual(bad["report"]["periodDays"], 1)
        self.assertEqual(bad["thresholds"]["expensiveTurnUsd"], 0.03)
        self.assertEqual(bad["thresholds"]["manySteps"], 2)
        self.assertEqual(bad["view"]["top"], 50)

    def test_apply_changes_partial_and_unknown(self):
        res = cost_review.apply_changes({}, {"report": {"enabled": True, "time": "10:30", "weekday": 3}, "repeatFlag": True,
                                             "view": {"sections": {"daily": False}}, "bogus": 1})
        self.assertTrue(res["ok"])
        cfg = res["config"]
        self.assertTrue(cfg["report"]["enabled"])
        self.assertEqual((cfg["report"]["time"], cfg["report"]["weekday"]), ("10:30", 3))
        self.assertTrue(cfg["repeatFlag"])
        self.assertFalse(cfg["view"]["sections"]["daily"])
        self.assertTrue(cfg["view"]["sections"]["top"])
        self.assertEqual(res["ignored"], ["bogus"])
        self.assertIsInstance(cfg["updatedAt"], int)
        err = cost_review.apply_changes({}, {"aiModels": {"main": {"model": "gpt-6-astra"}}})
        self.assertIn("error", err)
        self.assertIn("report.enabled", err["fields"])
        self.assertIn("error", cost_review.apply_changes({}, {}))


class RepeatFlagTests(Base):
    def test_similar_message_within_window(self):
        f = cost_review.note_user_text
        self.assertFalse(f(1, "когда у меня пара по менеджменту завтра", True, 1000))
        self.assertTrue(f(1, "когда у меня пара по менеджменту завтра?", True, 1100))
        self.assertFalse(f(1, "поставь напоминание про звонок маме вечером", True, 1200))
        self.assertFalse(f(1, "поставь напоминание про звонок маме вечером", True, 1200 + 700))

    def test_off_stores_nothing_and_only_hashes_kept(self):
        self.assertFalse(cost_review.note_user_text(5, "секретный текст пароль 1234 для теста", False, 1))
        self.assertEqual(cost_review._recent, {})
        cost_review.note_user_text(5, "секретный текст пароль 1234 для теста", True, 2)
        ts, hashes = cost_review._recent["5"]
        self.assertTrue(all(isinstance(h, int) for h in hashes))
        self.assertNotIn("1234", repr(cost_review._recent))


class ExplainTests(Base):
    def card(self, rows, tid="t1"):
        write_rows(rows)
        return cost_review.find_card(tid, now=NOW)

    def codes(self, card, cfg=None):
        return {w["code"] for w in cost_review.explain(card, cfg or self.cfg)}

    def test_expensive_full_set_turn_explains_everything(self):
        c = self.card(expensive_turn(NOW - 100, "t1", esc="steps"))
        self.assertEqual(c["steps"], 8)
        self.assertEqual(len(c["steps_list"]), 8)
        self.assertEqual(c["toolsN"], 90)
        self.assertFalse(c["grouped"])
        why = {w["code"]: w for w in cost_review.explain(c, self.cfg)}
        self.assertTrue({"many_steps", "big_input", "low_cache", "escalation"} <= set(why))
        self.assertIn("90 инструментов", why["big_input"]["text"])
        self.assertIn("Группы инструментов", why["big_input"]["fix"])
        self.assertIn("не уложилась в шаги", why["escalation"]["text"])
        self.assertIn("Кэш промпта", why["low_cache"]["fix"])
        pub = cost_review.public_card(c, self.cfg)
        self.assertTrue(pub["expensive"])
        self.assertEqual(len(pub["stepsList"]), 8)
        self.assertNotIn("turnTs", pub)

    def test_thresholds_are_settings(self):
        c = self.card(expensive_turn(NOW - 100, "t1", n=3))
        self.assertNotIn("many_steps", self.codes(c))
        loose = cost_review.config({"aiCostReview": {"thresholds": {"manySteps": 2, "bigInputTokens": 90000, "lowCachePct": 0}}})
        self.assertIn("many_steps", self.codes(c, loose))
        self.assertNotIn("big_input", self.codes(c, loose))
        self.assertNotIn("low_cache", self.codes(c, loose))
        self.assertFalse(cost_review.public_card(c, cost_review.config({"aiCostReview": {"thresholds": {"expensiveTurnUsd": 50}}}))["expensive"])

    def test_reasoning_expensive_model_errors_repeat(self):
        rows = [call(NOW - 50, "t1", model="gpt-6.1-sol", role="main", inp=2000, out=4000, reasoning=3000, cached=1900),
                turn(NOW - 50, "t1", model="gpt-6.1-sol", tool_errors=3, ok=False, repeat=True, tools_more=2)]
        c = self.card(rows)
        why = {w["code"]: w for w in cost_review.explain(c, self.cfg)}
        self.assertTrue({"reasoning", "expensive_model", "tool_errors", "repeat_q", "tools_more"} <= set(why))
        self.assertIn("3 000", why["reasoning"]["text"])
        self.assertIn("gpt-6.1-sol", why["expensive_model"]["text"])
        self.assertNotIn("low_cache", why)

    def test_complex_role_is_not_flagged_as_wrong_model(self):
        c = self.card([call(NOW - 50, "t1", model="gpt-6.1-sol", role="complex"), turn(NOW - 50, "t1", model="gpt-6.1-sol", role="complex")])
        self.assertNotIn("expensive_model", self.codes(c))

    def test_claude_price_is_not_defined_not_zero(self):
        rows = [call(NOW - 50, "t1", model="claude-sonnet-5", usd=0.0, priced=False, provider="claude", inp=5000, out=300),
                turn(NOW - 50, "t1", model="claude-sonnet-5")]
        c = self.card(rows)
        self.assertFalse(c["usdKnown"])
        self.assertEqual(c["unpricedCalls"], 1)
        pub = cost_review.public_card(c, self.cfg)
        self.assertEqual(pub["usdLabel"], "цена не определена")
        self.assertFalse(pub["expensive"])
        why = {w["code"]: w for w in pub["why"]}
        self.assertIn("unpriced", why)
        self.assertIn("claude-sonnet-5", why["unpriced"]["text"])
        a = cost_review.analyze(7, self.cfg, NOW)
        self.assertEqual(a["total"]["unpricedCalls"], 1)
        self.assertEqual(a["top"], [])
        self.assertIn("unpriced", {f["code"] for f in a["findings"]})
        self.assertIn("цена не определена", cost_review.render_report(a, self.cfg).lower())

    def test_plain_turn_gets_neutral_note(self):
        c = self.card([call(NOW - 50, "t1", inp=1500, out=50), turn(NOW - 50, "t1")])
        self.assertEqual([w["code"] for w in cost_review.explain(c, self.cfg)], ["plain"])

    def test_old_rows_without_turn_id(self):
        old = {"kind": "turn", "ts": NOW - 60, "func": "chat", "role": "main", "model": "gpt-6.1-terra", "steps": 3, "ok": True,
               "tool_errors": 0, "esc": "", "groups": [], "tools_more": 0, "confirm": False, "usd": 0.04}
        single = call(NOW - 30, None, func="triage", role="triage", model="gpt-6-luna", inp=60000, out=2000)
        write_rows([old, single])
        cards = cost_review.build_cards(cost_review._rows(7, NOW))
        kinds = {c["kind"] for c in cards}
        self.assertEqual(kinds, {"legacy", "call"})
        legacy = next(c for c in cards if c["kind"] == "legacy")
        self.assertEqual(legacy["usd"], 0.04)
        self.assertFalse(legacy["hasSteps"])
        a = cost_review.analyze(7, self.cfg, NOW)
        self.assertTrue(any("turn_id" in m for m in a["notMeasured"]))
        self.assertTrue(cost_review.find_card(next(c for c in cards if c["kind"] == "call")["id"], now=NOW))


class AnalyzeTests(Base):
    def test_period_totals_prev_groups_and_top(self):
        rows = []
        rows += expensive_turn(NOW - 3600, "big")
        rows += [call(NOW - 7200 + i, f"s{i}", inp=1500, out=60) for i in range(5)]
        rows += [turn(NOW - 7200 + i, f"s{i}", grp=i == 4) for i in range(5)]
        rows += [call(NOW - 10 * DAY, "old1", inp=2000), turn(NOW - 10 * DAY, "old1")]
        rows += [call(NOW - 1800, None, func="triage", role="triage", model="gpt-6-luna", inp=50000, out=1000)]
        rows += [call(NOW - 900, "me", func="ai_review", role="background", model="gpt-6-luna", usd=0.5), turn(NOW - 900, "me", func="ai_review", role="background")]
        write_rows(rows)
        a = cost_review.analyze(7, self.cfg, NOW)
        self.assertGreater(a["prev"]["usd"], 0)
        self.assertEqual(a["total"]["calls"], 8 + 5 + 1 + 1)
        self.assertEqual(a["top"][0]["id"], "big")
        self.assertNotIn("me", {c["id"] for c in a["top"]})
        self.assertEqual({x["key"] for x in a["byFunc"]}, {"chat", "triage", "ai_review"})
        self.assertEqual(a["byDay"][0]["key"], "2026-11-30")
        codes = {f["code"] for f in a["findings"]}
        self.assertTrue({"expensive_turns", "low_cache", "full_set", "self"} <= codes)
        self.assertEqual(a["expensive"]["count"], 1)
        self.assertEqual(a["top"][0]["funcLabel"], "чат")
        self.assertTrue(any("Качество" in m for m in a["notMeasured"]))
        self.assertTrue(a["byType"])
        compact = cost_review.compact_analysis(a, "cache")
        self.assertEqual({f["code"] for f in compact["findings"]}, {"low_cache"})
        self.assertLess(len(json.dumps(compact, ensure_ascii=False)), 6000)

    def test_findings_background_escalation_reasoning(self):
        rows = []
        for i in range(4):
            rows += [call(NOW - 100 * (i + 1), f"c{i}", inp=2000, out=3000, reasoning=2500, cached=1800), turn(NOW - 100 * (i + 1), f"c{i}", esc="errors")]
        rows += [call(NOW - 5000 + i, None, func="newspaper", role="background", model="gpt-6.1-sol", inp=80000, out=2000) for i in range(3)]
        write_rows(rows)
        codes = {f["code"] for f in cost_review.analyze(7, self.cfg, NOW)["findings"]}
        self.assertTrue({"escalation", "reasoning", "background"} <= codes)

    def test_empty_journal_is_not_measured(self):
        a = cost_review.analyze(7, self.cfg, NOW)
        self.assertEqual(a["total"]["calls"], 0)
        self.assertEqual(a["findings"], [])
        self.assertIn("не измерял", a["notMeasured"][0])
        self.assertIn("не было", cost_review.render_report(a, self.cfg))


class ReportTests(Base):
    def seed(self):
        write_rows(expensive_turn(NOW - 3600, "big"))

    def test_due_rules(self):
        cfg = cost_review.config({"aiCostReview": {"report": {"enabled": True, "weekday": 1, "time": "09:00"}}})
        mon = datetime(2026, 11, 30, 9, 0, tzinfo=cost_review.MSK)
        self.assertEqual(mon.isoweekday(), 1)
        self.assertTrue(cost_review.report_due(cfg, {}, mon))
        self.assertTrue(cost_review.report_due(cfg, {}, mon.replace(hour=15)))
        self.assertFalse(cost_review.report_due(cfg, {}, mon.replace(hour=8, minute=59)))
        self.assertFalse(cost_review.report_due(cfg, {}, datetime(2026, 12, 1, 9, 0, tzinfo=cost_review.MSK)))
        self.assertFalse(cost_review.report_due(cfg, {"lastReportDate": "2026-11-30"}, mon))
        self.assertFalse(cost_review.report_due(cost_review.config({}), {}, mon))

    def test_template_report_is_free_and_escapes(self):
        self.seed()
        sent, llm_calls = [], []
        res = cost_review.run_report({}, lambda t: sent.append(t) or 2, lambda *a: llm_calls.append(a), now=NOW)
        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["mode"], "template")
        self.assertEqual(llm_calls, [])
        self.assertIn("Расход ИИ за 7 дн.", sent[0])
        self.assertIn("Дорогих запросов", sent[0])
        self.assertLess(len(sent[0]), 3801)
        last = cost_review.load_state()["lastReport"]
        self.assertEqual(last["sent"], 2)
        self.assertNotIn("<b>", last["text"])

    def test_no_change_is_skipped_unless_enabled(self):
        self.seed()
        sent = []
        cost_review.run_report({}, lambda t: sent.append(t) or 1, now=NOW)
        res = cost_review.run_report({}, lambda t: sent.append(t) or 1, now=NOW + 60)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(len(sent), 1)
        keep = {"aiCostReview": {"report": {"sendIfNoChange": True}}}
        res = cost_review.run_report(keep, lambda t: sent.append(t) or 1, now=NOW + 120)
        self.assertEqual(res["status"], "sent")
        self.assertEqual(len(sent), 2)
        forced = cost_review.run_report({}, lambda t: sent.append(t) or 1, now=NOW + 180, force=True)
        self.assertEqual(forced["status"], "sent")

    def test_change_detection_new_finding_and_percent(self):
        self.seed()
        a = cost_review.analyze(7, self.cfg, NOW)
        state = {"lastReport": {"digest": {"usd": a["digest"]["usd"], "codes": a["digest"]["codes"]}}}
        self.assertFalse(cost_review.changed(a, state, self.cfg))
        state["lastReport"]["digest"]["usd"] = a["digest"]["usd"] / 2
        self.assertTrue(cost_review.changed(a, state, self.cfg))
        state["lastReport"]["digest"] = {"usd": a["digest"]["usd"], "codes": []}
        self.assertTrue(cost_review.changed(a, state, self.cfg))

    def test_no_recipients_is_reported(self):
        self.seed()
        res = cost_review.run_report({}, lambda t: 0, now=NOW)
        self.assertEqual(res["status"], "no_recipients")
        self.assertIn("Маршрутизация", res["message"])
        self.assertEqual(cost_review.load_state()["lastReportDate"], "2026-11-30")

    def test_preview_does_not_touch_state(self):
        self.seed()
        res = cost_review.run_report({}, None, now=NOW, force=True, deliver=False)
        self.assertEqual(res["status"], "preview")
        self.assertIn("text", res)
        self.assertEqual(cost_review.load_state(), {})

    def test_model_mode_uses_llm_with_numbers_only_and_falls_back(self):
        self.seed()
        app = {"aiCostReview": {"report": {"mode": "model"}}}
        seen, sent = [], []

        def llm(system, user, max_tokens):
            seen.append((system, user, max_tokens))
            return {"text": "Потратили немного, включите группы.", "usd": 0.0007, "model": "gpt-6-luna"}
        res = cost_review.run_report(app, lambda t: sent.append(t) or 1, llm, now=NOW)
        self.assertEqual(res["mode"], "model")
        self.assertIn("Потратили немного", sent[0])
        self.assertIn("$0.0007", sent[0])
        self.assertNotIn("<b>Что заметил", seen[0][1])
        cost_review.save_state({})

        def boom(*a):
            raise RuntimeError("нет сети")
        res = cost_review.run_report(app, lambda t: sent.append(t) or 1, boom, now=NOW + 5)
        self.assertEqual(res["mode"], "template")
        self.assertIn("modelError", res)
        self.assertEqual(res["status"], "sent")


class ExplainAiTests(Base):
    def setUp(self):
        super().setUp()
        write_rows(expensive_turn(NOW - 3600, "big"))
        self.calls = []

    def llm(self, system, user, max_tokens):
        self.calls.append((system, user, max_tokens))
        return {"text": "Включите группы инструментов и кэш.", "usd": 0.0006, "model": "gpt-6-luna"}

    def test_turn_comment_is_cached_and_numbers_only(self):
        app = {}
        r1 = cost_review.explain_ai(app, {"turn": "big"}, self.llm, now=NOW)
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["cached"])
        self.assertEqual(r1["usdLabel"], "$0.0006")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][2], 700)
        self.assertNotIn("Начало сообщения", self.calls[0][1])
        r2 = cost_review.explain_ai(app, {"turn": "big"}, self.llm, now=NOW + 1)
        self.assertTrue(r2["cached"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(cost_review.load_state()["commentLog"]), 1)

    def test_period_comment_and_missing_turn(self):
        self.assertTrue(cost_review.explain_ai({}, {"days": 7}, self.llm, now=NOW)["ok"])
        self.assertIn("error", cost_review.explain_ai({}, {"turn": "нет"}, self.llm, now=NOW))
        self.assertIn("ключ", cost_review.explain_ai({}, {"days": 30}, None, now=NOW + 100)["error"])

    def test_daily_limit_and_min_interval(self):
        app = {"aiCostReview": {"comment": {"dailyLimit": 2}}}
        self.assertTrue(cost_review.explain_ai(app, {"days": 1}, self.llm, now=NOW)["ok"])
        self.assertIn("Слишком часто", cost_review.explain_ai(app, {"days": 2}, self.llm, now=NOW + 3)["error"])
        self.assertTrue(cost_review.explain_ai(app, {"days": 3}, self.llm, now=NOW + 20)["ok"])
        res = cost_review.explain_ai(app, {"days": 4}, self.llm, now=NOW + 40)
        self.assertIn("лимит", res["error"])
        self.assertEqual(len(self.calls), 2)
        res = cost_review.explain_ai(app, {"days": 1}, self.llm, now=NOW + 50)
        self.assertTrue(res["cached"])

    def test_llm_error_does_not_burn_limit_and_output_is_capped(self):
        def boom(*a):
            raise RuntimeError("503")
        self.assertIn("error", cost_review.explain_ai({}, {"days": 7}, boom, now=NOW))
        self.assertEqual(cost_review.load_state().get("commentLog"), [])
        long = lambda *a: {"text": "я" * 9000, "usd": None, "model": "claude-x"}
        res = cost_review.explain_ai({"aiCostReview": {"comment": {"maxChars": 500}}}, {"days": 5}, long, now=NOW + 50)
        self.assertEqual(len(res["text"]), 500)
        self.assertEqual(res["usdLabel"], "цена не определена")

    def test_user_text_only_with_switch_and_turnlog_never_for_health(self):
        txt = {"ts": round(expensive_turn(NOW - 3600, "big")[-1]["ts"], 3), "func": "chat", "chat": 1, "text": "посчитай расходы за октябрь", "tools": ["get_data"], "groups": [], "ok": True}
        with open(ai_usage.turns_path(), "w", encoding="utf-8") as f:
            f.write(json.dumps(txt, ensure_ascii=False) + "\n")
        on = {"aiCostReview": {"sendText": True}, "settings": {"aiModels": {"turnLog": True}}}
        r = cost_review.explain_ai(on, {"turn": "big"}, self.llm, now=NOW)
        self.assertTrue(r["sentText"])
        self.assertIn("посчитай расходы за октябрь", self.calls[-1][1])
        off_log = {"aiCostReview": {"sendText": True}, "settings": {"aiModels": {"turnLog": False}}}
        r = cost_review.explain_ai(off_log, {"turn": "big"}, self.llm, now=NOW + 20)
        self.assertFalse(r["sentText"])
        self.assertNotIn("посчитай", self.calls[-1][1])
        default = cost_review.explain_ai({"settings": {"aiModels": {"turnLog": True}}}, {"turn": "big"}, self.llm, now=NOW + 40)
        self.assertFalse(default["sentText"])
        self.assertNotIn("посчитай", self.calls[-1][1])
        txt["tools"] = ["health_add"]
        with open(ai_usage.turns_path(), "w", encoding="utf-8") as f:
            f.write(json.dumps(txt, ensure_ascii=False) + "\n")
        r = cost_review.explain_ai({"aiCostReview": {"sendText": True, "comment": {"dailyLimit": 50}}, "settings": {"aiModels": {"turnLog": True}}},
                                   {"turn": "big"}, self.llm, now=NOW + 60)
        self.assertFalse(r["sentText"])
        self.assertNotIn("посчитай", self.calls[-1][1])

    def test_estimate(self):
        self.assertGreater(cost_review.estimate_comment_usd("gpt-6-luna"), 0)
        self.assertLess(cost_review.estimate_comment_usd("gpt-6-luna"), 0.002)
        self.assertIsNone(cost_review.estimate_comment_usd("claude-sonnet-5"))


# ── Журнал: turn_id и размеры запроса через настоящие циклы ──────────────────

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
        {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(calls)]},
        "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 3000, "completion_tokens": 20}})


def make_app(skills=None, models=None, cost=None, routing=None):
    app = {"telegramSkills": skills or {},
           "settings": {"aiPresets": [{"id": "a", "name": "n", "provider": "openai", "apiKey": "k", "model": "gpt-5.4"}],
                        "aiAssignments": {"voiceAssistant": "a"}}}
    if models is not None:
        app["settings"]["aiModels"] = models
    if routing is not None:
        app["settings"]["notifyRouting"] = routing
    if cost is not None:
        app[cost_review.CONFIG_KEY] = cost
    return app


class LiveBase(Base):
    CHAT = 4242

    def setUp(self):
        super().setUp()
        access_testing.patch_roles(self, owners=(self.CHAT,))
        self._post = jarvis.requests.post
        self.sent, self.texts = [], []
        self.app = make_app()
        bot = jarvis.tg_bot
        self._saved = (jarvis.load_app_data, bot.send_text, bot.api, jarvis.get_token, jarvis.load_subscribers, jarvis.save_app_data)
        jarvis.load_app_data = lambda: self.app
        jarvis.save_app_data = lambda app: self.app.update(app)
        bot.send_text = lambda token, chat_id, text, **kw: self.texts.append((chat_id, text)) or [1]
        bot.api = lambda *a, **k: {}
        jarvis.get_token = lambda: "tok"
        jarvis.load_subscribers = lambda: {"chat_ids": [self.CHAT]}
        self._owner = jarvis._aicost_owner_ok
        jarvis._aicost_owner_ok = lambda: True
        self.seed()

    def seed(self):
        bot = jarvis.tg_bot
        bot.reset(self.CHAT)
        bot.start_dialog(self.CHAT, "Тема диалога")
        with bot.chat_lock(self.CHAT):
            hist = bot.history_for(self.CHAT)
            hist.append({"role": "user", "content": "раньше"})
            hist.append({"role": "assistant", "content": "ок"})
            bot.touch(self.CHAT)
        with bot._convo_guard:
            bot._dialogs[self.CHAT]["n"] = 21

    def tearDown(self):
        bot = jarvis.tg_bot
        jarvis.requests.post = self._post
        jarvis._aicost_owner_ok = self._owner
        (jarvis.load_app_data, bot.send_text, bot.api, jarvis.get_token, jarvis.load_subscribers, jarvis.save_app_data) = self._saved
        bot.reset(self.CHAT)
        super().tearDown()

    def script(self, *responses):
        queue = list(responses)

        def post(url, headers=None, json=None, timeout=None):
            self.sent.append((url, json))
            r = queue.pop(0) if len(queue) > 1 else queue[0]
            if url.endswith("/responses") and r.ok:
                ch = r.json()["choices"][0]
                msg, u = ch["message"], r.json().get("usage") or {}
                out = []
                if msg.get("content"):
                    out.append({"type": "message", "content": [{"type": "output_text", "text": msg["content"]}]})
                for tc in msg.get("tool_calls") or []:
                    out.append({"type": "function_call", "call_id": tc["id"], "name": tc["function"]["name"], "arguments": tc["function"]["arguments"]})
                return R({"status": "completed", "output": out, "usage": {"input_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0),
                          "input_tokens_details": {"cached_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)}}})
            return r
        jarvis.requests.post = post

    def rows(self):
        return [json.loads(ln) for ln in ai_usage.usage_path().read_text(encoding="utf-8").splitlines() if ln.strip()]

    def tool_names(self, idx=0):
        body = self.sent[idx][1]
        return {t["function"]["name"] for t in body.get("tools") or []} if body.get("tools") and "function" in body["tools"][0] else \
            {t["name"] for t in body.get("tools") or []}


class JournalTests(LiveBase):
    def test_turn_id_links_calls_and_turn_with_sizes(self):
        self.script(oai_tools(("get_data", {"domain": "about"})), oai_text("готово"))
        jarvis._handle_assistant_message("t", self.CHAT, "что я рассказал о себе", [], 1)
        rows = self.rows()
        calls = [r for r in rows if r["kind"] == "call"]
        turns = [r for r in rows if r["kind"] == "turn"]
        self.assertEqual(len(turns), 1)
        self.assertTrue(turns[0]["turn"])
        self.assertTrue(all(c["turn"] == turns[0]["turn"] for c in calls if c["func"] == "chat"))
        chat_calls = [c for c in calls if c["func"] == "chat"]
        self.assertEqual(len(chat_calls), 2)
        for c in chat_calls:
            self.assertGreater(c["tools_n"], 20)
            self.assertGreater(c["sys_n"], 1000)
            self.assertFalse(c["grp"])
            self.assertTrue(c["priced"])
        self.assertIs(turns[0]["grp"], False)
        self.assertEqual(turns[0]["tool_calls"], 1)
        card = cost_review.find_card(turns[0]["turn"])
        self.assertEqual(card["steps"], 2)
        self.assertEqual(len(card["steps_list"]), 2)
        raw = ai_usage.usage_path().read_text(encoding="utf-8")
        self.assertNotIn("что я рассказал о себе", raw)

    def test_tool_groups_are_recorded(self):
        self.app = make_app(models={"toolGroups": True})
        self.script(oai_text("ок"))
        jarvis._handle_assistant_message("t", self.CHAT, "какая погода завтра", [], 2)
        turn_row = next(r for r in self.rows() if r["kind"] == "turn")
        self.assertIs(turn_row["grp"], True)
        self.assertIn("weather", turn_row["groups"])
        call_row = next(r for r in self.rows() if r["kind"] == "call")
        self.assertTrue(call_row["grp"])

    def test_claude_calls_are_unpriced_not_free(self):
        row = ai_usage.record_call(provider="claude", model="claude-sonnet-5", role="main", func="chat",
                                   usage=ai_usage.usage_from_claude({"input_tokens": 100, "output_tokens": 10}))
        self.assertFalse(row["priced"])
        self.assertEqual(row["usd"], 0.0)
        s = ai_usage.summary(7)
        self.assertEqual(s["total"]["unpricedCalls"], 1)
        self.assertEqual(s["total"]["unpricedModels"], ["claude-sonnet-5"])

    def test_plan_task_has_its_own_turn_id_and_usd(self):
        self.script(oai_text("сводка готова"))
        jarvis._plan_run_task({"title": "сводка", "text": "собери сводку"}, "tok", self.CHAT)
        rows = self.rows()
        turn_row = next(r for r in rows if r["kind"] == "turn")
        call_row = next(r for r in rows if r["kind"] == "call")
        self.assertEqual(turn_row["func"], "plan_task")
        self.assertTrue(turn_row["turn"])
        self.assertEqual(call_row["turn"], turn_row["turn"])
        self.assertGreater(turn_row.get("usd", 0), 0)
        self.assertEqual(ai_usage.current_turn_id(), "")

    def test_repeat_flag_is_a_flag_only(self):
        self.app = make_app(cost={"repeatFlag": True})
        self.script(oai_text("ок"))
        jarvis._handle_assistant_message("t", self.CHAT, "когда у меня пара по менеджменту завтра", [], 3)
        jarvis._handle_assistant_message("t", self.CHAT, "когда у меня пара по менеджменту завтра?", [], 4)
        turns = [r for r in self.rows() if r["kind"] == "turn"]
        self.assertEqual([bool(t.get("repeat")) for t in turns], [False, True])
        self.assertNotIn("менеджмент", ai_usage.usage_path().read_text(encoding="utf-8"))
        self.app = make_app()
        jarvis._handle_assistant_message("t", self.CHAT, "когда у меня пара по менеджменту завтра", [], 5)
        self.assertFalse([r for r in self.rows() if r["kind"] == "turn"][-1].get("repeat"))


# ── Навык: каталог, переключатель, группы, оба цикла ─────────────────────────

class SkillRegistrationTests(LiveBase):
    def test_catalog_entry_and_tools_exist(self):
        cat = {s["id"]: s for s in jarvis.assistant_skills_catalog()}
        sk = cat["ai_cost_review"]
        self.assertEqual(sk["risk"], "read")
        self.assertTrue(sk["default"])
        self.assertTrue(sk["desc"] and sk["title"])
        self.assertEqual(set(sk["tools"]), cost_review.TOOL_NAMES)
        listed = {t["name"] for t in jarvis._assistant_tool_list(self.app, False)}
        self.assertTrue(cost_review.TOOL_NAMES <= listed)
        for name in cost_review.TOOL_NAMES:
            self.assertEqual(tool_groups.group_of(name), "ai_cost")
        self.assertEqual(tool_groups.unassigned(jarvis._assistant_tool_list(self.app, False)), [])
        self.assertIn("aicost", jarvis.NOTIFICATION_CATEGORIES)
        self.assertIn("jarvis_ai_review.json", Path(".gitignore").read_text(encoding="utf-8"))
        self.assertIn("jarvis_ai_review.json", Path("jarvis.py").read_text(encoding="utf-8"))
        html_src = Path("index (9).html").read_text(encoding="utf-8")
        self.assertIn("id: 'aicost'", html_src)

    def test_skill_off_hides_tools_prompt_and_executor(self):
        off = make_app(skills={"ai_cost_review": False})
        listed = {t["name"] for t in jarvis._assistant_tool_list(off, False)}
        self.assertFalse(cost_review.TOOL_NAMES & listed)
        self.assertNotIn("РАСХОД ИИ", jarvis.build_assistant_system_prompt(off))
        self.assertIn("РАСХОД ИИ", jarvis.build_assistant_system_prompt(self.app))
        res = jarvis.execute_assistant_tool("ai_cost_review", {}, off, "")
        self.assertIn("выключен", res["error"])
        self.assertEqual(cost_review.voice_payload({"ai_cost_review": False}), {"tools": [], "prompt": ""})
        self.assertEqual(cost_review.tick(lambda: off, lambda t: 1, None, datetime(2026, 11, 30, 9, 0, tzinfo=cost_review.MSK)), False)

    def test_openai_loop_sends_tools_only_when_on(self):
        self.script(oai_text("ок"))
        jarvis._handle_assistant_message("t", self.CHAT, "привет", [], 1)
        self.assertTrue(cost_review.TOOL_NAMES <= self.tool_names(0))
        self.sent.clear()
        self.app = make_app(skills={"ai_cost_review": False})
        jarvis._handle_assistant_message("t", self.CHAT, "привет еще раз", [], 2)
        self.assertFalse(cost_review.TOOL_NAMES & self.tool_names(0))

    def test_groups_bring_tools_only_for_cost_questions(self):
        self.app = make_app(models={"toolGroups": True})
        self.script(oai_text("ок"))
        jarvis._handle_assistant_message("t", self.CHAT, "поставь будильник на семь", [], 1)
        self.assertFalse(cost_review.TOOL_NAMES & self.tool_names(0))
        self.sent.clear()
        jarvis._handle_assistant_message("t", self.CHAT, "почему вчера был такой дорогой запрос к нейросети", [], 2)
        self.assertTrue(cost_review.TOOL_NAMES <= self.tool_names(0))
        self.sent.clear()
        self.app = make_app(models={"toolGroups": True}, skills={"ai_cost_review": False})
        jarvis._handle_assistant_message("t", self.CHAT, "сколько я потратил на ИИ за неделю", [], 3)
        self.assertFalse(cost_review.TOOL_NAMES & self.tool_names(0))

    def test_claude_loop_sends_tools_only_when_on(self):
        sent = []

        def post(url, headers=None, json=None, timeout=None):
            sent.append(json)
            return R({"content": [{"type": "text", "text": "ок"}], "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 2}})
        jarvis.requests.post = post
        for skills, expect in (({}, True), ({"ai_cost_review": False}, False)):
            sent.clear()
            app = make_app(skills=skills)
            jarvis._assistant_loop_claude([{"role": "user", "content": "привет"}], "k", "claude-sonnet-5", app, "", False)
            names = {t["name"] for t in sent[0]["tools"]}
            self.assertEqual(cost_review.TOOL_NAMES <= names, expect)
            self.assertEqual("РАСХОД ИИ" in json.dumps(sent[0]["system"], ensure_ascii=False), expect)

    def test_non_owner_chat_has_no_access(self):
        bot = jarvis.tg_bot
        ctx = bot.Ctx("tok", 999, None)
        bot.set_ctx(ctx)
        old = jarvis.tg_user
        jarvis.tg_user = types.SimpleNamespace(is_owner_chat=lambda c: c == self.CHAT, status=lambda: {})
        jarvis._aicost_owner_ok = self._owner
        try:
            self.assertFalse(cost_review.TOOL_NAMES & {t["name"] for t in jarvis._assistant_tool_list(self.app, False)})
            res = jarvis.execute_assistant_tool("ai_cost_review", {}, self.app, "")
            self.assertIn("только владельцу", res["error"])
            self.assertNotIn("РАСХОД ИИ", jarvis.build_assistant_system_prompt(self.app))
        finally:
            jarvis.tg_user = old
            bot.set_ctx(None)


# ── Инструменты ассистента ───────────────────────────────────────────────────

class ToolTests(LiveBase):
    def setUp(self):
        super().setUp()
        write_rows(expensive_turn(time.time() - 3600, "big") + [call(time.time() - 600, "x", inp=1500, out=50), turn(time.time() - 600, "x")])

    def run_tool(self, name, **inp):
        return jarvis.execute_assistant_tool(name, inp, self.app, "")

    def test_read_tools(self):
        r = self.run_tool("ai_cost_review", days=7)
        self.assertEqual(r["total"]["calls"], 9)
        self.assertTrue(r["findings"])
        s = self.run_tool("ai_cost_summary", days=7, by="role")
        self.assertEqual(s["lines"][0]["key"], "main")
        self.assertIn("error", self.run_tool("ai_cost_summary", by="что-то"))
        top = self.run_tool("ai_cost_top_turns", limit=3)
        self.assertEqual(top["turns"][0]["id"], "big")
        self.assertTrue(top["turns"][0]["why"])
        self.assertEqual(self.run_tool("ai_cost_top_turns", min_usd=999)["turns"], [])
        card = self.run_tool("ai_cost_turn", turn_id="big")
        self.assertEqual(len(card["stepsList"]), 8)
        self.assertTrue(card["why"][0]["title"])
        self.assertIn("error", self.run_tool("ai_cost_turn", turn_id="нет"))
        self.assertLess(len(json.dumps(top, ensure_ascii=False)), 5000)

    def test_settings_read_and_update_but_not_ai_models(self):
        st = self.run_tool("ai_cost_settings")
        self.assertFalse(st["config"]["report"]["enabled"])
        self.assertEqual(st["routing"]["category"], "aicost")
        self.assertEqual(st["routing"]["recipients"], 0)
        res = self.run_tool("ai_cost_settings_update", changes={"report": {"enabled": True, "weekday": 5, "time": "18:30", "mode": "model"},
                                                                 "thresholds": {"expensiveTurnUsd": 0.5}, "repeatFlag": True})
        self.assertTrue(res["ok"])
        saved = self.app[cost_review.CONFIG_KEY]
        self.assertEqual((saved["report"]["weekday"], saved["report"]["time"], saved["report"]["mode"]), (5, "18:30", "model"))
        self.assertEqual(saved["thresholds"]["expensiveTurnUsd"], 0.5)
        self.assertTrue(saved["repeatFlag"])
        self.assertIn("пятница", self.run_tool("ai_cost_settings")["nextReport"])
        before = json.dumps(self.app["settings"], sort_keys=True)
        bad = self.run_tool("ai_cost_settings_update", changes={"aiModels": {"main": {"model": "gpt-6-astra"}}})
        self.assertIn("error", bad)
        self.assertEqual(json.dumps(self.app["settings"], sort_keys=True), before)

    def test_plan_run_cannot_change_settings(self):
        jarvis._plan_scope.on = True
        try:
            res = self.run_tool("ai_cost_settings_update", changes={"report": {"enabled": True}})
        finally:
            jarvis._plan_scope.on = False
        self.assertIn("плановой задачи", res["error"])
        self.assertNotIn(cost_review.CONFIG_KEY, self.app)

    def test_explain_tool_uses_background_model_and_logs_cost(self):
        self.script(oai_text("Включите группы инструментов.", {"prompt_tokens": 900, "completion_tokens": 80, "prompt_tokens_details": {"cached_tokens": 0}}))
        r = self.run_tool("ai_cost_explain", turn_id="big")
        self.assertTrue(r["ok"])
        self.assertEqual(r["model"], "gpt-6-luna")
        self.assertEqual(r["usdLabel"], ai_usage.format_usd(ai_usage.cost("gpt-6-luna", 900, 0, 80)))
        body = self.sent[-1][1]
        self.assertEqual(body["model"], "gpt-6-luna")
        row = [x for x in self.rows() if x["kind"] == "call" and x["func"] == "ai_review"][0]
        self.assertEqual(row["role"], "background")
        again = self.run_tool("ai_cost_explain", turn_id="big")
        self.assertTrue(again["cached"])
        self.assertEqual(len(self.sent), 1)

    def test_report_now_preview_and_send(self):
        prev = self.run_tool("ai_cost_report_now")
        self.assertEqual(prev["status"], "preview")
        self.assertEqual(self.texts, [])
        self.app = make_app(routing={str(self.CHAT): ["aicost"]})
        sent = self.run_tool("ai_cost_report_now", send=True)
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(self.texts[0][0], self.CHAT)
        self.assertIn("Расход ИИ", self.texts[0][1])
        last = self.run_tool("ai_cost_last_report")["lastReport"]
        self.assertEqual(last["sent"], 1)
        self.assertNotIn("digest", last)

    def test_assistant_chat_changes_settings_end_to_end(self):
        self.app = make_app(models={"toolGroups": True})
        self.script(oai_tools(("ai_cost_settings_update", {"changes": {"report": {"enabled": True, "time": "10:15"}}})), oai_text("Включил отчёт на 10:15."))
        jarvis._handle_assistant_message("t", self.CHAT, "включи недельный отчёт по расходу ии на 10:15", [], 7)
        self.assertTrue(self.app[cost_review.CONFIG_KEY]["report"]["enabled"])
        self.assertEqual(self.app[cost_review.CONFIG_KEY]["report"]["time"], "10:15")
        self.assertIn("10:15", jarvis.tg_bot.strip_tags(self.texts[-1][1]))
        turn_row = [r for r in self.rows() if r["kind"] == "turn"][-1]
        self.assertTrue(turn_row.get("self"))


# ── Недельный отчёт через минутный цикл ──────────────────────────────────────

class TickTests(LiveBase):
    def setUp(self):
        super().setUp()
        write_rows(expensive_turn(time.time() - 3600, "big"))
        self.monday = datetime(2026, 11, 30, 9, 5, tzinfo=cost_review.MSK)

    def rcfg(self, **report):
        base = {"enabled": True, "weekday": 1, "time": "09:00"}
        base.update(report)
        return {"report": base}

    def test_report_goes_to_routed_chat_once(self):
        self.app = make_app(cost=self.rcfg(), routing={str(self.CHAT): ["aicost"], "555": ["study"]})
        jarvis.load_subscribers = lambda: {"chat_ids": [self.CHAT, 555]}
        self.assertTrue(cost_review.tick(jarvis.load_app_data, jarvis._aicost_send, None, self.monday))
        self.assertEqual([c for c, _ in self.texts], [self.CHAT])
        self.assertFalse(cost_review.tick(jarvis.load_app_data, jarvis._aicost_send, None, self.monday.replace(minute=6)))
        self.assertEqual(len(self.texts), 1)
        self.assertEqual(self.sent, [])

    def test_disabled_and_wrong_time_send_nothing(self):
        self.app = make_app(routing={str(self.CHAT): ["aicost"]})
        self.assertFalse(cost_review.tick(jarvis.load_app_data, jarvis._aicost_send, None, self.monday))
        self.app = make_app(cost=self.rcfg(), routing={str(self.CHAT): ["aicost"]})
        self.assertFalse(cost_review.tick(jarvis.load_app_data, jarvis._aicost_send, None, self.monday.replace(hour=8)))
        self.assertFalse(cost_review.tick(jarvis.load_app_data, jarvis._aicost_send, None, datetime(2026, 12, 2, 9, 5, tzinfo=cost_review.MSK)))
        self.assertEqual(self.texts, [])

    def test_not_routed_chat_gets_nothing_default_deny(self):
        self.app = make_app(cost=self.rcfg())
        self.assertTrue(cost_review.tick(jarvis.load_app_data, jarvis._aicost_send, None, self.monday))
        self.assertEqual(self.texts, [])
        self.assertEqual(cost_review.load_state()["lastReport"]["status"], "no_recipients")

    def test_model_mode_end_to_end(self):
        self.app = make_app(cost=self.rcfg(mode="model"), routing={str(self.CHAT): ["aicost"]})
        self.script(oai_text("Расход вырос из-за длинного хода без кэша. Включите группы.",
                             {"prompt_tokens": 1200, "completion_tokens": 120, "prompt_tokens_details": {"cached_tokens": 0}}))
        jarvis._aicost_tick(self.monday)
        text = jarvis.tg_bot.strip_tags(self.texts[0][1])
        self.assertIn("Расход вырос из-за длинного хода", text)
        expected = ai_usage.format_usd(ai_usage.cost("gpt-6-luna", 1200, 0, 120))
        self.assertIn(expected, text)
        user = json.dumps(self.sent[0][1], ensure_ascii=False)
        self.assertNotIn("<b>", user)


# ── HTTP ─────────────────────────────────────────────────────────────────────

class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._saved = (jarvis.DATA_DIR, jarvis.APP_DATA_FILE, os.environ.get("DATA_DIR"))
        os.environ["DATA_DIR"] = self.tmp.name
        jarvis.DATA_DIR = Path(self.tmp.name)
        jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
        jarvis.APP_DATA_FILE.write_text(json.dumps(make_app(routing={"7": ["aicost"]}), ensure_ascii=False), encoding="utf-8")
        write_rows(expensive_turn(time.time() - 3600, "big"))
        self._post = jarvis.requests.post
        self.srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.thread.join(timeout=3)
        self.srv.server_close()
        jarvis.requests.post = self._post
        jarvis.DATA_DIR, jarvis.APP_DATA_FILE, env = self._saved
        os.environ["DATA_DIR"] = env
        self.tmp.cleanup()

    def req(self, method, path, body=None, cookie=True):
        hdrs = {"Content-Type": "application/json"}
        if cookie:
            hdrs["Cookie"] = f"jarvis_auth={jarvis.AUTH_COOKIE_VALUE}"
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}

    def test_guest_is_rejected_and_owner_reads_analysis(self):
        for method, path in (("GET", "/api/aicost/analysis"), ("GET", "/api/aicost/turn?id=big"), ("POST", "/api/aicost/explain"),
                             ("GET", "/api/aicost/tools"), ("POST", "/api/aicost/tool"), ("POST", "/api/aicost/report")):
            code, _ = self.req(method, path, {} if method == "POST" else None, cookie=False)
            self.assertEqual(code, 401, path)
        code, j = self.req("GET", "/api/aicost/analysis?days=7&top=3")
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"])
        self.assertEqual(j["analysis"]["top"][0]["id"], "big")
        self.assertIn("estimateUsd", j["comment"])
        self.assertEqual(j["comment"]["model"], "gpt-6-luna")
        self.assertEqual(j["routing"]["recipients"], 0)
        self.assertTrue(j["skillOn"])
        self.assertIn("config", j)
        code, j = self.req("GET", "/api/aicost/turn?id=big")
        self.assertEqual(len(j["card"]["stepsList"]), 8)
        self.assertTrue(j["card"]["why"])
        self.assertFalse(self.req("GET", "/api/aicost/turn?id=net")[1]["ok"])
        code, j = self.req("GET", "/api/aicost/tools")
        self.assertEqual({t["name"] for t in j["tools"]}, cost_review.TOOL_NAMES)

    def test_explain_and_report_endpoints(self):
        jarvis.requests.post = lambda url, headers=None, json=None, timeout=None: R(
            {"choices": [{"message": {"content": "Включите кэш."}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 500, "completion_tokens": 40, "prompt_tokens_details": {"cached_tokens": 0}}})
        code, j = self.req("POST", "/api/aicost/explain", {"turnId": "big"})
        self.assertTrue(j["ok"], j)
        self.assertEqual(j["text"], "Включите кэш.")
        code, j2 = self.req("POST", "/api/aicost/explain", {"turnId": "big"})
        self.assertTrue(j2["cached"])
        code, j = self.req("POST", "/api/aicost/report", {"send": False})
        self.assertEqual(j["status"], "preview")
        code, j = self.req("POST", "/api/aicost/tool", {"name": "ai_cost_settings", "input": {}})
        self.assertIn("config", j)
        code, j = self.req("POST", "/api/aicost/tool", {"name": "plan_create", "input": {}})
        self.assertEqual(code, 400)

    def test_browser_usage_post_keeps_turn_id(self):
        code, j = self.req("POST", "/api/ai/usage", {"model": "gpt-6.1-terra", "role": "main", "func": "voice", "turn_id": "br1",
                                                     "usage": {"prompt_tokens": 100, "completion_tokens": 5}, "step": 1, "turn": True, "steps": 1})
        self.assertTrue(j["ok"])
        rows = [json.loads(ln) for ln in ai_usage.usage_path().read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual({r.get("turn") for r in rows if r.get("turn") == "br1"}, {"br1"})
        self.assertEqual(len([r for r in rows if r.get("turn") == "br1"]), 2)


if __name__ == "__main__":
    unittest.main()
