// Background service worker: opens store login tab, waits for verified sign-in,
// syncs session cookies / OAuth code back to firefly-receipt-scanner, and returns.

const STORE_CONFIG = {
  dm: {
    startUrl: 'https://account.dm.at/purchases',
    cookieDomain: 'dm.at',
    matchHost: 'account.dm.at',
    matchPath: /^\/purchases\/?$/,
  },
  action: {
    startUrl: 'https://www.action.com/de-at/mein-action',
    cookieDomain: 'action.com',
    matchHost: 'www.action.com',
    matchPath: /^\/de-at\/mein-action(?:\/|$)/,
  },
  obi: {
    startUrl: 'https://www.obi.at/heyobi/customer-center/orders/store',
    cookieDomain: 'obi.at',
    matchHost: 'www.obi.at',
    matchPath: /^\/heyobi\/customer-center\/orders\/store\/?$/,
  },
};

// Active login sessions keyed by login tabId -> { source, origin, scannerTabId, finishing, timer }
const activeFlows = new Map();

function notifyScanner(flow, message) {
  if (flow && flow.scannerTabId != null) {
    chrome.tabs.sendMessage(flow.scannerTabId, message).catch(() => {});
  }
}

function cleanupFlow(tabId) {
  const flow = activeFlows.get(tabId);
  if (!flow) return;
  if (flow.timer) clearInterval(flow.timer);
  activeFlows.delete(tabId);
}

async function finishAndReturn(tabId, flow) {
  cleanupFlow(tabId);
  try {
    await chrome.tabs.remove(tabId);
  } catch (_) {}
  try {
    await chrome.tabs.update(flow.scannerTabId, { active: true });
  } catch (_) {}
  notifyScanner(flow, { type: 'CONNECT_SUCCESS', source: flow.source });
}

async function handleLidlCallback(tabId, url) {
  const flow = activeFlows.get(tabId);
  if (!flow || flow.source !== 'lidl' || flow.finishing) return;
  if (!url || !url.startsWith('com.lidlplus.app://callback') || !url.includes('code=')) return;

  flow.finishing = true;
  try {
    const resp = await fetch(`${flow.origin}/connections/api/lidl/finish`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ callback_url: url }),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    await finishAndReturn(tabId, flow);
  } catch (err) {
    cleanupFlow(tabId);
    notifyScanner(flow, {
      type: 'CONNECT_ERROR',
      source: 'lidl',
      error: String(err.message || err),
    });
  }
}

async function probeStoreAuthenticated(tabId, source) {
  const [{ result }] = await chrome.scripting.executeScript({
    target: { tabId },
    world: 'MAIN',
    args: [source],
    func: async (src) => {
      try {
        if (src === 'dm') {
          if (location.origin !== 'https://account.dm.at' || !/^\/purchases\/?$/.test(location.pathname)) {
            return { ready: false };
          }
          if (!window.DmAuthenticationApi || !window.DmAuthenticationApi.authFetch) {
            return { ready: false };
          }
          let token = null;
          if (window.DmAuthenticationApi.getAccessToken) {
            try {
              const t = await window.DmAuthenticationApi.getAccessToken();
              if (typeof t === 'string' && t.trim()) token = t.trim();
            } catch (_) {}
          }
          // Intercept the exact Authorization header injected by DmAuthenticationApi.authFetch
          const origFetch = window.fetch;
          window.fetch = function(input, init) {
            try {
              const hdrs = (init && init.headers) || (input && input.headers);
              if (hdrs) {
                const authVal = typeof hdrs.get === 'function'
                  ? (hdrs.get('Authorization') || hdrs.get('authorization'))
                  : (hdrs.Authorization || hdrs.authorization);
                if (typeof authVal === 'string' && authVal.toLowerCase().startsWith('bearer ')) {
                  token = authVal.slice(7).trim();
                }
              }
            } catch (_) {}
            return origFetch.apply(this, arguments);
          };
          let r;
          try {
            r = await window.DmAuthenticationApi.authFetch(
              'https://purchasehistory-prod.services.dmtech.com/v1/purchasehistory?size=1',
              { headers: { Src: 'web' } }
            );
          } finally {
            window.fetch = origFetch;
          }
          if (!r.ok) return { ready: false };
          // Also capture localStorage + sessionStorage auth/OIDC entries for refresh
          const ls = [];
          for (const store of [localStorage, sessionStorage]) {
            try {
              for (let i = 0; i < store.length; i++) {
                const k = store.key(i);
                const v = store.getItem(k);
                if (k && v && /token|oidc|auth|dm/i.test(k + v)) {
                  ls.push({ name: k, value: v });
                }
              }
            } catch (_) {}
          }
          return { ready: true, dm_access_token: token || null, localStorage: ls };
        }

        if (src === 'action') {
          if (location.origin !== 'https://www.action.com' || !/^\/de-at\/mein-action(?:\/|$)/.test(location.pathname)) {
            return { ready: false };
          }
          const body = {
            operationName: 'ReceiptList',
            query: 'query ReceiptList($limit:Int){receiptList(limit:$limit){receipts{id}}}',
            variables: { limit: 1 },
            extensions: { headers: { 'Accept-Language': 'de-AT' } },
          };
          const r = await fetch('/api/graphql', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Content-Type': 'application/json',
              'Accept-Language': 'de-AT',
              'apollographql-client-name': 'web',
              'x-apollo-operation-name': 'ReceiptList',
            },
            body: JSON.stringify(body),
          });
          if (!r.ok) return { ready: false };
          const data = await r.json();
          if (data && data.data && data.data.receiptList && Array.isArray(data.data.receiptList.receipts)) {
            const ls = [];
            try {
              for (let i = 0; i < localStorage.length; i++) {
                const k = localStorage.key(i);
                const v = localStorage.getItem(k);
                if (k && v) ls.push({ name: k, value: v });
              }
            } catch (_) {}
            return { ready: true, localStorage: ls };
          }
          return { ready: false };
        }

        if (src === 'obi') {
          if (location.origin !== 'https://www.obi.at' || !/^\/heyobi\/customer-center\/orders\/store\/?$/.test(location.pathname)) {
            return { ready: false };
          }
          const t = 'application/vnd.obi.bff.receipts.purchases.v1+json';
          const r = await fetch('/api/heyobi/v1/bffs/receipts/purchases', {
            credentials: 'same-origin',
            headers: { Accept: t, 'Content-Type': t, 'X-Obi-Locale': 'de-AT' },
          });
          if (!r.ok) return { ready: false };
          const ls = [];
          try {
            for (let i = 0; i < localStorage.length; i++) {
              const k = localStorage.key(i);
              const v = localStorage.getItem(k);
              if (k && v) ls.push({ name: k, value: v });
            }
          } catch (_) {}
          return { ready: true, localStorage: ls };
        }
      } catch (_) {}
      return { ready: false };
    },
  });
  return result || { ready: false };
}

