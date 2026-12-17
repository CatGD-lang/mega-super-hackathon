/* Раздел «Карантин»: review-события, которые ждут решения модератора.
 *
 * Экран только для просмотра на обеих платформах: решения по review
 * принимаются в боте исходного чата. Удаление с панели живёт лишь в ленте
 * сообщений (действие `delete`), поэтому здесь нет ни кнопки, ни опроса.
 * Ссылка на оригинал показывается только проверенная: для VK — точный
 * `feed_url` от сервера при наличии права `moderate`, иначе ссылки нет.
 */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;

  // Идентификаторы приходят числом или JS-safe строкой: не приводим их к
  // Number, иначе большие VK ID и CMID потеряют точность.
  function positiveId(value) {
    if (typeof value === "number") return Number.isSafeInteger(value) && value > 0;
    return typeof value === "string" && /^[1-9][0-9]*$/.test(value);
  }

  function telegramMessageLink(item, deletionUnconfirmed) {
    // У обычных групп нет ссылки t.me/c; ID супергруппы смещён на 10^12.
    // Эвристика применяется только к Telegram: у VK отрицательный ID
    // означает другую нумерацию, и подставлять её в t.me нельзя.
    if (item.platform === "vk") return null;
    if (typeof item.chat_id !== "number" || !Number.isSafeInteger(item.chat_id) ||
        item.chat_id >= -1000000000000 || !positiveId(item.message_id)) return null;
    var chatId = -item.chat_id - 1000000000000;
    var link = el("a", "btn btn-secondary btn-sm",
      deletionUnconfirmed ? "Ссылка на оригинал в Telegram" : "Открыть в Telegram");
    link.href = "https://t.me/c/" + chatId + "/" + item.message_id;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  }

  function vkFeedLink(item, me) {
    if (!api.can(me, "moderate") || typeof item.feed_url !== "string") return null;
    var url;
    try { url = new URL(item.feed_url, window.location.origin); } catch (_) { return null; }
    var query = url.searchParams;
    if (url.origin !== window.location.origin || url.pathname !== "/messages.html" ||
        url.hash || query.size !== 4 ||
        query.get("org_id") !== String(me.active_org_id) || query.get("chat_id") !== String(item.chat_id) ||
        query.get("message_id") !== String(item.message_id) || !/^[1-9]\d*$/.test(query.get("created_at"))) {
      return null;
    }
    return ui.linkButton(url.pathname + url.search, "Открыть оригинал в ленте", "secondary");
  }

  function originalLink(item, deletionUnconfirmed, me) {
    if (item.platform === "vk") return vkFeedLink(item, me);
    return telegramMessageLink(item, deletionUnconfirmed);
  }

  function ticket(item, chats, me) {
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
    tags.appendChild(ui.badge(api.platformLabel(item.platform), item.platform === "vk" ? "blue" : "slate"));
    if (item.category) {
      tags.appendChild(ui.badge(live.categoryLabel(item.category), "amber"));
    }
    var deleted = positiveId(item.auto_delete_confirmed_at);
    var deletionUnconfirmed = !deleted && typeof item.action === "string" &&
      item.action.split("+").indexOf("delete") !== -1;
    if (!deleted) tags.appendChild(ui.badge("Ожидает решения", "slate"));
    if (item.rule_title) {
      tags.appendChild(el("span", "ticket-ai", item.rule_title));
    }
    if (positiveId(item.message_id)) tags.appendChild(ui.badge("Сообщение №" + item.message_id, "slate"));
    if (deleted) tags.appendChild(ui.badge("Бот удалил сообщение", "green"));
    if (deletionUnconfirmed) tags.appendChild(ui.badge("Автоудаление не подтверждено", "amber"));
    var open = deleted ? null : originalLink(item, deletionUnconfirmed, me);
    if (open) tags.appendChild(open);
    main.appendChild(tags);

    row.appendChild(main);
    return row;
  }

  live.pages.quarantine = function (me) {
    var main = live.startPage(me, {
      permission: "quarantine",
      eyebrow: function (org) {
        return "Ручная модерация · " + org.name;
      },
      title: "Карантин сообщений",
      subtitle: "Спорные сообщения со средним риском. Экран только для просмотра: " +
        "решения принимаются в боте исходного чата.",
    });
    if (!main) return null;

    var controller = new AbortController();
    function stop() {
      if (!controller.signal.aborted) controller.abort();
      document.removeEventListener("scope-reset", stop);
    }
    document.addEventListener("scope-reset", stop);

    var chats = {};
    var list = null;
    var errorCard = null;

    var card = el("section", "card quarantine-list-card");
    var head = el("div", "card-head");
    var info = el("div");
    info.appendChild(el("h2", "", "Очередь карантина"));
    info.appendChild(el("p", "card-subtitle", "Новые сверху"));
    head.appendChild(info);
    var countLabel = "Ожидают решения: ";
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
      holder.appendChild(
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
      signal: controller.signal,
      key: function (item) {
        return item && item.id !== undefined && item.id !== null
          ? "event:" + item.id + ":" + item.created_at
          : null;
      },
      onPage: function (added, meta) {
        if (controller.signal.aborted) return;
        if (errorCard) errorCard.remove();
        errorCard = null;
        if (meta.reset) {
          holder.textContent = "";
          list = null;
        }
        added.forEach(function (item) {
          ensureList().appendChild(ticket(item, chats, me));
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
        if (controller.signal.aborted) return;
        if (!list) holder.textContent = "";
        if (errorCard) errorCard.remove();
        errorCard = live.errorCard(error);
        holder.appendChild(errorCard);
        setCount(state.loaded);
      },
    });

    main.appendChild(live.moreBar(loader));

    return api
      .request("/chats", { signal: controller.signal })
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

})();
