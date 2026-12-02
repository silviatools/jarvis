/* Own tabs for site tasks. The server sends actions, never page scripts. Only tabs created by a task are ever touched. */
let browseBusy = false;
const browsePause = ms => new Promise(resolve => setTimeout(resolve, ms));
const BROWSE_LEGACY_KEY = 'default';
const BROWSE_MAX_TABS = 8;
const BROWSE_COLORS = ['blue', 'green', 'purple', 'orange', 'cyan', 'pink', 'yellow', 'red'];
const browseAttached = new Set();
const BROWSE_KEYS = {
  Enter: {key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r'},
  Tab: {key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9},
  Escape: {key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27},
  Backspace: {key: 'Backspace', code: 'Backspace', windowsVirtualKeyCode: 8},
  ArrowUp: {key: 'ArrowUp', code: 'ArrowUp', windowsVirtualKeyCode: 38},
  ArrowDown: {key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40},
  ArrowLeft: {key: 'ArrowLeft', code: 'ArrowLeft', windowsVirtualKeyCode: 37},
  ArrowRight: {key: 'ArrowRight', code: 'ArrowRight', windowsVirtualKeyCode: 39},
  PageDown: {key: 'PageDown', code: 'PageDown', windowsVirtualKeyCode: 34},
  PageUp: {key: 'PageUp', code: 'PageUp', windowsVirtualKeyCode: 33},
  Home: {key: 'Home', code: 'Home', windowsVirtualKeyCode: 36},
  End: {key: 'End', code: 'End', windowsVirtualKeyCode: 35}
};

function browseUrl(value) {
  let url;
  try { url = new URL(value); }
  catch (_) { throw new Error('Некорректный адрес.'); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
    throw new Error('Можно открыть только http или https без пароля в адресе.');
  }
  return url.href;
}

function browsePublicUrl(href) {
  let url;
  try { url = new URL(href); }
  catch (_) { return ''; }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return '';
  const hash = url.hash.length > 81 || /token|session|password|passwd|code|auth|secret/i.test(url.hash) ? '' : url.hash;
  const params = [...url.searchParams.entries()]
    .filter(([name, val]) => val.length <= 80 && !/token|session|password|passwd|code|auth|key|secret/i.test(name))
    .slice(0, 12);
  url.hash = '';
  url.username = '';
  url.password = '';
  url.search = new URLSearchParams(params).toString();
  return (url.href + hash).slice(0, 500);
}

function browseWithTimeout(promise, ms, message) {
  let timer;
  const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(message)), ms); });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

function browseKey(job) {
  const key = job && job.tab;
  return typeof key === 'string' && /^[A-Za-z0-9_-]{1,40}$/.test(key) ? key : BROWSE_LEGACY_KEY;
}

async function browseLoad() {
  const stored = (await chrome.storage.session.get('browse')).browse || {};
  if (stored.session) {
    if (!stored.tabs) stored.tabs = {};
    if (stored.tabId && !stored.tabs[BROWSE_LEGACY_KEY]) stored.tabs[BROWSE_LEGACY_KEY] = {tabId: stored.tabId, name: ''};
    delete stored.tabId;
    return stored;
  }
  const next = {session: crypto.randomUUID(), tabs: {}};
  await chrome.storage.session.set({browse: next});
  return next;
}

async function browseSave(state) {
  await chrome.storage.session.set({browse: state});
}

async function browseMoodleTab() {
  const moodle = (await chrome.storage.session.get('moodle')).moodle;
  return moodle && moodle.tabId;
}

async function browseOwned(state, key) {
  const record = state.tabs[key];
  if (!record) return null;
  try {
    const tab = await chrome.tabs.get(record.tabId);
    if (tab.id === await browseMoodleTab()) throw new Error('moodle');
    return tab;
  } catch (_) {
    delete state.tabs[key];
    await browseSave(state);
    browseAttached.delete(record.tabId);
    return null;
  }
}

