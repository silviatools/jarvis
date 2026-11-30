"""Кэш первого шага хода: липкий набор групп инструментов, постоянные группы, диагностика префикса и разбор первых шагов."""

import json
import time
import unittest

from test_assistant_loop import API_KEY, LoopBase, R, ai_diag, ai_usage, cost_review, jarvis, make_app, oai_text  # noqa: F401
import tool_groups

ALWAYS = set(tool_groups.ALWAYS)


def prefix_of(body):
    """То, что OpenAI кэширует по префиксу: инструменты и системные сообщения до истории диалога."""
    msgs = body["messages"]
    n = 0
    while n < len(msgs) and msgs[n]["role"] == "system":
        n += 1
    return json.dumps(body["tools"], ensure_ascii=False, sort_keys=True), msgs[0]["content"]


class GroupsConfigTests(unittest.TestCase):
    def test_defaults_keep_the_old_behaviour(self):
        g = ai_usage.normalize({})["groupsSticky"]
        self.assertEqual(g, {"stickyMinutes": 10, "baseGroups": [], "keepAcrossDialogs": False})
        self.assertEqual(ai_usage.normalize({"aiModels": {"groupsSticky": {"stickyMinutes": 99999}}})["groupsSticky"]["stickyMinutes"], 1440)
        self.assertEqual(ai_usage.normalize({"aiModels": {"groupsSticky": {"stickyMinutes": -5}}})["groupsSticky"]["stickyMinutes"], 0)

    def test_base_groups_are_cleaned(self):
        raw = {"aiModels": {"groupsSticky": {"baseGroups": ["mail", "mail", "Bad Name", 5, "tg_read", "x" * 80], "keepAcrossDialogs": "yes"}}}
        g = ai_usage.normalize(raw)["groupsSticky"]
        self.assertEqual(g["baseGroups"], ["mail", "tg_read"])
        self.assertFalse(g["keepAcrossDialogs"])

    def test_catalog_lists_groups_for_the_ui(self):
        groups = {x["id"]: x for x in ai_usage.catalog()["toolGroups"]}
        self.assertTrue(groups["core"]["always"])
        self.assertFalse(groups["mail"]["always"])
        self.assertTrue(groups["mail"]["title"])


