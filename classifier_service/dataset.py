"""Корпус и воспроизводимое стратифицированное разбиение train/test (без sklearn)."""

from __future__ import annotations

import hashlib
import json
import random
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORPUS_PATH = ROOT / "tests" / "corpus" / "corpus.jsonl"

SEED = 42
TEST_SIZE = 0.3

# Категории контракта адаптера (совпадают с app.analysis.base.Category).
KNOWN_CATEGORIES = frozenset(
    {
        "RECRUITMENT",
        "EXTREMISM",
        "VIOLENCE",
        "ILLEGAL_GOODS",
        "SCAM",
        "SELF_HARM",
        "PRIVACY",
        "SPAM",
        "SUSPICIOUS",
    }
)


def load_corpus(path: Path = CORPUS_PATH) -> list[dict]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def is_unsafe(item: dict) -> bool:
    return item["label"] != "safe"


def primary_category(item: dict) -> str:
    """Первая категория разметки; неизвестные (GAMBLING, ADULT) становятся SUSPICIOUS."""
    for category in item.get("categories", []):
        return category if category in KNOWN_CATEGORIES else "SUSPICIOUS"
    return "SUSPICIOUS"


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def split_corpus(
    corpus: Sequence[dict], *, seed: int = SEED, test_size: float = TEST_SIZE
) -> tuple[list[dict], list[dict]]:
    """Стратифицированное по `label` разбиение с фиксированным seed.

    Из каждого класса в test уходит round(n * test_size) примеров (минимум 1,
    если в классе больше одного). Порядок внутри частей стабилен.
    """
    groups: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(corpus):
        groups[item["label"]].append(index)

    rng = random.Random(seed)
    test_indices: set[int] = set()
    for label in sorted(groups):
        indices = groups[label]
        rng.shuffle(indices)
        count = round(len(indices) * test_size)
        if len(indices) > 1:
            count = max(1, count)
        test_indices.update(indices[:count])

    train = [item for i, item in enumerate(corpus) if i not in test_indices]
    test = [item for i, item in enumerate(corpus) if i in test_indices]
    return train, test