async function browseAttach(tabId) {
  try { await chrome.debugger.attach({tabId}, '1.3'); }
  catch (error) {
    if (!/already/i.test(String(error && error.message || error || ''))) {
      throw new Error('Chrome не разрешил управление вкладкой. Закройте инструменты разработчика на ней.');
    }
  }
  if (!browseAttached.has(tabId)) {
    browseAttached.add(tabId);
    try { await chrome.debugger.sendCommand({tabId}, 'Emulation.setFocusEmulationEnabled', {enabled: true}); } catch (_) {}
  }
}

async function browseDetachTab(tabId) {
  browseAttached.delete(tabId);
  try { await chrome.debugger.detach({tabId}); } catch (_) {}
}

async function browseDetach() {
  const state = (await chrome.storage.session.get('browse')).browse;
  if (!state || !state.tabs) return;
  for (const record of Object.values(state.tabs)) await browseDetachTab(record.tabId);
}

async function browseSettle(tabId) {
  await browsePause(700);
  for (let attempt = 0; attempt < 20; attempt++) {
    let tab;
    try { tab = await chrome.tabs.get(tabId); }
    catch (_) { throw new Error('Вкладка закрыта.'); }
    if (tab.status === 'complete') return;
    await browsePause(400);
  }
}

async function browsePage(tabId) {
  const evaluated = await chrome.debugger.sendCommand({tabId}, 'Runtime.evaluate', {
    expression: '({href:location.href,title:document.title,width:innerWidth,height:innerHeight,' +
      'playing:[...document.querySelectorAll("video,audio")].some(m=>!m.paused&&!m.ended&&m.readyState>2)})',
    returnByValue: true
  });
  const value = evaluated && evaluated.result && evaluated.result.value || {};
  if (![value.width, value.height].every(size => Number.isInteger(size) && size > 0 && size <= 6000)) {
    throw new Error('Не удалось прочитать размер страницы.');
  }
  return {url: browsePublicUrl(value.href || ''), title: String(value.title || '').slice(0, 300), width: value.width, height: value.height,
    playing: typeof value.playing === 'boolean' ? value.playing : undefined};
}

function browseRawShot(tabId) {
  return browseWithTimeout(chrome.debugger.sendCommand({tabId}, 'Page.captureScreenshot', {
    format: 'jpeg', quality: 70, captureBeyondViewport: false
  }), 8000, 'Chrome не отдал снимок вкладки: она в фоне.');
}

/* A hidden tab may not render. Only a tab owned by a task and only if allowed, it is shown for a moment and the previous tab comes back. */
async function browseShotData(tabId, allowActivate) {
  try { return {data: (await browseRawShot(tabId)).data, via: 'debugger'}; }
  catch (error) {
    if (!allowActivate) throw error;
  }
  const tab = await chrome.tabs.get(tabId);
  let previous = null;
  try { [previous] = await chrome.tabs.query({active: true, windowId: tab.windowId}); } catch (_) {}
  await chrome.tabs.update(tabId, {active: true});
  try {
    await browsePause(350);
    return {data: (await browseRawShot(tabId)).data, via: 'activated'};
  } finally {
    if (previous && previous.id !== tabId) { try { await chrome.tabs.update(previous.id, {active: true}); } catch (_) {} }
  }
}

async function browseEncode(base64, width, height) {
  const bitmap = await createImageBitmap(await (await fetch('data:image/jpeg;base64,' + base64)).blob());
  const canvas = new OffscreenCanvas(width, height);
  canvas.getContext('2d').drawImage(bitmap, 0, 0, width, height);
  bitmap.close();
  const bytes = new Uint8Array(await (await canvas.convertToBlob({type: 'image/jpeg', quality: 0.8})).arrayBuffer());
  let binary = '';
  for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(binary);
}