class StickyTests(unittest.TestCase):
    def setUp(self):
        self._ttl = tool_groups.STICKY_TTL
        tool_groups.forget(1)
        self.addCleanup(lambda: (tool_groups.configure(self._ttl // 60), tool_groups.forget(1)))

    def turn(self, text, **kw):
        g = tool_groups.pick(text, chat_id=1, **kw)
        tool_groups.remember(1, g)
        return g

    def test_set_only_grows_inside_the_window(self):
        tool_groups.configure(30)
        a = self.turn("что в моей почте")
        b = self.turn("какая завтра погода")
        c = self.turn("спасибо")
        self.assertTrue(a < b)
        self.assertEqual(b, c)
        self.assertTrue({"mail", "weather"} <= c)

    def test_zero_minutes_means_fresh_pick_every_turn(self):
        tool_groups.configure(0)
        self.turn("что в моей почте")
        b = self.turn("какая завтра погода")
        self.assertNotIn("mail", b)
        self.assertEqual(tool_groups.sticky(1), set())

    def test_window_expires(self):
        tool_groups.configure(1)
        self.turn("что в моей почте")
        tool_groups._sticky[1] = (time.time() - 61, {"mail"})
        self.assertNotIn("mail", self.turn("какая завтра погода"))

    def test_base_groups_are_always_there_and_unknown_ones_ignored(self):
        tool_groups.configure(10)
        g = tool_groups.pick("привет", chat_id=2, base=["mail", "no_such_group"])
        self.assertEqual(g, ALWAYS | {"mail"})
        self.assertNotIn("no_such_group", g)

    def test_without_base_the_old_fallback_is_kept(self):
        self.assertEqual(tool_groups.pick("привет", chat_id=3), ALWAYS | {"bot"})


class PrefixBetweenTurnsTests(LoopBase):
    def setUp(self):
        super().setUp()
        tool_groups.forget(7)
        self.addCleanup(lambda: tool_groups.configure(10))

    def two_turns(self, groups_a, groups_b, text_b="какая завтра погода"):
        app = make_app()
        self.script(oai_text("a"))
        self.run_openai(app, text="что в моей почте", groups=groups_a)
        self.run_openai(app, text=text_b, groups=groups_b)
        return prefix_of(self.sent[0][1]), prefix_of(self.sent[1][1])

    def test_without_the_measure_different_questions_change_the_prefix(self):
        tool_groups.configure(0)
        a = tool_groups.pick("что в моей почте", chat_id=7)
        b = tool_groups.pick("какая завтра погода", chat_id=7)
        p1, p2 = self.two_turns(a, b)
        self.assertNotEqual(p1[0], p2[0])
        self.assertNotEqual(p1[1], p2[1])

    def test_base_groups_make_the_prefix_identical_for_different_questions(self):
        base = ["mail", "weather"]
        a = tool_groups.pick("что в моей почте", chat_id=7, base=base)
        b = tool_groups.pick("какая завтра погода", chat_id=7, base=base)
        p1, p2 = self.two_turns(a, b)
        self.assertEqual(p1, p2)
        self.assertIn("mail_search", p1[0])
        self.assertIn("get_weather", p1[0])

    def test_sticky_set_gives_identical_prefix_for_a_followup_question(self):
        tool_groups.configure(30)
        a = tool_groups.pick("что в моей почте и какая погода", chat_id=7)
        tool_groups.remember(7, a)
        b = tool_groups.pick("какая завтра погода", chat_id=7)
        p1, p2 = self.two_turns(a, b)
        self.assertEqual(a, b)
        self.assertEqual(p1, p2)

    def test_dynamic_part_stays_after_the_stable_prefix(self):
        base = ["mail"]
        a = tool_groups.pick("x", chat_id=7, base=base)
        app = make_app()
        self.script(oai_text("a"))
        self.run_openai(app, text="один", groups=a)
        self.run_openai(app, text="два", groups=a)
        s1, s2 = self.sent[0][1]["messages"], self.sent[1][1]["messages"]
        self.assertEqual(s1[0], s2[0])
        self.assertIn("СЕГОДНЯ", s1[1]["content"])
        self.assertEqual(self.sent[0][1]["tools"], self.sent[1][1]["tools"])


class DiagFieldsTests(LoopBase):
    def test_step_rows_carry_prefix_diagnostics_without_texts(self):
        app = make_app()
        self.script(oai_text("секретный-ответ-4242"))
        self.run_openai(app, text="секретный-вопрос-5151")
        self.run_openai(app, text="другой-вопрос")
        rows = self.diag("step")
        self.assertEqual(len(rows), 2)
        for r in rows:
            for k in ("dyn_hash", "dyn_chars", "static_head", "tools_head", "hist_first", "ckey", "ret", "prefix"):
                self.assertIn(k, r, k)
            self.assertEqual(r["ret"], "24h")
        self.assertNotIn("gap_s", rows[0]) if rows[0].get("gap_s") is None else None
        self.assertIsNotNone(rows[1].get("gap_s"))
        self.assertEqual(rows[0]["prefix"], rows[1]["prefix"])
        self.assertEqual(rows[0]["ckey"], rows[1]["ckey"])
        blob = json.dumps(cost_review.build_export(make_app(), 7), ensure_ascii=False)
        for marker in ("секретный-вопрос-5151", "секретный-ответ-4242", API_KEY):
            self.assertNotIn(marker, blob)

    def test_refused_retention_is_not_reported_as_sent(self):
        jarvis._RETENTION_REFUSED.add("gpt-6.1-terra")
        self.addCleanup(jarvis._RETENTION_REFUSED.clear)
        self.script(oai_text("a"))
        self.run_openai(make_app())
        self.assertIsNone(self.diag("step")[0].get("ret"))

    def step(self, ts, prefix, cached, inp=20000, gap=None, **kw):
        r = {"kind": "step", "ts": ts, "func": "chat", "model": "gpt-6.1-terra", "step": 1, "in": inp, "cached": cached, "prefix": prefix,
             "sys_hash": "s", "tools_hash": "t", "hist_msgs": 3, "gap_s": gap}
        r.update(kw)
        return r

    def test_prefix_stats_split_same_prefix_misses_from_changes(self):
        rows = [self.step(100, "a", 0), self.step(160, "a", 0, gap=30), self.step(220, "a", 19900, gap=30),
                self.step(280, "b", 0, gap=30), self.step(2000, "b", 0, gap=1700),
                self.step(2060, "b", 0, gap=30, hist_first="h2", hist_msgs=9)]
        rows[0]["hist_first"] = "h1"
        for r in rows[1:5]:
            r["hist_first"] = "h1"
        p = ai_diag.prefix_stats(7, rows=rows)["byFunc"][0]
        self.assertEqual(p["sameShortGap"], 3)
        self.assertEqual(p["sameShortGapMissed"], 2)
        self.assertEqual(p["sameLongGap"], 1)
        self.assertEqual(p["changes"], 1)
        self.assertEqual(p["histShifts"], 1)


def call(ts, step, inp, cached, model="gpt-6.1-terra", **kw):
    c = {"kind": "call", "ts": ts, "model": model, "role": "main", "func": "chat", "step": step, "in": inp, "cached": cached, "out": 100,
         "provider": "openai", "priced": True, "usd": ai_usage.cost(model, inp, cached, 100)}
    c.update(kw)
    return c


def turn(ts, groups, **kw):
    t = {"kind": "turn", "ts": ts, "func": "chat", "role": "main", "model": "gpt-6.1-terra", "steps": 2, "ok": True, "groups": groups}
    t.update(kw)
    return t


class FirstStepTests(unittest.TestCase):
    def build(self):
        g1, g2 = ["core", "mail"], ["core", "mail", "weather"]
        calls, turns = [], []
        spec = [  # (начало, группы, кэш первого шага)
            (1000, g1, 0),        # первый
            (1060, g1, 0),        # тот же набор, пауза 1 мин, кэша нет → same
            (1120, g2, 0),        # другой набор → groups
            (1200, g2, 20000),    # кэш сработал → warm
            (4000, g2, 0),        # пауза 46 мин → pause
        ]
        for start, g, cached in spec:
            calls.append(call(start, 1, 20000, cached))
            calls.append(call(start + 5, 2, 25000, 20000))
            turns.append(turn(start + 6, g))
        return calls, turns

    def test_buckets_and_shares(self):
        calls, turns = self.build()
        fs = cost_review.first_step_stats(calls, turns)
        b = fs["buckets"]
        self.assertEqual({k: v["turns"] for k, v in b.items()}, {"warm": 1, "first": 1, "pause": 1, "groups": 1, "same": 1})
        self.assertEqual(fs["turns"], 5)
        self.assertEqual(fs["cachePct"], round(100 * 20000 / 100000))
        self.assertEqual(fs["laterCachePct"], 80)
        self.assertGreater(fs["sharePct"], 0)
        self.assertGreater(b["same"]["ceilingUsd"], 0)
        self.assertEqual(b["warm"]["ceilingUsd"], 0)
        self.assertAlmostEqual(fs["coldUsd"], round(sum(v["usd"] for k, v in b.items() if k != "warm"), 4), places=3)

    def test_ceiling_is_not_above_the_cold_cost(self):
        calls, turns = self.build()
        fs = cost_review.first_step_stats(calls, turns)
        for k, v in fs["buckets"].items():
            self.assertLessEqual(v["ceilingUsd"], v["usd"] + 1e-9, k)

    def test_ids_join_calls_and_turns(self):
        calls = [call(100, 1, 20000, 0, turn="aaa"), call(105, 2, 22000, 20000, turn="aaa"), call(200, 1, 20000, 0, turn="bbb")]
        turns = [turn(106, ["core", "mail"], turn="aaa"), turn(201, ["core", "mail"], turn="bbb")]
        fs = cost_review.first_step_stats(calls, turns)
        self.assertEqual(fs["turns"], 2)
        self.assertEqual(fs["buckets"]["same"]["turns"], 1)

    def test_unpriced_models_give_no_ceiling(self):
        calls = [call(100, 1, 20000, 0, model="claude-sonnet-5", provider="claude", priced=False, usd=0.0),
                 call(160, 1, 20000, 0, model="claude-sonnet-5", provider="claude", priced=False, usd=0.0)]
        fs = cost_review.first_step_stats(calls, [turn(110, ["core"]), turn(170, ["core"])])
        self.assertEqual(fs["ceilingUsd"], 0)

    def test_finding_names_the_biggest_cause_and_calls_the_ceiling_a_ceiling(self):
        calls, turns = [], []
        for i in range(12):
            calls.append(call(1000 + i * 60, 1, 20000, 0))
            turns.append(turn(1006 + i * 60, ["core", "mail"]))
        fs = cost_review.first_step_stats(calls, turns)
        f = cost_review.first_step_findings(fs, cost_review._clean({}))
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["code"], "first_step_cold")
        self.assertIn("не прогноз", f[0]["text"])
        self.assertIn("sameShortGapMissed", f[0]["fix"])

    def test_no_finding_when_cache_works_or_data_is_small(self):
        calls = [call(1000 + i * 60, 1, 20000, 19900) for i in range(12)]
        turns = [turn(1006 + i * 60, ["core"]) for i in range(12)]
        fs = cost_review.first_step_stats(calls, turns)
        self.assertEqual(cost_review.first_step_findings(fs, cost_review._clean({})), [])
        small = cost_review.first_step_stats(calls[:3], turns[:3])
        self.assertEqual(cost_review.first_step_findings(small, cost_review._clean({})), [])

    def test_threshold_is_configurable(self):
        cfg = cost_review._clean({"thresholds": {"firstStepPct": 99}})
        self.assertEqual(cfg["thresholds"]["firstStepPct"], 99)
        calls, turns = [], []
        for i in range(12):
            calls.append(call(1000 + i * 60, 1, 20000, 0))
            calls.append(call(1005 + i * 60, 2, 22000, 21900))
            turns.append(turn(1006 + i * 60, ["core"]))
        fs = cost_review.first_step_stats(calls, turns)
        self.assertLess(fs["sharePct"], 99)
        self.assertEqual(cost_review.first_step_findings(fs, cfg), [])
        self.assertEqual(len(cost_review.first_step_findings(fs, cost_review._clean({"thresholds": {"firstStepPct": 10}}))), 1)

    def test_export_carries_first_step_block(self):
        data = cost_review.build_export(make_app(), 7)
        self.assertIn("firstStep", data["analysis"])
        self.assertIn("buckets", data["analysis"]["firstStep"])


if __name__ == "__main__":
    unittest.main()
