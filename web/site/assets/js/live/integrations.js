/* Раздел «Интеграции»: состояние базы, чаты организации и вебхуки. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;

  function healthCard() {
    var body = el("div", "card-body");
    body.appendChild(el("p", "text-secondary", "Проверяем соединение с базой бота…"));
    var card = ui.card({ title: "Состояние сервиса", subtitle: "GET /api/health", body: body });
    api
      .request("/health")
      .then(function (data) {
        body.textContent = "";
        var row = el("div", "filter-summary");
        row.appendChild(ui.badge(data.status === "ok" ? "База доступна" : "Есть проблемы", data.status === "ok" ? "green" : "red"));
        row.appendChild(el("span", "cell-sub", "Проверено: " + fmt.dateTime(data.generated_at)));
        body.appendChild(row);
        body.appendChild(
          el(
            "p",
            "cell-sub",
            "Счётчики по таблицам здесь не показываем: в кабинете видны только данные вашей организации."
          )
        );
      })
      .catch(function (error) {
        body.textContent = "";
        body.appendChild(ui.notice("База недоступна: " + ((error && (error.detail || error.message)) || "ошибка") + ".", "warning"));
      });
    return card;
  }

  function summaryCard() {
    var body = el("div", "card-body");
    body.appendChild(el("p", "text-secondary", "Считаем сводку организации…"));
    var card = ui.card({ title: "Сводка организации", subtitle: "За 14 дней", body: body });
    api
      .request("/dashboard?days=14")
      .then(function (data) {
        body.textContent = "";
        var kpis = data.kpis || {};
        body.appendChild(
          ui.table(
            ["Показатель", "Значение"],
            [
              ["Чатов привязано", fmt.number(kpis.chats_total || 0)],
              ["Проверено сообщений", fmt.number(kpis.events_total || 0)],
              ["В карантине", fmt.number(kpis.review_total || 0)],
              ["Заблокировано", fmt.number(kpis.block_total || 0)],
              ["Участников увидено", fmt.number(kpis.members_seen || 0)],
            ]
          )
        );
      })
      .catch(function (error) {
        body.textContent = "";
        body.appendChild(live.errorCard(error));
      });
    return card;
  }

  function chatsCard(org) {
    var body = el("div", "card-body");
    body.appendChild(el("p", "text-secondary", "Загружаем чаты организации…"));
    var card = ui.card({
      title: "Чаты организации",
      subtitle: "Привязка по тому, кто добавил бота",
      body: body,
    });
    api
      .request("/orgs/" + encodeURIComponent(org.id) + "/chats")
      .then(function (data) {
        body.textContent = "";
        var items = data.items || [];
        if (!items.length) {
          body.appendChild(
            ui.empty(
              "Ещё не привязано ни одного чата",
              "Добавьте бота в чат или группу — чат привяжется к организации автоматически."
            )
          );
          return;
        }
        body.appendChild(
          ui.table(
            ["Чат", "ID", "Режим", "События", "Карантин"],
            items.map(function (chat) {
              return [
                chat.title || "Без названия",
                String(chat.chat_id),
                live.modeLabel(chat.mode),
                fmt.number(chat.events_total || 0),
                fmt.number(chat.quarantine_open || 0),
              ];
            })
          )
        );
      })
      .catch(function (error) {
        body.textContent = "";
        body.appendChild(live.errorCard(error));
      });
    return card;
  }

  function webhooksCard() {
    var body = el("div", "card-body");
    body.appendChild(
      ui.notice(
        "Вебхуки с подписью HMAC-SHA256 и журнал доставок ещё в разработке. " +
          "Когда они появятся, здесь будет настройка получателей и повторная отправка событий.",
        "warning"
      )
    );
    body.appendChild(el("p", "cell-sub", "Сейчас бот отдаёт данные только через API кабинета и Telegram."));
    return ui.card({ title: "Вебхуки", subtitle: "В разработке", body: body });
  }

  live.pages.integrations = function (me) {
    var main = live.startPage(me, {
      permission: "chats",
      eyebrow: function (org) {
        return "Интеграции · " + org.name;
      },
      title: "Интеграции и подключение",
      subtitle: "Состояние базы бота, привязанные чаты и будущие вебхуки.",
    });
    if (!main) return null;

    var org = api.activeOrg(me);
    main.appendChild(healthCard());
    main.appendChild(summaryCard());
    main.appendChild(chatsCard(org));
    main.appendChild(webhooksCard());
    return null;
  };
})();
