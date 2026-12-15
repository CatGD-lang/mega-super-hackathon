/* Раздел «Карантин»: review-события, которые ждут решения модератора. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;
  var stopActions = function () {};

  function positiveInt(value) {
    return Number.isSafeInteger(value) && value > 0;
  }

  function telegramMessageLink(item, deletionUnconfirmed) {
    // У обычных групп нет ссылки t.me/c; ID супергруппы смещён на 10^12.
    if (!Number.isSafeInteger(item.chat_id) || item.chat_id >= -1000000000000 ||
        !positiveInt(item.message_id)) return null;
    var chatId = -item.chat_id - 1000000000000;
    var link = el("a", "btn btn-secondary btn-sm",
      deletionUnconfirmed ? "Ссылка на оригинал в Telegram" : "Открыть в Telegram");
    link.href = "https://t.me/c/" + chatId + "/" + item.message_id;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  }

  function isSensitive(item) {
    return item.category === "SELF_HARM" ||
      (Array.isArray(item.categories) && item.categories.indexOf("SELF_HARM") !== -1) ||
      (Array.isArray(item.findings) && item.findings.some(function (finding) {
        return finding && (finding.category === "SELF_HARM" || finding.action_hint === "review_no_punish");
      }));
  }

  function actionControls(item, scope, link) {
    var controls = el("div", "ticket-tags");
    var button = el("button", "btn btn-danger btn-sm", "Удалить сообщение");
    var status = el("span");
    button.type = "button";
    status.setAttribute("role", "status");
    controls.appendChild(button);
    controls.appendChild(status);
    var actionId;
    var delay = 1500;

    function show(text, tone) {
      status.textContent = "";
      status.appendChild(ui.badge(text, tone));
    }

    function poll() {
      if (scope.signal.aborted) return;
      api.request(scope.path + "/" + actionId, { signal: scope.signal, noCache: true }).then(
        function (data) {
          if (scope.signal.aborted) return;
          if (!data || data.action_id !== actionId) {
            show("Не удалось подтвердить результат удаления", "amber");
          } else if (data.status === "succeeded" && data.outcome === "deleted") {
            if (link) link.remove();
            show("Сообщение удалено", "green");
          } else if (data.status === "succeeded" && data.outcome === "already_absent") {
            if (link) link.remove();
            show("Сообщения уже не было в чате", "slate");
          } else if (data.status === "failed") {
            show("Не удалось удалить сообщение", "red");
          } else if (data.status === "queued" || data.status === "running") {
            show("Принято в очередь — удаление не подтверждено", "amber");
            delay = 1500;
            scope.schedule(poll, delay);
          } else {
            show("Не удалось подтвердить результат удаления", "amber");
          }
        },
        function (error) {
          if (scope.signal.aborted) return;
          if (!error.status || error.status >= 500 || error.status === 429) {
            show("Статус временно недоступен — проверим снова", "amber");
            delay = Math.min(delay * 2, 30000);
            scope.schedule(poll, delay);
          } else {
            show("Не удалось проверить статус удаления", "amber");
          }
        }
      );
    }

    button.addEventListener("click", function () {
      if (button.disabled || scope.signal.aborted) return;
      if (!window.confirm("Поставить удаление этого сообщения в очередь?")) return;
      button.disabled = true;
      show("Отправляем запрос…", "slate");
      api.request(scope.path + "/delete-message", {
        method: "POST",
        body: { event_id: item.id, event_created_at: item.created_at },
        csrf: true,
        signal: scope.signal,
      }).then(
        function (data) {
          if (scope.signal.aborted) return;
          if (!data || !positiveInt(data.action_id)) {
            button.disabled = false;
            show("Нет подтверждения приёма запроса", "amber");
            return;
          }
          // И 202, и 200 (дубль) дают только ссылку; итог подтверждает GET.
          actionId = data.action_id;
          button.hidden = true;
          show("Принято в очередь — удаление не подтверждено", "amber");
          scope.schedule(poll, delay);
        },
        function (error) {
          if (scope.signal.aborted) return;
          button.disabled = false;
          if (error.status === 403) {
            show("Удаление недоступно: проверьте доступ и обновите страницу", "red");
          } else if (error.status === 404 || error.status === 409) {
            show("Это событие недоступно для удаления", "red");
          } else {
            show("Нет подтверждения приёма запроса", "amber");
          }
        }
      );
    });
    return controls;
  }

  function ticket(item, chats, scope) {
    var row = el("div", "ticket-item");

    var risk = el("div", "ticket-risk");
    risk.appendChild(live.riskBadge(item.score));
    row.appendChild(risk);

    var main = el("div", "ticket-main");

    var top = el("div", "ticket-top");
    top.appendChild(
      el("span", "ticket-sender", live.personLabel(item.full_name, item.username, item.user_id))
    );
    top.appendChild(el("span", "ticket-time", fmt.time(item.created_at)));
    main.appendChild(top);

    main.appendChild(
      el("div", "ticket-channel", live.chatName(chats, item.chat_id) + " · " + fmt.date(item.created_at))
    );

    var excerpt = el("div", "ticket-excerpt", live.trunc(item.text, 260));
    main.appendChild(excerpt);

    var tags = el("div", "ticket-tags");
    if (item.category) {
      tags.appendChild(ui.badge(live.categoryLabel(item.category), "amber"));
    }
    var deleted = positiveInt(item.auto_delete_confirmed_at);
    var deletionUnconfirmed = !deleted && typeof item.action === "string" &&
      item.action.split("+").indexOf("delete") !== -1;
    var canDelete = scope && positiveInt(item.id) && positiveInt(item.created_at) &&
      positiveInt(item.message_id) && !deleted && !isSensitive(item);
    if (!canDelete) tags.appendChild(ui.badge("Ожидает решения", "slate"));
    if (item.rule_id) {
      tags.appendChild(el("span", "ticket-ai", "rule: " + item.rule_id));
    }
    if (positiveInt(item.message_id)) tags.appendChild(ui.badge("Сообщение №" + item.message_id, "slate"));
    if (deleted) tags.appendChild(ui.badge("Бот удалил сообщение", "green"));
    if (deletionUnconfirmed) tags.appendChild(ui.badge("Автоудаление не подтверждено", "amber"));
    var open = deleted ? null : telegramMessageLink(item, deletionUnconfirmed);
    if (open) tags.appendChild(open);
    main.appendChild(tags);
    if (canDelete) main.appendChild(actionControls(item, scope, open));

    row.appendChild(main);
    return row;
  }

  live.pages.quarantine = function (me) {
    stopActions();
    var enabled = positiveInt(me.active_org_id) && api.can(me, "moderate") &&
      me.capabilities && me.capabilities.delete_message === true;
    var main = live.startPage(me, {
      permission: "quarantine",
      eyebrow: function (org) {
        return "Ручная модерация · " + org.name;
      },
      title: "Карантин сообщений",
      subtitle: enabled
        ? "Спорные сообщения со средним риском. Здесь можно запросить удаление; другие решения — в Telegram-боте."
        : "Спорные сообщения со средним риском. Решения принимаются кнопками в Telegram-боте.",
    });
    if (!main) return null;

    var scope = null;
    if (enabled) {
      var controller = new AbortController();
      var timers = new Set();
      var orgId = me.active_org_id;
      var channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("shield:active-org") : null;
      scope = {
        path: "/orgs/" + orgId + "/actions",
        signal: controller.signal,
        schedule: function (callback, delay) {
          var timer = window.setTimeout(function () {
            timers.delete(timer);
            callback();
          }, delay);
          timers.add(timer);
        },
      };
      stopActions = function stop() {
        controller.abort();
        timers.forEach(function (timer) { window.clearTimeout(timer); });
        timers.clear();
        if (channel) channel.close();
        window.removeEventListener("pagehide", stop);
        document.removeEventListener("session-expired", stop);
        stopActions = function () {};
      };
      window.addEventListener("pagehide", stopActions);
      document.addEventListener("session-expired", stopActions);
      if (channel) channel.onmessage = function (event) {
        if (event.data === orgId) return;
        stopActions();
        window.location.reload();
      };
    }

    var chats = {};
    var list = null;
    var errorCard = null;

    var card = el("section", "card quarantine-list-card");
    var head = el("div", "card-head");
    var info = el("div");
    info.appendChild(el("h2", "", "Очередь карантина"));
    info.appendChild(el("p", "card-subtitle", "Новые сверху"));
    head.appendChild(info);
    var countLabel = enabled ? "В списке: " : "Ожидают решения: ";
    var countBadge = ui.badge(countLabel + "0", "slate");
    countBadge.classList.add("badge-lg");
    head.appendChild(countBadge);
    card.appendChild(head);

    var body = el("div", "card-body");
    var holder = el("div");
    body.appendChild(holder);
    card.appendChild(body);
    main.appendChild(card);

    function setCount(count) {
      var next = ui.badge(countLabel + count, count ? "amber" : "slate");
      next.classList.add("badge-lg");
      if (countBadge.parentNode) countBadge.parentNode.replaceChild(next, countBadge);
      countBadge = next;
    }

    function ensureList() {
      if (list) return list;
      if (!scope) holder.appendChild(
        ui.notice("Очередь только для чтения: подтвердить или отклонить сообщение можно в боте.")
      );
      list = el("div", "quarantine-list");
      holder.appendChild(list);
      return list;
    }

    // Очередь тоже листается непрозрачным next_cursor: пока бэкенд курсор не
    // отдаёт, ядро добирает страницы по offset, а повторы отсекает по ключу события.
    var loader = live.section({
      path: "/quarantine",
      limit: 100,
      signal: scope && scope.signal,
      key: function (item) {
        return item && item.id !== undefined && item.id !== null
          ? "event:" + item.id + ":" + item.created_at
          : null;
      },
      onPage: function (added, meta) {
        if (scope && scope.signal.aborted) return;
        if (errorCard) errorCard.remove();
        errorCard = null;
        if (meta.reset) {
          holder.textContent = "";
          list = null;
        }
        added.forEach(function (item) {
          ensureList().appendChild(ticket(item, chats, scope));
        });
        if (!meta.state.loaded) {
          holder.appendChild(
            ui.empty(
              "Карантин пуст",
              "Сюда попадают сообщения, по которым бот не уверен: их проверяет модератор."
            )
          );
        }
        setCount(meta.state.loaded);
      },
      onError: function (error, state) {
        if (scope && scope.signal.aborted) return;
        if (!list) holder.textContent = "";
        if (errorCard) errorCard.remove();
        errorCard = live.errorCard(error);
        holder.appendChild(errorCard);
        setCount(state.loaded);
      },
    });

    main.appendChild(live.moreBar(loader));

    return api
      .request("/chats", { signal: scope && scope.signal })
      .then(function (data) {
        chats = live.chatMap(data.items);
      })
      .catch(function () {
        chats = {};
      })
      .then(function () {
        return loader.loadPage({ reset: true });
      });
  };

  window.addEventListener("pageshow", function (event) {
    // Возврат из bfcache: прежняя сессия/организация и прерванные запросы устарели.
    if (event.persisted) window.location.reload();
  });
})();
