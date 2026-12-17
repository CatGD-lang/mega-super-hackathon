/* Портал Phylax Chat Manager: вход, регистрация, организации, роли и коды.
 *
 * Страница portal.html — единственная, которая меняет данные: остальные
 * разделы сайта работают с данными API. Сессия — cookie portal_sid, её
 * ставит сервер; JS только шлёт запросы и перерисовывает блоки.
 */
(function () {
  "use strict";

  var API = "/api";

  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function errorMessage(data, statusCode) {
    var detail = data && data.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail)) {
      var parts = [];
      detail.forEach(function (item) {
        if (typeof item === "string" && item) {
          parts.push(item);
        } else if (item && typeof item.msg === "string" && item.msg) {
          var loc = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "";
          parts.push(loc && loc !== "body" ? loc + ": " + item.msg : item.msg);
        }
      });
      if (parts.length) return parts.join("; ");
    }
    if (data && typeof data.message === "string" && data.message) return data.message;
    return "HTTP " + statusCode;
  }

  function request(method, path, body, signal) {
    signal = signal ? AbortSignal.any([signal, page.signal]) : page.signal;
    var options = {
      method: method,
      headers: { Accept: "application/json" },
      credentials: "same-origin",
      cache: "no-store",
      signal: signal,
    };
    if (method !== "GET") {
      var token = document.cookie.match(/(?:^|;\s*)portal_csrf=([A-Za-z0-9_-]+)(?:;|$)/);
      if (token) {
        options.headers["X-CSRF-Token"] = token[1];
        options.mode = "same-origin";
        options.redirect = "error";
      }
    }
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return fetch(API + path, options).then(function (response) {
      return response.json().catch(function () {
        return {};
      }).then(function (data) {
        signal.throwIfAborted();
        if (!response.ok) {
          throw new Error(errorMessage(data, response.status));
        }
        return data;
      });
    });
  }

  function status(text, kind) {
    if (page.signal.aborted) return;
    var box = $("#portal-status");
    box.textContent = text || "";
    box.className = "portal-status" + (kind ? " is-" + kind : "");
    box.hidden = !text;
  }

  function busy(button, on) {
    if (!button) return;
    button.disabled = on;
    button.classList.toggle("is-loading", on);
  }

  // --- Состояние --------------------------------------------------------

  var state = { me: null, org: null, roles: [], members: [] };
  var page = new AbortController();
  var orgReads = new AbortController();
  var scopeChannel = typeof BroadcastChannel === "function" ? new BroadcastChannel("shield:active-org") : null;

  function announceScope() {
    if (scopeChannel) scopeChannel.postMessage("scope-changed");
  }

  function resetOrg() {
    orgReads.abort();
    orgReads = new AbortController();
    state.org = null;
    state.roles = [];
    state.members = [];
    ["role-list", "member-list", "perm-checkboxes"].forEach(function (id) { $("#" + id).textContent = ""; });
    $("#org-chat-list").textContent = "";
    ["org-rename-name", "role-key", "role-name", "redeem-code"].forEach(function (id) { $("#" + id).value = ""; });
    ["members-panel", "role-create", "kpi-grid", "org-empty-state", "org-panel", "org-chats"].forEach(function (id) {
      $("#" + id).hidden = true;
    });
  }

  function platformName(profile) {
    return profile.platform === "vk" ? "VK" : "Telegram";
  }

  var PRESET_LABELS = {
    owner: "Владелец", admin: "Администратор", analyst: "Аналитик", viewer: "Наблюдатель",
  };
  var PERMISSION_LABELS = {
    dashboard: "Просмотр обзора",
    journal: "Просмотр журнала",
    quarantine: "Просмотр карантина",
    moderate: "Выполнение действий модерации",
    rules: "Просмотр правил",
    users: "Просмотр пользователей",
    graph: "Просмотр графа связей",
    chats: "Просмотр чатов",
    settings: "Изменение настроек организации",
    members: "Просмотр участников организации",
    codes: "Создание кодов входа",
  };

  function roleName(key) {
    var role = state.roles.find(function (item) { return item.key === key; });
    return (role && role.name) || PRESET_LABELS[key] || "Пользовательская роль";
  }

  function permissionName(key) {
    return PERMISSION_LABELS[key] || "Другое право доступа";
  }

  function activeOrg() {
    if (!state.me || state.me.active_org_id === null) return null;
    var id = state.me.active_org_id;
    return (state.me.orgs || []).filter(function (org) {
      return org.id === id;
    })[0] || null;
  }

  function can(permission) {
    return (state.me && state.me.permissions || []).indexOf(permission) !== -1;
  }

  // --- Вход и регистрация ----------------------------------------------

  function showAuth(mode) {
    resetOrg();
    $("#auth-view").hidden = false;
    $("#account-view").hidden = true;
    $("#account-name").textContent = "—";
    $("#account-id").textContent = "—";
    $("#account-email").textContent = "—";
    $("#account-platform").textContent = "—";
    $("#account-avatar").textContent = "";
    $("#org-list").textContent = "";
    $("#redeem-code").value = "";
    Array.prototype.forEach.call(document.querySelectorAll("[data-auth-tab]"), function (tab) {
      var selected = tab.getAttribute("data-auth-tab") === mode;
      tab.classList.toggle("is-active", selected);
      tab.setAttribute("aria-selected", String(selected));
    });
    $("#login-form").hidden = mode !== "login";
    $("#register-form").hidden = mode !== "register";
  }

  function bindAuth() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-auth-tab]"), function (tab) {
      tab.addEventListener("click", function () {
        showAuth(tab.getAttribute("data-auth-tab"));
        status("");
      });
    });

    var codeKind = $("#reg-code-kind");
    function syncRegistration() {
      var vk = $("#reg-platform").value === "vk";
      $("#reg-id-label").textContent = vk ? "VK ID" : "Telegram ID";
      $("#reg-code-choice").hidden = vk;
      $("#reg-vk-hint").hidden = !vk;
      $("#reg-code-field").hidden = !vk && codeKind.value === "none";
      $("#reg-code").required = vk;
    }
    codeKind.addEventListener("change", syncRegistration);
    $("#reg-platform").addEventListener("change", function () {
      $("#reg-code").value = "";
      $("#reg-id").value = "";
      syncRegistration();
    });
    syncRegistration();

    $("#login-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      var login = $("#login").value.trim();
      if (!login) {
        status("Введите Telegram ID, vk:<ID> или email.", "error");
        return;
      }
      busy(button, true);
      status("");
      request("POST", "/auth/login", {
        login: login,
        password: $("#login-password").value,
      }).then(function () {
        $("#login-password").value = "";
        announceScope();
        return loadMe();
      }).catch(function (error) {
        status(error.message, "error");
      }).finally(function () {
        busy(button, false);
      });
    });

    $("#register-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      var email = $("#reg-email").value.trim();
      var vk = $("#reg-platform").value === "vk";
      var code = $("#reg-code-field").hidden ? "" : $("#reg-code").value.trim();
      // ID остаётся строкой: большие VK ID не должны терять точность в Number.
      var userId = $("#reg-id").value.trim();
      if (!/^[1-9]\d*$/.test(userId) || (vk && !code)) {
        status(vk ? "Укажите VK ID и адресный код подключения." : "Укажите Telegram ID.", "error");
        return;
      }
      if (!email) {
        status("Укажите email.", "error");
        return;
      }
      var registered = false;
      busy(button, true);
      status("");
      var body = {
        email: email,
        password: $("#reg-password").value,
      };
      if (vk) {
        body.platform = "vk";
        body.user_id = userId;
        body.code = code;
      } else {
        body.telegram_id = userId;
      }
      request("POST", "/auth/register", body).then(function () {
        // Аккаунт создан и сессия уже открыта: ошибка кода не отменяет
        // регистрацию и не должна возвращать к форме «Создать аккаунт».
        registered = true;
        $("#reg-password").value = "";
        $("#reg-code").value = "";
        if (vk) return { codeError: null, redeemed: true };
        if (!code) return { codeError: null, redeemed: false };
        return request("POST", "/auth/redeem", { code: code }).then(function () {
          return { codeError: null, redeemed: true };
        }, function (error) {
          return { codeError: error, redeemed: false };
        });
      }).then(function (result) {
        announceScope();
         return loadMe().then(function () {
           var inAccount = !!(state.me && state.me.authenticated);
           if (result.codeError) {
             if (inAccount) $("#redeem-code").value = code;
            var reason = String(result.codeError.message || "код не подошёл").replace(/[.\s]+$/, "");
            var suffix = inAccount
              ? " Введите код в кабинете ниже."
              : " Войдите и введите код в кабинете.";
            status("Аккаунт создан, но код не применён: " + reason + "." + suffix, "error");
          } else if (inAccount) {
            status(
              result.redeemed
                ? "Аккаунт создан, организация подключена."
                : "Аккаунт создан, вы вошли в кабинет.",
              "success"
            );
          }
        });
      }).catch(function (error) {
        if (registered) {
          status(
            "Аккаунт создан, но не удалось открыть кабинет: " + error.message + ". Обновите страницу.",
            "error"
          );
        } else {
          status(error.message, "error");
        }
      }).finally(function () {
        busy(button, false);
      });
    });
  }

  // --- Аккаунт и организации -------------------------------------------

  function loadMe() {
    return request("GET", "/auth/me").then(function (me) {
      state.me = me;
      if (!me.authenticated) {
        showAuth("login");
        return;
      }
      $("#auth-view").hidden = true;
      $("#account-view").hidden = false;
      renderAccount();
      return refreshOrg();
    });
  }

  function renderAccount() {
    var name = accountName(state.me);
    $("#account-name").textContent = name;
    $("#account-platform").textContent = platformName(state.me);
    $("#account-id").textContent = state.me.user_id || state.me.telegram_id;
    var avatar = $("#account-avatar");
    avatar.textContent = name.split(/\s+/).slice(0, 2).map(function (part) {
      return Array.from(part)[0];
    }).join("").toUpperCase();
    if (state.me.avatar_url === "/api/auth/avatar") {
      var principal = state.me;
      var photo = el("img", "avatar-photo");
      photo.alt = "";
      photo.addEventListener("load", function () {
        if (state.me === principal) avatar.replaceChildren(photo);
      }, { once: true });
      photo.src = principal.avatar_url;
    }
    $("#account-email").textContent = state.me.email || "—";
    renderIdentities();
    var list = $("#org-list");
    list.textContent = "";
    (state.me.orgs || []).forEach(function (org) {
      var button = el("button", "org-chip", org.name);
      button.type = "button";
      button.title = "Чатов: " + org.chats_total + " · роль: " +
        (PRESET_LABELS[org.role_key] || "Пользовательская роль");
      if (org.id === state.me.active_org_id) button.classList.add("is-active");
      button.addEventListener("click", function () {
        if (org.id === state.me.active_org_id) return;
        status("");
        Array.from(list.children).forEach(function (chip) { chip.disabled = true; });
        request("POST", "/orgs/" + org.id + "/select").then(function (me) {
          state.me = me;
          announceScope();
          renderAccount();
          return refreshOrg();
        }).catch(function (error) {
          status(error.message, "error");
        }).finally(function () {
          Array.from(list.children).forEach(function (chip) { chip.disabled = false; });
        });
      });
      list.appendChild(button);
    });
    $("#org-empty").hidden = (state.me.orgs || []).length > 0;
    $("#org-actions").hidden = !state.me.authenticated;
  }

  function renderIdentities() {
    var linked = state.me.login_identities;
    $("#login-identities").hidden = !linked;
    var form = $("#link-identity");
    form.hidden = true;
    if (!linked) return;
    ["telegram", "vk"].forEach(function (platform) {
      var block = $("[data-identity=" + platform + "]");
      var title = platform === "vk" ? "VK" : "Telegram";
      $("[data-identity-status]", block).textContent = linked[platform] ?
        "Подключён · вход: " + (platform === "vk" ? "vk:" : "") + linked[platform] : "Не подключён";
      $("[data-identity-hint]", block).hidden = !!linked[platform];
      if (!linked[platform]) {
        form.dataset.platform = platform;
        $("#link-id-label").textContent = title + " ID из сообщения бота";
        form.hidden = false;
      }
    });
  }

  function refreshOrg() {
    resetOrg();
    state.org = activeOrg();
    if (!state.org) {
      $("#org-panel").hidden = true;
      return Promise.resolve();
    }
    $("#org-panel").hidden = false;
    $("#org-name").textContent = state.org.name;
    $("#org-role").textContent = roleName(state.org.role_key);
    var rename = $("#rename-org");
    rename.hidden = !can("settings");
    $("#org-rename-name").value = state.org.name;
    var signal = orgReads.signal;
    return Promise.all([
      can("dashboard") ? request("GET", "/dashboard?days=14", undefined, signal).then(function (data) {
        if (!signal.aborted) renderSummary(data);
      }) : undefined,
      can("chats") ? loadChats(state.org, signal) : undefined,
      loadRoles(signal).then(function () {
        return !signal.aborted && can("members") ? loadMembers(signal) : undefined;
      }),
    ]).catch(function (error) {
      if (!signal.aborted) throw error;
    });
  }

  function renderChatConnection(org) {
    var canConnect = org.is_owner && !!state.me.login_identities;
    var hasVk = canConnect && !!state.me.login_identities.vk;
    $("#org-vk-command").textContent = "/linkchat " + org.id;
    $("#org-vk-connect").hidden = !hasVk;
    $("#org-vk-missing").hidden = !canConnect || hasVk;
  }

  function loadChats(org, signal) {
    var statusBox = $("#org-chats-status");
    renderChatConnection(org);
    $("#org-chats").hidden = false;
    statusBox.textContent = "Загружаем чаты…";
    return request("GET", "/orgs/" + org.id + "/chats", undefined, signal).then(function (data) {
      if (signal.aborted) return;
      var items = data.items || [];
      statusBox.textContent = items.length ? "" : "Подключённых чатов пока нет.";
      items.forEach(function (chat) {
        var title = chat.title || ("Чат " + (chat.native_peer_id || chat.chat_id));
        var label = title + " · " + platformName(chat) + (chat.enabled ? "" : " · неактивен");
        $("#org-chat-list").appendChild(el("li", "", label));
      });
    }).catch(function () {
      if (!signal.aborted) statusBox.textContent = "Не удалось загрузить список чатов.";
    });
  }

  function renderSummary(data) {
    var kpis = data.kpis || {};
    $("#kpi-chats").textContent = kpis.chats_total || 0;
    $("#kpi-events").textContent = kpis.events_total || 0;
    $("#kpi-block").textContent = kpis.block_total || 0;
    $("#kpi-quarantine").textContent = kpis.review_total || 0;
    var empty = (kpis.chats_total || 0) === 0;
    $("#org-empty-state").hidden = !empty;
    $("#kpi-grid").hidden = empty;
  }

  function loadRoles(signal) {
    signal = signal || orgReads.signal;
    return request("GET", "/orgs/" + state.org.id + "/roles", undefined, signal).then(function (data) {
      if (signal.aborted) return;
      state.roles = data.items || [];
      $("#org-role").textContent = roleName(state.org.role_key);
      renderRoles(data.permissions || []);
    }).catch(function (error) {
      if (!signal.aborted) status(error.message, "error");
    });
  }

  function renderRoles(permissions) {
    var list = $("#role-list");
    list.textContent = "";
    state.roles.forEach(function (role) {
      var row = el("div", "role-row");
      var info = el("div", "role-info");
      info.appendChild(el("strong", "", role.name));
      if (role.preset) info.appendChild(el("span", "role-key", "Готовая роль"));
      info.appendChild(el("span", "role-perms", (role.perms || []).map(permissionName).join(", ") || "Нет прав доступа"));
      row.appendChild(info);
      var carriesModerate = (role.perms || []).indexOf("moderate") !== -1;
      if (can("codes") && role.key !== "owner" && (!carriesModerate || can("moderate"))) {
        var button = el("button", "btn btn-ghost btn-sm", "Код входа");
        button.type = "button";
        button.addEventListener("click", function () {
          createInvite(role.key, button);
        });
        row.appendChild(button);
      }
      list.appendChild(row);
    });

    $("#role-create").hidden = !can("settings");
    var box = $("#perm-checkboxes");
    if (!box.childElementCount) {
      permissions.forEach(function (permission) {
        if (permission === "moderate" && !can("moderate")) return;
        var label = el("label", "perm-item");
        var input = document.createElement("input");
        input.type = "checkbox";
        input.value = permission;
        label.appendChild(input);
        label.appendChild(document.createTextNode(" " + permissionName(permission)));
        box.appendChild(label);
      });
    }
  }

  function createInvite(roleKey, button) {
    var signal = orgReads.signal;
    busy(button, true);
    status("");
    request("POST", "/orgs/" + state.org.id + "/invite-codes", {
      role_key: roleKey,
    }, signal).then(function (data) {
      status(
        "Код для роли «" + roleName(roleKey) + "»: " + data.code +
          " (действует 7 дней, одноразовый). Введите его на сайте после входа.",
        "success"
      );
    }).catch(function (error) {
      if (!signal.aborted) status(error.message, "error");
    }).finally(function () {
      busy(button, false);
    });
  }

  function accountName(profile) {
    return String(profile.display_name || "").trim() || "Имя неизвестно";
  }

  function loadMembers(signal) {
    return request("GET", "/orgs/" + state.org.id + "/members", undefined, signal).then(function (data) {
      if (signal.aborted) return;
      state.members = data.items || [];
      var list = $("#member-list");
      list.textContent = "";
      state.members.forEach(function (member) {
        var row = el("div", "member-row");
        var identity = el("span", "member-identity", accountName(member) + " · ");
        identity.appendChild(el("code", "", platformName(member) + " ID " + (member.user_id || member.telegram_id)));
        row.appendChild(identity);
        row.appendChild(el("span", "", roleName(member.role_key)));
        list.appendChild(row);
      });
      $("#members-panel").hidden = false;
    }).catch(function () {
      if (!signal.aborted) $("#members-panel").hidden = true;
    });
  }

  function bindAccount() {
    $("#logout").addEventListener("click", function () {
      var button = $("#logout");
      busy(button, true);
      request("POST", "/auth/logout").then(function () {
        state.me = null;
        $("#link-identity").reset();
        announceScope();
        showAuth("login");
        status("Вы вышли из кабинета.", "success");
      }).catch(function (error) {
        status(error.message, "error");
      }).finally(function () {
        busy(button, false);
      });
    });

    $("#link-identity").addEventListener("submit", function (event) {
      event.preventDefault();
      var form = event.target;
      var button = form.querySelector("button[type=submit]");
      var account = state.me;
      busy(button, true);
      status("");
      request("POST", "/auth/link-identity", {
        platform: form.dataset.platform,
        user_id: $("#link-id").value.trim(),
        code: $("#link-code").value.trim(),
        password: $("#link-password").value,
      }).then(function (data) {
        if (state.me !== account) return;
        form.reset();
        account.login_identities = data.login_identities;
        renderIdentities();
        if (state.org) renderChatConnection(state.org);
        status("Профиль привязан. Теперь можно войти по любому из двух ID.", "success");
      }).catch(function (error) {
        if (state.me === account) status(error.message, "error");
      }).finally(function () {
        $("#link-password").value = "";
        busy(button, false);
      });
    });

    $("#create-org").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      busy(button, true);
      status("");
      request("POST", "/orgs", { name: $("#new-org-name").value.trim() }).then(function () {
        $("#new-org-name").value = "";
        announceScope();
        return loadMe();
      }).catch(function (error) {
        status(error.message, "error");
      }).finally(function () {
        busy(button, false);
      });
    });

    $("#rename-org").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      var name = $("#org-rename-name").value.trim();
      var signal = orgReads.signal;
      busy(button, true);
      status("");
      request("PATCH", "/orgs/" + state.org.id, { name: name }, signal).then(function (org) {
        (state.me.orgs || []).forEach(function (item) {
          if (item.id === org.id) item.name = org.name;
        });
        renderAccount();
        return refreshOrg().then(function () {
          status("Организация переименована.", "success");
        });
      }).catch(function (error) {
        if (!signal.aborted) status(error.message, "error");
      }).finally(function () {
        busy(button, false);
      });
    });

    $("#redeem").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      busy(button, true);
      status("");
      request("POST", "/auth/redeem", { code: $("#redeem-code").value.trim() }).then(function (data) {
        $("#redeem-code").value = "";
        announceScope();
        status("Организация «" + data.redeemed.org.name + "» подключена.", "success");
        return loadMe();
      }).catch(function (error) {
        status(error.message, "error");
      }).finally(function () {
        busy(button, false);
      });
    });

    $("#role-create").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      var signal = orgReads.signal;
      var perms = Array.prototype.map.call(
        document.querySelectorAll("#perm-checkboxes input:checked"),
        function (input) {
          return input.value;
        }
      );
      busy(button, true);
      status("");
      request("POST", "/orgs/" + state.org.id + "/roles", {
        key: $("#role-key").value.trim(),
        name: $("#role-name").value.trim(),
        perms: perms,
      }, signal).then(function () {
        $("#role-key").value = "";
        $("#role-name").value = "";
        Array.prototype.forEach.call(
          document.querySelectorAll("#perm-checkboxes input"),
          function (input) {
            input.checked = false;
          }
        );
        return loadRoles();
      }).catch(function (error) {
        if (!signal.aborted) status(error.message, "error");
      }).finally(function () {
        busy(button, false);
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    bindAuth();
    bindAccount();
    loadMe().catch(function (error) {
      showAuth("login");
      status(error.message, "error");
    });
  });
  if (scopeChannel) scopeChannel.onmessage = function () {
    state.me = null;
    showAuth("login");
    status("");
    page.abort();
    window.location.reload();
  };
  window.addEventListener("pagehide", function () {
    page.abort();
    state.me = null;
    showAuth("login");
  });
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) window.location.reload();
  });
})();
