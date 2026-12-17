"""Разбиение карточек /status и /me по границам записей об ограничениях."""

import html
import re
from collections.abc import Callable

TELEGRAM_MESSAGE_LIMIT = 4096


def render_punishment_pages(render: Callable[[str], str], entries: list[str]) -> list[str]:
    """Повторяет карточку с очередной порцией коротких записей без HTML."""
    # В самой карточке есть HTML и экранированное имя. Сначала убираем теги,
    # чтобы экранированные угловые скобки в имени остались частью текста.
    plain_card = html.unescape(re.sub(r"<[^>]*>", "", render("")))
    budget = TELEGRAM_MESSAGE_LIMIT - len(plain_card.encode("utf-16-le")) // 2
    pages = []
    page: list[str] = []
    size = 0
    for entry in entries:
        entry_size = len(entry.encode("utf-16-le")) // 2
        if page and size + 2 + entry_size > budget:
            pages.append(render(", ".join(page)))
            page = []
            size = 0
        size += (2 if page else 0) + entry_size
        page.append(entry)
    pages.append(render(", ".join(page)))
    return pages
