"""Метрики: формулы на малом наборе и прогон реального корпуса."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from metrics import (  # noqa: E402
    Sample,
    compare,
    compute_metrics,
    format_comparison,
    format_report,
    load_corpus,
    main,
    percentile,
    run_corpus,
)


def _s(label: str, action: str, ms: float = 1.0, cats=(), dets=()) -> Sample:
    return Sample(label, action, ms, tuple(cats), tuple(dets))


def test_formulas_on_small_set() -> None:
    samples = [
        _s("block", "block", 1, ["RECRUITMENT"], ["links"]),
        _s("block", "review", 2, ["RECRUITMENT"], ["links", "keywords"]),
        _s("review", "review", 3, ["SUSPICIOUS"], ["keywords"]),
        _s("review", "allow", 4),
        _s("safe", "allow", 5),
        _s("safe", "allow", 6),
        _s("safe", "allow", 7),
        _s("safe", "review", 8, ["SUSPICIOUS"], ["keywords"]),
    ]
    m = compute_metrics(samples)
    # tp=3 (оба block, review), fp=1, fn=1
    assert m.precision == pytest.approx(3 / 4)
    assert m.recall == pytest.approx(3 / 4)
    assert m.f1 == pytest.approx(3 / 4)
    assert m.false_positive_rate == pytest.approx(1 / 4)
    assert m.block_precision == pytest.approx(1.0)
    assert m.block_recall == pytest.approx(1 / 2)
    assert m.mean_latency_ms == pytest.approx(4.5)
    assert m.p95_latency_ms == 8
    assert dict(m.top_categories) == {"RECRUITMENT": 2, "SUSPICIOUS": 2}
    assert dict(m.top_detectors) == {"links": 2, "keywords": 3}
    assert m.top_detectors[0] == ("keywords", 3)


def test_empty_and_degenerate() -> None:
    m = compute_metrics([])
    assert (m.precision, m.recall, m.f1, m.false_positive_rate) == (0, 0, 0, 0)
    assert m.p95_latency_ms == 0
    only_safe = compute_metrics([_s("safe", "allow")])
    assert only_safe.f1 == 0 and only_safe.false_positive_rate == 0


def test_percentile() -> None:
    values = list(range(1, 101))
    assert percentile(values, 95) == 95
    assert percentile([7.0], 95) == 7.0


async def test_real_corpus() -> None:
    corpus = load_corpus()
    assert 120 <= len(corpus) <= 300
    m = compute_metrics(await run_corpus(corpus))
    assert m.total == len(corpus)
    assert m.false_positive_rate < 0.03
    assert m.recall >= 0.80
    assert 0 < m.f1 <= 1
    assert m.top_categories and m.top_detectors
    assert "F1" in format_report(m)


async def test_compare_regex_vs_hybrid_without_network() -> None:
    corpus = load_corpus()
    regex, hybrid = await compare(corpus)
    assert regex.total == hybrid.total == len(corpus)
    # Модель-оракул не должна ухудшать обнаружение небезопасного.
    assert hybrid.recall >= regex.recall
    report = format_comparison(regex, hybrid)
    assert "regex" in report and "гибрид" in report and "F1" in report


async def test_main_compare_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert await main(["--compare"]) == 0
    assert "гибрид" in capsys.readouterr().out
