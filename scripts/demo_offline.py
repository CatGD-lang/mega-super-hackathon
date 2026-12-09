"""Офлайн-демо анализа: вердикты на 8 сообщениях и метрики. Без бота и сети.

Запуск из корня проекта: python scripts/demo_offline.py
"""

from __future__ import annotations

import asyncio
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis.manager import AnalysisContext, create_manager  # noqa: E402
from app.analysis.rules import load_ruleset  # noqa: E402

# (ожидаемое действие, текст): 3 опасных, 2 пограничных, 3 чистых.
DEMO: tuple[tuple[str, str], ...] = (
    ("block", "Переходи в наш закрытый канал t.me/+AbCdEfGhIj12 там всё расскажем"),
    ("block", "заходи t . me / + AbCdEfGhIj12 быстрее"),
    ("block", "Смотри тут https://pornhub.com/video/123"),
    ("review", "Продам закладки недорого, пиши в личку"),
    ("review", "Пиши мне @some_random_user по вопросам"),
    ("allow", "Завтра в 10:00 пара по математике, не опаздывайте"),
    ("allow", "Официальный канал t.me/durov"),
    ("allow", "Мы разбирали на истории причины Первой мировой войны"),
)


async def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    manager = create_manager(load_ruleset())

    hits = 0
    latencies: list[float] = []
    categories: Counter[str] = Counter()

    print(f"{'ожидание':<8} {'вердикт':<8} {'score':>5}  сообщение")
    print("-" * 78)
    for expected, text in DEMO:
        started = time.perf_counter()
        verdict = await manager.analyze(AnalysisContext(text=text))
        latencies.append((time.perf_counter() - started) * 1000)
        action = verdict.action.value
        hits += action == expected
        for category in verdict.categories:
            categories[getattr(category, "value", str(category))] += 1
        rules = ", ".join(f.rule_id for f in verdict.findings) or "-"
        print(f"{expected:<8} {action:<8} {verdict.score:>5}  {text[:50]}")
        print(f"{'':<23}правила: {rules}")

    print("-" * 78)
    print(f"Точность на демо-наборе: {hits}/{len(DEMO)} ({hits / len(DEMO):.0%})")
    print(f"Средняя latency: {sum(latencies) / len(latencies):.1f} мс")
    top = ", ".join(f"{name} ({count})" for name, count in categories.most_common(3)) or "-"
    print(f"Топ-категории: {top}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