async function browseShot(tabId, allowActivate) {
  const page = await browsePage(tabId);
  const shot = await browseShotData(tabId, allowActivate);
  const image = await browseEncode(shot.data, page.width, page.height);
  return {ok: true, image, width: page.width, height: page.height, url: page.url, title: page.title, tab_id: tabId,
    playing: page.playing, via: shot.via};
}

async function browseGroup(tabId, name, index) {
  if (!chrome.tabs.group || !chrome.tabGroups) return;
  try {
    const group = await chrome.tabs.group({tabIds: [tabId]});
    await chrome.tabGroups.update(group, {title: String(name || 'Джарвис').slice(0, 30), color: BROWSE_COLORS[index % BROWSE_COLORS.length]});
  } catch (_) {}
}

async function browseOpen(job, url) {
  const key = browseKey(job);
  const state = await browseLoad();
  let tab = await browseOwned(state, key);
  if (!tab) {
    if (Object.keys(state.tabs).length >= BROWSE_MAX_TABS) throw new Error('Открыто слишком много вкладок Джарвиса. Закройте лишние.');
    tab = await chrome.tabs.create({url, active: job.foreground !== false});
    state.tabs[key] = {tabId: tab.id, name: String(job.name || '').slice(0, 80)};
    await browseSave(state);
    await browseGroup(tab.id, job.name, Object.keys(state.tabs).length - 1);
  } else {
    await chrome.tabs.update(tab.id, {url});
  }
  await browseAttach(tab.id);
  await browseSettle(tab.id);
  return tab.id;
}

async function browseRequire(job) {
  const state = await browseLoad();
  const tab = await browseOwned(state, browseKey(job));
  if (!tab) {
    const error = new Error('Вкладка закрыта. Откройте адрес снова.');
    error.retry = true;
    throw error;
  }
  await browseAttach(tab.id);
  return tab.id;
}

async function browseFoldPopups(tabId) {
  const spawned = [];
  const onCreated = tab => { if (tab.id !== tabId) spawned.push(tab.id); };
  chrome.tabs.onCreated.addListener(onCreated);
  await browsePause(600);
  chrome.tabs.onCreated.removeListener(onCreated);
  for (const id of spawned) {
    let href = '';
    try {
      await chrome.debugger.attach({tabId: id}, '1.3');
      const info = await chrome.debugger.sendCommand({tabId: id}, 'Runtime.evaluate', {expression: 'location.href', returnByValue: true});
      href = info && info.result ? info.result.value : '';
      try { await chrome.debugger.detach({tabId: id}); } catch (_) {}
    } catch (_) {}
    try { await chrome.tabs.remove(id); } catch (_) {}
    if (typeof href === 'string' && /^https?:/i.test(href)) {
      try {
        browseUrl(href);
        await chrome.tabs.update(tabId, {url: href});
        await browseSettle(tabId);
      } catch (_) {}
    }
  }
}

async function browseTabsList(job) {
  const state = await browseLoad();
  const moodle = await browseMoodleTab();
  const own = new Map();
  for (const [key, record] of Object.entries(state.tabs)) own.set(record.tabId, {key, record});
  const attached = new Set();
  try { for (const target of await chrome.debugger.getTargets()) if (target.attached && target.tabId) attached.add(target.tabId); } catch (_) {}
  const rows = [];
  let hidden = 0;
  let changed = false;
  for (const [id, mine] of own) {
    let found = false;
    try { await chrome.tabs.get(id); found = true; } catch (_) {}
    if (!found) { delete state.tabs[mine.key]; changed = true; }
  }
  if (changed) await browseSave(state);
  for (const tab of await chrome.tabs.query({})) {
    const mine = own.get(tab.id);
    if (mine && !state.tabs[mine.key]) continue;
    if (!mine && (job.others !== true || tab.id === moodle)) { hidden++; continue; }
    const row = {tab: mine ? mine.key : 'chrome:' + tab.id, own: !!mine, name: mine ? mine.record.name : '',
      title: String(tab.title || '').slice(0, 160), url: browsePublicUrl(tab.url || ''), active: !!tab.active, audible: !!tab.audible,
      muted: !!(tab.mutedInfo && tab.mutedInfo.muted), loading: tab.status === 'loading'};
    if (mine && attached.has(tab.id)) {
      try {
        const evaluated = await chrome.debugger.sendCommand({tabId: tab.id}, 'Runtime.evaluate', {
          expression: '[...document.querySelectorAll("video,audio")].some(m=>!m.paused&&!m.ended&&m.readyState>2)', returnByValue: true});
        if (evaluated && evaluated.result && typeof evaluated.result.value === 'boolean') row.playing = evaluated.result.value;
      } catch (_) {}
    }
    rows.push(row);
    if (rows.length >= 60) break;
  }
  return {ok: true, tabs: rows, hidden};
}

