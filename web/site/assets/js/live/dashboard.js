/* Раздел «Обзор»: KPI, поток по дням, вердикты, категории и чаты из API. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;
  var SVG_NS = "http://www.w3.org/2000/svg";
  var CHART_HEIGHT = 190;
  var MAX_CHART_DAYS = 15;
  var CHART_INTERVALS = 4;

  function todayLabel() {
    return fmt.date(Math.floor(Date.now() / 1000));
  }

  function kpiGrid(data) {
    var kpis = data.kpis || {};
    var grid = el("section", "stats-grid");
    grid.setAttribute("aria-label", "Ключевые показатели");
    grid.appendChild(
      live.statCard("Проверено сообщений", kpis.events_total || 0, "За " + (data.days || 14) + " дней", "blue", "mail")
    );
    grid.appendChild(
      live.statCard("Разрешено", kpis.allow_total || 0, "По итогам проверки", "green", "check")
    );
    grid.appendChild(
      live.statCard("В карантине", kpis.review_total || 0, "Ожидают решения", "amber", "clock")
    );
    grid.appendChild(
      live.statCard("Заблокировано", kpis.block_total || 0, "Глобальные баны и удаления", "red", "ban")
    );
    return grid;
  }

  function noChatsNote(me) {
    var body = ui.empty(
      "Пока нет подключённых чатов",
      "Добавьте бота в группу Telegram администратором. Чат привяжется к вашей организации, и здесь появится статистика.",
      "channel"
    );
    if (live.api.can(me, "chats")) {
      var link = live.linkButton("integrations.html", "К интеграциям", "ghost");
      link.prepend(ui.icon("plus"));
      body.appendChild(link);
    }
    var card = ui.card({
      title: "Подключение чатов",
      subtitle: "Чаты, которые модерирует бот",
      actions: ui.badge("0 подключено", "blue"),
      body: body,
    });
    card.classList.add("dashboard-connection");
    return card;
  }

  function chartStep(peak) {
    var target = peak / CHART_INTERVALS;
    var magnitude = Math.pow(10, Math.floor(Math.log10(target)));
    var steps = [1, 2.5, 5, 10];
    for (var i = 0; i < steps.length; i += 1) {
      var step = steps[i] * magnitude;
      if (step >= target) return Math.max(1, Math.ceil(step));
    }
    return Math.max(1, Math.ceil(target));
  }

  function openBucket(me, day, trigger) {
    var dialog = el("dialog", "chart-feed-dialog");
    dialog.setAttribute("aria-labelledby", "chart-feed-title");
    var header = el("header", "chart-feed-header");
    var heading = el("div");
    var title = el("h2", "", "Сообщения за период");
    title.id = "chart-feed-title";
    var count = el("span", "", "");
    count.setAttribute("aria-live", "polite");
    title.appendChild(count);
    var utc = new Intl.DateTimeFormat("ru-RU", {
      timeZone: "UTC", dateStyle: "short", timeStyle: "medium",
    });
    heading.appendChild(title);
    heading.appendChild(el("p", "card-subtitle", utc.format(day.bucket_start * 1000) + " — " +
      utc.format(day.bucket_end * 1000) + " UTC (конец не включён)"));
    heading.appendChild(el("p", "card-subtitle", "Проверок на диаграмме: " + fmt.number(day.total)));
    header.appendChild(heading);
    var close = el("button", "btn btn-secondary btn-sm", "Закрыть");
    close.type = "button";
    close.autofocus = true;
    close.addEventListener("click", closeBucket);
    header.appendChild(close);
    var content = el("div", "chart-feed-content");
    dialog.appendChild(header);
    dialog.appendChild(content);
    document.body.appendChild(dialog);
    dialog.showModal();
    var feed = null;
    if (me.capabilities && me.capabilities.message_feed === true && live.mountMessageFeed) {
      feed = live.mountMessageFeed(content, me, {
        start: day.bucket_start,
        end: day.bucket_end,
        onTotal: function (total) {
          count.textContent = Number.isInteger(total) ? " · Сохранено: " + fmt.number(total) : "";
        },
        onStop: function () { if (dialog.open) closeBucket(); },
      });
    } else {
      content.appendChild(ui.empty("Лента недоступна", "Для просмотра сообщений нужны права модерации."));
    }
    var pressedBackdrop = false;
    dialog.addEventListener("pointerdown", function (event) { pressedBackdrop = event.target === dialog; });
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog && pressedBackdrop) closeBucket();
    });
    dialog.addEventListener("cancel", function (event) {
      event.preventDefault();
      closeBucket();
    });

    function closeBucket() {
      dialog.close();
      if (feed) feed.stop();
      dialog.remove();
      if (trigger.isConnected) trigger.focus({ preventScroll: true });
    }
  }

  function chartCard(data, me) {
    var gap = data.vk_ingress_gap === true;
    var daily = (data.daily || []).slice(-MAX_CHART_DAYS);
    var first = daily.findIndex(function (day) { return day.total > 0; });
    if (first < 0) daily = [];
    else daily = daily.slice(first);
    var max = 0;
    var total = 0;
    daily.forEach(function (day) {
      if (day.total > max) max = day.total;
      total += day.total;
    });
    var body = el("div", "card-body");

    if (!max) {
      body.appendChild(ui.empty(gap ? "Нет сохранённых проверок за период" : "Сообщений за период нет",
        gap ? "Полнота потока VK не подтверждена." : "График появится, когда бот начнёт проверять сообщения.",
        "activity"));
    } else {
      var frame = el("div", "chart-frame");
      var tooltip = el("div", "chart-tooltip");
      tooltip.hidden = true;
      tooltip.setAttribute("aria-hidden", "true");
      var tooltipDate = el("span", "chart-tooltip-date");
      var tooltipValue = el("strong", "chart-tooltip-value");
      tooltip.appendChild(tooltipDate);
      tooltip.appendChild(tooltipValue);
      var axis = el("div", "chart-axis");
      var step = chartStep(max);
      axis.setAttribute("aria-hidden", "true");
      for (var tick = CHART_INTERVALS; tick >= 0; tick -= 1) {
        axis.appendChild(el("span", "", fmt.number(tick * step)));
      }
      frame.appendChild(axis);
      var scroll = el("div", "chart-scroll");
      scroll.tabIndex = 0;
      scroll.setAttribute("role", "region");
      scroll.setAttribute("aria-label", "График по дням, с горизонтальной прокруткой на узком экране");
      var cols = el("div", "chart-cols");
      cols.style.setProperty("--chart-days", daily.length);
      var activeCol = null;

      function hideTooltip(col) {
        if (col && col !== activeCol) return;
        if (activeCol) activeCol.classList.remove("chart-col-active");
        activeCol = null;
        tooltip.hidden = true;
      }

      daily.forEach(function (day) {
        var col = el("div", "chart-col");
        col.setAttribute("aria-label",
          day.date + ": " + day.total + (gap ? " сохранённых проверок · " : " сообщений · ") + day.blocks +
          " блокировок · " + day.reviews + " в карантине");
        var wrap = el("div", "chart-bar-wrap");
        if (day.total > 0) {
          var plot = document.createElementNS(SVG_NS, "svg");
          plot.setAttribute("class", "chart-plot");
          plot.setAttribute("viewBox", "0 0 24 " + CHART_HEIGHT);
          plot.setAttribute("preserveAspectRatio", "none");
          plot.setAttribute("aria-hidden", "true");
          var height = Math.max(2, (day.total / (step * CHART_INTERVALS)) * CHART_HEIGHT);
          var bar = document.createElementNS(SVG_NS, "rect");
          bar.setAttribute("class", "chart-bar");
          bar.setAttribute("y", CHART_HEIGHT - height);
          bar.setAttribute("width", "24");
          bar.setAttribute("height", height);
          bar.setAttribute("rx", "3");
          plot.appendChild(bar);
          wrap.appendChild(plot);
          var hitbox = el("div", "chart-hitbox");
          hitbox.setAttribute("aria-hidden", "true");
          wrap.appendChild(hitbox);
          col.tabIndex = 0;
          var hasBucket = Number.isInteger(day.bucket_start) && Number.isInteger(day.bucket_end);
          col.setAttribute("role", hasBucket ? "button" : "img");
          if (hasBucket) {
            col.setAttribute("aria-haspopup", "dialog");
            col.addEventListener("click", function () {
              hideTooltip(col);
              openBucket(me, day, col);
            });
          }
          function showTooltip() {
            if (activeCol && activeCol !== col) hideTooltip();
            activeCol = col;
            col.classList.add("chart-col-active");
            tooltipDate.textContent = day.date;
            tooltipValue.textContent = fmt.number(day.total);
            tooltip.hidden = false;
            var bounds = frame.getBoundingClientRect();
            var rect = bar.getBoundingClientRect();
            var x = rect.left - bounds.left + rect.width / 2 - tooltip.offsetWidth / 2;
            var y = rect.top - bounds.top - tooltip.offsetHeight - 8;
            tooltip.style.left = Math.max(0, Math.min(x, bounds.width - tooltip.offsetWidth)) + "px";
            tooltip.style.top = y + "px";
          }
          hitbox.addEventListener("pointerenter", showTooltip);
          hitbox.addEventListener("pointerleave", function () {
            if (document.activeElement !== col) hideTooltip(col);
          });
          col.addEventListener("focus", showTooltip);
          col.addEventListener("blur", function () { hideTooltip(col); });
          col.addEventListener("keydown", function (event) {
            if (event.key === "Escape") hideTooltip(col);
            if (hasBucket && (event.key === "Enter" || event.key === " ")) {
              event.preventDefault();
              if (!event.repeat) col.click();
            }
          });
        }
        col.appendChild(wrap);
        col.appendChild(el("span", "chart-label", day.date));
        cols.appendChild(col);
      });
      scroll.appendChild(cols);
      scroll.addEventListener("scroll", function () { hideTooltip(); });
      frame.appendChild(scroll);
      frame.appendChild(tooltip);
      body.appendChild(frame);
      var summary = el("div", "chart-summary");
      summary.appendChild(html("span", "<strong>" + fmt.number(total) + "</strong> за период"));
      summary.appendChild(html("span", "Пик: <strong>" + fmt.number(max) + "</strong>"));
      summary.appendChild(
        html("span", "Среднее: <strong>" + fmt.number(Math.round(total / Math.max(1, daily.length))) + "</strong>")
      );
      body.appendChild(summary);
    }

    var card = ui.card({
      title: "Поток сообщений по дням",
      subtitle: daily.length > 1 ? daily[0].date + " — " + daily[daily.length - 1].date
        : daily.length ? daily[0].date : "За последние 14 суток",
      body: body,
    });
    if (gap) {
      body.prepend(ui.notice("Поток VK получен не полностью. График показывает только сохранённые события; " +
        "ноль не означает, что сообщений не было.", "warning"));
    }
    card.classList.add("chart-card");
    return card;
  }

  function html(tag, markup) {
    var node = el(tag);
    node.innerHTML = markup;
    return node;
  }

  function funnelRow(label, value, total, tone) {
    var row = el("div", "funnel-row");
    var meta = el("div", "funnel-meta");
    var pct = total ? Math.round((value * 100) / total) : 0;
    meta.appendChild(el("span", "", label));
    meta.appendChild(el("span", "funnel-value", fmt.number(value) + " · " + pct + "%"));
    row.appendChild(meta);
    var track = el("div", "funnel-track");
    var fill = el("div", "funnel-fill funnel-" + tone);
    fill.style.width = pct + "%";
    track.appendChild(fill);
    row.appendChild(track);
    return row;
  }

  function verdictCard(data) {
    var verdicts = data.verdicts || {};
    var total = (verdicts.allow || 0) + (verdicts.review || 0) + (verdicts.block || 0);
    var body = el("div", "card-body");
    if (!total) {
      body.appendChild(ui.empty("Вердиктов пока нет", "Здесь появятся разрешённые, отправленные в карантин и заблокированные сообщения.", "shield-check"));
    } else {
      var funnel = el("div", "funnel");
      funnel.appendChild(funnelRow("Всего проверено", total, total, "slate"));
      funnel.appendChild(funnelRow("Разрешено", verdicts.allow || 0, total, "green"));
      funnel.appendChild(funnelRow("Карантин", verdicts.review || 0, total, "amber"));
      funnel.appendChild(funnelRow("Заблокировано", verdicts.block || 0, total, "red"));
      body.appendChild(funnel);
    }
    return ui.card({ title: "Вердикты", subtitle: "За выбранный период", body: body });
  }

  function categoriesCard(data) {
    var categories = data.categories || [];
    var body = el("div", "card-body");
    if (!categories.length) {
      body.appendChild(ui.empty("Нарушений за 7 дней нет", "Категории появятся, когда правила начнут срабатывать."));
    } else {
      var list = el("div", "bar-list");
      var tones = ["red", "amber", "blue", "amber", "red", "slate"];
      categories.slice(0, 8).forEach(function (item, index) {
        var row = el("div", "bar-row");
        var labelRow = el("div", "bar-label-row");
        labelRow.appendChild(el("span", "bar-label", live.categoryLabel(item.code)));
        labelRow.appendChild(el("span", "bar-value", fmt.number(item.count)));
        row.appendChild(labelRow);
        var track = el("div", "bar-track");
        var fill = el("div", "bar-fill bar-" + tones[index % tones.length]);
        fill.style.width = Math.max(2, item.pct || 0) + "%";
        track.appendChild(fill);
        row.appendChild(track);
        row.appendChild(el("span", "bar-pct", (item.pct || 0) + "%"));
        list.appendChild(row);
      });
      body.appendChild(list);
    }
    return ui.card({ title: "Категории нарушений", subtitle: "За 7 дней", body: body });
  }

  function chatsCard(data) {
    var chats = data.chats || [];
    if (!chats.length) return null;
    var rows = chats.map(function (chat) {
      var status = ui.badge(chat.enabled ? "Активен" : "Выключен", chat.enabled ? "green" : "slate");
      return [
        (chat.title || String(chat.chat_id)) + " · " + api.platformLabel(chat.platform),
        live.modeLabel(chat.mode),
        status,
        fmt.number(chat.events_total || 0),
        fmt.number(chat.blocks_total || 0),
        fmt.number(chat.quarantine_open || 0),
      ];
    });
    var body = ui.table(["Чат", "Режим", "Статус", "События", "Блокировки", "Карантин"], rows);
    return ui.card({ title: "Чаты организации", subtitle: "Чаты, привязанные к организации", body: body, flush: true });
  }

  live.pages.dashboard = function (me) {
    var main = live.startPage(me, {
      permission: "dashboard",
      eyebrow: "Центр модерации / Сводка",
      title: "Обзор организации",
      subtitle: function (org) {
        return "Поток сообщений, вердикты и состояние чатов организации «" + org.name + "».";
      },
      actions: function () {
        var date = el("span", "page-date");
        date.appendChild(ui.icon("calendar"));
        date.appendChild(el("time", "", todayLabel()));
        return [date];
      },
    });
    if (!main) return null;

    return live.load(main, "/dashboard?days=14", function (data) {
      var chats = chatsCard(data);
      main.appendChild(kpiGrid(data));
      if (!chats) {
        main.appendChild(noChatsNote(me));
      }
      var grid = el("div", "dashboard-main-grid");
      grid.appendChild(chartCard(data, me));
      grid.appendChild(verdictCard(data));
      main.appendChild(grid);

      main.appendChild(categoriesCard(data));
      if (chats) main.appendChild(chats);
    });
  };
})();
