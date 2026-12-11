/* Раздел «Журнал»: инциденты из таблицы events с фильтрами вердикта и чата. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;

  var PAGE_SIZE = 50;

  function field(labelText, control) {
    var box = el("div", "field field-flush");
    if (labelText) {
      var label = el("label", "", labelText);
      if (control.id) label.setAttribute("for", control.id);
      box.appendChild(label);
    }
    box.appendChild(control);
    return box;
  }

  function select(options) {
    var node = el("select", "select select-sm");
    options.forEach(function (pair) {
      var option = el("option", "", pair[1]);
      option.value = pair[0];
      node.appendChild(option);
    });
    return node;
  }

  live.pages.journal = function (me) {
    var main = live.startPage(me, {
      permission: "journal",
      eyebrow: function (org) {
        return "Инциденты · " + org.name;
      },
      title: "Журнал инцидентов",
      subtitle: "Проверенные сообщения и вердикты бота. Сортировка: новые сверху.",
    });
    if (!main) return null;

    var state = { verdict: "", chatId: "", offset: 0, total: 0 };
    var chats = {};

    var form = el("form", "card filter-card");
    form.setAttribute("role", "search");
    form.setAttribute("aria-label", "Фильтры журнала");
    var grid = el("div", "filter-grid");

    var verdictSelect = select([
      ["", "Все вердикты"],
      ["allow", "Разрешено"],
      ["review", "Карантин"],
      ["block", "Заблокировано"],
    ]);
    verdictSelect.id = "live-journal-verdict";
    grid.appendChild(field("Вердикт", verdictSelect));

    var chatSelect = select([["", "Все чаты"]]);
    chatSelect.id = "live-journal-chat";
    grid.appendChild(field("Чат", chatSelect));

    form.appendChild(grid);

    var actions = el("div", "filter-actions");
    var applyButton = el("button", "btn btn-primary btn-sm", "Применить");
    applyButton.type = "submit";
    var resetButton = el("button", "btn btn-ghost btn-sm", "Сбросить");
    resetButton.type = "button";
    actions.appendChild(applyButton);
    actions.appendChild(resetButton);
    form.appendChild(actions);

    var summary = el("div", "filter-summary");
    var found = el("span");
    found.appendChild(document.createTextNode("Найдено событий: "));
    var foundValue = el("strong", "", "0");
    found.appendChild(foundValue);
    summary.appendChild(found);
    form.appendChild(summary);
    main.appendChild(form);

    var card = el("section", "card journal-table-card");
    var head = el("div", "card-head");
    var headInfo = el("div");
    headInfo.appendChild(el("h2", "", "Инциденты"));
    headInfo.appendChild(el("p", "card-subtitle", "По времени создания · новые сверху"));
    head.appendChild(headInfo);
    card.appendChild(head);

    var wrap = el("div", "table-wrap");
    var table = el("table", "table table-roomy");
    var caption = el("caption", "sr-only", "Журнал инцидентов");
    table.appendChild(caption);
    var thead = el("thead");
    var headRow = el("tr");
    ["Время / ID", "Чат / отправитель", "Сообщение", "Вердикт", "Категория", "Риск", "Действие"].forEach(
      function (title) {
        headRow.appendChild(el("th", "", title));
      }
    );
    thead.appendChild(headRow);
    table.appendChild(thead);
    var tbody = el("tbody");
    table.appendChild(tbody);
    wrap.appendChild(table);
    card.appendChild(wrap);
    main.appendChild(card);

    var moreWrap = el("div", "filter-actions");
    var moreButton = el("button", "btn btn-secondary btn-sm", "Показать ещё");
    moreButton.type = "button";
    moreButton.hidden = true;
    moreWrap.appendChild(moreButton);
    main.appendChild(moreWrap);

    function emptyRow() {
      var tr = el("tr");
      var td = el("td");
      td.colSpan = 7;
      td.appendChild(
        ui.empty("Инцидентов нет", "Бот ещё не проверял сообщения в чатах организации.")
      );
      tr.appendChild(td);
      return tr;
    }

    function fillRow(item) {
      var tr = el("tr");

      var time = el("td", "cell-time");
      time.appendChild(el("div", "cell-main", fmt.time(item.created_at)));
      time.appendChild(el("div", "cell-sub", fmt.date(item.created_at) + " · #" + item.id));
      tr.appendChild(time);

      var chat = el("td");
      chat.appendChild(el("div", "cell-main", live.chatName(chats, item.chat_id)));
      chat.appendChild(
        el("div", "cell-sub", item.user_id ? "user " + item.user_id : "отправитель неизвестен")
      );
      tr.appendChild(chat);

      var message = el("td");
      var text = el("div", "trunc trunc-md", live.trunc(item.text, 160));
      text.title = item.text || "";
      message.appendChild(text);
      tr.appendChild(message);

      var verdict = el("td");
      verdict.appendChild(api.verdictBadge(item.verdict));
      tr.appendChild(verdict);

      var category = el("td");
      var label = item.category ? live.categoryLabel(item.category) : "—";
      category.appendChild(el("span", "cell-category", label));
      tr.appendChild(category);

      var risk = el("td");
      risk.appendChild(live.riskBadge(item.score));
      tr.appendChild(risk);

      var action = el("td");
      action.appendChild(el("span", "cell-sub", item.action || "—"));
      if (item.rule_id) {
        action.appendChild(el("div", "cell-sub", "rule: " + item.rule_id));
      }
      tr.appendChild(action);

      return tr;
    }

    function fetchEvents(reset) {
      var query = ["limit=" + PAGE_SIZE, "offset=" + (reset ? 0 : state.offset)];
      if (state.verdict) query.push("verdict=" + encodeURIComponent(state.verdict));
      if (state.chatId) query.push("chat_id=" + encodeURIComponent(state.chatId));
      return api
        .request("/events?" + query.join("&"))
        .then(function (data) {
          state.total = data.total || 0;
          if (reset) {
            tbody.textContent = "";
            state.offset = 0;
          }
          if (!state.total) {
            tbody.appendChild(emptyRow());
          } else {
            data.items.forEach(function (item) {
              tbody.appendChild(fillRow(item));
            });
            state.offset += data.items.length;
          }
          foundValue.textContent = fmt.number(state.total);
          moreButton.hidden = state.offset >= state.total || !state.total;
          return data;
        })
        .catch(function (error) {
          tbody.textContent = "";
          var tr = el("tr");
          var td = el("td");
          td.colSpan = 7;
          td.appendChild(live.errorCard(error));
          tr.appendChild(td);
          tbody.appendChild(tr);
          return null;
        });
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      state.verdict = verdictSelect.value;
      state.chatId = chatSelect.value;
      fetchEvents(true);
    });

    resetButton.addEventListener("click", function () {
      verdictSelect.value = "";
      chatSelect.value = "";
      state.verdict = "";
      state.chatId = "";
      fetchEvents(true);
    });

    moreButton.addEventListener("click", function () {
      fetchEvents(false);
    });

    return api
      .request("/chats")
      .then(function (data) {
        chats = live.chatMap(data.items);
        (data.items || []).forEach(function (chat) {
          var option = el("option", "", chat.title || String(chat.chat_id));
          option.value = String(chat.chat_id);
          chatSelect.appendChild(option);
        });
      })
      .catch(function () {})
      .then(function () {
        return fetchEvents(true);
      });
  };
})();
