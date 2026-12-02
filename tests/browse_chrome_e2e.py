"""Сквозная проверка в настоящем Chrome: расширение 0.6.0 + сервер Джарвиса в одном процессе, ответы модели подменены.
Запуск: python tests/browse_chrome_e2e.py   (нужны Chrome и DISPLAY, например xvfb-run; Playwright — только как драйвер Chrome).
Проверяет: у задания своя вкладка в фоне, вкладка пользователя не перезагружается и остаётся активной, два задания параллельно,
список вкладок (звук, чужие скрыты без разрешения), скриншот своей фоновой и чужой вкладки, закрытие только своей вкладки."""
import base64
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
tmp = tempfile.mkdtemp()
os.environ['DATA_DIR'] = tmp
ART = Path(os.environ.get('ARTIFACTS', tmp))
import jarvis, market_pc, browse_skill as b
from playwright.sync_api import sync_playwright

jarvis.DATA_DIR = Path(tmp)
jarvis.APP_DATA_FILE = jarvis.DATA_DIR / 'jarvis_app_data.json'

PAGES = {
    '/lecture': '<title>Лекция 0</title><body><h1>Идёт лекция</h1><script>window.__start=Date.now();let n=0;'
                'setInterval(()=>{document.title="Лекция "+(++n)},100)</script>',
    '/form': '<title>Форма</title><body><button id="b" style="position:fixed;left:50px;top:50px;width:150px;height:50px" '
             'onclick="document.getElementById(\'r\').textContent=\'clicked\'">Нажми</button><div id="r"></div>'
             '<h2 style="margin-top:200px">Цены от 1000 ₽</h2>',
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path.split('?')[0], '<title>404</title>').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


site = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
threading.Thread(target=site.serve_forever, daemon=True).start()
SITE = f'http://127.0.0.1:{site.server_address[1]}'

