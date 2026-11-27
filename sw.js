/* Service Worker · Расписание ОГАПОУ «ВИТ»
   Офлайн-кэш оболочки и расписаний групп + мягкое обновление по кнопке. */
var CACHE_NAME = "vit-schedule-v1";
var SHELL = [
  "./",
  "./index.html",
  "./style.css",
  "./app.js",
  "./groups.js",
  "./manifest.webmanifest",
  "./icons/icon.svg",
  "./icons/icon-192.png",
  "./icons/icon-512.png"
];

function canonicalKey(requestUrl) {
  var u = new URL(requestUrl);
  // Игнорируем ?v=... при поиске в кэше, чтобы офлайн всегда находил файлы
  return u.origin + u.pathname;
}

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return Promise.all(
        SHELL.map(function (url) {
          return fetch(new Request(url, { cache: "no-cache" }))
            .then(function (res) {
              if (res && res.ok) {
                return cache.put(canonicalKey(new URL(url, self.location.href).href), res);
              }
            })
            .catch(function () {});
        })
      );
    }).then(function () {
      // Первую установку активируем сразу; последующие ждут нажатия «Обновить»
      if (!self.registration.active) return self.skipWaiting();
    })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys.filter(function (k) { return k !== CACHE_NAME; })
          .map(function (k) { return caches.delete(k); })
      );
    }).then(function () {
      return self.clients.claim();
    })
  );
});

self.addEventListener("message", function (event) {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

self.addEventListener("fetch", function (event) {
  var req = event.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // version.json всегда проверяем напрямую по сети (для обнаружения обновлений)
  if (url.pathname.endsWith("/version.json") || url.pathname === "/version.json") {
    event.respondWith(fetch(req, { cache: "no-store" }));
    return;
  }

  var key = canonicalKey(req.url);

  // Network-First: при наличии сети отдаём свежий файл и обновляем кэш; без сети — отдаём из кэша
  event.respondWith(
    fetch(req, { cache: "no-cache" })
      .then(function (res) {
        if (res && res.ok && res.type === "basic") {
          var copy = res.clone();
          caches.open(CACHE_NAME).then(function (cache) {
            cache.put(key, copy);
          });
        }
        return res;
      })
      .catch(function () {
        return caches.open(CACHE_NAME).then(function (cache) {
          return cache.match(key).then(function (cached) {
            if (cached) return cached;
            if (req.mode === "navigate") {
              return cache.match(canonicalKey(new URL("./index.html", self.location.href).href))
                || cache.match(canonicalKey(new URL("./", self.location.href).href));
            }
            return new Response("", { status: 503, statusText: "Offline" });
          });
        });
      })
  );
});
