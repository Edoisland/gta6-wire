// Network first, so news is always fresh; falls back to the last copy when offline.
const CACHE = "leonida-wire-v1";
self.addEventListener("install", e => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  if (e.request.method !== "GET" || new URL(e.request.url).origin !== location.origin) return;
  e.respondWith(
    fetch(e.request).then(res => {
      const copy = res.clone();
      caches.open(CACHE).then(c => c.put(e.request.url.split("?")[0], copy));
      return res;
    }).catch(() => caches.match(e.request.url.split("?")[0]))
  );
});
