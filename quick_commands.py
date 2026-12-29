"""Быстрые команды Telegram-бота.

Пользователь сохраняет название и текст. В личном чате с ботом название
(без учёта регистра), постоянная кнопка «⚡ Команды» или кнопка в списке
запускает сохранённый текст так, будто его только что набрали: дальше
обычный цикл ассистента.

Создание, правка, список и удаление — инструменты ассистента и
Настройки → Ассистент → «Быстрые команды».

Файл DATA_DIR/jarvis_quick_commands.json (права 600). В текстах могут быть
личные данные — в журнал и в лог они не пишутся.
"""

import json
import os
import re
import threading
import uuid
from pathlib import Path

SKILL_ID = "quick_commands"
STORE_NAME = "jarvis_quick_commands.json"
SEED_ID = "seed-m12-ford"
SEED_TITLE = "Оплата проезда по м12 для Форда"
# Предзаполнение первой команды. Текст пользователя, с его данными для сайта оплаты.
SEED_TEXT = (
    "Зайди через ПК на сайт https://pay.avtodor-tr.ru/\n"
    "м194кс977\n"
    "79151131779\n"
    "chudakov.1999@inbox.ru\n"
    "\n"
    "заполни данные, и отправь мне сумму к оплате и ссылку для оплаты по сбп"
)

MAX_COMMANDS = 40
MAX_TITLE = 80
MAX_TEXT = 4000
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
KEYBOARD_LABEL = "⚡ Команды"
_MENU = re.compile(
    r"^(?:/commands(?:@\w+)?|/cmd(?:@\w+)?|быстрые команды|список быстрых команд)\s*[.!?]*$",
    re.I,
)

_lock = threading.RLock()

SKILLS = [
    {"id": SKILL_ID, "title": "Быстрые команды", "risk": "write", "default": True,
     "desc": (
         "Сохранённые команды для Telegram-бота: название и текст. В чате с ботом достаточно "
         "написать название или нажать кнопку в списке — выполнится сохранённый текст, как обычное "
         "сообщение, со всеми навыками. В чате владельца внизу кнопка «⚡ Команды»: она открывает список. "
         "Список также: «быстрые команды» или /commands. "
         "Создать, изменить и удалить можно в этом чате или в Настройки → Ассистент → «Быстрые команды». "
         "Только владелец. Удаление — после подтверждения."
     ),
     "tools": ["quick_cmd_list", "quick_cmd_create", "quick_cmd_update", "quick_cmd_delete"]},
]

_S = {"type": "string"}
TOOLS = [
    {"name": "quick_cmd_list",
     "description": "Список быстрых команд бота: id, название и сохранённый текст. Нужен, чтобы изменить, удалить или выполнить команду.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "quick_cmd_create",
     "description": ("Сохранить быструю команду. title — как пользователь вызовет её в боте (точное название). "
                     "text — что выполнить, как если бы пользователь сам это написал."),
     "input_schema": {"type": "object", "properties": {
         "title": {**_S, "description": "Название команды, до 80 знаков."},
         "text": {**_S, "description": "Текст, который запустится по этому названию."},
     }, "required": ["title", "text"]}},
    {"name": "quick_cmd_update",
     "description": "Изменить быструю команду: новое название и/или текст. Укажи id из quick_cmd_list или текущее title.",
     "input_schema": {"type": "object", "properties": {
         "id": _S, "title": {**_S, "description": "Текущее название, если id неизвестен."},
         "new_title": _S, "text": _S,
     }, "required": []}},
    {"name": "quick_cmd_delete",
     "description": ("Удалить быструю команду. Сначала без confirmed — вернётся просьба подтвердить. "
                     "После согласия пользователя вызови снова с confirmed:true. Нужен id или title."),
     "input_schema": {"type": "object", "properties": {
         "id": _S, "title": _S, "confirmed": {"type": "boolean"},
     }, "required": []}},
]
TOOL_NAMES = {t["name"] for t in TOOLS}
_missing = [t for s in SKILLS for t in s["tools"] if t not in TOOL_NAMES]
assert not _missing, _missing


def skill_on(state) -> bool:
    v = (state or {}).get(SKILL_ID)
    return True if v is None else bool(v)


