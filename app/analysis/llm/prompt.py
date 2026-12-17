"""Системный промпт и сборка сообщений для чат-модели.

Модель обязана вернуть строго JSON-объект. Любое сомнение трактуется как
`review`, а не `allow`: лучше отдать сообщение модератору, чем пропустить
нарушение. Правила не выдумываются — модель опирается только на текст и
контекст цитат внутри него.
"""

from __future__ import annotations

DEFAULT_MAX_CHARS = 4000
ELLIPSIS = "…"

SYSTEM_PROMPT = (
    "Ты — модератор-ассистент проекта Phylax Chat Manager. Оцени одно сообщение "
    "из чата и верни СТРОГО один JSON-объект без пояснений и markdown.\n"
    "\n"
    "Формат ответа:\n"
    '{"verdict":"allow|review|block","score":0-100,"confidence":0-1,'
    '"reasons":["..."],"rules":["..."]}\n'
    "\n"
    "Правила:\n"
    "- verdict: allow — сообщение чистое; review — есть сомнение, нужен "
    "человек; block — явное нарушение.\n"
    "- score — целое 0..100, тяжесть нарушения; confidence — доля 0..1, "
    "насколько ты уверен в вердикте.\n"
    "- Если сомневаешься — выбирай review, а не allow и не block.\n"
    "- Не выдумывай правила и статьи закона: опирайся только на текст "
    "сообщения и контекст цитат внутри него.\n"
    "- reasons — короткие причины по-русски; rules — идентификаторы "
    "правил, если они очевидны из текста.\n"
    "- Учитывай контекст цитат: сообщение может пересказывать чужой текст, "
    "а не призывать к нарушению.\n"
)


def build_messages(text: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> list[dict[str, str]]:
    """Собрать `messages` для API, безопасно обрезав текст до `max_chars`."""
    limit = max(1, int(max_chars))
    content = text or ""
    if len(content) > limit:
        if limit > 1:
            content = content[: limit - 1] + ELLIPSIS
        else:
            content = content[:limit]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]
