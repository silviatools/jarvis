"""
tool_groups.py — группы инструментов ассистента по смыслу запроса.

Зачем: с каждым шагом цикла в запрос уходят ВСЕ инструменты (до ~94, ~18 тыс. токенов). Если включён переключатель
Настройки → Ассистент → «Инструменты» (settings.aiModels.toolGroups), модель получает только нужные группы:
выбор — по ключевым словам и контексту диалога, без лишнего вызова модели. Не хватило — модель вызывает tools_more
(или просто вызывает инструмент вне набора: если навык включён, он выполнится, а группа добавится).

Группы работают ПОВЕРХ фильтра навыков (skill_on): выключенный навык не появится ни через tools_more, ни иначе.
Новый навык ассистента → добавить его инструменты в GROUPS (тест test_tool_groups.py проверяет, что каждый инструмент в группе).
"""

import re
import threading
import time

ALWAYS = ("core", "plan", "bot_history", "dialog_images", "widgets")

# группа → (название, инструменты точными именами, префиксы имён)
GROUPS = {
    "core": {"title": "Данные и записи", "names": ["get_data", "navigate", "create_record", "update_record", "delete_record", "tools_more"], "prefixes": []},
    "plan": {"title": "Напоминания и плановые задачи", "names": [], "prefixes": ["plan_"]},
    "bot_history": {"title": "История нашего чата с ботом", "names": ["tg_bot_history"], "prefixes": []},
    "dialog_images": {"title": "Фото из текущего чата с ботом", "names": ["dialog_images_list", "dialog_read_image"], "prefixes": []},
    "widgets": {"title": "HTML-виджеты в сообщениях", "names": ["tg_send_widget"], "prefixes": []},
    "house": {"title": "Канбан «Задачи»", "names": [], "prefixes": ["kanban_"]},
    "food": {"title": "Питание и готовка", "names": ["log_diet_compliance", "log_checklist_answer"], "prefixes": ["cooking_plan_"]},
    "apple": {"title": "Apple Календарь и Напоминания", "names": [], "prefixes": ["calendar_", "reminders_"]},
    "weather": {"title": "Погода", "names": ["get_weather"], "prefixes": []},
    "routes": {"title": "Места, маршруты и пробки", "names": [], "prefixes": ["route_"]},
    "study": {"title": "Учёба", "names": ["study_schedule", "study_join", "study_attach_file", "study_get_attachment", "study_brief_start", "study_chats_scan_now", "study_journal_list", "study_journal_write", "study_journal_delete"], "prefixes": ["moodle_"]},
    "bot": {"title": "Файлы, чек-листы, картинки, опросы в чат", "names": [
        "tg_send_checklist", "tg_update_checklist", "tg_get_checklists", "tg_send_file", "tg_generate_image", "tg_send_poll",
        "tg_send_buttons", "tg_send_location", "tg_send_contact", "tg_send_dice", "tg_react", "tg_pin_message",
        "chat_read_file"], "prefixes": []},
    "deck": {"title": "Презентации", "names": [], "prefixes": ["presentation_"]},
    "tg_read": {"title": "Личный Telegram: чтение и поиск", "names": [
        "tg_me", "tg_sessions", "tg_list_folders", "tg_list_dialogs", "tg_unread_digest", "tg_chat_info", "tg_list_contacts",
        "tg_find_peer", "tg_list_members", "tg_read_messages", "tg_search_messages", "tg_transcribe", "tg_get_file", "tg_get_replies"], "prefixes": []},
    "max_read": {"title": "Личный MAX: чтение и поиск", "names": [
        "max_list_folders", "max_list_dialogs", "max_chat_info", "max_read_messages", "max_search_messages"], "prefixes": []},
    "tg_write": {"title": "Личный Telegram: отправка и правки", "names": ["tg_send_message", "tg_edit_message", "tg_forward_messages"], "prefixes": []},
    "tg_topics": {"title": "Личный Telegram: темы групп", "names": [], "prefixes": ["tg_topic_", "tg_list_topics", "tg_job_status"]},
    "tg_org": {"title": "Личный Telegram: порядок в чатах", "names": ["tg_mark_read", "tg_archive_chat", "tg_mute_chat", "tg_pin_chat", "tg_folder_edit"], "prefixes": []},
    "tg_danger": {"title": "Личный Telegram: удаление и блокировки", "names": ["tg_delete_messages", "tg_join_chat", "tg_leave_chat", "tg_block_user"], "prefixes": []},
    "tg_watch": {"title": "Слежение за чатами", "names": [], "prefixes": ["tg_watch_"]},
    "market": {"title": "Маркетплейсы", "names": [], "prefixes": ["market_"]},
    "mail": {"title": "Почта", "names": [], "prefixes": ["mail_"]},
    "health": {"title": "Здоровье: медицинские документы из фото", "names": [], "prefixes": ["health_"]},
    "browse": {"title": "Сайты, вкладки и скриншоты в браузере на ПК", "names": [], "prefixes": ["browse_"]},
    "notes": {"title": "Документы в заметках", "names": ["notes_search", "notes_read", "notes_create", "notes_update", "notes_delete"], "prefixes": []},
    "parking": {"title": "Резидентские разрешения", "names": [], "prefixes": ["parking_permit_"]},
    "ai_cost": {"title": "Расход ИИ: анализ, отчёт, настройки", "names": [], "prefixes": ["ai_cost_"]},
    "bot_users": {"title": "Пользователи бота: кому можно общаться с Джарвисом", "names": [], "prefixes": ["bot_users_"]},
    "quick_commands": {"title": "Быстрые команды бота", "names": [], "prefixes": ["quick_cmd_"]},
}

