/* PWA do painel: registra o service worker e oferece a instalação.
 * Botão "Instalar aplicativo" só aparece quando o navegador permite
 * (beforeinstallprompt) e some quando já está instalado. No iPhone/
 * iPad, instrução curta e dispensável. */
(function () {
  "use strict";
  var DISMISS_KEY = "alpsync-pwa-ios-dispensado";
  var standalone = window.matchMedia("(display-mode: standalone)").matches ||
    window.navigator.standalone === true;

  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js", { scope: "/" })
        .catch(function () { /* sem SW o painel segue normal */ });
    });
  }
  /* ---- Layout de aplicativo: gaveta lateral + barra inferior ---- */
  function setDrawer(open) {
    document.body.classList.toggle("drawer-open", open);
    var b = document.getElementById("drawer-btn");
    if (b) b.setAttribute("aria-expanded", open ? "true" : "false");
  }
  var drawerBtn = document.getElementById("drawer-btn");
  if (drawerBtn) drawerBtn.addEventListener("click", function () {
    setDrawer(!document.body.classList.contains("drawer-open"));
  });
  ["drawer-close", "drawer-backdrop", "bottom-more"].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener("click", function () {
      setDrawer(id === "bottom-more");
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") setDrawer(false);
  });
  document.querySelectorAll(".nav-item").forEach(function (item) {
    item.addEventListener("click", function () { setDrawer(false); });
  });
  var SECTION = { filmes: "filmes", series: "filmes", canais: "filmes",
    montar: "filmes", jogos: "jogos", canaljogos: "jogos",
    monitor: "monitor", serveralerts: "monitor", audience: "monitor",
    sourcequality: "monitor" };
  function syncBottomNav() {
    var active = document.querySelector(".nav-item.active");
    var view = active ? active.getAttribute("data-view") : "";
    var section = SECTION[view] || "epg";
    document.querySelectorAll("#bottom-nav [data-goto]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-goto") === section);
    });
  }
  document.querySelectorAll("#bottom-nav [data-goto]").forEach(function (b) {
    b.addEventListener("click", function () {
      var target = document.querySelector(
        '.nav-item[data-view="' + b.getAttribute("data-goto") + '"]');
      if (target) target.click();
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });
  new MutationObserver(syncBottomNav).observe(
    document.getElementById("sidebar") || document.body,
    { attributes: true, subtree: true, attributeFilter: ["class"] });
  syncBottomNav();
  var topNews = document.getElementById("topbar-news-btn");
  if (topNews) topNews.addEventListener("click", function () {
    var real = document.getElementById("news-btn");
    if (real) real.click();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  function syncNewsBadge() {
    var src = document.getElementById("news-badge");
    var dst = document.getElementById("topbar-news-badge");
    if (!src || !dst) return;
    dst.textContent = src.textContent;
    dst.classList.toggle("hidden", src.classList.contains("hidden"));
  }
  var badge = document.getElementById("news-badge");
  if (badge) new MutationObserver(syncNewsBadge).observe(badge,
    { attributes: true, childList: true, characterData: true, subtree: true });
  syncNewsBadge();

  /* ---- Notificações push dos alertas (aplicativo primeiro) ---- */
  function urlBase64ToUint8Array(base64) {
    var padding = "=".repeat((4 - base64.length % 4) % 4);
    var raw = atob((base64 + padding).replace(/-/g, "+").replace(/_/g, "/"));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  function api(path, options) {
    return fetch(path, Object.assign(
      { headers: { "Content-Type": "application/json" } }, options || {}))
      .then(function (r) {
        if (!r.ok) throw new Error("http " + r.status);
        return r.json();
      });
  }
  var pushBox = document.getElementById("push-box");
  var pushBtn = document.getElementById("push-btn");
  var pushStatus = document.getElementById("push-status");
  var prefSelect = document.getElementById("alert-channel");
  var pushSupported = "serviceWorker" in navigator &&
    "PushManager" in window && "Notification" in window;
  var currentSub = null;
  var publicKey = null;
  function renderPush(devices) {
    if (!pushBox) return;
    pushBox.classList.remove("hidden");
    if (!pushSupported) {
      pushBtn.disabled = true;
      pushBtn.textContent = "Notificações indisponíveis aqui";
      pushStatus.textContent = isIOSDevice()
        ? "No iPhone, as notificações só funcionam com o aplicativo " +
          "instalado na Tela de Início. Instale, abra pelo ícone e " +
          "ative aqui. Enquanto isso, os alertas seguem no WhatsApp."
        : "Este navegador não suporta notificações. Os alertas " +
          "seguem no WhatsApp.";
      return;
    }
    if (Notification.permission === "denied") {
      pushBtn.disabled = true;
      pushBtn.textContent = "Notificações bloqueadas";
      pushStatus.textContent = "Você bloqueou as notificações deste " +
        "site no navegador. Para liberar, mude a permissão nas " +
        "configurações do navegador. Enquanto isso, os alertas " +
        "seguem no WhatsApp.";
      return;
    }
    pushBtn.disabled = false;
    if (currentSub) {
      pushBtn.textContent = "Desativar neste aparelho";
      pushBtn.classList.add("on");
      pushStatus.textContent = "Notificações ativadas neste aparelho" +
        (devices > 1 ? " (" + devices + " aparelhos no total)" : "") +
        ". Os alertas de monitoramento chegam pelo aplicativo; " +
        "o WhatsApp fica de reserva.";
    } else {
      pushBtn.textContent = "Ativar notificações";
      pushBtn.classList.remove("on");
      pushStatus.textContent = "Receba os avisos de canal e servidor " +
        "caídos como notificação neste aparelho, sem gastar o WhatsApp.";
    }
  }
  function isIOSDevice() {
    return /iphone|ipad|ipod/i.test(navigator.userAgent) ||
      (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  }
  if (pushBox) {
    api("/api/push/status").then(function (st) {
      publicKey = st.public_key;
      if (prefSelect) prefSelect.value = st.alert_channel || "app";
      if (!pushSupported) { renderPush(st.devices); return; }
      return navigator.serviceWorker.ready
        .then(function (reg) { return reg.pushManager.getSubscription(); })
        .then(function (sub) {
          currentSub = sub;
          if (sub) {
            // Reconfirma a assinatura deste aparelho neste painel.
            return api("/api/push/subscribe", {
              method: "POST", body: JSON.stringify(sub.toJSON()),
            }).then(function (r) { renderPush(r.devices); });
          }
          renderPush(st.devices);
        });
    }).catch(function () { /* sem login ainda: caixa fica escondida */ });
    if (prefSelect) prefSelect.addEventListener("change", function () {
      api("/api/push/preference", {
        method: "POST",
        body: JSON.stringify({ alert_channel: prefSelect.value }),
      }).catch(function () {});
    });
    if (pushBtn) pushBtn.addEventListener("click", function () {
      pushBtn.disabled = true;
      var done = function () { renderPush(); };
      if (currentSub) {
        var endpoint = currentSub.endpoint;
        currentSub.unsubscribe().then(function () {
          return api("/api/push/unsubscribe", {
            method: "POST", body: JSON.stringify({ endpoint: endpoint }),
          });
        }).then(function (r) {
          currentSub = null; renderPush(r.devices);
        }).catch(done);
        return;
      }
      Notification.requestPermission().then(function (perm) {
        if (perm !== "granted") { renderPush(); return null; }
        return navigator.serviceWorker.ready.then(function (reg) {
          return reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: urlBase64ToUint8Array(publicKey),
          });
        });
      }).then(function (sub) {
        if (!sub) return;
        currentSub = sub;
        return api("/api/push/subscribe", {
          method: "POST", body: JSON.stringify(sub.toJSON()),
        }).then(function (r) { renderPush(r.devices); });
      }).catch(done);
    });
  }
  /* Tocar na notificação abre na seção relacionada (/#monitor). */
  function openHashView() {
    var view = (location.hash || "").replace("#", "");
    if (!view) return;
    var item = document.querySelector('.nav-item[data-view="' + view + '"]');
    if (item) item.click();
  }
  window.addEventListener("hashchange", openHashView);
  window.addEventListener("load", function () {
    setTimeout(openHashView, 600);
  });

  if (standalone) return;
  var deferredPrompt = null;
  var btn = document.getElementById("install-btn");
  var iosHint = document.getElementById("install-ios-hint");

  window.addEventListener("beforeinstallprompt", function (e) {
    e.preventDefault();
    deferredPrompt = e;
    if (btn) btn.classList.remove("hidden");
  });
  window.addEventListener("appinstalled", function () {
    deferredPrompt = null;
    if (btn) btn.classList.add("hidden");
    if (iosHint) iosHint.classList.add("hidden");
  });
  if (btn) {
    btn.addEventListener("click", function () {
      if (!deferredPrompt) return;
      deferredPrompt.prompt();
      deferredPrompt.userChoice.then(function () {
        deferredPrompt = null;
        btn.classList.add("hidden");
      });
    });
  }

  var isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (isIOS && iosHint) {
    var dismissed = false;
    try { dismissed = localStorage.getItem(DISMISS_KEY) === "1"; } catch (e) {}
    if (!dismissed) iosHint.classList.remove("hidden");
    var close = document.getElementById("install-ios-close");
    if (close) close.addEventListener("click", function () {
      iosHint.classList.add("hidden");
      try { localStorage.setItem(DISMISS_KEY, "1"); } catch (e) {}
    });
  }
})();
