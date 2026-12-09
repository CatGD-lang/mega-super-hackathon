"""Обучение классификатора на tests/corpus. Одна команда из корня репозитория:

    .venv/Scripts/python.exe classifier_service/train.py

Стратифицированный split (seed фиксирован), обучение на train, метрики на
отложенной части, сохранение модели и metrics.json в classifier_service/model/.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from classifier_service.dataset import (  # noqa: E402
    SEED,
    TEST_SIZE,
    is_unsafe,
    load_corpus,
    primary_category,
    split_corpus,
    text_hash,
)
from classifier_service.engine import (  # noqa: E402
    METRICS_PATH,
    MODEL_PATH,
    TextClassifier,
)


def binary_metrics(truth: list[bool], predicted: list[bool]) -> dict:
    tp = sum(t and p for t, p in zip(truth, predicted, strict=True))
    fp = sum((not t) and p for t, p in zip(truth, predicted, strict=True))
    fn = sum(t and (not p) for t, p in zip(truth, predicted, strict=True))
    tn = len(truth) - tp - fp - fn
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "examples": len(truth),
        "positives": tp + fn,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "accuracy": round((tp + tn) / len(truth), 4) if truth else 0.0,
    }


def train(corpus: list[dict] | None = None) -> tuple[TextClassifier, dict]:
    corpus = corpus if corpus is not None else load_corpus()
    train_set, test_set = split_corpus(corpus, seed=SEED, test_size=TEST_SIZE)
    meta = {
        "name": "tfidf-logreg",
        "seed": SEED,
        "test_size": TEST_SIZE,
        "train_hashes": sorted(text_hash(item["text"]) for item in train_set),
    }
    model = TextClassifier.fit(
        [item["text"] for item in train_set],
        [is_unsafe(item) for item in train_set],
        [primary_category(item) for item in train_set],
        meta,
    )

    predictions = [model.predict(item["text"]) for item in test_set]
    truth = [is_unsafe(item) for item in test_set]
    flagged = [p.label != "ok" for p in predictions]
    # Точность основной категории среди верно найденных небезопасных примеров.
    hits = [
        (primary_category(item), p.categories[0])
        for item, p in zip(test_set, predictions, strict=True)
        if is_unsafe(item) and p.categories
    ]
    metrics = {
        "model": "TfidfVectorizer(char_wb 2-5) + LogisticRegression(C=10, balanced)",
        "seed": SEED,
        "test_size": TEST_SIZE,
        "corpus_examples": len(corpus),
        "train_examples": len(train_set),
        "test_examples": len(test_set),
        "decision_threshold": 0.5,
        "test": binary_metrics(truth, flagged),
        "category_accuracy_on_detected": (
            round(sum(a == b for a, b in hits) / len(hits), 4) if hits else 0.0
        ),
        "category_examples": len(hits),
    }
    return model, metrics


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    model, metrics = train()
    model.save(MODEL_PATH)
    METRICS_PATH.write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    print(f"Модель: {MODEL_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
