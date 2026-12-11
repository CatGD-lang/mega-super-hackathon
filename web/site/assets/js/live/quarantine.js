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

    return live.load(main, "/quarantine", function (data) {
      var items = data.items || [];
      var countBadge = ui.badge(String(items.length) + " ожидают решения", items.length ? "amber" : "slate");
      countBadge.classList.add("badge-lg");

      var card = el("section", "card quarantine-list-card");
      var head = el("div", "card-head");
      var info = el("div");
      info.appendChild(el("h2", "", "Очередь карантина"));
      info.appendChild(el("p", "card-subtitle", "Новые сверху · всего " + items.length));
      head.appendChild(info);
      head.appendChild(countBadge);
      card.appendChild(head);

      var body = el("div", "card-body");
      if (!items.length) {
        body.appendChild(
          ui.empty(
            "Карантин пуст",
            "Сюда попадают сообщения, по которым бот не уверен: их проверяет модератор."
          )
        );
      } else {
        body.appendChild(ui.notice("Очередь только для чтения: подтвердить или отклонить сообщение можно в боте."));
        var list = el("div", "quarantine-list");
        api.request("/chats").then(function (chatsData) {
          var chats = live.chatMap(chatsData.items);
          items.forEach(function (item) {
            list.appendChild(ticket(item, chats));
          });
        }).catch(function () {
          items.forEach(function (item) {
            list.appendChild(ticket(item, {}));
          });
        });
        body.appendChild(list);
      }
      card.appendChild(body);
      main.appendChild(card);
    });
  };
})();
