"""Чтение фото, уже присланных в текущий чат с ботом. Telegram и ИИ подменены."""
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import access_testing
import dialog_images
import jarvis
import tg_bot as bot
import tool_groups

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
JPEG2 = b"\xff\xd8\xff\xe0" + b"\x11" * 24
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class R:
    def __init__(self, payload):
        self.ok, self._j, self.status_code = True, payload, 200

    def json(self):
        return self._j


def app(skills=None):
    return {"telegramSkills": skills or {},
            "settings": {"aiPresets": [{"id": "a", "name": "n", "provider": "openai", "apiKey": "k", "model": "gpt-4o"}],
                         "aiAssignments": {"voiceAssistant": "a"},
                         "aiModels": {"enabled": True, "main": {"model": "gpt-4o"}, "title": {"model": "gpt-4o"}}}}


class DialogImagesTest(unittest.TestCase):
    def setUp(self):
        access_testing.patch_roles(self, owners=(100,))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self._bot_dir = bot.DATA_DIR
        bot.DATA_DIR = Path(self.tmp.name)
        self.addCleanup(lambda: setattr(bot, "DATA_DIR", self._bot_dir))
        self.app = app()
        self._load = jarvis.load_app_data
        jarvis.load_app_data = lambda: self.app
        self.addCleanup(lambda: setattr(jarvis, "load_app_data", self._load))
        bot.reset(100)
        bot.reset(200)
        bot.set_ctx(None)
        self.addCleanup(bot.set_ctx, None)

    def test_history_keeps_text_bytes_are_cached_separately(self):
        import sqlite3
        import tg_history
        tg_history.record(100, 11, "user", "задачи [фото]")
        with sqlite3.connect(tg_history.store_path()) as db:
            cols = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        self.assertNotIn("bytes", cols)
        self.assertNotIn("file_id", cols)
        dialog_images.remember(100, JPEG, name="photo_11.jpg", message_id=11, file_id="AgAD", caption="список")
        listed = dialog_images.list_images(100)
        self.assertEqual(listed[0]["id"], "m11")
        self.assertEqual(listed[0]["caption"], "список")
        self.assertEqual(dialog_images.list_images(200), [])
        blob = dialog_images._blob_path("100", "m11").read_bytes()
        self.assertEqual(blob, JPEG)
        self.assertEqual(oct(dialog_images.store_path().stat().st_mode & 0o777), "0o600")

    def test_extract_photo_is_remembered_for_later_turns(self):
        bot._recent_files.clear()
        msg = {"message_id": 7, "chat": {"id": 100}, "caption": "задачи",
               "photo": [{"file_id": "full", "file_size": 40, "width": 80, "height": 80}]}
        with patch.object(bot, "download_photo", return_value=JPEG):
            text, images, error = bot.extract_attachments("token", msg)
        self.assertIsNone(error)
        self.assertEqual(text, "задачи")
        self.assertEqual(base64.b64decode(images[0]["b64"]), JPEG)
        self.assertEqual(dialog_images.list_images(100)[0]["name"], "photo_7.jpg")

    def test_skill_toggle_tools_prompt_and_groups(self):
        row = next(s for s in jarvis.assistant_skills_catalog() if s["id"] == "dialog_images")
        self.assertTrue(row["default"])
        self.assertEqual(row["risk"], "read")
        self.assertEqual(set(row["tools"]), dialog_images.TOOL_NAMES)
        names = {t["name"] for t in jarvis._assistant_tool_list(self.app, False)}
        self.assertTrue(dialog_images.TOOL_NAMES <= names)
        prompt = jarvis.build_assistant_system_prompt(self.app)
        self.assertIn("ФОТО ИЗ ЭТОГО ЧАТА С БОТОМ", prompt)
        self.assertIn("учитывай все документы", prompt.lower())
        self.assertEqual(tool_groups.group_of("dialog_read_image"), "dialog_images")
        self.assertIn("dialog_images", tool_groups.ALWAYS)
        self.assertEqual(tool_groups.unassigned(jarvis._assistant_tool_list(self.app, True)), [])
        self.app["telegramSkills"]["dialog_images"] = False
        hidden = {t["name"] for t in jarvis._assistant_tool_list(self.app, False)}
        self.assertFalse(dialog_images.TOOL_NAMES & hidden)
        self.assertNotIn("ФОТО ИЗ ЭТОГО ЧАТА С БОТОМ", jarvis.build_assistant_system_prompt(self.app))
        bot.set_ctx(bot.Ctx("tok", 100, 9))
        refused = jarvis.execute_assistant_tool("dialog_images_list", {}, self.app, "")
        self.assertIn("выключен", refused["error"])

    def test_list_and_read_stay_in_current_bot_chat(self):
        dialog_images.remember(100, JPEG, name="photo_1.jpg", message_id=1)
        dialog_images.remember(200, JPEG2, name="photo_2.jpg", message_id=2)
        self.assertEqual(dialog_images.execute("dialog_images_list", {}, {}, None)["error"][:4], "Фото")
        bot.set_ctx(bot.Ctx("tok", 100, 3))
        listed = jarvis.execute_assistant_tool("dialog_images_list", {}, self.app, "")
        self.assertEqual([i["id"] for i in listed["images"]], ["m1"])
        self.assertNotIn("chat_id", json.dumps(listed))
        foreign = jarvis.execute_assistant_tool("dialog_images_list", {"chat_id": 200}, self.app, "")
        self.assertIn("неизвестные параметры", foreign["error"])
        with dialog_images.vision_scope(True):
            seen = jarvis.execute_assistant_tool("dialog_read_image", {"id": "m1"}, self.app, "")
        self.assertTrue(seen["seen"])
        self.assertEqual(base64.b64decode(seen["_image"]["b64"]), JPEG)
        missing = jarvis.execute_assistant_tool("dialog_read_image", {"id": "m2"}, self.app, "")
        self.assertFalse(missing["ok"])
        with dialog_images.vision_scope(False):
            blind = jarvis.execute_assistant_tool("dialog_read_image", {}, self.app, "")
        self.assertIn("не смотрит фото", blind["unread"])
        self.assertNotIn("_image", blind)

    def test_missing_bytes_are_downloaded_again_by_file_id(self):
        dialog_images.remember(100, JPEG, name="photo_5.jpg", message_id=5, file_id="FILE5")
        dialog_images._blob_path("100", "m5").unlink()
        bot.set_ctx(bot.Ctx("tok", 100, 6))
        with dialog_images.vision_scope(True), \
             patch.object(bot, "download_file", return_value=JPEG) as download:
            seen = jarvis.execute_assistant_tool("dialog_read_image", {"id": "m5"}, self.app, "")
        download.assert_called_once()
        self.assertEqual(download.call_args[0][1], "FILE5")
        self.assertEqual(base64.b64decode(seen["_image"]["b64"]), JPEG)

    def test_followup_about_documents_gets_the_previous_screenshot(self):
        dialog_images.remember(100, JPEG, name="photo_11.jpg", message_id=11, caption="задачи")
        bodies = []

        def post(url, headers=None, json=None, timeout=None, **kw):
            bodies.append(json or {})
            if str(url).endswith("/responses"):
                return R({"status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "По скрину сумма 1500."}]}],
                    "usage": {}})
            return R({"choices": [{"message": {"content": "По скрину сумма 1500."}, "finish_reason": "stop"}],
                      "usage": {}})

        bot.start_dialog(100, "Задачи")
        with bot.chat_lock(100):
            hist = bot.history_for(100)
            hist.append({"role": "user", "content": "сколько заплатить [фото]"})
            hist.append({"role": "assistant", "content": "по видимой части"})
            bot.touch(100)
        saved = (bot.send_text, bot.api, jarvis.requests.post)
        bot.send_text = lambda *a, **k: [1]
        bot.api = lambda *a, **k: {}
        jarvis.requests.post = post
        try:
            jarvis._handle_assistant_message("tok", 100, "учитывай все документы", [], 12)
        finally:
            bot.send_text, bot.api, jarvis.requests.post = saved
        packed = json.dumps(bodies[-1], ensure_ascii=False)
        self.assertIn(base64.b64encode(JPEG).decode(), packed)
        self.assertIn("уже есть изображения", packed)
        self.assertNotIn("пришли их сюда", packed)

    def test_unrelated_followup_does_not_resend_image_bytes(self):
        dialog_images.remember(100, JPEG, name="photo_11.jpg", message_id=11)
        bodies = []

        def post(url, headers=None, json=None, timeout=None, **kw):
            bodies.append(json or {})
            return R({"choices": [{"message": {"content": "Ясно."}, "finish_reason": "stop"}], "usage": {}})

        bot.start_dialog(100, "Задачи")
        with bot.chat_lock(100):
            hist = bot.history_for(100)
            hist.append({"role": "user", "content": "сколько заплатить [фото]"})
            hist.append({"role": "assistant", "content": "по видимой части"})
            bot.touch(100)
        saved = (bot.send_text, bot.api, jarvis.requests.post)
        bot.send_text = lambda *a, **k: [1]
        bot.api = lambda *a, **k: {}
        jarvis.requests.post = post
        try:
            jarvis._handle_assistant_message("tok", 100, "какая завтра погода", [], 13)
        finally:
            bot.send_text, bot.api, jarvis.requests.post = saved
        packed = json.dumps(bodies[-1], ensure_ascii=False)
        self.assertNotIn(base64.b64encode(JPEG).decode(), packed)
        self.assertIn("уже есть изображения", packed)

    def test_loop_reads_saved_image_through_the_tool(self):
        dialog_images.remember(100, PNG, name="scan.png", message_id=8)
        bot.set_ctx(bot.Ctx("tok", 100, 9))
        bodies = []

        def post(url, headers=None, json=None, timeout=None, **kw):
            bodies.append(json or {})
            if len(bodies) == 1:
                return R({"content": [{"type": "tool_use", "id": "t1", "name": "dialog_read_image", "input": {"id": "m8"}}],
                          "stop_reason": "tool_use", "usage": {}})
            return R({"content": [{"type": "text", "text": "На скрине задачи."}], "stop_reason": "end_turn", "usage": {}})

        claude = app()
        claude["settings"]["aiPresets"][0].update(provider="claude", model="claude-sonnet-5", apiKey="k")
        with patch.object(jarvis.requests, "post", side_effect=post):
            text, _ = jarvis._assistant_loop_claude(
                [{"role": "user", "content": "что на скрине"}], "k", "claude-sonnet-5", claude, "", False)
        self.assertIn("задачи", text)
        dumped = json.dumps(bodies[1], ensure_ascii=False)
        self.assertIn(base64.b64encode(PNG).decode(), dumped)

    def test_backup_and_gitignore(self):
        ignore = Path(".gitignore").read_text(encoding="utf-8")
        self.assertIn("jarvis_dialog_images.json", ignore)
        self.assertIn("jarvis_dialog_images/", ignore)
        self.assertTrue(jarvis._static_forbidden(Path("jarvis_dialog_images.json")))
        self.assertTrue(jarvis._static_forbidden(Path("data") / "jarvis_dialog_images" / "100" / "m1"))
