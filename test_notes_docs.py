"""Документы в Заметках: хранение, файлы, навык ассистента, страница."""

import base64
import io
import json
import os
import shutil
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

import jarvis
import notes_docs
import tool_groups


def _png(w, h, rgb):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = _png(96, 64, (30, 90, 180))
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
MP4 = struct.pack(">I", 24) + b"ftyp" + b"isom" + b"\x00\x00\x00\x00" + b"isom"
HTML_FILE = "<html><script>alert(1)</script><p>секрет</p></html>".encode()
DIRTY = (
    '<p>Привет <b>мир</b></p><script>alert(1)</script>'
    '<img src="https://evil.test/a.png" onerror="x">'
    '<a href="javascript:alert(1)">плохо</a>'
    '<a href="https://example.com/note">ссылка</a>'
)


class Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.ok = status_code < 400

    def json(self):
        return self._payload


def app(**extra):
    base = {"telegramSkills": {}, "knowledgeNotes": [], "settings": {}}
    base.update(extra)
    return base


class NotesStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = self.tmp.name

    def tearDown(self):
        if self._env is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self._env
        self.tmp.cleanup()

    def test_rich_text_is_sanitized_and_searchable(self):
        code, created = notes_docs.create_doc({"title": "Отпуск", "html": DIRTY})
        self.assertEqual(code, 200, created)
        doc = created["doc"]
        self.assertIn("<b>мир</b>", doc["html"])
        self.assertIn("https://example.com/note", doc["html"])
        self.assertNotIn("script", doc["html"])
        self.assertNotIn("onerror", doc["html"])
        self.assertNotIn("javascript:", doc["html"])
        self.assertNotIn("evil.test", doc["html"])
        self.assertIn("Привет", doc["html"])
        found = notes_docs.search_result("привет мир")
        self.assertEqual(found["count"], 1)
        self.assertEqual(found["docs"][0]["id"], doc["id"])
        self.assertNotIn("alert", found["docs"][0]["excerpt"])
        code, huge = notes_docs.create_doc({"title": "большой", "html": "а" * (notes_docs.MAX_HTML + 1)})
        self.assertEqual(code, 400, huge)

    def test_files_roundtrip_and_delete_removes_bytes(self):
        _, created = notes_docs.create_doc({"title": "Сканы", "html": "<p>договор</p>"})
        doc_id = created["doc"]["id"]
        code, image = notes_docs.save_file(doc_id, "море.png", "png", PNG)
        self.assertEqual(code, 200, image)
        self.assertEqual(image["file"]["kind"], "image")
        code, video = notes_docs.save_file(doc_id, "клип.mp4", "mp4", MP4)
        self.assertEqual(code, 200, video)
        self.assertEqual(video["file"]["kind"], "video")
        code, other = notes_docs.save_file(doc_id, "заметка.txt", "txt", "черновик".encode())
        self.assertEqual(code, 200, other)
        self.assertEqual(other["file"]["kind"], "file")
        self.assertEqual(other["file"]["mime"], "application/octet-stream")
        code, page = notes_docs.save_file(doc_id, "page.html", "html", HTML_FILE)
        self.assertEqual(code, 200, page)
        self.assertNotEqual(page["file"]["mime"], "text/html")
        opened = notes_docs.open_file(image["file"]["id"])
        self.assertEqual(opened[0].read_bytes(), PNG)
        self.assertIsNone(notes_docs.open_file("../jarvis_notes.json"))
        self.assertEqual(notes_docs.save_file("../x", "a.png", "png", PNG)[0], 400)
        self.assertEqual(notes_docs.save_file(doc_id, "пусто.png", "png", b"")[0], 400)
        code, pdf = notes_docs.save_file(doc_id, "бланк.pdf", "pdf", PDF)
        self.assertEqual(code, 200)
        self.assertEqual(pdf["file"]["mime"], "application/pdf")
        hit = notes_docs.search_result("заметка.txt")
        self.assertEqual(hit["docs"][0]["id"], doc_id)
        code, removed = notes_docs.remove_file(other["file"]["id"])
        self.assertEqual(code, 200, removed)
        self.assertFalse(any(f["id"] == other["file"]["id"] for f in removed["doc"]["files"]))
        self.assertEqual(notes_docs.delete_doc(doc_id)[0], 200)
        self.assertEqual(notes_docs.list_docs()["docs"], [])
        self.assertFalse(notes_docs.files_dir().exists() and any(notes_docs.files_dir().rglob("*")))

    def test_read_picks_one_and_asks_when_several(self):
        notes_docs.create_doc({"title": "Отпуск море", "html": "<p>В июне едем на море, билеты куплены.</p>"})
        second = notes_docs.create_doc({"title": "Отпуск горы", "html": "<p>В августе горы.</p>"})[1]["doc"]
        one = jarvis.execute_assistant_tool("notes_read", {"query": "Отпуск море"}, app(), "")
        self.assertEqual(one["doc"]["title"], "Отпуск море")
        self.assertIn("билеты", one["doc"]["text"])
        self.assertNotIn("html", one["doc"])
        many = jarvis.execute_assistant_tool("notes_read", {"query": "отпуск"}, app(), "")
        self.assertTrue(many.get("needs_clarification"), many)
        self.assertGreaterEqual(len(many["docs"]), 2)
        self.assertNotIn("text", many["docs"][0])
        by_id = jarvis.execute_assistant_tool("notes_read", {"id": second["id"]}, app(), "")
        self.assertIn("горы", by_id["doc"]["text"])
        self.assertEqual(by_id["doc"]["files"], [])
        long_html = "<p>" + ("слово " * 4000) + "</p>"
        long_doc = notes_docs.create_doc({"title": "Длинный", "html": long_html})[1]["doc"]
        read = notes_docs.read_result(long_doc["id"], "")
        self.assertTrue(read["doc"]["truncated"])
        self.assertEqual(len(read["doc"]["text"]), notes_docs.READ_LIMIT)

    def test_skill_off_hides_tools_prompt_and_refuses(self):
        off = app(telegramSkills={"notes_docs": False})
        names = {t["name"] for t in jarvis._assistant_tool_list(off, False)}
        self.assertFalse(names & notes_docs.TOOL_NAMES)
        prompt = jarvis.build_assistant_system_prompt(off, False)
        self.assertNotIn("ДОКУМЕНТЫ В ЗАМЕТКАХ", prompt)
        self.assertIn("выключен", jarvis.execute_assistant_tool("notes_search", {"query": "отпуск"}, off, "")["error"])
        self.assertIn("выключен", jarvis.execute_assistant_tool("notes_create", {"text": "номер 1"}, off, "")["error"])
        self.assertNotIn("notes_create", jarvis.build_assistant_system_prompt(off, False))
        on = app()
        prompt = jarvis.build_assistant_system_prompt(on, False)
        self.assertIn("ДОКУМЕНТЫ В ЗАМЕТКАХ", prompt)
        self.assertIn("notes_create", prompt)
        self.assertIn("в базу данных", prompt)
        self.assertIn("notes_read", {t["name"] for t in jarvis._assistant_tool_list(on, False)})
        self.assertIn("notes_create", {t["name"] for t in jarvis._assistant_tool_list(on, False)})
        self.assertNotIn("ДОКУМЕНТЫ В ЗАМЕТКАХ", jarvis.build_assistant_system_prompt(on, False, groups={"weather"}))
        self.assertIn("ДОКУМЕНТЫ В ЗАМЕТКАХ", jarvis.build_assistant_system_prompt(on, False, groups={"notes"}))
        quiet = {t["name"] for t in tool_groups.filter_tools(jarvis._assistant_tool_list(on, False), {"core", "weather"})}
        self.assertNotIn("notes_search", quiet)
        loud = {t["name"] for t in tool_groups.filter_tools(
            jarvis._assistant_tool_list(on, False), tool_groups.pick("найди в заметках про отпуск"))}
        self.assertIn("notes_search", loud)
        self.assertIn("notes_read", loud)
        save = {t["name"] for t in tool_groups.filter_tools(
            jarvis._assistant_tool_list(on, False), tool_groups.pick("запиши номер 1975238"))}
        self.assertIn("notes_create", save)
        self.assertIn("notes_update", save)
        self.assertNotIn("notes", tool_groups.pick("какая погода завтра"))
        self.assertNotIn("notes", tool_groups.pick("документация к серверу"))
        self.assertIn("notes", tool_groups.pick("прочитай документ про отпуск"))
        self.assertIn("notes", tool_groups.pick("запиши номер обращения"))
        self.assertEqual(tool_groups.unassigned(jarvis._assistant_tool_list(on, True)), [])
        row = next(s for s in jarvis.assistant_skills_catalog() if s["id"] == "notes_docs")
        self.assertEqual(row["tools"], ["notes_search", "notes_read", "notes_create", "notes_update", "notes_delete"])
        self.assertEqual(row["risk"], "write")
        self.assertTrue(row["default"])
        self.assertEqual(set(row["tools"]), notes_docs.TOOL_NAMES)
        voice = notes_docs.voice_payload({})
        self.assertEqual({t["name"] for t in voice["tools"]}, notes_docs.TOOL_NAMES)
        self.assertIn("notes_create", voice["prompt"])

    def test_create_update_delete_and_honesty(self):
        created = jarvis.execute_assistant_tool(
            "notes_create", {"title": "Обращение", "text": "номер 1975238"}, app(), "")
        self.assertTrue(created.get("ok"), created)
        self.assertTrue(created.get("saved"))
        self.assertTrue(created.get("created"))
        doc_id = created["doc"]["id"]
        self.assertTrue(doc_id)
        self.assertIn("1975238", created["doc"]["excerpt"])
        stored = notes_docs.list_docs()["docs"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["id"], doc_id)
        read = jarvis.execute_assistant_tool("notes_read", {"id": doc_id}, app(), "")
        self.assertIn("1975238", read["doc"]["text"])
        empty = jarvis.execute_assistant_tool("notes_create", {"title": "пусто"}, app(), "")
        self.assertFalse(empty.get("ok"))
        self.assertFalse(empty.get("saved"))
        self.assertEqual(len(notes_docs.list_docs()["docs"]), 1)
        notes_docs.create_doc({"title": "Другое", "html": "<p>иное</p>"})
        many = jarvis.execute_assistant_tool("notes_update", {"query": "е", "text": "x"}, app(), "")
        self.assertTrue(many.get("needs_clarification"), many)
        self.assertGreaterEqual(len(many["docs"]), 2)
        appended = jarvis.execute_assistant_tool(
            "notes_update", {"id": doc_id, "text": "статус: принято", "append": True}, app(), "")
        self.assertTrue(appended.get("ok"), appended)
        self.assertTrue(appended.get("saved"))
        self.assertFalse(appended.get("created"))
        again = notes_docs.read_result(doc_id, "")
        self.assertIn("1975238", again["doc"]["text"])
        self.assertIn("принято", again["doc"]["text"])
        ask = jarvis.execute_assistant_tool("notes_delete", {"id": doc_id}, app(), "")
        self.assertTrue(ask.get("needs_confirmation"))
        self.assertEqual(len(notes_docs.list_docs()["docs"]), 2)
        gone = jarvis.execute_assistant_tool("notes_delete", {"id": doc_id, "confirmed": True}, app(), "")
        self.assertTrue(gone.get("ok"), gone)
        self.assertTrue(gone.get("deleted"))
        left = {d["title"] for d in notes_docs.list_docs()["docs"]}
        self.assertEqual(left, {"Другое"})
        state = app(knowledgeNotes=[])
        db = jarvis.create_record_generic(state, "knowledgeNotes", {"title": "факт", "text": "это база"})
        self.assertTrue(db.get("ok"), db)
        self.assertEqual(state["knowledgeNotes"][0]["text"], "это база")
        self.assertEqual(len(notes_docs.list_docs()["docs"]), 1)
        self.assertIn("в базу данных", jarvis.build_assistant_system_prompt(app(), False))

    def test_conversation_writes_inquiry_to_notes(self):
        steps = [
            {"type": "tool_use", "id": "t1", "name": "notes_create",
             "input": {"title": "Обращение", "text": "номер обращения 1975238"}},
            {"type": "text", "text": "Записал в Заметки: номер обращения 1975238."},
        ]
        seen = []

        def post(url, headers=None, json=None, timeout=None, **kw):
            body = json or {}
            seen.append({t.get("name") for t in (body.get("tools") or [])})
            step = steps.pop(0)
            return Resp({"content": [step], "stop_reason": "end_turn" if step["type"] == "text" else "tool_use", "usage": {}})

        state = app()
        with patch.object(jarvis.requests, "post", side_effect=post):
            text, _links = jarvis._assistant_loop_claude(
                [{"role": "user", "content": "Запиши номер обращения 1975238"}],
                "k", "claude-test", state, "", False)
        self.assertIn("notes_create", seen[0])
        self.assertIn("Заметки", text)
        docs = notes_docs.list_docs()["docs"]
        self.assertEqual(len(docs), 1)
        self.assertIn("1975238", docs[0]["excerpt"])
        self.assertEqual(state.get("knowledgeNotes") or [], [])

    def test_failed_write_is_not_reported_as_saved(self):
        steps = [
            {"type": "tool_use", "id": "t1", "name": "notes_create", "input": {"title": "пусто"}},
            {"type": "text", "text": "Не записал: нет текста."},
        ]

        def post(url, headers=None, json=None, timeout=None, **kw):
            step = steps.pop(0)
            return Resp({"content": [step], "stop_reason": "end_turn" if step["type"] == "text" else "tool_use", "usage": {}})

        with patch.object(jarvis.requests, "post", side_effect=post):
            text, _links = jarvis._assistant_loop_claude(
                [{"role": "user", "content": "Запиши"}],
                "k", "claude-test", app(), "", False)
        self.assertIn("Не записал", text)
        self.assertEqual(notes_docs.list_docs()["docs"], [])

    def test_conversation_searches_then_reads(self):
        created = notes_docs.create_doc({"title": "Отпуск", "html": "<p>В июне море, билеты куплены.</p>"})[1]["doc"]
        steps = [
            {"type": "tool_use", "id": "t1", "name": "notes_search", "input": {"query": "отпуск"}},
            {"type": "tool_use", "id": "t2", "name": "notes_read", "input": {"id": created["id"]}},
            {"type": "text", "text": "В июне море, билеты куплены."},
        ]
        seen = []

        def post(url, headers=None, json=None, timeout=None, **kw):
            body = json or {}
            seen.append({t.get("name") for t in (body.get("tools") or [])})
            step = steps.pop(0)
            return Resp({"content": [step], "stop_reason": "end_turn" if step["type"] == "text" else "tool_use", "usage": {}})

        with patch.object(jarvis.requests, "post", side_effect=post):
            text, _links = jarvis._assistant_loop_claude(
                [{"role": "user", "content": "Что у меня в заметках про отпуск?"}],
                "k", "claude-test", app(), "", False)
        self.assertIn("море", text)
        self.assertIn("notes_search", seen[0])
        self.assertIn("notes_read", seen[0])

    def test_read_text_pdf_photo_and_binary(self):
        _, created = notes_docs.create_doc({"title": "Папка", "html": "<p>заметка</p>"})
        doc_id = created["doc"]["id"]
        notes_docs.save_file(doc_id, "заметка.txt", "txt", "билеты куплены".encode())
        notes_docs.save_file(doc_id, "скан.png", "png", PNG)
        notes_docs.save_file(doc_id, "ещё.png", "png", _png(8, 8, (9, 9, 9)))
        notes_docs.save_file(doc_id, "ролик.mp4", "mp4", MP4)
        notes_docs.save_file(doc_id, "blob.bin", "bin", b"\x00\x01\x02")
        notes_docs.save_file(doc_id, "бланк.pdf", "pdf", PDF)
        real_read = notes_docs.file_tools.read_file
        pdf_calls = []

        def read_file(data, name, limit=60000, offset=0, sheet=None):
            if str(name).endswith(".pdf"):
                pdf_calls.append((data, name, limit))
                return {"text": "строка из pdf", "truncated": False, "format": "pdf"}
            return real_read(data, name, limit)

        with patch.object(notes_docs.file_tools, "read_file", side_effect=read_file):
            with notes_docs.vision_scope(True):
                seen = notes_docs.read_result(doc_id, "")
        self.assertEqual(pdf_calls[0][0], PDF)
        self.assertEqual(pdf_calls[0][1], "бланк.pdf")
        files = {f["name"]: f for f in seen["doc"]["files"]}
        self.assertEqual(files["заметка.txt"]["text"], "билеты куплены")
        self.assertEqual(files["бланк.pdf"]["text"], "строка из pdf")
        self.assertNotIn("html", seen["doc"])
        self.assertTrue(files["скан.png"].get("seen"))
        self.assertNotIn("unread", files["скан.png"])
        self.assertIn(files["ещё.png"]["id"], files["ещё.png"]["note"])
        self.assertNotIn("_image", files["скан.png"])
        self.assertEqual(base64.b64decode(seen["_image"]["b64"]), PNG)
        self.assertEqual(seen["_image"]["media_type"], "image/png")
        with notes_docs.vision_scope(True):
            ambiguous = notes_docs.read_result(doc_id, "", "png")
        self.assertTrue(ambiguous.get("needs_clarification"), ambiguous)
        self.assertNotIn("_image", ambiguous)
        self.assertIn("не читаются", files["ролик.mp4"]["unread"])
        self.assertIn("не прочитать", files["blob.bin"]["unread"])
        with notes_docs.vision_scope(True):
            second = notes_docs.read_result(doc_id, "", files["ещё.png"]["id"])
        self.assertEqual(base64.b64decode(second["_image"]["b64"]), _png(8, 8, (9, 9, 9)))
        self.assertTrue(any(f.get("seen") and f["name"] == "ещё.png" for f in second["doc"]["files"]))
        self.assertFalse(any(f.get("seen") for f in second["doc"]["files"] if f["name"] == "скан.png"))
        plain = jarvis.execute_assistant_tool("notes_read", {"id": doc_id}, app(), "")
        self.assertNotIn("_image", plain)
        png = next(f for f in plain["doc"]["files"] if f["name"] == "скан.png")
        self.assertIn("не смотрит фото", png["unread"])
        with patch.object(notes_docs.file_tools, "read_file", side_effect=notes_docs.file_tools.FileToolError("в PDF нет текстового слоя")):
            with notes_docs.vision_scope(False):
                broken = notes_docs.read_result(doc_id, "", "бланк.pdf")
        pdf = next(f for f in broken["doc"]["files"] if f["name"] == "бланк.pdf")
        self.assertIn("текстового слоя", pdf["unread"])
        self.assertNotIn("text", pdf)
        self.assertTrue(jarvis.ai_usage.supports_vision("claude-sonnet-5"))
        self.assertTrue(jarvis.ai_usage.supports_vision("gpt-4o"))
        self.assertFalse(jarvis.ai_usage.supports_vision("blind-local"))
        self.assertFalse(jarvis.ai_usage.supports_vision(""))

    def test_loop_passes_photo_only_when_model_can_see(self):
        _, created = notes_docs.create_doc({"title": "Море", "html": "<p>июнь</p>"})
        doc_id = created["doc"]["id"]
        notes_docs.save_file(doc_id, "sea.png", "png", PNG)
        bodies = []

        def post(url, headers=None, json=None, timeout=None, **kw):
            bodies.append(json or {})
            if len(bodies) == 1:
                return Resp({"content": [{"type": "tool_use", "id": "t1", "name": "notes_read", "input": {"id": doc_id}}],
                             "stop_reason": "tool_use", "usage": {}})
            return Resp({"content": [{"type": "text", "text": "На фото море."}], "stop_reason": "end_turn", "usage": {}})

        with patch.object(jarvis.requests, "post", side_effect=post):
            text, _ = jarvis._assistant_loop_claude(
                [{"role": "user", "content": "что на фото в заметке"}], "k", "claude-test", app(), "", False)
        self.assertIn("море", text)
        blob = json.dumps(bodies[1], ensure_ascii=False)
        self.assertIn(base64.b64encode(PNG).decode(), blob)
        self.assertNotIn(base64.b64encode(PNG).decode(), json.dumps(bodies[1]["messages"][-1]["content"][0]["content"][0]))

        blind = []

        def post_blind(url, headers=None, json=None, timeout=None, **kw):
            blind.append(json or {})
            if len(blind) == 1:
                return Resp({"content": [{"type": "tool_use", "id": "t1", "name": "notes_read", "input": {"id": doc_id}}],
                             "stop_reason": "tool_use", "usage": {}})
            return Resp({"content": [{"type": "text", "text": "Фото не разобрать."}], "stop_reason": "end_turn", "usage": {}})

        with patch.object(jarvis.requests, "post", side_effect=post_blind):
            jarvis._assistant_loop_claude(
                [{"role": "user", "content": "что на фото"}], "k", "blind-local", app(), "", False)
        dumped = json.dumps(blind[1], ensure_ascii=False)
        self.assertNotIn(base64.b64encode(PNG).decode(), dumped)
        self.assertIn("не смотрит фото", dumped)

        oai = []
        args = json.dumps({"id": doc_id})

        def post_oai(url, headers=None, json=None, timeout=None, **kw):
            oai.append(json or {})
            if len(oai) == 1:
                return Resp({"choices": [{"message": {"content": "", "tool_calls": [{
                    "id": "c1", "type": "function",
                    "function": {"name": "notes_read", "arguments": args},
                }]}, "finish_reason": "tool_calls"}], "usage": {}})
            return Resp({"choices": [{"message": {"content": "вижу"}, "finish_reason": "stop"}], "usage": {}})

        with patch.object(jarvis.requests, "post", side_effect=post_oai):
            text, _ = jarvis._assistant_loop_openai(
                [{"role": "user", "content": "фото"}], "k", "gpt-4o", app(), "", False)
        self.assertEqual(text, "вижу")
        packed = json.dumps(oai[1], ensure_ascii=False)
        self.assertIn("data:image/png;base64," + base64.b64encode(PNG).decode(), packed)

    def test_backup_gitignore_static_and_ui(self):
        _, created = notes_docs.create_doc({"title": "Архив", "html": "<p>текст</p>"})
        notes_docs.save_file(created["doc"]["id"], "скан.png", "png", PNG)
        ignore = Path(".gitignore").read_text(encoding="utf-8")
        self.assertIn("jarvis_notes.json", ignore)
        self.assertIn("jarvis_notes/", ignore)
        self.assertTrue(jarvis._static_forbidden(Path("jarvis_notes.json")))
        self.assertTrue(jarvis._static_forbidden(Path("data") / "jarvis_notes" / "file"))
        html = Path("index (9).html").read_text(encoding="utf-8")
        for needle in (
            "Документы", "notes-doc-new", "notes-doc-body", "Жирный", "Сим-карт пока нет",
            "id: 'docs'", "id: 'sims'", "ndSanitizePaste", "onPointerDown", "insertHTML",
            "font-family: inherit !important", "notes_create", "в базу данных",
        ):
            self.assertIn(needle, html)
        old = jarvis.DATA_DIR
        jarvis.DATA_DIR = Path(self.tmp.name)
        try:
            names = zipfile.ZipFile(io.BytesIO(jarvis.build_backup_zip())).namelist()
        finally:
            jarvis.DATA_DIR = old
        self.assertIn("data/jarvis_notes.json", names)
        self.assertTrue(any(n.startswith("data/jarvis_notes/") and not n.endswith("/") for n in names))
        self.assertFalse(any(n.startswith("code/jarvis_notes") for n in names))


class NotesHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = self.tmp.name
        self.srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.thread.join(timeout=3)
        self.srv.server_close()
        if self._env is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self._env
        self.tmp.cleanup()

    def req(self, method, path, body=None, cookie=False, raw=None, content_type="application/json", headers=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        hdrs = dict(headers or {})
        if data is not None and content_type:
            hdrs["Content-Type"] = content_type
        if cookie:
            hdrs["Cookie"] = f"jarvis_auth={jarvis.AUTH_COOKIE_VALUE}"
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                blob = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "json" in ctype:
                    return resp.status, json.loads(blob.decode()), resp.headers
                return resp.status, blob, resp.headers
        except urllib.error.HTTPError as e:
            blob = e.read()
            try:
                return e.code, json.loads(blob.decode()), e.headers
            except Exception:
                return e.code, blob, e.headers

    def test_auth_crud_and_ranged_file(self):
        code, _, _ = self.req("GET", "/api/notes")
        self.assertEqual(code, 401)
        code, created, _ = self.req("POST", "/api/notes", {"title": "Отпуск", "html": "<p>Море</p>"}, cookie=True)
        self.assertEqual(code, 200, created)
        doc_id = created["doc"]["id"]
        code, saved, _ = self.req("POST", "/api/notes/save", {"id": doc_id, "title": "Отпуск 2026", "html": "<p>Море <b>в июне</b></p>"}, cookie=True)
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["doc"]["title"], "Отпуск 2026")
        self.assertIn("<b>в июне</b>", saved["doc"]["html"])
        code, uploaded, _ = self.req(
            "POST", f"/api/notes/file?doc={doc_id}&name=sea.png&ext=png",
            cookie=True, raw=PNG, content_type="application/octet-stream")
        self.assertEqual(code, 200, uploaded)
        fid = uploaded["file"]["id"]
        code, blob, headers = self.req("GET", f"/api/notes/file/{fid}", cookie=True)
        self.assertEqual(code, 200)
        self.assertEqual(blob, PNG)
        self.assertIn("image/png", headers.get("Content-Type", ""))
        code, _, _ = self.req("GET", f"/api/notes/file/{fid}")
        self.assertEqual(code, 401)
        code, piece, headers = self.req("GET", f"/api/notes/file/{fid}", cookie=True, headers={"Range": "bytes=0-3"})
        self.assertEqual(code, 206, piece if isinstance(piece, dict) else headers.get("Content-Range"))
        self.assertEqual(piece, PNG[:4])
        code, page, headers = self.req(
            "POST", f"/api/notes/file?doc={doc_id}&name=page.html&ext=html",
            cookie=True, raw=HTML_FILE, content_type="application/octet-stream")
        self.assertEqual(code, 200, page)
        code, html_blob, headers = self.req("GET", f"/api/notes/file/{page['file']['id']}", cookie=True)
        self.assertEqual(html_blob, HTML_FILE)
        self.assertNotIn("text/html", headers.get("Content-Type", ""))
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        code, listed, _ = self.req("GET", "/api/notes", cookie=True)
        self.assertEqual(listed["docs"][0]["title"], "Отпуск 2026")
        code, gone, _ = self.req("POST", "/api/notes/delete", {"id": doc_id}, cookie=True)
        self.assertEqual(code, 200, gone)
        code, listed, _ = self.req("GET", "/api/notes", cookie=True)
        self.assertEqual(listed["docs"], [])

    def test_tool_reads_text_and_hides_photo_without_vision(self):
        code, created, _ = self.req("POST", "/api/notes", {"title": "Папка", "html": "<p>текст</p>"}, cookie=True)
        doc_id = created["doc"]["id"]
        self.req("POST", f"/api/notes/file?doc={doc_id}&name=note.txt&ext=txt",
                 cookie=True, raw="внутри файла".encode(), content_type="application/octet-stream")
        self.req("POST", f"/api/notes/file?doc={doc_id}&name=sea.png&ext=png",
                 cookie=True, raw=PNG, content_type="application/octet-stream")
        with patch.object(jarvis.ai_usage, "supports_vision", return_value=False):
            code, blind, _ = self.req("POST", "/api/notes/tool",
                                      {"name": "notes_read", "input": {"id": doc_id}}, cookie=True)
        self.assertEqual(code, 200, blind)
        self.assertNotIn("_image", blind)
        txt = next(f for f in blind["doc"]["files"] if f["name"] == "note.txt")
        self.assertEqual(txt["text"], "внутри файла")
        png = next(f for f in blind["doc"]["files"] if f["name"] == "sea.png")
        self.assertIn("не смотрит фото", png["unread"])
        with patch.object(jarvis.ai_usage, "supports_vision", return_value=True):
            code, seen, _ = self.req("POST", "/api/notes/tool",
                                     {"name": "notes_read", "input": {"id": doc_id}}, cookie=True)
        self.assertEqual(code, 200, seen)
        self.assertEqual(base64.b64decode(seen["_image"]["b64"]), PNG)
        code, written, _ = self.req("POST", "/api/notes/tool",
                                    {"name": "notes_create", "input": {"title": "С сайта", "text": "голос или чат"}},
                                    cookie=True)
        self.assertEqual(code, 200, written)
        self.assertTrue(written.get("saved"), written)
        code, listed, _ = self.req("GET", "/api/notes", cookie=True)
        titles = {d["title"] for d in listed["docs"]}
        self.assertIn("С сайта", titles)


