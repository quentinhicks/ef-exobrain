// Service worker — the offline app shell. Tier 1: READ your day with no
// network. There is no write queue here (see below).
//
// Lives in static/ but is served from /sw.js (app.py): a worker's scope is its
// own path, so one served from /static/ could only ever control /static/*.
//
// NETWORK-FIRST, BUT NEVER NETWORK-FOREVER (2026-12-01, Quentin's report: on
// the phone a white screen, or a long wait). Every fetch here used to fall back
// only when it FAILED. A phone waking its VPN does not fail, it stalls — the
// document hung for a minute with the whole app sitting in the cache — and a
// server mid-restart answers 502 with an empty body, which counted as an
// answer. So: a wait has a limit, and a 5xx from the proxy is a failure.
//
// THE SHELL IS A DOCUMENT AND THE EXACT FILES IT NAMES. The server stamps each
// document's /static/ links with the file's content (`?v=…`, app.py), so a
// file's address changes when the file does and a kept copy can never be a
// stale one: cache-first, like Ionic's. Only the document itself is asked of
// the network, and it is KEPT only once every file it names is kept, so what is
// served from here is always one whole version. A stale app.js cannot happen:
// nothing can ask for the new document and be handed the old file.
//
// When the kept document stood in and a newer one lands afterwards, the page is
// told (pt-update) and reloads itself if nobody has touched it.
//
// Mutations are deliberately NOT touched: only GETs pass through here, so a
// write with no network fails loudly instead of looking accepted. An outbox
// for the narrow append-only write class (capture, complete, the exits,
// routine ticks, marks) is tier 2 and is not in this file.

const VERSION = 'v2';
const SHELL = 'pt-shell-' + VERSION;      // documents, by docKey
const STATIC = 'pt-static-' + VERSION;    // the files they name, by stamped address
const API = 'pt-api-v1';
const FONTS = 'pt-fonts-v1';
// Ionic's files (templates/index.html). The version is IN the URL, so a
// cached copy can never be a stale one: cache-first, like the fonts.
const LIBS = 'pt-libs-v1';
const KEEP = [SHELL, STATIC, API, FONTS, LIBS];

const SHELL_MS = 1500;    // a document, while a kept one could stand in
const COPY_MS = 1500;     // the launch's reads, likewise
const API_MS = 8000;      // any other read — inside the page's own 12s limit
const GIVE_UP_MS = 30000; // nothing at all kept, or a late answer still awaited

// app.py's APP_PAGES: every one of them is the same document, the app.
// (client_rules_test holds the two lists equal.)
const APP_PAGES = ['coach', 'now', 'calendar', 'horizons', 'projects', 'lists', 'tracking',
  'social', 'settings', 'run', 'clarify'];
const OWN_DOCS = ['/panel', '/inbox'];
// Not stamped, and not worth a wait: an old copy of an icon is an icon.
const EXTRAS = ['/manifest.webmanifest', '/static/icon-192.png', '/static/icon-512.png'];

// Which kept document answers this navigation; null is not ours (a photo
// opened in a tab, a redirect) and goes to the network untouched.
function docKey(url) {
  const path = url.pathname;
  if (path === '/' || APP_PAGES.includes(path.split('/')[1])) return '/';
  if (OWN_DOCS.includes(path)) return path;
  if (path === '/gates' && url.searchParams.has('embed')) return '/gates?embed=1';
  return null;
}

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    // The app's own document is the one that must land: without it this worker
    // would replace one that can open the app offline with one that cannot.
    await keepDoc('/', await ask('/', { cache: 'reload' }));
    await Promise.all([...OWN_DOCS, '/gates?embed=1'].map(
      key => ask(key, { cache: 'reload' }).then(res => keepDoc(key, res)).catch(() => {})));
    const cache = await caches.open(SHELL);
    await Promise.all(EXTRAS.map(
      url => cache.add(new Request(url, { cache: 'reload' })).catch(() => {})));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names
      .filter(n => n.startsWith('pt-') && !KEEP.includes(n))
      .map(n => caches.delete(n)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;  // mutations stay untouched, by design
  const url = new URL(req.url);

  if (url.host === 'fonts.googleapis.com' || url.host === 'fonts.gstatic.com') {
    event.respondWith(cacheFirst(req, FONTS));
    return;
  }
  if (url.host === 'cdn.jsdelivr.net' && url.pathname.startsWith('/npm/@ionic/core@')) {
    event.respondWith(cacheFirst(req, LIBS));
    return;
  }
  if (url.origin !== self.location.origin) return;

  if (req.mode === 'navigate') {
    const key = docKey(url);
    if (key) event.respondWith(openDoc(event, key));
    return;
  }
  if (url.pathname.startsWith('/static/') && url.searchParams.has('v')) {
    event.respondWith(asset(url.href));
    return;
  }
  if (url.pathname.startsWith('/static/') || url.pathname === '/manifest.webmanifest') {
    event.respondWith(networkFirst(req, SHELL));
    return;
  }
  // A batch of reads (batchGets, common.js) is filed under each read's OWN
  // address, so the offline copy of every one stays current although none of
  // them was asked alone. Offline, the batch fails and the page asks each
  // read alone — and networkFirst answers those from these copies.
  if (url.pathname === '/api/batch') {
    event.respondWith(batch(event, url));
    return;
  }
  if (url.pathname.startsWith('/api/')) {
    event.respondWith(networkFirst(req, API));
  }
});

