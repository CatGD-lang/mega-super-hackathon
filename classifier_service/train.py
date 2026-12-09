"""Обучение классификатора на tests/corpus. Одна команда из корня репозитория:

    .venv/Scripts/python.exe classifier_service/train.py

Стратифицированный split (seed фиксирован), обучение на train, метрики на
отложенной части, сохранение модели и metrics.json в classifier_service/model/.

Проверка воспроизводимости без перезаписи закоммиченного артефакта:

    .venv/Scripts/python.exe classifier_service/train.py --check
    .venv/Scripts/python.exe classifier_service/train.py --out-dir <другой каталог>
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from classifier_service.dataset import (  # noqa: E402
    SEED,
    TEST_SIZE,
    is_unsafe,
    load_corpus,
    near_duplicate_groups,
    near_duplicate_pairs,
    primary_category,
    split_corpus,
    text_hash,
)
from classifier_service.engine import (  # noqa: E402
    METRICS_PATH,
    MODEL_DIR,
    MODEL_PATH,
    TextClassifier,
)

# Допуск на score: он округлён до 4 знаков, разные BLAS могут сдвинуть последний.
SCORE_TOLERANCE = 1e-4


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
    if near_duplicate_pairs(train_set, test_set):
        raise RuntimeError("утечка: почти-дубль тестового примера попал в обучающую выборку")
    groups = near_duplicate_groups(corpus)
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
        # Группы почти-дублей (2+ сообщения): каждая целиком в train или в test.
        "near_duplicate_groups": sum(1 for g in set(groups) if groups.count(g) > 1),
        "decision_threshold": 0.5,
        "test": binary_metrics(truth, flagged),
        "category_accuracy_on_detected": (
            round(sum(a == b for a, b in hits) / len(hits), 4) if hits else 0.0
        ),
        "category_examples": len(hits),
    }
    return model, metrics


def save(model: TextClassifier, metrics: dict, out_dir: Path = MODEL_DIR) -> tuple[Path, Path]:
    """Записать model.pkl и metrics.json в `out_dir` (по умолчанию classifier_service/model)."""
    model_path, metrics_path = out_dir / MODEL_PATH.name, out_dir / METRICS_PATH.name
    model.save(model_path)
    metrics_path.write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return model_path, metrics_path


def compare_with_saved(
    model: TextClassifier, metrics: dict, corpus: Sequence[dict], model_dir: Path = MODEL_DIR
) -> list[str]:
    """Расхождения свежей модели с сохранённой: метрики, split и предсказания на всём корпусе."""
    saved = TextClassifier.load(model_dir / MODEL_PATH.name)
    saved_metrics = json.loads((model_dir / METRICS_PATH.name).read_text(encoding="utf-8"))
    problems: list[str] = []
    if saved_metrics != metrics:
        problems.append(f"metrics.json: сохранено {saved_metrics}, получено {metrics}")
    if saved.meta != model.meta:
        problems.append("meta модели (seed, test_size, train_hashes) отличается")
    for item in corpus:
        old, new = saved.predict(item["text"]), model.predict(item["text"])
        same = (old.label, old.categories) == (new.label, new.categories)
        if not same or abs(old.score - new.score) > SCORE_TOLERANCE:
            problems.append(f"предсказание для {item['text'][:40]!r}: {old} != {new}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Обучить классификатор на tests/corpus.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=MODEL_DIR,
        help="куда записать model.pkl и metrics.json (по умолчанию classifier_service/model)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="ничего не записывать: обучить в памяти и сравнить с моделью из --out-dir",
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    corpus = load_corpus()
    model, metrics = train(corpus)
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    if args.check:
        problems = compare_with_saved(model, metrics, corpus, args.out_dir)
        for problem in problems:
            print(f"РАСХОЖДЕНИЕ: {problem}")
        if problems:
            print("Сохранённая модель НЕ воспроизводится: переобучите без --check.")
            return 1
        print(f"Модель воспроизводится: метрики и предсказания совпадают ({args.out_dir}).")
        return 0

    model_path, _ = save(model, metrics, args.out_dir)
    print(f"Модель: {model_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