async function browseForeignShot(job) {
  if (job.others !== true) return {ok: false, error: 'Просмотр чужих вкладок не разрешён этим заданием.'};
  const id = Number(String(job.tab).slice(7));
  if (!Number.isInteger(id)) return {ok: false, error: 'Неверная вкладка.'};
  const state = await browseLoad();
  if (Object.values(state.tabs).some(record => record.tabId === id) || id === await browseMoodleTab()) {
    return {ok: false, error: 'Эта вкладка служебная. Снимите вкладку Джарвиса по её id.'};
  }
  let tab;
  try { tab = await chrome.tabs.get(id); }
  catch (_) { return {ok: false, error: 'Вкладка закрыта.'}; }
  if (!/^https?:/i.test(tab.url || '')) return {ok: false, error: 'Служебную страницу Chrome снять нельзя.'};
  if (tab.active && chrome.tabs.captureVisibleTab) {
    try {
      const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, {format: 'jpeg', quality: 70});
      const base64 = String(dataUrl).split(',')[1] || '';
      const bitmap = await createImageBitmap(await (await fetch(dataUrl)).blob());
      const width = Math.min(bitmap.width, 1600), height = Math.round(bitmap.height * width / bitmap.width);
      bitmap.close();
      return {ok: true, image: await browseEncode(base64, width, height), width, height,
        url: browsePublicUrl(tab.url), title: String(tab.title || '').slice(0, 300), tab_id: id, via: 'visible'};
    } catch (_) {}
  }
  try { await chrome.debugger.attach({tabId: id}, '1.3'); }
  catch (_) { return {ok: false, error: 'Chrome не разрешил снять вкладку: на ней открыты инструменты разработчика или она служебная.'}; }
  try {
    const page = await browsePage(id);
    const shot = await browseRawShot(id);
    const width = Math.min(page.width, 1600), height = Math.round(page.height * width / page.width);
    return {ok: true, image: await browseEncode(shot.data, width, height), width, height, url: page.url, title: page.title, tab_id: id, via: 'debugger'};
  } catch (error) {
    return {ok: false, error: error.message || 'Не удалось снять вкладку.'};
  } finally {
    try { await chrome.debugger.detach({tabId: id}); } catch (_) {}
  }
}

async function browseCapture(job) {
  if (String(job.tab || '').startsWith('chrome:')) return browseForeignShot(job);
  let tabId;
  try { tabId = await browseRequire(job); }
  catch (error) { return {ok: false, error: error.message}; }
  return browseShot(tabId, job.activate !== false);
}

async function browseCloseTab(job) {
  const state = await browseLoad();
  const key = browseKey(job);
  const record = state.tabs[key];
  if (!record) return {ok: false, error: 'Такой вкладки Джарвиса нет.'};
  await browseDetachTab(record.tabId);
  try { await chrome.tabs.remove(record.tabId); } catch (_) {}
  delete state.tabs[key];
  await browseSave(state);
  return {ok: true};
}

