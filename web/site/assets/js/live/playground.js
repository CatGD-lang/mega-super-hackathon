/* Раздел «Песочница»: интерактивные примеры проверки сообщений.
 *
 * Примеры синтетические (это демонстрация решения, а не записи из базы),
 * поэтому в live-режиме страница остаётся рабочей: мы только подписываем
 * её названием организации и поясняем, откуда брать реальные данные.
 */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;

  live.pages.playground = function (me) {
    var org = api.activeOrg(me);
    var main = document.getElementById("main-content");
    if (!main) return null;

    Array.prototype.forEach.call(document.querySelectorAll(".page-eyebrow"), function (node) {
      node.textContent = "";
      node.appendChild(el("span", "eyebrow-dot"));
      node.appendChild(document.createTextNode("Песочница · " + (org ? org.name : "нет организации")));
    });

    var subtitle = document.querySelector(".page-subtitle");
    if (subtitle) {
      subtitle.textContent =
        "Примеры проверки сообщений движком «Щит-Контур». Тексты синтетические; " +
        "реальные вердикты по вашим чатам — в журнале и карантине.";
    }

    main.insertBefore(
      ui.notice(
        "Песочница работает на демонстрационных примерах и не пишет в базу. " +
          "Реальные проверки бота смотрите в разделах «Журнал» и «Карантин»."
      ),
      main.firstChild
    );
    return null;
  };
})();
