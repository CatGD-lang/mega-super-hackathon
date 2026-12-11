/* Мост между статикой сайта и API бота (web/app.py).
 *
 * Сайт в web/site/ не меняется: этот скрипт подключается только на
 * страницах, передающих data-api-link, и кладёт реальные данные в
 * window.ShieldData, не трогая DOM. Визуал страниц остаётся прежним;
 * страницы перейдут на window.ShieldData, когда будет переделан визуал.
 */
(function () {
  "use strict";

  var base = document.documentElement.getAttribute("data-api") || "/api";

  function get(path) {
    return fetch(base + path, { headers: { Accept: "application/json" } }).then(function (response) {
      if (!response.ok) {
        throw new Error("API " + path + ": HTTP " + response.status);
      }
      return response.json();
    });
  }

  window.ShieldData = window.ShieldData || {};

  window.ShieldData.refresh = function () {
    return Promise.allSettled([
      get("/health"),
      get("/dashboard"),
      get("/chats"),
      get("/events"),
      get("/quarantine"),
      get("/graph"),
      get("/users"),
    ]).then(function (results) {
      results.forEach(function (result) {
        window.dispatchEvent(
          new CustomEvent("shield:" + result.status, { detail: result.value || result.reason })
        );
      });
      return window.ShieldData;
    });
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", window.ShieldData.refresh);
  } else {
    window.ShieldData.refresh();
  }
})();
