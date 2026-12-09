"""Офлайн-метрики анализа на размеченном корпусе. Без бота и сети.

Запуск из корня проекта: python scripts/metrics.py
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis.manager import AnalysisContext, create_manager  # noqa: E402
from app.analysis.rules import load_ruleset  # noqa: E402

CORPUS_PATH = ROOT / "tests" / "corpus" / "corpus.jsonl"


@dataclass(frozen=True)
class Sample:
    """Результат анализа одного сообщения корпуса."""

    label: str  # разметка: safe / review / block
    action: str  # вердикт: allow / review / block
    latency_ms: float
    categories: tuple[str, ...] = ()
    detectors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Metrics:
    total: int
    safe_total: int
    # Детекция: «небезопасное» (review/block) против «безопасного»; срабатывание = action != allow.
    precision: float
    recall: float
    f1: float
    # Доля безопасных примеров, на которых сработал не-allow вердикт.
    false_positive_rate: float
    # Отдельно для автоудаления (action == block).
    block_precision: float
    block_recall: float
    mean_latency_ms: float
    p95_latency_ms: float
    top_categories: list[tuple[str, int]] = field(default_factory=list)
    top_detectors: list[tuple[str, int]] = field(default_factory=list)


def _ratio(num: float, den: float) -> float:
    return num / den if den else 0.0


def _f1(precision: float, recall: float) -> float:
    return _ratio(2 * precision * recall, precision + recall)


def percentile(values: Sequence[float], q: float) -> float:
    """Перцентиль q (0..100) методом ближайшего ранга; 0.0 для пустого списка."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


def compute_metrics(samples: Sequence[Sample], top_n: int = 5) -> Metrics:
    """Чистый расчёт метрик по готовым результатам анализа."""
    tp = sum(1 for s in samples if s.label != "safe" and s.action != "allow")
    fp = sum(1 for s in samples if s.label == "safe" and s.action != "allow")
    fn = sum(1 for s in samples if s.label != "safe" and s.action == "allow")
    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)

    btp = sum(1 for s in samples if s.label == "block" and s.action == "block")
    bfp = sum(1 for s in samples if s.label != "block" and s.action == "block")
    bfn = sum(1 for s in samples if s.label == "block" and s.action != "block")

    safe_total = sum(1 for s in samples if s.label == "safe")
    latencies = [s.latency_ms for s in samples]
    categories = Counter(c for s in samples for c in s.categories)
    detectors = Counter(d for s in samples for d in s.detectors)

    return Metrics(
        total=len(samples),
        safe_total=safe_total,
        precision=precision,
        recall=recall,
        f1=_f1(precision, recall),
        false_positive_rate=_ratio(fp, safe_total),
        block_precision=_ratio(btp, btp + bfp),
        block_recall=_ratio(btp, btp + bfn),
        mean_latency_ms=_ratio(sum(latencies), len(latencies)),
        p95_latency_ms=percentile(latencies, 95),
        top_categories=categories.most_common(top_n),
        top_detectors=detectors.most_common(top_n),
    )


def load_corpus(path: Path = CORPUS_PATH) -> list[dict]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


async def run_corpus(corpus: Sequence[dict]) -> list[Sample]:
    manager = create_manager(load_ruleset())
    samples: list[Sample] = []
    for item in corpus:
        started = time.perf_counter()
        verdict = await manager.analyze(AnalysisContext(text=item["text"]))
        latency = (time.perf_counter() - started) * 1000
        samples.append(
            Sample(
                label=item["label"],
                action=verdict.action.value,
                latency_ms=latency,
                categories=tuple(getattr(c, "value", str(c)) for c in verdict.categories),
                detectors=tuple(sorted({f.detector for f in verdict.findings})),
            )
        )
    return samples


def format_report(m: Metrics) -> str:
    def top(items: list[tuple[str, int]]) -> str:
        return ", ".join(f"{name} ({count})" for name, count in items) or "-"

    return "\n".join(
        [
            f"Сообщений: {m.total} (безопасных: {m.safe_total})",
            f"Precision: {m.precision:.1%}",
            f"Recall:    {m.recall:.1%}",
            f"F1:        {m.f1:.1%}",
            f"Ложные срабатывания на безопасных: {m.false_positive_rate:.1%}",
            f"Block precision / recall: {m.block_precision:.1%} / {m.block_recall:.1%}",
            f"Latency: средняя {m.mean_latency_ms:.2f} мс, p95 {m.p95_latency_ms:.2f} мс",
            f"Топ категорий: {top(m.top_categories)}",
            f"Топ детекторов: {top(m.top_detectors)}",
        ]
    )


async def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    samples = await run_corpus(load_corpus())
    print(format_report(compute_metrics(samples)))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
