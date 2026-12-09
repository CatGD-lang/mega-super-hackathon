"""Стоп-слова чата: нормализация, детектор, сервис и подмешивание в модерацию."""

from __future__ import annotations

import aiosqlite
import pytest

from app.analysis.base import AnalysisInput, Category, VerdictAction
from app.analysis.stopwords import (
    DEFAULT_SCORE,
    MAX_LENGTH,
    MAX_WORDS,
    StopwordError,
    StopwordsDetector,
    normalize_stopword,
)
from app.db.repositories import Repositories
from app.services.stopwords import AddStatus, StopwordService
from tests.test_moderation_service import (
    CHAT_ID,
    CLEAN_TEXT,
    RecordingExecutor,
    build_service,
    make_request,
)


def _detect(detector: StopwordsDetector, text: str) -> int:
    return len(detector.detect(AnalysisInput(text=text)))


# --- нормализация слова ------------------------------------------------------


def test_normalize_lowercases_and_trims() -> None:
    assert normalize_stopword("  СПАМ ") == "спам"


def test_normalize_keeps_prefix_mark() -> None:
    assert normalize_stopword("Казин*") == normalize_stopword("казин") + "*"


def test_normalize_rejects_blank_short_and_long() -> None:
    with pytest.raises(StopwordError, match="empty"):
        normalize_stopword("  !!! ")
    with pytest.raises(StopwordError, match="too_short"):
        normalize_stopword("я")
    with pytest.raises(StopwordError, match="too_long"):
        normalize_stopword("а" * (MAX_LENGTH + 1))


def test_normalize_unifies_leet_and_homoglyphs() -> None:
    latin_o = "каз" + "и" + "н" + "o"  # последняя «o» латинская
    assert normalize_stopword(latin_o) == normalize_stopword("казино")


# --- детектор ----------------------------------------------------------------


def test_detector_matches_plain_word_and_ignores_case() -> None:
    detector = StopwordsDetector([normalize_stopword("спам")])
    assert _detect(detector, "Это СПАМ!") == 1
    assert _detect(detector, "Привет, как дела?") == 0


def test_detector_catches_spaced_out_word() -> None:
    detector = StopwordsDetector([normalize_stopword("спам")])
    assert _detect(detector, "с п а м") == 1
    assert _detect(detector, "С.П.А.М") == 1


def test_detector_catches_repeats_and_mixed_layout() -> None:
    detector = StopwordsDetector([normalize_stopword("казино")])
    assert _detect(detector, "кааазино") == 1
    assert _detect(detector, "казинo") == 1  # латинская o
    assert _detect(detector, "к а з и н о") == 1


def test_detector_matches_whole_words_only() -> None:
    detector = StopwordsDetector([normalize_stopword("кот")])
    assert _detect(detector, "кот спит") == 1
    assert _detect(detector, "котлета") == 0


def test_detector_prefix_mark_matches_continuations() -> None:
    detector = StopwordsDetector([normalize_stopword("казин*")])
    assert _detect(detector, "казиношка") == 1
    assert _detect(detector, "казино") == 1
    assert _detect(detector, "казачий") == 0


def test_detector_phrase_and_finding_fields() -> None:
    detector = StopwordsDetector([normalize_stopword("быстрые деньги")], score=50)
    findings = detector.detect(AnalysisInput(text="Быстрые   деньги тут"))
    assert len(findings) == 1
    finding = findings[0]
    assert finding.category is Category.SPAM
    assert finding.score == 50
    assert finding.detector == "stopwords"


def test_detector_rejects_bad_score_and_empty_list_is_silent() -> None:
    with pytest.raises(ValueError):
        StopwordsDetector(["спам"], score=0)
    assert _detect(StopwordsDetector([]), "спам") == 0


# --- сервис ------------------------------------------------------------------


async def test_service_add_list_remove_roundtrip(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)

    assert (await service.get(CHAT_ID)).words == ()
    added = await service.add(CHAT_ID, "  СПАМ ")
    assert added.status is AddStatus.ADDED
    assert added.word == "спам"
    assert (await service.get(CHAT_ID)).words == ("спам",)

    removed = await service.remove(CHAT_ID, "Спам")
    assert removed == "спам"
    assert (await service.get(CHAT_ID)).words == ()
    assert await service.remove(CHAT_ID, "спам") is None


