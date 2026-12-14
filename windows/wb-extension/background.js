// Marketplace commands remain read-only; Moodle is separately opt-in.
importScripts("moodle.js", "browse.js");
const URLS = {
  orders: 'https://www.wildberries.ru/lk/myorders/archive',
  delivery: 'https://www.wildberries.ru/lk/myorders/delivery',
  status: 'https://www.wildberries.ru/lk/myorders/delivery'
};
let running = false;
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

async function post(config, route, body) {
  const response = await fetch(config.server + '/api/market/pc/' + route, {
    method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + config.token },
    body: JSON.stringify(body), signal: AbortSignal.timeout(12000)
  });
  if (response.status === 401) throw new Error('Ключ отключён. Создайте новый ключ в настройках Джарвиса.');
  if (response.status === 409 && route === 'result') return { ok: true };
  if (!response.ok) throw new Error('Джарвис ответил HTTP ' + response.status);
  return response.json();
}

// Serialized into the page by Chrome. Read only; no cookies or localStorage.
function readPage(key, selectedFields = [], includeDetails = false) {
  const url = new URL(location.href);
  const text = (document.body?.innerText || '').slice(0, 16000).toLowerCase();
  const state = window.__jarvisWbRead;
  const diagnostic = { path: url.pathname.replace(/\d{6,}|[a-f0-9]{16,}/gi, ':id'),
    readyState: document.readyState, captureLoaded: !!state,
    hooks: typeof state?.hooksActive === 'function' ? state.hooksActive() : null,
    orders: state?.orders?.rows?.length ?? null, delivery: state?.delivery?.rows?.length ?? null,
    network: state?.debug || null };
  // Resource Timing also sees completed requests that bypassed our fetch/XHR
  // wrappers. It exposes no request headers or response bodies.
  diagnostic.resources = typeof performance !== 'undefined' ? performance.getEntriesByType('resource')
    .filter(entry => ['fetch', 'xmlhttprequest'].includes(entry.initiatorType))
    .map(entry => {
      try {
        const u = new URL(entry.name);
        if (!(u.hostname === 'wildberries.ru' || u.hostname.endsWith('.wildberries.ru')
              || u.hostname === 'wb.ru' || u.hostname.endsWith('.wb.ru'))
            || !/\/api\/|\/webapi\/|\/lk\/|delivery|purchases|myorders/.test(u.pathname)) return null;
        return { host: u.hostname, path: u.pathname.split('/').map(part =>
          /^[a-z][a-z-]{0,36}$/.test(part) || /^v\d{1,2}$/.test(part) ? part : part ? ':id' : '').join('/'),
          transport: entry.initiatorType, status: Number(entry.responseStatus) || 0 };
      } catch (_) { return null; }
    }).filter(Boolean).slice(-24) : [];
  if (url.hostname !== 'www.wildberries.ru' || /\/security\/login|\/signin/.test(url.pathname)
      || /введите номер телефона|войти по номеру телефона|введите код из|введите пароль/.test(text)
      || [...document.querySelectorAll('input[type="tel"], input[autocomplete="one-time-code"]')]
        .some(input => input.getClientRects().length > 0)) {
    return { ok: false, code: 'login', diagnostic: { ...diagnostic, stage: 'login_page' } };
  }
  if (/проверяем браузер|доступ ограничен|подтвердите, что вы|нет соединения|captcha/.test(text)) {
    return { ok: false, code: 'blocked', diagnostic: { ...diagnostic, stage: 'browser_check' } };
  }
  if (url.pathname.replace(/\/$/, '') !== (key === 'orders' ? '/lk/myorders/archive' : '/lk/myorders/delivery')) {
    return { ok: false, code: 'unreadable', diagnostic: { ...diagnostic, stage: 'wrong_section' } };
  }
  const found = state?.[key];
  // A heading alone is not proof that the account's list was loaded.
  if (found && Date.now() - found.at < 60000) {
    const helper = window.JarvisWbFields;
    let extraBudget = 12000;
    let detailsTruncated = false;
    const detailsList = [];
    const pageData = window.JarvisWbPage?.read(found.rows.map(row => row.id), found.rows.map(row => row.article).filter(Boolean))
      || { products: [], amount_due_labels: [], diagnostic: { readerMissing: true } };
    diagnostic.page = pageData.diagnostic;
    const rows = found.rows.map(source => {
      const { details: originalDetails, office_id, ...row } = source;
      const details = { ...(originalDetails || {}) };
      let imageUrl = '';
      if (!row.article) {
        const linked = pageData.products.filter(product => product.rids.includes(row.id));
        if (linked.length === 1) row.article = linked[0].article;
      }
      const pageProduct = pageData.products.find(product => product.article === row.article);
      if (pageProduct) {
        if (!row.name) row.name = pageProduct.name;
        imageUrl = pageProduct.image_url;
      }
      if (row.article && !window.JarvisWbPage) {
        // Only a link to this position's known article may supply its title.
        for (const link of document.querySelectorAll('a[href*="/catalog/"]')) {
          let article;
          try { article = /^\/catalog\/(\d+)\/detail\.aspx/.exec(new URL(link.href, location.href).pathname)?.[1]; } catch (_) { continue; }
          if (article !== row.article) continue;
          const label = link.getAttribute('title') || link.getAttribute('aria-label')
            || link.querySelector('[class*="good-name"], [class*="product-name"], [class*="goods-name"], [class*="title"]')?.textContent
            || link.querySelector('img[alt]')?.getAttribute('alt') || link.innerText;
          const name = (label || '').replace(/\s+/g, ' ').trim();
          if (!row.name && name.length > 2 && !/^(подробнее|открыть|перейти|фото|изображение|\d+[\s₽руб.]*)$/i.test(name)) row.name = name.slice(0, 160);
          const image = link.querySelector('img');
          imageUrl = image?.currentSrc || image?.src || imageUrl;
          if (row.name) break;
        }
      }
      const paymentLabels = pageData.amount_due_labels;
      details.page = { article: row.article || null, name: row.name || null,
        image_url: imageUrl || null, binding: row.article ? 'matched_article_or_rid' : 'status_only',
        amount_due_labels: [...new Set(paymentLabels)], payment_captions: pageData.payment_captions || [] }; // page labels, not per-item or a computed total
      if (imageUrl) row.image_url = imageUrl;
      const safeDetails = helper ? helper.sanitize(details) : {};
      detailsList.push(safeDetails);
      const requestedFields = includeDetails && !selectedFields.length && helper
        ? helper.inventory([safeDetails]).filter(field => !field.types.some(type => type === 'object' || type === 'array')).map(field => field.path)
        : selectedFields;
      const extras = includeDetails && helper ? helper.select(safeDetails, requestedFields) : [];
      row.extra_fields = [];
      for (const field of extras) {
        if (row.extra_fields.length >= 100 || extraBudget < field.path.length + field.value.length) { detailsTruncated = true; break; }
        row.extra_fields.push(field);
        extraBudget -= field.path.length + field.value.length;
      }
      return row;
    });
    const boundArticles = new Set(rows.map(row => row.article).filter(Boolean));
    const unmatchedProducts = pageData.products.filter(product => !boundArticles.has(product.article));
    for (const product of unmatchedProducts) detailsList.push({ page: { article: product.article,
      name: product.name || null, image_url: product.image_url || null, binding: 'unmatched_page_product',
      scope: product.scope, amount_due_labels: pageData.amount_due_labels,
      payment_captions: pageData.payment_captions || [] } });
    if (typeof state.unmatchedItemDetails === 'function') detailsList.push(...state.unmatchedItemDetails());
    diagnostic.rowsWithName = rows.filter(row => row.name).length;
    diagnostic.rowsWithArticle = rows.filter(row => row.article).length;
    return { ok: true, cabinet: true, url: location.origin + location.pathname,
      rows, empty: found.empty, truncated: found.truncated, details_truncated: detailsTruncated,
      fieldCatalog: helper ? helper.inventory(detailsList) : [],
      page_products: unmatchedProducts.filter(product => product.scope === 'delivery_section').slice(0, 40)
        .map(({ article, name, image_url }) => ({ article, name, image_url })),
      page_amount_due_labels: pageData.amount_due_labels,
      diagnostic: { ...diagnostic, stage: 'list_read' } };
  }
  return { ok: false, code: 'unreadable', diagnostic: { ...diagnostic, stage: state ? 'waiting_for_list' : 'capture_missing' } };
}

