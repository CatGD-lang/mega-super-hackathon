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

# Файл лога. Папка создаётся автоматически.
LOG_FILE: str = "data/bot.log"

# Файл SQLite. Папка создаётся автоматически.
DATABASE_PATH: str = "data/bot.db"

# Через сколько секунд бот удаляет свои предупреждения и уведомления в чате.
# 0 — не удалять.
NOTICE_TTL: int = 60

# Адрес панели «Щит-Контур»: бот присылает его в ЛС вместе с кодом подключения.
SITE_URL: str = "http://127.0.0.1:8090/"

# Любое из полей можно не заполнять и задать переменной окружения:
# BOT_TOKEN, ALLOWED_CHAT_IDS (через запятую), LOG_LEVEL, LOG_FILE,
# DATABASE_PATH, NOTICE_TTL, SITE_URL.
