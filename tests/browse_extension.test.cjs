const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const code = fs.readFileSync('windows/wb-extension/browse.js', 'utf8');

function fixture() {
  const local = {}, session = {};
  const tabs = new Map();
  let nextId = 7;
  const commands = [], creates = [], updates = [], removed = [], detached = [], groups = [], visible = [];
  let fileHit = false, editable = true, rawShotFails = 0, attachFails = false;
  const storage = values => ({
    get: async keys => Object.fromEntries((Array.isArray(keys) ? keys : [keys]).filter(k => k in values).map(k => [k, structuredClone(values[k])])),
    set: async value => Object.assign(values, structuredClone(value)),
    remove: async key => { delete values[key]; }
  });
  const listener = {addListener() {}, removeListener() {}};
  const addTab = (props = {}) => {
    const tab = {id: nextId++, url: 'about:blank', status: 'complete', active: false, windowId: 1, title: '', audible: false, ...props};
    tabs.set(tab.id, tab);
    return tab;
  };
  const user = addTab({url: 'https://lecture.example/watch?token=SECRET&v=1', title: 'Лекция', active: true, audible: true});
  const context = vm.createContext({
    URL, URLSearchParams, Date, Number, Uint8Array, String, Promise, Math, crypto: require('node:crypto').webcrypto, btoa,
    fetch: async () => ({blob: async () => ({})}),
    setTimeout: (fn) => { queueMicrotask(fn); return 0; }, clearTimeout() {},
    createImageBitmap: async () => ({close() {}, width: 800, height: 600}),
    OffscreenCanvas: class { getContext() { return {drawImage() {}}; } async convertToBlob() { return {arrayBuffer: async () => new Uint8Array([255, 216, 1]).buffer}; } },
    chrome: {
      storage: {local: storage(local), session: storage(session)},
      tabs: {
        create: async opts => { creates.push(opts); return addTab({url: opts.url, active: opts.active !== false}); },
        update: async (id, opts) => {
          updates.push({id, ...opts});
          const tab = tabs.get(id);
          if (!tab) throw new Error('no tab');
          if (opts.url) tab.url = opts.url;
          if (opts.active) { for (const other of tabs.values()) if (other.windowId === tab.windowId) other.active = false; tab.active = true; }
          return tab;
        },
        get: async id => { if (!tabs.has(id)) throw new Error('no tab'); return tabs.get(id); },
        query: async q => [...tabs.values()].filter(t => !('active' in q) || t.active === q.active).filter(t => !q.windowId || t.windowId === q.windowId),
        remove: async id => { removed.push(id); tabs.delete(id); },
        group: async () => 5,
        captureVisibleTab: async (windowId) => { visible.push(windowId); return 'data:image/jpeg;base64,/9gB'; },
        onCreated: listener
      },
      tabGroups: {update: async (id, opts) => { groups.push({id, ...opts}); }},
      debugger: {
        attach: async ({tabId}) => { if (attachFails) throw new Error('Cannot attach'); },
        detach: async ({tabId}) => { detached.push(tabId); },
        onDetach: listener,
        getTargets: async () => [{tabId: 8, attached: true}],
        sendCommand: async ({tabId}, name, args) => {
          commands.push({tabId, name, args});
          if (name === 'Page.captureScreenshot') {
            if (rawShotFails > 0) { rawShotFails--; throw new Error('Chrome не отдал снимок вкладки: она в фоне.'); }
            return {data: '/9gB'};
          }
          if (name !== 'Runtime.evaluate') return {};
          const expr = args.expression || '';
          if (expr.includes('input[type="file"]')) return {result: {value: fileHit}};
          if (expr.includes('activeElement')) return {result: {value: editable}};
          if (expr.includes('innerWidth')) return {result: {value: {href: tabs.get(tabId).url, title: 'Контур', width: 800, height: 600, playing: false}}};
          if (expr.includes('querySelectorAll')) return {result: {value: true}};
          return {result: {value: tabs.get(tabId).url}};
        }
      },
      alarms: {onAlarm: listener}
    }
  });
  vm.runInContext(code, context);
  const act = (action, extra = {}, id = '1') => vm.runInContext(
    'browseAction(' + JSON.stringify({id, expires: Date.now() / 1000 + 30, action, ...extra}) + ')', context);
  return {commands, creates, updates, removed, detached, groups, visible, tabs, user, session, act, addTab,
    file: value => { fileHit = value; }, edit: value => { editable = value; },
    failShots: n => { rawShotFails = n; }, failAttach: value => { attachFails = value; },
    url: value => vm.runInContext('browsePublicUrl(' + JSON.stringify(value) + ')', context)};
}

const open = (f, key, url, extra = {}) => f.act({action: 'open', url}, {tab: key, name: 'Джарвис-1 · ' + key, foreground: false, ...extra});