async def test_service_deduplicates_after_normalization(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)

    await service.add(CHAT_ID, "спам")
    again = await service.add(CHAT_ID, "С п А м".replace(" ", ""))
    assert again.status is AddStatus.DUPLICATE
    assert len((await service.get(CHAT_ID)).words) == 1


async def test_service_limits_word_count(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)

    for index in range(MAX_WORDS):
        result = await service.add(CHAT_ID, f"слово{index}")
        assert result.status is AddStatus.ADDED
    overflow = await service.add(CHAT_ID, "лишнее")
    assert overflow.status is AddStatus.LIMIT
    assert len((await service.get(CHAT_ID)).words) == MAX_WORDS
    # После удаления место освобождается.
    await service.remove(CHAT_ID, "слово0")
    assert (await service.add(CHAT_ID, "лишнее")).status is AddStatus.ADDED


async def test_service_propagates_word_errors(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    service = StopwordService(repos.filters)
    with pytest.raises(StopwordError):
        await service.add(CHAT_ID, "!!")
    assert await service.remove(CHAT_ID, "!!") is None


async def test_service_score_bounds_and_default(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)

    assert (await service.get(CHAT_ID)).score == DEFAULT_SCORE
    await service.add(CHAT_ID, "спам")
    await service.set_score(CHAT_ID, 80)
    current = await service.get(CHAT_ID)
    assert current.score == 80
    assert current.words == ("спам",)
    with pytest.raises(ValueError):
        await service.set_score(CHAT_ID, 0)
    with pytest.raises(ValueError):
        await service.set_score(CHAT_ID, 101)


async def test_service_keeps_foreign_options(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.filters.upsert(CHAT_ID, "stopwords", options={"note": "x", "words": ["кот"]})
    service = StopwordService(repos.filters)

    await service.add(CHAT_ID, "пёс")
    row = await repos.filters.get(CHAT_ID, "stopwords")
    assert row is not None
    assert row.options["note"] == "x"
    assert row.options["words"] == ["кот", "пес"] or row.options["words"] == ["кот", "пёс"]


async def test_service_ignores_corrupt_options(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.filters.upsert(CHAT_ID, "stopwords", options={"words": "спам", "score": "x"})
    current = await StopwordService(repos.filters).get(CHAT_ID)
    assert current.words == ()
    assert current.score == DEFAULT_SCORE


async def test_detector_for_respects_empty_and_disabled(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)

    assert await service.detector_for(CHAT_ID) is None
    await service.add(CHAT_ID, "спам")
    assert await service.detector_for(CHAT_ID) is not None
    await repos.filters.upsert(CHAT_ID, "stopwords", enabled=False, options={"words": ["спам"]})
    assert await service.detector_for(CHAT_ID) is None


# --- конвейер модерации ------------------------------------------------------


async def test_moderation_applies_chat_stopword_to_obfuscated_text(
    db: aiosqlite.Connection,
) -> None:
    executor = RecordingExecutor()
    service, repos = build_service(db, executor=executor)
    await repos.chats.get_or_create(CHAT_ID)
    await StopwordService(repos.filters).add(CHAT_ID, "спам")

    clean = await service.handle(make_request(CLEAN_TEXT))
    assert clean.verdict is not None
    assert clean.verdict.action is VerdictAction.ALLOW

    hit = await service.handle(make_request("ну это просто с п а м, друзья", message_id=101))
    assert hit.verdict is not None
    assert hit.verdict.action is not VerdictAction.ALLOW
    assert any(f.detector == "stopwords" for f in hit.verdict.findings)


async def test_moderation_stopwords_are_per_chat(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.get_or_create(CHAT_ID - 1)
    await StopwordService(repos.filters).add(CHAT_ID, "спам")

    other = await service.handle(make_request("это спам", chat_id=CHAT_ID - 1))
    assert other.verdict is not None
    assert other.verdict.action is VerdictAction.ALLOW


async def test_preview_includes_chat_stopwords(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    chat = await repos.chats.get_or_create(CHAT_ID)
    await StopwordService(repos.filters).add(CHAT_ID, "спам")

    verdict = await service.preview("это с п а м", chat=chat)
    assert any(f.detector == "stopwords" for f in verdict.findings)
