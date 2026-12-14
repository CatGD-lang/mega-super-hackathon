/* Раздел «Песочница»: интерактивные примеры проверки сообщений.
 *
 * Примеры не пишут в базу, поэтому в live-режиме страница остаётся
 * рабочей: мы только подписываем её названием организации.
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

    var orgBadge = document.getElementById("pg-org-name");
    if (orgBadge) {
      orgBadge.textContent = org ? org.name : "нет организации";
    }

    Array.prototype.forEach.call(document.querySelectorAll(".page-eyebrow"), function (node) {
      node.textContent = "";
      node.appendChild(el("span", "eyebrow-dot"));
      node.appendChild(document.createTextNode("Песочница · " + (org ? org.name : "нет организации")));
    });

    var subtitle = document.querySelector(".page-subtitle");
    if (subtitle) {
      subtitle.textContent =
        "Примеры проверки сообщений движком «Щит-Контур». " +
        "Реальные вердикты по вашим чатам — в журнале и карантине.";
    }

    main.insertBefore(
      ui.notice(
        "Песочница работает на примерах и не пишет в базу. " +
          "Реальные проверки бота смотрите в разделах «Журнал» и «Карантин»."
      ),
      main.firstChild
    );
    return null;
  };
})();
