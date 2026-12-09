"""Модель классификатора: предобработка, обучение, предсказание, загрузка с диска.

Модель - два sklearn-пайплайна на символьных TF-IDF n-граммах (устойчивы к
обфускации и опечаткам):
- бинарный: safe / unsafe, его вероятность даёт `score`;
- категорийный: основная категория среди небезопасных примеров.

Файл модели - pickle: загружается ТОЛЬКО локальный файл из `model/`,
сформированный `train.py`. Никаких путей из запросов.
"""

from __future__ import annotations

import pickle
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODEL_DIR = Path(__file__).resolve().parent / "model"
MODEL_PATH = MODEL_DIR / "model.pkl"
METRICS_PATH = MODEL_DIR / "metrics.json"

CLEAN_LABEL = "ok"
UNSAFE_LABEL = "unsafe"
# Порог решения «unsafe»; совпадает с min_score адаптера (0.5).
DECISION_THRESHOLD = 0.5
MAX_TEXT_LEN = 4000

_INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_SPACES = re.compile(r"\s+")


def preprocess(text: str) -> str:
    """NFKC, нижний регистр, ё->е, без невидимых символов, схлопнутые пробелы."""
    text = unicodedata.normalize("NFKC", text[:MAX_TEXT_LEN])
    text = _INVISIBLE.sub("", text).lower().replace("ё", "е")
    return _SPACES.sub(" ", text).strip()


@dataclass(frozen=True, slots=True)
class Prediction:
    label: str
    score: float
    categories: tuple[str, ...]

    def to_payload(self) -> dict[str, Any]:
        return {"label": self.label, "score": self.score, "categories": list(self.categories)}


def _vectorizer():
    from sklearn.feature_extraction.text import TfidfVectorizer

    return TfidfVectorizer(
        analyzer="char_wb", ngram_range=(2, 5), sublinear_tf=True, min_df=1, preprocessor=preprocess
    )


def _pipeline(*, class_weight: str | None):
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    return Pipeline(
        [
            ("tfidf", _vectorizer()),
            (
                "lr",
                LogisticRegression(
                    C=10.0, class_weight=class_weight, max_iter=1000, random_state=0
                ),
            ),
        ]
    )


class TextClassifier:
    """Обёртка над двумя пайплайнами с контрактом `predict(text) -> Prediction`."""

    def __init__(self, binary: Any, category: Any, meta: dict[str, Any] | None = None) -> None:
        self.binary = binary
        self.category = category
        self.meta = meta or {}

    @classmethod
    def fit(
        cls,
        texts: list[str],
        unsafe: list[bool],
        categories: list[str],
        meta: dict[str, Any] | None = None,
    ) -> TextClassifier:
        """`categories[i]` используется только для unsafe-примеров."""
        binary = _pipeline(class_weight="balanced").fit(texts, unsafe)
        bad = [(t, c) for t, u, c in zip(texts, unsafe, categories, strict=True) if u]
        category = _pipeline(class_weight="balanced").fit([t for t, _ in bad], [c for _, c in bad])
        return cls(binary, category, meta)

    def predict(self, text: str) -> Prediction:
        proba = self.binary.predict_proba([text])[0]
        p_unsafe = float(proba[list(self.binary.classes_).index(True)])
        p_unsafe = min(1.0, max(0.0, p_unsafe))
        if p_unsafe < DECISION_THRESHOLD:
            return Prediction(CLEAN_LABEL, round(1.0 - p_unsafe, 4), ())
        cat_proba = self.category.predict_proba([text])[0]
        top = max(range(len(cat_proba)), key=cat_proba.__getitem__)
        return Prediction(UNSAFE_LABEL, round(p_unsafe, 4), (str(self.category.classes_[top]),))

    def save(self, path: Path = MODEL_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            pickle.dump(
                {"binary": self.binary, "category": self.category, "meta": self.meta}, handle
            )

    @classmethod
    def load(cls, path: Path = MODEL_PATH) -> TextClassifier:
        """Загрузка локального pickle (только доверенный файл, созданный train.py)."""
        with path.open("rb") as handle:
            data = pickle.load(handle)  # noqa: S301 - локальный артефакт обучения
        return cls(data["binary"], data["category"], data.get("meta"))