async function checkBrowserStoreTab(tabId) {
  const flow = activeFlows.get(tabId);
  if (!flow || flow.finishing || !STORE_CONFIG[flow.source]) return;

  let tab;
  try {
    tab = await chrome.tabs.get(tabId);
  } catch (_) {
    cleanupFlow(tabId);
    return;
  }
  if (!tab.url || tab.status === 'loading') return;

  let parsedUrl;
  try {
    parsedUrl = new URL(tab.url);
  } catch (_) {
    return;
  }

  const cfg = STORE_CONFIG[flow.source];
  if (parsedUrl.hostname !== cfg.matchHost || !cfg.matchPath.test(parsedUrl.pathname)) {
    return;
  }

  let probe;
  try {
    probe = await probeStoreAuthenticated(tabId, flow.source);
  } catch (_) {
    return;
  }
  if (!probe.ready) return;

  flow.finishing = true;
  try {
    const domainMap = {
      dm: ['dm.at', 'dm.de', 'dmtech.com'],
      action: ['action.com', 'gigya.com'],
      obi: ['obi.at'],
    };
    const domains = domainMap[flow.source] || [cfg.cookieDomain];
    const cookieLists = await Promise.all(domains.map((d) => chrome.cookies.getAll({ domain: d })));
    const rawCookies = cookieLists.flat();
    const mapSameSite = (ss) => {
      if (ss === 'no_restriction') return 'None';
      if (ss === 'strict') return 'Strict';
      return 'Lax';
    };
    const cookies = rawCookies.map((c) => {
      const sameSite = mapSameSite(c.sameSite);
      const out = {
        name: c.name,
        value: c.value,
        domain: c.domain,
        path: c.path || '/',
        secure: sameSite === 'None' ? true : Boolean(c.secure),
        httpOnly: Boolean(c.httpOnly),
        sameSite,
      };
      if (typeof c.expirationDate === 'number' && c.expirationDate > 0) {
        out.expires = c.expirationDate;
      }
      return out;
    });

    const origins = [];
    if (probe.localStorage && probe.localStorage.length > 0) {
      origins.push({ origin: parsedUrl.origin, localStorage: probe.localStorage });
    }
    const payload = { cookies, origins };
    const capturedToken = flow.dm_access_token || probe.dm_access_token;
    if (capturedToken) {
      payload.dm_access_token = capturedToken;
    }

    const resp = await fetch(`${flow.origin}/connections/api/session/${flow.source}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    await finishAndReturn(tabId, flow);
  } catch (err) {
    cleanupFlow(tabId);
    notifyScanner(flow, {
      type: 'CONNECT_ERROR',
      source: flow.source,
      error: String(err.message || err),
    });
  }
}

// Capture the exact Authorization: Bearer header sent by dm's own JS at Chrome's network layer
// (works even when DmAuthenticationApi uses a cached fetch closure or XMLHttpRequest).
if (chrome.webRequest && chrome.webRequest.onBeforeSendHeaders) {
  const onDmHeaders = (details) => {
    const flow = activeFlows.get(details.tabId);
    if (!flow || flow.source !== 'dm') return;
    const auth = (details.requestHeaders || []).find(
      (h) => h.name && h.name.toLowerCase() === 'authorization'
    );
    if (auth && auth.value && auth.value.toLowerCase().startsWith('bearer ')) {
      flow.dm_access_token = auth.value.slice(7).trim();
    }
  };
  const dmFilter = { urls: ['https://*.services.dmtech.com/*', 'https://*.dm.at/*', 'https://*.dm.de/*'] };
  try {
    chrome.webRequest.onBeforeSendHeaders.addListener(onDmHeaders, dmFilter, ['requestHeaders', 'extraHeaders']);
  } catch (_) {
    chrome.webRequest.onBeforeSendHeaders.addListener(onDmHeaders, dmFilter, ['requestHeaders']);
  }
}

// Intercept Lidl custom-scheme callback redirect across all navigation & HTTP redirect hooks
// (Firefox shows "The address wasn't understood" on com.lidlplus.app:// without updating tab.url,
// so webRequest.onBeforeRedirect catches the HTTP 302 Location header reliably in Firefox & Chrome.)
if (chrome.webRequest && chrome.webRequest.onBeforeRedirect) {
  chrome.webRequest.onBeforeRedirect.addListener(
    (details) => {
      if (details.redirectUrl && details.redirectUrl.startsWith('com.lidlplus.app://callback')) {
        handleLidlCallback(details.tabId, details.redirectUrl);
      }
    },
    { urls: ['https://accounts.lidl.com/*'] }
  );
}
if (chrome.webRequest && chrome.webRequest.onBeforeRequest) {
  chrome.webRequest.onBeforeRequest.addListener(
    (details) => {
      if (details.url && details.url.startsWith('com.lidlplus.app://callback')) {
        handleLidlCallback(details.tabId, details.url);
      }
    },
    { urls: ['<all_urls>'] }
  );
}
chrome.webNavigation.onBeforeNavigate.addListener((details) => {
  if (details.frameId === 0) handleLidlCallback(details.tabId, details.url);
});
chrome.webNavigation.onErrorOccurred.addListener((details) => {
  if (details.frameId === 0) handleLidlCallback(details.tabId, details.url);
});
chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  const url = changeInfo.url || (tab && tab.url);
  if (url && url.startsWith('com.lidlplus.app://callback')) {
    handleLidlCallback(tabId, url);
    return;
  }
  if (changeInfo.status === 'complete' && activeFlows.has(tabId)) {
    checkBrowserStoreTab(tabId);
  }
});
chrome.tabs.onRemoved.addListener((tabId) => {
  cleanupFlow(tabId);
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || msg.type !== 'START_CONNECT') return;

  (async () => {
    const source = String(msg.source || '').toLowerCase();
    const origin = String(msg.origin || '').replace(/\/+$/, '');
    const scannerTabId = sender.tab ? sender.tab.id : null;

    let targetUrl = '';
    if (source === 'lidl') {
      const resp = await fetch(`${origin}/connections/api/lidl/start`, { method: 'POST' });
      const data = await resp.json();
      if (!resp.ok || !data.ok || !data.auth_url) {
        throw new Error(data.error || 'Could not start Lidl OAuth flow.');
      }
      targetUrl = data.auth_url;
    } else if (STORE_CONFIG[source]) {
      targetUrl = STORE_CONFIG[source].startUrl;
    } else {
      throw new Error(`Unsupported source: ${source}`);
    }

    const loginTab = await chrome.tabs.create({ url: targetUrl, active: true });
    const flow = {
      source,
      origin,
      scannerTabId,
      finishing: false,
      timer: null,
    };

    if (STORE_CONFIG[source]) {
      // Poll every 1.5s while user signs in so SPA redirects without full reload are caught immediately
      flow.timer = setInterval(() => checkBrowserStoreTab(loginTab.id), 1500);
    }

    activeFlows.set(loginTab.id, flow);
    sendResponse({ ok: true });
  })().catch((err) => {
    sendResponse({ ok: false, error: String(err.message || err) });
  });

  return true; // keep message channel open for async sendResponse
});
