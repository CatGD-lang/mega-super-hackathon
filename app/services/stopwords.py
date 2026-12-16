"""Стоп-слова чата поверх ``chat_filters``.

Список и вес хранятся в строке ``chat_filters(chat_id, 'stopwords')``:
``options_json = {"words": [...], "score": N}``. Отдельной таблицы и
миграции нет, а чужие поля ``options`` (если появятся) сохраняются.

Сервис не знает про Telegram. Конвейер модерации берёт из него детектор
чата (``detector_for``), команда ``/stopword`` меняет список.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.analysis.stopwords import (
    DEFAULT_SCORE,
    DETECTOR_NAME,
    MAX_SCORE,
    MAX_WORDS,
    MIN_SCORE,
    StopwordError,
    StopwordsDetector,
    build_detector,
    normalize_stopword,
)
from app.db.repositories import ChatFilter, FilterRepository


class AddStatus(str, Enum):
    ADDED = "added"
    DUPLICATE = "duplicate"
    LIMIT = "limit"


@dataclass(frozen=True, slots=True)
class AddResult:
    status: AddStatus
    word: str


@dataclass(frozen=True, slots=True)
class StopwordList:
    words: tuple[str, ...] = ()
    score: int = DEFAULT_SCORE


def read_stopwords(row: ChatFilter | None) -> StopwordList:
    if row is None:
        return StopwordList()
    raw_words = row.options.get("words")
    words = tuple(w for w in raw_words if isinstance(w, str)) if isinstance(raw_words, list) else ()
    score = row.options.get("score")
    if not isinstance(score, int) or isinstance(score, bool) or not MIN_SCORE <= score <= MAX_SCORE:
        score = DEFAULT_SCORE
    return StopwordList(words=words, score=score)


def plan_add(current: StopwordList, raw: str) -> AddResult:
    word = normalize_stopword(raw)
    if word in current.words:
        return AddResult(AddStatus.DUPLICATE, word)
    if len(current.words) >= MAX_WORDS:
        return AddResult(AddStatus.LIMIT, word)
    return AddResult(AddStatus.ADDED, word)


def plan_remove(current: StopwordList, raw: str) -> str | None:
    try:
        word = normalize_stopword(raw)
    except StopwordError:
        return None
    return word if word in current.words else None


def stopword_options(row: ChatFilter | None, words: tuple[str, ...], score: int) -> dict:
    if not MIN_SCORE <= score <= MAX_SCORE:
        raise ValueError(f"вес вне {MIN_SCORE}..{MAX_SCORE}: {score}")
    options = dict(row.options) if row is not None else {}
    return {**options, "words": list(words), "score": score}


class StopwordService:
    """Чтение и изменение стоп-слов одного чата."""

    def __init__(self, filters: FilterRepository) -> None:
        self.filters = filters

    async def get(self, chat_id: int) -> StopwordList:
        return read_stopwords(await self.filters.get(chat_id, DETECTOR_NAME))

    async def detector_for(self, chat_id: int) -> StopwordsDetector | None:
        """Детектор чата; ``None``, если слов нет (конвейер ничего не добавляет)."""
        row = await self.filters.get(chat_id, DETECTOR_NAME)
        if row is not None and not row.enabled:
            return None
        current = read_stopwords(row)
        if not current.words:
            return None
        return build_detector(current.words, current.score)

    async def add(self, chat_id: int, raw: str) -> AddResult:
        """Добавить слово; ``StopwordError`` — слово не годится."""
        row = await self.filters.get(chat_id, DETECTOR_NAME)
        current = read_stopwords(row)
        result = plan_add(current, raw)
        if result.status is AddStatus.ADDED:
            await self._save(chat_id, row, (*current.words, result.word), current.score)
        return result

    async def remove(self, chat_id: int, raw: str) -> str | None:
        """Убрать слово; вернуть нормализованную форму, если оно было в списке."""
        row = await self.filters.get(chat_id, DETECTOR_NAME)
        current = read_stopwords(row)
        word = plan_remove(current, raw)
        if word is None:
            return None
        remaining = tuple(w for w in current.words if w != word)
        await self._save(chat_id, row, remaining, current.score)
        return word

    async def set_score(self, chat_id: int, score: int) -> None:
        """Вес стоп-слов: score находки (1..100). ``ValueError`` вне диапазона."""
        if not MIN_SCORE <= score <= MAX_SCORE:
            raise ValueError(f"вес вне {MIN_SCORE}..{MAX_SCORE}: {score}")
        row = await self.filters.get(chat_id, DETECTOR_NAME)
        await self._save(chat_id, row, read_stopwords(row).words, score)

    async def _save(
        self,
        chat_id: int,
        row: ChatFilter | None,
        words: tuple[str, ...],
        score: int,
    ) -> None:
        await self.filters.upsert(
            chat_id,
            DETECTOR_NAME,
            enabled=row.enabled if row is not None else True,
            weight=row.weight if row is not None else 1.0,
            threshold=row.threshold if row is not None else None,
            options=stopword_options(row, words, score),
        )
