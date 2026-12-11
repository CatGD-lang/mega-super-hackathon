/* Ядро live-режима разделов сайта «Щит-Контур».
 *
 * Работает только для реальной сессии портала (cookie portal_sid).
 * Если человек вошёл через демо-пароль demo123, этот файл ничего не
 * делает: разметка страниц остаётся прежней, static-demo.js рулит сам.
 *
 * Каждая страница подключает этот файл и свой скрипт вида
 * assets/js/live/<page>.js, который регистрирует рендерер в
 * window.ShieldLive.pages.
 */
(function () {
  "use strict";

  var api = window.ShieldApi;
  if (!api) return;

  var ui = api.ui;
  var fmt = api.format;
  var el = ui.el;

  var ROLE_LABELS = {
    owner: "Владелец",
    admin: "Администратор",
    analyst: "Аналитик",
    viewer: "Наблюдатель",
  };

  var CATEGORY_LABELS = {
    RECRUITMENT: "Вербовка / дропперство",
    EXTREMISM: "Экстремизм",
    VIOLENCE: "Насилие и угрозы",
    ILLEGAL_GOODS: "Запрещённые товары",
    SCAM: "Фишинг и мошенничество",
    SELF_HARM: "Самоповреждение",
    PRIVACY: "Приватность / доксинг",
    SPAM: "Спам и реклама",
    SUSPICIOUS: "Подозрительное",
  };

  var MODE_LABELS = { off: "Выключен", review: "Ручной", auto: "Авто" };

  function roleLabel(key) {
    return ROLE_LABELS[key] || key || "Участник";
  }

  function categoryLabel(code) {
    if (!code) return "—";
    return CATEGORY_LABELS[String(code).toUpperCase()] || String(code);
  }

  function modeLabel(mode) {
    return MODE_LABELS[mode] || mode || "—";
  }

  function trunc(text, limit) {
    var value = String(text === null || text === undefined ? "" : text)
      .replace(/\s+/g, " ")
      .trim();
    if (!value) return "—";
    if (value.length <= limit) return value;
    return value.slice(0, limit - 1) + "…";
  }

  function riskBadge(score) {
    var value = Math.max(0, Math.min(100, Number(score) || 0));
    var kind = value >= 80 ? "high" : value >= 40 ? "mid" : "low";
    return el("span", "risk-badge risk-" + kind, value);
  }

  function noOrgCard() {
    var body = el("div", "card-body");
    var empty = ui.empty(
      "Ещё нет организации",
      "Создайте организацию в личных сообщениях бота: /start → «Создать организацию». " +
        "Затем вернитесь сюда — разделы подтянут чаты автоматически."
    );
    empty.appendChild(ui.linkButton("portal.html", "Открыть кабинет", "primary"));
    body.appendChild(empty);
    return ui.card({ title: "Организация не выбрана", body: body });
  }

  function forbiddenCard(me) {
    var body = el("div", "card-body");
    body.appendChild(
      ui.empty(
        "Нет доступа к разделу",
        "Роль «" +
          roleLabel(me && me.role_key) +
          "» не включает это право. Попросите владельца организации " +
          "создать подходящую роль и выдать код входа."
      )
    );
    body.appendChild(ui.linkButton("portal.html", "Вернуться в кабинет", "secondary"));
    return ui.card({ title: "Раздел закрыт", body: body });
  }

  function errorCard(error) {
    var detail = (error && (error.detail || error.message)) || "неизвестная ошибка";
    var body = el("div", "card-body");
    body.appendChild(
      ui.notice("API вернул: " + detail + ". Проверьте, что сервер запущен и база доступна.", "warning")
    );
    return ui.card({ title: "Не удалось загрузить данные", body: body });
  }

  function loading(main) {
    var node = el("div", "live-loading");
    node.appendChild(el("span", "live-loading-dot"));
    node.appendChild(document.createTextNode("Загружаем данные из БД…"));
    main.appendChild(node);
    return node;
  }

  // Заголовки разделов задаются строкой или функцией от организации.
  function resolveText(value, org) {
    if (typeof value === "function") return value(org);
    return value || "";
  }

  function startPage(me, options) {
    var main = ui.resetMain();
    if (!main) return null;
    var org = api.activeOrg(me);
    if (!org && options.needsOrg !== false) {
      // Без организации шапку не рисуем: показываем только пояснение.
      main.appendChild(noOrgCard());
      return null;
    }
    main.appendChild(
      ui.pageHead({
        eyebrow: resolveText(options.eyebrow, org),
        title: resolveText(options.title, org),
        subtitle: options.subtitle || "",
        actions: options.actions ? options.actions(org, me) : null,
      })
    );
    if (options.permission && !api.can(me, options.permission)) {
      main.appendChild(forbiddenCard(me));
      return null;
    }
    return main;
  }

  function load(main, path, paint) {
    var slot = loading(main);
    return api
      .request(path)
      .then(function (data) {
        slot.remove();
        paint(data);
        return data;
      })
      .catch(function (error) {
        slot.remove();
        main.appendChild(errorCard(error));
        return null;
      });
  }

  function cell(mainText, subText) {
    var td = el("td");
    td.appendChild(el("div", "cell-main", mainText === null || mainText === undefined ? "—" : mainText));
    if (subText !== undefined && subText !== null && subText !== "") {
      td.appendChild(el("div", "cell-sub", subText));
    }
    return td;
  }

  function statCard(label, value, foot, tone) {
    return ui.kpi(label, value, foot, tone);
  }

  function chatMap(chats) {
    var map = {};
    (chats || []).forEach(function (chat) {
      map[Number(chat.chat_id)] = chat;
    });
    return map;
  }

  function chatName(map, chatId) {
    var chat = map[Number(chatId)];
    return chat ? chat.title || String(chatId) : "Чат " + chatId;
  }

  function pageName() {
    return document.body.getAttribute("data-page") || "";
  }

  var live = {
    api: api,
    ui: ui,
    fmt: fmt,
    el: el,
    pages: {},
    roleLabel: roleLabel,
    categoryLabel: categoryLabel,
    modeLabel: modeLabel,
    trunc: trunc,
    riskBadge: riskBadge,
    startPage: startPage,
    load: load,
    loading: loading,
    cell: cell,
    statCard: statCard,
    chatMap: chatMap,
    chatName: chatName,
    errorCard: errorCard,
    notice: ui.notice,
    linkButton: ui.linkButton,
  };

  window.ShieldLive = live;

  api.ready.then(function (me) {
    if (!me || !me.authenticated) return;
    var name = pageName();
    var render = live.pages[name];
    if (!render) return;
    try {
      var result = render(me);
      if (result && typeof result.catch === "function") {
        result.catch(function (error) {
          var main = document.getElementById("main-content");
          if (main) main.appendChild(errorCard(error));
        });
      }
    } catch (error) {
      var mainNode = document.getElementById("main-content");
      if (mainNode) mainNode.appendChild(errorCard(error));
    }
  });
})();
