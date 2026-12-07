"""
ai_diag.py — расширенный журнал диагностики ассистента и выгрузка для разбора.

Пишет `DATA_DIR/jarvis_ai_diag.jsonl` (в бэкапе, ротация по сроку и размеру) по трём видам записей:
  step — один запрос к модели: токены, размеры промпта/инструментов/истории, хэши стабильного префикса;
  tool — один вызов инструмента: имя, класс ошибки, успех, длительность, размер результата, повтор, хэш аргументов;
  turn — итог хода: причина остановки, число шагов, вызовов, ошибок.
В журнал попадают только имена, числа, хэши и категории. Тексты запросов и ответов, аргументы и результаты инструментов,
ключи и медицинские данные не пишутся ни при каких настройках; выгрузка дополнительно пропускает записи через белый список полей.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

NAME = "jarvis_ai_diag.jsonl"
FORMAT = 1
MSK = timezone(timedelta(hours=3))
DEFAULTS = {"enabled": True, "retentionDays": 30, "maxMb": 20}
LIMITS = {"retentionDays": (1, 120), "maxMb": (1, 200)}
_lock = threading.RLock()
_cfg = dict(DEFAULTS)
_last_prune = 0.0
_SALT = secrets.token_bytes(16)   # хэши аргументов сравнимы внутри запуска сервера; между запусками не нужны и не раскрывают значения
EXPORT_ROW_CAP = 20000


def clean_config(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    if isinstance(raw.get("enabled"), bool):
        out["enabled"] = raw["enabled"]
    for k, (lo, hi) in LIMITS.items():
        try:
            out[k] = max(lo, min(hi, int(float(raw.get(k, out[k])))))
        except (TypeError, ValueError):
            pass
    return out


def set_config(raw) -> None:
    global _cfg
    _cfg = clean_config(raw)


def get_config() -> dict:
    return dict(_cfg)


def path() -> Path:
    return Path(os.environ.get("DATA_DIR") or ".") / NAME


def _now() -> float:
    return time.time()


def args_hash(inp) -> str:
    """Хэш аргументов вызова: одинаковые аргументы — одинаковый хэш (признак повтора). Значения по хэшу не восстановить."""
    try:
        raw = json.dumps(inp, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        raw = repr(inp)
    return hmac.new(_SALT, raw.encode("utf-8", "replace"), hashlib.sha1).hexdigest()[:10]


def text_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "replace")).hexdigest()[:12]


# ── Классификация ошибок инструментов (в журнал идёт только класс) ──────────────────────

_CLASSES = [
    ("exception", r"^внутренняя ошибка"),
    ("repeat_blocked", r"^repeat_blocked$"),
    ("bad_args", r"^bad_args$|^date_required$|^option_or_kcal_required$|нужен\b|нужно указать|обязател|не указан|required|missing|должен быть|формат"),
    ("unknown_name", r"^unknown_(domain|collection|target|tool|column)$|unknown tool|не найден инструмент|такого инструмента"),
    ("not_found", r"not_found|не найден|не нашёл|не нашел|нет такого|отсутству"),
    ("forbidden", r"только владельц|доступн\w* только|недоступен в фоновом|запрещен|запрещён|отмена запрещена|нет доступа|forbidden|не разрешен"),
    ("disabled", r"выключен|включите|не подключен|не подключён|не настроен|не назначен|нет ключа|недоступен|недоступна|недействительн"),
    ("rate_limit", r"лимит|quota|\brate\b|слишком част|подождите|ограничил"),
    ("timeout", r"timeout|timed out|таймаут|не ответил"),
    ("network", r"связи|connection|network|HTTP \d|status \d|сервер|\bapi\b"),
    ("too_large", r"^too_large$|слишком больш|too large|больше \d+ ?(мб|mb|кб|kb)"),
]
_CLASS_RE = [(n, re.compile(p, re.I)) for n, p in _CLASSES]
TRANSIENT = {"timeout", "network", "rate_limit", "exception"}


def classify_error(output, exc=None) -> str:
    """Класс ошибки результата инструмента (или исключения). '' — не ошибка."""
    if exc is not None:
        return "exception"
    if not isinstance(output, dict):
        return ""
    err = output.get("error")
    if not err or output.get("needs_confirmation"):
        return ""
    if output.get("repeat_blocked"):
        return "repeat_blocked"
    msg = str(err)
    for name, rx in _CLASS_RE:
        if rx.search(msg):
            return name
    return "other"


# ── Запись ───────────────────────────────────────────────────────────────────────────

def record(kind: str, **fields) -> None:
    """Добавить запись. Любая ошибка записи молча игнорируется — журнал не должен ломать ответ."""
    if not _cfg.get("enabled"):
        return
    row = {"kind": kind, "ts": round(_now(), 3)}
    row.update({k: v for k, v in fields.items() if v is not None})
    try:
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        with _lock:
            p = path()
            new = not p.exists()
            with open(p, "a", encoding="utf-8") as f:
                f.write(line)
            if new:
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        _maybe_prune()
    except Exception:
        pass


def read_rows(days: int = None, now: float = None) -> list:
    p = path()
    if not p.exists():
        return []
    now = now if now is not None else _now()
    cutoff = now - days * 86400 if days else 0
    rows = []
    with _lock:
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("ts", 0) >= cutoff:
            rows.append(r)
    return rows


def prune(now: float = None, force: bool = False) -> dict:
    """Ротация: срок хранения и лимит размера (при превышении удаляются самые старые записи до 80% лимита)."""
    global _last_prune
    now = now if now is not None else _now()
    _last_prune = now
    p = path()
    cfg = _cfg
    res = {"removed": 0, "bytes": 0}
    with _lock:
        if not p.exists():
            return res
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return res
        cutoff = now - cfg["retentionDays"] * 86400
        keep = []
        for ln in lines:
            try:
                ts = json.loads(ln).get("ts", 0)
            except (ValueError, AttributeError):
                continue
            if ts >= cutoff:
                keep.append(ln)
        limit = cfg["maxMb"] * 1024 * 1024
        size = sum(len(x.encode("utf-8")) + 1 for x in keep)
        if size > limit:
            target = int(limit * 0.8)
            while keep and size > target:
                size -= len(keep.pop(0).encode("utf-8")) + 1
        res["removed"] = len(lines) - len(keep)
        res["bytes"] = size
        if res["removed"] or force:
            tmp = p.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(x + "\n" for x in keep), encoding="utf-8")
            os.replace(tmp, p)
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
    return res


def _maybe_prune() -> None:
    now = _now()
    if now - _last_prune < 600:
        try:
            if path().stat().st_size <= _cfg["maxMb"] * 1024 * 1024:
                return
        except OSError:
            return
    try:
        prune(now)
    except Exception:
        pass


def file_info() -> dict:
    p = path()
    try:
        st = p.stat()
        return {"bytes": st.st_size, "exists": True}
    except OSError:
        return {"bytes": 0, "exists": False}


# ── Агрегаты для раздела «Анализ использования нейросетей» ───────────────────────────────

def tool_failures(days: int, now: float = None, rows: list = None) -> list:
    """Какие инструменты падают чаще и каким классом ошибки: имя, вызовов, сбоев, классы, повторы, среднее время, макс. размер результата."""
    rows = rows if rows is not None else read_rows(days, now)
    by = {}
    for r in rows:
        if r.get("kind") != "tool":
            continue
        x = by.setdefault(r.get("name") or "?", {"name": r.get("name") or "?", "calls": 0, "fails": 0, "blocked": 0, "dups": 0,
                                                 "classes": {}, "ms": 0, "maxChars": 0, "truncated": 0})
        x["calls"] += 1
        x["ms"] += r.get("ms", 0) or 0
        x["maxChars"] = max(x["maxChars"], r.get("res") or 0)
        if r.get("trunc"):
            x["truncated"] += 1
        if r.get("dup"):
            x["dups"] += 1
        if not r.get("ok", True):
            x["fails"] += 1
            c = r.get("err") or "other"
            x["classes"][c] = x["classes"].get(c, 0) + 1
            if c == "repeat_blocked":
                x["blocked"] += 1
    out = []
    for x in by.values():
        x["avgMs"] = round(x["ms"] / x["calls"]) if x["calls"] else 0
        x["failPct"] = round(100 * x["fails"] / x["calls"]) if x["calls"] else 0
        del x["ms"]
        out.append(x)
    out.sort(key=lambda x: (-x["fails"], -x["calls"], x["name"]))
    return out


def stop_reasons(days: int, now: float = None, rows: list = None) -> dict:
    rows = rows if rows is not None else read_rows(days, now)
    out = {}
    for r in rows:
        if r.get("kind") == "turn":
            k = r.get("stop") or "?"
            out[k] = out.get(k, 0) + 1
    return out


SHORT_GAP_S = 300   # пауза, в пределах которой кэш OpenAI обычно ещё жив (5–10 минут)


def prefix_stats(days: int, now: float = None, rows: list = None) -> dict:
    """Стабилен ли префикс (системный промпт + инструменты) между ходами. Для первых шагов ходов одной функции считаем, сколько раз
    он менялся и какая часть (промпт / инструменты), и долю кэша на шагах со сменой и без смены."""
    rows = rows if rows is not None else read_rows(days, now)
    steps = sorted([r for r in rows if r.get("kind") == "step" and r.get("step") == 1], key=lambda r: r.get("ts", 0))
    by = {}
    for r in steps:
        by.setdefault((r.get("func") or "?", r.get("model") or "?"), []).append(r)
    out = []
    for (func, model), lst in by.items():
        changes = sys_ch = tools_ch = 0
        same_in = same_cached = chg_in = chg_cached = 0
        same_short = same_short_miss = same_long = dyn_ch = hist_sh = 0
        for prev, cur in zip(lst, lst[1:]):
            if cur.get("dyn_hash") and prev.get("dyn_hash") and cur["dyn_hash"] != prev["dyn_hash"]:
                dyn_ch += 1
            if (cur.get("hist_first") and prev.get("hist_first") and cur["hist_first"] != prev["hist_first"]
                    and cur.get("hist_msgs", 0) > 1 and (cur.get("gap_s") or 0) <= SHORT_GAP_S):
                hist_sh += 1
            if cur.get("prefix") == prev.get("prefix"):
                gap = cur.get("gap_s")
                if gap is not None and gap <= SHORT_GAP_S:
                    same_short += 1
                    if cur.get("in", 0) and cur.get("cached", 0) < 0.5 * cur["in"]:
                        same_short_miss += 1
                elif gap is not None:
                    same_long += 1
            if cur.get("prefix") != prev.get("prefix"):
                changes += 1
                sys_ch += 1 if cur.get("sys_hash") != prev.get("sys_hash") else 0
                tools_ch += 1 if cur.get("tools_hash") != prev.get("tools_hash") else 0
                chg_in += cur.get("in", 0)
                chg_cached += cur.get("cached", 0)
            else:
                same_in += cur.get("in", 0)
                same_cached += cur.get("cached", 0)
        out.append({"func": func, "model": model, "turns": len(lst), "distinct": len({r.get("prefix") for r in lst}), "changes": changes,
                    "sysChanges": sys_ch, "toolsChanges": tools_ch, "dynChanges": dyn_ch, "histShifts": hist_sh,
                    "sameShortGap": same_short, "sameShortGapMissed": same_short_miss, "sameLongGap": same_long,
                    "cachePctSame": round(100 * same_cached / same_in) if same_in else None,
                    "cachePctChanged": round(100 * chg_cached / chg_in) if chg_in else None})
    out.sort(key=lambda x: (-x["changes"], -x["turns"]))
    return {"byFunc": out}


# ── Выгрузка для разбора ─────────────────────────────────────────────────────────────

_SAFE_STR = re.compile(r"^[A-Za-z0-9_.:+/\- ]{0,48}$")

_KEYS = {
    "step": ["kind", "ts", "turn", "func", "role", "model", "effort", "step", "in", "cached", "out", "reasoning", "sys_chars", "static_chars",
             "tools_n", "tools_chars", "prefix", "sys_hash", "tools_hash", "hist_msgs", "hist_chars", "res_chars", "cache", "compact", "grp",
             "release", "dyn_chars", "dyn_hash", "static_head", "tools_head", "gap_s", "ckey", "ret", "hist_first"],
    "tool": ["kind", "ts", "turn", "func", "step", "name", "ok", "err", "ms", "res", "trunc", "repeat", "repeat_err", "dup", "args", "blocked"],
    "turn": ["kind", "ts", "turn", "func", "role", "model", "steps", "ok", "stop", "tool_calls", "tool_errors", "blocked", "dups", "trunc",
             "esc", "groups", "tools_more", "cache", "hist_msgs"],
    "call": ["kind", "ts", "turn", "provider", "model", "role", "func", "effort", "step", "in", "cached", "out", "reasoning", "usd", "priced", "src",
             "tools_n", "sys_n", "grp", "cache", "compact", "write"],
    "usage_turn": ["kind", "ts", "turn", "func", "role", "model", "steps", "ok", "tool_errors", "esc", "groups", "tools_more", "confirm",
                   "tool_calls", "grp", "repeat", "self", "usd"],
}


def _safe_value(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        return v if _SAFE_STR.match(v) else "?"
    if isinstance(v, (list, tuple)):
        return [x if isinstance(x, str) and _SAFE_STR.match(x) else "?" for x in list(v)[:20]]
    return "?"


def safe_row(row: dict, kind: str) -> dict:
    keys = _KEYS[kind]
    return {k: _safe_value(row[k]) for k in keys if k in row}


FIELDS_DOC = {
    "format": "Версия формата выгрузки; при несовместимых изменениях растёт.",
    "period": "days — за сколько дней; from/to — границы (МСК).",
    "settings.skill": "Настройки навыка «Анализ расходов ИИ» (data.aiCostReview): пороги, отчёт, диагностика. Без ключей.",
    "settings.aiModels": "Модели по ролям, рассуждения, эскалация, кэш и защита цикла (loop). Без ключей и токенов.",
    "settings.skills": "Переключатели навыков ассистента (id → включён).",
    "current": "Размеры префикса запроса при текущих настройках: static_chars — стабильная часть промпта, tools_chars/tools_n — блок инструментов, prefix/sys_hash/tools_hash — хэши.",
    "analysis": "Сводка периода (расход по дням, ролям, моделям, функциям, выводы) — как в разделе «Анализ использования нейросетей». analysis.firstStep — первые шаги ходов чата: доля кэша, цена «холодных» шагов и причина (warm — кэш сработал, first — первый ход периода, pause — пауза дольше 5 минут, groups — другой набор групп инструментов, same — набор и пауза те же, а кэша нет); ceilingUsd — верхняя граница экономии, не прогноз.",
    "toolFailures": "По инструментам: calls — вызовов, fails — сбоев, classes — классы ошибок, blocked — заблокированные повторы, dups — дубли, avgMs, maxChars — макс. размер результата, truncated — сколько раз обрезан.",
    "stopReasons": "Причины остановки ходов: done — нормальный конец, step_limit — лимит шагов, error_streak — подряд ошибки, failed — сбой/обрыв.",
    "prefix": "Стабильность префикса: changes — сколько раз менялся между ходами, sysChanges/toolsChanges/dynChanges — что именно (промпт, инструменты, меняющаяся часть), cachePctSame/cachePctChanged — доля кэша без смены и со сменой; sameShortGap — ходов с тем же префиксом и паузой до 5 минут, sameShortGapMissed — из них без кэша (префикс совпал, а кэша нет: причина не в префиксе), sameLongGap — тот же префикс, но пауза дольше; histShifts — сколько раз начало истории диалога сдвигалось (обрезка по лимиту сообщений) при короткой паузе.",
    "diag.step": "Запрос к модели: turn (id хода), func, role, model, effort, step; in/cached/out/reasoning — токены; sys_chars, static_chars — размер системного промпта целиком и его стабильной части; tools_n, tools_chars — число и размер блока инструментов; prefix, sys_hash, tools_hash — хэши префикса, промпта и инструментов (при смене prefix кэш начинается заново); hist_msgs, hist_chars — сообщений и знаков в истории запроса; res_chars — накопленный размер результатов инструментов в ходе; release — инструменты отключены (закрывающий шаг); dyn_chars/dyn_hash — меняющаяся часть промпта (дата, «База данных»); static_head/tools_head — хэши первых 3500 знаков промпта и блока инструментов (то, что идёт в начале запроса); hist_first — хэш первого сообщения истории; gap_s — секунд с прошлого ответа модели той же функции (только шаг 1); ckey — хэш prompt_cache_key; ret — срок кэша, отправленный в API.",
    "diag.tool": "Вызов инструмента: name, ok, err (класс: bad_args, unknown_name, not_found, forbidden, disabled, rate_limit, timeout, network, too_large, exception, repeat_blocked, other), ms — длительность, res — размер результата в знаках, trunc — результат обрезан, repeat — тот же вызов уже был в ходе, repeat_err — после ошибки, dup — дубль чтения пропущен, args — хэш аргументов.",
    "diag.turn": "Итог хода: steps, stop (done, step_limit, error_streak, failed), tool_calls, tool_errors, blocked, dups, trunc, esc (причина эскалации), groups.",
    "usage.calls": "Журнал расхода: по записи на запрос к модели, usd — цена по каталогу (priced=false — цена не определена, usd=0).",
    "usage.turns": "Журнал расхода: итог хода (usd — сумма известных цен).",
    "privacy": "В файле нет текстов запросов и ответов, аргументов и результатов инструментов, ключей и медицинских данных: только имена, числа, хэши и категории. Хэш аргументов считается с секретом, который меняется при перезапуске сервера.",
}


def _public_models(settings_models: dict) -> dict:
    """aiModels без чего-либо, кроме моделей, уровней рассуждений и флагов."""
    out = {}
    for k, v in (settings_models or {}).items():
        if k == "prev":
            continue
        if isinstance(v, dict):
            out[k] = {kk: (vv if isinstance(vv, (bool, int, float)) else _safe_value(vv)) for kk, vv in v.items()
                      if isinstance(vv, (str, int, float, bool))}
        elif isinstance(v, (bool, int, float)):
            out[k] = v
    return out


def build_export(days: int, *, now: float = None, skill_config: dict = None, ai_models: dict = None, skills: dict = None,
                 analysis: dict = None, usage_rows: list = None, current: dict = None) -> dict:
    now = now if now is not None else _now()
    days = max(1, min(int(days or 7), 120))
    rows = read_rows(days, now)
    capped = False
    sections = {}
    for kind in ("step", "tool", "turn"):
        lst = [safe_row(r, kind) for r in rows if r.get("kind") == kind]
        if len(lst) > EXPORT_ROW_CAP:
            lst, capped = lst[-EXPORT_ROW_CAP:], True
        sections[kind + "s"] = lst
    usage = {"calls": [], "turns": []}
    for r in usage_rows or []:
        if r.get("kind") == "call":
            usage["calls"].append(safe_row(r, "call"))
        elif r.get("kind") == "turn":
            usage["turns"].append(safe_row(r, "usage_turn"))
    for k in usage:
        if len(usage[k]) > EXPORT_ROW_CAP:
            usage[k], capped = usage[k][-EXPORT_ROW_CAP:], True
    seen_models = sorted({c.get("model") for c in usage["calls"] if isinstance(c.get("model"), str)})
    try:
        import ai_usage
        pricing = {m: {k: v for k, v in (ai_usage.model_info(m) or {}).items() if k in ("in", "cache", "write", "out")}
                   for m in seen_models if ai_usage.model_info(m)}
    except Exception:
        pricing = {}
    iso = lambda t: datetime.fromtimestamp(t, MSK).strftime("%Y-%m-%d %H:%M")
    return {
        "format": FORMAT, "kind": "jarvis-ai-diagnostics", "generatedAt": iso(now), "period": {"days": days, "from": iso(now - days * 86400), "to": iso(now)},
        "about": "Выгрузка диагностики расхода ИИ Джарвиса для разбора без доступа к серверу. Описание полей — в fields.",
        "fields": FIELDS_DOC,
        "settings": {"skill": skill_config or {}, "aiModels": _public_models(ai_models), "diag": get_config(),
                     "skills": {str(k)[:40]: v for k, v in (skills or {}).items() if isinstance(v, bool)}},
        "current": current or {}, "pricingUsdPer1M": pricing, "analysis": analysis or {},
        "toolFailures": tool_failures(days, now, rows), "stopReasons": stop_reasons(days, now, rows), "prefix": prefix_stats(days, now, rows),
        "diag": {k: sections[k + "s"] for k in ("step", "tool", "turn")},
        "usage": usage,
        "limits": {"rowCap": EXPORT_ROW_CAP, "truncated": capped},
    }
