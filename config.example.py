"""Шаблон локального конфига.

Скопируй в config.py и заполни:
    copy config.example.py config.py

config.py и .env добавлены в .gitignore — в репозиторий они не попадают.
"""

# Токен Telegram от @BotFather. Оставь пустым, если нужен только VK.
BOT_TOKEN: str = ""

# ID чатов/каналов, где бот работает (префикс -100... для супергрупп).
# Пустой список = бот нигде не активирован.
ALLOWED_CHAT_IDS: list[int] = []

# Уровень логирования: DEBUG / INFO / WARNING / ERROR
LOG_LEVEL: str = "INFO"

# Файл лога. Папка создаётся автоматически.
LOG_FILE: str = "data/bot.log"

# Общий файл SQLite для TG, VK и панели. Папка создаётся автоматически.
DATABASE_PATH: str = "data/bot.db"

# Через сколько секунд бот удаляет свои предупреждения и уведомления в чате.
# 0 — не удалять.
NOTICE_TTL: int = 60

# Адрес панели Phylax Chat Manager: бот присылает его в ЛС вместе с кодом подключения.
SITE_URL: str = ""  # По умолчанию http://127.0.0.1:8090/

# VK: токен сообщества и его положительный ID. Оставь токен пустым, если VK не нужен.
SHIELD_VK_TOKEN: str = ""
SHIELD_VK_GROUP_ID: int | None = None
SHIELD_VK_ENABLED: bool | None = None  # None — автоматический выбор по токену

# Самостоятельное подключение бесед через /linkchat без ручного peer ID.
SHIELD_VK_SELF_SERVICE: bool = True
# Дополнительный список бесед для ручной настройки и специальных разрешений.
SHIELD_VK_CONVERSATION_PEERS: str = ""
SHIELD_VK_COMMANDS: bool | None = None  # None — включены при SELF_SERVICE=True
SHIELD_VK_DIRECT_MESSAGES: bool | None = None  # None — включены при SELF_SERVICE=True

# Остальные настройки VK (необязательные).
SHIELD_VK_FEED_WEBHOOK_SECRET: str = ""  # отдельный секрет для сигнала веб-панели, не токен VK
SHIELD_VK_SHORTNAME: str = ""
SHIELD_VK_BRANDING_OWNER_ID: int | None = None
SHIELD_VK_CSV_UPLOAD_HOST: str = ""
SHIELD_VK_MEDIA_CDN_HOSTS: str = ""
SHIELD_VK_MODERATION_GRANTS: str = ""  # Допуски для команд в чате, не нужны для кнопок панели

# Пустые поля также можно задать одноимёнными переменными окружения.
# Если нужно явно отключить VK, даже когда задан токен: SHIELD_VK_ENABLED = False.
