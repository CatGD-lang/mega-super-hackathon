(function () {
  "use strict";

  const $ = (selector, root) => (root || document).querySelector(selector);
  const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, (character) => {
      return {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      }[character];
    });
  }

  function toast(message, type) {
    const host = $("#toast-host");
    if (!host || !message) {
      return;
    }
    const node = document.createElement("div");
    node.className = "toast" + (type ? " toast-" + type : "");
    node.setAttribute("role", "status");
    const icon = document.createElement("span");
    icon.className = "toast-icon";
    icon.textContent = type === "success" ? "✓" : type === "error" ? "!" : "i";
    const text = document.createElement("span");
    text.textContent = message;
    node.appendChild(icon);
    node.appendChild(text);
    host.appendChild(node);
    requestAnimationFrame(() => node.classList.add("show"));
    window.setTimeout(() => {
      node.classList.remove("show");
      window.setTimeout(() => node.remove(), 240);
    }, 3600);
  }

  let lastFocused = null;

  function focusableElements(root) {
    return $$(
      'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      root
    ).filter((element) => element.offsetParent !== null);
  }

  function openModal(id) {
    const modal = document.getElementById(id);
    if (!modal) {
      return;
    }
    if (id === "key-modal") {
      const form = $("#key-create-form");
      const result = $("#key-result");
      if (form) {
        form.reset();
        $$(".field, .callout, .modal-foot", form).forEach((element) => {
          element.hidden = false;
        });
      }
      if (result) {
        result.hidden = true;
        const value = $("#key-value");
        if (value) {
          value.textContent = "";
        }
      }
    }
    if (id === "user-modal") {
      const form = $("#user-create-form");
      if (form) {
        form.reset();
      }
    }
    lastFocused = document.activeElement;
    modal.hidden = false;
    document.body.classList.add("modal-open");
    const focusTarget = focusableElements(modal)[0];
    if (focusTarget) {
      window.setTimeout(() => focusTarget.focus(), 40);
    }
  }

  function closeModal(modal) {
    if (!modal) {
      return;
    }
    modal.hidden = true;
    if (!$$(".modal").some((item) => !item.hidden)) {
      document.body.classList.remove("modal-open");
    }
    if (modal.id === "confirm-modal") {
      confirmCallback = null;
    }
    if (lastFocused && document.body.contains(lastFocused)) {
      lastFocused.focus();
    }
  }

  function trapFocus(event, modal) {
    const items = focusableElements(modal);
    if (!items.length) {
      return;
    }
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function legacyCopy(text) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (error) {
      ok = false;
    }
    area.remove();
    return ok;
  }

  async function copyText(text) {
    if (!text) {
      return false;
    }
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (error) {
      return legacyCopy(text);
    }
  }

  let confirmCallback = null;

  function openConfirm(button) {
    const title = $("#confirm-title");
    const text = $("#confirm-text");
    if (title) {
      title.textContent = button.dataset.confirmTitle || "Подтвердите действие";
    }
    if (text) {
      text.textContent =
        button.dataset.confirmText ||
        "В демо-режиме действие будет только имитировано.";
    }
    confirmCallback = function () {
      if (button.hasAttribute("data-remove-row")) {
        const row = button.closest("tr");
        if (row) {
          row.remove();
        }
      }
      toast(button.dataset.confirmDone || "Действие выполнено в демо-режиме.", "success");
      if (button.hasAttribute("data-reload-after-confirm")) {
        window.setTimeout(() => window.location.reload(), 650);
      }
    };
    openModal("confirm-modal");
  }

  function closeSidebar() {
    document.body.classList.remove("sidebar-open");
    const toggle = $("[data-sidebar-toggle]");
    if (toggle) {
      toggle.setAttribute("aria-expanded", "false");
    }
  }

  function closeDrawer() {
    document.body.classList.remove("drawer-open");
  }

  function initSidebar() {
    const toggle = $("[data-sidebar-toggle]");
    if (toggle) {
      toggle.addEventListener("click", () => {
        const isOpen = document.body.classList.toggle("sidebar-open");
        toggle.setAttribute("aria-expanded", String(isOpen));
      });
    }
    $$(".nav-item").forEach((link) => {
      link.addEventListener("click", () => {
        if (window.matchMedia("(max-width: 960px)").matches) {
          closeSidebar();
        }
      });
    });
  }

  function initTabs() {
    $$("[data-tabs]").forEach((root) => {
      const buttons = $$("[data-tab]", root);
      const panels = $$("[data-tab-panel]", root);
      if (!buttons.length || !panels.length) {
        return;
      }
      const activate = (key) => {
        buttons.forEach((button) => {
          const active = button.dataset.tab === key;
          button.classList.toggle("active", active);
          button.setAttribute("aria-selected", String(active));
        });
        panels.forEach((panel) => {
          panel.hidden = panel.dataset.tabPanel !== key;
        });
      };
      buttons.forEach((button) => {
        button.addEventListener("click", () => activate(button.dataset.tab));
      });
    });
  }

  function initSparklines() {
    $$("svg[data-spark]").forEach((svg) => {
      const values = (svg.dataset.spark || "")
        .split(",")
        .map((value) => Number(value.trim()))
        .filter((value) => Number.isFinite(value));
      if (values.length < 2) {
        return;
      }
      const width = 112;
      const height = 34;
      const pad = 3;
      const min = Math.min.apply(null, values);
      const max = Math.max.apply(null, values);
      const span = max - min || 1;
      const points = values.map((value, index) => {
        const x = pad + (index * (width - pad * 2)) / (values.length - 1);
        const y = height - pad - ((value - min) / span) * (height - pad * 2);
        return (index ? "L" : "M") + x.toFixed(1) + " " + y.toFixed(1);
      });
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", points.join(" "));
      path.setAttribute("fill", "none");
      path.setAttribute("stroke", "currentColor");
      path.setAttribute("stroke-width", "1.6");
      path.setAttribute("stroke-linecap", "round");
      path.setAttribute("stroke-linejoin", "round");
      svg.appendChild(path);
    });
  }

  function initListFilter() {
    $$("[data-list-filter]").forEach((input) => {
      const list = document.getElementById(input.dataset.listFilter);
      if (!list) {
        return;
      }
      input.addEventListener("input", () => {
        const query = input.value.trim().toLowerCase();
        $$(".ticket-item", list).forEach((item) => {
          item.hidden = Boolean(query) && !item.textContent.toLowerCase().includes(query);
        });
      });
    });
  }

  function initUserTableFilters() {
    const table = document.getElementById("users-table");
    if (!table) {
      return;
    }
    const search = $('[data-table-filter="users-table"]');
    const roleRoot = $('[data-role-filter="users-table"]');
    let activeRole = "all";
    const apply = () => {
      const query = search ? search.value.trim().toLowerCase() : "";
      $$("tbody tr", table).forEach((row) => {
        const roleOk = activeRole === "all" || row.dataset.role === activeRole;
        const textOk = !query || row.textContent.toLowerCase().includes(query);
        row.hidden = !(roleOk && textOk);
      });
    };
    if (search) {
      search.addEventListener("input", apply);
    }
    if (roleRoot) {
      $$("[data-role]", roleRoot).forEach((button) => {
        button.addEventListener("click", () => {
          activeRole = button.dataset.role;
          $$("[data-role]", roleRoot).forEach((item) => {
            item.classList.toggle("active", item === button);
          });
          apply();
        });
      });
    }
  }

  function initRowLinks() {
    $$("tr[data-href]").forEach((row) => {
      const go = () => {
        window.location.href = row.dataset.href;
      };
      row.addEventListener("click", (event) => {
        if (event.target.closest("a, button, input, select")) {
          return;
        }
        go();
      });
      row.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          go();
        }
      });
    });
  }

  function initGraph() {
    const canvas = $("[data-graph]");
    if (!canvas) {
      return;
    }
    const nodes = $$(".graph-node", canvas);
    const edges = $$(".graph-edge", canvas);
    const panel = $("#graph-detail");
    const incidentBox = $("#graph-incidents");
    const riskBadge = $("#graph-risk");
    const typeTones = {
      account: "blue",
      domain: "amber",
      phone: "green",
      requisite: "slate",
      email: "blue",
      channel: "green",
    };

    const setField = (name, value) => {
      if (!panel) {
        return;
      }
      const element = panel.querySelector('[data-node-field="' + name + '"]');
      if (element) {
        element.textContent = value || "—";
      }
    };

    const selectNode = (node) => {
      nodes.forEach((item) => item.classList.toggle("selected", item === node));
      const id = node.dataset.nodeId;
      setField("id", id);
      setField("label", node.dataset.label);
      setField("type", node.dataset.typeLabel);
      setField("connections", node.dataset.connections);
      setField("status", node.dataset.status);
      setField("first", node.dataset.first);
      setField("last", node.dataset.last);
      setField("note", node.dataset.note);

      if (panel) {
        const typeBadge = panel.querySelector('[data-node-field="type"]');
        if (typeBadge) {
          typeBadge.className = "badge badge-" + (typeTones[node.dataset.type] || "slate");
        }
        const avatar = panel.querySelector(".node-avatar");
        if (avatar) {
          avatar.className = "node-avatar node-avatar-" + node.dataset.type;
          const avatarIcon = avatar.querySelector("use");
          if (avatarIcon) {
            const iconNames = {
              account: "user",
              domain: "globe",
              phone: "phone",
              requisite: "card",
              email: "mail",
              channel: "channel",
            };
            avatarIcon.setAttribute("href", "#i-" + (iconNames[node.dataset.type] || "target"));
          }
        }
      }

      if (riskBadge) {
        const risk = Number(node.dataset.risk || 0);
        riskBadge.textContent = String(risk);
        riskBadge.className =
          "risk-badge risk-" + (risk < 15 ? "low" : risk < 90 ? "mid" : "high");
      }

      if (incidentBox) {
        incidentBox.innerHTML = "";
        const incidentIds = (node.dataset.incidents || "").split(",").filter(Boolean);
        incidentIds.forEach((incidentId) => {
          const link = document.createElement("a");
          link.className = "indicator-chip chip-link";
          link.href = "/journal?event=" + encodeURIComponent(incidentId);
          link.textContent = incidentId;
          incidentBox.appendChild(link);
        });
        if (!incidentIds.length) {
          const empty = document.createElement("span");
          empty.className = "section-note";
          empty.textContent = "Связанных инцидентов нет";
          incidentBox.appendChild(empty);
        }
      }

      const neighbors = new Set();
      edges.forEach((edge) => {
        const connected = edge.dataset.from === id || edge.dataset.to === id;
        edge.classList.toggle("highlight", connected);
        if (connected) {
          neighbors.add(edge.dataset.from);
          neighbors.add(edge.dataset.to);
        }
      });
      nodes.forEach((item) => {
        item.classList.toggle("neighbor", item !== node && neighbors.has(item.dataset.nodeId));
      });
    };

    nodes.forEach((node) => {
      node.addEventListener("click", () => selectNode(node));
      node.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          selectNode(node);
        }
      });
    });

    const filterButtons = $$("[data-graph-filter]");
    filterButtons.forEach((button) => {
      button.addEventListener("click", () => {
        filterButtons.forEach((item) => item.classList.toggle("active", item === button));
        const type = button.dataset.graphFilter;
        nodes.forEach((node) => {
          node.classList.toggle("dimmed", type !== "all" && node.dataset.type !== type);
        });
        edges.forEach((edge) => {
          const from = canvas.querySelector('[data-node-id="' + edge.dataset.from + '"]');
          const to = canvas.querySelector('[data-node-id="' + edge.dataset.to + '"]');
          const hidden =
            (from && from.classList.contains("dimmed")) ||
            (to && to.classList.contains("dimmed"));
          edge.classList.toggle("dimmed", Boolean(hidden));
          edge.classList.remove("highlight");
        });
      });
    });

    const initial = canvas.querySelector(".graph-node.selected") || nodes[0];
    if (initial) {
      selectNode(initial);
    }
  }

  function initWordForm() {
    const form = $("[data-word-form]");
    const list = $("#word-list");
    if (!form || !list) {
      return;
    }
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const input = form.querySelector('input[name="word"]');
      const word = input ? input.value.trim() : "";
      if (!word) {
        toast("Введите слово или фразу.", "error");
        input && input.focus();
        return;
      }
      const chip = document.createElement("span");
      chip.className = "chip chip-removable";
      chip.appendChild(document.createTextNode(word + " "));
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "chip-remove";
      remove.setAttribute("data-remove-chip", "");
      remove.setAttribute("aria-label", "Удалить " + word);
      remove.textContent = "×";
      chip.appendChild(remove);
      list.appendChild(chip);
      if (input) {
        input.value = "";
        input.focus();
      }
      toast("Слово добавлено в демо-политику.", "success");
    });
  }

  function generateKey() {
    const alphabet = "abcdef0123456789";
    let tail = "";
    if (window.crypto && window.crypto.getRandomValues) {
      const bytes = new Uint8Array(16);
      window.crypto.getRandomValues(bytes);
      tail = Array.from(bytes)
        .map((byte) => alphabet[byte % alphabet.length])
        .join("");
    } else {
      for (let index = 0; index < 16; index += 1) {
        tail += alphabet[Math.floor(Math.random() * alphabet.length)];
      }
    }
    return "whsec_" + tail;
  }

  function initKeyForm() {
    const form = $("#key-create-form");
    if (!form) {
      return;
    }
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const nameInput = $("#key-name");
      const name = nameInput ? nameInput.value.trim() : "";
      if (!name) {
        toast("Укажите название секрета.", "error");
        nameInput && nameInput.focus();
        return;
      }
      const key = generateKey();
      const result = $("#key-result");
      const value = $("#key-value");
      if (value) {
        value.textContent = key;
      }
      if (result) {
        result.hidden = false;
      }
      $$(".field, .callout, .modal-foot", form).forEach((element) => {
        element.hidden = true;
      });

      const table = $("#keys-table tbody");
      if (table) {
        const row = document.createElement("tr");
        row.innerHTML =
          '<td><span class="cell-main">' +
          escapeHtml(name) +
          "</span></td>" +
          '<td><code class="code-inline">' +
          escapeHtml(key.slice(0, 12)) +
          "</code></td>" +
          "<td>05.12.2026</td>" +
          "<td>только что</td>" +
          '<td><span class="badge badge-green"><span class="badge-dot"></span>Активен</span></td>' +
          '<td class="cell-tail"><button class="btn btn-ghost btn-xs" type="button" data-copy="' +
          escapeHtml(key.slice(0, 12)) +
          '">Копировать</button> <button class="btn btn-ghost btn-xs btn-text-danger" type="button" data-confirm data-confirm-text="Секрет «' +
          escapeHtml(name) +
          '» будет отозван." data-confirm-done="Секрет отозван (демо)." data-remove-row>Отозвать</button></td>';
        table.prepend(row);
      }
      toast("Секрет создан. Скопируйте его сейчас — он больше не будет показан.", "success");
    });
  }

  function initUserForm() {
    const form = $("#user-create-form");
    if (!form) {
      return;
    }
    const roleLabels = {
      tenant_admin: "Админ чата",
      moderator: "Модератор",
      auditor: "Аудитор",
    };
    const roleTones = {
      tenant_admin: "green",
      moderator: "amber",
      auditor: "slate",
    };
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const nameInput = $("#user-name");
      const emailInput = $("#user-email");
      const roleSelect = $("#user-role");
      const name = nameInput ? nameInput.value.trim() : "";
      const email = emailInput ? emailInput.value.trim() : "";
      const role = roleSelect ? roleSelect.value : "moderator";
      if (!name || !email) {
        toast("Заполните ФИО и рабочую почту.", "error");
        return;
      }
      const table = $("#users-table tbody");
      if (table) {
        const row = document.createElement("tr");
        row.dataset.role = role;
        row.innerHTML =
          '<td><div class="user-cell"><span class="user-avatar">' +
          escapeHtml(name.charAt(0).toUpperCase()) +
          '</span><span class="cell-main">' +
          escapeHtml(name) +
          "</span></div></td>" +
          '<td><span class="cell-sub">' +
          escapeHtml(email) +
          "</span></td>" +
          '<td><span class="badge badge-' +
          (roleTones[role] || "slate") +
          '">' +
          escapeHtml(roleLabels[role] || role) +
          "</span></td>" +
          '<td><span class="badge badge-blue"><span class="badge-dot"></span>Приглашён</span></td>' +
          "<td>ещё не входил</td>" +
          "<td>05.12.2026</td>" +
          '<td class="cell-tail"><div class="row-actions"><button class="btn btn-ghost btn-xs" type="button" data-demo="Редактирование профиля будет доступно в рабочей версии.">Изменить</button><button class="btn btn-ghost btn-xs" type="button" data-demo="Повторное приглашение будет отправлено после подключения почтового шлюза.">Пригласить снова</button></div></td>';
        table.prepend(row);
      }
      const modal = $("#user-modal");
      if (modal) {
        closeModal(modal);
      }
      form.reset();
      toast("Пользователь создан и приглашён (демо).", "success");
    });
  }

  function initPasswordToggles() {
    $$("[data-toggle-password]").forEach((button) => {
      const input = document.getElementById(button.dataset.togglePassword);
      if (!input) {
        return;
      }
      button.addEventListener("click", () => {
        const reveal = input.type === "password";
        input.type = reveal ? "text" : "password";
        button.setAttribute("aria-label", reveal ? "Скрыть пароль" : "Показать пароль");
        button.setAttribute("title", reveal ? "Скрыть пароль" : "Показать пароль");
      });
    });
  }

  function initGlobalActions() {
    document.addEventListener("click", (event) => {
      const demo = event.target.closest("[data-demo]");
      if (demo) {
        if (demo.tagName === "A") {
          event.preventDefault();
        }
        toast(demo.dataset.demo || "Демо-режим: действие будет доступно после подключения Admin API.");
        return;
      }

      const modalOpen = event.target.closest("[data-modal-open]");
      if (modalOpen) {
        event.preventDefault();
        openModal(modalOpen.dataset.modalOpen);
        return;
      }

      const modalClose = event.target.closest("[data-modal-close]");
      if (modalClose) {
        event.preventDefault();
        closeModal(modalClose.closest(".modal"));
        return;
      }

      if (event.target.closest("[data-drawer-open]")) {
        event.preventDefault();
        document.body.classList.add("drawer-open");
        return;
      }

      if (event.target.closest("[data-drawer-close]")) {
        event.preventDefault();
        closeDrawer();
        return;
      }

      const confirm = event.target.closest("[data-confirm]");
      if (confirm) {
        event.preventDefault();
        event.stopPropagation();
        openConfirm(confirm);
        return;
      }

      const copy = event.target.closest("[data-copy], [data-copy-target]");
      if (copy) {
        event.preventDefault();
        let text = copy.dataset.copy || "";
        if (copy.dataset.copyTarget) {
          const target = $(copy.dataset.copyTarget);
          text = target ? target.textContent.trim() : "";
        }
        copyText(text).then((ok) => {
          toast(
            ok
              ? copy.dataset.copyNote || "Скопировано в буфер обмена."
              : "Не удалось скопировать.",
            ok ? "success" : "error"
          );
        });
        return;
      }

      const removeChip = event.target.closest("[data-remove-chip]");
      if (removeChip) {
        const chip = removeChip.closest(".chip");
        if (chip) {
          chip.remove();
          toast("Слово удалено из демо-политики.", "success");
        }
        return;
      }

      const fill = event.target.closest("[data-fill-email]");
      if (fill) {
        const email = $("#email");
        const password = $("#password");
        if (email) {
          email.value = fill.dataset.fillEmail || "";
        }
        if (password) {
          password.value = fill.dataset.fillPassword || "demo123";
        }
        toast("Демо-аккаунт подставлен. Нажмите «Войти в кабинет».");
        if (password && password.type === "password") {
          password.focus();
        }
        return;
      }

      if (event.target.closest("[data-sidebar-close]")) {
        closeSidebar();
      }
    });

    document.addEventListener("change", (event) => {
      const select = event.target.closest("[data-auto-submit]");
      if (select && select.form) {
        select.form.submit();
      }
      const demoSelect = event.target.closest("[data-demo-select]");
      if (demoSelect) {
        toast(demoSelect.dataset.demoSelect);
      }
    });

    document.addEventListener("submit", (event) => {
      const form = event.target.closest("form[data-demo-form]");
      if (form) {
        event.preventDefault();
        toast(form.dataset.demoForm, "success");
      }
    });

    const confirmYes = $("#confirm-yes");
    if (confirmYes) {
      confirmYes.addEventListener("click", () => {
        const callback = confirmCallback;
        confirmCallback = null;
        closeModal($("#confirm-modal"));
        if (callback) {
          callback();
        }
      });
    }

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeSidebar();
        closeDrawer();
        const openModals = $$(".modal").filter((modal) => !modal.hidden);
        if (openModals.length) {
          closeModal(openModals[openModals.length - 1]);
        }
      }
      if (event.key === "Tab") {
        const openModals = $$(".modal").filter((modal) => !modal.hidden);
        if (openModals.length) {
          trapFocus(event, openModals[openModals.length - 1]);
        }
      }
    });

    window.addEventListener("resize", () => {
      if (window.innerWidth > 960) {
        closeSidebar();
      }
    });
  }

  function init() {
    initSidebar();
    initTabs();
    initSparklines();
    initListFilter();
    initUserTableFilters();
    initRowLinks();
    initGraph();
    initWordForm();
    initKeyForm();
    initUserForm();
    initPasswordToggles();
    initGlobalActions();
  }

  window.ShieldUI = {
    toast: toast,
    openModal: openModal,
    closeModal: closeModal,
    copy: copyText,
    escapeHtml: escapeHtml,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
