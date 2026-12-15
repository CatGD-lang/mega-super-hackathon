/* Раздел «Правила»: детекторы чата и топ сработавших правил из событий. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;
  var CHECK_LABELS = {
    keywords: "Ключевые слова",
    links: "Ссылки",
    forwarded: "Пересланные сообщения",
    mentions: "Упоминания",
    profile: "Профили участников",
    classifier: "Содержание сообщений",
  };

  function rulesCard(data) {
    var body;
    var rules = data.top_rules || [];
    if (!rules.length) {
      body = el("div", "card-body");
      body.appendChild(ui.empty("Срабатываний нет", "Правила появятся здесь, когда начнут срабатывать в чате."));
    } else {
      body = ui.table(
        ["Правило", "Срабатываний", "Категория", "Балл"],
        rules.map(function (rule) {
          var meta = rule.catalog || {};
          return [
            rule.title || meta.title || "Правило без описания",
            fmt.number(rule.hits),
            meta.category ? live.categoryLabel(meta.category) : "—",
            meta.score === undefined || meta.score === null ? "—" : String(meta.score),
          ];
        })
      );
    }
    return ui.card({
      title: "Топ сработавших правил",
      subtitle: "По событиям организации · правил в справочнике: " + fmt.number(data.catalog_size || 0),
      body: body,
      flush: true,
    });
  }

  function filtersCard(data) {
    var body;
    var filters = data.filters || [];
    if (!filters.length) {
      body = el("div", "card-body");
      body.appendChild(
        ui.empty(
          "Проверки не настроены",
          "Настройки проверок можно изменить в боте."
        )
      );
    } else {
      body = ui.table(
        ["Проверка", "Включена", "Вклад в оценку", "Порог срабатывания"],
        filters.map(function (filter) {
          return [
            CHECK_LABELS[filter.detector] || "Другая проверка",
            ui.badge(filter.enabled ? "Да" : "Нет", filter.enabled ? "green" : "slate"),
            filter.weight === undefined || filter.weight === null ? "—" : String(filter.weight),
            filter.threshold === undefined || filter.threshold === null ? "—" : String(filter.threshold),
          ];
        })
      );
    }
    return ui.card({ title: "Проверки в чате", subtitle: "Только чтение", body: body, flush: true });
  }

  live.pages.rules = function (me) {
    var main = live.startPage(me, {
      permission: "rules",
      eyebrow: function (org) {
        return "Политика · " + org.name;
      },
      title: "Правила и страйки",
      subtitle: "Что бот проверяет в чатах и какие правила срабатывают чаще всего.",
    });
    if (!main) return null;

    return api
      .request("/chats")
      .then(function (data) {
        var chats = data.items || [];
        if (!chats.length) {
          main.appendChild(ui.card({ title: "Правила", body: ui.empty("Чатов нет", "Добавьте бота в чат, чтобы настроить правила.") }));
          return null;
        }
        var select = el("select", "select select-sm");
        select.setAttribute("aria-label", "Чат для правил");
        chats.forEach(function (chat) {
          var option = el("option", "", chat.title || String(chat.chat_id));
          option.value = String(chat.chat_id);
          select.appendChild(option);
        });
        var wrap = el("div", "filter-card card");
        var grid = el("div", "filter-grid");
        var field = el("div", "field field-flush");
        field.appendChild(el("label", "", "Чат"));
        field.appendChild(select);
        grid.appendChild(field);
        wrap.appendChild(grid);
        main.appendChild(wrap);

        function refresh(chatId) {
          main.querySelectorAll(".rules-live-slot").forEach(function (node) {
            node.remove();
          });
          var holder = el("div", "rules-live-slot");
          main.appendChild(holder);
          return api.request("/rules?chat_id=" + encodeURIComponent(chatId)).then(function (rules) {
            holder.appendChild(filtersCard(rules));
            holder.appendChild(rulesCard(rules));
          });
        }

        select.addEventListener("change", function () {
          refresh(select.value);
        });
        return refresh(select.value);
      })
      .catch(function (error) {
        main.appendChild(live.errorCard(error));
        return null;
      });
  };
})();