test('each task gets its own background tab and the first one is not navigated', async () => {
  const f = fixture();
  const first = await open(f, 'aaa', 'https://kontur.ru/');
  assert.equal(first.ok, true);
  assert.equal(first.width, 800);
  const second = await open(f, 'bbb', 'https://other.example/');
  assert.equal(second.ok, true);
  assert.equal(f.creates.length, 2);
  assert.ok(f.creates.every(opts => opts.active === false));
  assert.notEqual(f.session.browse.tabs.aaa.tabId, f.session.browse.tabs.bbb.tabId);
  await open(f, 'aaa', 'https://kontur.ru/price');
  assert.equal(f.creates.length, 2);
  const nav = f.updates.filter(update => update.url);
  assert.deepEqual(nav.map(update => update.id), [f.session.browse.tabs.aaa.tabId]);
  assert.equal(f.user.url.startsWith('https://lecture.example/'), true);
  assert.ok(!f.updates.some(update => update.id === f.user.id));
  assert.ok(!f.removed.includes(f.user.id));
  assert.ok(f.groups.length >= 2);
  assert.equal(f.groups[0].title, 'Джарвис-1 · aaa');
});

test('foreground flag opens the tab in front and an old server falls back to the shared key', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/', {foreground: true});
  assert.equal(f.creates[0].active, true);
  const old = fixture();
  await old.act({action: 'open', url: 'https://kontur.ru/'});
  assert.equal(old.creates[0].active, true);
  assert.ok(old.session.browse.tabs.default);
  await old.act({action: 'open', url: 'https://kontur.ru/price'});
  assert.equal(old.creates.length, 1);
});

test('actions never activate the task tab or touch the user tab', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  const tabId = f.session.browse.tabs.aaa.tabId;
  f.commands.length = 0;
  f.updates.length = 0;
  await f.act({action: 'click', x: 12, y: 20}, {tab: 'aaa'});
  await f.act({action: 'scroll', delta: 400}, {tab: 'aaa'});
  await f.act({action: 'key', key: 'Enter'}, {tab: 'aaa'});
  assert.ok(f.commands.every(command => command.tabId === tabId));
  assert.equal(f.updates.length, 0);
  assert.equal(f.tabs.get(f.user.id).active, true);
});

test('unknown task tab is refused and never falls back to another tab', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  const result = await f.act({action: 'click', x: 1, y: 1}, {tab: 'zzz'});
  assert.equal(result.retry, true);
  assert.match(result.error, /Вкладка закрыта/);
  const shot = await f.act({action: 'capture'}, {tab: 'zzz'});
  assert.equal(shot.ok, false);
  const closed = await f.act({action: 'close'}, {tab: 'zzz'});
  assert.equal(closed.ok, false);
  assert.ok(!f.removed.length);
});

test('screenshot drops secrets from the page address', async () => {
  const f = fixture();
  const shot = await open(f, 'aaa', 'https://kontur.ru/price?token=SECRET&q=1');
  assert.equal(shot.url, 'https://kontur.ru/price?q=1');
  assert.equal(shot.tab_id, f.session.browse.tabs.aaa.tabId);
  assert.equal(shot.playing, false);
  assert.equal(await f.url('https://user:secret@kontur.ru/a?token=SECRET'), 'https://kontur.ru/a');
});

test('javascript and password-in-url are rejected before navigation', async () => {
  const f = fixture();
  await assert.rejects(open(f, 'aaa', 'javascript:alert(1)'), /http/);
  await assert.rejects(open(f, 'aaa', 'https://user:pw@kontur.ru/'), /парол/);
  assert.equal(f.creates.length, 0);
});

test('click, type into a password field and scroll stay in the same tab', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  await f.act({action: 'click', x: 12, y: 20}, {tab: 'aaa'});
  assert.ok(f.commands.some(command => command.name === 'Input.dispatchMouseEvent'));
  f.edit(true);
  await f.act({action: 'type', text: 'p@ss-secret'}, {tab: 'aaa'});
  assert.equal(f.commands.find(command => command.name === 'Input.insertText').args.text, 'p@ss-secret');
  await f.act({action: 'key', key: 'Enter'}, {tab: 'aaa'});
  assert.ok(f.commands.some(command => command.name === 'Input.dispatchKeyEvent' && command.args.key === 'Enter'));
  await f.act({action: 'scroll', delta: 400}, {tab: 'aaa'});
  assert.equal(f.creates.length, 1);
});

test('file input and a missing field do not type or click', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  const before = f.commands.length;
  f.file(true);
  const blocked = await f.act({action: 'click', x: 10, y: 10}, {tab: 'aaa'});
  assert.equal(blocked.retry, true);
  assert.equal(f.commands.length, before + 2);
  assert.ok(!f.commands.slice(before).some(command => command.name === 'Input.dispatchMouseEvent'));
  f.file(false);
  f.edit(false);
  const typed = await f.act({action: 'type', text: 'secret'}, {tab: 'aaa'});
  assert.equal(typed.retry, true);
  assert.ok(!f.commands.some(command => command.name === 'Input.insertText'));
});

test('closed tab asks to open the address again', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  f.tabs.delete(f.session.browse.tabs.aaa.tabId);
  const result = await f.act({action: 'click', x: 1, y: 1}, {tab: 'aaa'});
  assert.equal(result.retry, true);
  assert.match(result.error, /Вкладка закрыта/);
  assert.equal(f.session.browse.tabs.aaa, undefined);
  await open(f, 'aaa', 'https://kontur.ru/again');
  assert.equal(f.creates.length, 2);
});