# Ключевые слова — основы слов (без окончаний), нижний регистр.
KEYWORDS = {
    "widgets": r"виджет|widget|интерактив|калькулятор|диаграмм|визуализ",
    "bot_history": r"истори|вспомни|помнишь|мы обсуждал|ты (?:писал|отвечал|говорил)|наш.{0,12}(?:чат|переписк|диалог)",
    "dialog_images": r"скрин|фото|картинк|изображен|снимк|учитывай|все документ|посмотри.{0,20}(?:список|скрин|фото)|что на фото",
    "house": r"канбан|задач|доск|колонк|подзадач|в работу|сделать до",
    "food": r"диет|ккал|калор|готовк|продукт|порци|рацион|чеклист.{0,10}(питани|день)|завтрак|обед|ужин",
    "apple": r"календар|событи|встреч|напомин.{0,12}(apple|айфон|iphone)|в напоминани|reminders|на айфон|будильник|созвон",
    "weather": r"погод|дожд|снег|температур|прогноз|зонт|жарк|холодн|ветер",
    "routes": r"маршрут|пробк|навигатор|до дома|домой|адрес|вегас|vegas|крокус|crocus|мкад|\bттк\b|треть.{0,20}кольц|3.{0,6}кольц|затор|загружен|сколько.{0,15}еха|время.{0,12}(пути|дорог)|когда.{0,30}(час|минут)|платн.{0,8}дорог",
    "study": r"moodle|мудл|тест|учеб|универ|пар[аыу]\b|расписан|предмет|задани|лекци|семинар|курсов|экзамен|зач[её]т|препод|аудитори|rea\.ru|рэу|вложени|журнал|балл|оценк|окончательн|подключ\w{0,12}\s+на\s+пар",
    "bot": r"файл|документ|отч[её]т|таблиц|список|чек.?лист|покуп|нарисуй|картин|изображени|фото|логотип|аватар|опрос|голосован|кнопк|локаци|контакт|кубик|pdf|docx|xlsx|pptx|excel|word|csv|сформируй|составь|сгенерируй|скинь|пришли",
    "deck": r"презентац|слайд|powerpoint|pptx|питч",
    "tg_read": r"телеграм|telegram|\btg\b|чат|бесед|переписк|сообщени|написал|писал|канал|групп|непрочитан|диалог|контакт|участник|голосов|кружк|найди в",
    "max_read": r"(?<![0-9a-zа-яё])(?:max|макс(?:а|е|у|ом)?)(?![0-9a-zа-яё])",
    "tg_write": r"напиши\s+(ему|ей|им|в\s|[@а-я]+\s+что)|отправь|ответь|перешли|перепиши|отредактируй|исправь сообщени|от моего имени",
    "tg_topics": r"тем[аыуе]\b|топик|форум|перенес|перенос|скопируй сообщени",
    "tg_org": r"архив|мьют|замьют|закреп.{0,6}чат|папк|прочитано|отметь прочитан",
    "tg_danger": r"удали сообщени|удалить сообщени|вступи|выйди из|покинь|заблокируй|блок",
    "tg_watch": (
        r"следи|слежен|отслеживай|алиас|watch|"
        r"(?<![0-9a-zа-яё])пуш(?:и|ей|а|у|ом|е)?(?![0-9a-zа-яё])|"
        r"уведомлен\w*.{0,48}(?:чат|бесед|диалог|групп|канал|телеграм|telegram)|"
        r"(?:чат|бесед|диалог|групп|канал|телеграм|telegram)\w*.{0,48}уведомлен|"
        r"(?:включи|включить|присылай|пришли)\w*.{0,24}(?:пуш|уведомлен)"
    ),
    "market": r"озон|ozon|вб\b|wildberries|вайлдберриз|маркетплейс|заказ|доставк|возврат|избранн|посылк|трек",
    "mail": r"почт|письм|ящик|inbox|mail|imap|вложен.{0,6}письм|от кого пришл",
    "health": r"здоров|врач|доктор|анализ|узи\b|мрт|\bкт\b|рентген|эгдс|гастро|терапевт|хирург|клиник|поликлин|диагноз|мкб|рецепт|"
              r"препарат|таблетк|лечени|обследовани|исследовани|протокол|выписк|заключени|направлени|болезн|эпизод|отравил|болел|симптом|явк",
    "browse": r"https?://|www\.|зайди на|открой (?:сайт|страниц)|на сайте|в браузере|вкладк|скриншот (?:экрана|окна|браузера)|что (?:сейчас )?(?:открыто|играет|идёт) (?:в|на) (?:браузер|хром|пк|компьютер)|(?:продолж\w+|останови\w*) (?:просмотр|задани\w+ по сайт)",
    "notes": r"заметк|конспект|(?<![0-9a-zа-яё])документ(?!аци)|запиш|запис[аы]|сохран|запомни|номер.{0,16}обращен",
    "parking": r"резидент|парковк|разрешени|уин\b|парковочн",
    "bot_users": r"кто\s+(?:может|имеет|ещё|еще).{0,30}(?:бот|джарвис)|доступ\w*.{0,25}(?:бот|джарвис|пользовател)|"
                 r"(?:разреши|разрешить|допусти|допустить|добавь|добавить|убери|убрать|удали|удалить|заблокируй)\w*.{0,30}(?:пользовател|человек|общаться|писать|доступ|в\s+список)|"
                 r"полн\w+\s+доступ|ограниченн\w+\s+(?:режим|доступ)|кто\s+пишет.{0,15}бот|чуж\w+.{0,20}(?:пишут|писал)|список\s+(?:разрешённ|разрешенн|допущенн)",
    "quick_commands": r"быстр\w*\s+команд|quick.?cmd|/commands",
    "ai_cost": r"расход\w*\s+(?:на\s+)?(?:ии|нейросет|api|апи|токен)|кредит\w*.{0,15}(?:api|апи|ии|нейросет|ассистент)|(?:api|апи).{0,15}кредит|"
               r"токен|нейросет|потрат\w*.{0,25}(?:ии|ассистент|нейросет|api|апи)|дорог\w*\s+(?:запрос|ход|сообщен)|самоанализ|анализ использован|"
               r"стоим\w*\s+(?:запрос|сообщен|ответ|хода)|"
               r"ошибк\w*\s+инструмент|инструмент\w*.{0,20}(?:пада|ошиб|сбо)|кэш\w*\s+(?:промпт|запрос|openai)|"
               r"выгрузк\w*.{0,30}(?:разбор|диагност|расход|ии|нейросет)|диагностик\w*.{0,20}(?:ии|нейросет|ассистент)",
}
_KW = {g: re.compile(p, re.I) for g, p in KEYWORDS.items()}
_STUDY_CHATS = re.compile(r"учебн[а-яё]*\s+чат", re.I)
# Если сработали «чтение» или «запись» — приводим связанное: отправка тянет чтение (найти адресата).
IMPLIES = {"tg_write": ["tg_read"], "tg_topics": ["tg_read"], "tg_org": ["tg_read"], "tg_danger": ["tg_read"], "tg_watch": ["tg_read"]}

