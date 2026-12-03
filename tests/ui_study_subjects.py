"""Полоса предметов над доской свёрнута. Запуск: python tests/ui_study_subjects.py
Нужны Chrome и локальные копии CDN-скриптов в /tmp/jarvis-cdn."""
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
ART = Path(os.environ.get("ARTIFACTS", tempfile.mkdtemp()))
ART.mkdir(parents=True, exist_ok=True)
tmp = tempfile.mkdtemp()
os.environ["DATA_DIR"] = tmp

import jarvis  # noqa: E402
import study_journal  # noqa: E402

jarvis.DATA_DIR = Path(tmp)
jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
jarvis.CONFIG_FILE = jarvis.DATA_DIR / "jarvis_notify_config.json"
jarvis.SUBSCRIBERS_FILE = jarvis.DATA_DIR / "jarvis_subscribers.json"
study_journal.DATA_DIR = Path(tmp)
study_journal.STORE_FILE = study_journal.DATA_DIR / "jarvis_study_journals.json"

NAMES = [
    "Облачные технологии и распределённые системы",
    "ДПО — высокотехнологичный менеджмент и инновации",
    "Цифровая трансформация бизнеса и данных",
    "Инструменты и технологии инвестирования",
    "Управление интеллектуальной собственностью",
    "Междисциплинарный проект управления инновациями",
    "Информационная безопасность корпоративных систем",
    "Управление логистикой и цепями поставок",
    "Финансовая оболочка бизнеса и отчётность",
    "Методология создания новых продуктов",
    "Правовое сопровождение предпринимательской деятельности",
    "Эффективные бизнес-модели предпринимательства",
]
SUBJECTS = [
    {"id": f"s{i:02d}", "name": NAMES[i], "emoji": "📘", "color": "#6366f1", "order": i, "updatedAt": 1}
    for i in range(len(NAMES))
]
# s00 40 не сдан, s01 49 не сдан, s02 50 сдан, s03 80 не сдан. Меньше 50 и «сдал» вместе — пусто.
GRADES = [
    ("s00", 40, False),
    ("s01", 49, False),
    ("s02", 50, True),
    ("s03", 80, False),
]
jarvis.APP_DATA_FILE.write_text(json.dumps({"studySubjects": SUBJECTS, "studyTasks": []}, ensure_ascii=False), encoding="utf-8")
study_journal.STORE_FILE.write_text(json.dumps({
    "entries": [{
        "id": "g-" + sid, "subjectId": sid, "kind": "grade", "text": str(points),
        "active": True, "points": points, "finalPassed": final, "updatedAt": 1,
    } for sid, points, final in GRADES],
}, ensure_ascii=False), encoding="utf-8")

IDS = [s["id"] for s in SUBJECTS]
LT = ["s00", "s01"]
GTE = ["s02", "s03"]
PASSED = ["s02"]

srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]

from playwright.sync_api import sync_playwright

cdn = {
    "https://cdn.tailwindcss.com": "tailwind.js",
    "https://unpkg.com/react@18/umd/react.production.min.js": "react.js",
    "https://unpkg.com/react-dom@18/umd/react-dom.production.min.js": "react-dom.js",
    "https://unpkg.com/@babel/standalone@7.24.7/babel.min.js": "babel.js",
}
errors = []


def norm(text):
    return " ".join(text.split())


def cols(page):
    return [sid for sid in IDS if page.get_by_test_id(f"study-col-{sid}").count()]


def pills(page):
    return [sid for sid in IDS if page.get_by_test_id(f"study-pill-{sid}").count()]


def wait_cols(page, expected):
    for sid in expected:
        page.get_by_test_id(f"study-col-{sid}").wait_for()
    for sid in IDS:
        if sid not in expected:
            page.get_by_test_id(f"study-col-{sid}").wait_for(state="detached")
    assert cols(page) == expected, cols(page)


