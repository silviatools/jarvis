"""Изображения текущего чата с Telegram-ботом.

Входящее фото ассистент видит в ходе, когда его прислали: в историю диалога
кладётся пометка «[фото]», архив tg_bot_history хранит текст. Пока идёт тот же
диалог, недавние снимки этого чата снова прикладываются к следующему вопросу.

Навык `dialog_images` запоминает фото и картинки-файлы, присланные ЭТОМУ боту
в текущем личном чате, и даёт инструменты списка и чтения. Чужие чаты личного
Telegram сюда не попадают. Байты на диске — кэш на время диалога; если файла
уже нет, картинку можно скачать снова по file_id Bot API.
"""

import base64
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SKILL_ID = "dialog_images"
STORE_NAME = "jarvis_dialog_images.json"
FILES_DIR_NAME = "jarvis_dialog_images"
KEEP = 20
TTL = 48 * 3600
VISION_MAX = 4_500_000
AUTO_ATTACH = 4
_VISION_MIME = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_CHAT_RE = re.compile(r"^-?\d{1,20}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

_lock = threading.RLock()
_see = threading.local()

SKILLS = [{
    "id": SKILL_ID, "title": "Фото из текущего чата с ботом", "risk": "read", "default": True,
    "desc": ("Ассистент сам открывает фото и скриншоты, которые уже прислали в этот чат с ботом, "
             "и не просит отправить их снова. Список и чтение — только текущий личный чат. "
             "Модель смотрит картинку, если принимает изображения. "
             "Снимки хранятся до двух суток, не больше 20 на чат. "
             "Личные чаты Telegram, куда фото боту не присылали, не читаются."),
    "tools": ["dialog_images_list", "dialog_read_image"],
}]

TOOLS = [
    {"name": "dialog_images_list",
     "description": ("Список фото и картинок, которые уже есть в ТЕКУЩЕМ чате с этим ботом. "
                     "Вызывай, если вопрос про уже присланный снимок, а нужного кадра нет среди приложенных. "
                     "Снимок уже в переписке, присылать снова не нужно. "
                     "Чужой chat_id не принимается. Личный Telegram сюда не входит."),
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "dialog_read_image",
     "description": ("Прочитать одно уже присланное в этот чат с ботом изображение. "
                     "id — из dialog_images_list; без id берётся самое свежее. "
                     "Если модель принимает изображения, картинка прикладывается к ответу. "
                     "Несколько снимков — вызови по одному. Не проси пользователя прислать фото снова, "
                     "пока оно есть в списке."),
     "input_schema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "id из dialog_images_list; пусто — самое свежее"},
         "name": {"type": "string", "description": "часть имени файла, если id неизвестен"},
     }, "additionalProperties": False}},
]
TOOL_NAMES = {t["name"] for t in TOOLS}

_REFER = re.compile(
    r"учитывай|все документ|скрин|фото|картинк|изображен|снимк|вложен|"
    r"посмотри|что на|те документ|этот список|на списке|пришли их",
    re.I,
)


def skill_on(state) -> bool:
    v = (state or {}).get(SKILL_ID)
    return True if v is None else bool(v)


@contextmanager
def vision_scope(enabled: bool):
    prev = getattr(_see, "on", None)
    _see.on = bool(enabled)
    try:
        yield
    finally:
        if prev is None:
            try:
                del _see.on
            except AttributeError:
                pass
        else:
            _see.on = prev


def _vision_on() -> bool:
    return getattr(_see, "on", False) is True


def data_dir() -> Path:
    env = os.environ.get("DATA_DIR")
    if env:
        return Path(env)
    try:
        import tg_bot
        return Path(tg_bot.DATA_DIR)
    except Exception:
        return Path(__file__).parent


def store_path() -> Path:
    return data_dir() / STORE_NAME


def files_dir() -> Path:
    return data_dir() / FILES_DIR_NAME


def prompt_section(state):
    if not skill_on(state):
        return ""
    return ("\nФОТО ИЗ ЭТОГО ЧАТА С БОТОМ: dialog_images_list и dialog_read_image. "
            "В истории диалога после снимка остаётся пометка «[фото]». Пока идёт тот же диалог, недавние фото этого чата "
            "снова прикладываются к следующему вопросу: отвечай по ним, даже если пользователь не написал «посмотри скрин» "
            "или «учитывай все документы». Если снимков больше, чем приложено, сначала список, затем прочитай нужные. "
            "Не проси прислать фото или документы снова, пока они есть в списке. "
            "Читай только текущий чат с ботом, не личные переписки Telegram.\n\n")


