(function () {
  "use strict";

  var SESSION_KEY = "shield_static_session";
  var TENANT_KEY = "shield_static_tenant";
  var PASSWORD = "demo123";
  var ADMIN_ROLES = ["platform_admin", "tenant_admin"];
  var RESTRICTED_PAGES = {
    "rules.html": true,
    "integrations.html": true,
    "users.html": true,
    "playground.html": true,
  };
  var TENANTS = {
    "academy-top": { name: "АНО ДПО «Академия ТОП»", short: "Академия ТОП" },
    "municipal-pilot": { name: "Муниципальный лицей №7", short: "Лицей №7" },
    "north-networks": { name: "ООО «Северные сети»", short: "Северные сети" },
  };
  var ACCOUNTS = {
    "super@shield.local": {
      email: "super@shield.local",
      name: "Сергей Кузнецов",
      role: "platform_admin",
      roleLabel: "Админ нескольких чатов",
      roleShort: "Админ чата",
      tenantSlug: "academy-top",
    },
    "admin@academy-top.ru": {
      email: "admin@academy-top.ru",
      name: "Ирина Соколова",
      role: "tenant_admin",
      roleLabel: "Админ чата",
      roleShort: "Админ чата",
      tenantSlug: "academy-top",
    },
    "moderator@academy-top.ru": {
      email: "moderator@academy-top.ru",
      name: "Павел Морозов",
      role: "moderator",
      roleLabel: "Модератор",
      roleShort: "Модератор",
      tenantSlug: "academy-top",
    },
    "auditor@academy-top.ru": {
      email: "auditor@academy-top.ru",
      name: "Елена Ветрова",
      role: "auditor",
      roleLabel: "Аудитор",
      roleShort: "Аудитор",
      tenantSlug: "academy-top",
    },
    "admin@municipal-pilot.ru": {
      email: "admin@municipal-pilot.ru",
      name: "Мария Лебедева",
      role: "tenant_admin",
      roleLabel: "Админ чата",
      roleShort: "Админ чата",
      tenantSlug: "municipal-pilot",
    },
    "admin@north-networks.ru": {
      email: "admin@north-networks.ru",
      name: "Артём Белов",
      role: "tenant_admin",
      roleLabel: "Админ чата",
      roleShort: "Админ чата",
      tenantSlug: "north-networks",
    },
  };

  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function $$(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }

  function writeRaw(key, value) {
    try {
      window.localStorage.setItem(key, value);
      return;
    } catch (error) {
      try {
        window.sessionStorage.setItem(key, value);
      } catch (ignored) {}
    }
  }

  function readRaw(key) {
    try {
      var value = window.localStorage.getItem(key);
      if (value !== null) {
        return value;
      }
    } catch (error) {}
    try {
      return window.sessionStorage.getItem(key);
    } catch (ignored) {
      return null;
    }
  }

  function removeRaw(key) {
    try {
      window.localStorage.removeItem(key);
    } catch (error) {}
    try {
      window.sessionStorage.removeItem(key);
    } catch (ignored) {}
  }

  function getSession() {
    var raw = readRaw(SESSION_KEY);
    if (!raw) {
      return null;
    }
    try {
      var data = JSON.parse(raw);
      if (data && data.email && data.role) {
        return data;
      }
    } catch (error) {}
    return null;
  }

  function setSession(data) {
    writeRaw(SESSION_KEY, JSON.stringify(data));
    if (data.tenantSlug) {
      writeRaw(TENANT_KEY, data.tenantSlug);
    }
  }

  function clearSession() {
    removeRaw(SESSION_KEY);
    removeRaw(TENANT_KEY);
  }

  function currentPage() {
    var name = (window.location.pathname.split("/").pop() || "").toLowerCase();
    if (!name || name === "index" || name === "login") {
      return "index.html";
    }
    return name;
  }

  function initials(name) {
    var parts = String(name || "").split(/\s+/).filter(Boolean);
    if (!parts.length) {
      return "Щ";
    }
    if (parts.length === 1) {
      return parts[0].charAt(0).toUpperCase();
    }
    return (parts[0].charAt(0) + parts[1].charAt(0)).toUpperCase();
  }

  function toast(message, type) {
    if (window.ShieldUI && typeof window.ShieldUI.toast === "function") {
      window.ShieldUI.toast(message, type);
      return;
    }
    var host = document.getElementById("toast-host");
    if (!host || !message) {
      return;
    }
    var node = document.createElement("div");
    node.className = "toast" + (type ? " toast-" + type : "");
    node.setAttribute("role", "status");
    var icon = document.createElement("span");
    icon.className = "toast-icon";
    icon.textContent = type === "success" ? "✓" : type === "error" ? "!" : "i";
    var text = document.createElement("span");
    text.textContent = message;
    node.appendChild(icon);
    node.appendChild(text);
    host.appendChild(node);
    window.requestAnimationFrame(function () {
      node.classList.add("show");
    });
    window.setTimeout(function () {
      node.classList.remove("show");
      window.setTimeout(function () {
        node.remove();
      }, 240);
    }, 3600);
  }

  function resolveTenant(session) {
    var slug = session.tenantSlug;
    if (session.role === "platform_admin") {
      var saved = readRaw(TENANT_KEY);
      if (saved && TENANTS[saved]) {
        slug = saved;
      }
    }
    if (!TENANTS[slug]) {
      slug = "academy-top";
    }
    return slug;
  }

  function applyTenantName(slug) {
    var tenant = TENANTS[slug] || TENANTS["academy-top"];
    $$(".sidebar-tenant-name").forEach(function (node) {
      node.textContent = tenant.short;
    });
  }

  function applyIdentity(session) {
    var slug = resolveTenant(session);
    var tenant = TENANTS[slug];
    session.tenantSlug = slug;
    applyTenantName(slug);

    $$(".user-name").forEach(function (node) {
      node.textContent = session.name;
    });
    $$(".user-role").forEach(function (node) {
      node.textContent = session.roleShort || session.role;
    });
    $$(".avatar").forEach(function (node) {
      node.textContent = initials(session.name);
    });
    $$(".topbar-user").forEach(function (node) {
      node.title = session.email + " · " + (session.roleLabel || session.role);
    });

    if (!ADMIN_ROLES.includes(session.role)) {
      $$(".nav-item").forEach(function (link) {
        var href = link.getAttribute("href") || "";
        if (/^(rules|integrations|users|playground)\.html/.test(href)) {
          link.remove();
        }
      });
      if (session.role === "auditor") {
        $$(".decision-actions").forEach(function (node) {
          node.hidden = true;
        });
      }
    }

    if (session.role === "platform_admin") {
      injectTenantSwitcher(session, slug);
    }
  }

  function injectTenantSwitcher(session, activeSlug) {
    var right = $(".topbar-right");
    if (!right || right.querySelector(".tenant-switcher")) {
      return;
    }
    var wrap = document.createElement("div");
    wrap.className = "tenant-switcher static-tenant-switcher";
    wrap.title = "Демо: переключение чата";

    var icon = document.createElement("span");
    icon.className = "tenant-switcher-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.innerHTML = '<svg class="icon" aria-hidden="true" focusable="false"><use href="#i-building"></use></svg>';

    var select = document.createElement("select");
    select.className = "select select-sm tenant-select";
    select.id = "static-tenant-select";
    select.setAttribute("aria-label", "Текущий чат (демо, сохраняется в localStorage)");
    Object.keys(TENANTS).forEach(function (slug) {
      var option = document.createElement("option");
      option.value = slug;
      option.textContent = TENANTS[slug].name;
      select.appendChild(option);
    });
    select.value = activeSlug;
    select.addEventListener("change", function () {
      var slug = select.value;
      session.tenantSlug = slug;
      setSession(session);
      writeRaw(TENANT_KEY, slug);
      applyTenantName(slug);
      toast("Демо: чат переключён на «" + TENANTS[slug].short + "». Данные страницы остаются синтетическими.", "success");
    });

    wrap.appendChild(icon);
    wrap.appendChild(select);
    right.insertBefore(wrap, right.firstChild);
  }

  function pageMap(pathname) {
    if (pathname === "/" || pathname === "") {
      return "dashboard.html";
    }
    if (pathname === "/login" || pathname === "/logout") {
      return "index.html";
    }
    var clean = pathname.replace(/^\/+/, "");
    if (!clean) {
      return "dashboard.html";
    }
    if (clean.indexOf("static/") === 0) {
      return "assets/" + clean.slice("static/".length);
    }
    var match = /^(quarantine|journal|graph|rules|integrations|users|playground)(\/)?$/.exec(clean);
    if (match) {
      return match[1] + ".html";
    }
    return null;
  }

  function handleLogout(event) {
    var link = event.target.closest && event.target.closest(".logout-btn");
    if (!link) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    clearSession();
    window.location.href = "index.html";
  }

  function handleServerLink(event) {
    var link = event.target.closest && event.target.closest("a[href]");
    if (!link) {
      return;
    }
    var href = link.getAttribute("href") || "";
    if (href.charAt(0) !== "/" || href.indexOf("//") === 0) {
      return;
    }
    var url;
    try {
      url = new URL(href, window.location.href);
    } catch (error) {
      return;
    }
    var target = pageMap(url.pathname);
    if (!target) {
      return;
    }
    event.preventDefault();
    if (url.pathname === "/logout") {
      clearSession();
      window.location.href = "index.html";
      return;
    }
    window.location.href = target + url.search + url.hash;
  }

  function handlePostForm(event) {
    var form = event.target;
    if (!form || form.tagName !== "FORM" || form.id === "login-form") {
      return;
    }
    var method = String(form.getAttribute("method") || "get").toLowerCase();
    if (method !== "post" || form.hasAttribute("data-demo-form")) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();

    var action = form.getAttribute("action") || "";
    var select = form.querySelector('select[name="tenant"]');
    if (select && /tenant/i.test(action)) {
      var session = getSession();
      if (session && TENANTS[select.value]) {
        session.tenantSlug = select.value;
        setSession(session);
        writeRaw(TENANT_KEY, select.value);
        applyTenantName(select.value);
      }
    }
    toast("Демо: действие выполнено. В статической версии сервер не вызывается.", "success");
  }

  function loginAlert() {
    var existing = document.getElementById("static-login-error");
    if (existing) {
      return existing;
    }
    var form = document.getElementById("login-form");
    if (!form || !form.parentNode) {
      return null;
    }
    var node = document.createElement("div");
    node.id = "static-login-error";
    node.className = "alert alert-danger";
    node.setAttribute("role", "alert");
    node.style.display = "none";
    form.parentNode.insertBefore(node, form);
    return node;
  }

  function showLoginError(message) {
    var node = loginAlert();
    if (!node) {
      toast(message, "error");
      return;
    }
    node.textContent = message;
    node.style.display = "flex";
  }

  function hideLoginError() {
    var node = document.getElementById("static-login-error");
    if (node) {
      node.style.display = "none";
    }
  }

  function initLogin() {
    var form = document.getElementById("login-form");
    if (!form) {
      return;
    }
    var email = document.getElementById("email");
    var password = document.getElementById("password");
    if (email) {
      email.addEventListener("input", hideLoginError);
    }
    if (password) {
      password.addEventListener("input", hideLoginError);
    }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var typedEmail = email ? email.value.trim().toLowerCase() : "";
      var typedPassword = password ? password.value : "";
      var account = ACCOUNTS[typedEmail];
      if (!account || typedPassword !== PASSWORD) {
        showLoginError("Неверная почта или пароль. Используйте демо-аккаунт из списка ниже; пароль demo123.");
        return;
      }
      var session = JSON.parse(JSON.stringify(account));
      var savedTenant = readRaw(TENANT_KEY);
      if (account.role === "platform_admin" && savedTenant && TENANTS[savedTenant]) {
        session.tenantSlug = savedTenant;
      }
      session.loginAt = new Date().toISOString();
      setSession(session);
      window.location.href = "dashboard.html";
    });
  }

  function startDemo() {
    if (!session) {
      window.location.replace("index.html");
      return;
    }
    if (RESTRICTED_PAGES[page] && !ADMIN_ROLES.includes(session.role)) {
      window.location.replace("dashboard.html?denied=1");
      return;
    }
    document.addEventListener("click", handleLogout, true);
    document.addEventListener("click", handleServerLink, true);
    document.addEventListener("submit", handlePostForm, true);
    applyIdentity(session);
    if (/[?&]denied=1/.test(window.location.search)) {
      window.setTimeout(function () {
        toast("Демо: у этой роли нет доступа к разделу.", "error");
      }, 300);
    }
  }

  var page = currentPage();
  var session = getSession();
  var isLogin = page === "index.html";

  if (isLogin) {
    initLogin();
    return;
  }

  /* Сначала проверяем реальную сессию портала (cookie portal_sid).
   *
   * Если человек вошёл через portal.html, демо-гейт молчит: страницу
   * наполняют shield-api.js и live.js реальными данными из БД бота.
   * Если реальной сессии нет — работает прежний демо-вход demo123.
   */
  fetch("/api/auth/me", {
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  })
    .then(function (response) {
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      return response.json();
    })
    .then(function (data) {
      if (data && data.authenticated) {
        document.documentElement.setAttribute("data-live", "1");
        return;
      }
      startDemo();
    })
    .catch(function () {
      startDemo();
    });
})();