async function readWb(section, foreground = false, includeDetails = false) {
  if (!Object.prototype.hasOwnProperty.call(URLS, section)) return { ok: false, code: 'browser' };
  let tabId;
  let stage = 'open_tab';
  let tabStatus = 'unknown';
  let attempt = 0;
  const started = Date.now();
  const finish = result => ({ ...result, diagnostic: { ...(result.diagnostic || {}),
    version: chrome.runtime.getManifest().version, section, tabStatus,
    attempts: attempt, elapsedMs: Date.now() - started,
    stage: result.diagnostic?.stage || stage } });
  try {
    // One extension-owned tab per shop, even if it left the orders page.
    tabId = await shopTab('wbTab', URLS[section], foreground);
    const key = section === 'orders' ? 'orders' : 'delivery';
    const settings = await chrome.storage.local.get(['selectedFields']);
    const selectedFields = Array.isArray(settings.selectedFields) ? settings.selectedFields.filter(value => typeof value === 'string').slice(0, 600) : [];
    let result = { ok: false, code: 'unreadable' };
    let firstRead = 0;
    for (attempt = 1; attempt <= 30; attempt++) {
      await pause(1000);
      stage = 'read_tab';
      const tab = await chrome.tabs.get(tabId);
      tabStatus = tab.status || 'unknown';
      if (!tab.url?.startsWith('https://www.wildberries.ru/')) {
        if (tab.status !== 'complete') continue;
        return finish({ ok: false, code: 'login' });
      }
      stage = 'snapshot';
      let snapshots;
      try {
        snapshots = await chrome.scripting.executeScript({
          target: { tabId }, world: 'MAIN', func: readPage, args: [key, selectedFields, includeDetails]
        });
      } catch (_) {
        // The document can change during navigation. Retry without losing the
        // last readable snapshot or silently replacing it with "browser".
        result = { ...result, diagnostic: { ...(result.diagnostic || {}), stage: 'snapshot_unavailable' } };
        continue;
      }
      result = snapshots[0]?.result || result;
      if (result.code === 'login') return finish(result);
      if (result.ok) {
        if (!firstRead) firstRead = attempt;
        // Metadata/card responses and visible titles can arrive after statuses.
        if (section === 'status' || result.empty || (result.rows?.every(row => row.name) && attempt - firstRead >= 2) || attempt - firstRead >= 10) return finish(result);
      }
      // Keep waiting through the site's browser check instead of calling it expired.
    }
    return finish(result);
  } catch (error) {
    return finish({ ok: false, code: 'browser', diagnostic: { stage,
      errorType: ['Error', 'TypeError', 'SyntaxError'].includes(error.name) ? error.name : 'BrowserError' } });
  }
}

