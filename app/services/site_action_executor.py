"""Доверенный исполнитель одного действия сайта: удаление сообщения.

Это узкий «кирпич» обратного канала: сайт (или outbox) ставит задачу,
воркер берёт ровно один ``Bot``/протокол и вызывает здесь один метод
Bot API. В отличие от ``TelegramActionExecutor.execute`` (он глотает ошибки
ради конвейера модерации), здесь ошибка — сигнал durable-подтверждения:
успех возвращается явно, всё остальное пробрасывается, чтобы строка в
outbox получила ``reschedule``/``mark_dead``, а не ложный ``done``.

Сеть вызывается только здесь, в воркере. HTTP-слой сайта сюда не ходит.
"""

from __future__ import annotations

from enum import Enum
from typing import Protocol, runtime_checkable

from aiogram.exceptions import TelegramBadRequest

#: Точный текст Bot API, когда сообщения уже нет. Другие 400-е ошибки
#: (нет прав, нельзя удалить, битый id) сюда не относятся и пробрасываются.
MESSAGE_ABSENT_DESCRIPTION = "message to delete not found"
#: aiogram отдаёт ``description`` целиком; штатный префикс Bot API снимаем.
_BAD_REQUEST_PREFIX = "bad request: "


class DeleteOutcome(str, Enum):
    """Подтверждённый результат удаления."""

    DELETED = "deleted"
    ALREADY_ABSENT = "already_absent"


class SiteDeleteUnconfirmed(RuntimeError):
    """Bot API ответил неуспехом без подтверждённой причины исчезновения.

    ``False``/``None`` вместо ``True`` — это не «удалено» и не «уже нет»:
    непонятно, применилось ли действие, поэтому вызывающий обязан повторить
    или отправить строку в DLQ, а не отмечать ``done``.
    """


@runtime_checkable
class DeleteMessageBot(Protocol):
    """Минимальный контракт Bot API, нужный исполнителю.

    Подходит aiogram ``Bot``: структурная типизация позволяет в тестах
    подставить фейк без сети и без токена.
    """

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        """Удалить сообщение; ``True`` — Telegram подтвердил удаление."""
        ...


def _is_message_absent(exc: TelegramBadRequest) -> bool:
    """Точная проверка «сообщения уже нет», без размытых подстрок.

    Telegram присылает ``"Bad Request: message to delete not found"``;
    допускаем и вариант без префикса, но не любые другие 400-е.
    """
    text = exc.message.strip().casefold()
    if text.startswith(_BAD_REQUEST_PREFIX):
        text = text[len(_BAD_REQUEST_PREFIX) :]
    return text == MESSAGE_ABSENT_DESCRIPTION


async def execute_site_delete(
    bot: DeleteMessageBot, *, chat_id: int, message_id: int
) -> DeleteOutcome:
    """Удалить сообщение и вернуть подтверждённый исход.

    * ``True`` от Bot API -> :attr:`DeleteOutcome.DELETED`;
    * точное ``message to delete not found`` ->
      :attr:`DeleteOutcome.ALREADY_ABSENT` (повтор безопасен: сообщение уже
      удалено);
    * любой другой ответ/ошибка (``False``, нет прав, flood wait, сеть,
      отмена задачи) пробрасывается — durable-слой решит, повторять ли.

    Ответы Bot API не логируются, токен не читается: наружу уходит только
    исход или исходное исключение aiogram (без секретов).
    """
    try:
        result = await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramBadRequest as exc:
        if _is_message_absent(exc):
            return DeleteOutcome.ALREADY_ABSENT
        raise
    if result is True:
        return DeleteOutcome.DELETED
    raise SiteDeleteUnconfirmed(
        f"delete_message не подтвердил удаление (chat_id={chat_id}, message_id={message_id})"
    )