def prompt_section(state=None) -> str:
    if not skill_on(state):
        return ""
    return (
        "БЫСТРЫЕ КОМАНДЫ (quick_cmd_list / quick_cmd_create / quick_cmd_update / quick_cmd_delete). "
        "Это сохранённые названия для Telegram-бота. Пользователь пишет название в чат с ботом, жмёт «⚡ Команды» "
        "внизу чата или кнопку в списке — сервер сам подставляет сохранённый текст и выполняет его как обычное сообщение. "
        "Не пересказывай текст команды вместо выполнения и не проси прислать его снова, если название уже совпало. "
        "«Создай быструю команду …» — quick_cmd_create с названием и полным текстом. "
        "Правка — quick_cmd_update, список — quick_cmd_list. Удаление — quick_cmd_delete сначала без confirmed, "
        "после явного согласия с confirmed:true. Названия уникальны. "
        "Список и правка также в Настройки → Ассистент → «Быстрые команды».\n\n"
    )


def voice_payload(state) -> dict:
    if not skill_on(state):
        return {"tools": [], "prompt": ""}
    return {"tools": TOOLS, "prompt": prompt_section(state)}


def store_path() -> Path:
    return Path(os.environ.get("DATA_DIR", str(Path(__file__).parent))) / STORE_NAME


def _empty() -> dict:
    return {"seeded": [], "commands": [], "keyboard_chat": ""}


def _read() -> dict:
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except Exception:
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    cmds = data.get("commands")
    seeded = data.get("seeded")
    return {
        "seeded": [str(x) for x in seeded] if isinstance(seeded, list) else [],
        "commands": [c for c in cmds if isinstance(c, dict)] if isinstance(cmds, list) else [],
        "keyboard_chat": str(data.get("keyboard_chat") or ""),
    }


def _write(data: dict) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _norm(title: str) -> str:
    return " ".join(str(title or "").split()).casefold()


def _clean_title(title) -> str:
    t = " ".join(str(title or "").split())
    if not t:
        raise ValueError("Нужно название команды.")
    if len(t) > MAX_TITLE:
        raise ValueError(f"Название длиннее {MAX_TITLE} знаков.")
    if t.startswith("/"):
        raise ValueError("Название не должно начинаться со слэша.")
    if _norm(t) == _norm(KEYBOARD_LABEL) or _norm(t) in ("быстрые команды", "список быстрых команд"):
        raise ValueError("Это название занято кнопкой списка команд.")
    return t


def _clean_text(text) -> str:
    t = str(text or "").strip()
    if not t:
        raise ValueError("Нужен текст команды.")
    if len(t) > MAX_TEXT:
        raise ValueError(f"Текст длиннее {MAX_TEXT} знаков.")
    return t


def _public(cmd: dict) -> dict:
    return {"id": cmd.get("id"), "title": cmd.get("title"), "text": cmd.get("text")}


def ensure_seeded() -> None:
    """Первый запуск: добавить предзаполненную команду, если её ещё не сеяли.
    Уже сохранённую (в том числе отредактированную) не трогаем. Удалённую не возвращаем."""
    with _lock:
        data = _read()
        if SEED_ID in data["seeded"]:
            return
        exists = any(c.get("id") == SEED_ID or _norm(c.get("title")) == _norm(SEED_TITLE) for c in data["commands"])
        if not exists:
            data["commands"].append({"id": SEED_ID, "title": SEED_TITLE, "text": SEED_TEXT})
        data["seeded"].append(SEED_ID)
        _write(data)


def list_commands() -> list:
    ensure_seeded()
    with _lock:
        return [_public(c) for c in _read()["commands"] if c.get("id") and c.get("title")]


def get_command(cmd_id: str):
    ensure_seeded()
    cmd_id = str(cmd_id or "")
    if not _ID_RE.match(cmd_id):
        return None
    with _lock:
        for c in _read()["commands"]:
            if c.get("id") == cmd_id:
                return _public(c)
    return None


def find_by_title(title: str):
    key = _norm(title)
    if not key:
        return None
    ensure_seeded()
    with _lock:
        hits = [c for c in _read()["commands"] if _norm(c.get("title")) == key]
    if len(hits) == 1:
        return _public(hits[0])
    return None


def is_menu_request(text: str) -> bool:
    raw = str(text or "").strip()
    return raw == KEYBOARD_LABEL or bool(_MENU.match(raw))


