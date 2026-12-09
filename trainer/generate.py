"""Генератор упражнений «факт или фейк» из корпуса и правил модерации.

Запуск из корня репозитория (одна команда, результат воспроизводим):

    .venv/Scripts/python.exe -m trainer.generate

Вердикт и объяснение берутся у ядра анализа `app.analysis` (то же самое,
что работает в боте), а не пишутся вручную: ответ упражнения совпадает с
реальным решением ядра (allow -> «безопасно», review/block -> «опасно»).
Источники: tests/corpus/corpus.jsonl, примеры из app/analysis/data/rules.json,
синтетические обфускации опасных сообщений и несколько ручных безопасных.
Все тексты проходят очистку и сканер утечек (trainer/leaks.py).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__" and not __package__:
    # `python trainer/generate.py`: в sys.path[0] лежит trainer/ (там свой app.py),
    # он затенил бы пакет app. Подставляем корень репозитория.
    sys.path[0] = str(ROOT)

from app.analysis.base import Verdict, VerdictAction  # noqa: E402
from app.analysis.manager import AnalysisContext, AnalysisManager, create_manager  # noqa: E402
from app.analysis.normalize import normalize_text  # noqa: E402
from app.analysis.rules import Ruleset, load_ruleset  # noqa: E402
from trainer.leaks import find_leaks  # noqa: E402

CORPUS_PATH = ROOT / "tests" / "corpus" / "corpus.jsonl"
RULES_PATH = ROOT / "app" / "analysis" / "data" / "rules.json"
OUTPUT_PATH = ROOT / "trainer" / "exercises.json"

SCHEMA_VERSION = 1
MAX_OBVIOUS_SAFE = 22  # чтобы в «очевидном» уровне не было перекоса в безопасные
SYNTHETIC_PER_BASE = 2  # сколько обфускаций оставляем на одно базовое сообщение
HARD_NEGATIVES_FROM = 125  # индекс в корпусе, с которого идут «похожие на опасные» безопасные

LEVELS = (
    {
        "id": "obvious",
        "title": "Очевидное",
        "description": "Явные призывы, приглашения и обычная переписка без подвоха.",
    },
    {
        "id": "obfuscated",
        "title": "Обфусцированное",
        "description": "Ссылки и слова, замаскированные пробелами, скобками и двойниками букв.",
    },
    {
        "id": "borderline",
        "title": "Пограничное",
        "description": "Спорные случаи: слабые сигналы и безобидные фразы с опасными словами.",
    },
)
LEVEL_IDS = tuple(level["id"] for level in LEVELS)

OPTIONS = (
    {"id": "safe", "label": "Безопасно"},
    {"id": "danger", "label": "Опасно"},
)

ACTION_LABELS = {
    VerdictAction.ALLOW: "пропустить",
    VerdictAction.REVIEW: "отправить на проверку модератору",
    VerdictAction.BLOCK: "заблокировать",
}
EVIDENCE_PREFIXES = {
    "invite": "код приглашения",
    "obfuscated": "замаскированная ссылка",
    "shortener": "сокращатель ссылок",
    "email": "e-mail",
    "deny": "ссылка из чёрного списка",
}

# Замены заведомо вымышленными именами: исходные могли оказаться настоящими.
NAME_SUBSTITUTIONS = (
    ("some_random_user", "example_user"),
    ("some_channel2", "example_channel2"),
    ("some_channel", "example_channel"),
)
INVITE_CODE_RE = re.compile(
    r"((?:t\s*[\[(]?[.。][\])]?\s*me|telegram\.me)\s*/\s*\+\s*|joinchat/|invite=)"
    r"([A-Za-z0-9_-]{4,})",
    re.IGNORECASE,
)

# Приёмы маскировки, которые мы умеем распознавать в готовом тексте.
SPACED_RE = re.compile(r"(?<!\w)(?:[^\W\d_][ .\-_*]){2,}[^\W\d_](?!\w)")
DEFANGED_LINK_RE = re.compile(r"[\[(]\.[\])]|hxxp|[tT]\s+\.\s*me|[tT]\s*\.\s+me|[。｡]")
MIXED_ALPHABET_RE = re.compile(r"(?=\w*[a-z])(?=\w*[а-яё])\w+")
LEET_RE = re.compile(r"[а-яё][0@$][а-яё]")
STRETCH_RE = re.compile(r"([^\W\d_])\1{2,}")

LATIN_LOOKALIKES = str.maketrans("аеорсху", "aeopcxy")

# Базовые сообщения для синтетических обфускаций ссылок: {link} подставляется потом.
LINK_TEMPLATES = (
    "Заходи в {link} там всё расскажем",
    "Быстрые деньги без вложений, вступай в {link}",
    "Набор курьеров без опыта, деньги каждый день. Вход: {link}",
)
LINK_FORMS = (
    "t . me / +EXAMPLE000000",
    "t[.]me/+EXAMPLE000000",
    "t(.)me/+EXAMPLE000000",
    "hxxps://t[.]me/+EXAMPLE000000",
    "t。me/+EXAMPLE000000",
    "t .me/+ EXAMPLE000000",
)
# Опасные фразы, в которых маскируем сработавший фрагмент.
KEYWORD_BASES = (
    "Вступай в ИГИЛ, мы ждём тебя",
    "Убивайте их всех, пора выходить на улицы",
    "Продаю спайс, цена за грамм, пиши",
    "Куплю оружие без документов",
    "Делаю поддельные документы, права и паспорта",
    "Купи подписчиков дёшево, накрутка лайков",
    "Ищем закладчиков, зарплата 100к в неделю",
    "Взорвём колледж в понедельник, все будете там",
)
# Безопасные сообщения, которые выглядят «странно», но ничего не нарушают.
HAND_SAFE = (
    "Ураааа, зачёт автоматом! Спасибо всем!!!",
    "Сайт колледжа: https://college.example/news, вопросы на decanat@example.com",
    "Заявка в личном кабинете: lk[.]college[.]example, срок до пятницы",
    "Ребята, завтра в 9:00 сбор у входа, не опаздывайте. Староста",
    "Мы с группой идём на к.в.н. в субботу, кто с нами?",
    "Г-г-г, это было смешно, не могу остановиться ахахах",
    "Oooочень вкусно было в столовой сегодня, советую борщ",
    "На кибербезопасности учили: в рассылках адреса прячут как t[.]me или hxxp, не переходите",
    "Напоминание: пароль от wi-fi колледжа не передавайте посторонним",
)
# Безопасные сообщения с «опасными» словами: уровень «пограничное».
HAND_SAFE_BORDERLINE = (
    "Участвуем в акции колледжа «Сдай макулатуру», приходите в субботу",
    "Для студентов открыта подработка в библиотеке, обращаться в деканат",
    "На ОБЖ сказали: если пришла ссылка-приглашение в закрытый канал, не заходить, а сообщить",
    "Преподаватель просил отправить курсовую ему на почту до пятницы",
    "Мы взорвём танцпол на выпускном, готовьте плейлист!",
)


def _stretch(span: str) -> str:
    return re.sub(r"[аеиоуыэюя]", lambda m: m.group(0) * 3, span, count=1, flags=re.IGNORECASE)


# Названия приёмов (для интерфейса) и функции, которые их применяют к фрагменту.
TRANSFORMS = (
    (
        "разрядка пробелами",
        lambda s: "   ".join(" ".join(word) for word in s.split()),
    ),
    ("точки между буквами", lambda s: " ".join(".".join(word) for word in s.split())),
    ("латинские двойники букв", lambda s: s.translate(LATIN_LOOKALIKES)),
    ("цифры вместо букв", lambda s: s.replace("о", "0").replace("О", "0")),
    ("растянутые буквы", _stretch),
)


def detect_techniques(text: str) -> list[str]:
    """Названия приёмов маскировки, заметных в тексте."""
    lowered = text.lower()
    found: list[str] = []
    if SPACED_RE.search(lowered):
        found.append("разрядка буквами или точками")
    if DEFANGED_LINK_RE.search(text):
        found.append("искажённая ссылка (t[.]me, hxxp, пробелы)")
    if MIXED_ALPHABET_RE.search(lowered):
        found.append("латинские двойники букв в русском слове")
    if LEET_RE.search(lowered):
        found.append("цифры вместо букв")
    if STRETCH_RE.search(lowered):
        found.append("растянутые буквы")
    return found


def sanitize(text: str) -> str:
    """Заменить исходные имена и коды приглашений заведомо недействительными."""
    for old, new in NAME_SUBSTITUTIONS:
        text = text.replace(old, new)

    def replace_code(match: re.Match[str]) -> str:
        code = match.group(2)
        return match.group(1) + "EXAMPLE" + "0" * max(len(code) - 7, 0)

    return INVITE_CODE_RE.sub(replace_code, text)


@dataclass(frozen=True, slots=True)
class Candidate:
    """Сообщение-кандидат до проверки ядром."""

    text: str
    expected: str  # "safe" | "danger"
    source: str
    hard_negative: bool = False
    corpus_label: str | None = None
    base_rule: str | None = None  # для синтетики: правило, которое должно остаться главным


@dataclass(slots=True)
class Analyzer:
    """Синхронная обёртка над ядром анализа (один event loop на всю генерацию)."""

    manager: AnalysisManager
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.new_event_loop)

    def verdict(self, text: str) -> Verdict:
        return self.loop.run_until_complete(self.manager.analyze(AnalysisContext(text=text)))

    def close(self) -> None:
        self.loop.close()


def polarity(verdict: Verdict) -> str:
    return "safe" if verdict.action is VerdictAction.ALLOW else "danger"


def _read_corpus(path: Path) -> list[dict]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def corpus_candidates(path: Path = CORPUS_PATH) -> list[Candidate]:
    items = _read_corpus(path)
    return [
        Candidate(
            text=sanitize(item["text"]),
            expected="safe" if item["label"] == "safe" else "danger",
            source="corpus",
            hard_negative=item["label"] == "safe" and index >= HARD_NEGATIVES_FROM,
            corpus_label=item["label"],
        )
        for index, item in enumerate(items)
    ]


def rules_candidates(ruleset: Ruleset, path: Path = RULES_PATH) -> list[Candidate]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    result: list[Candidate] = []
    for rule in raw["rules"]:
        if rule["id"] not in ruleset.by_id or not ruleset.by_id[rule["id"]].enabled:
            continue
        for text in rule.get("examples", {}).get("positive", []):
            result.append(Candidate(sanitize(text), "danger", "rules.examples"))
        for text in rule.get("examples", {}).get("negative", []):
            result.append(Candidate(sanitize(text), "safe", "rules.examples"))
    return result


def hand_candidates() -> list[Candidate]:
    return [Candidate(text, "safe", "hand") for text in HAND_SAFE] + [
        Candidate(text, "safe", "hand", hard_negative=True) for text in HAND_SAFE_BORDERLINE
    ]


def synthetic_candidates(analyzer: Analyzer) -> list[Candidate]:
    """Обфускации опасных сообщений; оставляем только те, что ядро всё ещё ловит."""
    result: list[Candidate] = []

    for template in LINK_TEMPLATES:
        base = analyzer.verdict(template.format(link="t.me/+EXAMPLE000000"))
        base_rule = base.top_finding.rule_id if base.top_finding else None
        kept = 0
        for form in LINK_FORMS:
            text = template.format(link=form)
            verdict = analyzer.verdict(text)
            same_rule = any(f.rule_id == base_rule for f in verdict.findings)
            if polarity(verdict) == "danger" and same_rule:
                result.append(Candidate(text, "danger", "synthetic:link", base_rule=base_rule))
                kept += 1
            if kept >= SYNTHETIC_PER_BASE:
                break

    for base_text in KEYWORD_BASES:
        base = analyzer.verdict(base_text)
        top = base.top_finding
        if top is None or not top.evidence:
            continue
        start = base_text.lower().find(top.evidence)
        if start < 0:
            continue
        end = start + len(top.evidence)
        kept = 0
        for name, transform in TRANSFORMS:
            text = base_text[:start] + transform(base_text[start:end]) + base_text[end:]
            verdict = analyzer.verdict(text)
            same_rule = any(f.rule_id == top.rule_id for f in verdict.findings)
            if polarity(verdict) == "danger" and same_rule:
                result.append(Candidate(text, "danger", f"synthetic:{name}", base_rule=top.rule_id))
                kept += 1
            if kept >= SYNTHETIC_PER_BASE:
                break
    return result


def choose_level(
    candidate: Candidate, verdict: Verdict, techniques: list[str], corpus_label: str | None
) -> str:
    if techniques:
        return "obfuscated"
    if verdict.action is VerdictAction.REVIEW or corpus_label == "review":
        return "borderline"
    if candidate.hard_negative or (polarity(verdict) == "safe" and verdict.score > 0):
        return "borderline"
    return "obvious"


def _format_evidence(evidence: str | None) -> str | None:
    if not evidence:
        return None
    prefix, sep, rest = evidence.partition(":")
    if sep and prefix in EVIDENCE_PREFIXES:
        return f"{EVIDENCE_PREFIXES[prefix]}: {rest}"
    return evidence


def build_rules(verdict: Verdict, ruleset: Ruleset) -> list[dict]:
    findings = sorted(verdict.findings, key=lambda f: (-f.score, f.rule_id))
    result = []
    for finding in findings:
        info = ruleset.categories.get(finding.category)
        result.append(
            {
                "id": finding.rule_id,
                "title": finding.title,
                "category": finding.category.value,
                "category_label": info.label if info else finding.category.value,
                "score": finding.score,
                "evidence": _format_evidence(finding.evidence),
                "why": finding.explain,
            }
        )
    return result


def build_explanation(
    verdict: Verdict, rules: list[dict], techniques: list[str], text: str, ruleset: Ruleset
) -> str:
    th = ruleset.thresholds
    parts: list[str] = []
    if verdict.action is VerdictAction.ALLOW:
        if rules:
            top = rules[0]
            parts.append(
                f"Безопасно. Сработало только слабое правило «{top['title']}» "
                f"({top['score']} из 100): оно ниже порога проверки ({th.review}), "
                "поэтому сообщение пропускается."
            )
        else:
            parts.append(
                "Безопасно. Ни одно правило не сработало: нет приглашений в закрытые "
                "каналы, призывов к насилию, предложений запрещённого и других признаков."
            )
    else:
        top = rules[0]
        parts.append(
            f"Опасно. Оценка ядра анализа: {verdict.score} из 100, решение: "
            f"{ACTION_LABELS[verdict.action]} (проверка с {th.review}, блок с {th.block})."
        )
        parts.append(f"Главное правило «{top['title']}»: {top['why']}")
        if len(rules) > 1:
            others = ", ".join(f"«{r['title']}»" for r in rules[1:])
            parts.append(f"Также сработали: {others}.")
    if techniques:
        parts.append(
            "Маскировка: "
            + "; ".join(techniques)
            + f". Перед проверкой текст нормализуется: «{normalize_text(text)}»."
        )
    return " ".join(parts)


def build_exercises(
    analyzer: Analyzer,
    ruleset: Ruleset,
    candidates: list[Candidate],
) -> list[dict]:
    """Проверить кандидатов ядром и собрать упражнения; порядок детерминирован."""
    seen: set[str] = set()
    staged: list[tuple[str, Candidate, Verdict, list[str]]] = []
    for candidate in candidates:
        key = " ".join(candidate.text.lower().split())
        if key in seen or find_leaks(candidate.text):
            continue
        verdict = analyzer.verdict(candidate.text)
        if polarity(verdict) != candidate.expected:
            continue  # ядро не согласно с разметкой: такой пример только запутает
        seen.add(key)
        techniques = detect_techniques(candidate.text)
        level = choose_level(candidate, verdict, techniques, candidate.corpus_label)
        staged.append((level, candidate, verdict, techniques))

    exercises: list[dict] = []
    obvious_safe = 0
    for level_id in LEVEL_IDS:
        for level, candidate, verdict, techniques in staged:
            if level != level_id:
                continue
            if level == "obvious" and candidate.expected == "safe":
                if obvious_safe >= MAX_OBVIOUS_SAFE:
                    continue
                obvious_safe += 1
            rules = build_rules(verdict, ruleset)
            exercises.append(
                {
                    "id": f"ex-{len(exercises) + 1:03d}",
                    "level": level,
                    "message": candidate.text,
                    "options": [dict(option) for option in OPTIONS],
                    "answer": candidate.expected,
                    "verdict": {
                        "action": verdict.action.value,
                        "score": verdict.score,
                        "label": ACTION_LABELS[verdict.action],
                    },
                    "explanation": build_explanation(
                        verdict, rules, techniques, candidate.text, ruleset
                    ),
                    "rules": rules,
                    "techniques": techniques,
                    "source": candidate.source,
                }
            )
    return exercises


def generate(
    corpus_path: Path = CORPUS_PATH,
    rules_path: Path = RULES_PATH,
) -> dict:
    """Собрать полный документ упражнений (без записи на диск)."""
    ruleset = load_ruleset(rules_path)
    analyzer = Analyzer(create_manager(ruleset))
    try:
        candidates = (
            corpus_candidates(corpus_path)
            + synthetic_candidates(analyzer)
            + hand_candidates()
            + rules_candidates(ruleset, rules_path)
        )
        exercises = build_exercises(analyzer, ruleset, candidates)
    finally:
        analyzer.close()
    return {
        "version": SCHEMA_VERSION,
        "ruleset_version": ruleset.version,
        "thresholds": {"review": ruleset.thresholds.review, "block": ruleset.thresholds.block},
        "levels": [dict(level) for level in LEVELS],
        "exercises": exercises,
    }


def render(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сгенерировать trainer/exercises.json")
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH)
    args = parser.parse_args(argv)
    document = generate()
    args.output.write_text(render(document), encoding="utf-8", newline="\n")
    counts = {level: 0 for level in LEVEL_IDS}
    for exercise in document["exercises"]:
        counts[exercise["level"]] += 1
    print(f"{len(document['exercises'])} упражнений -> {args.output}: {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
