/* Раздел «Граф связей»: правила и категории из findings событий. */
(function () {
  "use strict";

  var live = window.ShieldLive;
  if (!live) return;

  var api = live.api;
  var el = live.el;
  var ui = live.ui;
  var fmt = live.fmt;

  var TYPE_LABELS = { rule: "Правило", category: "Категория" };

  function typeLabel(type) {
    return TYPE_LABELS[type] || type || "Узел";
  }

  function nodesCard(data) {
    var nodes = data.nodes || [];
    var body;
    if (!nodes.length) {
      body = el("div", "card-body");
      body.appendChild(
        ui.empty(
          "Связей пока нет",
          "Граф строится по срабатываниям правил: как только бот найдёт нарушение, здесь появятся правила и категории."
        )
      );
    } else {
      body = ui.table(
        ["Узел", "Тип", "Связей"],
        nodes.slice(0, 40).map(function (node) {
          return [node.label, ui.badge(typeLabel(node.type), node.type === "category" ? "blue" : "slate"), fmt.number(node.weight)];
        })
      );
    }
    return ui.card({
      title: "Узлы графа",
      subtitle: "Всего узлов: " + fmt.number(data.node_count || 0),
      body: body,
      flush: true,
    });
  }

  function edgesCard(data) {
    var edges = data.edges || [];
    var labels = {};
    (data.nodes || []).forEach(function (node) {
      labels[node.id] = node.label;
    });
    var body;
    if (!edges.length) {
      body = el("div", "card-body");
      body.appendChild(ui.empty("Рёбер нет", "Ребро появляется, когда правило относится к категории нарушения."));
    } else {
      body = ui.table(
        ["Откуда", "Куда", "Вес"],
        edges.slice(0, 60).map(function (edge) {
          return [
            labels[edge.source] || edge.source,
            labels[edge.target] || edge.target,
            fmt.number(edge.weight),
          ];
        })
      );
    }
    return ui.card({
      title: "Связи правил и категорий",
      subtitle: "Всего рёбер: " + fmt.number(data.edge_count || 0),
      body: body,
      flush: true,
    });
  }

  function legendCard(me) {
    var body = el("div", "graph-legend-body");
    body.appendChild(
      ui.notice(
        "Граф описывает, какие правила чаще всего приводят к каким категориям нарушений. " +
          "Данные читаются из findings последних проверенных сообщений организации."
      )
    );
    body.appendChild(
      ui.table(
        ["Право", "Доступ"],
        [
          ["graph", ui.badge(api.can(me, "graph") ? "есть" : "нет", api.can(me, "graph") ? "green" : "slate")],
          ["Роль", live.roleLabel(me.role_key)],
        ]
      )
    );
    return ui.card({ title: "Как читать граф", body: body });
  }

  live.pages.graph = function (me) {
    var main = live.startPage(me, {
      permission: "graph",
      eyebrow: function (org) {
        return "Связи · " + org.name;
      },
      title: "Граф нарушений",
      subtitle: "Правила, категории и их связи по последним проверенным сообщениям.",
    });
    if (!main) return null;

    return live.load(main, "/graph?limit=120", function (data) {
      main.appendChild(nodesCard(data));
      main.appendChild(edgesCard(data));
      main.appendChild(legendCard(me));
    });
  };
})();
