/* Ядро live-режима разделов сайта Phylax Chat Manager.
 *
 * Работает только для реальной сессии портала (cookie portal_sid).
 * Без неё shield-api уводит на вход, поэтому статическая разметка
 * страницы видна лишь в момент загрузки.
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
    PRIVACY: "Разглашение личных данных",
    SPAM: "Спам и реклама",
    SUSPICIOUS: "Подозрительное",
    MANUAL: "Ручная модерация",
    LOCKDOWN: "Защита чата",
    STAFF: "Команда чата",
  };

  var MODE_LABELS = { off: "Выключен", review: "Ручной", auto: "Авто" };

  function roleLabel(key) {
    return ROLE_LABELS[key] || (key ? "Пользовательская роль" : "Участник");
  }

  function categoryLabel(code) {
    if (!code) return "—";
    return CATEGORY_LABELS[String(code).toUpperCase()] || "Другая категория";
  }

  function modeLabel(mode) {
    return MODE_LABELS[mode] || "—";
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
    var info = api.errorInfo ? api.errorInfo(error) : null;
    var detail = info ? info.detail : (error && (error.detail || error.message)) || "неизвестная ошибка";
    var body = el("div", "card-body");
    var text = "API вернул: " + detail + ".";
    // ProblemDetail: код и заголовок помогают понять, чья это ошибка.
    if (info && info.status) {
      text += " Код " + info.status + (info.title ? " — " + info.title : "") + ".";
    }
    text += " Проверьте, что сервер запущен и база доступна.";
    body.appendChild(ui.notice(text, "warning"));
    return ui.card({ title: "Не удалось загрузить данные", body: body });
  }

  function loading(main) {
    var node = el("div", "live-loading");
    node.appendChild(el("span", "live-loading-dot"));
    node.appendChild(document.createTextNode("Загружаем данные…"));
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
    if (options.permission && !api.can(me, options.permission)) {
      main.appendChild(forbiddenCard(me));
      return null;
    }
    main.appendChild(
      ui.pageHead({
        eyebrow: resolveText(options.eyebrow, org),
        title: resolveText(options.title, org),
        subtitle: resolveText(options.subtitle, org),
        actions: options.actions ? options.actions(org, me) : null,
      })
    );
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
        if (error.name !== "AbortError") main.appendChild(errorCard(error));
        return null;
      });
  }

  // --- Постраничная подгрузка по непрозрачному курсору -------------------
  //
  // Бэкенд отдаёт конверт Page {items, next_cursor, total} (web/schemas.py).
  // next_cursor — непрозрачная base64url-строка (app/db/cursor.py, формат
  // {"k": [...]}): клиент её не разбирает, а возвращает на бэкенд как есть в
  // параметре after. next_cursor === null — конец списка, тогда триггер
  // «Показать ещё» скрывается.
  //
  // Если эндпоинт курсор пока не отдаёт (в ответе нет поля next_cursor),
  // раздел добирает страницы старым offset+limit по полю total — кнопка
  // остаётся рабочей до миграции бэкенда и сама переключается на курсор.
  // Повторы отсекаются по ключу элемента, поэтому «Показать ещё» не даёт
  // дублей, даже если бэкенд проигнорировал курсор.

  var DEFAULT_PAGE_SIZE = 50;

  function section(options) {
    options = options || {};
    var path = options.path;
    var limit = Number(options.limit || options.pageSize) || DEFAULT_PAGE_SIZE;
    var seen = Object.create(null);
    var listeners = [];
    var generation = 0;

    var state = {
      cursor: null,
      offset: 0,
      total: null,
      loaded: 0,
      pages: 0,
      done: false,
      loading: false,
      legacy: false,
      error: null,
    };

    function keyOf(item, index) {
      var key = null;
      if (typeof options.key === "function") {
        key = options.key(item, index);
      } else if (item && item.id !== undefined && item.id !== null) {
        key = "id:" + item.id;
      } else if (item && item.user_id !== undefined && item.user_id !== null) {
        key = "u:" + (item.chat_id === undefined ? "" : item.chat_id) + ":" + item.user_id;
      }
      if (key === undefined || key === null) return "p" + state.pages + ":" + index;
      return String(key);
    }

    function extraQuery() {
      var extra = options.query;
      if (typeof extra === "function") extra = extra();
      return extra || {};
    }

    function notify() {
      listeners.forEach(function (listener) {
        try {
          listener(state);
        } catch (error) {
          // Подписчик не должен ломать загрузку.
        }
      });
    }

    function resetState() {
      state.cursor = null;
      state.offset = 0;
      state.total = null;
      state.loaded = 0;
      state.pages = 0;
      state.done = false;
      state.error = null;
      seen = Object.create(null);
    }

    function absorb(page) {
      var items = (page && page.items) || [];
      var added = [];
      items.forEach(function (item, index) {
        var key = keyOf(item, index);
        if (seen[key]) return;
        seen[key] = true;
        added.push(item);
      });
      state.pages += 1;
      state.offset += items.length;
      state.loaded += added.length;
      if (page && page.total !== null && page.total !== undefined) state.total = page.total;
      state.cursor = (page && page.next_cursor) || null;
      state.legacy = Boolean(page && page.legacy);
      // Конец списка: сервер не дал продолжения, страница пустая или целиком
      // состоит из уже показанных строк (бэкенд не понял курсор/офсет).
      state.done = !(page && page.hasMore) || items.length === 0 || added.length === 0;
      return added;
    }

    function loadPage(opts) {
      if (options.signal && options.signal.aborted) return Promise.resolve(state);
      var reset = Boolean(opts && opts.reset);
      if (!reset && (state.loading || state.done)) return Promise.resolve(state);
      if (reset) resetState();
      var requestGeneration = ++generation;

      var params = { limit: limit, query: extraQuery(), signal: options.signal };
      if (state.cursor) {
        params.after = state.cursor; // курсор передаётся как есть
      } else if (state.offset > 0) {
        params.offset = state.offset; // старый бэкенд: offset+limit
      }

      state.loading = true;
      state.error = null;
      notify();
      if (typeof options.onLoading === "function") options.onLoading(true, state);

      return api.fetchPage(path, params).then(
        function (page) {
          if (requestGeneration !== generation) return state;
          var added = absorb(page || { items: [], hasMore: false });
          state.loading = false;
          if (typeof options.onPage === "function") {
            try {
              options.onPage(added, { state: state, page: page, reset: reset });
            } catch (error) {
              // Ошибка рендера не должна ломать состояние пагинации.
            }
          }
          if (typeof options.onLoading === "function") options.onLoading(false, state);
          notify();
          return state;
        },
        function (error) {
          if (requestGeneration !== generation) return state;
          state.loading = false;
          state.error = error;
          // 401 уже обработан в shield-api (событие session-expired): ядро
          // уводит на вход, поэтому карточку ошибки не рисуем.
          if (!(error && error.isAuth) && !(options.signal && options.signal.aborted) &&
              typeof options.onError === "function") {
            options.onError(error, state);
          }
          if (typeof options.onLoading === "function") options.onLoading(false, state);
          notify();
          return state;
        }
      );
    }

    return {
      path: path,
      limit: limit,
      state: state,
      loadPage: loadPage,
      reset: function () {
        return loadPage({ reset: true });
      },
      onChange: function (listener) {
        if (typeof listener !== "function") return function () {};
        listeners.push(listener);
        return function () {
          var index = listeners.indexOf(listener);
          if (index !== -1) listeners.splice(index, 1);
        };
      },
    };
  }

  // Кнопка «Показать ещё»: скрывается, когда курсор кончился (next_cursor
  // === null) или данных ещё нет. Визуально — те же классы, что и раньше.
  function moreBar(loader, text) {
    var label = text || "Показать ещё";
    var wrap = el("div", "filter-actions");
    var button = el("button", "btn btn-secondary btn-sm", label);
    button.type = "button";
    button.hidden = true;
    wrap.appendChild(button);

    button.addEventListener("click", function () {
      if (button.disabled) return;
      loader.loadPage();
    });

    loader.onChange(function (state) {
      button.hidden = state.done || state.loaded === 0;
      button.disabled = Boolean(state.loading);
      button.className = "btn btn-secondary btn-sm" + (state.loading ? " is-loading" : "");
    });

    return wrap;
  }

  function cell(mainText, subText) {
    var td = el("td");
    td.appendChild(el("div", "cell-main", mainText === null || mainText === undefined ? "—" : mainText));
    if (subText !== undefined && subText !== null && subText !== "") {
      td.appendChild(el("div", "cell-sub", subText));
    }
    return td;
  }

  function statCard(label, value, foot, tone, iconName) {
    return ui.kpi(label, value, foot, tone, iconName);
  }

  function chatMap(chats) {
    var map = Object.create(null);
    (chats || []).forEach(function (chat) {
      map[String(chat.chat_id)] = chat;
    });
    return map;
  }

  function chatName(map, chatId) {
    var chat = map[String(chatId)];
    return chat ? chat.title || String(chatId) : "Чат " + chatId;
  }

  function pageName() {
    return document.body.getAttribute("data-page") || "";
  }

  function personName(name, username) {
    return String(name || "").trim() || (username ? "@" + username : "Имя неизвестно");
  }

  function personLabel(name, username, id) {
    if (!name && !username && !id) return "отправитель неизвестен";
    var fullName = String(name || "").trim();
    return personName(fullName, username) + (fullName && username ? " · @" + username : "")
      + (id ? " · ID " + id : "");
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
    section: section,
    moreBar: moreBar,
    loadPage: function (loader, opts) {
      return loader.loadPage(opts || {});
    },
    loading: loading,
    cell: cell,
    statCard: statCard,
    chatMap: chatMap,
    chatName: chatName,
    personName: personName,
    personLabel: personLabel,
    errorCard: errorCard,
    notice: ui.notice,
    linkButton: ui.linkButton,
  };

  window.ShieldLive = live;

  // --- Протухшая сессия --------------------------------------------------
  //
  // shield-api шлёт событие session-expired на любой 401 (кроме попыток
  // входа). Ядро показывает короткое пояснение и уводит на страницу входа
  // portal.html — повторная авторизация тем же кодом входа.
  var sessionRedirecting = false;

  function onSessionExpired() {
    if (sessionRedirecting) return;
    sessionRedirecting = true;
    var main = document.getElementById("main-content");
    if (main) {
      main.insertBefore(
        api.ui.notice(
          "Сессия истекла. Сейчас откроем страницу входа — войдите снова.",
          "warning"
        ),
        main.firstChild
      );
    }
    window.setTimeout(function () {
      window.location.replace("portal.html?expired=1");
    }, 600);
  }

  if (typeof api.on === "function") api.on("session-expired", onSessionExpired);
  document.addEventListener("session-expired", onSessionExpired);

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
