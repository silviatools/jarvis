"""Баллы в шапке предмета и фильтры списка. Запуск: python tests/ui_study_points.py
Нужны Chrome и локальные копии CDN-скриптов в /tmp/jarvis-cdn."""
import json
import os
import shutil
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

SUBJECTS = [
    {"id": "matan", "name": "Матан", "emoji": "📐", "color": "#6366f1", "order": 0, "updatedAt": 1},
    {"id": "phys", "name": "Физика", "emoji": "⚛", "color": "#10b981", "order": 1, "updatedAt": 1},
    {"id": "hist", "name": "История", "emoji": "📜", "color": "#f59e0b", "order": 2, "updatedAt": 1},
    {"id": "chem", "name": "Химия", "emoji": "🧪", "color": "#ef4444", "order": 3, "updatedAt": 1},
]
jarvis.APP_DATA_FILE.write_text(json.dumps({"studySubjects": SUBJECTS, "studyTasks": []}, ensure_ascii=False), encoding="utf-8")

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
IDS = [s["id"] for s in SUBJECTS]
errors = []


def visible(page):
    return [sid for sid in IDS if page.get_by_test_id(f"study-col-{sid}").count()]


def set_points(page, sid, value, final=False):
    page.get_by_test_id(f"study-col-{sid}").scroll_into_view_if_needed()
    page.get_by_test_id(f"study-points-{sid}").click()
    field = page.get_by_test_id(f"study-points-input-{sid}")
    field.wait_for()
    field.fill("" if value is None else str(value))
    box = page.get_by_test_id(f"study-final-{sid}")
    if box.is_checked() != final:
        box.click()
    page.get_by_test_id(f"study-points-save-{sid}").click()
    page.get_by_test_id(f"study-points-form-{sid}").wait_for(state="detached", timeout=10000)
    page.get_by_test_id(f"study-points-{sid}").wait_for()


def expect_header(page, sid, text):
    loc = page.get_by_test_id(f"study-points-{sid}")
    loc.wait_for()
    got = " ".join(loc.inner_text().split())
    assert text in got, (sid, got, text)


