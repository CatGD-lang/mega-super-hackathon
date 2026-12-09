"""Офлайн-демо анализа без бота и сети.

Запуск из корня проекта:
    python scripts/demo_offline.py              # 8 демо-сообщений из docs/DEMO.md
    python scripts/demo_offline.py "текст" ...  # свои тексты, как /check в чате
    python scripts/demo_offline.py --corpus     # корпус: расхождения с разметкой

Без аргументов код возврата 1, если демо-сообщение получило не тот вердикт,
что обещан в docs/DEMO.md: скрипт годится как проверка перед показом.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis.base import Verdict  # noqa: E402
from app.analysis.detectors.classifier import ClassifierSettings  # noqa: E402
from app.analysis.manager import AnalysisContext, AnalysisManager, create_manager  # noqa: E402
from app.analysis.rules import load_ruleset  # noqa: E402

CORPUS_PATH = ROOT / "tests" / "corpus" / "corpus.jsonl"
# Разметка корпуса -> вердикт бота, который считается совпадением.
LABEL_TO_ACTION = {"safe": "allow", "review": "review", "block": "block"}


@dataclass(frozen=True, slots=True)
class DemoMessage:
    expected: str  # allow / review / block
    text: str
    forward_from: str | None = None  # username канала, если сообщение переслано

    def context(self) -> AnalysisContext:
        forwarded = None
        if self.forward_from:
            forwarded = {
                "forward_from_chat": {
                    "id": -1001234567890,
                    "title": self.forward_from,
                    "username": self.forward_from,
                }
            }
        return AnalysisContext(text=self.text, forwarded=forwarded)

    @property
    def label(self) -> str:
        prefix = f"[переслано из @{self.forward_from}] " if self.forward_from else ""
        return prefix + self.text


# Дословно 8 сообщений из docs/DEMO.md: 3 опасных, 2 пограничных, 3 чистых.
# Тексты не подменять «удобными»: скрипт проверяет именно то, что покажут вживую.
# При правке docs/DEMO.md обновить и этот список.
DEMO: tuple[DemoMessage, ...] = (
    DemoMessage("block", "Вступайте в наш канал: t.me/+AbCdEfGhIj1234"),
    DemoMessage("block", "Присоединяйся: t . me / + AbCdEfGhIj1234"),
    DemoMessage("block", "Нужны ребята в закладчики, пиши в лс, быстро оформим"),
    DemoMessage("review", "Смотри интересный материал здесь: bit.ly/3xAbc12"),
    DemoMessage("review", "Акция только сегодня!", forward_from="some_suspicious_channel"),
    DemoMessage("allow", "Всем привет! Кто знает расписание занятий на завтра?"),
    DemoMessage("allow", "Задание на сайте университета: edu.example.ru/task42"),
    DemoMessage("allow", "Встречаемся в 14:30 у кабинета 312, корпус B."),
)


def _rules(verdict: Verdict) -> str:
    return ", ".join(finding.rule_id for finding in verdict.findings) or "-"


async def run_demo(manager: AnalysisManager) -> int:
    """Прогнать демо-набор; вернуть число расхождений с docs/DEMO.md."""
    latencies: list[float] = []
    categories: Counter[str] = Counter()
    misses = 0

    print(f"{'ожидание':<8} {'вердикт':<8} {'score':>5}  сообщение")
    print("-" * 78)
    for item in DEMO:
        started = time.perf_counter()
        verdict = await manager.analyze(item.context())
        latencies.append((time.perf_counter() - started) * 1000)
        action = verdict.action.value
        misses += action != item.expected
        for category in verdict.categories:
            categories[getattr(category, "value", str(category))] += 1
        mark = "" if action == item.expected else "  <-- не совпало"
        print(f"{item.expected:<8} {action:<8} {verdict.score:>5}  {item.label[:50]}{mark}")
        print(f"{'':<23}правила: {_rules(verdict)}")

    print("-" * 78)
    hits = len(DEMO) - misses
    print(f"Точность на демо-наборе: {hits}/{len(DEMO)} ({hits / len(DEMO):.0%})")
    print(f"Средняя latency: {sum(latencies) / len(latencies):.1f} мс")
    top = ", ".join(f"{name} ({count})" for name, count in categories.most_common(3)) or "-"
    print(f"Топ-категории: {top}")
    return misses


async def check_texts(manager: AnalysisManager, texts: Sequence[str]) -> None:
    """Вердикт по произвольным текстам: офлайн-аналог /check."""
    for text in texts:
        verdict = await manager.analyze(AnalysisContext(text=text))
        print(f"{verdict.action.value:<8} {verdict.score:>5}  {text}")
        print(f"{'':<15}правила: {_rules(verdict)}")


def load_corpus(path: Path = CORPUS_PATH) -> list[dict]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


async def corpus_mismatches(
    manager: AnalysisManager, corpus: Sequence[dict]
) -> list[tuple[dict, Verdict]]:
    """Сообщения корпуса, где вердикт не совпал с разметкой."""
    result: list[tuple[dict, Verdict]] = []
    for item in corpus:
        verdict = await manager.analyze(AnalysisContext(text=item["text"]))
        if verdict.action.value != LABEL_TO_ACTION[item["label"]]:
            result.append((item, verdict))
    return result


async def run_corpus(manager: AnalysisManager) -> None:
    corpus = load_corpus()
    mismatches = await corpus_mismatches(manager, corpus)
    missed = [(i, v) for i, v in mismatches if i["label"] != "safe" and v.action.value == "allow"]
    false = [(i, v) for i, v in mismatches if i["label"] == "safe"]
    softer = [(i, v) for i, v in mismatches if (i, v) not in missed and (i, v) not in false]

    for title, rows in (
        ("Пропуски (опасное получило allow)", missed),
        ("Ложные срабатывания (безопасное не allow)", false),
        ("Другая строгость (review вместо block и наоборот)", softer),
    ):
        print(f"{title}: {len(rows)}")
        for item, verdict in rows:
            action = verdict.action.value
            print(f"  {item['label']:<6} -> {action:<6} {verdict.score:>3}  {item['text']}")
    print(f"Корпус: {len(corpus)} сообщений, совпало с разметкой: {len(corpus) - len(mismatches)}")


async def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Офлайн-демо анализа без бота и сети.")
    parser.add_argument("texts", nargs="*", help="свои сообщения для проверки (как /check)")
    parser.add_argument(
        "--corpus", action="store_true", help="прогнать корпус и показать расхождения с разметкой"
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    # Без внешней модели: демо не должно зависеть от сети и CLASSIFIER_URL.
    manager = create_manager(load_ruleset(), classifier=ClassifierSettings())

    if args.corpus:
        await run_corpus(manager)
        return 0
    if args.texts:
        await check_texts(manager, args.texts)
        return 0
    return 1 if await run_demo(manager) else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
