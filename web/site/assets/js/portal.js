/* Портал «Щит-Контур»: вход, регистрация, организации, роли и коды.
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

  function request(method, path, body) {
    var options = {
      method: method,
      headers: { Accept: "application/json" },
      credentials: "same-origin",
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
        if (!response.ok) {
          throw new Error(errorMessage(data, response.status));
        }
        return data;
      });
    });
  }

  function status(text, kind) {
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
    $("#auth-view").hidden = false;
    $("#account-view").hidden = true;
    $("#account-name").textContent = "—";
    $("#account-id").textContent = "—";
    $("#account-email").textContent = "—";
    Array.prototype.forEach.call(document.querySelectorAll("[data-auth-tab]"), function (tab) {
      tab.classList.toggle("is-active", tab.getAttribute("data-auth-tab") === mode);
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
    codeKind.addEventListener("change", function () {
      $("#reg-code-field").hidden = codeKind.value === "none";
    });

    $("#login-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      var login = $("#login").value.trim();
      if (!login) {
        status("Введите Telegram ID или email.", "error");
        return;
      }
      busy(button, true);
      status("");
      request("POST", "/auth/login", {
        login: login,
        password: $("#login-password").value,
      }).then(function () {
        $("#login-password").value = "";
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
      var code = $("#reg-code").value.trim();
      if (!email) {
        status("Укажите email.", "error");
        return;
      }
      var registered = false;
      busy(button, true);
      status("");
      request("POST", "/auth/register", {
        telegram_id: Number($("#reg-id").value),
        email: email,
        password: $("#reg-password").value,
      }).then(function () {
        // Аккаунт создан и сессия уже открыта: ошибка кода не отменяет
        // регистрацию и не должна возвращать к форме «Создать аккаунт».
        registered = true;
        $("#reg-password").value = "";
        $("#reg-code").value = "";
        if (!code) return { codeError: null, redeemed: false };
        return request("POST", "/auth/redeem", { code: code }).then(function () {
          return { codeError: null, redeemed: true };
        }, function (error) {
          return { codeError: error, redeemed: false };
        });
      }).then(function (result) {
        if (result.codeError) {
          $("#redeem-code").value = code;
        }
        return loadMe().then(function () {
          var inAccount = !!(state.me && state.me.authenticated);
          if (result.codeError) {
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
    $("#account-name").textContent = accountName(state.me);
    $("#account-id").textContent = state.me.telegram_id;
    $("#account-email").textContent = state.me.email || "—";
    var list = $("#org-list");
    list.textContent = "";
    (state.me.orgs || []).forEach(function (org) {
      var button = el("button", "org-chip", org.name);
      button.type = "button";
      button.title = "Чатов: " + org.chats_total + " · роль: " +
        (PRESET_LABELS[org.role_key] || "Пользовательская роль");
      if (org.id === state.me.active_org_id) button.classList.add("is-active");
      button.addEventListener("click", function () {
        status("");
        request("POST", "/orgs/" + org.id + "/select").then(function (me) {
          state.me = me;
          if (typeof BroadcastChannel === "function") {
            var channel = new BroadcastChannel("shield:active-org");
            channel.postMessage(me.active_org_id);
            channel.close();
          }
          renderAccount();
          refreshOrg();
        }).catch(function (error) {
          status(error.message, "error");
        });
      });
      list.appendChild(button);
    });
    $("#org-empty").hidden = (state.me.orgs || []).length > 0;
    $("#org-actions").hidden = !state.me.authenticated;
  }

  function refreshOrg() {
    state.org = activeOrg();
    state.roles = [];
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
    return Promise.all([
      request("GET", "/dashboard?days=14").then(renderSummary),
      loadRoles().then(function () {
        return can("members") ? loadMembers() : undefined;
      }),
    ]);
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

  function loadRoles() {
    return request("GET", "/orgs/" + state.org.id + "/roles").then(function (data) {
      state.roles = data.items || [];
      $("#org-role").textContent = roleName(state.org.role_key);
      renderRoles(data.permissions || []);
    }).catch(function (error) {
      status(error.message, "error");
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
      if (can("codes")) {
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
    busy(button, true);
    status("");
    request("POST", "/orgs/" + state.org.id + "/invite-codes", {
      role_key: roleKey,
    }).then(function (data) {
      status(
        "Код для роли «" + roleName(roleKey) + "»: " + data.code +
          " (действует 7 дней, одноразовый). Введите его на сайте после входа.",
        "success"
      );
    }).catch(function (error) {
      status(error.message, "error");
    }).finally(function () {
      busy(button, false);
    });
  }

  function accountName(profile) {
    return String(profile.display_name || "").trim() || "Имя неизвестно";
  }

  function loadMembers() {
    return request("GET", "/orgs/" + state.org.id + "/members").then(function (data) {
      state.members = data.items || [];
      var list = $("#member-list");
      list.textContent = "";
      state.members.forEach(function (member) {
        var row = el("div", "member-row");
        var identity = el("span", "member-identity", accountName(member) + " · ");
        identity.appendChild(el("code", "", "ID " + member.telegram_id));
        row.appendChild(identity);
        row.appendChild(el("span", "", roleName(member.role_key)));
        list.appendChild(row);
      });
      $("#members-panel").hidden = false;
    }).catch(function () {
      $("#members-panel").hidden = true;
    });
  }

  function bindAccount() {
    $("#logout").addEventListener("click", function () {
      request("POST", "/auth/logout").then(function () {
        state.me = null;
        showAuth("login");
        status("Вы вышли из кабинета.", "success");
      });
    });

    $("#create-org").addEventListener("submit", function (event) {
      event.preventDefault();
      var button = event.target.querySelector("button[type=submit]");
      busy(button, true);
      status("");
      request("POST", "/orgs", { name: $("#new-org-name").value.trim() }).then(function () {
        $("#new-org-name").value = "";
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
      busy(button, true);
      status("");
      request("PATCH", "/orgs/" + state.org.id, { name: name }).then(function (org) {
        (state.me.orgs || []).forEach(function (item) {
          if (item.id === org.id) item.name = org.name;
        });
        renderAccount();
        return refreshOrg().then(function () {
          status("Организация переименована.", "success");
        });
      }).catch(function (error) {
        status(error.message, "error");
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
      }).then(function () {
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
        status(error.message, "error");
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
})();
