"""Корпус и воспроизводимое стратифицированное разбиение train/test (без sklearn).

Почти-дубли (одно сообщение с обфускацией, другим регистром или парой изменённых слов)
не разрываются между train и test: иначе модель видит тестовый текст при обучении.
"""

from __future__ import annotations

import hashlib
import json
import random
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORPUS_PATH = ROOT / "tests" / "corpus" / "corpus.jsonl"

SEED = 42
TEST_SIZE = 0.3

# Почти-дубль: Jaccard символьных 3-грамм канонической формы >= 1/2.
SHINGLE_SIZE = 3
_INVISIBLE = frozenset({"Cf", "Mn", "Me"})
# Латинские омоглифы кириллицы: «вступaй» и «вступай» - один текст.
_HOMOGLYPHS = str.maketrans("aeopcxykmtbh", "аеорсхукмтвн")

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


def skeleton(text: str) -> str:
    """Каноническая форма для поиска дублей: NFKC, без невидимых символов и диакритики,
    нижний регистр, ё->е, омоглифы -> кириллица, только буквы и цифры («в с т у п а й»)."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(char for char in text if unicodedata.category(char) not in _INVISIBLE)
    text = text.casefold().replace("ё", "е").translate(_HOMOGLYPHS)
    return "".join(char for char in text if char.isalnum())


def shingles(text: str) -> frozenset[str]:
    value = skeleton(text)
    if len(value) <= SHINGLE_SIZE:
        return frozenset({value} if value else ())
    return frozenset(value[i : i + SHINGLE_SIZE] for i in range(len(value) - SHINGLE_SIZE + 1))


def is_near_duplicate(a: frozenset[str], b: frozenset[str]) -> bool:
    """Jaccard >= 1/2 в целых числах (без ошибок округления на границе)."""
    union = len(a | b)
    return union > 0 and 2 * len(a & b) >= union


def near_duplicate_groups(corpus: Sequence[dict]) -> list[int]:
    """Для каждого примера - номер группы (наименьший индекс в ней); почти-дубли транзитивно
    в одной группе."""
    sets = [shingles(item["text"]) for item in corpus]
    parent = list(range(len(corpus)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i in range(len(corpus)):
        for j in range(i + 1, len(corpus)):
            if is_near_duplicate(sets[i], sets[j]):
                a, b = find(i), find(j)
                parent[max(a, b)] = min(a, b)
    return [find(index) for index in range(len(corpus))]


def near_duplicate_pairs(train: Sequence[dict], test: Sequence[dict]) -> list[tuple[dict, dict]]:
    """Пары (test, train), которые являются почти-дублями: утечка, если список не пуст."""
    train_sets = [(item, shingles(item["text"])) for item in train]
    return [
        (item, other)
        for item in test
        for other, other_set in train_sets
        if is_near_duplicate(shingles(item["text"]), other_set)
    ]


def split_corpus(
    corpus: Sequence[dict], *, seed: int = SEED, test_size: float = TEST_SIZE
) -> tuple[list[dict], list[dict]]:
    """Стратифицированное по `label` разбиение с фиксированным seed.

    Из каждого класса в test уходит round(n * test_size) примеров (минимум 1,
    если в классе больше одного). Группа почти-дублей (`near_duplicate_groups`)
    целиком попадает в одну часть; её класс - метка первого примера группы.
    Порядок внутри частей стабилен.
    """
    group_of = near_duplicate_groups(corpus)
    members: dict[int, list[int]] = defaultdict(list)
    strata: dict[str, list[int]] = defaultdict(list)
    for index, group in enumerate(group_of):
        members[group].append(index)
        strata[corpus[group]["label"]].append(index)

    rng = random.Random(seed)
    test_indices: set[int] = set()
    for label in sorted(strata):
        indices = strata[label]
        rng.shuffle(indices)
        count = round(len(indices) * test_size)
        if len(indices) > 1:
            count = max(1, count)
        # Без почти-дублей это ровно indices[:count]; группа берётся целиком, если влезает.
        taken, decided = 0, set()
        for index in indices:
            group = group_of[index]
            if group in decided:
                continue
            decided.add(group)
            if taken + len(members[group]) <= count:
                test_indices.update(members[group])
                taken += len(members[group])

    train = [item for i, item in enumerate(corpus) if i not in test_indices]
    test = [item for i, item in enumerate(corpus) if i in test_indices]
    return train, test
