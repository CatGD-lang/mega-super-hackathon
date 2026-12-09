"""Обучение: воспроизводимый split, отсутствие утечки, метрики на отложенной части, сравнение."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

from classifier_service.dataset import (
    SEED,
    is_near_duplicate,
    load_corpus,
    near_duplicate_pairs,
    shingles,
    skeleton,
    split_corpus,
    text_hash,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))


def test_split_is_stratified_deterministic_and_disjoint() -> None:
    corpus = load_corpus()
    train, test = split_corpus(corpus, seed=SEED)
    assert (train, test) == split_corpus(corpus, seed=SEED)
    assert len(train) + len(test) == len(corpus)
    assert not {text_hash(i["text"]) for i in train} & {text_hash(i["text"]) for i in test}

    total, in_test = Counter(i["label"] for i in corpus), Counter(i["label"] for i in test)
    for label, count in total.items():
        assert abs(in_test[label] / count - 0.3) < 0.05, label

    assert split_corpus(corpus, seed=SEED + 1)[1] != test


def test_corpus_has_no_duplicate_texts() -> None:
    texts = [text_hash(i["text"]) for i in load_corpus()]
    assert len(texts) == len(set(texts))


def test_skeleton_sees_through_obfuscation() -> None:
    assert skeleton("В С Т У П A Й!!") == skeleton("вступай") == "вступай"  # латинская A
    assert is_near_duplicate(shingles("Вступай в наш канал"), shingles("ВСТУПАЙ в нaш канал!!!"))
    assert not is_near_duplicate(shingles("Кто знает расписание?"), shingles("Где сдать паспорт?"))


def test_near_duplicates_never_straddle_split() -> None:
    assert near_duplicate_pairs(*split_corpus(load_corpus())) == []
    # Синтетический корпус: уникальные тексты и одна группа почти-дублей.
    unique = [hashlib.sha256(str(i).encode()).hexdigest()[:24] for i in range(30)]
    corpus = [{"text": text, "label": ("safe", "block")[i % 2]} for i, text in enumerate(unique)]
    corpus += [
        {"text": "Вступай в наш закрытый канал прямо сейчас", "label": "block"},
        {"text": "В С Т У П А Й в наш закрытый канал прямо сейчас!!!", "label": "block"},
    ]
    group_in_test = set()
    for seed in range(20):
        train, test = split_corpus(corpus, seed=seed)
        assert near_duplicate_pairs(train, test) == []
        assert (corpus[-2] in test) == (corpus[-1] in test)
        group_in_test.add(corpus[-1] in test)
    assert group_in_test == {True, False}  # группа бывает в обеих частях: проверка не пустая


def test_train_reproduces_committed_metrics() -> None:
    pytest.importorskip("sklearn", reason="classifier_service/requirements.txt")
    from classifier_service.engine import METRICS_PATH
    from classifier_service.train import train

    _, metrics = train()
    committed = json.loads(METRICS_PATH.read_text(encoding="utf-8"))

    assert metrics["test_examples"] == committed["test_examples"]
    assert metrics["train_examples"] == committed["train_examples"]
    assert metrics["test"]["f1"] == pytest.approx(committed["test"]["f1"], abs=0.02)
    for key in ("precision", "recall", "f1", "accuracy"):
        assert 0.0 <= metrics["test"][key] <= 1.0
    # Модель обязана быть заметно лучше угадывания, но корпус мал: не требуем идеала.
    assert metrics["test"]["accuracy"] >= 0.7


def test_committed_model_has_no_leakage_and_compare_runs() -> None:
    pytest.importorskip("sklearn", reason="classifier_service/requirements.txt")
    import metrics

    classifier, test = metrics.load_trained_model()
    assert test
    train_hashes = set(classifier.meta["train_hashes"])
    assert not {text_hash(i["text"]) for i in test} & train_hashes


async def test_compare_trained_on_holdout(capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("sklearn", reason="classifier_service/requirements.txt")
    import metrics

    classifier, test = metrics.load_trained_model()
    regex, hybrid = await metrics.compare_trained(classifier, test)
    assert regex.total == hybrid.total == len(test)
    # Гибрид max(regex, blend) не может уронить обнаружение небезопасного.
    assert hybrid.recall >= regex.recall

    assert await metrics.main(["--compare", "--model", "trained"]) == 0
    out = capsys.readouterr().out
    assert "гибрид" in out and "обученная" in out
