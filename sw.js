// Lightweight pass-through Service Worker for ELICOR PWA installability (Yandex Browser, Chrome, Edge)
// Zero aggressive caching so site & price updates always load fresh immediately.
self.addEventListener('install', () => {
  self.skipWaiting();
});
self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});
self.addEventListener('fetch', (event) => {
  event.respondWith(fetch(event.request));
});
