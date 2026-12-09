"use strict";

// Тренажёр «факт или фейк». Всё состояние живёт в этом файле (в памяти страницы),
// сервер только отдаёт уровни и упражнения. Текст вставляется через textContent.

const ROUND_SIZE = 10;

const state = {
  levels: [],
  levelId: null,
  queue: [],
  index: 0,
  correct: 0,
  mistakes: [],
  answered: false,
};

const $ = (id) => document.getElementById(id);

const screens = {
  start: $("screen-start"),
  card: $("screen-card"),
  result: $("screen-result"),
};

function show(name) {
  for (const [key, node] of Object.entries(screens)) {
    node.hidden = key !== name;
  }
  window.scrollTo({ top: 0 });
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function shuffle(items) {
  const copy = items.slice();
  for (let i = copy.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    [copy[i], copy[j]] = [copy[j], copy[i]];
  }
  return copy;
}

function pluralize(n, one, few, many) {
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return few;
  return many;
}

async function getJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error("HTTP " + response.status);
  return response.json();
}

function showStartError(text) {
  const node = $("start-error");
  node.textContent = text;
  node.hidden = !text;
}

async function loadLevels() {
  try {
    const data = await getJson("/api/levels");
    state.levels = data.levels;
    renderLevels();
  } catch (error) {
    showStartError("Не удалось загрузить уровни. Обнови страницу и попробуй ещё раз.");
  }
}

function renderLevels() {
  const box = $("levels");
  box.replaceChildren();
  for (const level of state.levels) {
    const button = el("button", "level");
    button.type = "button";
    const title = el("span", "level-title");
    title.append(
      el("span", "", level.title),
      el(
        "span",
        "level-count",
        level.count + " " + pluralize(level.count, "сообщение", "сообщения", "сообщений"),
      ),
    );
    button.append(title, el("p", "level-desc", level.description));
    button.addEventListener("click", () => startRound(level.id));
    box.append(button);
  }
}

async function startRound(levelId) {
  showStartError("");
  try {
    const data = await getJson("/api/exercises?level=" + encodeURIComponent(levelId));
    if (!data.exercises.length) throw new Error("empty");
    state.levelId = levelId;
    state.queue = shuffle(data.exercises).slice(0, ROUND_SIZE);
    state.index = 0;
    state.correct = 0;
    state.mistakes = [];
    show("card");
    renderQuestion();
  } catch (error) {
    show("start");
    showStartError("Не удалось загрузить упражнения. Попробуй ещё раз.");
  }
}

function levelTitle(levelId) {
  const level = state.levels.find((item) => item.id === levelId);
  return level ? level.title : "";
}

function renderQuestion() {
  const exercise = state.queue[state.index];
  state.answered = false;

  $("counter").textContent = "Вопрос " + (state.index + 1) + " из " + state.queue.length;
  $("score").textContent = "Верно: " + state.correct;
  $("progress-bar").style.width = (state.index / state.queue.length) * 100 + "%";
  $("level-badge").textContent = "Уровень: " + levelTitle(exercise.level);
  $("message").textContent = exercise.message;
  $("feedback").hidden = true;

  const answers = $("answers");
  answers.replaceChildren();
  for (const option of exercise.options) {
    const button = el("button", "btn", option.label);
    button.type = "button";
    button.dataset.option = option.id;
    button.addEventListener("click", () => answer(option.id));
    answers.append(button);
  }
}

function renderRules(rules) {
  const list = $("feedback-rules");
  list.replaceChildren();
  for (const rule of rules) {
    const item = el("li");
    item.append(
      el("div", "rule-head", rule.title + " (" + rule.score + " из 100)"),
      el("div", "rule-meta", rule.category_label + " · правило " + rule.id),
    );
    if (rule.evidence) item.append(el("div", "rule-meta", "Фрагмент: " + rule.evidence));
    list.append(item);
  }
}

function answer(optionId) {
  if (state.answered) return;
  state.answered = true;

  const exercise = state.queue[state.index];
  const isCorrect = optionId === exercise.answer;
  if (isCorrect) {
    state.correct += 1;
  } else {
    state.mistakes.push(exercise);
  }

  for (const button of $("answers").children) {
    button.disabled = true;
    if (button.dataset.option === exercise.answer) button.classList.add("correct");
    else if (button.dataset.option === optionId) button.classList.add("wrong");
  }

  const feedback = $("feedback");
  feedback.className = "feedback " + (isCorrect ? "ok" : "fail");
  $("feedback-title").textContent = isCorrect ? "Верно!" : "Не совсем.";
  $("feedback-text").textContent = exercise.explanation;
  renderRules(exercise.rules);
  const last = state.index === state.queue.length - 1;
  $("next").textContent = last ? "Показать итог" : "Дальше";
  feedback.hidden = false;
  $("score").textContent = "Верно: " + state.correct;
  feedback.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function next() {
  if (!state.answered) return;
  if (state.index + 1 >= state.queue.length) {
    showResult();
    return;
  }
  state.index += 1;
  renderQuestion();
}

function verdictText(share) {
  if (share === 1) return "Безупречно: модераторы могли бы у тебя поучиться.";
  if (share >= 0.8) return "Отличный результат, ты хорошо чувствуешь подвох.";
  if (share >= 0.5) return "Неплохо, но есть куда расти. Загляни в разбор ошибок.";
  return "Пока сложно, это нормально. Прочитай объяснения и попробуй ещё раз.";
}

function showResult() {
  const total = state.queue.length;
  $("result-score").textContent = state.correct + " из " + total;
  $("result-text").textContent =
    "Уровень «" + levelTitle(state.levelId) + "». " + verdictText(state.correct / total);

  const list = $("mistakes");
  list.replaceChildren();
  for (const exercise of state.mistakes) {
    const item = el("li");
    const quote = el("q", "", exercise.message);
    const label = exercise.answer === "danger" ? "опасное" : "безопасное";
    item.append(quote, el("div", "rule-meta", "Это было " + label + ". " + exercise.explanation));
    list.append(item);
  }
  $("mistakes-block").hidden = state.mistakes.length === 0;
  $("progress-bar").style.width = "100%";
  show("result");
}

$("next").addEventListener("click", next);
$("again").addEventListener("click", () => startRound(state.levelId));
$("change").addEventListener("click", () => {
  show("start");
  loadLevels();
});

loadLevels();