async function readOzonPage(key, selectedFields = [], includeDetails = false, detailOffset = 0) {
  const url = new URL(location.href), text = (document.body?.innerText || '').slice(0, 16000).toLowerCase();
  const state = window.__jarvisOzonRead;
  const diagnostic = { shop: 'ozon', path: url.pathname, readyState: document.readyState,
    captureLoaded: !!state, hooks: state?.hooksActive?.() || null, network: state?.debug || null };
  const fail = (code, stage) => ({ ok: false, code, diagnostic: { ...diagnostic, stage } });
  if (url.origin !== 'https://www.ozon.ru' || /ozonid|\/login|\/auth/.test(url.pathname)
      || /войдите,? чтобы (?:увидеть|посмотреть)|введите (?:номер телефона|код из смс)/.test(text)
      || [...document.querySelectorAll('input[type="tel"],input[autocomplete="one-time-code"]')].some(input => input.getClientRects().length)) return fail('login', 'login_page');
  if (/доступ ограничен|подтвердите, что вы|проверяем браузер|captcha|access denied/.test(text)) return fail('blocked', 'browser_check');
  if (url.pathname.replace(/\/$/, '') !== '/my/orderlist' || (url.searchParams.get('selectedTab') === 'archive') !== (key === 'orders')) return fail('unreadable', 'wrong_section');
  if (!state) return fail('unreadable', 'capture_missing');
  state.scan();
  if (key !== 'status' && state.list) await state.enrich(detailOffset);
  const result = state.read(key, selectedFields, includeDetails);
  if (!result) return fail('unreadable', 'waiting_for_list');
  diagnostic.rowsWithName = result.rows.filter(row => row.name).length;
  diagnostic.rowsWithPrice = result.rows.filter(row => row.price).length;
  diagnostic.verifiedPositions = result.rows.filter(row => row.id.startsWith('ozon:')).length;
  diagnostic.nextDetailOffset = state.debug.nextDetailOffset;
  return { ...result, ok: true, cabinet: true, url: url.origin + url.pathname + (key === 'orders' ? '?selectedTab=archive' : ''),
    diagnostic: { ...diagnostic, stage: 'list_read' } };
}