async function browseAction(job) {
  if (!job || Date.now() / 1000 >= job.expires) throw new Error('Команда устарела.');
  const action = job.action || {};
  if (action.action === 'tabs') return browseTabsList(job);
  if (action.action === 'capture') return browseCapture(job);
  if (action.action === 'close') return browseCloseTab(job);
  const allow = job.activate !== false;
  if (action.action === 'open') return browseShot(await browseOpen(job, browseUrl(action.url)), allow);
  let tabId;
  try { tabId = await browseRequire(job); }
  catch (error) { return {ok: false, error: error.message, retry: true}; }
  if (action.action === 'snapshot') return browseShot(tabId, allow);
  if (action.action === 'wait') {
    await browsePause(1000);
    return browseShot(tabId, allow);
  }
  if (action.action === 'click') {
    const page = await browsePage(tabId);
    const x = action.x, y = action.y;
    if (![x, y].every(Number.isFinite) || x < 0 || y < 0 || x >= page.width || y >= page.height) {
      return {ok: false, error: 'Координаты вне страницы.', retry: true};
    }
    const file = await chrome.debugger.sendCommand({tabId}, 'Runtime.evaluate', {
      expression: '(() => { const el = document.elementFromPoint(' + x + ',' + y + '); return !!(el && el.closest && el.closest(\'input[type="file"]\')); })()',
      returnByValue: true
    });
    if (file && file.result && file.result.value) {
      return {ok: false, error: 'Выбор файла с компьютера отсюда недоступен. Попросите пользователя выбрать файл или найдите другой путь.', retry: true};
    }
    await chrome.debugger.sendCommand({tabId}, 'Input.dispatchMouseEvent', {type: 'mousePressed', x, y, button: 'left', clickCount: 1});
    await chrome.debugger.sendCommand({tabId}, 'Input.dispatchMouseEvent', {type: 'mouseReleased', x, y, button: 'left', clickCount: 1});
    await browseFoldPopups(tabId);
    await browseSettle(tabId);
    return browseShot(tabId, allow);
  }
  if (action.action === 'type') {
    if (typeof action.text !== 'string' || !action.text || action.text.length > 4000) return {ok: false, error: 'Неверный текст.', retry: true};
    const focus = await chrome.debugger.sendCommand({tabId}, 'Runtime.evaluate', {
      expression: '(() => { const e = document.activeElement; if (!e) return false; if (e.isContentEditable) return true; return !!(e.matches && e.matches(\'textarea, input, [contenteditable="true"]\')); })()',
      returnByValue: true
    });
    if (!focus || !focus.result || !focus.result.value) return {ok: false, error: 'Сначала кликните в поле.', retry: true};
    await chrome.debugger.sendCommand({tabId}, 'Input.insertText', {text: action.text});
    await browsePause(300);
    return browseShot(tabId, allow);
  }
  if (action.action === 'key') {
    const key = BROWSE_KEYS[action.key];
    if (!key) return {ok: false, error: 'Неизвестная клавиша.', retry: true};
    await chrome.debugger.sendCommand({tabId}, 'Input.dispatchKeyEvent', {type: 'keyDown', ...key});
    await chrome.debugger.sendCommand({tabId}, 'Input.dispatchKeyEvent', {type: 'keyUp', key: key.key, code: key.code, windowsVirtualKeyCode: key.windowsVirtualKeyCode});
    await browsePause(300);
    return browseShot(tabId, allow);
  }
  if (action.action === 'scroll') {
    const page = await browsePage(tabId);
    const limit = Math.max(1, Math.min(1500, Math.floor(page.height * 0.8)));
    const distance = Math.max(-limit, Math.min(limit, Number(action.delta)));
    if (!Number.isFinite(distance)) return {ok: false, error: 'Некорректная прокрутка.', retry: true};
    await chrome.debugger.sendCommand({tabId}, 'Runtime.evaluate', {
      expression: '(() => { const delta = ' + distance + '; let element = document.elementFromPoint(innerWidth / 2, innerHeight / 2); while (element && element !== document.body && element !== document.documentElement) { const style = getComputedStyle(element); if (/(auto|scroll)/.test(style.overflowY) && element.scrollHeight > element.clientHeight) { element.scrollBy({top: delta, behavior: "instant"}); return; } element = element.parentElement; } (document.scrollingElement || document.documentElement).scrollBy({top: delta, behavior: "instant"}); })()',
      returnByValue: true
    });
    await browsePause(300);
    return browseShot(tabId, allow);
  }
  return {ok: false, error: 'Неизвестная команда.'};
}