// ── One network request, with a limit ─────────────────────────
// 502/503/504 is `tailscale serve` saying the app is not there (a deploy's
// restart), never the app's own answer.
const gone = res => res.status >= 502 && res.status <= 504;

async function ask(url, init) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), GIVE_UP_MS);
  try {
    const res = await fetch(url, { ...init, signal: ctl.signal });
    if (gone(res)) throw new Error('server away');
    return res;
  } finally {
    clearTimeout(timer);
  }
}

// What `work` gives, or undefined once `ms` is up or it has failed.
function within(work, ms) {
  return Promise.race([work.catch(() => undefined), new Promise(r => setTimeout(r, ms))]);
}

// ── Documents ─────────────────────────────────────────────────
async function openDoc(event, key) {
  const shell = await caches.open(SHELL);
  const kept = await shell.match(key);
  const live = ask(event.request.url, { cache: 'no-cache', credentials: 'same-origin' });
  if (!kept) {
    // Nothing to stand in, so the answer is streamed as it comes.
    try {
      const res = await live;
      event.waitUntil(keepDoc(key, res.clone()).catch(() => {}));
      return res;
    } catch (e) {
      return unreachable();
    }
  }
  const was = await kept.clone().text();
  // Ready means WHOLE: the document and every file it names. An unchanged
  // document names files already kept, so the usual launch waits on ~7KB.
  const ready = live.then(async res => {
    if (!res.ok) return res;
    await keepDoc(key, res.clone());
    return res;
  });
  let late = false;
  event.waitUntil(ready.then(async res => {
    if (late && res.ok && await res.text() !== was) tell({ type: 'pt-update', key });
  }).catch(() => {}));
  const res = await within(ready, SHELL_MS);
  if (res) return res;
  late = true;
  return kept;
}

// Keep a document, files first. Throws, keeping the old one, if a file it
// names does not arrive.
async function keepDoc(key, res) {
  if (!res.ok || res.redirected) throw new Error('not a document');
  const text = await res.clone().text();
  const hrefs = named(text);
  await Promise.all(hrefs.map(asset));
  // A full disk fails the keeping, not the answer: the page still gets the new
  // document from the network, and this one is simply not kept.
  const files = await caches.open(STATIC);
  if ((await Promise.all(hrefs.map(h => files.match(h)))).includes(undefined)) return;
  const shell = await caches.open(SHELL);
  await shell.put(key, new Response(text, { headers: { 'Content-Type': 'text/html; charset=utf-8' } }))
    .catch(() => {});
  await prune(shell);
}

