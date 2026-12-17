/* Общий клиент портала для страниц сайта.
 *
 * Один модуль на все разделы: проверяет реальную сессию (cookie portal_sid),
 * подставляет организацию в шапку и сайдбар и даёт маленький набор
 * UI-хелперов, чтобы страницы рисовали данные в существующих CSS-классах.
 *
 * Без реальной сессии страницы не показываются: клиент уводит на вход
 * (portal.html), а 401 во время работы считается протухшей сессией.
 */
(function () {
  "use strict";

  var base = document.documentElement.getAttribute("data-api") || "/api";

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

  // --- Ошибки в формате ProblemDetail ----------------------------------
  //
  // Бэкенд описывает ошибки моделью ProblemDetail {type,title,status,detail}
  // (web/schemas.py), но FastAPI для HTTPException отдаёт только {"detail":
  // "..."} — поэтому недостающие поля клиент добирает сам: title по коду
  // статуса, type как "about:blank". Наружу ошибка выходит одинаково:
  // {status, title, detail} + тело ответа в error.data.

  var STATUS_TITLES = {
    400: "Некорректный запрос",
    401: "Требуется вход",
    403: "Нет доступа",
    404: "Не найдено",
    409: "Конфликт",
    422: "Некорректные данные",
    429: "Слишком много запросов",
    500: "Ошибка сервера",
    502: "Сервис недоступен",
    503: "Сервис недоступен",
    504: "Превышено время ожидания",
  };

  // Попытки входа: 401 здесь — это «неверный пароль», а не протухшая сессия.
  var AUTH_ATTEMPTS = { "/auth/login": true, "/auth/register": true };

  function titleFor(status) {
    return STATUS_TITLES[status] || "Ошибка запроса";
  }

  function detailText(detail) {
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      // Валидация FastAPI: [{"loc": [...], "msg": "..."}, ...].
      var parts = [];
      detail.forEach(function (item) {
        if (item && typeof item === "object") {
          if (item.msg) parts.push(String(item.msg));
        } else if (item) {
          parts.push(String(item));
        }
      });
      if (parts.length) return parts.join("; ");
    }
    if (detail && typeof detail === "object" && typeof detail.message === "string") {
      return detail.message;
    }
    return null;
  }

  function failureOf(status, data) {
    var body = data && typeof data === "object" && !Array.isArray(data) ? data : null;
    var titled = body && typeof body.title === "string" && body.title ? body.title : null;
    var detail = detailText(body && body.detail) || titled || titleFor(status);
    var failure = new Error(detail);
    failure.name = "ShieldApiError";
    failure.status = status;
    failure.title = titled || titleFor(status);
    failure.detail = detail;
    failure.type = (body && typeof body.type === "string" && body.type) || "about:blank";
    failure.problem = {
      type: failure.type,
      title: failure.title,
      status: body && typeof body.status === "number" ? body.status : status,
      detail: detail,
    };
    // Тело действительно в формате ProblemDetail (а не голый {"detail": ...}).
    failure.isProblem = Boolean(
      body && (body.title || body.type || typeof body.status === "number")
    );
    failure.isAuth = status === 401;
    failure.isForbidden = status === 403;
    failure.isServer = status >= 500;
    failure.data = body;
    return failure;
  }

  function errorInfo(error) {
    error = error || {};
    var problem = error.problem || {};
    return {
      status: error.status || problem.status || null,
      title: error.title || problem.title || "",
      detail: error.detail || problem.detail || error.message || "неизвестная ошибка",
      type: error.type || problem.type || "about:blank",
    };
  }

  var handlers = { "session-expired": [] };
  var sessionExpiredFired = false;
  var scopeAbort = new AbortController();
  var scopeChannel = typeof BroadcastChannel === "function" ? new BroadcastChannel("shield:active-org") : null;

  function clearScope() {
    if (scopeAbort.signal.aborted) return;
    scopeAbort.abort();
    etagCache = Object.create(null);
    me = null;
    var main = document.getElementById("main-content");
    if (main) main.replaceChildren();
    setText(".sidebar-tenant-name, .sidebar-plan, .user-name, .user-role, .topbar-user .avatar", "");
    document.querySelectorAll(".topbar-user[title]").forEach(function (node) { node.removeAttribute("title"); });
    document.documentElement.removeAttribute("data-live");
    emit("scope-reset");
  }

  if (scopeChannel) scopeChannel.onmessage = function () {
    clearScope();
    window.location.reload();
  };
  window.addEventListener("pagehide", clearScope);
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) window.location.reload();
  });

  function on(event, handler) {
    if (typeof handler !== "function") return function () {};
    var list = handlers[event] || (handlers[event] = []);
    list.push(handler);
    return function () {
      var index = list.indexOf(handler);
      if (index !== -1) list.splice(index, 1);
    };
  }

  function emit(event, detail) {
    (handlers[event] || []).forEach(function (handler) {
      try {
        handler(detail);
      } catch (error) {
        // Подписчик не должен ломать текущий запрос.
      }
    });
    try {
      document.dispatchEvent(new CustomEvent(event, { detail: detail }));
    } catch (error) {
      // Очень старый браузер без CustomEvent — остаются подписчики on().
    }
  }

  // 401 от API: сессия протухла. Событие слушает live-core и уводит на вход.
  function notifySessionExpired(failure) {
    if (sessionExpiredFired) return;
    sessionExpiredFired = true;
    clearScope();
    emit("session-expired", { error: failure, at: Date.now() });
  }

  function merge(options, extra) {
    var result = {};
    Object.keys(options || {}).forEach(function (key) {
      result[key] = options[key];
    });
    Object.keys(extra || {}).forEach(function (key) {
      result[key] = extra[key];
    });
    return result;
  }

  // Кеш ответов с ETag: url -> {etag, data}. Нужен для 304 Not Modified.
  var etagCache = Object.create(null);

  function request(path, options) {
    options = options || {};
    var method = options.method || "GET";
    var url = base + path;
    var cached = method === "GET" && !options.noCache ? etagCache[url] : null;
    var init = {
      method: method,
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    };
    init.signal = options.signal ? AbortSignal.any([options.signal, scopeAbort.signal]) : scopeAbort.signal;
    if (options.noCache) init.cache = "no-store";
    if (options.csrf) {
      // Токен double-submit не должен уйти на другой origin, в том числе через редирект.
      init.mode = "same-origin";
      init.redirect = "error";
      var token = document.cookie.match(/(?:^|;\s*)portal_csrf=([A-Za-z0-9_-]+)(?:;|$)/);
      if (token) init.headers["X-CSRF-Token"] = token[1];
    }
    if (cached) init.headers["If-None-Match"] = cached.etag;
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    return fetch(url, init).then(function (response) {
      init.signal.throwIfAborted();
      // 304: тела нет — отдаём закешированный ответ и не затираем данные.
      if (response.status === 304) {
        if (cached) return cached.data;
        if (options.noCache) throw failureOf(304);
        return request(path, merge(options, { noCache: true }));
      }
      var etag = null;
      try {
        etag = response.headers.get("ETag");
      } catch (error) {
        etag = null;
      }
      return response.text().then(function (raw) {
        init.signal.throwIfAborted();
        var data = null;
        try {
          data = raw ? JSON.parse(raw) : null;
        } catch (error) {
          data = null;
        }
        if (!response.ok) {
          var failure = failureOf(response.status, data);
          if (failure.isAuth && !AUTH_ATTEMPTS[String(path).split("?")[0]]) {
            notifySessionExpired(failure);
          }
          throw failure;
        }
        if (method === "GET" && !options.noCache && etag) etagCache[url] = { etag: etag, data: data };
        return data;
      });
    });
  }

  // --- Постраничная выдача по непрозрачному курсору ---------------------
  //
  // Конверт ответа — Page {items, next_cursor, total} (web/schemas.py).
  // next_cursor — непрозрачная base64url-строка из app/db/cursor.py формата
  // {"k": [...]}: клиент её НЕ разбирает, а возвращает на бэкенд как есть в
  // параметре after. next_cursor === null означает конец списка.
  //
  // Пока эндпоинт курсор не отдаёт (в ответе нет поля next_cursor), страница
  // добирает данные старым offset+limit по полю total: так «Показать ещё»
  // работает и до миграции бэкенда, а после неё сам переключается на курсор.

  function pageSize(params) {
    var raw = params.limit !== undefined ? params.limit : params.page_size;
    var size = Number(raw);
    return size > 0 ? size : 50;
  }

  function buildQuery(params) {
    params = params || {};
    var pairs = [];
    function add(key, value) {
      if (value === undefined || value === null || value === "") return;
      pairs.push(encodeURIComponent(key) + "=" + encodeURIComponent(String(value)));
    }
    var cursor = params.after !== undefined ? params.after : params.cursor;
    if (typeof cursor === "string" && cursor !== "") add("after", cursor);
    // Реальные имена параметров бэкенда: limit (page_size — только на вход).
    add("limit", params.limit !== undefined ? params.limit : params.page_size);
    // offset шлём лишь когда курсора ещё нет — это путь старого бэкенда.
    if (typeof cursor !== "string" || cursor === "") add("offset", params.offset);
    var extra = params.query || {};
    Object.keys(extra).forEach(function (key) {
      add(key, extra[key]);
    });
    return pairs.join("&");
  }

  function pageOf(data, limit, offset) {
    var body = data && typeof data === "object" && !Array.isArray(data) ? data : null;
    var items = Array.isArray(data) ? data : (body && Array.isArray(body.items) ? body.items : []);
    var hasCursorField = Boolean(
      body && Object.prototype.hasOwnProperty.call(body, "next_cursor")
    );
    var next =
      hasCursorField && typeof body.next_cursor === "string" && body.next_cursor !== ""
        ? body.next_cursor
        : null;
    var total = body && typeof body.total === "number" ? body.total : null;
    var legacy = !hasCursorField;
    var hasMore;
    if (!legacy) {
      hasMore = next !== null;
    } else if (total !== null) {
      hasMore = offset + items.length < total;
    } else {
      hasMore = items.length >= limit;
    }
    return {
      items: items,
      next_cursor: next,
      total: total,
      hasMore: hasMore,
      legacy: legacy,
      raw: data,
    };
  }

  function fetchPage(path, params) {
    params = params || {};
    var limit = pageSize(params);
    var offset = Number(params.offset) || 0;
    var query = buildQuery(params);
    var target = String(path) + (query ? (String(path).indexOf("?") === -1 ? "?" : "&") + query : "");
    return request(target, { signal: params.signal }).then(function (data) {
      return pageOf(data, limit, offset);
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

  function icon(name, wrapperClass) {
    var ns = "http://www.w3.org/2000/svg";
    var wrapper = el("span", wrapperClass);
    wrapper.setAttribute("aria-hidden", "true");
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("focusable", "false");
    var use = document.createElementNS(ns, "use");
    use.setAttribute("href", "#i-" + name);
    svg.appendChild(use);
    wrapper.appendChild(svg);
    return wrapper;
  }

  function empty(title, text, iconName) {
    var box = el("div", "empty-state");
    if (iconName) box.appendChild(icon(iconName, "empty-icon"));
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

  function kpi(label, value, foot, tone, iconName) {
    var article = el("article", "stat-card stat-" + (tone || "blue"));
    var top = el("div", "stat-top");
    top.appendChild(el("span", "stat-label", label));
    if (iconName) top.appendChild(icon(iconName, "stat-icon"));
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

  function platformLabel(platform) {
    return platform === "vk" ? "VK" : "Telegram";
  }

  function chatTitle(chats, chatId) {
    for (var i = 0; i < (chats || []).length; i += 1) {
      if (String(chats[i].chat_id) === String(chatId)) {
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

  // Буквы для аватара: «Ирина Соколова» -> «ИС», «Аккаунт» -> «АК».
  function initials(name) {
    var parts = String(name || "").normalize().match(/[\p{L}\p{N}][\p{L}\p{N}\p{M}]*/gu) || [];
    if (!parts.length) return "АК";
    if (parts.length === 1) return Array.from(parts[0]).slice(0, 2).join("").toUpperCase();
    return (Array.from(parts[0])[0] + Array.from(parts[1])[0]).toUpperCase();
  }

  function applyAvatar(displayName, avatarUrl) {
    setText(".topbar-user .avatar", initials(displayName));
    if (avatarUrl !== "/api/auth/avatar") return;
    Array.prototype.forEach.call(document.querySelectorAll(".topbar-user .avatar"), function (node) {
      var photo = document.createElement("img");
      photo.className = "avatar-photo";
      photo.alt = "";
      // Пока изображение не загрузилось (или если не удалось), видны инициалы.
      photo.addEventListener("load", function () {
        if (!scopeAbort.signal.aborted) node.replaceChildren(photo);
      }, { once: true });
      photo.src = avatarUrl;
    });
  }

  // --- Раздел «Сообщения» в меню ---------------------------------------
  //
  // Пункт меню показывается только профилю с возможностью message_feed
  // (boolean true для активной организации). Остальным раздел не предлагается.

  function messageFeedEnabled(me) {
    return Boolean(me && me.capabilities && me.capabilities.message_feed === true);
  }

  function applyMessagesNav(me) {
    var nav = document.querySelector(".nav");
    if (!nav) return;
    var link = nav.querySelector('a[href="messages.html"]');
    if (!messageFeedEnabled(me)) {
      if (link) link.remove();
      return;
    }
    if (!link) {
      link = el("a", "nav-item");
      link.href = "messages.html";
      var icon = el("span", "nav-icon");
      icon.innerHTML =
        '<svg class="icon" aria-hidden="true" focusable="false"><use href="#i-mail"></use></svg>';
      link.appendChild(icon);
      link.appendChild(el("span", "nav-text", "Сообщения"));
      var journal = nav.querySelector('a[href="journal.html"]');
      if (journal) nav.insertBefore(link, journal.nextSibling);
      else nav.appendChild(link);
    }
    if ((document.body.getAttribute("data-page") || "") === "messages") {
      link.classList.add("active");
      link.setAttribute("aria-current", "page");
    }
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

    Array.prototype.forEach.call(document.querySelectorAll(".topbar-gov"), function (node) {
      node.remove();
    });

    // Без имени из профиля показываем нейтральную подпись, а не цифры.
    var displayName = (me.display_name || "").trim() || "Аккаунт";
    setText(".user-name", displayName);
    setText(".user-role", roleLabel(me) + (org ? " · " + org.name : ""));
    applyAvatar(displayName, me.avatar_url);
    setText(".logout-text", "Выйти");
    Array.prototype.forEach.call(document.querySelectorAll(".topbar-user"), function (node) {
      node.title = displayName + " · " + platformLabel(me.platform) + " ID " + (me.user_id || me.telegram_id);
    });
    applyMessagesNav(me);
    var navPerms = {
      "dashboard.html": "dashboard", "journal.html": "journal", "quarantine.html": "quarantine",
      "rules.html": "rules", "graph.html": "graph", "users.html": "users", "integrations.html": "chats",
    };
    Object.keys(navPerms).forEach(function (href) {
      var link = document.querySelector('.nav a[href="' + href + '"]');
      if (link) link.hidden = !can(me, navPerms[href]) && !(href === "users.html" && can(me, "members"));
    });

    var logout = document.querySelector(".logout-btn");
    if (logout) {
      logout.href = "portal.html";
      logout.title = "Выйти из кабинета";
      logout.addEventListener("click", function (event) {
        event.preventDefault();
        request("/auth/logout", { method: "POST", csrf: true })
          .then(function () {
            if (scopeChannel) scopeChannel.postMessage("scope-changed");
            clearScope();
            window.location.href = "portal.html";
          }).catch(function (error) {
            if (!scopeAbort.signal.aborted) banner("Не удалось выйти: " + errorInfo(error).detail, "error");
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

  var ready = request("/auth/me", { noCache: true })
    .then(function (data) {
      me = data;
      if (data && data.authenticated) {
        applyShell(data);
      } else {
        window.location.replace("portal.html");
      }
      return data;
    })
    .catch(function (error) {
      if (scopeAbort.signal.aborted) return null;
      banner(
        "API недоступен: " + (error.detail || error.message) + ". Проверьте, что сервер запущен.",
        "error"
      );
      return { authenticated: false, orgs: [], permissions: [] };
    });

  window.ShieldApi = {
    ready: ready,
    request: request,
    fetchPage: fetchPage,
    on: on,
    emit: emit,
    errorInfo: errorInfo,
    activeOrg: activeOrg,
    roleLabel: roleLabel,
    can: can,
    platformLabel: platformLabel,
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
      icon: icon,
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