srv = jarvis.JarvisServer(('127.0.0.1', 0), jarvis.JarvisHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
JARVIS = f'http://127.0.0.1:{srv.server_address[1]}'
token = market_pc.pair()['token']

ext_dir = Path(tmp) / 'ext'
shutil.copytree(ROOT / 'windows' / 'wb-extension', ext_dir)
manifest = json.loads((ext_dir / 'manifest.json').read_text(encoding='utf-8'))
manifest['host_permissions'] += ['http://127.0.0.1/*']
(ext_dir / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')

notes, photos = [], []
state = {'steps': {}}


def decide(_system, context, shot):
    key = context['task']
    state['steps'][key] = state['steps'].get(key, 0) + 1
    if state['steps'][key] == 1:
        return {'action': 'click', 'x': 100, 'y': 75, 'seen': 'кнопка'}
    return {'action': 'done', 'answer': 'Цены от 1000 ₽ (' + key + ').'}


def notify(chat, text):
    notes.append(text)
    return 10 + len(notes)


def photo(chat, data, caption):
    photos.append((chat, data, caption))
    return True


def env(**over):
    cfg = b.config({'browseSettings': over})
    return {'cfg': lambda: cfg, 'photo': photo, 'vision': True}


def tool(name, inp=None, **over):
    return b.execute(name, inp or {}, {'web_browse': True}, decide, lambda: True, notify, 7, env(**over))


def wait(check, what, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return
        time.sleep(.1)
    raise AssertionError('timeout: ' + what)


results = []


def ok(name):
    results.append(name)
    print('  ok -', name, flush=True)


with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(
        tempfile.mkdtemp(), headless=False, viewport={'width': 1000, 'height': 700},
        args=['--no-sandbox', '--disable-dev-shm-usage', f'--disable-extensions-except={ext_dir}', f'--load-extension={ext_dir}',
              '--no-first-run'],
        ignore_default_args=['--disable-extensions'])
    try:
        sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event('serviceworker', timeout=30000)
        sw.evaluate("([server, token]) => chrome.storage.local.set({server, token, enabled: true})", [JARVIS, token])
        sw.evaluate("() => { browseTick(); }")
        version = sw.evaluate("() => chrome.runtime.getManifest().version")
        assert version == '0.6.0', version

        lecture = ctx.pages[0] if ctx.pages else ctx.new_page()
        lecture.goto(SITE + '/lecture')
        lecture.bring_to_front()
        wait(lambda: b._connected_locked() and b._tabs_capable_locked(), 'extension connected with tabs capability')
        assert b._live['version'] == '0.6.0'
        ok('расширение 0.6.0 подключилось и объявило вкладки')

        start_marker = lecture.evaluate('window.__start')
        title_before = lecture.title()

        first = tool('browse_start', {'task': 'первое задание', 'url': SITE + '/form?n=1', 'name': 'цены'})
        second = tool('browse_start', {'task': 'второе задание', 'url': SITE + '/form?n=2', 'name': 'справка'})
        assert first['ok'] and second['ok'], (first, second)
        wait(lambda: all(r['status'] == 'completed' for r in b._runs.values()), 'both tasks completed', 90)
        assert first['tab'] != second['tab']
        ok('два задания прошли параллельно, у каждого свой id и вкладка')

        urls = sw.evaluate("async () => (await chrome.tabs.query({})).map(t => t.url)")
        assert SITE + '/lecture' in urls and SITE + '/form?n=1' in urls and SITE + '/form?n=2' in urls, urls
        assert len(urls) == 3, urls
        wait(lambda: len([pg for pg in ctx.pages if pg.url.startswith(SITE + '/form')]) == 2, 'form pages visible to playwright')
        for pg in ctx.pages:
            if pg.url.startswith(SITE + '/form'):
                assert pg.inner_text('#r') == 'clicked', pg.url
        ok('клик выполнен в своих вкладках')

        assert lecture.url == SITE + '/lecture'
        assert lecture.evaluate('window.__start') == start_marker
        assert lecture.title() != title_before or lecture.title().startswith('Лекция')
        active = sw.evaluate("async () => (await chrome.tabs.query({active: true, currentWindow: true})).map(t => t.url)")
        assert active == [SITE + '/lecture'], active
        assert lecture.evaluate('document.visibilityState') == 'visible'
        ok('вкладка пользователя не перезагружена, не сменила адрес и осталась активной')

        groups = sw.evaluate("async () => (await chrome.tabGroups.query({})).map(g => g.title)")
        assert any('Джарвис-' in g and 'цены' in g for g in groups), groups
        ok('вкладки в группах с понятными названиями: ' + ', '.join(groups))

        plain = tool('browse_tabs')
        assert plain['ok'], plain
        assert {row['tab'] for row in plain['tabs']} == {first['tab'], second['tab']}, plain
        assert plain['others_hidden'] >= 1
        ok('список вкладок: только свои, чужие скрыты (' + str(plain['others_hidden']) + ')')
        denied = tool('browse_tabs', {'others': True}, viewOthers=False)
        assert 'others_note' in denied and len(denied['tabs']) == 2
        allowed = tool('browse_tabs', {'others': True}, viewOthers=True)
        foreign = [row for row in allowed['tabs'] if not row['own']]
        assert any(row['url'] == SITE + '/lecture' for row in foreign), allowed
        ok('чужие вкладки видны только при включённой настройке и явной просьбе')

        shot = tool('browse_screenshot', {'tab': first['tab']})
        assert shot['ok'] and shot['sent_to_telegram'], shot
        assert photos[-1][1].startswith(b'\xff\xd8') and len(photos[-1][1]) > 1000
        (ART / 'browse-own-tab.jpg').write_bytes(photos[-1][1])
        raw = b.capture_tab(first['tab'], b.config(None), False)
        assert raw['ok'], raw
        print('    own tab via:', raw['via'], flush=True)
        active_after = sw.evaluate("async () => (await chrome.tabs.query({active: true, currentWindow: true})).map(t => t.url)")
        assert active_after == [SITE + '/lecture'], active_after
        ok('скриншот своей фоновой вкладки получен (' + raw['via'] + '), активная вкладка не сменилась')

        lecture_key = [row['tab'] for row in foreign if row['url'] == SITE + '/lecture'][0]
        taken = b.capture_tab(lecture_key, b.config({'browseSettings': {'viewOthers': True}}), True)
        assert taken['ok'], taken
        print('    foreign tab via:', taken['via'], flush=True)
        (ART / 'browse-foreign-tab.jpg').write_bytes(base64.b64decode(taken['image']))
        assert lecture.url == SITE + '/lecture'
        refused = b.capture_tab(lecture_key, b.config(None), True)
        assert not refused['ok']
        ok('скриншот чужой (лекционной) вкладки по явной просьбе без перехода и смены активной вкладки')

        stopped = tool('browse_stop', {'id': second['tab'], 'close_tab': True})
        assert stopped['closed_tabs'] == [second['tab']], stopped
        tabs_now = lambda: sw.evaluate("async () => (await chrome.tabs.query({})).map(t => t.url)")
        wait(lambda: len(tabs_now()) == 2, 'own tab closed')
        assert lecture in ctx.pages and lecture.url == SITE + '/lecture'
        ok('закрыта только вкладка Джарвиса')

        cont = tool('browse_start', {'task': 'третье', 'url': SITE + '/form?n=3'})
        wait(lambda: cont['id'] in b._runs and b._runs[cont['id']]['status'] == 'completed', 'third task', 60)
        wait(lambda: len(tabs_now()) == 3, 'third tab opened')
        ok('новая вкладка после закрытия предыдущей')
    finally:
        ctx.close()
print('\nИТОГО проверок:', len(results))
os._exit(0)
