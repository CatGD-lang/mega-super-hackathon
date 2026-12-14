(function () {
  "use strict";

  const $ = (selector, root) => (root || document).querySelector(selector);
  const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));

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
        button.dataset.confirmText || "Подтвердите, чтобы выполнить действие.";
    }
    confirmCallback = function () {
      if (button.hasAttribute("data-remove-row")) {
        const row = button.closest("tr");
        if (row) {
          row.remove();
        }
      }
      toast(button.dataset.confirmDone || "Действие выполнено.", "success");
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

      if (event.target.closest("[data-sidebar-close]")) {
        closeSidebar();
      }
    });

    document.addEventListener("change", (event) => {
      const select = event.target.closest("[data-auto-submit]");
      if (select && select.form) {
        select.form.submit();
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
    initPasswordToggles();
    initGlobalActions();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