with sync_playwright() as p:
    browser = p.chromium.launch(executable_path="/usr/local/bin/google-chrome", headless=True,
                                 args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = browser.new_context(viewport={"width": 1280, "height": 800}, record_video_dir="/tmp/vid-study",
                               record_video_size={"width": 1280, "height": 800})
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
    page.get_by_test_id("study-col-matan").wait_for(timeout=180000)
    assert page.locator(".st-ring").count() == 0
    for sid in IDS:
        expect_header(page, sid, "баллы не указаны")
        assert page.get_by_test_id(f"study-points-{sid}").inner_text().strip() != "0"

    set_points(page, "matan", 49, False)
    set_points(page, "phys", 50, True)
    set_points(page, "hist", 70, False)
    expect_header(page, "matan", "49")
    expect_header(page, "phys", "50")
    expect_header(page, "phys", "сдан")
    expect_header(page, "hist", "70")
    expect_header(page, "chem", "баллы не указаны")
    assert "сдан" not in page.get_by_test_id("study-points-matan").inner_text()
    assert page.locator(".st-ring").count() == 0
    page.screenshot(path=str(ART / "study-points-headers.png"))

    page.get_by_test_id("study-filter-lt50").click()
    page.get_by_test_id("study-col-phys").wait_for(state="detached")
    assert visible(page) == ["matan"], visible(page)
    page.get_by_test_id("study-filter-open").click()
    assert visible(page) == ["matan"], visible(page)
    page.get_by_test_id("study-filter-reset").click()
    page.get_by_test_id("study-col-chem").wait_for()
    assert visible(page) == IDS

    page.get_by_test_id("study-filter-gte50").click()
    page.get_by_test_id("study-col-matan").wait_for(state="detached")
    assert visible(page) == ["phys", "hist"], visible(page)
    page.get_by_test_id("study-filter-passed").click()
    page.get_by_test_id("study-col-hist").wait_for(state="detached")
    assert visible(page) == ["phys"], visible(page)
    page.get_by_test_id("study-filter-reset").click()
    page.get_by_test_id("study-col-matan").wait_for()

    page.get_by_test_id("study-filter-lt50").click()
    page.get_by_test_id("study-filter-passed").click()
    page.get_by_test_id("study-filter-empty").wait_for()
    assert "on" in (page.get_by_test_id("study-filter-lt50").get_attribute("class") or "")
    assert "on" in (page.get_by_test_id("study-filter-passed").get_attribute("class") or "")
    assert visible(page) == []
    assert "Ничего не подошло" in page.get_by_test_id("study-filter-empty").inner_text()
    page.screenshot(path=str(ART / "study-points-desktop.png"))
    page.get_by_test_id("study-filter-reset-empty").click()
    page.get_by_test_id("study-col-matan").wait_for()

    # журнал: промежуточный «сдал» отдельно от «сдал окончательно»
    page.get_by_test_id("study-col-matan").get_by_title("Журнал предмета").click()
    page.get_by_test_id("study-journal-passed").select_option("no")
    page.get_by_test_id("study-journal-final").uncheck()
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/study/journals")):
        page.get_by_role("button", name="Сохранить баллы").click()
    grade = next(e for e in study_journal.list_entries("matan") if e["kind"] == "grade")
    assert grade["points"] == 49, grade
    assert grade["passed"] is False, grade
    assert grade["finalPassed"] is False, grade
    page.keyboard.press("Escape")
    page.get_by_test_id("study-journal-passed").wait_for(state="detached", timeout=5000)

    ctx.close()
    vid = sorted(Path("/tmp/vid-study").glob("*.webm"), key=lambda x: x.stat().st_mtime)[-1]
    shutil.copy(vid, ART / "study-points-desktop.webm")

    ctx = browser.new_context(viewport={"width": 390, "height": 844}, record_video_dir="/tmp/vid-study-m",
                               record_video_size={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append("m:" + str(e)))
    page.route("**/*", route)
    ctx.add_cookies([{"name": "jarvis_auth", "value": jarvis.AUTH_COOKIE_VALUE, "url": f"http://127.0.0.1:{port}/"}])
    page.goto(f"http://127.0.0.1:{port}/study", wait_until="domcontentloaded", timeout=60000)
    page.get_by_test_id("study-col-matan").wait_for(timeout=180000)
    assert page.locator(".st-ring").count() == 0
    expect_header(page, "phys", "50")
    expect_header(page, "phys", "сдан")
    expect_header(page, "chem", "баллы не указаны")
    set_points(page, "chem", "10", False)
    expect_header(page, "chem", "10")
    page.get_by_test_id("study-filter-lt50").click()
    page.get_by_test_id("study-filter-open").click()
    page.get_by_test_id("study-col-phys").wait_for(state="detached")
    assert "on" in (page.get_by_test_id("study-filter-lt50").get_attribute("class") or "")
    assert "on" in (page.get_by_test_id("study-filter-open").get_attribute("class") or "")
    assert visible(page) == ["matan", "chem"], visible(page)
    page.screenshot(path=str(ART / "study-points-phone.png"))
    ctx.close()
    vid = sorted(Path("/tmp/vid-study-m").glob("*.webm"), key=lambda x: x.stat().st_mtime)[-1]
    shutil.copy(vid, ART / "study-points-phone.webm")
    browser.close()

print("errors:", errors)
assert not errors, errors
rows = study_journal.list_entries()
by = {}
for e in rows:
    if e["kind"] == "grade":
        by[e["subjectId"]] = e
assert by["matan"]["points"] == 49 and by["matan"]["finalPassed"] is False
assert by["phys"]["points"] == 50 and by["phys"]["finalPassed"] is True
assert by["hist"]["points"] == 70 and by["hist"]["finalPassed"] is False
assert by["chem"]["points"] == 10 and by["chem"]["finalPassed"] is False
print("OK")
