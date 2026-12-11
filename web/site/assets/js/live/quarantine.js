/* Раздел «Карантин»: review-события, которые ждут решения модератора. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;

  function ticket(item, chats) {
    var row = el("div", "ticket-item");

    var risk = el("div", "ticket-risk");
    risk.appendChild(live.riskBadge(item.score));
    row.appendChild(risk);

    var main = el("div", "ticket-main");

    var top = el("div", "ticket-top");
    top.appendChild(
      el("span", "ticket-sender", item.user_id ? "user " + item.user_id : "отправитель неизвестен")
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
    tags.appendChild(ui.badge("Ожидает решения", "slate"));
    if (item.rule_id) {
      tags.appendChild(el("span", "ticket-ai", "rule: " + item.rule_id));
    }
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
      subtitle: "Спорные сообщения со средним риском. Решения принимаются кнопками в Telegram-боте.",
      actions: function () {
        return [live.linkButton("journal.html", "Журнал", "secondary")];
      },
    });
    if (!main) return null;

    var chats = {};
    var list = null;

    var card = el("section", "card quarantine-list-card");
    var head = el("div", "card-head");
    var info = el("div");
    info.appendChild(el("h2", "", "Очередь карантина"));
    info.appendChild(el("p", "card-subtitle", "Новые сверху"));
    head.appendChild(info);
    var countBadge = ui.badge("Ожидают решения: 0", "slate");
    countBadge.classList.add("badge-lg");
    head.appendChild(countBadge);
    card.appendChild(head);

    var body = el("div", "card-body");
    var holder = el("div");
    body.appendChild(holder);
    card.appendChild(body);
    main.appendChild(card);

    function setCount(count) {
      var next = ui.badge("Ожидают решения: " + count, count ? "amber" : "slate");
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
    // отдаёт, ядро добирает страницы по offset, а повторы отсекает по id.
    var loader = live.section({
      path: "/quarantine",
      limit: 100,
      key: function (item) {
        return item && item.id !== undefined && item.id !== null ? "event:" + item.id : null;
      },
      onPage: function (added, meta) {
        if (meta.reset) {
          holder.textContent = "";
          list = null;
        }
        added.forEach(function (item) {
          ensureList().appendChild(ticket(item, chats));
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
        holder.textContent = "";
        list = null;
        holder.appendChild(live.errorCard(error));
        setCount(state.loaded);
      },
    });

    main.appendChild(live.moreBar(loader));

    return api
      .request("/chats")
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
