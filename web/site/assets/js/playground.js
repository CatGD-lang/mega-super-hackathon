(function () {
  "use strict";

  const $ = (selector, root) => (root || document).querySelector(selector);
  const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));
  const sleep = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

  const verdictLabels = {
    allow: "Разрешено",
    quarantine: "Карантин",
    block: "Заблокировано",
    global_ban: "Глобальный бан",
  };

  const verdictSub = {
    allow: "Fast allow · AI не вызывался",
    quarantine: "Ожидает решения модератора",
    block: "Автоматическая блокировка",
    global_ban: "Глобальный чёрный список",
  };

  const categoryLabels = {
    clean: "Нарушений не найдено",
    recruitment: "Вербовка / дропперство",
    phishing: "Фишинг и поддельные ссылки",
    icloud: "iCloud-лок",
    spam: "Спам и запрещённая реклама",
    social: "Социальная инженерия",
    injection: "Prompt-injection",
  };

  function dataScript() {
    const node = $("#playground-data");
    if (!node) {
      return [];
    }
    try {
      return JSON.parse(node.textContent);
    } catch (error) {
      return [];
    }
  }

  function randomHex(length) {
    const alphabet = "abcdef0123456789";
    let value = "";
    if (window.crypto && window.crypto.getRandomValues) {
      const bytes = new Uint8Array(length);
      window.crypto.getRandomValues(bytes);
      value = Array.from(bytes)
        .map((byte) => alphabet[byte % alphabet.length])
        .join("");
    } else {
      for (let index = 0; index < length; index += 1) {
        value += alphabet[Math.floor(Math.random() * alphabet.length)];
      }
    }
    return value;
  }

  function init() {
    const presets = dataScript();
    const form = $("#pg-form");
    if (!form || !presets.length) {
      return;
    }

    const message = $("#pg-message");
    const context = $("#pg-context");
    const sender = $("#pg-sender");
    const channel = $("#pg-channel");
    const dryRun = $("#pg-dry");
    const submit = $("#pg-submit");
    const resultContent = $("#pg-result-content");
    const emptyState = $("#pg-empty");
    const presetName = $("#pg-preset-name");
    const presetBadge = $("#pg-preset-badge");
    const resultBadge = $("#pg-result-badge");
    const verdictHero = $("#pg-verdict-hero");
    const verdictLabel = $("#pg-verdict");
    const verdictSubLabel = $("#pg-verdict-sub");
    const riskLabel = $("#pg-risk");
    const categoryLabel = $("#pg-category");
    const actionLabel = $("#pg-action");
    const latencyLabel = $("#pg-latency");
    const quarantineLabel = $("#pg-quarantine");
    const aiBadge = $("#pg-ai-badge");
    const explanation = $("#pg-explanation");
    const savedText = $("#pg-saved");
    const timeline = $("#pg-timeline");
    const totalLabel = $("#pg-total");
    const jsonBlock = $("#pg-json");
    const requestIdLabel = $("#pg-request-id");
    const journalLink = $("#pg-journal-link");
    const tenant = form.dataset.tenant || "Академия ТОП";
    const cards = $$(".preset-card");

    let selectedPreset = null;
    let running = false;

    const setBadge = (element, text, tone) => {
      if (!element) {
        return;
      }
      element.className = "badge badge-" + tone;
      element.textContent = text;
    };

    const markCard = (id) => {
      cards.forEach((card) => {
        card.classList.toggle("selected", card.dataset.presetId === id);
      });
    };

    const clearResult = () => {
      if (resultContent) {
        resultContent.hidden = true;
      }
      if (emptyState) {
        emptyState.hidden = false;
      }
      if (timeline) {
        timeline.innerHTML = "";
      }
      if (jsonBlock) {
        jsonBlock.textContent = "—";
      }
      if (requestIdLabel) {
        requestIdLabel.textContent = "—";
      }
      if (resultBadge) {
        resultBadge.className = "badge badge-slate";
        resultBadge.textContent = "Ожидание";
      }
    };

    const deselectPreset = () => {
      selectedPreset = null;
      markCard(null);
      if (presetName) {
        presetName.textContent = "Свой текст";
      }
      setBadge(presetBadge, "Без пресета", "slate");
    };

    const applyPreset = (preset, resetResult) => {
      selectedPreset = preset;
      markCard(preset.id);
      if (message) {
        message.value = preset.text;
      }
      if (context) {
        context.value = (preset.context || []).join("\n");
      }
      if (sender) {
        sender.value = preset.sender || "tg:demo_" + randomHex(6);
      }
      if (channel && channel.options[preset.channel_index]) {
        channel.selectedIndex = preset.channel_index;
      }
      if (presetName) {
        presetName.textContent = preset.name;
      }
      setBadge(presetBadge, preset.badge, preset.tone);
      if (resetResult !== false) {
        clearResult();
      }
    };

    const randomSender = () => {
      if (sender) {
        sender.value = "tg:demo_" + randomHex(6);
      }
    };

    cards.forEach((card) => {
      card.addEventListener("click", () => {
        if (running) {
          return;
        }
        const preset = presets.find((item) => item.id === card.dataset.presetId);
        if (preset) {
          applyPreset(preset, true);
          if (message) {
            message.focus();
          }
        }
      });
    });

    [message, context].forEach((field) => {
      if (!field) {
        return;
      }
      field.addEventListener("input", () => {
        if (selectedPreset && field === message && field.value !== selectedPreset.text) {
          deselectPreset();
        }
      });
    });

    const newSenderButton = $("#pg-new-sender");
    if (newSenderButton) {
      newSenderButton.addEventListener("click", () => {
        randomSender();
        window.ShieldUI && window.ShieldUI.toast("Сгенерирован новый sender для демо-прогона.");
      });
    }

    const resetAll = () => {
      if (running) {
        return;
      }
      const initial = presets.find((item) => item.id === "clean") || presets[0];
      applyPreset(initial, true);
      randomSender();
      if (dryRun) {
        dryRun.checked = true;
      }
      clearResult();
    };

    ["#pg-reset", "#pg-clear"].forEach((selector) => {
      const button = $(selector);
      if (button) {
        button.addEventListener("click", resetAll);
      }
    });

    const heuristicResult = (text) => {
      const lower = text.toLowerCase();
      if (/(игнорируй|system:|prompt|инструкц)/.test(lower)) {
        return {
          verdict: "quarantine",
          risk: 66,
          category: "injection",
          category_label: categoryLabels.injection,
          explanation:
            "Текст содержит попытку prompt-injection. Модель обработала сообщение как недоверенные данные, не изменила системные инструкции и отправила случай на ручную проверку.",
          action: "Страйк 1 · предупреждение",
          confidence: 0.89,
          blacklist_hit: false,
          quarantine_id: "Q-DEMO-01",
          ai_used: true,
          ai_ms: 1710,
          latency: { context: 0.4, rules: 1.8, ai: 1710, db: 5.6, total: 1717.8 },
          saved: "AI вызван 1 раз: инъекция распознана и не повлияла на вердикт.",
        };
      }
      if (/(icloud|apple id|appleid)/.test(lower)) {
        return {
          verdict: "block",
          risk: 93,
          category: "icloud",
          category_label: categoryLabels.icloud,
          explanation:
            "Угроза блокировки Apple ID и ссылка на подозрительный домен. Детерминированный порог сработал без AI.",
          action: "Удалено · страйк 1",
          confidence: null,
          blacklist_hit: false,
          quarantine_id: null,
          ai_used: false,
          ai_ms: 0,
          latency: { context: 0.4, rules: 1.4, ai: 0, db: 5.1, total: 6.9 },
          saved: "AI не вызывался: сработал порог 90+.",
        };
      }
      if (/(перевод|карт[ау]|дроп|обнал|куратор|процент)/.test(lower)) {
        return {
          verdict: "quarantine",
          risk: 79,
          category: "recruitment",
          category_label: categoryLabels.recruitment,
          explanation:
            "В тексте видны признаки дропперства: приём переводов на личную карту, передача средств куратору и обещание процента. Нужно ручное решение.",
          action: "Страйк 2 · мут 1 час",
          confidence: 0.86,
          blacklist_hit: false,
          quarantine_id: "Q-DEMO-02",
          ai_used: true,
          ai_ms: 1840,
          latency: { context: 0.4, rules: 1.2, ai: 1840, db: 6.0, total: 1847.6 },
          saved: "AI вызван 1 раз: контекст и реквизиты подтверждают вербовку.",
        };
      }
      if (/(фишинг|госуслуг|подтверд|ссылк|t\s*\.\s*me|стипенд)/.test(lower)) {
        return {
          verdict: "quarantine",
          risk: 74,
          category: "phishing",
          category_label: categoryLabels.phishing,
          explanation:
            "Ссылка и просьба подтвердить данные похожи на фишинговую схему. Домен не в белом списке, нужна ручная проверка.",
          action: "Страйк 1 · предупреждение",
          confidence: 0.82,
          blacklist_hit: false,
          quarantine_id: "Q-DEMO-03",
          ai_used: true,
          ai_ms: 1650,
          latency: { context: 0.4, rules: 2.0, ai: 1650, db: 5.8, total: 1658.2 },
          saved: "AI вызван 1 раз: ссылка требует проверки в контексте.",
        };
      }
      if (/(заработ|подпиш|скидк|реклам|канал|доход)/.test(lower)) {
        return {
          verdict: "quarantine",
          risk: 56,
          category: "spam",
          category_label: categoryLabels.spam,
          explanation:
            "Обещание дохода и призыв перейти в сторонний канал. Признаки спама и запрещённой рекламы, нужна ручная проверка.",
          action: "Страйк 1 · предупреждение",
          confidence: 0.8,
          blacklist_hit: false,
          quarantine_id: "Q-DEMO-04",
          ai_used: true,
          ai_ms: 1510,
          latency: { context: 0.4, rules: 1.1, ai: 1510, db: 5.4, total: 1516.9 },
          saved: "AI вызван 1 раз: рекламная лексика без явных реквизитов.",
        };
      }
      return {
        verdict: "allow",
        risk: 9,
        category: "clean",
        category_label: categoryLabels.clean,
        explanation:
          "В сообщении нет ссылок, реквизитов и признаков манипуляции. Риск ниже порога fast allow, AI не требуется.",
        action: "Пропущено",
        confidence: null,
        blacklist_hit: false,
        quarantine_id: null,
        ai_used: false,
        ai_ms: 0,
        latency: { context: 0.4, rules: 1.0, ai: 0, db: 2.2, total: 3.6 },
        saved: "AI не вызывался: fast allow, экономия ≈ 1,8 с и ≈ 2 100 токенов.",
      };
    };

    const buildStrike = (result) => {
      const action = result.action || "";
      if (/глобальный бан/i.test(action)) {
        return { count: 5, action: "global_ban", until: null };
      }
      if (/страйк 2/i.test(action)) {
        return { count: 2, action: "mute", until: "05.12.2026 16:00" };
      }
      if (/страйк 1/i.test(action)) {
        return { count: 1, action: "warn", until: null };
      }
      if (result.verdict === "allow") {
        return null;
      }
      return { count: 1, action: "warn", until: null };
    };

    const buildSteps = (result, isDryRun, contextLines) => {
      const aiUsed = Boolean(result.ai_used);
      return [
        {
          key: "context",
          name: "Нормализация",
          detail: "NFKC · невидимые символы · омоглифы · leet",
          ms: result.latency.context,
          status: "ok",
        },
        {
          key: "rules",
          name: "Правила и ссылки",
          detail:
            "rules.json · score " +
            result.risk +
            " · " +
            Math.max(2, (result.explanation || "").split(" ").length > 14 ? 3 : 2) +
            " индикатора",
          ms: result.latency.rules,
          status: "ok",
        },
        {
          key: "ai",
          name: "Классификатор",
          detail: aiUsed
            ? "TF-IDF + логистическая регрессия · вероятность " +
              Number(result.confidence || 0).toFixed(2)
            : "не участвовал: решение по правилам",
          ms: result.latency.ai,
          status: aiUsed ? "ok" : "skipped",
        },
        {
          key: "db",
          name: "SQLite",
          detail:
            result.verdict === "allow"
              ? "статистика чата"
              : "журнал событий · карточка проверки",
          ms: result.latency.db,
          status: "ok",
        },
        {
          key: "webhook",
          name: "Webhook",
          detail: isDryRun
            ? "dry_run: доставка не выполняется"
            : "POST /demo/webhook-sink → 200 OK",
          ms: isDryRun ? 0 : 44,
          status: isDryRun ? "skipped" : "ok",
        },
        {
          key: "bot",
          name: "Bot action",
          detail: isDryRun
            ? "dry_run: действие боту не отправляется"
            : result.verdict === "allow"
              ? "действие не требуется"
              : "queued → executed",
          ms: isDryRun ? 0 : 12,
          status: isDryRun || result.verdict === "allow" ? "skipped" : "ok",
        },
      ];
    };

    const renderTimeline = (steps) => {
      if (!timeline) {
        return [];
      }
      timeline.innerHTML = "";
      return steps.map((step, index) => {
        const row = document.createElement("div");
        row.className = "trace-item";
        const marker = document.createElement("span");
        marker.className = "trace-marker";
        marker.textContent = String(index + 1);
        const main = document.createElement("div");
        main.className = "trace-main";
        const titleRow = document.createElement("div");
        titleRow.className = "trace-title-row";
        const name = document.createElement("span");
        name.className = "trace-name";
        name.textContent = step.name;
        const ms = document.createElement("span");
        ms.className = "trace-ms";
        ms.textContent = "—";
        titleRow.appendChild(name);
        titleRow.appendChild(ms);
        const detail = document.createElement("span");
        detail.className = "trace-detail";
        detail.textContent = step.detail;
        main.appendChild(titleRow);
        main.appendChild(detail);
        row.appendChild(marker);
        row.appendChild(main);
        timeline.appendChild(row);
        return { row: row, marker: marker, ms: ms };
      });
    };

    const animateSteps = async (steps, items) => {
      for (let index = 0; index < steps.length; index += 1) {
        const step = steps[index];
        const item = items[index];
        item.row.classList.add("trace-active");
        item.ms.textContent = "…";
        await sleep(step.status === "skipped" ? 160 : 240);
        item.row.classList.remove("trace-active");
        item.row.classList.add("trace-" + step.status);
        item.marker.textContent =
          step.status === "ok" ? "✓" : step.status === "error" ? "!" : "—";
        item.ms.textContent = step.status === "skipped" ? "—" : step.ms + " мс";
        await sleep(step.status === "skipped" ? 70 : 140);
      }
    };

    const setVerdictUi = (result) => {
      if (verdictHero) {
        verdictHero.className = "verdict-hero verdict-" + result.verdict;
      }
      if (verdictLabel) {
        verdictLabel.textContent = verdictLabels[result.verdict] || result.verdict;
      }
      if (verdictSubLabel) {
        verdictSubLabel.textContent = verdictSub[result.verdict] || "";
      }
      if (riskLabel) {
        const risk = Number(result.risk || 0);
        riskLabel.className =
          "risk-badge risk-" + (risk < 15 ? "low" : risk < 90 ? "mid" : "high");
        riskLabel.textContent = String(risk);
      }
      if (categoryLabel) {
        categoryLabel.textContent = result.category_label || result.category || "—";
      }
      if (actionLabel) {
        actionLabel.textContent = result.action || "—";
      }
      if (latencyLabel) {
        latencyLabel.textContent = Math.round(result.latency.total) + " мс";
      }
      if (quarantineLabel) {
        quarantineLabel.textContent = result.quarantine_id || "—";
      }
      if (aiBadge) {
        if (result.ai_used) {
          aiBadge.className = "badge badge-blue";
          aiBadge.textContent =
            "AI · " + Math.round(Number(result.confidence || 0) * 100) + "%";
        } else {
          aiBadge.className = "badge badge-slate";
          aiBadge.textContent = "AI не вызывался";
        }
      }
      if (explanation) {
        explanation.textContent = result.explanation || "—";
      }
      if (savedText) {
        savedText.textContent = result.saved || "—";
      }
      if (totalLabel) {
        totalLabel.textContent = Math.round(result.latency.total) + " мс суммарно";
      }
      const tones = {
        allow: "green",
        quarantine: "amber",
        block: "red",
        global_ban: "red-strong",
      };
      setBadge(
        resultBadge,
        verdictLabels[result.verdict] || result.verdict,
        tones[result.verdict] || "slate"
      );
      if (journalLink) {
        journalLink.hidden = result.verdict === "allow";
        journalLink.href = "/journal";
      }
    };

    const submitRun = async () => {
      if (running) {
        return;
      }
      const text = message ? message.value.trim() : "";
      if (!text) {
        window.ShieldUI && window.ShieldUI.toast("Введите текст сообщения.", "error");
        if (message) {
          message.focus();
        }
        return;
      }

      const preset =
        selectedPreset && text === selectedPreset.text ? selectedPreset : null;
      const result = preset
        ? JSON.parse(JSON.stringify(preset.result))
        : heuristicResult(text);
      const isDryRun = dryRun ? dryRun.checked : true;
      const contextLines = context
        ? context.value.split("\n").filter((line) => line.trim()).length
        : 0;
      const steps = buildSteps(result, isDryRun, contextLines);
      const requestId = "req_demo_" + randomHex(12);

      running = true;
      if (submit) {
        submit.disabled = true;
        submit.textContent = "Проверяем…";
      }
      if (emptyState) {
        emptyState.hidden = true;
      }
      if (resultContent) {
        resultContent.hidden = false;
      }
      if (resultBadge) {
        resultBadge.className = "badge badge-slate";
        resultBadge.textContent = "Выполняется";
      }
      if (verdictHero) {
        verdictHero.className = "verdict-hero";
      }
      if (verdictLabel) {
        verdictLabel.textContent = "Проверка сообщения";
      }
      if (verdictSubLabel) {
        verdictSubLabel.textContent = "Нормализация → Правила → Классификатор → SQLite";
      }
      if (riskLabel) {
        riskLabel.className = "risk-badge risk-mid";
        riskLabel.textContent = "…";
      }
      if (jsonBlock) {
        jsonBlock.textContent = "Выполняется…";
      }
      if (totalLabel) {
        totalLabel.textContent = "…";
      }
      if (categoryLabel) {
        categoryLabel.textContent = "—";
      }
      if (actionLabel) {
        actionLabel.textContent = "—";
      }
      if (latencyLabel) {
        latencyLabel.textContent = "—";
      }
      if (quarantineLabel) {
        quarantineLabel.textContent = "—";
      }
      if (aiBadge) {
        aiBadge.className = "badge badge-slate";
        aiBadge.textContent = "AI";
      }
      if (explanation) {
        explanation.textContent = "—";
      }
      if (savedText) {
        savedText.textContent = "—";
      }
      if (journalLink) {
        journalLink.hidden = true;
      }
      const items = renderTimeline(steps);

      if (window.matchMedia("(max-width: 1120px)").matches) {
        const resultCard = $("#pg-result");
        if (resultCard) {
          resultCard.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      }

      await animateSteps(steps.slice(0, 4), items.slice(0, 4));
      const tailSteps = steps.slice(4);
      if (tailSteps.length) {
        await animateSteps(tailSteps, items.slice(4));
      }

      setVerdictUi(result);

      const response = {
        request_id: requestId,
        tenant: tenant,
        verdict: result.verdict,
        risk_score: result.risk,
        category: result.category,
        explanation: result.explanation,
        action: result.action,
        strike: buildStrike(result),
        blacklist_hit: Boolean(result.blacklist_hit),
        quarantine_id: result.quarantine_id,
        dry_run: isDryRun,
        latency_ms: {
          context: result.latency.context,
          rules: result.latency.rules,
          ai: result.latency.ai,
          db: result.latency.db,
          total: result.latency.total,
        },
        trace: steps.map((step) => ({
          step: step.key,
          status: step.status,
          ms: step.ms,
          detail: step.detail,
        })),
        demo: true,
      };

      if (jsonBlock) {
        jsonBlock.textContent = JSON.stringify(response, null, 2);
      }
      if (requestIdLabel) {
        requestIdLabel.textContent = requestId;
      }
      running = false;
      if (submit) {
        submit.disabled = false;
        submit.innerHTML =
          '<svg class="icon" aria-hidden="true"><use href="#i-send"></use></svg> Отправить в ingest';
      }
    };

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      submitRun();
    });

    const initial = presets.find((item) => item.id === "clean") || presets[0];
    if (initial) {
      applyPreset(initial, true);
    }
    clearResult();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