_MORE_FALLBACK_DESC = (
    "Подключить дополнительные группы инструментов, если нужного нет в текущем наборе. "
    "Перечисляй только группы из enum этого вызова. После вызова новые инструменты доступны сразу. "
    "Не вызывай повторно для уже подключённых или недоступных (выключенный навык) групп."
)


def _group_has_tools(group: str, available_names: set) -> bool:
    """Есть ли в полном списке хода хотя бы один инструмент этой группы (навык включён)."""
    if group not in GROUPS or not available_names:
        return False
    d = GROUPS[group]
    names, prefixes = set(d.get("names") or ()), list(d.get("prefixes") or ())
    for n in available_names:
        if n in names or any(n.startswith(p) for p in prefixes):
            return True
    return False


def offerable_groups(active: set, available_names: set) -> list:
    """Группы, которые ещё не в наборе и реально добавят инструменты."""
    active = set(active or ())
    return [g for g in GROUPS if g not in ALWAYS and g not in active and _group_has_tools(g, available_names)]


def more_tool(active: set = None, available_names: set = None) -> dict:
    """Схема tools_more: enum и описание только по группам, которые сейчас можно подключить."""
    offer = offerable_groups(active or (), available_names or set())
    if offer:
        desc = ("Подключить дополнительные группы инструментов, если нужного нет в текущем наборе. "
                "Доступно сейчас: " + "; ".join(f"{g} — {GROUPS[g]['title']}" for g in offer) + ". "
                "Не вызывай для групп вне этого списка и не повторяй, если группа уже подключена или навык выключен.")
        enum = offer
    else:
        desc = _MORE_FALLBACK_DESC + " Сейчас подключать нечего — все доступные группы уже в наборе или навыки выключены."
        enum = [g for g in GROUPS if g not in ALWAYS]
    return {
        "name": "tools_more",
        "description": desc,
        "input_schema": {"type": "object",
                         "properties": {"groups": {"type": "array", "items": {"type": "string", "enum": enum}},
                                        "reason": {"type": "string"}},
                         "required": ["groups"]},
    }