test('tab list shows own tabs, hides the user tabs unless asked and strips secrets', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  const own = await f.act({action: 'tabs'}, {others: false});
  assert.equal(own.ok, true);
  assert.deepEqual(Array.from(own.tabs, row => row.tab), ['aaa']);
  assert.equal(own.hidden, 1);
  assert.equal(own.tabs[0].own, true);
  const all = await f.act({action: 'tabs'}, {others: true});
  const lecture = all.tabs.find(row => row.tab === 'chrome:' + f.user.id);
  assert.equal(lecture.own, false);
  assert.equal(lecture.audible, true);
  assert.equal(lecture.title, 'Лекция');
  assert.equal(lecture.url, 'https://lecture.example/watch?v=1');
  assert.ok(!JSON.stringify(all).includes('SECRET'));
  assert.equal(all.tabs.find(row => row.tab === 'aaa').name, 'Джарвис-1 · aaa');
});

test('own tab screenshot does not navigate and falls back to a brief activation only when allowed', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  const own = f.session.browse.tabs.aaa.tabId;
  f.updates.length = 0;
  const plain = await f.act({action: 'capture'}, {tab: 'aaa', activate: true});
  assert.equal(plain.ok, true);
  assert.equal(plain.via, 'debugger');
  assert.equal(f.updates.length, 0);
  f.failShots(1);
  const shown = await f.act({action: 'capture'}, {tab: 'aaa', activate: true});
  assert.equal(shown.via, 'activated');
  assert.deepEqual(f.updates.map(update => update.id), [own, f.user.id]);
  assert.equal(f.tabs.get(f.user.id).active, true);
  f.updates.length = 0;
  f.failShots(5);
  await assert.rejects(f.act({action: 'capture'}, {tab: 'aaa', activate: false}), /фон/);
  assert.equal(f.updates.length, 0);
});

test('foreign tab screenshot needs the explicit flag, never navigates or activates', async () => {
  const f = fixture();
  const target = 'chrome:' + f.user.id;
  const denied = await f.act({action: 'capture'}, {tab: target});
  assert.equal(denied.ok, false);
  assert.equal(f.visible.length, 0);
  const visible = await f.act({action: 'capture'}, {tab: target, others: true});
  assert.equal(visible.ok, true);
  assert.equal(visible.via, 'visible');
  assert.equal(visible.url, 'https://lecture.example/watch?v=1');
  assert.equal(f.commands.length, 0);
  const hidden = f.addTab({url: 'https://other.example/', title: 'Фон'});
  f.failShots(1);
  const failed = await f.act({action: 'capture'}, {tab: 'chrome:' + hidden.id, others: true, activate: true});
  assert.equal(failed.ok, false);
  assert.match(failed.error, /фон/);
  assert.equal(f.updates.length, 0);
  assert.ok(f.detached.includes(hidden.id));
  const viaDebugger = await f.act({action: 'capture'}, {tab: 'chrome:' + hidden.id, others: true});
  assert.equal(viaDebugger.via, 'debugger');
  assert.equal(f.updates.length, 0);
  assert.equal(f.tabs.get(f.user.id).url.startsWith('https://lecture'), true);
});

test('own and internal tabs are not reachable through the foreign path', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  const own = f.session.browse.tabs.aaa.tabId;
  const viaForeign = await f.act({action: 'capture'}, {tab: 'chrome:' + own, others: true});
  assert.equal(viaForeign.ok, false);
  const internal = f.addTab({url: 'chrome://settings/'});
  const refused = await f.act({action: 'capture'}, {tab: 'chrome:' + internal.id, others: true});
  assert.equal(refused.ok, false);
  f.failAttach(true);
  const plain = f.addTab({url: 'https://x.example/'});
  const noAttach = await f.act({action: 'capture'}, {tab: 'chrome:' + plain.id, others: true});
  assert.equal(noAttach.ok, false);
  assert.ok(!f.commands.some(command => command.tabId === internal.id));
});

test('close removes only a task tab', async () => {
  const f = fixture();
  await open(f, 'aaa', 'https://kontur.ru/');
  const own = f.session.browse.tabs.aaa.tabId;
  assert.equal((await f.act({action: 'close'}, {tab: 'aaa'})).ok, true);
  assert.deepEqual(f.removed, [own]);
  assert.equal(f.session.browse.tabs.aaa, undefined);
  assert.ok(f.tabs.has(f.user.id));
});

test('the tab of an older extension is adopted as its own and the user tab stays hidden', async () => {
  const f = fixture();
  const legacy = f.addTab({url: 'https://kontur.ru/'});
  f.session.browse = {session: 'abc-123-session-xyz-456', tabId: legacy.id};
  const state = await f.act({action: 'tabs'}, {others: false});
  assert.deepEqual(Array.from(state.tabs, row => row.tab), ['default']);
  assert.equal(state.hidden, 1);
  assert.equal(f.user.url.startsWith('https://lecture.example/'), true);
});