def refers_to_images(text: str) -> bool:
    return bool(_REFER.search(str(text or "")))


def _media_type(data: bytes, name: str = "", mime: str = "") -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if mime in _VISION_MIME:
        return mime
    ext = Path(name or "").suffix.lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".gif": "image/gif", ".webp": "image/webp"}.get(ext, "")


def looks_like_image(data: bytes, name: str = "", mime: str = "") -> bool:
    return bool(data) and _media_type(data, name, mime) in _VISION_MIME


def _chat_key(chat_id) -> str:
    key = str(chat_id if chat_id is not None else "")
    return key if _CHAT_RE.match(key) else ""


def _empty() -> dict:
    return {"v": 1, "chats": {}}


def _load() -> dict:
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except Exception:
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("chats"), dict):
        return _empty()
    return data


def _save(data: dict):
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _blob_path(chat: str, image_id: str) -> Path:
    return files_dir() / chat / image_id


def _write_blob(chat: str, image_id: str, data: bytes):
    folder = files_dir() / chat
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(files_dir(), 0o700)
        os.chmod(folder, 0o700)
    except OSError:
        pass
    path = _blob_path(chat, image_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_blob(chat: str, image_id: str) -> bytes:
    path = _blob_path(chat, image_id)
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _drop_blob(chat: str, image_id: str):
    try:
        _blob_path(chat, image_id).unlink()
    except OSError:
        pass


def _prune_chat(chat: str, rows: list, now: float) -> list:
    kept = []
    for row in rows:
        if not isinstance(row, dict) or not _ID_RE.match(str(row.get("id") or "")):
            continue
        if now - float(row.get("ts") or 0) >= TTL:
            _drop_blob(chat, row["id"])
            continue
        kept.append(row)
    extra = kept[:-KEEP] if len(kept) > KEEP else []
    for row in extra:
        _drop_blob(chat, row["id"])
    return kept[-KEEP:]


def remember(chat_id, data: bytes, name: str = "", message_id=None, file_id: str = "",
             caption: str = "", media_type: str = ""):
    """Запомнить картинку, присланную боту в этот чат. Ошибки глотаем: ход важнее кэша."""
    try:
        chat = _chat_key(chat_id)
        if not chat or not looks_like_image(data or b"", name, media_type):
            return None
        mime = _media_type(data, name, media_type)
        now = time.time()
        mid = int(message_id) if message_id not in (None, "") else 0
        image_id = f"m{mid}" if mid else f"t{int(now * 1000)}"
        if not _ID_RE.match(image_id):
            image_id = f"t{int(now * 1000)}"
        row = {
            "id": image_id, "name": str(name or f"{image_id}.jpg")[:180],
            "mime": mime, "ts": now, "mid": mid,
            "file_id": str(file_id or "")[:200],
            "caption": str(caption or "")[:400],
            "size": len(data),
        }
        with _lock:
            store = _load()
            rows = _prune_chat(chat, list(store["chats"].get(chat) or []), now)
            rows = [r for r in rows if r.get("id") != image_id]
            rows.append(row)
            store["chats"][chat] = _prune_chat(chat, rows, now)
            _write_blob(chat, image_id, data)
            _save(store)
        return image_id
    except Exception:
        return None


def _rows(chat_id) -> list:
    chat = _chat_key(chat_id)
    if not chat:
        return []
    now = time.time()
    with _lock:
        store = _load()
        rows = _prune_chat(chat, list(store["chats"].get(chat) or []), now)
        if rows != list(store["chats"].get(chat) or []):
            store["chats"][chat] = rows
            _save(store)
        return [dict(r) for r in rows]


def list_images(chat_id) -> list:
    out = []
    for row in _rows(chat_id):
        out.append({
            "id": row["id"], "name": row.get("name") or "",
            "message_id": row.get("mid") or None,
            "caption": row.get("caption") or "",
            "mime": row.get("mime") or "",
        })
    return out


def _pick(rows: list, image_id: str = "", name: str = ""):
    image_id = str(image_id or "").strip()
    name = str(name or "").strip().lower()
    if image_id:
        for row in rows:
            if row.get("id") == image_id:
                return row
        return None
    if name:
        hits = [r for r in rows if name in str(r.get("name") or "").lower()]
        return hits[-1] if hits else None
    return rows[-1] if rows else None


def _bytes_for(chat: str, row: dict, token: str = "") -> bytes:
    data = _read_blob(chat, row["id"])
    if data:
        return data
    file_id = str(row.get("file_id") or "")
    if not (token and file_id):
        return b""
    try:
        import tg_bot
        data = tg_bot.download_file(token, file_id, int(row.get("size") or 0)) or b""
    except Exception:
        return b""
    if data and looks_like_image(data, row.get("name") or "", row.get("mime") or ""):
        try:
            _write_blob(chat, row["id"], data)
        except Exception:
            pass
        return data
    return b""


def load_image(chat_id, image_id: str = "", name: str = "", token: str = ""):
    chat = _chat_key(chat_id)
    row = _pick(_rows(chat_id), image_id, name)
    if not chat or not row:
        return None
    data = _bytes_for(chat, row, token)
    if not data:
        return {"row": row, "data": b"", "mime": row.get("mime") or ""}
    mime = _media_type(data, row.get("name") or "", row.get("mime") or "")
    return {"row": row, "data": data, "mime": mime}


def turn_note(chat_id) -> str:
    items = list_images(chat_id)
    if not items:
        return ""
    bits = []
    for item in items:
        cap = f", подпись: {item['caption']}" if item.get("caption") else ""
        bits.append(f"{item['id']} ({item['name']}{cap})")
    return ("\n\n[Служебно: в этом чате с ботом уже есть изображения: " + "; ".join(bits) +
            ". Недавние снимки текущего диалога уже могут быть приложены к вопросу. "
            "Если нужного кадра нет среди приложенных — прочитай dialog_read_image, не проси прислать снова.]")


def _attach_recent(chat_id, current: list, token: str = "") -> list:
    items = list_images(chat_id)
    if not items:
        return current
    seen = {i.get("b64") for i in current if isinstance(i, dict)}
    extra = []
    for item in items[-AUTO_ATTACH:]:
        got = load_image(chat_id, item["id"], token=token)
        if not got or not got.get("data"):
            continue
        b64 = base64.b64encode(got["data"]).decode()
        if b64 in seen:
            continue
        seen.add(b64)
        extra.append({"media_type": got["mime"] or "image/jpeg", "b64": b64})
    return extra + current


def images_for_turn(chat_id, text: str, current: list, token: str = "", continuing: bool = False) -> list:
    """В том же диалоге приложить недавние снимки чата. Вне диалога — только если вопрос на них ссылается."""
    current = list(current or [])
    if continuing or (not current and refers_to_images(text)):
        return _attach_recent(chat_id, current, token)
    return current


def execute(name: str, inp: dict, state, ctx) -> dict:
    if not skill_on(state):
        return {"error": "Навык чтения фото из чата выключен в настройках ассистента."}
    if ctx is None or getattr(ctx, "chat_id", None) is None:
        return {"error": "Фото доступны только в текущем чате с Telegram-ботом."}
    if set(inp or {}) - {"id", "name"}:
        return {"error": "Можно читать только текущий чат с ботом; неизвестные параметры не принимаются."}
    chat_id = ctx.chat_id
    token = getattr(ctx, "token", "") or ""
    if name == "dialog_images_list":
        items = list_images(chat_id)
        return {"ok": True, "scope": "current_bot_chat", "images": items, "count": len(items),
                "note": ("Это снимки, уже присланные в этот чат с ботом. "
                         "Прочитай нужные через dialog_read_image. Не проси прислать их снова."
                         if items else
                         "В этом чате пока нет сохранённых изображений. Если фото только что прислали ответом, оно уже в текущем сообщении.")}
    if name != "dialog_read_image":
        return {"error": "неизвестный инструмент"}
    items = list_images(chat_id)
    if not items:
        return {"ok": False, "error": "В этом чате нет сохранённых изображений."}
    got = load_image(chat_id, (inp or {}).get("id") or "", (inp or {}).get("name") or "", token)
    if not got:
        return {"ok": False, "error": "Такого изображения в этом чате нет.", "images": items}
    row, data, mime = got["row"], got["data"], got["mime"]
    result = {"ok": True, "id": row["id"], "name": row.get("name") or "",
              "message_id": row.get("mid") or None, "caption": row.get("caption") or ""}
    if not data:
        result["ok"] = False
        result["error"] = "Файл изображения уже недоступен. Если пользователь ответит на исходное сообщение, фото прочитается из ответа."
        return result
    if mime not in _VISION_MIME:
        result["unread"] = "этот формат фото не разбирается"
        return result
    if len(data) > VISION_MAX:
        result["unread"] = "фото больше 4.5 МБ, к ответу не прикладываю"
        return result
    if not _vision_on():
        result["unread"] = "текущая модель не смотрит фото"
        return result
    result["seen"] = True
    result["_image"] = {"media_type": mime, "b64": base64.b64encode(data).decode()}
    return result
