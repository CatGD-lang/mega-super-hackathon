"""Сквозные тесты гибрида: настройки как из окружения -> реестр детекторов -> настоящий
urllib-транспорт адаптера -> сервис модерации с БД. Сеть подменена только на уровне
`urllib.request.urlopen`: «сервис недоступен» - это URLError(ConnectionRefusedError), как в
жизни; «сервис работает» - это запрос в настоящее FastAPI-приложение с обученной моделью.
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import aiosqlite
import pytest

from app.analysis.base import VerdictAction
from app.analysis.detectors.classifier import ClassifierDetector, ClassifierSettings
from app.analysis.manager import AnalysisManager, create_manager
from app.analysis.rules import load_ruleset
from app.db.repositories import Repositories
from app.services.actions import ActionKind
from app.services.moderation import ModerationOutcome, ModerationRequest, ModerationService
from app.services.strikes import Punishment

URL = "http://127.0.0.1:8080/classify"
RULESET = load_ruleset()
RANK = {VerdictAction.ALLOW: 0, VerdictAction.REVIEW: 1, VerdictAction.BLOCK: 2}
PURE_CHAT, HYBRID_CHAT, USER_ID = -1001, -1002, 7

DOWN_TEXTS = (
    "Вступайте в наш канал: t.me/+AbCdEfGhIj1234",  # block: удаление и варн
    "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel",  # review
    "Всем привет! Кто знает расписание занятий на завтра?",  # allow
    "Присоединяйся: t . me / + AbCdEfGhIj1234",  # block после открытия breaker
)


def _hybrid_manager(**env: str) -> AnalysisManager:
    """Менеджер так, как его собирает бот: ClassifierSettings.from_env -> реестр."""
    settings = ClassifierSettings.from_env({"CLASSIFIER_URL": URL, **env})
    manager = create_manager(RULESET, classifier=settings)
    assert isinstance(manager.model, ClassifierDetector)
    return manager


async def _service(db: aiosqlite.Connection, manager: AnalysisManager, chat_id: int, mode: str):
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(chat_id)
    await repos.chats.update(chat_id, mode=mode)
    return ModerationService(manager, repos)


async def _run(service: ModerationService, chat_id: int, texts) -> list[ModerationOutcome]:
    outcomes = []
    for message_id, text in enumerate(texts, start=1):
        request = ModerationRequest(
            chat_id=chat_id, message_id=message_id, user_id=USER_ID, text=text, username="u"
        )
        outcome = await service.handle(request)
        assert outcome.skipped is None and outcome.verdict is not None, text
        outcomes.append(outcome)
    return outcomes


def _kinds(outcome: ModerationOutcome) -> list[ActionKind]:
    return [action.kind for action in outcome.actions]


async def test_service_down_fails_closed_and_breaker_opens(
    db: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[tuple[urllib.request.Request, float]] = []

    def refused(request: urllib.request.Request, timeout: float) -> object:
        attempts.append((request, timeout))
        raise urllib.error.URLError(ConnectionRefusedError(10061, "connection refused"))

    monkeypatch.setattr(urllib.request, "urlopen", refused)

    pure = await _service(
        db, create_manager(RULESET, classifier=ClassifierSettings()), PURE_CHAT, "auto"
    )
    hybrid_manager = _hybrid_manager(
        CLASSIFIER_FAILURES="2", CLASSIFIER_COOLDOWN="1000", CLASSIFIER_TIMEOUT="0.8"
    )
    hybrid = await _service(db, hybrid_manager, HYBRID_CHAT, "auto")

    expected = await _run(pure, PURE_CHAT, DOWN_TEXTS)
    assert not attempts  # без CLASSIFIER_URL бот в сеть не ходит
    actual = await _run(hybrid, HYBRID_CHAT, DOWN_TEXTS)

    # Fail-closed: отказ модели не ослабляет вердикт и не наказывает участника.
    # Regex-находки при этом не теряются — score/findings совпадают с чистым прогоном.
    for text, want, got in zip(DOWN_TEXTS, expected, actual, strict=True):
        assert got.verdict.findings == want.verdict.findings, text
        assert got.verdict.score == want.verdict.score, text
        assert got.verdict.degraded is True, text
        assert got.verdict.action is VerdictAction.REVIEW, text
        assert _kinds(got) == [ActionKind.NOTIFY_ADMINS], text
        assert got.punishment is Punishment.NONE, text
    assert actual[0].verdict.score == 80  # block по regex сохранил оценку
    assert actual[2].verdict.score == 0  # «чистый» текст тоже уходит в карантин

    # Запросы шли через настоящий транспорт адаптера: URL, JSON-тело, таймаут из настроек.
    request, timeout = attempts[0]
    assert (request.full_url, request.get_method(), timeout) == (URL, "POST", 0.8)
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"text": DOWN_TEXTS[0]}  # type: ignore[arg-type]
    # После двух сбоев breaker разомкнут: сообщения 3 и 4 сервис уже не дёргают.
    assert len(attempts) == 2
    assert hybrid_manager.model is not None and hybrid_manager.model.circuit_open


async def test_service_up_real_model_through_adapter_never_weakens_regex(
    db: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi", reason="classifier_service/requirements.txt")
    pytest.importorskip("httpx", reason="TestClient: requirements-dev.txt")
    pytest.importorskip("sklearn", reason="classifier_service/requirements.txt")
    from fastapi.testclient import TestClient

    from classifier_service.dataset import load_corpus, split_corpus
    from classifier_service.engine import MODEL_PATH, TextClassifier
    from classifier_service.service import create_app

    classifier = TextClassifier.load(MODEL_PATH)
    _, holdout = split_corpus(
        load_corpus(), seed=classifier.meta["seed"], test_size=classifier.meta["test_size"]
    )
    texts = [item["text"] for item in holdout]
    client = TestClient(create_app(classifier))
    served: list[str] = []

    def to_service(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        """urlopen -> настоящее приложение сервиса (заголовки и метод - от адаптера)."""
        response = client.request(
            request.get_method(),
            urlsplit(request.full_url).path,
            content=request.data,
            headers=dict(request.header_items()),
        )
        if response.status_code != 200:
            raise urllib.error.HTTPError(request.full_url, response.status_code, "", None, None)  # type: ignore[arg-type]
        served.append(json.loads(request.data)["text"])  # type: ignore[arg-type]
        return io.BytesIO(response.content)

    monkeypatch.setattr(urllib.request, "urlopen", to_service)

    pure = await _service(
        db, create_manager(RULESET, classifier=ClassifierSettings()), PURE_CHAT, "review"
    )
    hybrid_manager = _hybrid_manager()
    hybrid = await _service(db, hybrid_manager, HYBRID_CHAT, "review")

    expected = await _run(pure, PURE_CHAT, texts)
    actual = await _run(hybrid, HYBRID_CHAT, texts)

    # Контракт: сервис принял каждый запрос адаптера, адаптер разобрал каждый ответ.
    assert served == texts
    assert hybrid_manager.model is not None and not hybrid_manager.model.circuit_open

    raised = []
    for text, want, got in zip(texts, expected, actual, strict=True):
        assert want.verdict is not None and got.verdict is not None
        assert got.verdict.score >= want.verdict.score, text  # max(regex, blend)
        assert RANK[got.verdict.action] >= RANK[want.verdict.action], text
        if RANK[got.verdict.action] > RANK[want.verdict.action]:
            raised.append((want, got))

    # Модель реально что-то добавила, и это дошло до действий модерации.
    assert raised, "гибрид не изменил ни одного вердикта на отложенной части"
    for want, got in raised:
        if want.verdict.action is VerdictAction.ALLOW:  # type: ignore[union-attr]
            # Сама модель не банит: из allow - только на ручную проверку админам.
            assert got.verdict.action is VerdictAction.REVIEW  # type: ignore[union-attr]
            assert _kinds(got) == [ActionKind.NOTIFY_ADMINS]
            assert want.actions == ()