def assert_collapsed(page, count_text):
    toggle = page.get_by_test_id("study-subjects-toggle")
    toggle.wait_for()
    assert toggle.get_attribute("aria-expanded") == "false"
    assert page.get_by_test_id("study-subjects-list").count() == 0
    assert pills(page) == []
    assert norm(page.get_by_test_id("study-subjects-count").inner_text()) == count_text
    box = toggle.bounding_box()
    assert box and box["height"] <= 40, box
    return box


def assert_filters_above(page, toggle_box):
    bottoms = []
    for tid in ("study-filter-lt50", "study-filter-gte50", "study-filter-passed", "study-filter-open"):
        b = page.get_by_test_id(tid).bounding_box()
        assert b and b["height"] >= 16 and b["width"] >= 40, (tid, b)
        assert b["x"] >= -1 and b["x"] + b["width"] <= page.viewport_size["width"] + 1
        bottoms.append(b["y"] + b["height"])
    assert max(bottoms) <= toggle_box["y"] + 1


def assert_expanded(page, expected):
    page.get_by_test_id("study-subjects-list").wait_for()
    assert page.get_by_test_id("study-subjects-toggle").get_attribute("aria-expanded") == "true"
    assert pills(page) == expected, pills(page)
    for sid in expected:
        assert page.get_by_test_id(f"study-pill-{sid}").is_visible()