def reply_keyboard() -> dict:
    """Постоянная кнопка внизу чата. Нажатие присылает KEYBOARD_LABEL."""
    return {
        "keyboard": [[{"text": KEYBOARD_LABEL}]],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def remove_keyboard() -> dict:
    return {"remove_keyboard": True}


def keyboard_chat() -> str:
    with _lock:
        return _read().get("keyboard_chat") or ""


def set_keyboard_chat(chat_id) -> None:
    with _lock:
        data = _read()
        data["keyboard_chat"] = "" if chat_id in (None, "") else str(chat_id)
        _write(data)


def match_invoke(text: str):
    """Если сообщение — точное название команды, вернуть команду. Иначе None."""
    raw = str(text or "").strip()
    if not raw or "\n" in raw or is_menu_request(raw):
        return None
    return find_by_title(raw)


def create(title, text) -> dict:
    ensure_seeded()
    title, text = _clean_title(title), _clean_text(text)
    with _lock:
        data = _read()
        if len(data["commands"]) >= MAX_COMMANDS:
            raise ValueError(f"Уже {MAX_COMMANDS} команд — сначала удалите лишнюю.")
        if any(_norm(c.get("title")) == _norm(title) for c in data["commands"]):
            raise ValueError("Команда с таким названием уже есть.")
        cmd = {"id": uuid.uuid4().hex[:12], "title": title, "text": text}
        data["commands"].append(cmd)
        _write(data)
    return {"ok": True, "command": _public(cmd)}


def update(inp: dict) -> dict:
    ensure_seeded()
    inp = inp or {}
    with _lock:
        data = _read()
        cmd = _locate(data["commands"], inp)
        new_title = inp.get("new_title")
        new_text = inp.get("text")
        if new_title is None and new_text is None:
            raise ValueError("Нечего менять: укажите new_title или text.")
        if new_title is not None:
            title = _clean_title(new_title)
            if any(c is not cmd and _norm(c.get("title")) == _norm(title) for c in data["commands"]):
                raise ValueError("Команда с таким названием уже есть.")
            cmd["title"] = title
        if new_text is not None:
            cmd["text"] = _clean_text(new_text)
        _write(data)
        return {"ok": True, "command": _public(cmd)}


def delete(inp: dict) -> dict:
    ensure_seeded()
    with _lock:
        data = _read()
        cmd = _locate(data["commands"], inp or {})
        data["commands"] = [c for c in data["commands"] if c.get("id") != cmd.get("id")]
        _write(data)
    return {"ok": True, "deleted": cmd.get("id"), "title": cmd.get("title")}


def _locate(commands: list, inp: dict) -> dict:
    cid = str(inp.get("id") or "").strip()
    title = str(inp.get("title") or "").strip()
    if cid:
        hits = [c for c in commands if c.get("id") == cid]
    elif title:
        hits = [c for c in commands if _norm(c.get("title")) == _norm(title)]
    else:
        raise ValueError("Нужен id или название. Сначала quick_cmd_list.")
    if not hits:
        raise ValueError("Команда не найдена.")
    if len(hits) > 1:
        raise ValueError("Подходит несколько команд — укажите id.")
    return hits[0]


def menu_markup() -> dict:
    rows = []
    for cmd in list_commands():
        label = cmd["title"]
        if len(label) > 64:
            label = label[:61] + "…"
        rows.append([{"text": label, "callback_data": "qc:" + cmd["id"]}])
    return {"inline_keyboard": rows}


def menu_text() -> str:
    cmds = list_commands()
    if not cmds:
        return "Быстрых команд пока нет. Создайте в Настройки → Ассистент → «Быстрые команды» или попросите ассистента."
    lines = ["Быстрые команды. Нажмите кнопку или напишите название:"]
    for cmd in cmds:
        lines.append("• " + cmd["title"])
    return "\n".join(lines)


def execute(name: str, inp: dict, state, in_plan: bool = False) -> dict:
    if not skill_on(state):
        return {"error": "Навык «Быстрые команды» выключен."}
    inp = inp or {}
    try:
        if name == "quick_cmd_list":
            cmds = list_commands()
            return {"ok": True, "commands": cmds, "count": len(cmds)}
        if in_plan and name != "quick_cmd_list":
            return {"error": "В плановой задаче быстрые команды можно только читать."}
        if name == "quick_cmd_create":
            return create(inp.get("title"), inp.get("text"))
        if name == "quick_cmd_update":
            return update(inp)
        if name == "quick_cmd_delete":
            if not inp.get("confirmed"):
                cmd = None
                try:
                    ensure_seeded()
                    with _lock:
                        cmd = _locate(_read()["commands"], inp)
                except ValueError as e:
                    return {"error": str(e)}
                return {"needs_confirmation": True,
                        "message": f"Удалить быструю команду «{cmd.get('title')}»? После согласия вызови quick_cmd_delete с confirmed:true."}
            return delete(inp)
    except ValueError as e:
        return {"error": str(e)}
    return {"error": "Неизвестный инструмент быстрых команд."}
