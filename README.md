# Бот модерации Telegram

Каркас бота на **aiogram 3.x** + **aiosqlite**. Сейчас бот умеет
подключаться к Telegram, отвечать на служебные команды и запоминать
чаты. Фильтры и наказания появятся на следующем этапе.

## Что уже работает

- polling и graceful shutdown;
- SQLite со схемой и миграциями (WAL, foreign keys);
- команды `/start`, `/help`, `/ping`, `/id`, `/health`;
- событие «бота добавили в чат»: чат создаётся в БД и включается;
- «бота удалили»: чат выключается;
- логирование в консоль и `data/bot.log` с ротацией;
- `python main.py --check` — проверка конфига и БД без сети.

## Установка

Нужен Python 3.10+.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

Активировать окружение не обязательно. Все команды ниже можно
запускать через `.venv` напрямую или через `run.cmd` / `run.ps1`.

Важно: `py main.py` запускает **глобальный** Python и не видит `.venv` —
именно поэтому появляется `ModuleNotFoundError: No module named 'aiosqlite'`.

Создать локальный конфиг и вписать токен от [@BotFather](https://t.me/BotFather):

```powershell
copy config.example.py config.py
```

В `config.py`:

```python
BOT_TOKEN = "123456789:AA..."
ALLOWED_CHAT_IDS = []          # можно заполнить позже
LOG_LEVEL = "INFO"
LOG_FILE = "data/bot.log"
DATABASE_PATH = "data/bot.db"
```

`config.py` и `.env` уже в `.gitignore` — токен не попадёт в git.

Любое поле можно задать переменной окружения с тем же именем
(`BOT_TOKEN`, `ALLOWED_CHAT_IDS` через запятую, `LOG_LEVEL`,
`LOG_FILE`, `DATABASE_PATH`).

## Проверка и запуск

```powershell
.\.venv\Scripts\python.exe main.py --check   # конфиг, миграции, роутеры — без сети
.\.venv\Scripts\python.exe main.py           # запуск polling
```

Или короче:

```powershell
.\run.cmd --check
.\run.cmd
```

`run.cmd` и `run.ps1` сами подставляют `.venv\Scripts\python.exe`.
Остановка — `Ctrl+C`.

## Как протестировать в Telegram

1. Запустить `.\run.cmd` (или `.\.venv\Scripts\python.exe main.py`).
2. Написать боту в личку `/start`.
3. Добавить бота в тестовую группу и выдать **права администратора**.
4. Бот напишет `chat_id` в группу. Также его показывает `/id`.
5. Проверить `/ping` и `/health`.
6. Удалить бота из группы — в БД чат станет `enabled = 0`.

Для модерации всех сообщений бот должен быть администратором. Если
права дать нельзя, отключите privacy mode в BotFather (`/setprivacy`),
иначе бот видит только команды.

Команды работают в любом чате: фильтрации по `ALLOWED_CHAT_IDS` пока
нет, она появится вместе с модерацией.

## Структура

```text
main.py                    запуск / --check
config.py                  токен (не коммитится)
migrations/001_init.sql    схема БД
app/bot.py                 сборка Bot, Dispatcher, БД
app/handlers/              команды, membership, ошибки
app/middlewares/           логирование, контекст (БД/репозитории)
app/db/                    подключение, миграции, репозитории
app/analysis/              ядро анализа (следующий этап)
app/texts/ru.py            все тексты
tests/                     тесты без Telegram
```

## Тесты

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
```

Бот в тестах не запускается: проверяются схема, репозитории, настройки,
команды на фейковом сообщении и membership на фейковом событии.
