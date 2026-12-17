/* Раздел «Пользователи»: участники организации и люди, замеченные ботом в чатах. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;

  function membersCard(orgId) {
    var body = el("div", "card-body");
    body.appendChild(el("p", "text-secondary", "Загружаем участников…"));
    var card = ui.card({
      title: "Участники организации",
      subtitle: "У кого есть доступ к кабинету",
      body: body,
    });
    api.request("/orgs/" + encodeURIComponent(orgId) + "/members").then(function (data) {
      body.textContent = "";
      var items = data.items || [];
      if (!items.length) {
        body.appendChild(ui.empty("Участников нет", "Пригласите человека кодом входа из кабинета портала."));
        return;
      }
      body.classList.add("card-body-flush");
      body.appendChild(
        ui.table(
          ["Имя", "Аккаунт", "Роль", "Добавлен"],
          items.map(function (item) {
            return [live.personName(item.display_name), platformId(item, item.user_id || item.telegram_id),
              live.roleLabel(item.role_key), fmt.date(item.created_at)];
          })
        )
      );
    }).catch(function (error) {
      body.textContent = "";
      body.classList.remove("card-body-flush");
      body.appendChild(live.errorCard(error));
    });
    return card;
  }

  function platformId(item, id) {
    return api.platformLabel(item.platform) + " · " + id;
  }

  function usersCard(scope) {
    var body = el("div", "card-body");
    var note = el("p", "text-secondary", "Загружаем участников чатов…");
    var slot = el("div");
    var card = ui.card({
      title: "Люди в чатах",
      subtitle: "Кого бот видел в привязанных чатах",
      body: body,
    });

    var items = [];

    function paint() {
      slot.textContent = "";
      body.classList.toggle("card-body-flush", items.length > 0);
      if (!items.length) {
        slot.appendChild(
          ui.empty("Пока никого не видели", "Бот запомнит участников после первого сообщения в чате.")
        );
        return;
      }
      slot.appendChild(
        ui.table(
          ["Имя", "Аккаунт", "Username", "Роль", "Варны", "Наказания", "Последняя активность"],
          items.map(function (item) {
            var role = item.telegram_chat_status === "creator" ? "Владелец чата"
              : item.telegram_chat_status === "administrator" ? "Администратор чата"
              : item.staff_role || "участник";
            return [
              live.personName(item.full_name, item.username),
              platformId(item, item.user_id),
              item.username ? "@" + item.username : "—",
              role,
              fmt.number(item.warnings_active || 0),
              fmt.number(item.punishments_active || 0),
              fmt.dateTime(item.last_seen),
            ];
          })
        )
      );
    }

    // Участники листаются курсором next_cursor; повторы отсекаются по паре
    // «чат + пользователь», поэтому «Показать ещё» не даёт дублей.
    var loader = live.section({
      path: "/users",
      signal: scope.signal,
      query: scope.query,
      limit: 200,
      key: function (item) {
        if (!item || item.user_id === undefined || item.user_id === null) return null;
        return [item.platform, item.chat_id, item.user_id].join(":");
      },
      onPage: function (added, meta) {
        if (meta.reset) items = [];
        items = items.concat(added);
        note.hidden = true;
        paint();
      },
      onError: function (error) {
        note.hidden = true;
        body.classList.remove("card-body-flush");
        slot.textContent = "";
        slot.appendChild(live.errorCard(error));
      },
    });

    var bar = live.moreBar(loader);
    bar.classList.add("card-body");

    body.appendChild(note);
    body.appendChild(slot);
    body.appendChild(bar);

    loader.loadPage({ reset: true });
    return card;
  }

  function punishmentsCard(scope) {
    var body = el("div", "card-body");
    var slot = el("div");
    var items = [];
    var loader = live.section({
      path: "/punishments",
      signal: scope.signal,
      query: scope.query,
      key: function (item) { return [item.platform, item.chat_id, item.id].join(":"); },
      onPage: function (added, meta) {
        if (meta.reset) items = [];
        items = items.concat(added);
        slot.replaceChildren(items.length ? ui.table(
          ["Аккаунт", "Чат", "Мера", "Действие", "Состояние", "Срок"],
          items.map(function (item) {
            var status = item.revoked_at != null ? "Снята"
              : item.until != null && item.until <= Date.now() / 1000 ? "Истекла" : "Действует";
            var effect = item.effect === "emulated" ? "Локальное"
              : item.effect === "native" || item.platform !== "vk" ? "Нативное" : "Не подтверждено";
            return [platformId(item, item.user_id), String(item.chat_id),
              item.kind === "mute" ? "Мут" : item.kind === "ban" ? "Бан" : String(item.kind),
              effect, status, item.until == null ? "Бессрочно" : fmt.dateTime(item.until)];
          })
        ) : ui.empty("Мер нет", "Для этого фильтра нет записей."));
      },
      onError: function (error) { slot.replaceChildren(live.errorCard(error)); },
    });
    slot.appendChild(el("p", "text-secondary", "Загружаем реестр мер…"));
    body.appendChild(slot);
    body.appendChild(live.moreBar(loader));
    loader.loadPage({ reset: true });
    return ui.card({ title: "Реестр санкций", body: body });
  }

  function mountChatViews(main, me) {
    var slot = el("div");
    var scope = new AbortController();
    function show(chatId) {
      scope.abort();
      scope = new AbortController();
      var config = { signal: scope.signal, query: { chat_id: chatId } };
      slot.replaceChildren(usersCard(config), punishmentsCard(config));
    }
    if (api.can(me, "chats")) {
      var select = el("select", "select select-sm");
      select.id = "live-users-chat";
      var option = el("option", "", "Все чаты");
      option.value = "";
      select.appendChild(option);
      var label = el("label", "", "Чат: ");
      label.htmlFor = select.id;
      main.appendChild(label);
      main.appendChild(select);
      select.addEventListener("change", function () { show(select.value); });
      api.request("/chats?limit=500").then(function (data) {
        (data.items || []).forEach(function (chat) {
          var entry = el("option", "", (chat.title || String(chat.chat_id)) + " · " + api.platformLabel(chat.platform));
          entry.value = String(chat.chat_id);
          select.appendChild(entry);
        });
      }).catch(function () { select.disabled = true; });
    }
    main.appendChild(slot);
    show("");
  }

  live.pages.users = function (me) {
    var org = api.activeOrg(me);
    var canMembers = api.can(me, "members");
    var canUsers = api.can(me, "users");

    var main = live.startPage(me, {
      eyebrow: function (current) {
        return "Доступ · " + (current ? current.name : "нет организации");
      },
      title: "Пользователи",
      subtitle: "Кто входит в кабинет и кого бот видит в чатах.",
    });
    if (!main) return null;

    if (!canMembers && !canUsers) {
      main.appendChild(live.errorCard({ detail: "роль не даёт доступа к участникам" }));
      return null;
    }

    var summary = el("section", "user-stats");
    var rolesCount = (me.permissions || []).length;
    var values = [
      ["Доступ к участникам", canMembers ? "есть" : "нет", "blue"],
      ["Доступ к людям чатов", canUsers ? "есть" : "нет", "green"],
      ["Права роли", String(rolesCount), "slate"],
    ];
    values.forEach(function (row) {
      var card = el("article", "mini-stat");
      var icon = el("span", "mini-stat-icon mini-stat-" + row[2]);
      icon.textContent = "•";
      card.appendChild(icon);
      var box = el("div");
      box.appendChild(el("span", "mini-stat-value", row[1]));
      box.appendChild(el("span", "mini-stat-label", row[0]));
      card.appendChild(box);
      summary.appendChild(card);
    });
    main.appendChild(summary);

    if (canMembers) main.appendChild(membersCard(org.id));
    if (canUsers) mountChatViews(main, me);
    return null;
  };
})();
