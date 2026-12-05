# Бот модерации Telegram

Каркас бота на **aiogram 3.x** + **aiosqlite**. Бот модерирует группы:
проверяет текст, ссылки и пересылки, уведомляет админов и применяет
наказания по матрице чата.

## Что уже работает

- polling и graceful shutdown;
- SQLite со схемой и миграциями (WAL, foreign keys);
- команды `/start`, `/help`, `/ping`, `/id`, `/health`;
- админ-команды `/mode`, `/check`, `/stats`, `/wl`, `/settings`,
  `/threshold`, `/lastlog`, `/diag`;
- чёрный список доменов: `links_deny.json` + локальные host-файлы из `filters/`;
- модерация сообщений, подписей и редактирований;
- удаление, варн, мут, бан и уведомления админам;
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
ALLOWED_CHAT_IDS = []  # можно заполнить позже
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
6. Включить авторежим: `/mode auto` (только для админов чата).
7. Проверить `/check <текст>` и `/stats`.
8. Удалить бота из группы — в БД чат станет `enabled = 0`.

Для модерации всех сообщений бот должен быть администратором. Если
права дать нельзя, отключите privacy mode в BotFather (`/setprivacy`),
иначе бот видит только команды.

Модерация работает только в группах и супергруппах, куда бота добавили
(чат попадает в БД при добавлении). `ALLOWED_CHAT_IDS` при необходимости
сужает этот список. Новый чат стартует в режиме `review`: спорные
сообщения уходят админам с кнопками «Оставить / Удалить / Предупредить /
Мут / Кик / Бан / В белый список», бот сам не удаляет и не наказывает.
Решение можно принять и после перезапуска бота: событие хранится в БД,
а повторный клик по кнопке не применяет санкцию дважды.
В режиме `auto` бот удаляет и наказывает по матрице сам.

## Структура

```text
main.py                    запуск / --check
config.py                  токен (не коммитится)
migrations/001_init.sql    схема БД
app/bot.py                 сборка Bot, Dispatcher, БД и сервиса модерации
app/handlers/              команды, модерация, кнопки проверки, membership
app/filters/               фильтр поддерживаемых чатов и роли
app/keyboards/             инлайн-клавиатура ручной проверки (без aiogram)
app/middlewares/           логирование, антифлуд команд, контекст (БД/сервис)
app/db/                    подключение, миграции, репозитории
app/analysis/              ядро анализа: правила, ссылки, пересылки
app/services/              решения, наказания, действия, Telegram-исполнитель
app/texts/ru.py            все тексты
filters/                   локальные host-файлы (не коммитятся)
tests/                     тесты без Telegram
```

Чёрный список доменов собирается из `app/analysis/data/links_deny.json`
и, если папка есть локально, из `filters/`:

```text
filters/extensions/porn/*/hosts        hosts-формат: 0.0.0.0 domain
filters/extensions/gambling/*/hosts    hosts-формат: 0.0.0.0 domain
filters/extensions/fakenews/hosts      hosts-формат: 0.0.0.0 domain
filters/blocked-sites.txt              URL или голый домен в строке
```

Белый список `links_allow.json` важнее обоих. Папка `filters/` в `.gitignore`:
это генерируемые списки на десятки тысяч доменов, их не нужно тащить в git.

## Тесты

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
```

Бот в тестах не запускается: проверяются схема, репозитории, настройки,
команды на фейковом сообщении, кнопки ручной проверки и membership на
фейковом событии.
