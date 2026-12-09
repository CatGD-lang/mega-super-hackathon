"""Стоп-слова чата: нормализация и детектор.

Слова задают админы конкретного чата (хранятся в ``chat_filters``), поэтому
детектор строится на лету под один чат и не входит в ``registry.BUILDERS``:
правила из ``rules.json`` общие для всех, а стоп-слова — нет.

Слово или фраза нормализуются тем же ``normalize_text``, что и сообщение,
поэтому leet («с4зино»), смешение раскладок («казинo» с латинской o),
разрядка («к а з и н о») и повторы букв ловятся без отдельных правил.
Совпадение — целое слово или фраза; ``казин*`` в конце — любое продолжение
слова (``казино``, ``казиношка``).

Пакет остаётся независимым от aiogram и остального приложения.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from functools import lru_cache

from app.analysis.base import (
    ActionHint,
    AnalysisInput,
    Category,
    Finding,
    Severity,
)
from app.analysis.normalize import normalize_text

DETECTOR_NAME = "stopwords"
RULE_ID = "chat_stopword"
RULE_TITLE = "Стоп-слово чата"
EXPLAIN = "В сообщении есть стоп-слово, добавленное админами этого чата."

MAX_WORDS = 100
MIN_LENGTH = 2
MAX_LENGTH = 64
# Review-уровень при порогах чата по умолчанию (30/70); админ может изменить.
DEFAULT_SCORE = 35
MIN_SCORE = 1
MAX_SCORE = 100
PREFIX_MARK = "*"
EVIDENCE_LIMIT = 160
_WORD_CHAR = re.compile(r"\w", re.UNICODE)


class StopwordError(ValueError):
    """Слово не подходит; текст ошибки можно показывать админу."""


def normalize_stopword(raw: str) -> str:
    """Каноническая форма стоп-слова; ``StopwordError``, если слово не годится.

    Хвостовая ``*`` сохраняется как признак «любое продолжение слова».
    """
    text = (raw or "").strip()
    if len(text) > MAX_LENGTH:
        raise StopwordError("too_long")
    prefix = text.endswith(PREFIX_MARK)
    body = normalize_text(text.rstrip(PREFIX_MARK))
    if not _WORD_CHAR.search(body):
        raise StopwordError("empty")
    if len(body) < MIN_LENGTH:
        raise StopwordError("too_short")
    if len(body) > MAX_LENGTH:
        raise StopwordError("too_long")
    return body + PREFIX_MARK if prefix else body


def _pattern(word: str) -> re.Pattern[str]:
    prefix = word.endswith(PREFIX_MARK)
    parts = (re.escape(part) for part in word.rstrip(PREFIX_MARK).split())
    body = r"\s+".join(parts)
    tail = "" if prefix else r"(?!\w)"
    return re.compile(rf"(?<!\w){body}{tail}", re.UNICODE)


class StopwordsDetector:
    """Детектор стоп-слов одного чата: одно ``Finding`` на сообщение."""

    name = DETECTOR_NAME

    def __init__(self, words: Iterable[str], *, score: int = DEFAULT_SCORE) -> None:
        if not MIN_SCORE <= score <= MAX_SCORE:
            raise ValueError(f"score вне {MIN_SCORE}..{MAX_SCORE}: {score}")
        self.words = tuple(dict.fromkeys(words))
        self.score = score
        self._patterns = tuple((word, _pattern(word)) for word in self.words)

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        if not self._patterns:
            return ()
        normalized = content.normalized or normalize_text(content.text)
        hits = [word for word, pattern in self._patterns if pattern.search(normalized)]
        if not hits:
            return ()
        evidence = ", ".join(hits)[:EVIDENCE_LIMIT]
        return (
            Finding(
                rule_id=RULE_ID,
                title=RULE_TITLE,
                category=Category.SPAM,
                severity=Severity.from_score(self.score),
                score=self.score,
                action_hint=ActionHint.REVIEW,
                detector=self.name,
                explain=EXPLAIN,
                evidence=evidence,
            ),
        )


@lru_cache(maxsize=256)
def build_detector(words: tuple[str, ...], score: int = DEFAULT_SCORE) -> StopwordsDetector:
    """Детектор по списку слов; кеш по самому списку, поэтому инвалидация не нужна."""
    return StopwordsDetector(words, score=score)
