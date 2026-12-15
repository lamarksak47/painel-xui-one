/* Tema claro/escuro do AlpSync.
   Carregado no <head>, antes do CSS da página pintar: aplica a escolha
   guardada no navegador sem piscar o tema errado. Padrão: escuro. */
(function () {
  "use strict";
  var KEY = "alpsync-theme";
  var MOON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z"/></svg>';
  var SUN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>';

  function stored() {
    try {
      var value = window.localStorage.getItem(KEY);
      return value === "light" || value === "dark" ? value : "dark";
    } catch (e) {
      return "dark";
    }
  }

  function paintButtons(theme) {
    var buttons = document.querySelectorAll("[data-theme-toggle]");
    buttons.forEach(function (button) {
      var light = theme === "light";
      button.innerHTML = light ? SUN : MOON;
      button.setAttribute("aria-pressed", light ? "true" : "false");
      button.setAttribute("aria-label",
        light ? "Ativar tema escuro" : "Ativar tema claro");
      button.title = light ? "Tema escuro" : "Tema claro";
    });
  }

  function apply(theme, save) {
    theme = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", theme);
    document.documentElement.style.colorScheme = theme;
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content",
      theme === "light" ? "#eef4f8" : "#0a0e13");
    if (save) {
      try { window.localStorage.setItem(KEY, theme); } catch (e) {}
    }
    paintButtons(theme);
    return theme;
  }

  apply(stored(), false);

  function bind() {
    paintButtons(document.documentElement.getAttribute("data-theme"));
    document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
      if (button.dataset.themeBound) return;
      button.dataset.themeBound = "1";
      button.addEventListener("click", function () {
        var current = document.documentElement.getAttribute("data-theme");
        apply(current === "light" ? "dark" : "light", true);
      });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }

  window.addEventListener("storage", function (event) {
    if (event.key === KEY) apply(event.newValue, false);
  });

  window.AlpSyncTheme = { apply: apply, current: stored };
})();
