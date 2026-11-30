"""
cost_review.py — навык «Анализ расходов ИИ» (`ai_cost_review`).

Что делает: по журналу ai_usage (jarvis_ai_usage.jsonl) считает, где и почему тратятся деньги на модели, и объясняет это
по-русски. Всё считается обычным кодом, без вызова модели ($0). Модель нужна только по кнопке «Как исправить» (роль background,
только агрегаты и числа, результат кэшируется и ограничен по частоте) и, если выбрано в настройках, для пересказа недельного отчёта.

Приватность: в журнале нет текстов запросов. Здесь тексты не читаются; исключение — отдельный переключатель `sendText`
вместе с включённым turnLog: тогда к комментарию модели добавляется начало сообщения пользователя (не для здоровья и браузера).
«Повтор вопроса» ловится в памяти по хэшам слов, в журнал уходит только флаг.

Качество ответов не измеряется: ошибки, эскалации и повторы — признаки проблемы, а не оценка.
"""

import bisect
import hashlib
import html
import json
import os
import re
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ai_usage

try:
    import ai_diag
except Exception:   # диагностика необязательна: анализ работает и без неё
    ai_diag = None

SKILL_ID = "ai_cost_review"
CONFIG_KEY = "aiCostReview"
STATE_NAME = "jarvis_ai_review.json"
CATEGORY = "aicost"
MSK = timezone(timedelta(hours=3))
MAX_PERIOD_DAYS = 120
SELF_FUNC = "ai_review"

_lock = threading.RLock()
_run_lock = threading.Lock()

