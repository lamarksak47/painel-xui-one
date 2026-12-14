/* Service worker do painel AlpSync (PWA instalável).
 *
 * Regras de segurança/cache — não afrouxar:
 * - NUNCA cachear API, login, webhook ou qualquer resposta autenticada.
 * - HTML/JS/CSS em network-first: painel velho após atualização, nunca.
 * - Cache só de estático versionado (ícones, logo, página offline) e
 *   como reserva quando a rede falha.
 */
const CACHE = "alpsync-painel-v1";
const PRECACHE = [
  "/static/panel/offline.html",
  "/static/panel/icons/icon-192.png",
  "/static/panel/icons/icon-512.png",
  "/static/panel/icons/icon-maskable-512.png",
  "/static/panel/icons/apple-touch-icon.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(PRECACHE))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function isStaticAsset(url) {
  return url.pathname.startsWith("/static/") &&
    /\.(css|js|png|jpg|jpeg|svg|webp|ico|woff2?)$/.test(url.pathname);
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // API, webhooks e scripts do servidor: sempre rede, sem interceptar.
  if (url.pathname.startsWith("/api/") ||
      url.pathname.startsWith("/webhooks/") ||
      url.pathname.startsWith("/scripts/")) return;

  if (req.mode === "navigate") {
    // Página: rede primeiro; sem rede, página offline honesta.
    event.respondWith(
      fetch(req).catch(() => caches.match("/static/panel/offline.html"))
    );
    return;
  }

  if (isStaticAsset(url)) {
    // Estático versionado (?v=...): rede primeiro para nunca prender
    // versão antiga; cache só como reserva offline.
    event.respondWith(
      fetch(req).then((resp) => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE).then((c) => c.put(req, copy));
        }
        return resp;
      }).catch(() => caches.match(req))
    );
  }
  // Todo o resto: comportamento normal do navegador.
});

/* Notificação push dos alertas de monitoramento. */
self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) {
    data = { body: event.data ? event.data.text() : "" };
  }
  const title = data.title || "AlpSync";
  event.waitUntil(self.registration.showNotification(title, {
    body: data.body || "",
    icon: "/static/panel/icons/icon-192.png",
    badge: "/static/panel/icons/icon-192.png",
    tag: data.tag || "alpsync-alerta",
    data: { url: data.url || "/#monitor" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url)
    || "/#monitor";
  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true })
      .then((list) => {
        for (const client of list) {
          if (new URL(client.url).origin === self.location.origin) {
            client.navigate(url);
            return client.focus();
          }
        }
        return clients.openWindow(url);
      })
  );
});