// The stamped files a document names.
function named(text) {
  return [...text.matchAll(/["'](\/static\/[^"'?]+\?v=[^"']+)["']/g)]
    .map(m => new URL(m[1], self.location.origin).href);
}

// A stamped file. One request each however many ask, and kept only when the
// server vouches for the stamp (immutable): an address from an older document
// is answered with the file as it is NOW, which must not be filed under it.
const fetching = new Map();
const used = new Set();

async function asset(href) {
  used.add(href);
  const cache = await caches.open(STATIC);
  const hit = await cache.match(href);
  if (hit) return hit;
  let got = fetching.get(href);
  if (!got) {
    got = ask(href).then(async res => {
      if (!res.ok) throw new Error('no such file');
      if ((res.headers.get('Cache-Control') || '').includes('immutable')) {
        await cache.put(href, res.clone()).catch(() => {});
      }
      return res;
    });
    fetching.set(href, got);
    const done = () => fetching.delete(href);
    got.then(done, done);
  }
  return (await got).clone();
}

// Files no kept document names, and nothing this worker has handed out uses.
async function prune(shell) {
  const keep = new Set(used);
  for (const req of await shell.keys()) {
    const doc = await shell.match(req);
    if ((doc.headers.get('Content-Type') || '').startsWith('text/html')) {
      named(await doc.text()).forEach(href => keep.add(href));
    }
  }
  const cache = await caches.open(STATIC);
  for (const req of await cache.keys()) if (!keep.has(req.url)) await cache.delete(req);
}

// Nothing kept and no answer: say so, and keep trying, instead of a blank page.
function unreachable() {
  return new Response(`<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Productivity Tracker</title>
<style>body{margin:0;min-height:100vh;display:grid;place-content:center;gap:14px;text-align:center;
font:16px system-ui;background:#0d0d0d;color:#e8e8e8;padding:24px}
button{font:inherit;padding:10px 18px;border-radius:8px;border:1px solid #8a8a8a;background:none;color:inherit}</style>
<p>The server did not answer.<br>Check that Tailscale is connected.</p>
<p><button onclick="location.reload()">Try again</button></p>
<script>setTimeout(() => location.reload(), 10000);</script>`,
    { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
}

// ── Reads ─────────────────────────────────────────────────────
// `copy=1` is the LAUNCH saying its last known answers will do for a first
// paint. They stand in after COPY_MS, marked stale; the page re-reads once the
// server answers (pt-live, or its own staleRetry). Any other read waits API_MS, so a
// re-read after a write on a slow network is the new answer, not the copy.
async function batch(event, url) {
  const live = fileBatch(event.request);
  if (!url.searchParams.has('copy')) return live;
  event.waitUntil(live.catch(() => {}));
  const res = await within(live, COPY_MS);
  if (res) return res;
  const copy = await batchCopy(url);
  if (!copy) return live;
  announceStale();
  event.waitUntil(live.then(() => tell({ type: 'pt-live' }), () => {}));
  return copy;
}

async function batchCopy(url) {
  const cache = await caches.open(API);
  const parts = {};
  await Promise.all(url.searchParams.getAll('p').map(async path => {
    const hit = await cache.match(new Request(new URL(path, self.location.origin)));
    if (hit) parts[path] = { status: 200, body: await hit.text() };
  }));
  // A first launch of a new day has no copy of that day's reads, and the to-do
  // list is worth painting without them; with neither of these it is not a day.
  return parts['/api/settings'] && parts['/api/inbox/active']
    ? new Response(JSON.stringify(parts), { headers: { 'Content-Type': 'application/json' } }) : null;
}

async function fileBatch(req) {
  const res = await ask(req.url);
  if (res.ok) {
    const parts = await res.clone().json().catch(() => ({}));
    const cache = await caches.open(API);
    await Promise.all(Object.entries(parts)
      .filter(([, part]) => part && part.status === 200)
      .map(([path, part]) => cache.put(new Request(new URL(path, self.location.origin)),
        new Response(part.body, { headers: { 'Content-Type': 'application/json' } }))));
  }
  return res;
}

async function networkFirst(req, cacheName) {
  const cache = await caches.open(cacheName);
  const live = fetch(req).then(res => {
    if (gone(res)) throw new Error('server away');
    // Only keep real successes. A 500 page cached as the shell is worse than
    // having no cache at all.
    if (res.ok && res.type !== 'opaque') cache.put(req, res.clone());
    return res;
  });
  const hit = await cache.match(req);
  if (!hit) return live;
  const res = await within(live, API_MS);
  if (res) return res;
  announceStale();
  return hit;
}

async function cacheFirst(req, cacheName) {
  const hit = await caches.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  // Opaque (status 0) is the normal shape for a no-cors font request, so it
  // can't be filtered on res.ok — it still replays correctly from the cache.
  if (res && (res.ok || res.type === 'opaque')) {
    const cache = await caches.open(cacheName);
    cache.put(req, res.clone());
  }
  return res;
}

// Tell the page it is looking at the last good fetch rather than today's
// truth. Rate-limited because loadAll() fires ~15 requests at once and every
// one of them would otherwise shout.
let lastAnnounce = 0;

function announceStale() {
  const now = Date.now();
  if (now - lastAnnounce < 3000) return;
  lastAnnounce = now;
  tell({ type: 'pt-stale' });
}

async function tell(msg) {
  const clients = await self.clients.matchAll({ type: 'window' });
  clients.forEach(c => c.postMessage(msg));
}
