"""Быстрые команды бота: хранилище, запуск по названию, навык, HTTP. Telegram и ИИ подменены."""

import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP.name

import access_testing  # noqa: E402
import jarvis  # noqa: E402
import quick_commands  # noqa: E402
import tool_groups  # noqa: E402

CHAT = 100
TITLE = "Проверка склада"
BODY = "сделай проверку альфа на складе"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def app(skills=None):
    return {"telegramSkills": skills or {},
            "settings": {"aiPresets": [{"id": "a", "name": "n", "provider": "openai", "apiKey": "k", "model": "gpt-4o"}],
                         "aiAssignments": {"voiceAssistant": "a"},
                         "aiModels": {"enabled": True, "main": {"model": "gpt-4o"}, "title": {"model": "gpt-4o"}}}}


class R:
    def __init__(self, payload):
        self.ok, self._j, self.status_code = True, payload, 200

    def json(self):
        return self._j


class QuickCommandsTest(unittest.TestCase):
    def setUp(self):
        access_testing.patch_roles(self, owners=(CHAT,))
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.dir.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        path = quick_commands.store_path()
        if path.exists():
            path.unlink()
        self.app = app()
        self._load = jarvis.load_app_data
        jarvis.load_app_data = lambda: self.app
        self.addCleanup(lambda: setattr(jarvis, "load_app_data", self._load))

    def test_seed_once_keeps_edit_and_does_not_restore_delete(self):
        quick_commands.ensure_seeded()
        cmds = quick_commands.list_commands()
        seeded = next(c for c in cmds if c["id"] == quick_commands.SEED_ID)
        self.assertEqual(seeded["title"], quick_commands.SEED_TITLE)
        self.assertEqual(_sha(seeded["text"]), _sha(quick_commands.SEED_TEXT))
        self.assertTrue(seeded["text"].startswith("Зайди через ПК"))
        quick_commands.update({"id": quick_commands.SEED_ID, "text": "новый текст без старых данных"})
        quick_commands.ensure_seeded()
        again = quick_commands.get_command(quick_commands.SEED_ID)
        self.assertEqual(again["text"], "новый текст без старых данных")
        quick_commands.delete({"id": quick_commands.SEED_ID})
        quick_commands.ensure_seeded()
        self.assertIsNone(quick_commands.get_command(quick_commands.SEED_ID))
        mode = quick_commands.store_path().stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_create_match_update_delete(self):
        created = quick_commands.create(TITLE, BODY)
        self.assertTrue(created["ok"])
        hit = quick_commands.match_invoke("  проверка СКЛАДА ")
        self.assertEqual(hit["text"], BODY)
        self.assertIsNone(quick_commands.match_invoke("проверка"))
        self.assertTrue(quick_commands.is_menu_request("/commands"))
        self.assertTrue(quick_commands.is_menu_request("быстрые команды"))
        self.assertTrue(quick_commands.is_menu_request(quick_commands.KEYBOARD_LABEL))
        self.assertFalse(quick_commands.is_menu_request(TITLE))
        self.assertEqual(quick_commands.reply_keyboard()["keyboard"][0][0]["text"], quick_commands.KEYBOARD_LABEL)
        self.assertTrue(quick_commands.reply_keyboard()["is_persistent"])
        with self.assertRaises(ValueError):
            quick_commands.create(quick_commands.KEYBOARD_LABEL, "не должно сохраниться")
        quick_commands.update({"title": TITLE, "new_title": "Склад вечером", "text": "другой текст"})
        self.assertIsNone(quick_commands.match_invoke(TITLE))
        self.assertEqual(quick_commands.match_invoke("Склад вечером")["text"], "другой текст")
        denied = quick_commands.execute("quick_cmd_delete", {"title": "Склад вечером"}, {})
        self.assertTrue(denied.get("needs_confirmation"))
        self.assertEqual(len([c for c in quick_commands.list_commands() if c["title"] == "Склад вечером"]), 1)
        gone = quick_commands.execute("quick_cmd_delete", {"title": "Склад вечером", "confirmed": True}, {})
        self.assertTrue(gone["ok"])
        self.assertIsNone(quick_commands.match_invoke("Склад вечером"))

    def test_skill_catalog_tools_prompt_and_groups(self):
        row = next(s for s in jarvis.assistant_skills_catalog() if s["id"] == "quick_commands")
        self.assertEqual(row["risk"], "write")
        self.assertTrue(row["default"])
        self.assertEqual(set(row["tools"]), quick_commands.TOOL_NAMES)
        names = {t["name"] for t in jarvis._assistant_tool_list(self.app, False)}
        self.assertTrue(quick_commands.TOOL_NAMES <= names)
        prompt = jarvis.build_assistant_system_prompt(self.app, False)
        self.assertIn("БЫСТРЫЕ КОМАНДЫ", prompt)
        self.assertIn(quick_commands.KEYBOARD_LABEL, prompt)
        self.assertIn("quick_cmd_create", prompt)
        self.assertIn(quick_commands.KEYBOARD_LABEL, row["desc"])
        self.assertEqual(tool_groups.group_of("quick_cmd_list"), "quick_commands")
        self.assertIn("quick_commands", tool_groups.pick("создай быструю команду склад"))
        self.assertEqual(tool_groups.unassigned(jarvis._assistant_tool_list(self.app, True)), [])
        off = app({"quick_commands": False})
        self.assertFalse(quick_commands.TOOL_NAMES & {t["name"] for t in jarvis._assistant_tool_list(off, False)})
        self.assertNotIn("БЫСТРЫЕ КОМАНДЫ", jarvis.build_assistant_system_prompt(off, False))
        self.assertIn("выключен", jarvis.execute_assistant_tool("quick_cmd_list", {}, off, "")["error"])
        self.assertEqual(quick_commands.voice_payload({"quick_commands": False}), {"tools": [], "prompt": ""})
        self.assertTrue(quick_commands.TOOL_NAMES <= {t["name"] for t in quick_commands.voice_payload({})["tools"]})

    def test_guest_cannot_use_tools(self):
        access_testing.patch_roles(self, default="full", owners=())
        jarvis.tg_bot.set_ctx(jarvis.tg_bot.Ctx("tok", 200, 1))
        self.addCleanup(jarvis.tg_bot.set_ctx, None)
        out = jarvis.execute_assistant_tool("quick_cmd_list", {}, self.app, "")
        self.assertIn("только владельцу", out["error"])
        names = {t["name"] for t in jarvis._assistant_tool_list(self.app, False)}
        self.assertFalse(quick_commands.TOOL_NAMES & names)

    def test_invoke_runs_stored_text_and_log_keeps_title(self):
        quick_commands.create(TITLE, BODY + " секрет-альфа")
        bodies = []

        def post(url, headers=None, json=None, timeout=None, **kw):
            bodies.append(json or {})
            if str(url).endswith("/responses"):
                return R({"status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "Готово."}]}], "usage": {}})
            return R({"choices": [{"message": {"content": "Готово."}, "finish_reason": "stop"}], "usage": {}})

        sent = []
        self.app["settings"]["aiModels"]["turnLog"] = True
        saved = (jarvis.tg_bot.send_text, jarvis.tg_bot.api, jarvis.requests.post)
        jarvis.tg_bot.send_text = lambda *a, **k: sent.append(a[2] if len(a) > 2 else k.get("text")) or [1]
        jarvis.tg_bot.api = lambda *a, **k: {}
        jarvis.requests.post = post
        try:
            jarvis.handle_assistant_message("tok", CHAT, TITLE, message_id=5)
        finally:
            jarvis.tg_bot.send_text, jarvis.tg_bot.api, jarvis.requests.post = saved
        packed = json.dumps(bodies, ensure_ascii=False)
        self.assertIn("сделай проверку альфа", packed)
        self.assertIn("секрет-альфа", packed)
        turns = Path(self.dir.name) / "jarvis_ai_turns.jsonl"
        self.assertTrue(turns.exists())
        logged = turns.read_text(encoding="utf-8")
        self.assertNotIn("секрет-альфа", logged)
        self.assertIn(TITLE, logged)

    def test_menu_does_not_call_the_model(self):
        quick_commands.ensure_seeded()
        calls = []
        sent = []
        saved = (jarvis.tg_bot.send_text, jarvis.requests.post)
        jarvis.tg_bot.send_text = lambda token, chat, text, reply_markup=None, **k: sent.append((text, reply_markup)) or [1]
        jarvis.requests.post = lambda *a, **k: calls.append(1) or R({})
        try:
            jarvis.handle_assistant_message("tok", CHAT, "быстрые команды", message_id=6)
        finally:
            jarvis.tg_bot.send_text, jarvis.requests.post = saved
        self.assertEqual(calls, [])
        self.assertTrue(sent)
        self.assertIn(quick_commands.SEED_TITLE, sent[0][0])
        buttons = sent[0][1]["inline_keyboard"]
        self.assertTrue(any(b[0]["callback_data"].startswith("qc:") for b in buttons))

    def test_keyboard_label_opens_menu(self):
        quick_commands.ensure_seeded()
        calls = []
        sent = []
        saved = (jarvis.tg_bot.send_text, jarvis.requests.post)
        jarvis.tg_bot.send_text = lambda token, chat, text, reply_markup=None, **k: sent.append((text, reply_markup)) or [1]
        jarvis.requests.post = lambda *a, **k: calls.append(1) or R({})
        try:
            jarvis.handle_assistant_message("tok", CHAT, quick_commands.KEYBOARD_LABEL, message_id=7)
        finally:
            jarvis.tg_bot.send_text, jarvis.requests.post = saved
        self.assertEqual(calls, [])
        self.assertTrue(sent)
        buttons = sent[0][1]["inline_keyboard"]
        self.assertTrue(any(b[0]["callback_data"].startswith("qc:") for b in buttons))

    def test_keyboard_installs_once_and_hides_when_skill_off(self):
        quick_commands.ensure_seeded()
        sent = []

        def post(token, method, payload):
            sent.append(payload)
            return {"ok": True, "result": {"message_id": len(sent)}}

        saved = jarvis.tg_post
        jarvis.tg_post = post
        try:
            jarvis._sync_quick_commands_keyboard("tok", CHAT)
            jarvis._sync_quick_commands_keyboard("tok", CHAT)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["reply_markup"]["keyboard"][0][0]["text"], quick_commands.KEYBOARD_LABEL)
            self.assertTrue(sent[0]["reply_markup"]["is_persistent"])
            self.assertEqual(quick_commands.keyboard_chat(), str(CHAT))
            quick_commands.create(TITLE, BODY)
            self.assertEqual(quick_commands.keyboard_chat(), str(CHAT))
            self.app["telegramSkills"] = {"quick_commands": False}
            jarvis._sync_quick_commands_keyboard("tok", CHAT)
            jarvis._sync_quick_commands_keyboard("tok", CHAT)
            self.assertEqual(len(sent), 2)
            self.assertTrue(sent[1]["reply_markup"]["remove_keyboard"])
            self.assertEqual(quick_commands.keyboard_chat(), "")
            access_testing.patch_roles(self, default="full", owners=())
            self.app["telegramSkills"] = {}
            jarvis._sync_quick_commands_keyboard("tok", 200)
            self.assertEqual(len(sent), 2)
        finally:
            jarvis.tg_post = saved
            access_testing.patch_roles(self, owners=(CHAT,))

    def test_backup_gitignore_and_http_file(self):
        quick_commands.ensure_seeded()
        ignore = Path("/agent/repos/jarvis/.gitignore").read_text(encoding="utf-8")
        self.assertIn("jarvis_quick_commands.json", ignore)
        self.assertTrue(jarvis._static_forbidden(Path("jarvis_quick_commands.json")))
        old = jarvis.DATA_DIR
        jarvis.DATA_DIR = Path(self.dir.name)
        try:
            names = zipfile.ZipFile(io.BytesIO(jarvis.build_backup_zip())).namelist()
        finally:
            jarvis.DATA_DIR = old
        self.assertIn("data/jarvis_quick_commands.json", names)
        self.assertFalse(any(n == "code/jarvis_quick_commands.json" for n in names))


class QuickCommandsHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = self.tmp.name
        self._paths = (jarvis.DATA_DIR, jarvis.APP_DATA_FILE)
        jarvis.DATA_DIR = Path(self.tmp.name)
        jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
        jarvis.save_app_data(app())
        self.srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.thread.join(timeout=3)
        self.srv.server_close()
        jarvis.DATA_DIR, jarvis.APP_DATA_FILE = self._paths
        if self._env is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self._env
        self.tmp.cleanup()

    def req(self, method, path, body=None, cookie=False):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if cookie:
            headers["Cookie"] = f"jarvis_auth={jarvis.AUTH_COOKIE_VALUE}"
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_settings_crud_requires_login(self):
        code, _ = self.req("GET", "/api/quick-commands")
        self.assertEqual(code, 401)
        code, listed = self.req("GET", "/api/quick-commands", cookie=True)
        self.assertEqual(code, 200)
        self.assertTrue(any(c["title"] == quick_commands.SEED_TITLE for c in listed["commands"]))
        code, created = self.req("POST", "/api/quick-commands", {"title": TITLE, "text": BODY}, cookie=True)
        self.assertEqual(code, 200, created)
        self.assertTrue(created["ok"])
        cid = created["command"]["id"]
        code, updated = self.req("POST", "/api/quick-commands/update",
                                 {"id": cid, "new_title": "Склад 2", "text": "новый текст"}, cookie=True)
        self.assertTrue(updated["ok"], updated)
        code, tools = self.req("GET", "/api/quick-commands/tools", cookie=True)
        self.assertIn("quick_cmd_create", {t["name"] for t in tools["tools"]})
        code, gone = self.req("POST", "/api/quick-commands/delete", {"id": cid}, cookie=True)
        self.assertTrue(gone["ok"])
        code, listed = self.req("GET", "/api/quick-commands", cookie=True)
        self.assertFalse(any(c["id"] == cid for c in listed["commands"]))


if __name__ == "__main__":
    unittest.main()
