"""Логирование: настройка корневого логгера, middleware апдейтов и on_error.

Модуль ``app/utils/logging.py`` не был покрыт тестами вовсе: setup_logging
перестраивает корневой логгер, а делает он это правильно или нет — видно
только на живом запуске. Здесь проверяем состав обработчиков, уровень,
создание каталога лога и что запись действительно попадает в файл.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from types import SimpleNamespace

import pytest
from aiogram.types import ErrorEvent

from app.handlers.errors import on_error
from app.middlewares.logging import LoggingMiddleware
from app.utils.logging import BACKUP_COUNT, MAX_BYTES, setup_logging


@pytest.fixture
def root_logger() -> logging.Logger:
    """Сохранить обработчики корневого логгера: setup_logging их пересоздаёт."""
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    try:
        yield root
    finally:
        for handler in root.handlers[:]:
            if handler not in handlers:
                handler.close()
        root.handlers[:] = handlers
        root.setLevel(level)


def file_handlers(root: logging.Logger) -> list[RotatingFileHandler]:
    return [h for h in root.handlers if isinstance(h, RotatingFileHandler)]


def test_setup_logging_configures_level_and_stream(root_logger: logging.Logger) -> None:
    setup_logging("debug")

    assert root_logger.level == logging.DEBUG
    assert len(root_logger.handlers) == 1
    assert isinstance(root_logger.handlers[0], logging.StreamHandler)


def test_setup_logging_adds_rotating_file_handler(root_logger: logging.Logger, tmp_path) -> None:
    log_file = tmp_path / "logs" / "bot.log"
    setup_logging("INFO", log_file)

    handlers = file_handlers(root_logger)
    assert len(handlers) == 1
    handler = handlers[0]
    assert handler.maxBytes == MAX_BYTES
    assert handler.backupCount == BACKUP_COUNT
    assert handler.encoding == "utf-8"
    assert log_file.parent.is_dir()


def test_setup_logging_writes_messages_to_file(root_logger: logging.Logger, tmp_path) -> None:
    log_file = tmp_path / "bot.log"
    setup_logging("INFO", log_file)

    logging.getLogger("app.test").info("проверка записи %s", 42)
    written = log_file.read_text(encoding="utf-8")

    assert "проверка записи 42" in written
    assert "app.test" in written
    assert "INFO" in written


def test_setup_logging_replaces_previous_handlers(root_logger: logging.Logger) -> None:
    stale = logging.NullHandler()
    root_logger.addHandler(stale)

    setup_logging("WARNING")

    assert stale not in root_logger.handlers
    assert root_logger.level == logging.WARNING


async def test_logging_middleware_returns_handler_result(caplog) -> None:
    middleware = LoggingMiddleware()
    event = SimpleNamespace(update_id=7)

    async def handler(received, data):
        assert received is event
        return "ok"

    with caplog.at_level(logging.INFO, logger="app.middlewares.logging"):
        result = await middleware(handler, event, {})

    assert result == "ok"
    assert "update 7 обработан" in caplog.text


async def test_logging_middleware_reraises_errors(caplog) -> None:
    middleware = LoggingMiddleware()
    event = SimpleNamespace(update_id=8)

    async def handler(received, data):
        raise RuntimeError("boom")

    with caplog.at_level(logging.INFO, logger="app.middlewares.logging"):
        with pytest.raises(RuntimeError, match="boom"):
            await middleware(handler, event, {})

    assert "update 8: ошибка обработки" in caplog.text


async def test_logging_middleware_tolerates_event_without_update_id(caplog) -> None:
    middleware = LoggingMiddleware()

    async def handler(received, data):
        return None

    with caplog.at_level(logging.INFO, logger="app.middlewares.logging"):
        assert await middleware(handler, object(), {}) is None

    assert "update - обработан" in caplog.text


async def test_on_error_logs_and_swallows_exception(caplog) -> None:
    event = ErrorEvent.model_construct(update=None, exception=RuntimeError("boom"))

    with caplog.at_level(logging.ERROR, logger="app.handlers.errors"):
        handled = await on_error(event)

    assert handled is True
    assert "update -: необработанная ошибка" in caplog.text
    assert caplog.records[-1].exc_info is not None


async def test_on_error_reports_update_id(caplog) -> None:
    update = SimpleNamespace(update_id=1234)
    event = ErrorEvent.model_construct(update=update, exception=ValueError("bad"))

    with caplog.at_level(logging.ERROR, logger="app.handlers.errors"):
        assert await on_error(event) is True

    assert "update 1234: необработанная ошибка" in caplog.text