# Совместимость: статический шаблон (тесты/импорт); в цикле ассистента — more_tool(...).
MORE_TOOL = more_tool()

_NAME2GROUP = {}
for _g, _d in GROUPS.items():
    for _n in _d["names"]:
        _NAME2GROUP.setdefault(_n, _g)


def group_of(name: str):
    if name in _NAME2GROUP:
        return _NAME2GROUP[name]
    for g, d in GROUPS.items():
        if any(name.startswith(p) for p in d["prefixes"]):
            return g
    return None


def unassigned(tools: list) -> list:
    return sorted({t["name"] for t in tools if group_of(t["name"]) is None})


def catalog_line(active: set, available_names: set = None) -> str:
    """Подсказка в промпте: только группы, которые реально добавят инструменты (выключенные навыки не светим)."""
    if available_names is not None:
        rest_ids = offerable_groups(active, available_names)
    else:
        rest_ids = [g for g in GROUPS if g not in active and g not in ALWAYS]
    if not rest_ids:
        return ""
    rest = [f"{g} — {GROUPS[g]['title']}" for g in rest_ids]
    return ("Часть инструментов подключается по смыслу запроса. Если нужного нет — вызови tools_more(groups) "
            "только с группой из списка ниже (или сразу нужный инструмент). "
            "Сейчас можно подключить: " + "; ".join(rest) + ".\n\n")


# ── Липкие группы диалога ────────────────────────────────────────────────────

STICKY_TTL = 600
_sticky = {}
_lock = threading.Lock()


def configure(sticky_minutes=None):
    """Сколько минут набор групп диалога остаётся «липким» (aiModels.groupsSticky.stickyMinutes). 0 — не помнить."""
    global STICKY_TTL
    if sticky_minutes is not None:
        try:
            STICKY_TTL = max(0, int(sticky_minutes)) * 60
        except (TypeError, ValueError):
            pass


def known_groups(names) -> set:
    return {g for g in (names or ()) if g in GROUPS}


def sticky(chat_id) -> set:
    if STICKY_TTL <= 0:
        return set()
    with _lock:
        ts, groups = _sticky.get(chat_id, (0, set()))
        if time.time() - ts > STICKY_TTL:
            _sticky.pop(chat_id, None)
            return set()
        return set(groups)


def remember(chat_id, groups: set):
    if chat_id is None or STICKY_TTL <= 0:
        return
    with _lock:
        _sticky[chat_id] = (time.time(), set(groups) - set(ALWAYS))


def forget(chat_id):
    with _lock:
        _sticky.pop(chat_id, None)


def pick(text: str, *, chat_id=None, has_files: bool = False, anchor: str = "", extra: set = None, base=None) -> set:
    """Набор групп для хода. text — сообщение пользователя; anchor — подпись якоря ответа (письмо/отчёт «Учёбы»)."""
    t = (text or "").lower()
    found = {g for g, rx in _KW.items() if rx.search(t)}
    prev = sticky(chat_id)
    found |= prev                # «да», «ок», «а ещё…» и обычные реплики — продолжаем с прежним набором диалога
    if has_files:
        found |= {"bot", "study"}
    a = (anchor or "").lower()
    if a.startswith("почта"):
        found.add("mail")
    if "учебн" in a or "задача:" in a:
        found |= {"study", "tg_read"}
    # Учебные чаты читают и папку MAX «Учеба». Обычный «чат» сюда не попадает — это остаётся Telegram.
    if _STUDY_CHATS.search(t) or ("учеб" in a and "чат" in a):
        found.add("max_read")
    for g in list(found):
        found |= set(IMPLIES.get(g, []))
    found |= set(extra or ())
    base = known_groups(base)
    if not found and not base:
        found = {"bot"}
    return found | base | set(ALWAYS)


def filter_tools(tools: list, groups: set) -> list:
    """Оставляет инструменты активных групп (по одному на имя), в стабильном порядке: группа, затем имя; без группы — всегда."""
    order = list(GROUPS)
    seen, out = set(), []
    for t in tools:
        n = t["name"]
        g = group_of(n)
        if n in seen or (g is not None and g not in groups):
            continue          # инструмент без группы (забыли добавить в GROUPS) не пропадает — тест его поймает
        seen.add(n)
        out.append(t)
    out.sort(key=lambda t: (order.index(group_of(t["name"])) if group_of(t["name"]) else len(order), t["name"]))
    return out
