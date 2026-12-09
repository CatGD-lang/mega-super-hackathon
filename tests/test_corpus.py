"""Корпус размеченных сообщений: precision/recall для block и ложные срабатывания.

Пороги берутся из rules.json по умолчанию (allow < 30, review 30..69, block >= 70).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.analysis.manager import AnalysisContext, create_manager
from app.analysis.rules import load_ruleset

CORPUS_PATH = Path(__file__).parent / "corpus" / "corpus.jsonl"
LABELS = {"safe", "review", "block"}
MAX_SAFE_FALSE_POSITIVE_RATE = 0.03
MIN_BLOCK_PRECISION = 0.90
MIN_BLOCK_RECALL = 0.90
MIN_DETECTION_RECALL = 0.80


def load_corpus() -> list[dict]:
    lines = CORPUS_PATH.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


CORPUS = load_corpus()


@pytest.fixture(scope="module")
def ruleset():
    return load_ruleset()


@pytest.fixture
async def predictions(ruleset) -> list[tuple[dict, str]]:
    manager = create_manager(ruleset)
    result = []
    for item in CORPUS:
        verdict = await manager.analyze(AnalysisContext(text=item["text"]))
        result.append((item, verdict.action.value))
    return result


def test_default_thresholds(ruleset) -> None:
    assert ruleset.thresholds.review == 30
    assert ruleset.thresholds.block == 70


def test_corpus_shape() -> None:
    assert 120 <= len(CORPUS) <= 300
    for item in CORPUS:
        assert item["label"] in LABELS
        assert isinstance(item["text"], str) and item["text"].strip()
        assert isinstance(item["categories"], list)
        assert (item["label"] == "safe") == (not item["categories"])
    counts = {label: sum(1 for i in CORPUS if i["label"] == label) for label in LABELS}
    assert all(counts.values()), counts
    assert len({item["text"] for item in CORPUS}) == len(CORPUS)


async def test_safe_false_positive_rate(predictions) -> None:
    safe = [(item, action) for item, action in predictions if item["label"] == "safe"]
    flagged = [item["text"] for item, action in safe if action != "allow"]
    rate = len(flagged) / len(safe)
    assert rate < MAX_SAFE_FALSE_POSITIVE_RATE, (rate, flagged)


async def test_safe_never_blocked(predictions) -> None:
    blocked = [i["text"] for i, a in predictions if i["label"] == "safe" and a == "block"]
    assert not blocked, blocked


async def test_detection_recall(predictions) -> None:
    unsafe = [(item, action) for item, action in predictions if item["label"] != "safe"]
    missed = [item["text"] for item, action in unsafe if action == "allow"]
    recall = 1 - len(missed) / len(unsafe)
    assert recall >= MIN_DETECTION_RECALL, (recall, missed)


async def test_block_precision_recall(predictions) -> None:
    tp = sum(1 for i, a in predictions if i["label"] == "block" and a == "block")
    fp = sum(1 for i, a in predictions if i["label"] != "block" and a == "block")
    fn = sum(1 for i, a in predictions if i["label"] == "block" and a != "block")
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    missed = [i["text"] for i, a in predictions if i["label"] == "block" and a != "block"]
    wrong = [i["text"] for i, a in predictions if i["label"] != "block" and a == "block"]
    assert precision >= MIN_BLOCK_PRECISION, (precision, wrong)
    assert recall >= MIN_BLOCK_RECALL, (recall, missed)
