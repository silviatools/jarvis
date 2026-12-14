"""Скролл правой колонки «Сумки и вещи» на desktop. Запуск: python tests/ui_bags_scroll.py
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

jarvis.DATA_DIR = Path(tmp)
jarvis.APP_DATA_FILE = jarvis.DATA_DIR / "jarvis_app_data.json"
jarvis.CONFIG_FILE = jarvis.DATA_DIR / "jarvis_notify_config.json"
jarvis.SUBSCRIBERS_FILE = jarvis.DATA_DIR / "jarvis_subscribers.json"

CAT = {"id": "cat1", "name": "Общее", "order": 0}
BAGS = [{"id": f"bag{i}", "name": f"Сумка {i:02d}", "categoryId": "cat1", "isBag": True}
        for i in range(1, 9)]
GOODS = [{"id": f"g{i}", "name": f"Вещь {i:03d}", "categoryId": "cat1", "isBag": False}
         for i in range(1, 61)]
# Много без сумки + вещи в сумках — длинная правая колонка.
PACK_ITEMS = (
    [{"itemId": f"g{i}", "bagId": None, "packed": False} for i in range(1, 41)]
    + [{"itemId": f"g{i}", "bagId": "bag1", "packed": False} for i in range(41, 51)]
    + [{"itemId": f"g{i}", "bagId": "bag2", "packed": False} for i in range(51, 61)]
)
TRIP = {
    "id": "trip1",
    "name": "Тест скролла",
    "startDate": "2026-07-01",
    "endDate": "2026-07-05",
    "location": "Озеро",
    "description": "",
    "packing": {
        "bags": [{"itemId": "bag1", "packed": False}, {"itemId": "bag2", "packed": False}],
        "items": PACK_ITEMS,
    },
    "shareToken": "scrolltest",
    "shareEnabled": True,
    "createdAt": 1,
}

jarvis.APP_DATA_FILE.write_text(json.dumps({
    "campingCategories": [CAT],
    "campingItems": BAGS + GOODS,
    "campingTrips": [TRIP],
}, ensure_ascii=False), encoding="utf-8")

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


def metrics(page, testid):
    return page.evaluate(
        """(tid) => {
          const el = document.querySelector(`[data-testid="${tid}"]`);
          if (!el) return null;
          const cs = getComputedStyle(el);
          return {
            clientH: el.clientHeight,
            scrollH: el.scrollHeight,
            scrollTop: el.scrollTop,
            overflowY: cs.overflowY,
            maxH: cs.maxHeight,
            height: cs.height,
          };
        }""",
        testid,
    )


with sync_playwright() as p:
    browser = p.chromium.launch(
        executable_path="/usr/local/bin/google-chrome",
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )
    # Desktop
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
    page.goto(f"http://127.0.0.1:{port}/planner", wait_until="domcontentloaded", timeout=60000)
    page.get_by_text("Кемпинг", exact=True).click()
    page.get_by_text("Тест скролла", exact=True).wait_for(timeout=180000)
    page.get_by_text("Тест скролла", exact=True).click()
    page.get_by_text("Добавить сумки и вещи").click()
    page.get_by_test_id("camping-packing-bags-col").wait_for(timeout=60000)
    page.get_by_test_id("camping-packing-loose-panel").wait_for()

    col = metrics(page, "camping-packing-bags-col")
    loose = metrics(page, "camping-packing-loose-panel")
    bags = metrics(page, "camping-packing-bags-panel")
    assert col and loose and bags, (col, loose, bags)
    assert col["clientH"] > 200, col
    # Правая колонка ограничена высотой viewport (sticky), не растёт бесконечно.
    assert col["clientH"] <= 800, col
    # «Без сумки» должна уметь скроллиться (контент выше видимой области).
    assert loose["scrollH"] > loose["clientH"] + 20, loose
    assert "auto" in loose["overflowY"] or "scroll" in loose["overflowY"], loose

    before = loose["scrollTop"]
    page.get_by_test_id("camping-packing-loose-panel").evaluate(
        "el => { el.scrollTop = el.scrollHeight; return el.scrollTop; }"
    )
    after = metrics(page, "camping-packing-loose-panel")["scrollTop"]
    assert after > before + 40, (before, after)

    page.screenshot(path=str(ART / "bags-right-scroll-desktop.png"))

    # Mobile: колонка без sticky/фиксированной высоты — страница скроллится как раньше.
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(300)
    col_m = metrics(page, "camping-packing-bags-col")
    # На mobile sticky/max-h/overflow-hidden с lg: не активны — высота = контент,
    # колонка не обрезана фиксированным h viewport'а.
    assert col_m["clientH"] > 500, col_m
    assert col_m["scrollH"] >= col_m["clientH"] - 1, col_m
    page.screenshot(path=str(ART / "bags-right-scroll-mobile.png"))

    ctx.close()
    browser.close()

if errors:
    raise SystemExit("page errors: " + "; ".join(errors[:5]))
print("ok", ART)