async function readOzon(section, foreground = false, includeDetails = false) {
  if (!Object.prototype.hasOwnProperty.call(URLS, section)) return { ok: false, code: 'browser' };
  const url = 'https://www.ozon.ru/my/orderlist' + (section === 'orders' ? '?selectedTab=archive' : '');
  const started = Date.now();
  let attempt = 0;
  const finish = result => ({ ...result, diagnostic: { ...(result.diagnostic || {}), shop: 'ozon', section,
    version: chrome.runtime.getManifest().version, attempts: attempt, elapsedMs: Date.now() - started } });
  try {
    const tabId = await shopTab('ozonTab', url, foreground);
    const config = await chrome.storage.local.get(['ozonSelectedFields', 'ozonDetailOffsets']);
    const selected = Array.isArray(config.ozonSelectedFields) ? config.ozonSelectedFields.filter(value => typeof value === 'string').slice(0, 600) : [];
    let result = { ok: false, code: 'unreadable', diagnostic: { stage: 'waiting_for_list' } };
    for (attempt = 1; attempt <= 30; attempt++) {
      await pause(1000);
      const tab = await chrome.tabs.get(tabId);
      if (!tab.url?.startsWith('https://www.ozon.ru/')) { if (tab.status !== 'complete') continue; return finish({ ok: false, code: 'login' }); }
      try {
        const snapshot = await chrome.scripting.executeScript({ target: { tabId }, world: 'MAIN', func: readOzonPage,
          args: [section, selected, includeDetails, config.ozonDetailOffsets?.[section] || 0] });
        result = snapshot[0]?.result || result;
        if (Number.isInteger(result.diagnostic?.nextDetailOffset)) await chrome.storage.local.set({
          ozonDetailOffsets: { ...(config.ozonDetailOffsets || {}), [section]: result.diagnostic.nextDetailOffset } });
      } catch (_) { continue; }
      if (result.ok || result.code === 'login') return finish(result);
    }
    return finish(result);
  } catch (_) { return finish({ ok: false, code: 'browser', diagnostic: { stage: 'browser_error' } }); }
}