FUNC_LABELS = {
    "chat": "чат", "voice": "голос", "plan_task": "плановая задача", "study_brief": "сбор по задаче", "triage": "контроль учебных чатов",
    "title": "название диалога", "notes_targets": "чаты из «Базы данных»", "newspaper": "газета", "healthExtract": "здоровье: фото",
    "ai_review": "анализ расходов ИИ",
}
ESC_RU = {
    "pre:text": "слова в запросе (код, «проанализируй», «сравни» и т.п.) сразу направили на сложную модель",
    "pre:size": "запрос больше 6000 знаков — сразу на сложную модель",
    "steps": "основная модель не уложилась в шаги",
    "errors": "два вызова инструментов подряд закончились ошибкой",
    "repeat": "модель повторила неудачный вызов инструмента",
}
WEEKDAYS = ["", "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

DEFAULTS = {
    "report": {"enabled": False, "weekday": 1, "time": "09:00", "periodDays": 7, "sendIfNoChange": False, "changePct": 20,
               "mode": "template"},
    "thresholds": {"expensiveTurnUsd": 0.03, "manySteps": 6, "bigInputTokens": 20000, "lowCachePct": 40, "escalationPct": 15,
                   "backgroundPct": 40, "reasoningPct": 40, "fullSetPct": 30, "expensiveModelIn": 2.0, "toolsMorePerTurn": 0.3,
                   "toolFailPct": 15, "stopPct": 5, "prefixChangePct": 20, "firstStepPct": 30},
    "view": {"days": 7, "top": 10, "sections": {"daily": True, "roles": True, "models": True, "funcs": True, "top": True, "findings": True}},
    "repeatFlag": False,
    "sendText": False,
    "comment": {"dailyLimit": 10, "maxChars": 1500},
    "diag": {"enabled": True, "retentionDays": 30, "maxMb": 20},
}

# (min, max, целое)
_LIMITS = {
    ("report", "weekday"): (1, 7, True), ("report", "periodDays"): (1, MAX_PERIOD_DAYS, True), ("report", "changePct"): (0, 1000, False),
    ("thresholds", "expensiveTurnUsd"): (0.0001, 100, False), ("thresholds", "manySteps"): (2, 50, True),
    ("thresholds", "bigInputTokens"): (1000, 500000, True), ("thresholds", "lowCachePct"): (0, 100, False),
    ("thresholds", "escalationPct"): (0, 100, False), ("thresholds", "backgroundPct"): (0, 100, False),
    ("thresholds", "reasoningPct"): (0, 100, False), ("thresholds", "fullSetPct"): (0, 100, False),
    ("thresholds", "expensiveModelIn"): (0.01, 1000, False), ("thresholds", "toolsMorePerTurn"): (0, 20, False),
    ("view", "days"): (1, MAX_PERIOD_DAYS, True), ("view", "top"): (1, 50, True),
    ("thresholds", "toolFailPct"): (1, 100, False), ("thresholds", "stopPct"): (1, 100, False), ("thresholds", "prefixChangePct"): (1, 100, False),
    ("thresholds", "firstStepPct"): (1, 100, False),
    ("diag", "retentionDays"): (1, 120, True), ("diag", "maxMb"): (1, 200, True),
    ("comment", "dailyLimit"): (0, 200, True), ("comment", "maxChars"): (300, 4000, True),
}
_ENUMS = {("report", "mode"): ("template", "model")}


# ── Настройки ────────────────────────────────────────────────────────────────

def skill_on(state) -> bool:
    v = (state or {}).get(SKILL_ID)
    return True if v is None else bool(v)


def _hhmm(v, default="09:00") -> str:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(v or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return default
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _num(v, lo, hi, as_int, default):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x:
        return default
    x = max(lo, min(hi, x))
    return int(round(x)) if as_int else round(x, 6)


def _clean(raw) -> dict:
    """Поля настроек по умолчанию + значения из raw, приведённые к допустимым."""
    raw = raw if isinstance(raw, dict) else {}
    out = json.loads(json.dumps(DEFAULTS))
    for sec in ("report", "thresholds", "view", "comment", "diag"):
        src = raw.get(sec) if isinstance(raw.get(sec), dict) else {}
        for k, dv in DEFAULTS[sec].items():
            if k not in src or k == "sections":
                continue
            lim = _LIMITS.get((sec, k))
            if lim:
                out[sec][k] = _num(src[k], lim[0], lim[1], lim[2], dv)
            elif (sec, k) in _ENUMS:
                out[sec][k] = src[k] if src[k] in _ENUMS[(sec, k)] else dv
            elif k == "time":
                out[sec][k] = _hhmm(src[k], dv)
            elif isinstance(dv, bool):
                out[sec][k] = bool(src[k])
    secs = (raw.get("view") or {}).get("sections") if isinstance(raw.get("view"), dict) else None
    if isinstance(secs, dict):
        for k in DEFAULTS["view"]["sections"]:
            if k in secs:
                out["view"]["sections"][k] = bool(secs[k])
    for k in ("repeatFlag", "sendText"):
        if k in raw:
            out[k] = bool(raw[k])
    if isinstance(raw.get("updatedAt"), (int, float)):
        out["updatedAt"] = raw["updatedAt"]
    return out


def config(app) -> dict:
    return _clean((app or {}).get(CONFIG_KEY))


def apply_changes(app, changes) -> dict:
    """Применяет частичное изменение настроек навыка. → {"ok", "applied", "config"} или {"error"}. Сохранение — на вызывающем."""
    if not isinstance(changes, dict) or not changes:
        return {"error": "changes — объект с изменениями, например {\"report\": {\"enabled\": true, \"time\": \"10:00\"}}"}
    raw = json.loads(json.dumps(config(app)))
    applied, unknown = [], []
    for sec, val in changes.items():
        if sec in ("repeatFlag", "sendText"):
            raw[sec] = bool(val)
            applied.append(sec)
        elif sec in DEFAULTS and isinstance(val, dict):
            for k, v in val.items():
                if sec == "view" and k == "sections" and isinstance(v, dict):
                    for sk, sv in v.items():
                        if sk in DEFAULTS["view"]["sections"]:
                            raw["view"]["sections"][sk] = bool(sv)
                            applied.append(f"view.sections.{sk}")
                        else:
                            unknown.append(f"view.sections.{sk}")
                elif k in DEFAULTS[sec] and k != "sections":
                    raw[sec][k] = v
                    applied.append(f"{sec}.{k}")
                else:
                    unknown.append(f"{sec}.{k}")
        else:
            unknown.append(str(sec))
    if unknown and not applied:
        return {"error": "неизвестные поля: " + ", ".join(unknown), "fields": sorted(_field_list())}
    cfg = _clean(raw)
    cfg["updatedAt"] = int(time.time() * 1000)
    res = {"ok": True, "applied": applied, "config": cfg}
    if unknown:
        res["ignored"] = unknown
    return res


def _field_list():
    out = ["repeatFlag", "sendText"]
    for sec in ("report", "thresholds", "view", "comment", "diag"):
        out += [f"{sec}.{k}" for k in DEFAULTS[sec] if k != "sections"]
    out += [f"view.sections.{k}" for k in DEFAULTS["view"]["sections"]]
    return out


# ── Состояние на диске: последний отчёт, комментарии ИИ ──────────────────────

def _dir() -> Path:
    return Path(os.environ.get("DATA_DIR", str(Path(__file__).parent)))


def state_path() -> Path:
    return _dir() / STATE_NAME


def load_state() -> dict:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(st: dict) -> None:
    with _lock:
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)


def _now() -> float:
    return time.time()


def _msk(ts) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(MSK)


def _day(ts) -> str:
    return _msk(ts).strftime("%Y-%m-%d")


def usd_str(v) -> str:
    s = ai_usage.format_usd(v)
    return s or "$0"


# ── Повтор вопроса: только хэши слов в памяти ────────────────────────────────

_recent = {}
_REPEAT_TTL = 600
_REPEAT_THRESHOLD = 0.6


def _shingles(text: str) -> frozenset:
    words = re.findall(r"[a-zа-яё0-9]+", (text or "").lower())
    if len(words) < 3:
        return frozenset()
    return frozenset(zlib.crc32((words[i] + " " + words[i + 1]).encode("utf-8")) for i in range(len(words) - 1))


def note_user_text(chat_id, text: str, enabled: bool, now: float = None) -> bool:
    """True, если сообщение почти повторяет предыдущее из того же чата за последние 10 минут. Тексты не хранятся — только хэши пар слов."""
    key = str(chat_id)
    if not enabled:
        _recent.pop(key, None)
        return False
    now = now if now is not None else _now()
    cur = _shingles(text)
    prev = _recent.get(key)
    _recent[key] = (now, cur)
    if len(_recent) > 200:
        for k in [k for k, (t, _) in _recent.items() if now - t > _REPEAT_TTL][:100]:
            _recent.pop(k, None)
    if not prev or now - prev[0] > _REPEAT_TTL or not cur or not prev[1]:
        return False
    inter = len(cur & prev[1])
    return inter / max(1, len(cur | prev[1])) >= _REPEAT_THRESHOLD


# ── Карточки ходов ───────────────────────────────────────────────────────────

def _rows(days: int, now: float = None) -> list:
    now = now if now is not None else _now()
    cutoff = now - days * 86400
    return [r for r in ai_usage._read(ai_usage.usage_path()) if cutoff <= r.get("ts", 0) <= now + 5]


def _price_in(model: str):
    info = ai_usage.model_info(model or "")
    return info["in"] if info else None


def _step_row(c: dict) -> dict:
    return {"step": c.get("step", 0), "ts": c.get("ts"), "func": c.get("func") or "", "model": c.get("model") or "", "effort": c.get("effort") or "",
            "in": c.get("in", 0), "cached": c.get("cached", 0), "out": c.get("out", 0), "reasoning": c.get("reasoning", 0),
            "usd": c.get("usd", 0.0), "priced": not ai_usage.is_unpriced(c), "toolsN": c.get("tools_n")}


def _card(tid: str, calls: list, turn: dict, kind: str = "turn") -> dict:
    calls = sorted(calls, key=lambda c: (c.get("ts", 0), c.get("step", 0)))
    t = turn or {}
    priced_calls = [c for c in calls if not ai_usage.is_unpriced(c)]
    if calls:
        usd = round(sum(c.get("usd", 0.0) for c in priced_calls), 6)
        known = bool(priced_calls)
    else:
        usd = round(float(t.get("usd") or 0.0), 6)
        known = usd > 0
    tin = sum(c.get("in", 0) for c in calls)
    cached = sum(c.get("cached", 0) for c in calls)
    big = [c for c in calls if c.get("in", 0) >= 1024]
    big_in = sum(c.get("in", 0) for c in big)
    big_cached = sum(c.get("cached", 0) for c in big)
    first = calls[0] if calls else {}
    ts = t.get("ts") or (calls[-1].get("ts") if calls else 0)
    tools_n = [c["tools_n"] for c in calls if isinstance(c.get("tools_n"), int)]
    sys_n = [c["sys_n"] for c in calls if isinstance(c.get("sys_n"), int)]
    grouped = t.get("grp") if "grp" in t else next((c["grp"] for c in calls if "grp" in c), None)
    func = t.get("func") or first.get("func") or ""
    steps = t.get("steps") or max([c.get("step", 0) for c in calls] or [0])
    return {
        "id": tid, "kind": kind, "ts": ts, "when": _msk(ts).strftime("%d.%m %H:%M") if ts else "", "day": _day(ts) if ts else "",
        "func": func, "role": t.get("role") or first.get("role") or "", "model": t.get("model") or first.get("model") or "",
        "models": sorted({c.get("model") or "" for c in calls if c.get("model")}),
        "efforts": sorted({c.get("effort") for c in calls if c.get("effort")}),
        "usd": usd, "usdKnown": known, "unpricedCalls": len(calls) - len(priced_calls) if calls else 0,
        "steps": steps, "nCalls": len(calls), "in": tin, "cached": cached, "out": sum(c.get("out", 0) for c in calls),
        "reasoning": sum(c.get("reasoning", 0) for c in calls),
        "cachePct": round(100 * big_cached / big_in) if big_in else None, "bigIn": big_in,
        "toolsN": max(tools_n) if tools_n else None, "sysN": max(sys_n) if sys_n else None,
        "cacheOn": (None if not any("cache" in c for c in calls) else all(c.get("cache") for c in calls if "cache" in c)),
        "groups": t.get("groups") or [], "grouped": grouped, "esc": t.get("esc") or "", "toolErrors": t.get("tool_errors", 0),
        "toolCalls": t.get("tool_calls"), "ok": t.get("ok", True), "toolsMore": t.get("tools_more", 0), "repeat": bool(t.get("repeat")),
        "self": bool(t.get("self")) or func == SELF_FUNC, "hasSteps": bool(calls), "turnTs": t.get("ts"),
        "steps_list": [_step_row(c) for c in calls],
    }


def build_cards(rows: list) -> list:
    """Ходы и одиночные вызовы модели, новые сверху. Вызовы связаны с итогом хода по turn_id; у старых записей id нет."""
    by_turn, singles, legacy = {}, [], []
    for r in rows:
        k = r.get("kind")
        tid = r.get("turn")
        if k == "call":
            if tid:
                by_turn.setdefault(tid, {"calls": [], "turn": None})["calls"].append(r)
            else:
                singles.append(r)
        elif k == "turn":
            if tid:
                by_turn.setdefault(tid, {"calls": [], "turn": None})["turn"] = r
            else:
                legacy.append(r)
    cards = [_card(tid, e["calls"], e["turn"]) for tid, e in by_turn.items()]
    cards += [_card("c%d" % int(c.get("ts", 0) * 1000), [c], None, "call") for c in singles]
    cards += [_card("t%d" % int(t.get("ts", 0) * 1000), [], t, "legacy") for t in legacy]
    cards.sort(key=lambda c: c["ts"] or 0, reverse=True)
    return cards


def find_card(tid: str, days: int = MAX_PERIOD_DAYS, now: float = None):
    for c in build_cards(_rows(days, now)):
        if c["id"] == tid:
            return c
    return None


# ── Объяснения «почему дорого» ───────────────────────────────────────────────

def _f(code, level, title, text, fix=""):
    return {"code": code, "level": level, "title": title, "text": text, "fix": fix}


def _fmt_int(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ")


def explain(card: dict, cfg: dict) -> list:
    """Шаблонные правила: понятные причины, почему ход дорогой. Только по числам из журнала."""
    th = cfg["thresholds"]
    out = []
    ncalls = card["nCalls"]
    avg_in = card["in"] / ncalls if ncalls else 0
    label = FUNC_LABELS.get(card["func"], card["func"] or "запрос")
    if card["unpricedCalls"]:
        models = ", ".join(m for m in card["models"] if ai_usage.model_info(m) is None) or card["model"] or "модель"
        out.append(_f("unpriced", "info", "Цена не определена",
                      f"Для {models} в каталоге нет цены — стоимость хода неполная ({card['unpricedCalls']} из {ncalls} запросов без цены).",
                      "Это не «бесплатно». Сверьтесь со счётом провайдера."))
    if card["steps"] >= th["manySteps"]:
        out.append(_f("many_steps", "warn", "Много шагов",
                      f"Ход занял {card['steps']} шагов. На каждом шаге модель получает весь контекст заново "
                      f"(промпт, инструменты, историю и результаты), поэтому цена растёт почти пропорционально числу шагов.",
                      "Формулируйте запрос конкретнее; для фоновых задач ограничьте шаги. Если были ошибки инструментов — исправьте их причину."))
    if ncalls and avg_in >= th["bigInputTokens"]:
        parts = [f"В среднем {_fmt_int(avg_in)} входных токенов на один запрос."]
        if card["toolsN"]:
            parts.append(f"В каждый запрос уходило {card['toolsN']} инструментов.")
        if card["sysN"]:
            parts.append(f"Системный промпт — около {_fmt_int(card['sysN'])} знаков.")
        if card["grouped"] is False and (card["toolsN"] or 0) >= 30:
            fix = "Включите «Группы инструментов» (Настройки → Ассистент): модель получит только нужные инструменты, вход упадёт на треть и больше."
        elif card["func"] in ("triage", "study_brief", "notes_targets"):
            fix = "Это большой разовый объём данных (чаты, файлы). Назначьте роли дешёвую модель в «Модели по ролям»."
        else:
            fix = "Начните новый диалог (/new): длинная история и результаты инструментов тоже раздувают вход."
        out.append(_f("big_input", "warn", "Большой промпт", " ".join(parts), fix))
    if card["cachePct"] is not None and card["bigIn"] >= 4000 and card["cachePct"] < th["lowCachePct"]:
        info = ai_usage.model_info(card["model"])
        save = ""
        if info and info.get("cache") is not None:
            fresh = card["bigIn"] * (100 - card["cachePct"]) / 100
            gain = fresh * (info["in"] - info["cache"]) / 1e6
            if gain >= 0.0005:
                save = f" Если бы всё это взялось из кэша, ход был бы дешевле примерно на {usd_str(gain)}."
        out.append(_f("low_cache", "warn", "Кэш почти не сработал",
                      f"Из кэша взято {card['cachePct']}% входных токенов; остальное оплачено по полной цене (запись в кэш даже дороже обычного входа).{save}",
                      "Включите «Кэш промпта» в «Кэш и промпт» и не меняйте набор навыков и инструментов без нужды. "
                      "Кэш живёт недолго: после паузы в 10 минут и больше первый запрос всегда без кэша."
                      + (" Сейчас кэш промпта выключен." if card["cacheOn"] is False else "")))
    if card["out"] and card["reasoning"] >= 500 and 100 * card["reasoning"] / card["out"] >= th["reasoningPct"]:
        info = ai_usage.model_info(card["model"])
        cost_r = f" Это около {usd_str(card['reasoning'] * info['out'] / 1e6)}." if info else ""
        out.append(_f("reasoning", "warn", "Много токенов на рассуждения",
                      f"Модель потратила {_fmt_int(card['reasoning'])} токенов на рассуждения из {_fmt_int(card['out'])} выходных "
                      f"({round(100 * card['reasoning'] / card['out'])}%); они оплачиваются как выход.{cost_r}",
                      "Снизьте уровень в блоке «Рассуждения» для этой роли (low или none), если задача простая."))
    if card["esc"]:
        extra = ""
        if len(card["models"]) > 1:
            cheap = card["models"][0]
            extra = f" Использовались модели: {', '.join(card['models'])}."
            if _price_in(card["models"][-1]) and _price_in(cheap):
                extra += f" Сложная стоит в {round(_price_in(card['models'][-1]) / _price_in(cheap), 1)} раза дороже основной по входу."
        out.append(_f("escalation", "warn", "Ход ушёл на сложную модель",
                      f"Причина: {ESC_RU.get(card['esc'], card['esc'])}.{extra}",
                      "Если такие переходы не нужны — настройте «Эскалацию на сложную модель» (выключить или снизить дневной лимит)."))
    price = _price_in(card["model"])
    if price is not None and price >= th["expensiveModelIn"] and card["role"] != "complex":
        out.append(_f("expensive_model", "warn", "Дорогая модель для этой роли",
                      f"Роль «{card['role'] or '—'}» работает на {card['model']}: {usd_str(price)} за 1M входных токенов.",
                      "В «Модели по ролям» выберите экономичнее (например gpt-6-luna для фона, gpt-6.1-terra для основной)."))
    if card["toolErrors"] >= 2 or card["ok"] is False:
        out.append(_f("tool_errors", "warn", "Ошибки или незавершённый ход",
                      f"Ошибок инструментов: {card['toolErrors']}" + ("; ход не завершился (не уложился в шаги)." if card["ok"] is False else "."),
                      "Повторные ошибочные вызовы стоят шагов. Проверьте инструмент, на котором ход спотыкался."))
    if card["toolsMore"] >= 2:
        out.append(_f("tools_more", "info", "Группы инструментов подключались на лету",
                      f"Модель {card['toolsMore']} раз просила дополнительные группы; каждое подключение — лишний шаг.",
                      "Добавьте характерные слова в ключевые слова групп или включите нужную группу заранее."))
    if card["repeat"]:
        out.append(_f("repeat_q", "info", "Повтор вопроса",
                      "Это сообщение почти повторяет предыдущее за последние 10 минут — возможно, ответ не устроил.",
                      "Это признак, а не оценка качества."))
    if card["func"] not in ("chat", "") and not card["self"]:
        out.append(_f("background", "info", "Запрос не из чата",
                      f"Это «{label}» — запускалось не вашим сообщением в чате.",
                      "Расход таких задач ограничивается моделью роли и шагами; смотрите долю фона в сводке."))
    if card["self"]:
        out.append(_f("self", "info", "Анализ расходов", "Это запрос самого анализа расходов — в рекомендации не включается.", ""))
    if not [x for x in out if x["level"] == "warn"]:
        out.append(_f("plain", "info", "Явной причины нет",
                      f"Ничего из типичных причин не сработало (пороги — в настройках анализа). Ход стоил {usd_str(card['usd'])}"
                      f" за {card['steps'] or card['nCalls']} шаг(ов), {_fmt_int(card['in'])} входных токенов.", ""))
    out.sort(key=lambda x: 0 if x["level"] == "warn" else 1)
    return out


def public_card(card: dict, cfg: dict, steps: bool = True) -> dict:
    c = {k: v for k, v in card.items() if k not in ("steps_list", "turnTs", "ts")}
    c["usdLabel"] = usd_str(card["usd"]) if card["usdKnown"] else "цена не определена"
    if card["unpricedCalls"] and card["usdKnown"]:
        c["usdLabel"] += " + часть без цены"
    c["expensive"] = bool(card["usdKnown"] and card["usd"] >= cfg["thresholds"]["expensiveTurnUsd"] and not card["self"])
    c["funcLabel"] = FUNC_LABELS.get(card["func"], card["func"])
    c["why"] = explain(card, cfg)
    if steps:
        c["stepsList"] = [{k: v for k, v in s.items() if k != "ts"} | {"time": _msk(s["ts"]).strftime("%H:%M:%S") if s.get("ts") else ""}
                          for s in card["steps_list"]]
    return c


# ── Анализ периода ───────────────────────────────────────────────────────────

def _lines(calls: list, keyfn) -> list:
    g = {}
    for r in calls:
        k = keyfn(r)
        x = g.setdefault(k, {"key": k, "calls": 0, "in": 0, "cached": 0, "out": 0, "reasoning": 0, "usd": 0.0, "unpriced": 0})
        x["calls"] += 1
        x["in"] += r.get("in", 0)
        x["cached"] += r.get("cached", 0)
        x["out"] += r.get("out", 0)
        x["reasoning"] += r.get("reasoning", 0)
        x["usd"] += r.get("usd", 0.0)
        x["unpriced"] += 1 if ai_usage.is_unpriced(r) else 0
    out = sorted(g.values(), key=lambda x: (-x["usd"], x["key"]))
    for x in out:
        x["usd"] = round(x["usd"], 4)
        x["cachePct"] = round(100 * x["cached"] / x["in"]) if x["in"] else 0
    return out


def _total(calls: list) -> dict:
    tin = sum(r.get("in", 0) for r in calls)
    cached = sum(r.get("cached", 0) for r in calls)
    return {"calls": len(calls), "in": tin, "cached": cached, "out": sum(r.get("out", 0) for r in calls),
            "reasoning": sum(r.get("reasoning", 0) for r in calls),
            "usd": round(sum(r.get("usd", 0.0) for r in calls), 4), "cachePct": round(100 * cached / tin) if tin else 0,
            "unpricedCalls": sum(1 for r in calls if ai_usage.is_unpriced(r)),
            "unpricedModels": sorted({str(r.get("model") or "—") for r in calls if ai_usage.is_unpriced(r)})}


def _share(part, whole) -> int:
    return round(100 * part / whole) if whole else 0


def period_findings(calls: list, turns: list, cards: list, cfg: dict) -> list:
    th = cfg["thresholds"]
    out = []
    total_usd = sum(c.get("usd", 0.0) for c in calls)
    real = [c for c in cards if not c["self"]]
    exp = [c for c in real if c["usdKnown"] and c["usd"] >= th["expensiveTurnUsd"]]
    if exp:
        usd = sum(c["usd"] for c in exp)
        share = _share(usd, total_usd)
        out.append(_f("expensive_turns", "warn" if share >= 30 else "info", "Дорогие запросы",
                      f"{len(exp)} запросов стоили от {usd_str(th['expensiveTurnUsd'])} каждый — вместе {usd_str(usd)} ({share}% расхода периода).",
                      "Откройте карточки в «Дорогих запросах»: там причина по каждому."))
    big = [c for c in calls if c.get("in", 0) >= 1024]
    big_in = sum(c.get("in", 0) for c in big)
    if big_in >= 20000:
        pct = _share(sum(c.get("cached", 0) for c in big), big_in)
        zero = sum(1 for c in big if not c.get("cached"))
        if pct < th["lowCachePct"]:
            out.append(_f("low_cache", "warn", "Кэш промпта работает слабо",
                          f"Из кэша взято {pct}% входа (порог {int(th['lowCachePct'])}%); {zero} крупных запросов вообще без кэша.",
                          "Включите «Кэш промпта»; не меняйте набор навыков часто; длинные паузы между сообщениями сбрасывают кэш."))
    grp_turns = [t for t in turns if t.get("func") in ("chat", "plan_task", "voice") and "grp" in t]
    full = [t for t in grp_turns if not t.get("grp")]
    if len(full) >= 3 and _share(len(full), len(grp_turns)) >= th["fullSetPct"]:
        out.append(_f("full_set", "warn", "Ходы с полным набором инструментов",
                      f"{len(full)} из {len(grp_turns)} ходов ({_share(len(full), len(grp_turns))}%) шли со всеми инструментами — это десятки тысяч лишних входных токенов на каждом шаге.",
                      "Включите «Группы инструментов» в Настройки → Ассистент."))
    chat_turns = [t for t in turns if t.get("func") in ("chat", "plan_task", "study_brief", "voice") and not t.get("self")]
    esc = [t for t in chat_turns if t.get("esc")]
    if len(esc) >= 2 and _share(len(esc), len(chat_turns)) >= th["escalationPct"]:
        reasons = {}
        for t in esc:
            reasons[t["esc"]] = reasons.get(t["esc"], 0) + 1
        det = "; ".join(f"{ESC_RU.get(k, k)} — {v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1]))
        out.append(_f("escalation", "warn", "Частые эскалации на сложную модель",
                      f"{len(esc)} из {len(chat_turns)} ходов ({_share(len(esc), len(chat_turns))}%). Причины: {det}.",
                      "Сузьте правила эскалации (выключите её или понизьте дневной лимит); при «errors/repeat» чините инструмент."))
    many = [t for t in chat_turns if t.get("steps", 0) >= th["manySteps"]]
    broken = [t for t in chat_turns if t.get("tool_errors", 0) >= 2 or t.get("ok") is False]
    if many or broken:
        out.append(_f("loops", "warn" if len(many) + len(broken) >= 3 else "info", "Долгие и сбойные ходы",
                      f"Ходов с {int(th['manySteps'])}+ шагами: {len(many)}; с ошибками инструментов или без результата: {len(broken)}.",
                      "Смотрите их карточки; каждый лишний шаг повторно отправляет весь контекст."))
    out_tok = sum(c.get("out", 0) for c in calls)
    reas = sum(c.get("reasoning", 0) for c in calls)
    if out_tok >= 2000 and _share(reas, out_tok) >= th["reasoningPct"]:
        out.append(_f("reasoning", "warn", "Много токенов на рассуждения",
                      f"Рассуждения — {_share(reas, out_tok)}% выходных токенов ({_fmt_int(reas)} из {_fmt_int(out_tok)}).",
                      "Снизьте уровень в блоке «Рассуждения» для ролей с простыми запросами."))
    bg = {}
    for c in calls:
        if c.get("func") not in ("chat", "voice", SELF_FUNC, None, ""):
            bg[c.get("func")] = bg.get(c.get("func"), 0.0) + c.get("usd", 0.0)
    bg_usd = sum(bg.values())
    if total_usd and _share(bg_usd, total_usd) >= th["backgroundPct"]:
        top = ", ".join(f"{FUNC_LABELS.get(k, k)} {usd_str(v)}" for k, v in sorted(bg.items(), key=lambda kv: -kv[1])[:3])
        out.append(_f("background", "warn", "Много расходов на фон",
                      f"Фоновые задачи (не чат) — {_share(bg_usd, total_usd)}% расхода: {top}.",
                      "Назначьте фоновым ролям экономичную модель (gpt-6-luna, рассуждения none) и ограничьте частоту задач."))
    grouped_turns = [t for t in turns if t.get("grp")]
    if grouped_turns:
        tm = sum(t.get("tools_more", 0) for t in grouped_turns) / len(grouped_turns)
        if tm >= th["toolsMorePerTurn"] and len(grouped_turns) >= 5:
            out.append(_f("tools_more", "info", "Частое подключение групп на лету",
                          f"В среднем {round(tm, 2)} подключений на ход: группа подбирается не сразу, каждый раз это лишний шаг.",
                          "Расширьте ключевые слова групп под ваши формулировки."))
    by_role = _lines(calls, lambda r: r.get("role") or "—")
    for ln in by_role:
        price = _price_in(next((c.get("model") for c in calls if (c.get("role") or "—") == ln["key"]), ""))
        if ln["key"] != "complex" and price is not None and price >= th["expensiveModelIn"] and total_usd and _share(ln["usd"], total_usd) >= 10:
            out.append(_f("expensive_model", "warn", "Дорогая модель у роли",
                          f"Роль «{ln['key']}» — {_share(ln['usd'], total_usd)}% расхода на модели за {usd_str(price)} за 1M входа.",
                          "В «Модели по ролям» выберите дешевле, если задачи простые."))
    tot = _total(calls)
    if tot["unpricedCalls"]:
        out.append(_f("unpriced", "info", "Цена не определена",
                      f"{tot['unpricedCalls']} запросов без цены в каталоге (модели: {', '.join(tot['unpricedModels'])}) — итог занижен, это «неизвестно», не «бесплатно».",
                      "Сверьтесь со счётом провайдера."))
    rep = [t for t in turns if t.get("repeat")]
    if rep:
        out.append(_f("repeat_q", "info", "Повторы вопросов",
                      f"{len(rep)} раз вопрос почти повторял предыдущий за 10 минут. Это признак возможной проблемы, не оценка качества.", ""))
    selfc = [c for c in cards if c["self"]]
    if selfc:
        out.append(_f("self", "info", "Сам анализ расходов",
                      f"Анализ расходов стоил {usd_str(sum(c['usd'] for c in selfc))} ({len(selfc)} раз). В рекомендации не включён.", ""))
    out.sort(key=lambda x: 0 if x["level"] == "warn" else 1)
    return out


_FAIL_FIX = {
    "bad_args": "Модель передаёт аргументы не по схеме. В ошибках уже есть подсказки, что не хватает и что допустимо; если не уходит — уточните описание полей инструмента.",
    "unknown_name": "Модель называет несуществующий раздел, коллекцию или инструмент. В ошибке теперь перечислены допустимые значения; при частых сбоях проверьте описание и группы инструментов.",
    "not_found": "Модель использует id, которого нет (выдумывает вместо чтения). Подсказка в ошибке отправляет её в get_data за актуальным id.",
    "forbidden": "Инструмент вызывается там, где он недоступен (не владелец, фоновый режим). Проверьте, какие навыки и группы доступны в этом режиме.",
    "disabled": "Инструмент вызывается, когда навык или интеграция выключены или не подключены. Проверьте переключатели навыков и ключи.",
    "rate_limit": "Внешний сервис ограничивает частоту — не вина промпта; уменьшите частоту обращений.",
    "timeout": "Внешний сервис не отвечает вовремя — проверьте подключение интеграции.",
    "network": "Сбои связи с внешним сервисом — проверьте интеграцию, это не вина промпта.",
    "exception": "Инструмент падает с исключением на сервере — нужен разбор по логам сервера (в журнал попадает только факт и класс).",
    "repeat_blocked": "Модель повторяла один и тот же неудачный вызов; защита остановила повтор, не оплачивая пустой шаг.",
    "too_large": "Результат или файл слишком велик — сузьте запрос.",
    "other": "Тип ошибки не опознан; посмотрите на сам инструмент.",
}


FIRST_STEP_GAP_MIN = 5      # кэш OpenAI без расширенного срока живёт 5–10 минут без обращений
_FIRST_STEP_OVERHEAD = 150  # токенов нового сообщения пользователя: их кэшировать нельзя
FIRST_STEP_CAUSES = {
    "warm": "кэш сработал",
    "first": "первый ход периода",
    "pause": "пауза между ходами дольше 5 минут",
    "groups": "набор инструментов отличался от прошлого хода",
    "same": "набор тот же, пауза короткая, а кэша нет",
}


def _chat_turns_from_calls(calls: list, turn_rows: list) -> list:
    """Ходы чата из журнала: вызовы по turn_id, у старых записей (без id) — по порядку шагов; итог хода — по id или по времени."""
    cs = sorted([c for c in calls if c.get("func") == "chat"], key=lambda c: (c.get("ts", 0), c.get("step", 0)))
    groups, cur = [], None
    for c in cs:
        tid = c.get("turn")
        new = (cur is None or c.get("step", 1) == 1 or (tid and tid != cur["tid"]) or (not tid and cur["tid"])
               or c.get("ts", 0) - cur["calls"][-1].get("ts", 0) > 600)
        if new:
            cur = {"tid": tid, "calls": [c]}
            groups.append(cur)
        else:
            cur["calls"].append(c)
    rows = sorted([t for t in turn_rows if t.get("func") == "chat"], key=lambda t: t.get("ts", 0))
    by_id = {t["turn"]: t for t in rows if t.get("turn")}
    legacy = [t for t in rows if not t.get("turn")]
    lts = [t.get("ts", 0) for t in legacy]
    used = set()
    out = []
    for g in groups:
        calls_g = g["calls"]
        first = calls_g[0]
        if first.get("step", 1) != 1:
            continue
        t = by_id.get(g["tid"]) if g["tid"] else None
        if t is None and not g["tid"]:
            last = calls_g[-1].get("ts", 0)
            i = bisect.bisect_left(lts, last - 1)
            for q in range(i, min(i + 3, len(legacy))):
                if q not in used and legacy[q].get("ts", 0) - last < 30:
                    used.add(q)
                    t = legacy[q]
                    break
        out.append({"calls": calls_g, "turn": t, "start": first.get("ts", 0), "end": calls_g[-1].get("ts", 0)})
    out.sort(key=lambda x: x["start"])
    return out


def first_step_stats(calls: list, turn_rows: list, cfg: dict = None) -> dict:
    """Первый шаг хода чата отдельно от остальных: доля кэша, цена «холодных» первых шагов и причина, почему кэша нет.
    Причины определяются по паузе до прошлого хода и по набору групп инструментов (из итога хода). «ceiling» — верхняя граница
    экономии, если бы кэшировалась вся повторяющаяся часть входа, а не прогноз."""
    ts = _chat_turns_from_calls(calls, turn_rows)
    chat_usd = sum(c.get("usd", 0.0) for t in ts for c in t["calls"])
    buckets = {k: {"turns": 0, "usd": 0.0, "ceilingUsd": 0.0, "in": 0} for k in FIRST_STEP_CAUSES}
    f_in = f_cached = f_usd = l_in = l_cached = 0
    prev = None
    for t in ts:
        c = t["calls"][0]
        inp, cached = c.get("in", 0), c.get("cached", 0)
        f_in += inp
        f_cached += cached
        f_usd += c.get("usd", 0.0)
        for x in t["calls"][1:]:
            l_in += x.get("in", 0)
            l_cached += x.get("cached", 0)
        groups = tuple(sorted((t["turn"] or {}).get("groups") or [])) if t["turn"] else None
        if inp and cached >= 0.5 * inp:
            cause = "warm"
        elif prev is None:
            cause = "first"
        elif (t["start"] - prev["end"]) / 60 >= FIRST_STEP_GAP_MIN:
            cause = "pause"
        elif groups and prev["groups"] and groups != prev["groups"]:
            cause = "groups"
        else:
            cause = "same"
        b = buckets[cause]
        b["turns"] += 1
        b["usd"] += c.get("usd", 0.0)
        b["in"] += inp
        if cause != "warm" and not ai_usage.is_unpriced(c) and inp > cached:
            full = max(cached, inp - _FIRST_STEP_OVERHEAD)
            b["ceilingUsd"] += max(0.0, ai_usage.cost(c.get("model"), inp, cached) - ai_usage.cost(c.get("model"), inp, full))
        prev = {"end": t["end"], "groups": groups}
    n = len(ts)
    cold = sum(b["usd"] for k, b in buckets.items() if k != "warm")
    ceiling = sum(b["ceilingUsd"] for k, b in buckets.items() if k != "warm")
    for b in buckets.values():
        b["usd"] = round(b["usd"], 4)
        b["ceilingUsd"] = round(b["ceilingUsd"], 4)
    return {
        "turns": n, "in": f_in, "cached": f_cached, "cachePct": round(100 * f_cached / f_in) if f_in else 0,
        "laterCachePct": round(100 * l_cached / l_in) if l_in else None,
        "usd": round(f_usd, 4), "chatUsd": round(chat_usd, 4), "sharePct": _share(f_usd, chat_usd),
        "coldUsd": round(cold, 4), "ceilingUsd": round(ceiling, 4), "ceilingPct": _share(ceiling, chat_usd),
        "buckets": buckets, "causes": FIRST_STEP_CAUSES, "gapMin": FIRST_STEP_GAP_MIN,
        "note": "ceiling — верхняя граница, а не прогноз: она предполагает, что при том же начале запроса кэшируется весь вход, кроме нового сообщения.",
    }


def first_step_findings(fs: dict, cfg: dict) -> list:
    th = cfg["thresholds"]
    if not fs or fs["turns"] < 10:
        return []
    low = fs["cachePct"] < th["lowCachePct"]
    if not (low and fs["sharePct"] >= th["firstStepPct"]):
        return []
    b = fs["buckets"]
    cold = [(k, v) for k, v in b.items() if k not in ("warm", "first")]
    key, _ = max(cold, key=lambda kv: kv[1]["ceilingUsd"]) if cold else ("same", None)
    fixes = {
        "pause": "Паузы между ходами дольше 5 минут остужают кэш: включите «Срок жизни кэша» 24 часа (Настройки → Ассистент → «Кэш и промпт»).",
        "groups": "Набор групп инструментов меняется между ходами и ломает начало запроса: увеличьте «липкость» набора и/или задайте постоянные группы "
                  "(«Группы инструментов»), либо выключите подбор групп. Сравните цену: больший набор дороже на холодном ходе.",
        "same": "Набор и пауза те же, а кэша нет: причина не в наборе групп. Скачайте выгрузку для разбора и посмотрите sameShortGapMissed — "
                "если префикс совпадал, а кэша нет, дело в кэше на стороне API (маршрутизация, вытеснение), а не в промпте.",
    }
    cause = FIRST_STEP_CAUSES[key]
    return [_f("first_step_cold", "warn", "Первый шаг хода почти не использует кэш",
               f"Первые шаги — {fs['sharePct']}% расхода чата ({usd_str(fs['usd'])}), кэша в них {fs['cachePct']}% против "
               f"{fs['laterCachePct'] if fs['laterCachePct'] is not None else '—'}% на следующих шагах. Самая крупная причина — «{cause}» "
               f"(до {usd_str(b[key]['ceilingUsd'])} верхней границы экономии; всего по всем причинам до {usd_str(fs['ceilingUsd'])}, {fs['ceilingPct']}% расхода чата — это потолок, не прогноз).",
               fixes.get(key, ""))]


def diag_findings(failures: list, stops: dict, prefix: dict, cfg: dict) -> list:
    """Выводы по журналу диагностики (ai_diag): какие инструменты падают, как часто срабатывает защита, стабилен ли префикс."""
    th = cfg["thresholds"]
    out = []
    bad = [f for f in failures if f["calls"] >= 5 and f["fails"] and f["failPct"] >= th["toolFailPct"]]
    for f in bad[:3]:
        cls, n = max(f["classes"].items(), key=lambda kv: kv[1])
        out.append(_f("tool_failures", "warn", f"Инструмент {f['name']} часто падает",
                      f"{f['fails']} сбоев из {f['calls']} вызовов ({f['failPct']}%), чаще всего — «{cls}» ({n}).", _FAIL_FIX.get(cls, "")))
    turns = sum(stops.values())
    cut = stops.get("step_limit", 0) + stops.get("error_streak", 0)
    if turns >= 5 and _share(cut, turns) >= th["stopPct"]:
        out.append(_f("stops", "warn", "Ходы останавливает лимит шагов или ошибки подряд",
                      f"{cut} из {turns} ходов ({_share(cut, turns)}%): лимит шагов — {stops.get('step_limit', 0)}, ошибки подряд — {stops.get('error_streak', 0)}.",
                      "Откройте карточки таких ходов и таблицу «Какие инструменты падают»; лимит шагов и защита настраиваются в «Защита от повторов»."))
    for x in (prefix.get("byFunc") or []):
        if x["turns"] >= 5 and _share(x["changes"], x["turns"] - 1) >= th["prefixChangePct"]:
            part = ("промпта" if x["sysChanges"] >= x["toolsChanges"] else "набора инструментов")
            fix = ("Стабильная часть промпта меняется между ходами: проверьте, включён ли «Кэш и промпт», и что не меняются навыки/настройки, влияющие на текст."
                   if x["sysChanges"] >= x["toolsChanges"] else
                   "Набор инструментов меняется между ходами (группы выбираются по смыслу запроса): это сбрасывает кэш; выключите группы или смотрите, какие группы подключаются.")
            out.append(_f("prefix_unstable", "warn", f"Префикс запроса «{FUNC_LABELS.get(x['func'], x['func'])}» часто меняется",
                          f"Менялся в {x['changes']} из {x['turns'] - 1} переходов между ходами (из-за {part}); кэш на шагах без смены — "
                          f"{x['cachePctSame'] if x['cachePctSame'] is not None else '—'}%, со сменой — {x['cachePctChanged'] if x['cachePctChanged'] is not None else '—'}%.", fix))
            break
    return out


def analyze(days: int, cfg: dict, now: float = None, top: int = None) -> dict:
    now = now if now is not None else _now()
    days = max(1, min(int(days or 7), MAX_PERIOD_DAYS))
    top = max(1, min(int(top or cfg["view"]["top"]), 50))
    rows2 = _rows(days * 2, now)
    cut = now - days * 86400
    rows = [r for r in rows2 if r.get("ts", 0) >= cut]
    prev_rows = [r for r in rows2 if r.get("ts", 0) < cut]
    calls = [r for r in rows if r.get("kind") == "call"]
    turns = [r for r in rows if r.get("kind") == "turn"]
    prev_calls = [r for r in prev_rows if r.get("kind") == "call"]
    cards = build_cards(rows)
    real = [c for c in cards if not c["self"]]
    ranked = sorted([c for c in real if c["usdKnown"]], key=lambda c: -c["usd"])[:top]
    total = _total(calls)
    prev = _total(prev_calls)
    chat_turns = [t for t in turns if t.get("func") in ("chat", "plan_task", "study_brief", "voice")]
    types = {}
    for c in real:
        if not c["usdKnown"]:
            continue
        key = ("чат: " + ", ".join(sorted(g for g in c["groups"] if g not in ("core", "plan", "bot_history", "widgets"))) if c["func"] == "chat" and c["groups"]
               else ("чат: полный набор" if c["func"] == "chat" and c["grouped"] is False
                     else FUNC_LABELS.get(c["func"], c["func"] or "—")))
        x = types.setdefault(key, {"key": key, "turns": 0, "usd": 0.0})
        x["turns"] += 1
        x["usd"] += c["usd"]
    by_type = sorted(types.values(), key=lambda x: -x["usd"])[:8]
    for x in by_type:
        x["usd"] = round(x["usd"], 4)
        x["avg"] = round(x["usd"] / x["turns"], 4) if x["turns"] else 0
    findings = period_findings(calls, turns, cards, cfg) if calls else []
    first_step = first_step_stats(calls, turns, cfg)
    findings += first_step_findings(first_step, cfg)
    diag = {"toolFailures": [], "stops": {}, "prefix": {"byFunc": []}, "file": {}}
    if ai_diag:
        try:
            drows = ai_diag.read_rows(days, now)
            diag = {"toolFailures": ai_diag.tool_failures(days, now, drows), "stops": ai_diag.stop_reasons(days, now, drows),
                    "prefix": ai_diag.prefix_stats(days, now, drows), "file": ai_diag.file_info(), "enabled": ai_diag.get_config()["enabled"]}
            findings += diag_findings(diag["toolFailures"], diag["stops"], diag["prefix"], cfg)
        except Exception:
            pass
    not_measured = []
    if not calls:
        not_measured.append("За период нет записей журнала: расход не измерялся (бот не отвечал или журнал новый).")
    if any(c["kind"] == "legacy" for c in cards):
        not_measured.append("Часть ходов записана до появления turn_id: по ним нет шагов и токенов, только итог.")
    if not any("grp" in t for t in turns):
        not_measured.append("Режим групп инструментов у ходов этого периода не записан — правило «полный набор» не применялось.")
    if ai_diag and not diag["toolFailures"] and not diag["stops"]:
        not_measured.append("Журнал диагностики за период пуст (выключен или новый): ошибки инструментов, причины остановок и стабильность префикса не измерены.")
    not_measured.append("Качество и пользу ответов измерить нельзя: показаны только признаки проблем (ошибки, эскалации, повторы).")
    exp = [c for c in ranked if c["usd"] >= cfg["thresholds"]["expensiveTurnUsd"]]
    return {
        "days": days, "generatedAt": round(now, 3), "total": total, "prev": prev,
        "byDay": sorted(_lines(calls, lambda r: _day(r.get("ts", 0))), key=lambda x: x["key"], reverse=True),
        "byRole": _lines(calls, lambda r: r.get("role") or "—"), "byModel": _lines(calls, lambda r: r.get("model") or "—"),
        "byFunc": _lines(calls, lambda r: r.get("func") or "—"), "byType": by_type,
        "quality": {"turns": len(chat_turns), "notFinished": sum(1 for t in chat_turns if not t.get("ok")),
                    "toolErrors": sum(t.get("tool_errors", 0) for t in chat_turns), "escalated": sum(1 for t in chat_turns if t.get("esc")),
                    "repeats": sum(1 for t in turns if t.get("repeat")),
                    "avgSteps": round(sum(t.get("steps", 0) for t in chat_turns) / len(chat_turns), 1) if chat_turns else 0},
        "top": [public_card(c, cfg, steps=False) for c in ranked],
        "expensive": {"count": len(exp), "usd": round(sum(c["usd"] for c in exp), 4)},
        "findings": findings, "notMeasured": not_measured, "diag": diag, "firstStep": first_step,
        "digest": {"usd": total["usd"], "codes": sorted({f["code"] for f in findings if f["level"] == "warn"})},
    }


def compact_analysis(a: dict, focus: str = "all", limit_lines: int = 5) -> dict:
    """Короткий вид для инструмента ассистента: без длинных списков, чтобы не раздувать контекст хода."""
    focus_codes = {"expensive": ("expensive_turns", "expensive_model", "loops"), "cache": ("low_cache",), "escalation": ("escalation",),
                   "background": ("background",), "reasoning": ("reasoning",), "tools": ("full_set", "tools_more"),
                   "errors": ("tool_failures", "stops"), "prefix": ("prefix_unstable", "low_cache")}
    fs = a["findings"]
    if focus in focus_codes:
        fs = [f for f in fs if f["code"] in focus_codes[focus]]
    prev = a["prev"]["usd"]
    chg = f"{'+' if a['total']['usd'] >= prev else '−'}{abs(_share(a['total']['usd'] - prev, prev))}%" if prev else None
    out = {"days": a["days"], "total": a["total"], "prevUsd": prev, "change": chg,
           "expensive": a["expensive"], "findings": [{k: f[k] for k in ("code", "level", "title", "text", "fix")} for f in fs],
           "byFunc": a["byFunc"][:limit_lines], "byRole": a["byRole"][:limit_lines], "byModel": a["byModel"][:limit_lines],
           "byType": a["byType"][:limit_lines], "quality": a["quality"], "notMeasured": a["notMeasured"],
           "toolFailures": [x for x in a["diag"]["toolFailures"] if x["fails"]][:limit_lines], "stops": a["diag"]["stops"],
           "firstStep": {k: a["firstStep"][k] for k in ("turns", "cachePct", "laterCachePct", "usd", "sharePct", "coldUsd", "ceilingUsd", "ceilingPct", "buckets")}}
    if a["total"]["unpricedCalls"]:
        out["warning"] = "У части запросов цена не определена — итог занижен."
    return out


def short_card(public: dict) -> dict:
    keys = ("id", "when", "funcLabel", "model", "usdLabel", "steps", "in", "cached", "out", "reasoning", "toolsN", "groups", "esc", "expensive")
    c = {k: public.get(k) for k in keys}
    c["why"] = [f"{w['title']}: {w['text']}" + (f" → {w['fix']}" if w.get("fix") else "") for w in public.get("why", [])[:4]]
    return c


# ── Отчёт ────────────────────────────────────────────────────────────────────

def _signed_pct(cur, prev):
    if not prev:
        return ""
    p = _share(cur - prev, prev)
    return f" ({'+' if p >= 0 else '−'}{abs(p)}%)"


def render_report(a: dict, cfg: dict) -> str:
    """Текст отчёта для Telegram (HTML). Шаблон — $0."""
    t = a["total"]
    e = html.escape
    lines = [f"📊 <b>Расход ИИ за {a['days']} дн.</b>",
             f"Всего: <b>{usd_str(t['usd'])}</b>{_signed_pct(t['usd'], a['prev']['usd'])} · запросов {t['calls']} · из кэша {t['cachePct']}%"]
    if t["unpricedCalls"]:
        lines.append(f"⚠️ Цена не определена у {t['unpricedCalls']} запросов ({e(', '.join(t['unpricedModels']))}) — сумма занижена.")
    if not t["calls"]:
        lines.append("За период запросов к ИИ не было.")
    else:
        if a["expensive"]["count"]:
            lines.append(f"Дорогих запросов (от {usd_str(cfg['thresholds']['expensiveTurnUsd'])}): {a['expensive']['count']} на {usd_str(a['expensive']['usd'])}.")
        if a["top"]:
            lines.append("\n<b>Самые дорогие</b>")
            for i, c in enumerate(a["top"][:3], 1):
                why = next((w for w in c["why"] if w["level"] == "warn"), c["why"][0])
                lines.append(f"{i}. {e(c['usdLabel'])} · {e(c['funcLabel'] or '—')} · {e(c['when'])} — {e(why['title'].lower())}")
        warns = [f for f in a["findings"] if f["level"] == "warn"][:4]
        if warns:
            lines.append("\n<b>Что заметил</b>")
            for f in warns:
                lines.append(f"• <b>{e(f['title'])}.</b> {e(f['text'])}" + (f"\n  → {e(f['fix'])}" if f["fix"] else ""))
        elif a["findings"]:
            lines.append("\nЯвных проблем нет.")
        if a["byFunc"]:
            lines.append("\n<b>По задачам:</b> " + e("; ".join(f"{FUNC_LABELS.get(x['key'], x['key'])} {usd_str(x['usd'])}" for x in a["byFunc"][:4])))
    lines.append("\n<i>Подробности: Настройки → Ассистент → «Анализ использования нейросетей». Качество ответов тут не оценивается.</i>")
    text = "\n".join(lines)
    return text[:3800]


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or ""))


def changed(a: dict, state: dict, cfg: dict) -> bool:
    last = (state.get("lastReport") or {}).get("digest")
    if not last:
        return True
    new_codes = set(a["digest"]["codes"]) - set(last.get("codes") or [])
    if new_codes:
        return True
    prev = last.get("usd") or 0
    cur = a["digest"]["usd"]
    if not prev:
        return cur > 0
    return abs(cur - prev) * 100 / prev >= cfg["report"]["changePct"]


def report_due(cfg: dict, state: dict, now_msk: datetime) -> bool:
    r = cfg["report"]
    if not r["enabled"] or now_msk.isoweekday() != r["weekday"]:
        return False
    if state.get("lastReportDate") == now_msk.strftime("%Y-%m-%d"):
        return False
    return now_msk.strftime("%H:%M") >= r["time"]


REPORT_LLM_SYSTEM = (
    "Ты пересказываешь отчёт о расходах на ИИ-ассистента для владельца. Данные — только числа и метрики. Напиши по-русски, "
    "простыми словами, до 900 знаков: сколько потрачено, что изменилось, 1–3 причины дороговизны и что поменять в настройках. "
    "Не придумывай числа, которых нет в данных. Не оценивай качество ответов — его нельзя измерить. Если цена не определена — скажи об этом.")


def run_report(app: dict, send, llm=None, now: float = None, force: bool = False, deliver: bool = True) -> dict:
    """Строит отчёт и (если deliver) отправляет. send(text) → число получателей. llm(system, user, max_tokens) → {"text","usd","model"}.
    Без force: пропуск, если ничего не изменилось и sendIfNoChange выключен. Дата отметки ставится даже при ошибке — без повторов в тот же день."""
    cfg = config(app)
    now = now if now is not None else _now()
    with _run_lock:
        state = load_state()
        a = analyze(cfg["report"]["periodDays"], cfg, now)
        res = {"ok": True, "days": a["days"], "digest": a["digest"]}
        if not force and not cfg["report"]["sendIfNoChange"] and not changed(a, state, cfg):
            res.update(status="skipped", message="Изменений с прошлого отчёта нет — не отправляю (настройка «Слать, если изменений нет»).")
            if deliver:
                state["lastReportDate"] = _msk(now).strftime("%Y-%m-%d")
                state["lastReport"] = {**(state.get("lastReport") or {}), "checkedAt": round(now, 3), "status": "skipped"}
                save_state(state)
            return res
        text = render_report(a, cfg)
        mode, model_usd, model_name = "template", None, ""
        if cfg["report"]["mode"] == "model" and llm:
            try:
                r = llm(REPORT_LLM_SYSTEM, strip_html(text)[:3500], 600)
                body = (r.get("text") or "").strip()
                if body:
                    head = text.split("\n")[0]
                    text = f"{head}\n{html.escape(body[:1200])}\n\n<i>Пересказ моделью: {usd_str(r.get('usd')) if r.get('usd') else 'цена не определена'}</i>"
                    mode, model_usd, model_name = "model", r.get("usd"), r.get("model") or ""
            except Exception as e:
                res["modelError"] = f"{e.__class__.__name__}: {str(e)[:120]}"
        res.update(text=text, mode=mode)
        sent = 0
        if deliver:
            try:
                sent = int(send(text) or 0) if send else 0
            except Exception as e:
                res["sendError"] = f"{e.__class__.__name__}: {str(e)[:120]}"
            res["sent"] = sent
            res["status"] = "sent" if sent else "no_recipients"
            if not sent:
                res["message"] = "Некому отправить: включите категорию «Расход ИИ» для чата в Настройки → Маршрутизация."
            state["lastReportDate"] = _msk(now).strftime("%Y-%m-%d")
        else:
            res["status"] = "preview"
        if deliver:
            state["lastReport"] = {"at": round(now, 3), "when": _msk(now).strftime("%d.%m.%Y %H:%M"), "days": a["days"], "status": res["status"],
                                   "sent": sent, "mode": mode, "modelUsd": model_usd, "model": model_name, "digest": a["digest"],
                                   "text": strip_html(text)[:3500]}
            save_state(state)
        return res


def tick(load_app, send, llm, now_msk: datetime = None) -> bool:
    """Минутный цикл: отчёт в назначенный день и время (МСК); пропущенная минута догоняется в тот же день. → запущен ли отчёт."""
    app = load_app() or {}
    if not skill_on(app.get("telegramSkills")):
        return False
    cfg = config(app)
    now_msk = now_msk or datetime.now(timezone.utc).astimezone(MSK)
    if not report_due(cfg, load_state(), now_msk):
        return False
    if _run_lock.locked():
        return False
    run_report(app, send, llm, now_msk.timestamp())
    return True


# ── Комментарий ИИ «как исправить» ───────────────────────────────────────────

EXPLAIN_SYSTEM = (
    "Ты разбираешь расходы на ИИ-ассистента Джарвис. Данные ниже — только числа и метрики от программы. Объясни по-русски, коротко "
    "(до 8 предложений), почему ход или период дорогой и что конкретно изменить в настройках. Названия блоков: «Модели по ролям», "
    "«Рассуждения», «Эскалация на сложную модель», «Группы инструментов», «Кэш и промпт». Не придумывай числа, которых нет в данных. "
    "Качество ответов измерить нельзя: советуя дешевле, назови риск. Если цена не определена — так и скажи. Без вступлений и повторения данных.")


def _facts_turn(card: dict, cfg: dict) -> dict:
    pub = public_card(card, cfg, steps=False)
    return {"scope": "turn", "func": pub["func"], "role": pub["role"], "model": pub["model"], "usd": pub["usdLabel"], "steps": pub["steps"],
            "in": pub["in"], "cached": pub["cached"], "out": pub["out"], "reasoning": pub["reasoning"], "toolsN": pub["toolsN"],
            "groups": pub["groups"], "esc": pub["esc"], "toolErrors": pub["toolErrors"],
            "steps_detail": [{"in": s["in"], "cached": s["cached"], "out": s["out"], "reasoning": s["reasoning"], "usd": s["usd"], "model": s["model"]}
                             for s in card["steps_list"][:12]],
            "findings": [{"title": w["title"], "text": w["text"]} for w in pub["why"]], "thresholds": cfg["thresholds"]}


def _facts_period(a: dict, cfg: dict) -> dict:
    return {"scope": "period", "days": a["days"], "total": a["total"], "prevUsd": a["prev"]["usd"], "expensive": a["expensive"],
            "findings": [{"title": f["title"], "text": f["text"]} for f in a["findings"]],
            "byFunc": a["byFunc"][:5], "byRole": a["byRole"][:5], "byModel": a["byModel"][:5], "quality": a["quality"],
            "top": [{"usd": c["usdLabel"], "func": c["func"], "model": c["model"], "steps": c["steps"], "why": [w["title"] for w in c["why"][:3]]}
                    for c in a["top"][:5]], "thresholds": cfg["thresholds"]}


def _user_text_for(card: dict, app: dict) -> str:
    """Начало сообщения пользователя для комментария — только по отдельному переключателю, при включённом turnLog, не для здоровья/браузера."""
    if not card.get("turnTs") or card["kind"] != "turn":
        return ""
    if not (ai_usage.normalize((app or {}).get("settings") or {}).get("turnLog")):
        return ""
    for r in ai_usage.turns_log():
        if abs(r.get("ts", 0) - card["turnTs"]) < 0.002 and r.get("func") == card["func"]:
            if any(str(t).startswith(("health_", "browse_")) for t in r.get("tools") or []) or "health" in (r.get("groups") or []):
                return ""
            return str(r.get("text") or "")[:400]
    return ""


def estimate_comment_usd(model: str, chars: int = 6000):
    """Прикидка цены комментария: вход ≈ знаки/2.5 + промпт, выход до 600 токенов. None — модели нет в каталоге."""
    if ai_usage.model_info(model or "") is None:
        return None
    return ai_usage.cost(model, int(chars / 2.5) + 300, 0, 600)


def _recent_comments(state: dict, now: float) -> list:
    return [t for t in (state.get("commentLog") or []) if now - t < 86400]


def explain_ai(app: dict, scope: dict, llm, now: float = None) -> dict:
    """Комментарий модели «как исправить» по ходу ({"turn": id}) или периоду ({"days": n}). Кэш по содержимому фактов,
    дневной лимит и пауза между запросами. llm(system, user, max_tokens) → {"text","usd","model"}."""
    cfg = config(app)
    now = now if now is not None else _now()
    scope = scope or {}
    if scope.get("turn"):
        card = find_card(str(scope["turn"]), now=now)
        if not card:
            return {"error": "Ход не найден (журнал хранит до 120 дней)."}
        facts = _facts_turn(card, cfg)
        text_in = _user_text_for(card, app) if cfg["sendText"] else ""
        label = "ход"
    else:
        a = analyze(scope.get("days") or cfg["view"]["days"], cfg, now)
        if not a["total"]["calls"]:
            return {"error": "За период нет данных."}
        facts = _facts_period(a, cfg)
        text_in = ""
        label = f"период {a['days']} дн."
    user = json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
    if text_in:
        user += "\nНачало сообщения пользователя: " + text_in
    key = hashlib.sha1((user + ("|T" if text_in else "")).encode("utf-8")).hexdigest()[:20]
    with _lock:
        state = load_state()
        cache = state.get("comments") or {}
        hit = cache.get(key)
        if hit:
            return {"ok": True, "cached": True, "text": hit["text"], "usd": hit.get("usd"), "usdLabel": usd_str(hit["usd"]) if hit.get("usd") else "цена не определена",
                    "model": hit.get("model", ""), "at": hit.get("at"), "label": label, "sentText": bool(hit.get("sentText"))}
        used = _recent_comments(state, now)
        if len(used) >= cfg["comment"]["dailyLimit"]:
            return {"error": f"Дневной лимит комментариев ИИ исчерпан ({cfg['comment']['dailyLimit']}). Он настраивается в «Анализ использования нейросетей»."}
        if used and now - max(used) < 10:
            return {"error": "Слишком часто: подождите несколько секунд."}
        state["commentLog"] = used + [now]
        save_state(state)
    if llm is None:
        return {"error": "Для комментария нужен ключ ИИ (роль «Фоновая»): Настройки → Ассистент."}
    try:
        r = llm(EXPLAIN_SYSTEM, user[:12000], 700)
    except Exception as e:
        with _lock:
            st = load_state()
            st["commentLog"] = [t for t in (st.get("commentLog") or []) if t != now]
            save_state(st)
        return {"error": f"Не удалось получить комментарий: {str(e)[:160]}"}
    body = (r.get("text") or "").strip()[:cfg["comment"]["maxChars"]]
    if not body:
        return {"error": "Модель вернула пустой ответ."}
    entry = {"text": body, "usd": r.get("usd"), "model": r.get("model") or "", "at": round(now, 3), "sentText": bool(text_in)}
    with _lock:
        st = load_state()
        cache = st.get("comments") or {}
        cache[key] = entry
        if len(cache) > 40:
            for k in sorted(cache, key=lambda k: cache[k].get("at", 0))[:len(cache) - 40]:
                cache.pop(k, None)
        st["comments"] = cache
        save_state(st)
    return {"ok": True, "cached": False, "text": body, "usd": r.get("usd"), "usdLabel": usd_str(r.get("usd")) if r.get("usd") else "цена не определена",
            "model": entry["model"], "at": entry["at"], "label": label, "sentText": bool(text_in)}


# ── Навык ассистента: каталог, инструменты, промпт ───────────────────────────

SKILLS = [
    {"id": SKILL_ID, "title": "Анализ расходов ИИ", "risk": "read", "default": True,
     "desc": (
         "Ассистент сам разбирает, куда уходят кредиты на модели, и по-человечески объясняет, почему запрос был дорогим и как сэкономить: "
         "«сколько я трачу на ИИ», «почему вчера было дорого», «что поменять». Данные — только числа из журнала расхода (без текстов запросов). "
         "Раз в неделю может присылать отчёт в бот (включается в Настройки → Ассистент → «Анализ использования нейросетей»: день, время, пороги, "
         "слать ли без изменений, шаблон или пересказ моделью). Может менять настройки самого навыка и запускать отчёт сейчас; модели и рассуждения "
         "(aiModels) сам не меняет, только советует. Где цена не определена (Claude, неизвестная модель), так и пишет. Качество ответов не оценивает. "
         "Расширенный журнал диагностики (включён по умолчанию, хранится 30 дней, настраивается): какие инструменты падают и каким классом ошибки, "
         "причины остановки ходов, стабильность префикса промпта для кэша — только имена, числа и хэши, без текстов и аргументов. "
         "Выгрузку для разбора можно скачать кнопкой в разделе «Анализ использования нейросетей» или попросить ассистента прислать файл."
     ),
     "tools": ["ai_cost_review", "ai_cost_summary", "ai_cost_top_turns", "ai_cost_turn", "ai_cost_explain", "ai_cost_last_report",
               "ai_cost_settings", "ai_cost_settings_update", "ai_cost_report_now", "ai_cost_tool_failures", "ai_cost_export"]},
]

_S = {"type": "string"}
_DAYS = {"type": "integer", "description": "Период в днях, 1–120 (по умолчанию из настроек)."}
TOOLS = [
    {"name": "ai_cost_review",
     "description": "Сводка расхода ИИ за период: итог, сравнение с прошлым, находки с причинами и советами. focus: all|expensive|cache|escalation|background|reasoning|tools|errors|prefix.",
     "input_schema": {"type": "object", "properties": {"days": _DAYS, "focus": {**_S, "enum": ["all", "expensive", "cache", "escalation", "background", "reasoning", "tools", "errors", "prefix"]}}, "required": []}},
    {"name": "ai_cost_summary",
     "description": "Агрегаты журнала расхода за период по day|role|model|func: запросы, токены, кэш, цена (у моделей без цены — unpriced).",
     "input_schema": {"type": "object", "properties": {"days": _DAYS, "by": {**_S, "enum": ["day", "role", "model", "func"]}}, "required": []}},
    {"name": "ai_cost_top_turns",
     "description": "Самые дорогие запросы за период с объяснением, почему дорого. limit до 10, min_usd — нижняя граница цены.",
     "input_schema": {"type": "object", "properties": {"days": _DAYS, "limit": {"type": "integer"}, "min_usd": {"type": "number"}}, "required": []}},
    {"name": "ai_cost_turn",
     "description": "Карточка одного хода по id: цена, шаги, токены (вход/кэш/выход/рассуждения), инструменты, группы, эскалация и объяснение.",
     "input_schema": {"type": "object", "properties": {"turn_id": _S}, "required": ["turn_id"]}},
    {"name": "ai_cost_explain",
     "description": ("Комментарий модели «как исправить» по ходу (turn_id) или периоду (days). СТОИТ ДЕНЕГ (фоновая модель, копейки), кэшируется, есть дневной лимит — "
                     "вызывай только по просьбе. Модель видит числа, текст запроса — только если пользователь включил это в настройках."),
     "input_schema": {"type": "object", "properties": {"turn_id": _S, "days": _DAYS}, "required": []}},
    {"name": "ai_cost_last_report",
     "description": "Последний недельный отчёт: когда, куда ушёл, текст.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "ai_cost_settings",
     "description": "Настройки навыка: отчёт (вкл, день недели 1–7, время МСК, период, слать без изменений, шаблон/модель), пороги «дорого», вид, повтор вопроса, текст в комментарий, лимиты; кто получает отчёт.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "ai_cost_settings_update",
     "description": ("Изменить настройки навыка. changes — частичный объект, напр. {\"report\":{\"enabled\":true,\"weekday\":1,\"time\":\"09:00\",\"mode\":\"template\"},"
                     "\"thresholds\":{\"expensiveTurnUsd\":0.05},\"repeatFlag\":true,\"sendText\":false}. Меняй только по просьбе пользователя. "
                     "Модели и рассуждения (aiModels) этим не меняются."),
     "input_schema": {"type": "object", "properties": {"changes": {"type": "object"}}, "required": ["changes"]}},
    {"name": "ai_cost_tool_failures",
     "description": "Какие инструменты чаще падают и каким классом ошибки, причины остановки ходов и стабильность префикса промпта (кэш) за период. Только имена и числа.",
     "input_schema": {"type": "object", "properties": {"days": _DAYS, "limit": {"type": "integer"}}, "required": []}},
    {"name": "ai_cost_export",
     "description": ("Выгрузка диагностики для разбора (JSON с версией формата, настройками без ключей и описанием полей): в чате Telegram приходит файлом, "
                     "в других местах — ссылкой на скачивание. Без текстов запросов, ответов, аргументов и секретов."),
     "input_schema": {"type": "object", "properties": {"days": _DAYS}, "required": []}},
    {"name": "ai_cost_report_now",
     "description": "Собрать недельный отчёт сейчас. send=true — отправить в бот получателям категории «Расход ИИ»; по умолчанию только показать текст.",
     "input_schema": {"type": "object", "properties": {"send": {"type": "boolean"}, "days": _DAYS}, "required": []}},
]
TOOL_NAMES = {t["name"] for t in TOOLS}
_missing = [t for s in SKILLS for t in s["tools"] if t not in TOOL_NAMES]
assert not _missing, _missing


def prompt_section(state=None) -> str:
    if not skill_on(state):
        return ""
    return (
        "РАСХОД ИИ (ai_cost_*). «Сколько я трачу на ИИ / почему дорого / как сэкономить» → ai_cost_review (сводка и находки; focus=errors — ошибки инструментов и остановки, prefix — стабильность кэша), ai_cost_tool_failures (какие инструменты падают), "
        "ai_cost_top_turns и ai_cost_turn (карточка хода). Объяснение моделью — ai_cost_explain: стоит денег, кэшируется, есть лимит; вызывай только по просьбе. "
        "Данные — числа и агрегаты, текстов запросов в них нет. Где цена не определена (Claude, неизвестная модель) — так и скажи, не выдумывай сумму. "
        "Качество ответов измерить нельзя: ошибки, эскалации и повторы — признаки проблемы, а не оценка. "
        "Выгрузка диагностики для разбора — ai_cost_export (файл в чат или ссылка). "
        "Настройки навыка (расписание отчёта, пороги, получатели, журнал диагностики) — ai_cost_settings / ai_cost_settings_update, отчёт сейчас — ai_cost_report_now. "
        "Модели и рассуждения (aiModels) ты не меняешь: предложи пользователю сделать это в Настройки → Ассистент.\n\n"
    )


def voice_payload(state) -> dict:
    if not skill_on(state):
        return {"tools": [], "prompt": ""}
    return {"tools": TOOLS, "prompt": prompt_section(state)}


def _days_arg(inp, cfg) -> int:
    try:
        return max(1, min(int(inp.get("days") or cfg["view"]["days"]), MAX_PERIOD_DAYS))
    except (TypeError, ValueError):
        return cfg["view"]["days"]


def execute(name: str, inp: dict, app: dict, env: dict) -> dict:
    """env: llm(system, user, max_tokens) → {"text","usd","model"}|None; send(text) → int; save_config(cfg); routing() → dict; in_plan: bool."""
    if not skill_on((app or {}).get("telegramSkills")):
        return {"error": "Навык «Анализ расходов ИИ» выключен в Настройки → Ассистент → Навыки ассистента."}
    inp = inp if isinstance(inp, dict) else {}
    env = env or {}
    cfg = config(app)
    if name == "ai_cost_review":
        a = analyze(_days_arg(inp, cfg), cfg)
        return compact_analysis(a, str(inp.get("focus") or "all"))
    if name == "ai_cost_summary":
        days, by = _days_arg(inp, cfg), str(inp.get("by") or "func")
        a = analyze(days, cfg)
        key = {"day": "byDay", "role": "byRole", "model": "byModel", "func": "byFunc"}.get(by)
        if not key:
            return {"error": "by: day, role, model или func"}
        return {"days": days, "by": by, "lines": a[key][:20], "total": a["total"],
                **({"warning": "У части запросов цена не определена — итог занижен."} if a["total"]["unpricedCalls"] else {})}
    if name == "ai_cost_top_turns":
        try:
            limit = max(1, min(int(inp.get("limit") or 5), 10))
            min_usd = float(inp.get("min_usd") or 0)
        except (TypeError, ValueError):
            return {"error": "limit — целое, min_usd — число"}
        a = analyze(_days_arg(inp, cfg), cfg, top=50)
        cards = [short_card(c) for c in a["top"] if c["usd"] >= min_usd][:limit]
        return {"days": a["days"], "turns": cards, "note": "id используйте в ai_cost_turn."}
    if name == "ai_cost_turn":
        card = find_card(str(inp.get("turn_id") or ""))
        if not card:
            return {"error": "Ход не найден."}
        pub = public_card(card, cfg)
        pub["why"] = [{k: w[k] for k in ("title", "text", "fix")} for w in pub["why"]]
        return pub
    if name == "ai_cost_explain":
        scope = {"turn": str(inp["turn_id"])} if inp.get("turn_id") else {"days": _days_arg(inp, cfg)}
        return explain_ai(app, scope, env.get("llm"))
    if name == "ai_cost_last_report":
        last = load_state().get("lastReport")
        return {"lastReport": {k: v for k, v in last.items() if k != "digest"}} if last else {"lastReport": None, "note": "Отчёт ещё не отправлялся."}
    if name == "ai_cost_settings":
        return {"config": cfg, "routing": env["routing"]() if env.get("routing") else {},
                "nextReport": _next_report(cfg), "fields": sorted(_field_list())}
    if name == "ai_cost_settings_update":
        if env.get("in_plan"):
            return {"error": "Настройки нельзя менять из плановой задачи без пользователя."}
        res = apply_changes(app, inp.get("changes"))
        if res.get("ok") and env.get("save_config"):
            env["save_config"](res["config"])
        return res
    if name == "ai_cost_tool_failures":
        days = _days_arg(inp, cfg)
        if not ai_diag:
            return {"error": "Журнал диагностики недоступен."}
        try:
            limit = max(1, min(int(inp.get("limit") or 10), 30))
        except (TypeError, ValueError):
            return {"error": "limit — целое"}
        rows = ai_diag.read_rows(days)
        fails = ai_diag.tool_failures(days, rows=rows)
        return {"days": days, "enabled": ai_diag.get_config()["enabled"], "tools": [x for x in fails if x["fails"]][:limit], "totalTools": len(fails),
                "stopReasons": ai_diag.stop_reasons(days, rows=rows), "prefix": ai_diag.prefix_stats(days, rows=rows)["byFunc"][:5],
                "note": "Только имена инструментов и классы ошибок; аргументов и текстов в журнале нет." + ("" if rows else " Записей за период нет (журнал выключен или новый).")}
    if name == "ai_cost_export":
        days = _days_arg(inp, cfg)
        if not (ai_diag and env.get("export")):
            return {"error": "Выгрузка недоступна в этом режиме."}
        data = env["export"](days)
        blob = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        fname = f"jarvis-ai-diagnostics-{days}d-{datetime.now(MSK).strftime('%Y%m%d-%H%M')}.json"
        res = {"days": days, "bytes": len(blob.encode("utf-8")), "filename": fname,
               "rows": {k: len(v) for k, v in data["diag"].items()} | {"usageCalls": len(data["usage"]["calls"])}}
        sent = env["send_file"](fname, blob) if env.get("send_file") else None
        if sent is not None:
            res.update(sent)
            if sent.get("ok"):
                res["note"] = "Файл отправлен в чат."
            return res
        res["url"] = f"/api/aicost/export?days={days}"
        res["note"] = "Файл скачивается по ссылке на сайте (нужен вход) или кнопкой в «Анализ использования нейросетей»."
        return res
    if name == "ai_cost_report_now":
        send = bool(inp.get("send"))
        run_cfg = dict(app or {})
        if inp.get("days"):
            c2 = json.loads(json.dumps(cfg))
            c2["report"]["periodDays"] = _days_arg(inp, cfg)
            run_cfg[CONFIG_KEY] = c2
        res = run_report(run_cfg, env.get("send"), env.get("llm"), force=True, deliver=send)
        return {k: v for k, v in res.items() if k != "digest"}
    return {"error": "unknown_tool"}


def build_export(app: dict, days: int, current: dict = None) -> dict:
    """Самодостаточная выгрузка диагностики за период (JSON): версия формата, настройки без ключей, описание полей, журналы без текстов."""
    cfg = config(app)
    days = max(1, min(int(days or cfg["view"]["days"]), MAX_PERIOD_DAYS))
    a = analyze(days, cfg, top=10)
    keep = ("days", "total", "prev", "byDay", "byRole", "byModel", "byFunc", "byType", "quality", "expensive", "notMeasured", "firstStep")
    analysis = {k: a[k] for k in keep}
    analysis["findings"] = [{k: f[k] for k in ("code", "level", "title", "text", "fix")} for f in a["findings"]]
    return ai_diag.build_export(days, skill_config=cfg, ai_models=ai_usage.normalize((app or {}).get("settings") or {}),
                                skills=(app or {}).get("telegramSkills") or {}, analysis=analysis, usage_rows=_rows(days), current=current)


def _next_report(cfg: dict) -> str:
    r = cfg["report"]
    if not r["enabled"]:
        return "отчёт выключен"
    return f"{WEEKDAYS[r['weekday']]}, {r['time']} МСК"
