"""Интерфейс «Настройки → Ассистент → Сайты на моём ПК» в Chrome. Запуск: python tests/ui_browse.py
Нужны Chrome и локальные копии CDN-скриптов в /tmp/jarvis-cdn (react.js, react-dom.js, babel.js, tailwind.js)."""
import base64, json, os, sys, tempfile, threading, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT)
ART = Path(os.environ.get("ARTIFACTS", tempfile.mkdtemp()))
tmp = tempfile.mkdtemp(); os.environ["DATA_DIR"] = tmp
import jarvis, market_pc, browse_skill as b
jarvis.DATA_DIR = Path(tmp); jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
jarvis.save_app_data({"telegramSkills": {"web_browse": True}, "browseSettings": {"maxActions": 120}})
srv = jarvis.JarvisServer(("127.0.0.1", 0), jarvis.JarvisHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
token = market_pc.pair()["token"]
JPEG = base64.b64decode("/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=")
SHOT = {"ok": True, "image": base64.b64encode(JPEG).decode(), "width": 800, "height": 600, "url": "https://kontur.ru/", "title": "Контур"}
SESSION = "ui-browse-session-123456"
stop = False


def extension():
    owned = []
    while not stop:
        code, answer = b.device_call("/api/browse/pc/poll", token, {"session": SESSION, "capabilities": ["browse", "browse-tabs"], "version": "0.6.0", "owned": owned})
        job = (answer or {}).get("job")
        if job:
            act = job["action"]["action"]
            if act == "open":
                owned = [{"tab": job["tab"], "id": 5, "name": job.get("name", "")}]
                res = {**SHOT, "playing": True}
            else:
                res = SHOT
            b.device_call("/api/browse/pc/result", token, {"session": SESSION, "id": job["id"], "result": res})
        else:
            time.sleep(.02)


threading.Thread(target=extension, daemon=True).start()
time.sleep(.3)
cfg = lambda: b.config(jarvis.load_app_data())
hold = threading.Event()
decide = lambda *_a: (hold.wait(30), {"action": "done", "answer": "Цены от 1 ₽."})[1]
started = b.execute("browse_start", {"task": "Посмотреть цены", "url": "https://kontur.ru/", "name": "цены"}, {"web_browse": True}, decide, lambda: True,
                    lambda *_a: 1, 7, {"cfg": cfg})
assert started["ok"], started
from playwright.sync_api import sync_playwright
cdn = {"https://cdn.tailwindcss.com": "tailwind.js", "https://unpkg.com/react@18/umd/react.production.min.js": "react.js",
       "https://unpkg.com/react-dom@18/umd/react-dom.production.min.js": "react-dom.js",
       "https://unpkg.com/@babel/standalone@7.24.7/babel.min.js": "babel.js"}
errors = []
with sync_playwright() as p:
    br = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = br.new_context(viewport={"width": 1100, "height": 1000})
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    def route(r):
        f = cdn.get(r.request.url.split("?", 1)[0].rstrip("/"))
        if f: r.fulfill(path="/tmp/jarvis-cdn/" + f, content_type="application/javascript; charset=utf-8")
        else: r.continue_()
    page.route("**/*", route)
    ctx.add_cookies([{"name": "jarvis_auth", "value": jarvis.AUTH_COOKIE_VALUE, "url": f"http://127.0.0.1:{port}/"}])
    page.goto(f"http://127.0.0.1:{port}/settings", wait_until="domcontentloaded", timeout=60000)
    page.get_by_role("button", name="Ассистент", exact=True).first.wait_for(timeout=180000)
    page.get_by_role("button", name="Ассистент", exact=True).first.click()
    block = page.get_by_test_id("assistant-block-browse")
    block.get_by_role("button").first.click()
    page.get_by_test_id("browse-settings").wait_for()
    assert page.get_by_test_id("browse-maxActions").input_value() == "120"
    page.get_by_test_id("browse-defaultActions").fill("70")
    page.get_by_test_id("browse-maxTabs").fill("4")
    page.get_by_test_id("browse-viewOthers").check()
    page.get_by_test_id("browse-background").uncheck()
    page.wait_for_timeout(400)
    saved = page.evaluate("fetch('/api/browse/status').then(r => r.json())")
    tab = page.get_by_test_id("browse-tab")
    tab.wait_for(timeout=15000)
    assert "цены" in tab.inner_text() and "шаг" in tab.inner_text(), tab.inner_text()
    page.get_by_role("button", name="Скриншот", exact=True).click()
    page.get_by_test_id("browse-shot").wait_for(timeout=15000)
    page.get_by_role("button", name="В Telegram", exact=True).first.wait_for()
    block.scroll_into_view_if_needed()
    page.screenshot(path=str(ART / "browse-settings-ui.png"), full_page=False)
    page.get_by_role("button", name="Остановить", exact=True).click()
    page.wait_for_timeout(800)
    assert [r["status"] for r in b._runs.values()] == ["stopped"], [r["status"] for r in b._runs.values()]
    hold.set()
    br.close()
stop = True
for _ in range(50):
    data = jarvis.load_app_data().get("browseSettings") or {}
    if data.get("defaultActions") == 70: break
    time.sleep(.1)
data = jarvis.load_app_data().get("browseSettings") or {}
cfg_now = b.config(jarvis.load_app_data())
print("saved settings:", data, flush=True)
assert cfg_now["defaultActions"] == 70 and cfg_now["maxTabs"] == 4 and cfg_now["viewOthers"] is True and cfg_now["background"] is False, cfg_now
assert not errors, errors
print("OK ui_browse", flush=True)
os._exit(0)
