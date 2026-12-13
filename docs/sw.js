// 台股掃描 PWA: 資料每天更新，所以網頁和資料都「先上網拿最新、斷網才用快取」；
// 只有圖表程式庫和圖示這種不會變的東西直接用快取。
const CACHE = "tw-scan-v1";
const STATIC = ["./manifest.json", "./icon-192.png", "./icon-512.png"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(STATIC)));
  self.skipWaiting();
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  const cacheFirst = url.hostname === "cdn.jsdelivr.net" || /\/(icon-\d+\.png|manifest\.json)$/.test(url.pathname);
  const mine = url.origin === location.origin || url.hostname === "raw.githubusercontent.com" || cacheFirst;
  if (!mine) return;                                   // 其他網站 (TradingView 等) 不管
  if (cacheFirst) {
    e.respondWith(caches.match(req).then(hit => hit || fetch(req).then(res => {
      if (res.ok) { const cp = res.clone(); caches.open(CACHE).then(c => c.put(req, cp)); }
      return res;
    })));
    return;
  }
  e.respondWith(fetch(req).then(res => {
    if (res.ok) { const cp = res.clone(); caches.open(CACHE).then(c => c.put(req, cp)); }
    return res;
  }).catch(() => caches.match(req).then(hit => hit || (req.mode === "navigate" ? caches.match("./") : Response.error()))));
});