// Cabinet tab ids survive service-worker and extension reloads (unlike session).
const SHOP_TAB_URLS = {
  wbTab: ['https://www.wildberries.ru/lk/myorders/*'],
  ozonTab: ['https://www.ozon.ru/my/orderlist*', 'https://www.ozon.ru/my/orderdetails*']
};

async function loadShopTabId(storageKey) {
  const local = await chrome.storage.local.get(storageKey);
  if (Number.isInteger(local[storageKey])) return local[storageKey];
  // One-shot migrate from the older session-only store.
  try {
    const previous = await chrome.storage.session.get(storageKey);
    if (Number.isInteger(previous[storageKey])) {
      await chrome.storage.local.set({ [storageKey]: previous[storageKey] });
      return previous[storageKey];
    }
  } catch (_) { /* session may be unavailable */ }
  return undefined;
}

async function reclaimShopTab(storageKey) {
  const patterns = SHOP_TAB_URLS[storageKey];
  if (!patterns) return undefined;
  try {
    const tabs = await chrome.tabs.query({ url: patterns });
    const id = tabs.find(tab => Number.isInteger(tab.id))?.id;
    if (Number.isInteger(id)) await chrome.storage.local.set({ [storageKey]: id });
    return id;
  } catch (_) { return undefined; }
}

async function focusShopTab(tabId, url, foreground) {
  const tab = await chrome.tabs.get(tabId);
  const current = (tab.url || '').split('#')[0];
  if (current !== url) {
    await chrome.tabs.update(tabId, { url, ...(foreground ? { active: true } : {}) });
    return tabId;
  }
  if (foreground) {
    try { await chrome.tabs.update(tabId, { active: true }); } catch (_) { /* keep background */ }
  }
  // Fresh snapshot for the same section; failure must not open another tab.
  try { await chrome.tabs.reload(tabId); } catch (_) { /* same tab still usable */ }
  return tabId;
}

async function shopTab(storageKey, url, foreground) {
  let saved = await loadShopTabId(storageKey);
  if (!Number.isInteger(saved)) saved = await reclaimShopTab(storageKey);
  if (Number.isInteger(saved)) {
    try {
      await focusShopTab(saved, url, foreground);
      await chrome.storage.local.set({ [storageKey]: saved });
      return saved;
    } catch (_) {
      // Tab was closed (or id invalidated after a browser restart).
      try { await chrome.storage.local.remove(storageKey); } catch (_) {}
    }
  }
  const tab = await chrome.tabs.create({ url, active: !!foreground });
  await chrome.storage.local.set({ [storageKey]: tab.id });
  return tab.id;
}

chrome.tabs.onRemoved.addListener(tabId => {
  chrome.storage.local.get(['wbTab', 'ozonTab']).then(stored => {
    const keys = [];
    if (stored.wbTab === tabId) keys.push('wbTab');
    if (stored.ozonTab === tabId) keys.push('ozonTab');
    if (keys.length) chrome.storage.local.remove(keys);
  }).catch(() => {});
});

const readShop = (shop, ...args) => shop === 'wb' ? readWb(...args) : shop === 'ozon' ? readOzon(...args) : Promise.resolve({ ok: false, code: 'browser' });

async function recordRead(result, trigger, shop = 'wb') {
  if (Array.isArray(result.fieldCatalog)) await chrome.storage.local.set(shop === 'ozon'
    ? { ozonFieldCatalog: result.fieldCatalog, ozonFieldCatalogAt: Date.now() }
    : { fieldCatalog: result.fieldCatalog, fieldCatalogAt: Date.now() });
  // Deliberately omit rows, text, credentials, server URL and arbitrary errors.
  const report = { at: new Date().toISOString(), trigger, shop, ok: result.ok === true,
    code: result.code || '', ...(result.diagnostic || {}) };
  const key = shop === 'ozon' ? 'ozonReadLogs' : 'readLogs';
  const logs = await chrome.storage.local.get([key]);
  await chrome.storage.local.set({ [key]: [...(logs[key] || []).slice(-5), report],
    [shop === 'ozon' ? 'ozonLastRead' : 'lastRead']: Date.now(),
    [shop === 'ozon' ? 'ozonReadOk' : 'readOk']: result.ok === true,
    [shop === 'ozon' ? 'ozonReadCode' : 'readCode']: result.code || '' });
  console.info('Jarvis marketplace diagnostic', report);
}

