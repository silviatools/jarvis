"""PDF: полное извлечение текста, чанки без silent truncate, сквозной attach/send."""

import base64
import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
if "pyaes" not in __import__("sys").modules:
    try:
        import pyaes  # noqa: F401
    except ImportError:
        __import__("sys").modules["pyaes"] = types.ModuleType("pyaes")

import file_tools  # noqa: E402
import jarvis      # noqa: E402
import tg_bot      # noqa: E402

SAMPLE = Path("/cursor/stores/bc-01a179db-0b29-740d-8b0f-b6c8d0544c28/uploads/Проект_Домашнее_молоко.pdf")


def synth_pdf(pages_text):
    """Несколько страниц с кириллицей через build_pdf (без чужого учебного файла в git)."""
    parts = []
    for i, t in enumerate(pages_text):
        if i:
            parts.append("---")
        parts.append(f"# Раздел {i + 1}\n\n{t}")
    data, _ = file_tools.build("синтетика.pdf", "\n\n".join(parts))
    return data


class PdfReadTests(unittest.TestCase):
    def test_synth_extract_and_chunk_has_next_offset(self):
        blob = "А" * 8000
        data = synth_pdf([f"Введение {blob}", f"Метод {blob}", f"Вывод {blob}"])
        full = file_tools.read_file(data, "синтетика.pdf", limit=0)
        self.assertFalse(full["truncated"])
        self.assertGreater(full["total"], 20000)
        self.assertIn("Введение", full["text"])
        self.assertIn("Вывод", full["text"])
        part = file_tools.read_file(data, "синтетика.pdf", limit=5000, offset=0)
        self.assertTrue(part["truncated"])
        self.assertEqual(part["next_offset"], 5000)
        self.assertIn("продолжить — offset=5000", part["text"])
        self.assertIn("показано 1–5000", part["note"])
        cont = file_tools.read_file(data, "синтетика.pdf", limit=5000, offset=part["next_offset"])
        self.assertEqual(cont["offset"], 5000)
        self.assertTrue(cont["text"])
        joined = part["text"].split("\n[")[0] + cont["text"].split("\n[")[0]
        self.assertGreater(len(joined), 9000)

    def test_chunk_note_not_silent_and_hard_cap(self):
        raw = "--- стр. 1 ---\n" + ("слово " * 200)
        with patch.object(file_tools, "_READERS", {**file_tools._READERS, "pdf": lambda d: raw}):
            r = file_tools.read_file(b"%PDF", "x.pdf", limit=100, offset=0)
            self.assertTrue(r["truncated"])
            self.assertEqual(r["next_offset"], 100)
            self.assertIn("из", r["note"])

        def huge(_data):
            raise file_tools.FileToolError(
                f"в PDF больше {file_tools.READ_HARD_CAP} символов текста (99 стр.) — слишком большой для чтения целиком; "
                "разбейте документ или попросите нужный раздел")

        with patch.object(file_tools, "_READERS", {**file_tools._READERS, "pdf": huge}):
            with self.assertRaises(file_tools.FileToolError) as cm:
                file_tools.read_file(b"%PDF", "huge.pdf")
            self.assertIn("слишком большой", str(cm.exception))
            self.assertNotIn("обрезано", str(cm.exception).lower())

    @unittest.skipUnless(SAMPLE.exists(), "образец PDF не смонтирован")
    def test_sample_project_sections(self):
        data = SAMPLE.read_bytes()
        self.assertGreater(len(data), 400_000)
        r = file_tools.read_file(data, "Проект_Домашнее_молоко.pdf", limit=0)
        self.assertFalse(r["truncated"])
        text = r["text"]
        self.assertGreater(r["total"], 20000)
        self.assertGreaterEqual(text.count("--- стр."), 10)
        low = text.lower()
        for needle in ("домашнее молоко", "содержание", "идея проекта", "abc", "таблица"):
            self.assertIn(needle, low, needle)


class PdfRoundtripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._data, self._app = jarvis.DATA_DIR, jarvis.APP_DATA_FILE
        jarvis.DATA_DIR = Path(self.tmp.name)
        jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
        self.app = {
            "settings": {"aiModels": {"loop": {"fileReadChars": 8000}}},
            "studySubjects": [{"id": "s1", "name": "Управление логистикой"}],
            "studyTasks": [{"id": "t1", "subjectId": "s1", "title": "Проект", "status": "todo", "attachments": []}],
        }
        self.sent = []

        def fake_api(token, method, payload=None, files=None, timeout=30):
            self.sent.append((method, payload, files))
            return {"ok": True, "result": {"message_id": 9}}

        self._api = tg_bot.api
        tg_bot.api = fake_api
        tg_bot.set_ctx(tg_bot.Ctx("tok", 42, 1))

    def tearDown(self):
        tg_bot.set_ctx(None)
        tg_bot.api = self._api
        jarvis.DATA_DIR, jarvis.APP_DATA_FILE = self._data, self._app
        self.tmp.cleanup()

    def test_incoming_pdf_attach_create_send_read_chunks(self):
        src = SAMPLE if SAMPLE.exists() else None
        if src:
            data = src.read_bytes()
            name = "Проект_Домашнее_молоко.pdf"
        else:
            data = synth_pdf(["Идея проекта: домашнее молоко", "Таблица 1. Параметры", "Выводы по логистике"])
            name = "образец.pdf"
        tg_bot.remember_file(42, name, data)
        attached = jarvis.study_attach_file(self.app, {
            "task_id": "t1", "use_received_file": name,
        })
        self.assertTrue(attached.get("ok"), attached)
        self.assertEqual(len(self.app["studyTasks"][0]["attachments"]), 1)

        made = jarvis.study_attach_file(self.app, {
            "task_id": "t1",
            "filename": "наш_проект.pdf",
            "content": "# Наш проект\n\n## Идея\n\nАналог учебного PDF про домашнее молоко.\n\n"
                       "| Параметр | Значение |\n| --- | --- |\n| SKU | 4 |\n\n## Вывод\n\nГотово.",
            "send_to_chat": True,
        })
        self.assertTrue(made.get("ok"), made)
        self.assertTrue(made.get("sent_to_chat"))
        self.assertTrue(any(m[0] in ("sendDocument", "sendPhoto") for m in self.sent))
        names = [a["name"] for a in self.app["studyTasks"][0]["attachments"]]
        self.assertIn("наш_проект.pdf", names)

        read = jarvis.study_get_attachment(self.app, {
            "task_id": "t1", "attachment": name if src else "образец.pdf", "action": "read",
        })
        self.assertTrue(read.get("ok"), read)
        self.assertIn("молоко", read["text"].lower())
        if read.get("truncated"):
            self.assertIsNotNone(read.get("next_offset"))
            more = jarvis.study_get_attachment(self.app, {
                "task_id": "t1", "attachment": name if src else "образец.pdf",
                "action": "read", "offset": read["next_offset"],
            })
            self.assertTrue(more.get("ok"), more)
            self.assertTrue(more.get("text"))

        built = file_tools.read_file(
            (jarvis.DATA_DIR / "files" / self.app["studyTasks"][0]["attachments"][-1]["filename"]).read_bytes(),
            "наш_проект.pdf")
        self.assertIn("Наш проект", built["text"])
        self.assertIn("Вывод", built["text"])


class OpenAiTimeoutTests(unittest.TestCase):
    def setUp(self):
        self._post = jarvis.requests.post
        self.calls = []
        self.notes = []

    def tearDown(self):
        jarvis.requests.post = self._post
        tg_bot.set_ctx(None)

    def test_timeout_retries_then_success(self):
        ok = type("R", (), {
            "ok": True, "status_code": 200,
            "json": lambda self: {"choices": [{"message": {"content": "готово"}, "finish_reason": "stop"}],
                                  "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        })()

        def post(url, headers=None, json=None, timeout=None):
            self.calls.append(timeout)
            if len(self.calls) == 1:
                raise jarvis.requests.exceptions.ReadTimeout("Read timed out. (read timeout=90)")
            return ok

        jarvis.requests.post = post
        with patch.object(jarvis, "_openai_notify_retry", side_effect=lambda: self.notes.append(1)):
            with patch.object(jarvis.time, "sleep", return_value=None):
                out = jarvis._openai_step("sk", "gpt-6.1-terra", "none",
                                          [{"role": "user", "content": "привет"}], [],
                                          loop={"openaiTimeout": 90, "openaiHeavyTimeout": 240,
                                                "openaiTimeoutRetries": 1, "openaiHeavyChars": 40000})
        self.assertEqual(out["content"], "готово")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.notes, [1])

    def test_timeout_exhausted_russian_no_urllib(self):
        def post(url, headers=None, json=None, timeout=None):
            self.calls.append(timeout)
            raise jarvis.requests.exceptions.ReadTimeout(
                "HTTPSConnectionPool(host='api.openai.com', port=443): Read timed out. (read timeout=120)")

        jarvis.requests.post = post
        with patch.object(jarvis.time, "sleep", return_value=None):
            with patch.object(jarvis, "_openai_notify_retry"):
                with self.assertRaises(jarvis._AssistantError) as cm:
                    jarvis._openai_step("sk", "gpt-6.1-terra", "none",
                                        [{"role": "user", "content": "x" * 50000}], [],
                                        loop={"openaiTimeout": 90, "openaiHeavyTimeout": 240,
                                              "openaiTimeoutRetries": 1, "openaiHeavyChars": 40000})
        msg = str(cm.exception)
        self.assertIn("не ответил вовремя", msg)
        self.assertIn("2 попыток", msg)
        self.assertNotIn("HTTPSConnectionPool", msg)
        self.assertNotIn("api.openai.com", msg)
        self.assertEqual(self.calls[0], 240)  # тяжёлый вход
        self.assertEqual(len(self.calls), 2)

    def test_claude_path_untouched_by_openai_http(self):
        """Claude по-прежнему ходит своим requests.post без _openai_http."""
        seen = []

        def post(url, headers=None, json=None, timeout=None):
            seen.append((url, timeout))
            return type("R", (), {
                "ok": True, "status_code": 200,
                "json": lambda self: {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 1, "output_tokens": 1}},
            })()

        jarvis.requests.post = post
        app = {"telegramSkills": {}, "settings": {"aiModels": {"loop": {}}}}
        text, _ = jarvis._assistant_loop_claude([{"role": "user", "content": "hi"}], "k", "claude-sonnet-5",
                                                app, "", False, max_steps=1)
        self.assertEqual(text, "ok")
        self.assertTrue(any("anthropic" in u for u, _ in seen))
        self.assertEqual(seen[0][1], 60)


if __name__ == "__main__":
    unittest.main()