CHROME = shutil.which("google-chrome") or shutil.which("google-chrome-stable")


@unittest.skipUnless(CHROME, "нужен Chrome")
class NotesBrowserTest(unittest.TestCase):
    def test_desktop_and_phone(self):
        from playwright.sync_api import sync_playwright

        tmp = tempfile.TemporaryDirectory()
        old = os.environ.get("DATA_DIR")
        old_paths = (jarvis.DATA_DIR, jarvis.APP_DATA_FILE, jarvis.CONFIG_FILE, jarvis.SUBSCRIBERS_FILE)
        os.environ["DATA_DIR"] = tmp.name
        jarvis.DATA_DIR = Path(tmp.name)
        jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
        jarvis.CONFIG_FILE = jarvis.DATA_DIR / "jarvis_notify_config.json"
        jarvis.SUBSCRIBERS_FILE = jarvis.DATA_DIR / "jarvis_subscribers.json"
        srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        port = srv.server_address[1]
        out = Path("/cursor/stores/self/media/notes-docs")
        try:
            out.mkdir(parents=True, exist_ok=True)
        except Exception:
            out = Path(tmp.name)
        cdn = {
            "https://cdn.tailwindcss.com": "/tmp/jarvis-cdn/tailwind.js",
            "https://unpkg.com/react@18/umd/react.production.min.js": "/tmp/jarvis-cdn/react.js",
            "https://unpkg.com/react-dom@18/umd/react-dom.production.min.js": "/tmp/jarvis-cdn/react-dom.js",
            "https://unpkg.com/@babel/standalone@7.24.7/babel.min.js": "/tmp/jarvis-cdn/babel.js",
        }
        errors = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.on("pageerror", lambda e: errors.append(str(e)))

                def route(route):
                    url = route.request.url.split("?", 1)[0].rstrip("/")
                    path = cdn.get(url)
                    if path and Path(path).exists():
                        route.fulfill(path=path, content_type="application/javascript; charset=utf-8")
                    else:
                        route.continue_()

                page.route("**/*", route)
                page.context.add_cookies([{
                    "name": "jarvis_auth", "value": jarvis.AUTH_COOKIE_VALUE,
                    "url": f"http://127.0.0.1:{port}/",
                }])
                page.goto(f"http://127.0.0.1:{port}/notes", wait_until="domcontentloaded", timeout=60000)
                page.get_by_text("Сим-карт пока нет").wait_for(timeout=180000)
                page.screenshot(path=str(out / "desktop-sims.png"), full_page=True)
                page.get_by_test_id("notes-sec-docs").click()
                page.get_by_text("Документов пока нет").wait_for()
                page.screenshot(path=str(out / "desktop-empty.png"), full_page=True)
                page.get_by_test_id("notes-doc-new").click()
                page.get_by_test_id("notes-doc-editor").wait_for()
                page.get_by_test_id("notes-doc-title").fill("Отпуск")
                page.get_by_test_id("notes-doc-body").click()
                page.keyboard.type("Море в июне. ")
                page.get_by_test_id("notes-doc-bold").click()
                page.keyboard.type("важно")
                page.keyboard.press("Enter")
                page.get_by_test_id("notes-doc-list").click()
                page.keyboard.type("билеты")
                page.get_by_test_id("notes-doc-status").filter(has_text="Сохранено").wait_for(timeout=10000)
                body = page.get_by_test_id("notes-doc-body").inner_html()
                self.assertIn("важно", body)
                self.assertTrue("<b>" in body or "<strong>" in body, body)
                self.assertTrue("<ul>" in body and "<li>" in body, body)

                # Тулбар по выделенному тексту: заголовок, нумерация, цитата, зачёркивание.
                page.evaluate("""() => {
                  const el = document.querySelector('[data-testid=notes-doc-body]');
                  el.innerHTML = 'фраза';
                  el.focus();
                  const r = document.createRange();
                  r.selectNodeContents(el);
                  const s = window.getSelection();
                  s.removeAllRanges(); s.addRange(r);
                }""")
                page.get_by_test_id("notes-doc-h").click()
                self.assertIn("<h2>", page.get_by_test_id("notes-doc-body").inner_html())
                page.evaluate("""() => {
                  const el = document.querySelector('[data-testid=notes-doc-body]');
                  el.innerHTML = 'пункт';
                  el.focus();
                  const r = document.createRange(); r.selectNodeContents(el);
                  const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
                }""")
                page.get_by_test_id("notes-doc-ol").click()
                ol_html = page.get_by_test_id("notes-doc-body").inner_html()
                self.assertTrue("<ol>" in ol_html and "<li>" in ol_html, ol_html)
                page.evaluate("""() => {
                  const el = document.querySelector('[data-testid=notes-doc-body]');
                  el.innerHTML = 'цитата';
                  el.focus();
                  const r = document.createRange(); r.selectNodeContents(el);
                  const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
                }""")
                page.get_by_test_id("notes-doc-quote").click()
                self.assertIn("blockquote", page.get_by_test_id("notes-doc-body").inner_html().lower())

                # Вставка HTML с Times/цветом/кеглем — только текст редактора, без чужих стилей.
                page.evaluate("""() => {
                  const el = document.querySelector('[data-testid=notes-doc-body]');
                  el.innerHTML = '';
                  el.focus();
                }""")
                pasted = page.evaluate("""() => {
                  const el = document.querySelector('[data-testid=notes-doc-body]');
                  el.focus();
                  const html = '<p style="font-family: \\'Times New Roman\\'; font-size: 28pt; color: #c00">'
                    + 'Хотелки <span style="color:blue;font-size:40px">Бобрюсика</span></p>'
                    + '<font face="Comic Sans MS" color="green" size="6">ещё</font>';
                  const dt = new DataTransfer();
                  dt.setData('text/html', html);
                  dt.setData('text/plain', 'Хотелки Бобрюсика ещё');
                  const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
                  el.dispatchEvent(ev);
                  return el.innerHTML;
                }""")
                self.assertIn("Хотелки", pasted)
                self.assertIn("Бобрюсика", pasted)
                self.assertNotIn("Times", pasted)
                self.assertNotIn("Comic Sans", pasted)
                self.assertNotIn("font-size", pasted.lower())
                self.assertNotIn("color:", pasted.lower())
                self.assertNotIn("<font", pasted.lower())
                # Восстановим содержимое для сохранения и вложений.
                page.evaluate("""() => {
                  document.querySelector('[data-testid=notes-doc-body]').innerHTML =
                    'Море в июне. <b>важно</b><div><ul><li><b>билеты</b></li></ul></div>';
                }""")
                page.get_by_test_id("notes-doc-body").dispatch_event("input")
                shot = Path(tmp.name) / "sea.png"
                shot.write_bytes(PNG)
                page.get_by_test_id("notes-doc-file").set_input_files(str(shot))
                page.locator(".nd-media img").wait_for()
                page.screenshot(path=str(out / "desktop-editor.png"), full_page=True)
                page.get_by_test_id("notes-doc-back").click()
                page.get_by_test_id("notes-doc-card").filter(has_text="Отпуск").wait_for()
                page.get_by_test_id("notes-doc-search").fill("море")
                page.get_by_test_id("notes-doc-card").filter(has_text="Отпуск").wait_for()
                page.screenshot(path=str(out / "desktop-list.png"), full_page=True)
                page.get_by_test_id("notes-doc-search").fill("неттакого")
                page.get_by_text("Ничего не нашлось").wait_for()
                page.get_by_test_id("notes-doc-search").fill("")
                page.get_by_test_id("notes-doc-card").click()
                page.get_by_test_id("notes-doc-body").wait_for()
                page.get_by_text("Море в июне.").wait_for()
                page.locator(".nd-media img").wait_for()

                page.set_viewport_size({"width": 390, "height": 844})
                page.screenshot(path=str(out / "mobile-editor.png"), full_page=True)
                # На телефоне тулбар всё ещё применяет жирный к выделению.
                page.evaluate("""() => {
                  const el = document.querySelector('[data-testid=notes-doc-body]');
                  el.innerHTML = 'моб';
                  el.focus();
                  const r = document.createRange(); r.selectNodeContents(el);
                  const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
                }""")
                page.get_by_test_id("notes-doc-bold").click()
                mob = page.get_by_test_id("notes-doc-body").inner_html()
                self.assertTrue("<b>" in mob or "<strong>" in mob, mob)
                page.get_by_test_id("notes-doc-back").click()
                page.get_by_test_id("notes-doc-card").wait_for()
                page.screenshot(path=str(out / "mobile-list.png"), full_page=True)
                page.get_by_test_id("notes-sec-sims").click()
                page.get_by_text("Сим-карт пока нет").wait_for()
                page.screenshot(path=str(out / "mobile-sims.png"), full_page=True)
                browser.close()
        finally:
            srv.shutdown()
            thread.join(timeout=3)
            srv.server_close()
            if old is None:
                os.environ.pop("DATA_DIR", None)
            else:
                os.environ["DATA_DIR"] = old
            jarvis.DATA_DIR, jarvis.APP_DATA_FILE, jarvis.CONFIG_FILE, jarvis.SUBSCRIBERS_FILE = old_paths
            tmp.cleanup()
        self.assertFalse(errors, errors)


if __name__ == "__main__":
    unittest.main()