async function browsePost(config, route, body) {
  const response = await fetch(config.server + '/api/browse/pc/' + route, {
    method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store',
    headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + config.token},
    body: JSON.stringify(body), signal: AbortSignal.timeout(20000)
  });
  if (response.status === 401) throw new Error('Ключ отключён. Создайте новый ключ в настройках Джарвиса.');
  if (response.status === 409 && route === 'result') return {ok: true};
  if (!response.ok) throw new Error('Джарвис ответил HTTP ' + response.status);
  return response.json();
}

async function browseOwnedList(state) {
  const owned = [];
  for (const [key, record] of Object.entries(state.tabs)) {
    if (key === BROWSE_LEGACY_KEY) continue;
    if (await browseOwned(state, key)) owned.push({tab: key, id: record.tabId, name: record.name || ''});
  }
  return owned;
}

async function browseTick() {
  if (browseBusy) return;
  browseBusy = true;
  let schedule = true;
  try {
    const config = await chrome.storage.local.get(['server', 'token', 'enabled']);
    if (!config.enabled || !config.server || !config.token) { schedule = false; return; }
    const state = await browseLoad();
    const response = await browsePost(config, 'poll', {
      session: state.session, capabilities: ['browse', 'browse-tabs'],
      version: chrome.runtime.getManifest().version, owned: await browseOwnedList(state)
    });
    if (!response.job) {
      const running = typeof response.running === 'number' ? response.running > 0 : response.status === 'running';
      if (!running) await browseDetach();
      const label = running ? 'Выполняю задание на сайте…' : {waiting: 'Жду ответ в Telegram.',
        completed: 'Задание по сайту выполнено.', stopped: 'Просмотр сайта остановлен.',
        interrupted: 'Просмотр сайта прерван.'}[response.status] || 'Вкладки сайтов свободны.';
      await chrome.storage.local.set({browseStatus: label});
      return;
    }
    await chrome.storage.local.set({browseStatus: 'Выполняю задание на сайте…'});
    let result;
    try { result = await browseAction(response.job); }
    catch (error) { result = {ok: false, error: error.message || 'Не удалось выполнить действие.'}; }
    const current = await chrome.storage.local.get(['server', 'token', 'enabled']);
    if (!current.enabled || current.server !== config.server || current.token !== config.token) return;
    await browsePost(config, 'result', {session: state.session, id: response.job.id, result});
  } catch (error) {
    try { await chrome.storage.local.set({browseStatus: error.message || 'Нет связи с Джарвисом.'}); } catch (_) {}
  } finally {
    browseBusy = false;
    if (schedule) setTimeout(browseTick, 1500);
  }
}

function browseKick() { setTimeout(browseTick, 200); }

chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === 'jarvis-wb') browseTick(); });
chrome.debugger.onDetach.addListener(async source => {
  if (source.tabId) browseAttached.delete(source.tabId);
  const state = (await chrome.storage.session.get('browse')).browse;
  if (state && state.tabs && Object.values(state.tabs).some(record => record.tabId === source.tabId)) {
    try { await chrome.storage.local.set({browseStatus: 'Управление вкладкой отключено. Проверка сайта остановлена на этом шаге.'}); } catch (_) {}
  }
});