async function diagnose(shop = 'wb') {
  if (running) return { ok: false, error: 'Чтение кабинета уже идёт. Дождитесь результата.' };
  running = true;
  try {
    const result = await readShop(shop, 'delivery', true);
    await recordRead(result, 'manual', shop);
    return { ok: true };
  } finally { running = false; }
}

async function tick() {
  if (running) return;
  running = true;
  try {
    const config = await chrome.storage.local.get(['server', 'token', 'enabled', 'pending']);
    if (!config.enabled || !config.server || !config.token) return;
    // A worker may be stopped after reading but before upload: retry that one
    // result, never persist it beyond the next successful delivery.
    if (config.pending) {
      await post(config, 'result', config.pending);
      await chrome.storage.local.remove('pending');
    }
    const response = await post(config, 'poll', { capabilities: ['wb', 'ozon'] });
    await chrome.storage.local.set({ lastPoll: Date.now(), error: '' });
    if (response.job) {
      const current = await chrome.storage.local.get(['server', 'token', 'enabled']);
      if (!current.enabled || current.server !== config.server || current.token !== config.token) return;
      const shop = response.job.shop || 'wb';
      const result = await readShop(shop, response.job.section, false, response.job.details === true);
      await recordRead(result, 'jarvis', shop);
      const after = await chrome.storage.local.get(['server', 'token', 'enabled']);
      if (!after.enabled || after.server !== config.server || after.token !== config.token) return;
      const { diagnostic, fieldCatalog, ...upload } = result;
      const pending = { id: response.job.id, result: upload };
      await chrome.storage.local.set({ pending });
      await post(config, 'result', pending);
      await chrome.storage.local.remove('pending');
    }
  } catch (error) {
    await chrome.storage.local.set({ error: error.message || 'Нет связи с Джарвисом.' });
  } finally {
    running = false;
  }
}

async function start() {
  await chrome.storage.local.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' });
  await chrome.alarms.create('jarvis-wb', { periodInMinutes: 0.5 });
  await tick();
  if (typeof browseKick === 'function') browseKick();
}
chrome.runtime.onInstalled.addListener(start);
chrome.runtime.onStartup.addListener(start);
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === 'jarvis-wb') tick(); });
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id || sender.tab) return;
  if (message?.type === 'poll') {
    tick().then(() => sendResponse({ ok: true }));
    return true;
  }
  if (message?.type === 'open-shop') {
    const shop = message.shop === 'ozon' ? 'ozon' : 'wb';
    const key = shop === 'ozon' ? 'ozonTab' : 'wbTab';
    const url = shop === 'ozon' ? 'https://www.ozon.ru/my/orderlist' : URLS.delivery;
    shopTab(key, url, true).then(id => sendResponse({ ok: true, tabId: id }))
      .catch(() => sendResponse({ ok: false }));
    return true;
  }
  if (message?.type === 'diagnose') {
    if (running) {
      sendResponse({ ok: false, error: 'Чтение кабинета уже идёт. Дождитесь результата.' });
      return false;
    }
    // Activating the WB tab closes the toolbar popup. Acknowledge now; the
    // check writes its result to storage without depending on that popup port.
    if (!['wb', 'ozon'].includes(message.shop || 'wb')) return false;
    diagnose(message.shop || 'wb').catch(() => chrome.storage.local.set({ error: 'Не удалось записать диагностику.' }));
    sendResponse({ ok: true, started: true });
    return false;
  }
});
