/* Общий клиент портала для страниц сайта.
 *
 * Один модуль на все разделы: проверяет реальную сессию (cookie portal_sid),
 * подставляет организацию в шапку и сайдбар и даёт маленький набор
 * UI-хелперов, чтобы страницы рисовали данные в существующих CSS-классах.
 *
 * Демо-режим (вход demo123 на index.html) не трогается: если реальной
 * сессии нет, а демо-флаг есть, страницы остаются синтетическими.
 */
(function () {
  "use strict";

  var base = document.documentElement.getAttribute("data-api") || "/api";
  var DEMO_KEY = "shield_static_session";

  var ROLE_LABELS = {
    owner: "Владелец",
    admin: "Администратор",
    analyst: "Аналитик",
    viewer: "Наблюдатель",
  };

  var VERDICTS = {
    allow: { label: "Разрешено", kind: "green" },
    review: { label: "Карантин", kind: "amber" },
    block: { label: "Заблокировано", kind: "red" },
  };

  function demoMode() {
    try {
      return Boolean(JSON.parse(localStorage.getItem(DEMO_KEY) || "null"));
    } catch (error) {
      return false;
    }
  }

  function request(path, options) {
    options = options || {};
    var init = {
      method: options.method || "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    return fetch(base + path, init).then(function (response) {
      return response.text().then(function (raw) {
        var data = null;
        try {
          data = raw ? JSON.parse(raw) : null;
        } catch (error) {
          data = null;
        }
        if (!response.ok) {
          var detail = data && data.detail;
          var failure = new Error(detail || "HTTP " + response.status);
          failure.status = response.status;
          failure.detail = detail;
          throw failure;
        }
        return data;
      });
    });
  }

  // --- Форматирование ---------------------------------------------------

  var numberFormat = new Intl.NumberFormat("ru-RU");

  function pad(value) {
    return String(value).padStart(2, "0");
  }

  function toDate(unixSeconds) {
    return new Date(Number(unixSeconds) * 1000);
  }

  var fmt = {
    number: function (value) {
      return numberFormat.format(Number(value) || 0);
    },
    date: function (unixSeconds) {
      if (!unixSeconds) return "—";
      var date = toDate(unixSeconds);
      return pad(date.getDate()) + "." + pad(date.getMonth() + 1) + "." + date.getFullYear();
    },
    time: function (unixSeconds) {
      if (!unixSeconds) return "—";
      var date = toDate(unixSeconds);
      return pad(date.getHours()) + ":" + pad(date.getMinutes());
    },
    dateTime: function (unixSeconds) {
      if (!unixSeconds) return "—";
      return fmt.date(unixSeconds) + " " + fmt.time(unixSeconds);
    },
  };

  // --- DOM-хелперы ------------------------------------------------------

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function badge(text, kind) {
    var node = el("span", "badge badge-" + (kind || "slate"));
    if (kind === "green" || kind === "amber" || kind === "red") {
      node.appendChild(el("span", "badge-dot"));
    }
    node.appendChild(document.createTextNode(text));
    return node;
  }

  function empty(title, text) {
    var box = el("div", "empty-state");
    box.appendChild(el("h3", "", title));
    if (text) box.appendChild(el("p", "", text));
    return box;
  }

  function table(headers, rows) {
    var wrap = el("div", "table-wrap");
    var node = el("table", "table table-roomy");
    var head = el("thead");
    var headRow = el("tr");
    headers.forEach(function (title) {
      headRow.appendChild(el("th", "", title));
    });
    head.appendChild(headRow);
    node.appendChild(head);

    var body = el("tbody");
    rows.forEach(function (cells) {
      var row = el("tr");
      cells.forEach(function (cell) {
        var td = el("td");
        if (cell instanceof Node) td.appendChild(cell);
        else td.textContent = cell === undefined || cell === null ? "—" : String(cell);
        row.appendChild(td);
      });
      body.appendChild(row);
    });
    node.appendChild(body);
    wrap.appendChild(node);
    return wrap;
  }

  function card(options) {
    var section = el("section", "card");
    if (options && (options.title || options.subtitle || options.actions)) {
      var head = el("div", "card-head");
      var info = el("div");
      if (options.title) info.appendChild(el("h2", "", options.title));
      if (options.subtitle) info.appendChild(el("p", "card-subtitle", options.subtitle));
      head.appendChild(info);
      if (options.actions) head.appendChild(options.actions);
      section.appendChild(head);
    }
    if (options && options.body) {
      if (options.body instanceof Node) {
        // Готовая разметка (card-body, table-wrap, empty-state) вставляется как есть.
        section.appendChild(options.body);
      } else {
        var body = el("div", "card-body");
        body.appendChild(el("p", "text-secondary", String(options.body)));
        section.appendChild(body);
      }
    }
    return section;
  }

  function kpi(label, value, foot, tone) {
    var article = el("article", "stat-card stat-" + (tone || "blue"));
    var top = el("div", "stat-top");
    top.appendChild(el("span", "stat-label", label));
    article.appendChild(top);
    article.appendChild(el("div", "stat-value", fmt.number(value)));
    if (foot) article.appendChild(el("div", "stat-foot", foot));
    return article;
  }

  function pageHead(options) {
    var head = el("div", "page-head");
    var main = el("div", "page-head-main");
    var eyebrow = el("div", "page-eyebrow");
    eyebrow.appendChild(el("span", "eyebrow-dot"));
    eyebrow.appendChild(document.createTextNode(options.eyebrow || ""));
    main.appendChild(eyebrow);
    main.appendChild(el("h1", "page-title", options.title || ""));
    if (options.subtitle) main.appendChild(el("p", "page-subtitle", options.subtitle));
    head.appendChild(main);
    if (options.actions) {
      var actions = el("div", "page-actions");
      options.actions.forEach(function (node) {
        actions.appendChild(node);
      });
      head.appendChild(actions);
    }
    return head;
  }

  function resetMain() {
    var main = document.getElementById("main-content");
    if (!main) return null;
    main.textContent = "";
    return main;
  }

  function linkButton(href, text, kind) {
    var link = el("a", "btn btn-" + (kind || "primary") + " btn-sm", text);
    link.href = href;
    return link;
  }

  function activeOrg(me) {
    if (!me || me.active_org_id === null || me.active_org_id === undefined) return null;
    var orgs = me.orgs || [];
    for (var i = 0; i < orgs.length; i += 1) {
      if (orgs[i].id === me.active_org_id) return orgs[i];
    }
    return null;
  }

  function roleLabel(me) {
    var org = activeOrg(me);
    var key = me.role_key || (org && org.role_key);
    return ROLE_LABELS[key] || key || "Участник";
  }

  function can(me, permission) {
    return Boolean(me && me.permissions && me.permissions.indexOf(permission) !== -1);
  }

  function chatTitle(chats, chatId) {
    for (var i = 0; i < (chats || []).length; i += 1) {
      if (Number(chats[i].chat_id) === Number(chatId)) {
        return chats[i].title || String(chatId);
      }
    }
    return String(chatId);
  }

  // --- Шапка и сайдбар --------------------------------------------------

  function setText(selector, value) {
    Array.prototype.forEach.call(document.querySelectorAll(selector), function (node) {
      node.textContent = value;
    });
  }

  function applyShell(me) {
    var org = activeOrg(me);
    var orgName = org ? org.name : "Организация не выбрана";

    setText(".sidebar-tenant-name", orgName);
    setText(".sidebar-plan", org ? "чатов: " + org.chats_total : "нет организации");
    Array.prototype.forEach.call(
      document.querySelectorAll(".sidebar-tenant-meta .badge"),
      function (node) {
        node.textContent = org ? "организация" : "нет чатов";
        node.className = "badge " + (org ? "badge-blue" : "badge-slate");
      }
    );

    var gov = document.querySelector(".topbar-gov");
    if (gov) {
      gov.innerHTML = "";
      gov.className = "badge badge-green topbar-gov";
      gov.appendChild(el("span", "badge-dot"));
      gov.appendChild(document.createTextNode("данные из БД"));
      gov.title = "Данные читаются из базы бота";
    }

    setText(".user-name", "Telegram ID " + me.telegram_id);
    setText(".user-role", roleLabel(me) + (org ? " · " + org.name : ""));
    setText(".avatar", "ID");
    setText(".logout-text", "Выйти");

    Array.prototype.forEach.call(document.querySelectorAll(".sidebar-demo"), function (node) {
      node.hidden = true;
    });
    Array.prototype.forEach.call(document.querySelectorAll(".demo-note"), function (node) {
      node.hidden = true;
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-demo]"), function (node) {
      node.removeAttribute("data-demo");
    });

    var logout = document.querySelector(".logout-btn");
    if (logout) {
      logout.href = "portal.html";
      logout.title = "Выйти из кабинета";
      logout.addEventListener("click", function (event) {
        event.preventDefault();
        request("/auth/logout", { method: "POST" })
          .catch(function () {})
          .then(function () {
            window.location.href = "portal.html";
          });
      });
    }

    document.documentElement.setAttribute("data-live", "1");
  }

  function banner(text, kind) {
    var main = document.getElementById("main-content");
    var node = el("div", "callout " + (kind === "error" ? "callout-amber" : "callout-blue"));
    node.appendChild(el("p", "", text));
    if (main) {
      main.insertBefore(node, main.firstChild);
      return node;
    }
    node.className += " live-banner";
    document.body.insertBefore(node, document.body.firstChild);
    return node;
  }

  function notice(text, kind) {
    var node = el("div", "callout " + (kind === "warning" ? "callout-amber" : "callout-blue"));
    node.appendChild(el("p", "", text));
    return node;
  }

  // --- Запуск -----------------------------------------------------------

  var me = null;

  var ready = request("/auth/me")
    .then(function (data) {
      me = data;
      if (data && data.authenticated) {
        applyShell(data);
      } else if (!demoMode()) {
        window.location.replace("portal.html");
      }
      return data;
    })
    .catch(function (error) {
      if (!demoMode()) {
        banner(
          "API недоступен: " + (error.detail || error.message) + ". Проверьте, что сервер запущен.",
          "error"
        );
      }
      return { authenticated: false, orgs: [], permissions: [] };
    });

  window.ShieldApi = {
    ready: ready,
    request: request,
    demoMode: demoMode,
    activeOrg: activeOrg,
    roleLabel: roleLabel,
    can: can,
    chatTitle: chatTitle,
    verdict: function (key) {
      return VERDICTS[key] || { label: key || "—", kind: "slate" };
    },
    verdictBadge: function (key) {
      var item = VERDICTS[key] || { label: key || "—", kind: "slate" };
      return badge(item.label, item.kind);
    },
    format: fmt,
    ui: {
      el: el,
      badge: badge,
      empty: empty,
      table: table,
      card: card,
      kpi: kpi,
      pageHead: pageHead,
      resetMain: resetMain,
      linkButton: linkButton,
      notice: notice,
    },
    me: function () {
      return me;
    },
  };
})();
