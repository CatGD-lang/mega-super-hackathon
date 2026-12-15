/* Раздел «Сообщения»: живая лента чатов из message feed API.
 *
 * API (только для профилей с capabilities.message_feed === true):
 *   GET /api/message-feed/chats -> {items: [{chat_id, title}]}
 *   GET /api/message-feed/chats/{chat_id}/messages[?before=<message_id>&before_at=...&before_edit=...]
 *       -> {items: [...], next_before: number|null}   (новые сверху, до 100)
 *   Ответ на сообщение: reply_to_message_id + reply_to_user_id/reply_to_username
 *   (автор исходного может отсутствовать — тогда показываем только номер).
 *   Медиа отдаётся только same-origin путём /api/..., чужие адреса не грузятся.
 * Организация в URL не передаётся: сервер берёт текущую активную из сессии.
 * Поэтому при смене организации страница перезагружается, а при смене чата
 * лента стирается сразу — сообщения прошлого чата не остаются на экране.
 */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;

  var RETENTION_SECONDS = 14 * 86400;
  var ACTION_POLL_MS = 1500; // первый опрос результата действия
  var ACTION_POLL_MAX_MS = 15000; // потолок паузы опроса действия
  var ACTION_POLL_LIMIT = 10; // попыток опроса на одно действие
  var URL_PATTERN = /(https?:\/\/[^\s<>"']+)/gi;
  var URL_TAIL = ",.;:!?»\"'…";
  var URL_BRACKETS = { ")": "(", "]": "[", "}": "{" };

  var stopPage = function () {};

  function positiveInt(value) {
    return Number.isSafeInteger(value) && value > 0;
  }

  // user_id в ленте приходит строкой; действия с участником без него недоступны.
  function userIdOf(item) {
    var raw = item && item.user_id;
    if (typeof raw === "number") return positiveInt(raw) ? raw : null;
    if (typeof raw === "string" && /^[1-9][0-9]{0,18}$/.test(raw)) {
      var value = Number(raw);
      return positiveInt(value) ? value : null;
    }
    return null;
  }

  function actionPath(chatId, messageId) {
    return "/message-feed/chats/" + encodeURIComponent(String(chatId)) +
      "/messages/" + encodeURIComponent(String(messageId)) + "/actions";
  }

  function actionStatusPath(actionId) {
    return "/message-feed/actions/" + encodeURIComponent(String(actionId));
  }

  function actionDoneText(action) {
    if (action === "mute") return "Мут выдан на 1 час";
    if (action === "ban") return "Бан выдан";
    if (action === "unmute") return "Мут снят";
    if (action === "unban") return "Бан снят";
    if (action === "kick") return "Участник исключён";
    if (action === "pin") return "Сообщение закреплено";
    if (action === "unpin") return "Сообщение откреплено";
    if (action === "delete") return "Сообщение удалено";
    return "Действие выполнено";
  }

  function capability(me, key) {
    // Строка "true" раздел не включает: нужен именно boolean true.
    return Boolean(me && me.capabilities && me.capabilities[key] === true);
  }

  function chatKey(chatId) {
    return String(chatId);
  }

  function detailOf(error) {
    var info = api.errorInfo ? api.errorInfo(error) : null;
    return (info && info.detail) || (error && (error.detail || error.message)) || "неизвестная ошибка";
  }

  // --- Безопасные ссылки ------------------------------------------------
  //
  // Ссылки приходят из чужих сообщений, поэтому в DOM они попадают только
  // через textContent и атрибуты. Кликабельны лишь http(s)-адреса, а медиа —
  // только same-origin путь API: javascript:, data: и чужие домены остаются
  // текстом и не загружаются.

  function externalUrl(raw) {
    if (typeof raw !== "string") return null;
    var value = raw.trim();
    if (!/^https?:\/\//i.test(value)) return null;
    try {
      return new URL(value).href;
    } catch (error) {
      return null;
    }
  }

  // Знаки препинания в конце адреса обычно принадлежат тексту («см. https://x.ru/a.»),
  // но закрывающая скобка снимается лишь избыточная — https://ru.wikipedia.org/wiki/Foo_(bar).
  function stripUrlTail(value) {
    var url = String(value);
    var tail = "";
    for (;;) {
      var last = url.slice(-1);
      if (!last) break;
      if (URL_TAIL.indexOf(last) !== -1) {
        tail = last + tail;
        url = url.slice(0, -1);
        continue;
      }
      var opens = URL_BRACKETS[last];
      if (opens) {
        var opened = url.split(opens).length - 1;
        var closed = url.split(last).length - 1;
        if (closed > opened) {
          tail = last + tail;
          url = url.slice(0, -1);
          continue;
        }
      }
      break;
    }
    return { url: url, tail: tail };
  }

  // Автор исходного сообщения приходит отдельными полями и может быть пустым:
  // тогда остаётся только номер сообщения, на которое ответили.
  function replyLabel(item) {
    var id = "#" + item.reply_to_message_id;
    if (!item.reply_to_user_id && !item.reply_to_username && !item.reply_to_full_name) {
      return "ответ на " + id;
    }
    var author = live.personLabel(item.reply_to_full_name, item.reply_to_username, item.reply_to_user_id);
    return "ответ на " + author + " (" + id + ")";
  }

  function mediaUrl(raw) {
    if (typeof raw !== "string") return null;
    var value = raw.trim();
    if (!value) return null;
    var resolved;
    try {
      // База — /api/: относительный путь тоже считается путём API.
      resolved = new URL(value, window.location.origin + "/api/");
    } catch (error) {
      return null;
    }
    if (resolved.origin !== window.location.origin) return null;
    if (resolved.protocol !== "http:" && resolved.protocol !== "https:") return null;
    if (resolved.pathname.indexOf("/api/") !== 0) return null;
    return resolved.pathname + resolved.search;
  }

  function appendSafeText(node, text) {
    var value = text === null || text === undefined ? "" : String(text);
    if (!value.trim()) {
      node.appendChild(el("span", "feed-muted", "Без текста"));
      return;
    }
    value.split(URL_PATTERN).forEach(function (part, index) {
      if (!part) return;
      if (index % 2 === 0) {
        node.appendChild(document.createTextNode(part));
        return;
      }
      var cut = stripUrlTail(part);
      var href = externalUrl(cut.url);
      if (href) {
        var link = el("a", "feed-link", cut.url);
        link.href = href;
        link.target = "_blank";
        link.rel = "noopener noreferrer nofollow";
        node.appendChild(link);
        if (cut.tail) node.appendChild(document.createTextNode(cut.tail));
      } else {
        node.appendChild(document.createTextNode(part));
      }
    });
  }

  function identityKey(item) {
    return JSON.stringify([item.full_name, item.username, item.user_id,
      item.reply_to_full_name, item.reply_to_username, item.reply_to_user_id]);
  }

  function messageNode(item, decorate) {
    var row = el("article", "feed-message");
    row.setAttribute("data-message-id", String(item.message_id));
    row.dataset.createdAt = String(item.created_at);
    row.dataset.editId = String(item.edit_id || 0);
    row.dataset.mediaUrl = item.media_url || "";
    row.dataset.identity = identityKey(item);

    var head = el("div", "feed-message-head");
    var fullName = String(item.full_name || "").trim();
    var author = item.user_id || fullName || item.username
      ? live.personName(fullName, item.username) : "отправитель неизвестен";
    head.appendChild(el("span", "feed-author", author));
    if (fullName && item.username) head.appendChild(el("span", "feed-id", "@" + item.username));
    if (item.user_id) {
      head.appendChild(el("span", "feed-id", "ID " + item.user_id));
    }
    head.appendChild(el("span", "feed-time", fmt.dateTime(item.created_at)));
    head.appendChild(el("span", "feed-id", "#" + item.message_id));
    if (positiveInt(item.reply_to_message_id)) {
      head.appendChild(el("span", "feed-reply", replyLabel(item)));
    }
    if (item.edited === true) head.appendChild(el("span", "feed-reply feed-edited", "Отредактировано"));
    row.appendChild(head);

    if (item.via_bot_username) {
      row.appendChild(el("p", "feed-text", "via @" + item.via_bot_username));
    }
    var text = el("p", "feed-text");
    if (item.is_content_label === true) {
      var stickerLabel = "Стикер";
      if (item.text && item.text.startsWith(stickerLabel + " ")) {
        // Лента хранит метку и эмодзи стикера в одной строке.
        text.appendChild(el("em", "", stickerLabel));
        text.appendChild(document.createTextNode(item.text.slice(stickerLabel.length)));
      } else {
        text.appendChild(el("em", "", item.text));
      }
    } else {
      appendSafeText(text, item.text);
    }
    row.appendChild(text);

    if (item.media_url) {
      var src = mediaUrl(item.media_url);
      if (src) {
        var attachment = el("a", "feed-link", "Открыть вложение");
        attachment.href = src;
        attachment.target = "_blank";
        attachment.rel = "noopener noreferrer";
        row.appendChild(attachment);
        if (item.media_kind === "audio" || item.media_kind === "video") {
          var player = el(item.media_kind, "feed-media");
          player.controls = true;
          player.preload = "none";
          player.playsInline = true;
          player.addEventListener("error", function () {
            player.replaceWith(el("div", "feed-media-note",
              "Браузер не смог воспроизвести файл. Скачайте его или откройте сообщение в Telegram."));
          });
          player.src = src;
          row.appendChild(player);
          attachment.textContent = "Скачать вложение";
          attachment.removeAttribute("target");
          attachment.setAttribute("download", "");
        } else if (item.media_kind === "image" || item.media_kind === undefined) {
          var image = el("img", "feed-media");
          image.alt = "Медиа из сообщения #" + item.message_id;
          image.loading = "lazy";
          image.decoding = "async";
          image.setAttribute("referrerpolicy", "same-origin");
          image.addEventListener("error", function () {
            image.remove();
          });
          image.src = src;
          row.appendChild(image);
        }
      } else {
        row.appendChild(el("div", "feed-media-note", "Медиа по внешней ссылке не показывается"));
      }
    }

    var messageLink = externalUrl(item.message_url);
    if (messageLink) {
      var foot = el("div", "feed-foot");
      var open = el("a", "feed-link", "Открыть в Telegram");
      open.href = messageLink;
      open.target = "_blank";
      open.rel = "noopener noreferrer";
      foot.appendChild(open);
      row.appendChild(foot);
    }

    if (typeof decorate === "function") {
      var extra = decorate(item);
      if (extra) row.appendChild(extra);
    }

    return row;
  }

  live.pages.messages = function (me) {
    stopPage();

    var enabled = positiveInt(me.active_org_id) && capability(me, "message_feed");
    var main = live.startPage(me, {
      eyebrow: function (org) {
        return "Лента сообщений · " + org.name;
      },
      title: "Сообщения",
      subtitle: enabled
        ? "Сообщения чатов бота: новые сверху, лента обновляется автоматически."
        : "Раздел включается возможностью message_feed.",
    });
    if (!main) return null;

    if (!enabled) {
      var closedBody = el("div", "card-body");
      closedBody.appendChild(
        ui.empty(
          "Раздел недоступен",
          "Лента сообщений включается возможностью message_feed для активной организации. " +
            "Проверьте права и обновите страницу."
        )
      );
      closedBody.appendChild(ui.linkButton("portal.html", "Вернуться в кабинет", "secondary"));
      main.appendChild(ui.card({ title: "Сообщения закрыты", body: closedBody }));
      return null;
    }

    var feed = mountFeed(main, me);
    stopPage = feed.stop;
    return feed.ready;
  };

  // Общая лента: в обзоре ограничена интервалом, без фонового опроса.
  function mountFeed(container, me, options) {
    var bucket = options || null;
    var actionsEnabled = capability(me, "message_feed_actions");
    var orgId = me.active_org_id;

    var card = el("section", "card messages-card");
    var tabs = el("div", "tabs");
    var tabList = el("div", "tab-list");
    tabList.setAttribute("role", "tablist");
    tabList.setAttribute("aria-label", "Чаты организации");
    tabs.appendChild(tabList);
    card.appendChild(tabs);

    var head = el("div", "card-head");
    var headInfo = el("div");
    var feedTitle = el("h2", "", "Лента сообщений");
    var feedSubtitle = el("p", "card-subtitle", actionsEnabled
      ? "Выберите чат: действия с сообщениями спрашивают подтверждение и показывают итог из очереди"
      : "Выберите чат: сообщения идут новыми сверху");
    headInfo.appendChild(feedTitle);
    headInfo.appendChild(feedSubtitle);
    head.appendChild(headInfo);

    var headTools = el("div", "feed-tools");
    var refreshedBadge = ui.badge("нет данных", "slate");
    var refreshButton = el("button", "btn btn-ghost btn-sm", "Обновить");
    refreshButton.type = "button";
    headTools.appendChild(refreshedBadge);
    headTools.appendChild(refreshButton);
    head.appendChild(headTools);
    if (!bucket) card.appendChild(head);

    var body = el("div", "card-body");
    var statusSlot = el("div", "feed-status");
    statusSlot.setAttribute("role", "status");
    statusSlot.setAttribute("aria-live", "polite");
    var listSlot = el("div", "feed-list");
    listSlot.setAttribute("role", "tabpanel");
    listSlot.setAttribute("aria-label", "Сообщения чата");
    var footBar = el("div", "filter-actions");
    var moreButton = el("button", "btn btn-secondary btn-sm", "Показать ещё");
    moreButton.type = "button";
    moreButton.hidden = true;
    footBar.appendChild(moreButton);
    body.appendChild(statusSlot);
    body.appendChild(listSlot);
    body.appendChild(footBar);
    card.appendChild(body);
    container.appendChild(card);

    // --- Отмена запросов и таймеры ---------------------------------------
    var controller = new AbortController();
    var timers = new Set();
    var stream = null;
    var channel = typeof BroadcastChannel === "function"
      ? new BroadcastChannel("shield:active-org")
      : null;

    function schedule(callback, delay) {
      var timer = window.setTimeout(function () {
        timers.delete(timer);
        if (controller.signal.aborted) return;
        callback();
      }, delay);
      timers.add(timer);
      return timer;
    }

    function stop() {
      if (controller.signal.aborted) return;
      feedEpoch += 1; // поздние ответы прежней ленты уже не нужны
      controller.abort();
      closeStream();
      if (chatAbort) chatAbort.abort();
      cancelActions();
      timers.forEach(function (timer) {
        window.clearTimeout(timer);
      });
      timers.clear();
      if (channel) channel.close();
      window.removeEventListener("pagehide", stop);
      document.removeEventListener("session-expired", stop);
      if (bucket) bucket.onStop();
    }

    window.addEventListener("pagehide", stop);
    document.addEventListener("session-expired", stop);
    if (channel) {
      // Смена организации: показанное относится к прежней — перезагружаем.
      channel.onmessage = function (event) {
        if (String(event.data) === String(orgId)) return;
        stop();
        window.location.reload();
      };
    }

    // --- Состояние ленты --------------------------------------------------
    var chats = [];
    var chatsRequest = 0;
    var tabsByKey = Object.create(null);
    var activeChatId = null;
    var chatAbort = null; // отменяет запросы покинутого чата
    var feedEpoch = 0; // растёт при смене чата: поздние ответы отбрасываются
    var rendered = Object.create(null); // message_id -> узел сообщения
    var renderedCount = 0;
    var emptyNode = null;
    var nextBefore = null; // курсор «Показать ещё» (next_before)
    var deeper = false; // историю уже листали
    var lastLoadedAt = null; // секунды, как created_at

    // Действия строки живут отдельно от узла: при обновлении медиа строка
    // пересобирается, а статус принятого действия должен сохраниться.
    var actionStates = Object.create(null); // message_id -> состояние
    var punishmentsByUser = Object.create(null);
    var actionAbort = null; // отменяет POST/опрос покинутого чата
    var actionTimers = new Set();

    function setStatus(text, tone) {
      statusSlot.textContent = "";
      if (!text) return;
      if (tone === "error") statusSlot.appendChild(ui.notice(text, "warning"));
      else statusSlot.appendChild(el("p", "feed-hint", text));
    }

    function setRefreshed(at) {
      var next = ui.badge(at ? "обновлено " + fmt.time(at) : "нет данных", at ? "green" : "slate");
      next.title = at ? "Последнее успешное обновление ленты" : "Лента ещё не загружена";
      if (refreshedBadge.parentNode) refreshedBadge.parentNode.replaceChild(next, refreshedBadge);
      refreshedBadge = next;
    }

    function updateMore() {
      moreButton.hidden = nextBefore === null || renderedCount === 0;
    }

    // --- Ручные действия строки -----------------------------------------
    //
    // Кнопки есть только при message_feed_actions === true. POST лишь ставит
    // действие в очередь (202), поэтому успех показывается только после
    // GET-статуса succeeded. Опрос ограничен по числу попыток, а смена чата
    // или организации отменяет его вместе с ещё не отправленным запросом.

    function cancelActions() {
      if (actionAbort) {
        actionAbort.abort();
        actionAbort = null;
      }
      actionTimers.forEach(function (timer) {
        window.clearTimeout(timer);
      });
      actionTimers.clear();
    }

    function paintActions(key) {
      listSlot.querySelectorAll('[data-actions-for="' + key + '"]').forEach(function (box) {
        paintActionPanel(box, actionStates[key]);
      });
    }

    function actionDisabled(state, action) {
      return Boolean(state && (state.busy || state.locked ||
        (action === "pin" && state.pinned === true) ||
        (action === "unpin" && state.pinned === false)));
    }

    function paintActionPanel(box, state) {
      var status = box.querySelector(".feed-action-status");
      if (status) {
        status.textContent = "";
        if (state && state.text) {
          status.appendChild(ui.badge(state.text, state.tone || "slate"));
        }
      }
      Array.prototype.forEach.call(box.querySelectorAll("button"), function (button) {
        var kind = button.dataset.punishmentKind;
        if (kind) {
          var active = activePunishment(box.dataset.targetUser, kind);
          var label = kind === "mute" ? "Мут 1 ч" : "Бан";
          button.dataset.action = active ? "un" + kind : kind;
          if (active) {
            label = (kind === "mute" ? "Размут" : "Разбан") + remainingLabel(active.until);
          }
          if (button.textContent !== label) button.textContent = label;
        }
        button.disabled = actionDisabled(state, button.dataset.action);
      });
    }

    function activePunishment(userId, kind) {
      var active = (punishmentsByUser[userId] || {})[kind];
      return active && (active.until === null || active.until * 1000 > Date.now()) ? active : null;
    }

    function remainingLabel(until) {
      if (until === null) return " (бессрочно)";
      var minutes = Math.max(1, Math.ceil((until * 1000 - Date.now()) / 60000));
      var hours = Math.floor(minutes / 60);
      var rest = minutes % 60;
      return " (осталось " + (hours ? hours + " ч" : "") +
        (rest ? (hours ? " " : "") + rest + " мин" : "") + ")";
    }

    function refreshPunishmentButtons() {
      listSlot.querySelectorAll("[data-target-user]").forEach(function (box) {
        paintActionPanel(box, actionStates[box.dataset.actionsFor]);
      });
    }

    function rememberPunishments(items) {
      if (!actionsEnabled) return;
      items.forEach(function (item) {
        var userId = item && userIdOf(item);
        if (userId && item.punishments) punishmentsByUser[userId] = item.punishments;
      });
    }

    function updateCountdowns() {
      refreshPunishmentButtons();
      pruneExpired();
      schedule(updateCountdowns, 15000);
    }

    if (actionsEnabled) schedule(updateCountdowns, 15000);

    function setActionState(key, patch) {
      var state = actionStates[key];
      if (!state) {
        state = {};
        actionStates[key] = state;
      }
      Object.keys(patch).forEach(function (field) {
        state[field] = patch[field];
      });
      return state;
    }

    function pendingAction(key, status, text, tone) {
      setActionState(key, {
        status: status,
        text: text,
        tone: tone,
        busy: true,
        terminal: false,
      });
      paintActions(key);
    }

    function finishAction(key, status, text, tone) {
      var state = actionStates[key];
      if (!state) return;
      if (status === "succeeded") {
        if (state.action === "pin") state.pinned = true;
        if (state.action === "unpin") state.pinned = false;
      }
      setActionState(key, {
        status: status,
        text: text,
        tone: tone,
        busy: false,
        terminal: true,
        // Не продолжаем работу с удалённым сообщением или неизвестным результатом.
        locked: status === "unknown" || (status === "succeeded" && state.action === "delete"),
      });
      paintActions(key);
    }

    function confirmAction(action, item, userId) {
      var messageId = "#" + item.message_id;
      if (action === "pin") return "Закрепить сообщение " + messageId + "?";
      if (action === "unpin") return "Открепить сообщение " + messageId + "?";
      if (action === "delete") return "Удалить сообщение " + messageId + " из чата?";
      var who = live.personLabel(item.full_name, item.username, userId);
      if (action === "mute") return "Заглушить " + who + " на 1 час?";
      if (action === "ban") return "Забанить " + who + "?";
      if (action === "unmute") return "Снять мут с «" + who + "»?";
      if (action === "unban") return "Снять бан с «" + who + "»?";
      if (action === "kick") return "Исключить " + who + " из чата?";
      return "Выполнить действие " + action + "?";
    }

    function scheduleActionPoll(key, actionId, signal, delay) {
      if (controller.signal.aborted || signal.aborted) return;
      var timer = window.setTimeout(function () {
        actionTimers.delete(timer);
        if (controller.signal.aborted || signal.aborted) return;
        pollAction(key, actionId, signal, delay);
      }, delay);
      actionTimers.add(timer);
    }

    function pollAction(key, actionId, signal, delay) {
      if (controller.signal.aborted || signal.aborted) return;
      var state = actionStates[key];
      if (!state || state.actionId !== actionId) return;
      if (state.attempts >= ACTION_POLL_LIMIT) {
        finishAction(key, "unknown", "Не удалось подтвердить результат", "amber");
        return;
      }
      state.attempts += 1;
      api.request(actionStatusPath(actionId), { signal: signal, noCache: true }).then(
        function (data) {
          if (controller.signal.aborted || signal.aborted) return;
          var current = actionStates[key];
          if (!current || current.actionId !== actionId) return;
          if (!data || String(data.id) !== String(actionId)) {
            finishAction(key, "unknown", "Не удалось подтвердить результат", "amber");
            return;
          }
          var status = data.status;
          if (status === "succeeded") {
            if (current.userId && data.punishments) {
              punishmentsByUser[current.userId] = data.punishments;
              refreshPunishmentButtons();
            }
            finishAction(key, "succeeded", actionDoneText(current.action), "green");
            return;
          }
          if (status === "failed") {
            finishAction(key, "failed", "Действие не выполнено", "red");
            return;
          }
          if (status === "unknown") {
            finishAction(key, "unknown", "Результат неизвестен — проверьте чат в Telegram", "amber");
            return;
          }
          if (status === "queued" || status === "running") {
            if (current.attempts >= ACTION_POLL_LIMIT) {
              finishAction(key, "unknown", "Не удалось подтвердить результат", "amber");
              return;
            }
            if (status === "running") {
              pendingAction(key, "running", "Выполняется — результат не подтверждён", "amber");
            } else {
              pendingAction(key, "queued", "В очереди — результат не подтверждён", "amber");
            }
            scheduleActionPoll(key, actionId, signal, Math.min(delay * 2, ACTION_POLL_MAX_MS));
            return;
          }
          finishAction(key, "unknown", "Неизвестный статус действия", "amber");
        },
        function (error) {
          if (controller.signal.aborted || signal.aborted) return;
          var current = actionStates[key];
          if (!current || current.actionId !== actionId) return;
          var info = api.errorInfo ? api.errorInfo(error) : null;
          var code = info && info.status;
          // Временная ошибка не означает провал: повторяем в пределах лимита.
          if (!code || code >= 500 || code === 429) {
            if (current.attempts >= ACTION_POLL_LIMIT) {
              finishAction(key, "unknown", "Не удалось подтвердить результат", "amber");
              return;
            }
            pendingAction(key, "unknown", "Статус временно недоступен — проверим снова", "amber");
            scheduleActionPoll(key, actionId, signal, Math.min(delay * 2, ACTION_POLL_MAX_MS));
            return;
          }
          finishAction(key, "unknown", "Не удалось проверить статус действия", "amber");
        }
      );
    }

    function runAction(action, item, userId, chatId, key, signal, punishmentId) {
      var state = actionStates[key];
      if (actionDisabled(state, action)) return;
      if (controller.signal.aborted || signal.aborted) return;
      if (activeChatId === null || chatKey(activeChatId) !== chatKey(chatId)) return;
      if (!window.confirm(confirmAction(action, item, userId))) return;
      if (controller.signal.aborted || signal.aborted) return;
      if (activeChatId === null || chatKey(activeChatId) !== chatKey(chatId)) return;

      setActionState(key, {
        action: action,
        userId: userId,
        status: "sending",
        text: "Отправляем запрос…",
        tone: "slate",
        busy: true,
        terminal: false,
        locked: false,
        actionId: "",
        attempts: 0,
      });
      paintActions(key);

      api.request(actionPath(chatId, item.message_id), {
        method: "POST",
        body: punishmentId ? { action: action, punishment_id: punishmentId } : { action: action },
        csrf: true,
        signal: signal,
      }).then(
        function (data) {
          if (controller.signal.aborted || signal.aborted) return;
          var actionId = data && typeof data.id === "string" ? data.id : "";
          if (!actionId) {
            // Без id опросить нечего: приём не подтверждён, успеха не показываем.
            finishAction(key, "unknown", "Нет подтверждения приёма: результат неизвестен", "amber");
            return;
          }
          setActionState(key, { actionId: actionId, attempts: 0 });
          if (data.status === "running") {
            pendingAction(key, "running", "Выполняется — результат не подтверждён", "amber");
          } else {
            pendingAction(key, "queued", "В очереди — результат не подтверждён", "amber");
          }
          scheduleActionPoll(key, actionId, signal, ACTION_POLL_MS);
        },
        function (error) {
          if (controller.signal.aborted || signal.aborted) return;
          var info = api.errorInfo ? api.errorInfo(error) : null;
          var code = info && info.status;
          if (code === 403) {
            finishAction(key, "failed", "Действие недоступно: проверьте права", "red");
          } else if (code === 404) {
            finishAction(key, "failed", "Сообщение или чат не найдены", "red");
          } else if (code === 409) {
            finishAction(key, "failed", info.detail || "Действие уже выполняется", "red");
            if (punishmentId) loadHead();
          } else if (code === 400 || code === 422) {
            finishAction(key, "failed", "Запрос действия отклонён", "red");
          } else {
            // Ответ потерян: сервер мог принять действие, повтор опасен.
            finishAction(key, "unknown", "Нет подтверждения приёма: результат неизвестен", "amber");
          }
        }
      );
    }

    function actionPanel(item, chatId) {
      if (!actionsEnabled || !item || !positiveInt(item.message_id)) return null;
      var key = String(item.message_id);
      var userId = userIdOf(item);
      var signal = actionAbort ? actionAbort.signal : controller.signal;
      var state = actionStates[key];

      var wrap = el("div", "feed-foot feed-actions");
      wrap.setAttribute("data-actions-for", key);
      if (userId) wrap.dataset.targetUser = userId;
      var bar = el("div", "ticket-tags");
      var status = el("span", "feed-action-status");
      status.setAttribute("role", "status");
      bar.appendChild(status);
      wrap.appendChild(bar);

      function addButton(action, label, kind, punishmentKind) {
        var button = el("button", "btn btn-sm " + (kind || "btn-ghost") + " feed-action", label);
        button.type = "button";
        button.setAttribute("data-action", action);
        if (punishmentKind) button.dataset.punishmentKind = punishmentKind;
        button.addEventListener("click", function () {
          var selected = button.dataset.action;
          var releasing = selected === "unmute" || selected === "unban";
          var active = releasing && activePunishment(userId, punishmentKind);
          if (releasing && !active) {
            refreshPunishmentButtons();
            return;
          }
          runAction(selected, item, userId, chatId, key, signal, active && active.id);
        });
        bar.insertBefore(button, status);
      }

      // Действия с участником — только когда известен user_id.
      if (userId) {
        addButton("mute", "Мут 1 ч", "btn-ghost", "mute");
        addButton("ban", "Бан", "btn-danger-outline", "ban");
        addButton("kick", "Кик", "btn-ghost");
      }
      addButton("pin", "Закрепить", "btn-ghost");
      addButton("unpin", "Открепить", "btn-ghost");
      addButton("delete", "Удалить", "btn-danger-outline");

      paintActionPanel(wrap, state);
      return wrap;
    }

    function actionDecorator(chatId) {
      if (!actionsEnabled) return null;
      return function (item) {
        return actionPanel(item, chatId);
      };
    }

    function pruneExpired() {
      var cutoff = Math.floor(Date.now() / 1000) - RETENTION_SECONDS;
      var expired = new Set();
      Object.keys(rendered).forEach(function (key) {
        var node = rendered[key];
        if (Number(node.dataset.createdAt) > cutoff) return;
        expired.add(node.dataset.messageId);
        node.remove();
        delete rendered[key];
        renderedCount -= 1;
      });
      if (expired.size) {
        Object.keys(rendered).forEach(function (key) {
          expired.delete(rendered[key].dataset.messageId);
        });
        expired.forEach(function (key) { delete actionStates[key]; });
      }
    }

    function clearFeed(title, text) {
      listSlot.textContent = "";
      rendered = Object.create(null);
      renderedCount = 0;
      emptyNode = null;
      if (title) {
        emptyNode = ui.empty(title, text);
        emptyNode.classList.add("feed-empty");
        listSlot.appendChild(emptyNode);
      }
    }

    function markEmpty() {
      if (emptyNode && renderedCount) {
        emptyNode.remove();
        emptyNode = null;
      }
    }

    function prepend(items, decorate) {
      var position = listSlot.firstElementChild;
      var added = 0;
      items.forEach(function (item) {
        if (!item || !positiveInt(item.message_id)) return;
        var key = entryKey(item);
        if (rendered[key]) {
          if ((item.media_url && rendered[key].dataset.mediaUrl !== item.media_url) ||
              rendered[key].dataset.identity !== identityKey(item)) {
            // Строка пересобирается, но состояние действия берётся из
            // actionStates и переносится в новый узел.
            var updated = messageNode(item.media_url ? item : Object.assign({}, item, {
              media_url: rendered[key].dataset.mediaUrl,
            }), decorate);
            if (position === rendered[key]) position = updated;
            rendered[key].replaceWith(updated);
            rendered[key] = updated;
          }
          return;
        }
        var node = messageNode(item, decorate);
        rendered[key] = node;
        while (position && entryOrder(position, node) > 0) position = position.nextElementSibling;
        listSlot.insertBefore(node, position);
        added += 1;
      });
      if (!added) return 0;
      markEmpty();
      renderedCount += added;
      return added;
    }

    function appendOlder(items, decorate) {
      var fragment = document.createDocumentFragment();
      var added = 0;
      items.forEach(function (item) {
        if (!item || !positiveInt(item.message_id)) return;
        var key = entryKey(item);
        if (rendered[key]) return;
        var node = messageNode(item, decorate);
        rendered[key] = node;
        fragment.appendChild(node);
        added += 1;
      });
      if (!added) return 0;
      markEmpty();
      listSlot.appendChild(fragment);
      renderedCount += added;
      return added;
    }

    function entryKey(item) {
      return item.edit_id ? "edit:" + item.edit_id : String(item.message_id);
    }

    function entryOrder(a, b) {
      return Number(a.dataset.createdAt) - Number(b.dataset.createdAt) ||
        Number(a.dataset.messageId) - Number(b.dataset.messageId) ||
        Number(a.dataset.editId) - Number(b.dataset.editId);
    }

    function nextCursor(data) {
      if (!data || !positiveInt(data.next_before)) return null;
      var query = "?before=" + encodeURIComponent(String(data.next_before));
      if (Number.isInteger(data.next_before_at)) {
        query += "&before_at=" + data.next_before_at + "&before_edit=" + (data.next_before_edit || 0);
      }
      return query;
    }

    function feedPath(chatId, before) {
      var path = "/message-feed/chats/" + encodeURIComponent(String(chatId)) + "/messages";
      if (bucket) {
        return path + "?bucket_start=" + bucket.start + "&bucket_end=" + bucket.end +
          "&limit=30" + (before ? "&" + before.slice(1) : "");
      }
      return path + (before || "");
    }

    function findChat(chatId) {
      var key = chatKey(chatId);
      for (var i = 0; i < chats.length; i += 1) {
        if (chatKey(chats[i].chat_id) === key) return chats[i];
      }
      return null;
    }

    function makeTab(chat) {
      var title = chat.title || String(chat.chat_id);
      var button = el("button", "tab", title);
      button.type = "button";
      button.setAttribute("role", "tab");
      button.setAttribute("aria-selected", "false");
      button.setAttribute("data-chat-id", String(chat.chat_id));
      button.title = title;
      button.addEventListener("click", function () {
        if (tabsByKey[chatKey(chat.chat_id)] !== button) return;
        selectChat(chat.chat_id);
      });
      return button;
    }

    function markTabs() {
      Object.keys(tabsByKey).forEach(function (key) {
        var button = tabsByKey[key];
        var active = activeChatId !== null && key === chatKey(activeChatId);
        button.className = "tab" + (active ? " active" : "");
        button.setAttribute("aria-selected", active ? "true" : "false");
        button.tabIndex = active || activeChatId === null ? 0 : -1;
      });
    }

    function syncTabs() {
      var seen = Object.create(null);
      chats.forEach(function (chat, index) {
        var key = chatKey(chat.chat_id);
        seen[key] = true;
        var button = tabsByKey[key];
        if (!button) {
          button = makeTab(chat);
          tabsByKey[key] = button;
        }
        var title = chat.title || String(chat.chat_id);
        if (button.textContent !== title) {
          button.textContent = title;
          button.title = title;
        }
        // Не переставляем неизменившиеся кнопки: иначе фоновый запрос сбивает фокус.
        var current = tabList.children[index] || null;
        if (current !== button) tabList.insertBefore(button, current);
      });
      Object.keys(tabsByKey).forEach(function (key) {
        if (seen[key]) return;
        var button = tabsByKey[key];
        if (button.parentNode) button.remove();
        delete tabsByKey[key];
      });
      markTabs();
    }

    function selectChat(chatId) {
      var before = activeChatId;
      activeChatId = chatId;
      feedEpoch += 1;
      closeStream();
      if (chatAbort) chatAbort.abort();
      chatAbort = new AbortController();
      // Действия прежнего чата больше не нужны: отменяем POST и опрос.
      cancelActions();
      actionAbort = new AbortController();
      actionStates = Object.create(null);
      punishmentsByUser = Object.create(null);
      nextBefore = null;
      moreButton.disabled = false;
      if (bucket) bucket.onTotal(null);
      deeper = false;
      lastLoadedAt = null;
      // Ленту чистим сразу: сообщения прошлого чата не должны оставаться.
      clearFeed();
      markTabs();
      var chat = findChat(chatId);
      feedTitle.textContent = chat && chat.title ? chat.title : "Чат " + String(chatId);
      setRefreshed(null);
      setStatus(before === chatId ? "" : "Загружаем сообщения…");
      updateMore();
      var initial = loadHead();
      if (!bucket) openStream(chatId, initial);
      return initial;
    }

    function closeStream() {
      if (stream) stream.close();
      stream = null;
    }

    function openStream(chatId, initial) {
      if (typeof window.EventSource !== "function") return;
      var base = document.documentElement.getAttribute("data-api") || "/api";
      var url = new URL(base + "/messages/stream", window.location.href);
      if (url.origin !== window.location.origin) return;
      url.searchParams.set("chat_id", String(chatId));
      var source = new window.EventSource(url.href);
      stream = source;
      function current() { return stream === source && !controller.signal.aborted; }
      var refreshing = false;
      function refreshHead() {
        if (!current() || refreshing || document.hidden) return;
        refreshing = true;
        initial.then(function () { if (current()) return loadHead(); }).finally(function () {
          refreshing = false;
        });
      }
      // Subscribe before reading the head so writes between the two are not lost.
      source.addEventListener("ready", refreshHead);
      source.addEventListener("refresh", refreshHead);
      source.addEventListener("entry", function (event) {
        if (!current()) return;
        var item;
        try { item = JSON.parse(event.data); } catch (_) { return; }
        if (!item || chatKey(item.chat_id) !== chatKey(chatId) || !positiveInt(item.message_id)) return;
        rememberPunishments([item]);
        prepend([item], actionDecorator(chatId));
        refreshPunishmentButtons();
        pruneExpired();
        lastLoadedAt = Math.floor(Date.now() / 1000);
        setRefreshed(lastLoadedAt);
        setStatus("");
      });
      source.addEventListener("access-revoked", function () {
        if (!current()) return;
        closeStream();
        feedEpoch += 1;
        if (chatAbort) chatAbort.abort();
        cancelActions();
        activeChatId = null;
        nextBefore = null;
        clearFeed();
        updateMore();
        loadChats();
      });
      source.onerror = function () {
        if (!current()) return;
        if (source.readyState === window.EventSource.CLOSED) {
          closeStream();
          // Recheck access before keeping anything from the previous session.
          loadHead().then(function (loaded) {
            if (loaded && !stream && chatKey(activeChatId) === chatKey(chatId)) {
              setStatus("Обновление в реальном времени недоступно. Можно нажать «Обновить».", "error");
            }
          });
        } else {
          setStatus("Связь с лентой прервана. Переподключаемся…", "error");
        }
      };
    }

    function loadHead() {
      var chatId = activeChatId;
      if (chatId === null || chatId === undefined) return Promise.resolve();
      var signal = chatAbort ? chatAbort.signal : controller.signal;
      var token = feedEpoch;
      return api.request(feedPath(chatId, null), { signal: signal, noCache: true }).then(
        function (data) {
          if (signal.aborted || token !== feedEpoch) return;
          var items = Array.isArray(data && data.items) ? data.items : [];
          if (bucket) bucket.onTotal(data.total);
          rememberPunishments(items);
          prepend(items, actionDecorator(chatId));
          refreshPunishmentButtons();
          pruneExpired();
          if (!deeper) nextBefore = nextCursor(data);
          if (!renderedCount) {
            clearFeed("Сообщений нет", bucket ? "Нет сохранённых проверенных сообщений за этот период."
              : "Бот ещё не видел сообщений в этом чате.");
          }
          lastLoadedAt = Math.floor(Date.now() / 1000);
          setRefreshed(lastLoadedAt);
          setStatus("");
          updateMore();
          return true;
        },
        function (error) {
          if (signal.aborted || token !== feedEpoch) return;
          pruneExpired();
          refreshPunishmentButtons();
          if (error && (error.status === 401 || error.status === 403 || error.status === 404)) {
            nextBefore = null;
            deeper = false;
            setRefreshed(null);
            clearFeed();
          }
          if (renderedCount) {
            // Обновление не прошло: показываем время последних данных, а не «сейчас».
            setStatus(
              "Не удалось обновить ленту: " + detailOf(error) + ". Показаны сообщения за " +
                fmt.dateTime(lastLoadedAt) + ".",
              "error"
            );
          } else {
            clearFeed("Лента не загрузилась", detailOf(error) +
               (bucket ? ". Откройте окно ещё раз, чтобы повторить запрос." : ". Нажмите «Обновить»."));
            setStatus("Не удалось получить сообщения чата: " + detailOf(error) + ".", "error");
          }
          updateMore();
        }
      );
    }

    function loadMore() {
      if (activeChatId === null || nextBefore === null || moreButton.disabled) return Promise.resolve();
      var signal = chatAbort ? chatAbort.signal : controller.signal;
      var token = feedEpoch;
      moreButton.disabled = true;
      return api.request(feedPath(activeChatId, nextBefore), { signal: signal, noCache: true }).then(
        function (data) {
          if (signal.aborted || token !== feedEpoch) return;
          var items = Array.isArray(data && data.items) ? data.items : [];
          rememberPunishments(items);
          appendOlder(items, actionDecorator(activeChatId));
          refreshPunishmentButtons();
          deeper = true;
          nextBefore = nextCursor(data);
          setStatus("");
        },
        function (error) {
          if (signal.aborted || token !== feedEpoch) return;
          if (error && (error.status === 401 || error.status === 403 || error.status === 404)) {
            nextBefore = null;
            clearFeed();
            if (bucket) bucket.onTotal(null);
          }
          setStatus("Не удалось догрузить историю: " + detailOf(error) + ".", "error");
        }
      ).then(function () {
        if (signal.aborted || token !== feedEpoch) return;
        moreButton.disabled = false;
        updateMore();
      });
    }

    function clearActiveChat() {
      activeChatId = null;
      feedEpoch += 1;
      closeStream();
      if (chatAbort) chatAbort.abort();
      cancelActions();
      nextBefore = null;
      deeper = false;
      lastLoadedAt = null;
      feedTitle.textContent = "Лента сообщений";
      setRefreshed(null);
      updateMore();
    }

    function loadChats(quiet) {
      var token = ++chatsRequest;
      return api.request("/message-feed/chats", { signal: controller.signal, noCache: true }).then(
        function (data) {
          if (controller.signal.aborted || token !== chatsRequest) return;
          var items = Array.isArray(data && data.items) ? data.items : [];
          chats = items.filter(function (chat) {
            return chat && chat.chat_id !== undefined && chat.chat_id !== null &&
              String(chat.chat_id) !== "";
          }).map(function (chat) {
            return {
              chat_id: chat.chat_id,
              title: typeof chat.title === "string" ? chat.title : "",
            };
          });
          syncTabs();
          if (!chats.length) {
            if (bucket) bucket.onTotal(0);
            clearActiveChat();
            clearFeed("Чатов нет", "Добавьте бота в группу с аккаунта владельца организации.");
            setStatus("");
            return;
          }
          var stillThere = activeChatId !== null && chats.some(function (chat) {
            return chatKey(chat.chat_id) === chatKey(activeChatId);
          });
          // Активного чата больше нет в выдаче: его сообщения не показываем.
          if (!stillThere) return selectChat(chats[0].chat_id);
        },
        function (error) {
          if (controller.signal.aborted || token !== chatsRequest) return;
          if (error && (error.status === 401 || error.status === 403)) {
            chats = [];
            syncTabs();
            clearActiveChat();
          } else if (quiet) {
            return;
          }
          if (!chats.length) {
            clearFeed("Чаты не загрузились", detailOf(error) +
              (bucket ? ". Откройте окно ещё раз, чтобы повторить запрос." : ". Нажмите «Обновить»."));
            activeChatId = null;
            nextBefore = null;
            setRefreshed(null);
          }
          setStatus("Не удалось получить список чатов: " + detailOf(error) + ".", "error");
          updateMore();
        }
      );
    }

    refreshButton.addEventListener("click", function () {
      if (refreshButton.disabled) return;
      refreshButton.disabled = true;
      var token = feedEpoch;
      loadChats().then(function () {
        if (controller.signal.aborted || feedEpoch !== token) return null;
        var initial = loadHead();
        if (!stream && activeChatId !== null) openStream(activeChatId, initial);
        return initial;
      }).then(function () {
        refreshButton.disabled = false;
      }, function () {
        refreshButton.disabled = false;
      });
    });

    moreButton.addEventListener("click", function () {
      loadMore();
    });

    function watchChats() {
      if (controller.signal.aborted) return;
      schedule(function () {
        // SSE belongs to one chat; the list can change even without an open stream.
        if (document.hidden || refreshButton.disabled) return watchChats();
        loadChats(true).finally(watchChats);
      }, 5000);
    }

    var ready = loadChats();
    if (!bucket) ready.finally(watchChats);
    return { stop: stop, ready: ready };
  }

  live.mountMessageFeed = mountFeed;

  window.addEventListener("pageshow", function (event) {
    // Возврат из bfcache: прежняя сессия/организация и прерванные запросы устарели.
    if (event.persisted) window.location.reload();
  });
})();
