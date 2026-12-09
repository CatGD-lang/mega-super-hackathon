"""Офлайн-метрики анализа на размеченном корпусе. Без бота и сети.

Запуск из корня проекта:

    .venv/Scripts/python.exe scripts/metrics.py                   # regex на всём корпусе
    .venv/Scripts/python.exe scripts/metrics.py --compare         # regex и гибрид, обученная модель
    .venv/Scripts/python.exe scripts/metrics.py --compare --model oracle  # верхняя граница
"""

from __future__ import annotations

import argparse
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

from app.analysis.detectors.classifier import (  # noqa: E402
    DEFAULT_W_MODEL,
    DEFAULT_W_REGEX,
    ClassifierDetector,
    ClassifierSettings,
)
from app.analysis.manager import AnalysisContext, AnalysisManager, create_manager  # noqa: E402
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


FAKE_MODEL_URL = "http://fake-model.local/classify"
# Ответ идеализированной модели по разметке корпуса: (label, score, categories).
_FAKE_ANSWERS = {
    "block": ("scam", 0.95, ["SCAM"]),
    "review": ("suspicious", 0.7, ["SUSPICIOUS"]),
    "safe": ("ok", 0.95, []),
}


def make_fake_transport(corpus: Sequence[dict]):
    """Транспорт-«модель» без сети: отвечает по метке корпуса (верхняя граница качества)."""
    labels = {item["text"]: item["label"] for item in corpus}

    def transport(url: str, body: bytes, timeout: float) -> bytes:
        text = json.loads(body)["text"]
        label, score, categories = _FAKE_ANSWERS[labels.get(text, "safe")]
        return json.dumps({"label": label, "score": score, "categories": categories}).encode()

    return transport


def make_trained_transport(classifier, answered: list[str] | None = None):
    """Транспорт, вызывающий обученную модель прямо в процессе (без сети и без HTTP).

    `answered` (если передан) получает текст каждого запроса, на который модель ответила.
    """

    def transport(url: str, body: bytes, timeout: float) -> bytes:
        text = json.loads(body)["text"]
        payload = json.dumps(classifier.predict(text).to_payload()).encode()
        if answered is not None:
            answered.append(text)
        return payload

    return transport


# Оценка меряет качество, а не скорость: с боевым таймаутом (0.5 c) нагрузка на машину
# могла бы превратить ответ модели в «не ответила», и цифры плавали бы между запусками.
EVAL_DETECTOR_TIMEOUT = 30.0
EVAL_TOTAL_TIMEOUT = 60.0


def build_manager(
    corpus: Sequence[dict] | None = None,
    *,
    hybrid: bool = False,
    w_regex: float = DEFAULT_W_REGEX,
    w_model: float = DEFAULT_W_MODEL,
    transport=None,
) -> AnalysisManager:
    """Менеджер без внешней сети: чистый regex или гибрид (фейковая/обученная модель).

    CLASSIFIER_URL из окружения игнорируется: метрики не зависят от запущенного сервиса.
    """
    manager = create_manager(
        load_ruleset(),
        detector_timeout=EVAL_DETECTOR_TIMEOUT,
        total_timeout=EVAL_TOTAL_TIMEOUT,
        classifier=ClassifierSettings(),
    )
    if hybrid:
        model = ClassifierDetector(
            FAKE_MODEL_URL,
            w_regex=w_regex,
            w_model=w_model,
            transport=transport or make_fake_transport(corpus or []),
        )
        manager.detectors = (*manager.detectors, model)
    return manager


async def run_corpus(
    corpus: Sequence[dict], manager: AnalysisManager | None = None
) -> list[Sample]:
    manager = manager or build_manager()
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


async def compare(corpus: Sequence[dict]) -> tuple[Metrics, Metrics]:
    """Метрики чистого regex и гибрида с фейковой моделью на одном корпусе."""
    regex = compute_metrics(await run_corpus(corpus, build_manager()))
    hybrid = compute_metrics(await run_corpus(corpus, build_manager(corpus, hybrid=True)))
    return regex, hybrid


