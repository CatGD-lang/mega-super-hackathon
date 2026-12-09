# Бот модерации Telegram

Бот-администратор на **aiogram 3.34** + **aiosqlite**. Проверяет сообщения
в супергруппе в реальном времени: анализирует текст, ссылки и пересылки,
уведомляет админов, применяет наказания по матрице чата.

## Быстрая установка (5 минут)

Нужен Python 3.10 или новее.

```powershell
# 1. Создать виртуальное окружение
python -m venv .venv

# 2. Установить зависимости
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt

# 3. Скопировать шаблон конфига и вписать токен
copy config.example.py config.py
# Открыть config.py и заполнить BOT_TOKEN

# 4. Проверить конфиг и БД (без подключения к Telegram)
.\run.cmd --check

# 5. Запустить бота
.\run.cmd
```

> `run.cmd` автоматически использует `.venv\Scripts\python.exe`.
> Команда `py main.py` запустит глобальный Python и не увидит пакеты из `.venv`.

Остановка — **Ctrl+C**.

## Переменные конфига

Все переменные задаются в `config.py` (копия `config.example.py`) или
переменными окружения с теми же именами.

| Переменная        | Обязательна | Пример                          | Описание                                             |
|-------------------|-------------|----------------------------------|------------------------------------------------------|
| `BOT_TOKEN`       | да          | `123456789:AA...`               | Токен от @BotFather                                  |
| `ALLOWED_CHAT_IDS`| нет         | `[-1001234567890]`              | ID чатов, где бот работает. Пустой список = нигде.  |
| `LOG_LEVEL`       | нет         | `INFO`                          | `DEBUG` / `INFO` / `WARNING` / `ERROR`              |
| `LOG_FILE`        | нет         | `data/bot.log`                  | Путь к файлу лога (папка создаётся автоматически)   |
| `NOTICE_TTL`      | нет         | `60`                            | Через сколько секунд удалять служебные сообщения бота (0 — не удалять) |
| `CLASSIFIER_URL`  | нет         | пусто (выключено)               | URL внешней модели (POST /classify); также `CLASSIFIER_TIMEOUT`, `CLASSIFIER_W_REGEX`, `CLASSIFIER_W_MODEL` (итоговый скор = max(regex, blend) — модель только усиливает вердикт), `CLASSIFIER_FAILURES`, `CLASSIFIER_COOLDOWN` |
| `DATABASE_PATH`   | нет         | `data/bot.db`                   | Путь к SQLite (папка создаётся автоматически)       |

Через переменные окружения: `ALLOWED_CHAT_IDS` передаётся через запятую:
```
ALLOWED_CHAT_IDS=-1001234567890,-1009876543210
```

`config.py` и `.env` находятся в `.gitignore` — токен не попадёт в git.

## Права бота в чате

Бот должен быть **администратором** супергруппы со следующими правами:

| Право                  | Зачем                                    |
|------------------------|------------------------------------------|
| Удаление сообщений     | Удалять нарушения в режиме `auto`        |
| Ограничение участников | Мут и бан нарушителей                   |

Выдать права: настройки группы → Администраторы → добавить бота.

Проверить права прямо в боте: `/diag` — покажет статус и выданные права.

Если выдать права нельзя, отключите **Privacy Mode** в BotFather
(`/setprivacy → Disable`), иначе бот видит только команды.

## Команды

### Общие

| Команда    | Описание                                        |
|------------|-------------------------------------------------|
| `/start`   | Приветствие и версия                            |
| `/help`    | Справка по командам                             |
| `/ping`    | Проверка отклика бота                           |
| `/id`      | Показать chat_id, тип чата, user_id             |
| `/health`  | Количество чатов и событий в БД                |

### Только для администраторов чата

| Команда                  | Описание                                                    |
|--------------------------|-------------------------------------------------------------|
| `/mode`                  | Показать текущий режим модерации                            |
| `/mode <off\|review\|auto>` | Переключить режим (`off` — выкл, `review` — ручная, `auto` — авто) |
| `/check <текст>`         | Показать вердикт без удаления и наказания                   |
| `/stats`                 | Статистика событий и варнов чата                            |
| `/settings`              | Все настройки чата одним сообщением                         |
| `/threshold`             | Показать пороги review/block                                |
| `/threshold <review> <block>` | Установить пороги (0 ≤ review < block ≤ 100)           |
| `/wl`                    | Показать белый список пользователей                         |
| `/wl add <user_id>`      | Добавить пользователя в белый список                        |
| `/wl remove <user_id>`   | Убрать пользователя из белого списка                        |
| `/lastlog [n]`           | Последние n событий модерации (по умолчанию 5, макс 20)     |
| `/diag`                  | Диагностика: БД, правила, домены, права бота                |

**Режимы модерации:**

- `off` — бот не модерирует.
- `review` — спорные сообщения уходят админам с кнопками (по умолчанию для нового чата).
- `auto` — бот удаляет и наказывает самостоятельно.

**Пороги:** оценка `< review` → allow; `review..block-1` → review; `≥ block` → block.
По умолчанию: review=30, block=70.

## Как протестировать в Telegram

