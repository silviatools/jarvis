"""Проверка интерфейса «Кто может общаться с Джарвисом» в Chrome. Запуск: python tests/ui_tg_access.py
Нужны Chrome и локальные копии CDN-скриптов в /tmp/jarvis-cdn (react.js, react-dom.js, babel.js, tailwind.js)."""
import os, sys, tempfile, threading, shutil
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT)
ART = Path(os.environ.get("ARTIFACTS", tempfile.mkdtemp()))
tmp = tempfile.mkdtemp(); os.environ["DATA_DIR"] = tmp
import jarvis, tg_access
jarvis.DATA_DIR = Path(tmp); jarvis.APP_DATA_FILE = jarvis.DATA_DIR/"jarvis_app_data.json"
jarvis.CONFIG_FILE = jarvis.DATA_DIR/"jarvis_notify_config.json"; jarvis.SUBSCRIBERS_FILE = jarvis.DATA_DIR/"jarvis_subscribers.json"
tg_access.reset_cache()
jarvis.save_subscribers({"chat_ids": [777], "profiles": {"777": {"name": "Маша"}}}) if hasattr(jarvis, "save_subscribers") else None
srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
from playwright.sync_api import sync_playwright
cdn = {"https://cdn.tailwindcss.com": "tailwind.js", "https://unpkg.com/react@18/umd/react.production.min.js": "react.js",
       "https://unpkg.com/react-dom@18/umd/react-dom.production.min.js": "react-dom.js",
       "https://unpkg.com/@babel/standalone@7.24.7/babel.min.js": "babel.js"}
errors = []
CURSOR = """(()=>{const d=document.createElement('div');d.style.cssText='position:fixed;z-index:999999;width:16px;height:16px;border-radius:50%;background:rgba(255,0,0,.6);border:2px solid #fff;pointer-events:none;left:0;top:0';
document.addEventListener('DOMContentLoaded',()=>document.body.appendChild(d));document.addEventListener('mousemove',e=>{d.style.left=(e.clientX-8)+'px';d.style.top=(e.clientY-8)+'px'});})()"""
with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/usr/local/bin/google-chrome", headless=True, args=["--no-sandbox","--disable-dev-shm-usage"])
    ctx = b.new_context(viewport={"width":1100,"height":900}, record_video_dir="/tmp/vid", record_video_size={"width":1100,"height":900})
    ctx.add_init_script(CURSOR)
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept())
    def route(r):
        f = cdn.get(r.request.url.split("?",1)[0].rstrip("/"))
        if f: r.fulfill(path="/tmp/jarvis-cdn/"+f, content_type="application/javascript; charset=utf-8")
        else: r.continue_()
    page.route("**/*", route)
    ctx.add_cookies([{"name":"jarvis_auth","value":jarvis.AUTH_COOKIE_VALUE,"url":f"http://127.0.0.1:{port}/"}])
    page.goto(f"http://127.0.0.1:{port}/settings", wait_until="domcontentloaded", timeout=60000)
    page.get_by_role("button", name="Телеграм", exact=True).wait_for(timeout=180000)
    page.get_by_role("button", name="Телеграм", exact=True).click()
    card = page.get_by_test_id("tg-access-card"); card.wait_for()
    # владелец не определён
    page.get_by_test_id("tg-access-owner").get_by_text("Владелец не определён").wait_for()
    page.get_by_test_id("tg-access-owner-input").fill("111")
    page.get_by_role("button", name="Назначить владельцем").click()
    page.get_by_test_id("tg-access-owner").get_by_text("id 111").wait_for()
    page.get_by_test_id("tg-access-empty").wait_for()
    # чужой пишет боту
    r = tg_access.note_unknown({"id": 555, "first_name": "Петя", "username": "petya"}, now=1000)
    assert r["reply"], r
    page.reload(); page.get_by_role("button", name="Телеграм", exact=True).click()
    page.get_by_test_id("tg-access-recent-555").get_by_text("ждёт решения").wait_for()
    page.get_by_test_id("tg-access-allow-555").click()
    row = page.get_by_test_id("tg-access-user-555"); row.wait_for()
    assert tg_access.role_of(555) == "limited", tg_access.role_of(555)
    row.get_by_text("ограниченный").first.wait_for()
    page.get_by_test_id("tg-access-full-555").click()
    row.get_by_text("полный доступ").first.wait_for()
    page.wait_for_timeout(300)
    assert tg_access.role_of(555) == "full"
    page.get_by_test_id("tg-access-full-555").click()
    page.wait_for_timeout(300)
    assert tg_access.role_of(555) == "limited"
    # отклонить другого
    tg_access.note_unknown({"id": 666, "first_name": "Вася"}, now=2000)
    page.reload(); page.get_by_role("button", name="Телеграм", exact=True).click()
    page.get_by_test_id("tg-access-deny-666").click()
    page.get_by_test_id("tg-access-recent-666").get_by_text("отклонён").wait_for()
    assert tg_access.role_of(666) is None
    # ручное добавление
    page.get_by_test_id("tg-access-add-id").fill("888"); page.get_by_test_id("tg-access-add-name").fill("Оля")
    page.get_by_test_id("tg-access-add").click()
    page.get_by_test_id("tg-access-user-888").wait_for()
    assert tg_access.role_of(888) == "limited"
    # владельца нельзя добавить как пользователя
    page.get_by_test_id("tg-access-add-id").fill("111"); page.get_by_test_id("tg-access-add").click()
    page.get_by_test_id("tg-access-error").wait_for()
    page.get_by_test_id("tg-access-card").scroll_into_view_if_needed()
    page.screenshot(path=str(ART / "tg-access-ui.png"), full_page=True)
    # настройки
    page.get_by_test_id("tg-access-notify").click(); page.wait_for_timeout(300)
    assert tg_access.settings()["notifyOwner"] is False
    page.get_by_test_id("tg-access-limit").fill("5"); page.get_by_test_id("tg-access-limit").blur(); page.wait_for_timeout(300)
    assert tg_access.settings()["userHourlyLimit"] == 5
    # удаление
    page.get_by_test_id("tg-access-remove-888").click()
    page.get_by_test_id("tg-access-user-888").wait_for(state="detached")
    assert tg_access.role_of(888) is None
    # блок в Ассистенте и навык в каталоге
    page.get_by_test_id("settings-tab-voice").click() if page.get_by_test_id("settings-tab-voice").count() else page.locator("button", has_text="Ассистент").first.click()
    page.get_by_test_id("assistant-block-access").locator("button").first.click()
    page.get_by_test_id("assistant-block-access").get_by_test_id("tg-access-card").wait_for()
    page.get_by_test_id("assistant-block-skills").locator("button").first.click()
    page.get_by_text("Пользователи бота (кто может общаться)").first.wait_for()
    page.screenshot(path=str(ART / "tg-access-assistant.png"))
    print("errors:", errors)
    ctx.close(); b.close()
vid = sorted(Path("/tmp/vid").glob("*.webm"), key=lambda x: x.stat().st_mtime)[-1]
shutil.copy(vid, str(ART / "tg-access-ui.webm"))
print("OK")