def load_trained_model():
    """Обученная модель сервиса и отложенная часть корпуса (проверка отсутствия утечки)."""
    from classifier_service.dataset import near_duplicate_pairs, split_corpus, text_hash
    from classifier_service.engine import MODEL_PATH, TextClassifier

    classifier = TextClassifier.load(MODEL_PATH)
    train, test = split_corpus(
        load_corpus(),
        seed=classifier.meta.get("seed", 42),
        test_size=classifier.meta.get("test_size", 0.3),
    )
    trained_on = set(classifier.meta.get("train_hashes", ()))
    if any(text_hash(item["text"]) in trained_on for item in test):
        raise RuntimeError("утечка: отложенный пример есть в обучающей выборке, переобучите модель")
    if near_duplicate_pairs(train, test):
        raise RuntimeError("утечка: почти-дубль отложенного примера есть в обучающей выборке")
    if {text_hash(item["text"]) for item in train} != trained_on:
        raise RuntimeError(
            "модель обучена на другой версии корпуса: переобучите "
            "(.venv/Scripts/python.exe classifier_service/train.py) и обновите docs/CLASSIFIER.md"
        )
    return classifier, test


async def compare_trained(classifier, test: Sequence[dict]) -> tuple[Metrics, Metrics]:
    """Regex против гибрида с настоящей моделью на отложенной части (вызов в процессе).

    Падает, если модель ответила не на каждое сообщение: иначе часть «гибрида» молча
    оказалась бы чистым regex и сравнение было бы недействительным.
    """
    regex = compute_metrics(await run_corpus(test, build_manager()))
    answered: list[str] = []
    transport = make_trained_transport(classifier, answered)
    hybrid = compute_metrics(
        await run_corpus(test, build_manager(hybrid=True, transport=transport))
    )
    if sorted(answered) != sorted(item["text"] for item in test):
        raise RuntimeError(
            f"модель ответила на {len(answered)} из {len(test)} сообщений: "
            "сравнение недействительно"
        )
    return regex, hybrid


def format_comparison(
    regex: Metrics,
    hybrid: Metrics,
    note: str = "Модель: фейковый транспорт по разметке корпуса (верхняя граница), без сети.",
) -> str:
    rows = [
        ("Precision", regex.precision, hybrid.precision),
        ("Recall", regex.recall, hybrid.recall),
        ("F1", regex.f1, hybrid.f1),
        ("FPR (безопасные)", regex.false_positive_rate, hybrid.false_positive_rate),
        ("Block precision", regex.block_precision, hybrid.block_precision),
        ("Block recall", regex.block_recall, hybrid.block_recall),
    ]
    lines = [f"{'Метрика':<18}{'regex':>9}{'гибрид':>9}{'дельта':>9}"]
    lines += [f"{name:<18}{a:>9.1%}{b:>9.1%}{b - a:>+9.1%}" for name, a, b in rows]
    lines.append(note)
    return "\n".join(lines)


async def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Офлайн-метрики анализа на корпусе.")
    parser.add_argument(
        "--compare",
        action="store_true",
        help="сравнить чистый regex и гибрид (по умолчанию с обученной моделью)",
    )
    parser.add_argument(
        "--model",
        choices=("trained", "oracle"),
        default="trained",
        help="для --compare: trained - обученная classifier_service на отложенной части "
        "(по умолчанию); oracle - фейковая модель по разметке на всём корпусе (верхняя граница)",
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    corpus = load_corpus()
    if args.compare and args.model == "trained":
        classifier, test = load_trained_model()
        regex, hybrid = await compare_trained(classifier, test)
        note = (
            "Модель: обученная TF-IDF+LogReg (classifier_service/model/model.pkl), "
            f"отложенная часть: {len(test)} сообщений (безопасных: {regex.safe_total}), "
            "вызов в процессе, без сети."
        )
        print(format_comparison(regex, hybrid, note))
        return 0
    if args.compare:
        print(format_comparison(*await compare(corpus)))
        return 0
    samples = await run_corpus(corpus)
    print(format_report(compute_metrics(samples)))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