1. Запустить `.\run.cmd`.
2. Написать боту в личку `/start`.
3. Добавить бота в тестовую группу, выдать права администратора.
4. Бот напишет `chat_id` в группу. Также его показывает `/id`.
5. Проверить `/ping`, `/health`, `/diag`.
6. Включить авторежим: `/mode auto`.
7. Проверить `/check t.me/+test` и `/stats`.
8. Удалить бота из группы — в БД чат станет `enabled = 0`.

## Архитектура

Подробно: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

```text
main.py                    точка входа: --check / polling
config.py                  токен и настройки (не коммитится)
migrations/                схема SQLite (001_init.sql, 002 - отложенные удаления)
app/
  bot.py                   сборка Bot, Dispatcher, подключение БД и сервиса
  handlers/                команды, модерация, кнопки проверки, membership
  middlewares/             логирование, антифлуд команд, контекст (БД/сервис)
  filters/                 фильтр включённых чатов и проверка ролей
  services/                решения, наказания, действия, Telegram-исполнитель
  analysis/                ядро анализа без aiogram: правила JSON, ссылки, нормализация
  db/                      подключение, миграции, репозитории
  texts/ru.py              все тексты интерфейса
classifier_service/        отдельный FastAPI-сервис: TF-IDF + LogisticRegression
trainer/                   веб-тренажёр: генератор упражнений (184), FastAPI, static HTML/JS
scripts/                   metrics.py (метрики корпуса), demo_offline.py
tests/                     офлайн-тесты (без Telegram), tests/corpus - размеченный корпус
docs/                      ARCHITECTURE, DEMO, CLASSIFIER, RULES, BOTFATHER, REFERENCE_CHATKEEPER
```

## Подпроекты

| Подпроект | Назначение | Зависимости | Запуск |
|---|---|---|---|
| `classifier_service/` | Модель для гибридного скора, `POST /classify` ([docs/CLASSIFIER.md](docs/CLASSIFIER.md)) | `classifier_service/requirements.txt` | `.\.venv\Scripts\python.exe -m uvicorn classifier_service.service:app --port 8080`, в конфиге бота `CLASSIFIER_URL=http://127.0.0.1:8080/classify` |
| `trainer/` | Упражнения «факт или фейк» на корпусе и правилах ядра | `trainer/requirements.txt` | `.\.venv\Scripts\python.exe -m uvicorn trainer.app:app` |

Бот работает и без них: без `CLASSIFIER_URL` модель выключена, тренажёр не нужен.

**Поток обработки сообщения:**
middleware (лог, антифлуд, контекст) → фильтры (чат включён, автор не бот/не в WL)
→ сбор текста + entities → нормализация → детекторы (keywords, links, forwarded,
mentions) → агрегация score → вердикт (allow/review/block) → действие (удаление,
варн, мут, бан, уведомление) → запись события в БД.

Чёрный список доменов: `app/analysis/data/links_deny.json` и папка `filters/`
(hosts-файлы, не в git). Белый список (`links_allow.json`) важнее обоих.

## Тесты и качество кода

```powershell
# Все тесты репозитория: бот, ядро, classifier_service, trainer
.\.venv\Scripts\python.exe -m pytest

# Отдельные подпроекты
.\.venv\Scripts\python.exe -m pytest tests/test_classifier_service.py tests/test_classifier_train.py tests/test_hybrid.py
.\.venv\Scripts\python.exe -m pytest tests/test_trainer_api.py tests/test_trainer_generate.py tests/test_trainer_leaks.py

# Линт
.\.venv\Scripts\python.exe -m ruff check .

# Форматирование (проверка без правки)
.\.venv\Scripts\python.exe -m ruff format --check .

# Проверка компиляции
.\.venv\Scripts\python.exe -m compileall app main.py
```

`pytest` в корне покрывает всё. Тесты API классификатора и тренажёра
пропускаются (`importorskip`), если не установлены `fastapi`, `httpx` или
`scikit-learn` (см. `requirements.txt` подпроектов).

Бот в тестах не запускается. Покрыты: нормализатор, детекторы, менеджер,
репозитории, страйки, сервис модерации, команды и кнопки на фейковых объектах.
Что проверено автоматически и что требует живого бота: [docs/DEMO.md](docs/DEMO.md).

## Бэкап

Архив закоммиченного состояния (без секретов и `data/`): `git archive --format=zip -o backups/bot-v1.0-demo.zip HEAD`.
Папка `backups/` в `.gitignore`.

## Что работает

- Polling и graceful shutdown.
- SQLite: схема, миграции (WAL, foreign keys, идемпотентность).
- Команды `/start`, `/help`, `/ping`, `/id`, `/health`, `/mode`, `/check`,
  `/stats`, `/wl`, `/settings`, `/threshold`, `/lastlog`, `/diag`.
- Модерация сообщений, подписей и редактирований.
- Удаление, варн, мут, бан и уведомления с инлайн-кнопками.
- Страйки: предупреждение → мут → бан по матрице чата.
- Дедупликация повторных сообщений с TTL-кешем.
- Событие «бота добавили в чат»: чат регистрируется и включается.
- «Бота удалили»: чат выключается.
- Логирование в консоль и `data/bot.log` с ротацией.
- `python main.py --check` — проверка конфига и БД без сети.
