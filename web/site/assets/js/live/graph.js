/* Схема «правило → категория» по результатам проверок. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;
  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;
  var SVG = "http://www.w3.org/2000/svg";
  var TOP = 8;

  function option(select, value, label) {
    var node = el("option", "", label);
    node.value = value;
    select.appendChild(node);
  }

  function metric(label, count) {
    var node = el("div", "relation-metric");
    node.appendChild(el("dt", "", label));
    node.appendChild(el("dd", "", fmt.number(count)));
    return node;
  }

  function title(node) { return node.title || node.label; }

  function diagram(edges, nodes, choose) {
    var view = el("div", "relation-diagram");
    var headings = el("div", "relation-columns");
    headings.appendChild(el("span", "", "Правила"));
    headings.appendChild(el("span", "", "Категории"));
    view.appendChild(headings);
    var stage = el("div", "relation-stage");
    view.appendChild(stage);
    var targets = Array.from(new Set(edges.map(function (edge) { return edge.target; })));
    // Group rules by their strongest visible link to reduce crossed lines.
    var sources = Array.from(new Set(targets.flatMap(function (target) {
      return edges.filter(function (edge) { return edge.target === target; })
        .map(function (edge) { return edge.source; });
    })));
    var height = 60 * Math.max(sources.length, targets.length);
    stage.style.height = height + "px";

    function y(keys, key) { return height * (keys.indexOf(key) + 0.5) / keys.length; }

    var svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 100 " + height);
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("aria-hidden", "true");
    svg.classList.add("relation-wires");
    stage.appendChild(svg);

    var paths = edges.map(function (edge) {
      var from = y(sources, edge.source);
      var to = y(targets, edge.target);
      var path = document.createElementNS(SVG, "path");
      path.setAttribute("d", "M 0 " + from + " C 50 " + from + " 50 " + to + " 100 " + to);
      path.setAttribute("vector-effect", "non-scaling-stroke");
      path.setAttribute("stroke-width", String(2 + 11 * Math.sqrt(edge.weight / edges[0].weight)));
      svg.appendChild(path);
      return path;
    });

    var buttons = [];
    function addNodes(keys, side) {
      keys.forEach(function (key) {
        var node = nodes.get(key);
        var button = el("button", "relation-node relation-node-" + side);
        button.type = "button";
        button.style.top = y(keys, key) + "px";
        button.appendChild(el("span", "relation-node-name", title(node)));
        button.appendChild(el("span", "relation-node-count", fmt.number(node.weight)));
        button.title = title(node) + " · срабатываний: " + fmt.number(node.weight);
        button.setAttribute("aria-label", button.title);
        button.addEventListener("click", function () {
          choose(edges.findIndex(function (edge) { return edge[side] === key; }));
        });
        stage.appendChild(button);
        buttons.push({ key: key, button: button });
      });
    }
    addNodes(sources, "source");
    addNodes(targets, "target");

    return {
      view: view,
      highlight: function (index) {
        paths.forEach(function (path, i) { path.classList.toggle("is-active", i === index); });
        svg.appendChild(paths[index]);
        buttons.forEach(function (item) {
          var edge = edges[index];
          item.button.classList.toggle("is-active", item.key === edge.source || item.key === edge.target);
        });
      },
    };
  }

  function render(data, holder) {
    var edges = data.edges || [];
    var nodes = new Map((data.nodes || []).map(function (node) { return [node.id, node]; }));
    var hits = edges.reduce(function (sum, edge) { return sum + edge.weight; }, 0);
    var facts = el("dl", "relation-metrics");
    facts.appendChild(metric("Проверок в выборке", data.sample_size));
    facts.appendChild(metric("Срабатываний правил", hits));
    facts.appendChild(metric("Категорий", Array.from(nodes.values()).filter(function (node) {
      return node.type === "category";
    }).length));
    holder.appendChild(facts);

    if (!edges.length) {
      holder.appendChild(ui.card({ body: ui.empty(
        "Нет срабатываний в выборке",
        "Попробуйте выбрать другой чат или взять больше последних проверок."
      ) }));
      return;
    }

    var body = el("div", "relation-body");
    var detail = el("div", "relation-detail");
    detail.setAttribute("aria-live", "polite");
    var shown = edges.slice(0, TOP);
    var chart = diagram(shown, nodes, choose);
    body.appendChild(chart.view);
    body.appendChild(detail);

    var list = el("ol", "relation-list");
    var controls = shown.map(function (edge, index) {
      var row = el("li");
      var button = el("button", "relation-choice");
      button.type = "button";
      var names = el("span", "relation-choice-names");
      names.appendChild(el("strong", "", title(nodes.get(edge.source))));
      names.appendChild(el("span", "", "→ " + title(nodes.get(edge.target))));
      button.appendChild(names);
      button.appendChild(el("span", "relation-choice-count", fmt.number(edge.weight)));
      button.addEventListener("click", function () { choose(index); });
      row.appendChild(button);
      list.appendChild(row);
      return button;
    });

    function choose(index) {
      var edge = shown[index];
      var rule = nodes.get(edge.source);
      var category = nodes.get(edge.target);
      chart.highlight(index);
      controls.forEach(function (button, i) { button.setAttribute("aria-pressed", String(i === index)); });
      var names = el("div");
      names.appendChild(el("span", "relation-eyebrow", "Выбранная связь"));
      names.appendChild(el("h3", "", title(rule) + " → " + title(category)));
      if (rule.title && rule.title !== rule.label) names.appendChild(el("code", "", rule.label));
      var count = el("div", "relation-detail-count");
      count.appendChild(el("strong", "", fmt.number(edge.weight)));
      count.appendChild(el("span", "", "из " + fmt.number(hits) + " срабатываний"));
      detail.replaceChildren(names, count);
    }

    choose(0);
    body.appendChild(el("h3", "relation-list-title", "Связи по частоте"));
    body.appendChild(list);
    body.appendChild(el("p", "relation-note", "Толще линия — чаще связь встречалась. Числа у узлов учитывают всю выборку. " +
      "Одна проверка может дать несколько срабатываний. Срабатывание не означает блокировку."));
    holder.appendChild(ui.card({
      title: "Правила и категории",
      subtitle: "Показано связей: " + fmt.number(shown.length) + " из " + fmt.number(edges.length),
      body: body,
    }));

    if (edges.length > TOP) {
      var all = el("details", "card relation-all");
      all.appendChild(el("summary", "", "Все связи · " + fmt.number(edges.length)));
      all.appendChild(ui.table(["Правило", "Категория", "Срабатывания"], edges.map(function (edge) {
        return [title(nodes.get(edge.source)), title(nodes.get(edge.target)), fmt.number(edge.weight)];
      })));
      holder.appendChild(all);
    }
  }

  function filter(label, select) {
    var field = el("label", "field field-flush");
    field.appendChild(el("span", "", label));
    field.appendChild(select);
    return field;
  }

  live.pages.graph = function (me) {
    var main = live.startPage(me, {
      permission: "graph",
      eyebrow: function (org) { return "Аналитика · " + org.name; },
      title: "Граф связей",
      subtitle: "Какие правила срабатывают и к каким категориям бот относит найденные признаки.",
    });
    if (!main) return null;

    var toolbar = el("div", "card relation-toolbar");
    var chats = el("select", "select select-sm");
    option(chats, "", "Все чаты");
    var chatField = filter("Чат", chats);
    chatField.hidden = true;
    toolbar.appendChild(chatField);
    var limit = el("select", "select select-sm");
    [120, 250, 500].forEach(function (size) { option(limit, size, "Последние " + size); });
    toolbar.appendChild(filter("Выборка проверок", limit));
    var refresh = el("button", "btn btn-secondary btn-sm", "Обновить");
    refresh.type = "button";
    toolbar.appendChild(refresh);
    main.appendChild(toolbar);
    var holder = el("div", "relation-results");
    main.appendChild(holder);

    var revision = 0;
    function load() {
      var current = ++revision;
      holder.setAttribute("aria-busy", "true");
      holder.replaceChildren(el("p", "relation-note", "Загружаем граф…"));
      var path = "/graph?limit=" + limit.value;
      if (chats.value) path += "&chat_id=" + encodeURIComponent(chats.value);
      return api.request(path, { noCache: true }).then(function (data) {
        if (current !== revision) return;
        holder.replaceChildren();
        render(data, holder);
      }).catch(function (error) {
        if (current === revision) holder.replaceChildren(live.errorCard(error));
      }).finally(function () {
        if (current === revision) holder.removeAttribute("aria-busy");
      });
    }

    if (api.can(me, "chats")) {
      api.request("/chats?limit=500").then(function (data) {
        (data.items || []).forEach(function (chat) { option(chats, chat.chat_id, chat.title || chat.chat_id); });
        chatField.hidden = chats.options.length <= 1;
      }).catch(function () {
        // Graph access is independent of the chat list.
      });
    }
    chats.addEventListener("change", load);
    limit.addEventListener("change", load);
    refresh.addEventListener("click", load);
    return load();
  };
})();