with sync_playwright() as p:
    browser = p.chromium.launch(executable_path="/usr/local/bin/google-chrome", headless=True,
                                 args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))

    def route(r):
        f = cdn.get(r.request.url.split("?", 1)[0].rstrip("/"))
        if f:
            r.fulfill(path="/tmp/jarvis-cdn/" + f, content_type="application/javascript; charset=utf-8")
        else:
            r.continue_()

    page.route("**/*", route)
    ctx.add_cookies([{"name": "jarvis_auth", "value": jarvis.AUTH_COOKIE_VALUE, "url": f"http://127.0.0.1:{port}/"}])
    page.goto(f"http://127.0.0.1:{port}/study", wait_until="domcontentloaded", timeout=60000)
    page.get_by_test_id("study-col-s00").wait_for(timeout=180000)

    box = assert_collapsed(page, "12 предметов")
    assert page.get_by_test_id("study-subjects-filter").count() == 0
    assert_filters_above(page, box)
    wait_cols(page, IDS)
    col = page.get_by_test_id("study-col-s00").bounding_box()
    assert col["y"] - (box["y"] + box["height"]) < 48, (box, col)
    assert "40" in norm(page.get_by_test_id("study-points-s00").inner_text())
    assert "сдан" in norm(page.get_by_test_id("study-points-s02").inner_text())
    assert "баллы не указаны" in norm(page.get_by_test_id("study-points-s05").inner_text())
    page.screenshot(path=str(ART / "subjects-desktop-collapsed.png"))

    page.get_by_test_id("study-points-s00").click()
    field = page.get_by_test_id("study-points-input-s00")
    field.wait_for()
    field.fill("41")
    page.get_by_test_id("study-points-save-s00").click()
    page.get_by_test_id("study-points-form-s00").wait_for(state="detached", timeout=10000)
    assert "41" in norm(page.get_by_test_id("study-points-s00").inner_text())

    # Фильтры в свёрнутом виде.
    page.get_by_test_id("study-filter-lt50").click()
    wait_cols(page, LT)
    box = assert_collapsed(page, "2 предмета из 12")
    assert page.get_by_test_id("study-subjects-filter").inner_text().strip() == "фильтр активен"
    assert "on" in (page.get_by_test_id("study-filter-lt50").get_attribute("class") or "")
    page.get_by_test_id("study-filter-reset").click()
    wait_cols(page, IDS)
    assert_collapsed(page, "12 предметов")

    page.get_by_test_id("study-filter-gte50").click()
    page.get_by_test_id("study-filter-open").click()
    wait_cols(page, ["s03"])
    assert_collapsed(page, "1 предмет из 12")
    assert page.get_by_test_id("study-subjects-filter").count() == 1

    # Раскрытие показывает только отфильтрованные предметы, фильтр остаётся.
    page.get_by_test_id("study-subjects-toggle").click()
    assert_expanded(page, ["s03"])
    assert norm(page.get_by_test_id("study-subjects-count").inner_text()) == "1 предмет из 12"
    assert_filters_above(page, page.get_by_test_id("study-subjects-toggle").bounding_box())
    page.screenshot(path=str(ART / "subjects-desktop-open-filtered.png"))

    page.get_by_test_id("study-filter-reset").click()
    wait_cols(page, IDS)
    assert_expanded(page, IDS)
    assert norm(page.get_by_test_id("study-subjects-count").inner_text()) == "12 предметов"
    assert page.get_by_test_id("study-subjects-filter").count() == 0
    listed = page.get_by_test_id("study-subjects-list").bounding_box()
    assert listed["height"] > 60, listed
    page.screenshot(path=str(ART / "subjects-desktop-open.png"))

    page.get_by_test_id("study-filter-passed").click()
    wait_cols(page, PASSED)
    assert_expanded(page, PASSED)
    assert norm(page.get_by_test_id("study-subjects-count").inner_text()) == "1 предмет из 12"
    page.get_by_test_id("study-subjects-toggle").click()
    assert_collapsed(page, "1 предмет из 12")
    assert cols(page) == PASSED

    page.get_by_test_id("study-filter-lt50").click()
    page.get_by_test_id("study-filter-empty").wait_for()
    assert_collapsed(page, "0 предметов из 12")
    assert page.get_by_test_id("study-filter-reset").is_visible()
    page.get_by_test_id("study-filter-reset").click()
    wait_cols(page, IDS)
    assert_collapsed(page, "12 предметов")

    page.reload(wait_until="domcontentloaded")
    page.get_by_test_id("study-col-s00").wait_for(timeout=180000)
    assert_collapsed(page, "12 предметов")
    ctx.close()

    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append("m:" + str(e)))
    page.route("**/*", route)
    ctx.add_cookies([{"name": "jarvis_auth", "value": jarvis.AUTH_COOKIE_VALUE, "url": f"http://127.0.0.1:{port}/"}])
    page.goto(f"http://127.0.0.1:{port}/study", wait_until="domcontentloaded", timeout=60000)
    page.get_by_test_id("study-col-s00").wait_for(timeout=180000)
    box = assert_collapsed(page, "12 предметов")
    assert_filters_above(page, box)
    assert "41" in norm(page.get_by_test_id("study-points-s00").inner_text())
    page.screenshot(path=str(ART / "subjects-phone-collapsed.png"))

    page.get_by_test_id("study-filter-gte50").click()
    wait_cols(page, GTE)
    assert_collapsed(page, "2 предмета из 12")
    page.get_by_test_id("study-subjects-toggle").click()
    assert_expanded(page, GTE)
    phone_list = page.get_by_test_id("study-subjects-list").bounding_box()
    assert phone_list["height"] <= 56, phone_list
    page.get_by_test_id("study-filter-passed").click()
    wait_cols(page, ["s02"])
    assert_expanded(page, ["s02"])
    page.screenshot(path=str(ART / "subjects-phone-open.png"))
    page.get_by_test_id("study-subjects-toggle").click()
    assert_collapsed(page, "1 предмет из 12")
    assert cols(page) == ["s02"]
    page.get_by_test_id("study-points-s02").click()
    page.get_by_test_id("study-points-input-s02").wait_for()
    assert page.get_by_test_id("study-points-input-s02").input_value() == "50"
    page.get_by_role("button", name="Закрыть").click()
    page.get_by_test_id("study-points-form-s02").wait_for(state="detached")
    page.get_by_test_id("study-filter-reset").click()
    wait_cols(page, IDS)
    assert_collapsed(page, "12 предметов")
    ctx.close()
    browser.close()

print("errors:", errors)
assert not errors, errors
print("OK", ART)
