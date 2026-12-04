"""Шаблон локального конфига.

Скопируй в config.py и заполни:
    copy config.example.py config.py

config.py и .env добавлены в .gitignore — в репозиторий они не попадают.
"""

# Токен бота от @BotFather. Обязателен.
BOT_TOKEN: str = ""

# ID чатов/каналов, где бот работает (префикс -100... для супергрупп).
# Пустой список = бот нигде не активирован.
ALLOWED_CHAT_IDS: list[int] = []

# Уровень логирования: DEBUG / INFO / WARNING / ERROR
LOG_LEVEL: str = "INFO"
