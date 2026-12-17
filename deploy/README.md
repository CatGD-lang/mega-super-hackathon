# Деплой Phylax Chat Manager и runbook cutover SQLite → PostgreSQL

Каталог `deploy/` — артефакты развёртывания. Ничего из `app/**`, `web/**`,
`db/**` здесь не дублируется: только обвязка (compose, образ, nginx, systemd)
и порядок действий при переключении хранилища.

```
deploy/
├── docker-compose.yml       # PG 16 + Redis 7 + webhook + site + worker (+ nginx в профиле edge)
├── Dockerfile.prod          # многостадийный прод-образ (non-root, HEALTHCHECK)
├── nginx.conf               # TLS, /tg/ -> webhook, лимиты, security-заголовки, gzip
├── shield-site.service      # systemd: uvicorn web.app:app
├── shield-webhook.service   # systemd: scripts/run_webhook.py
├── shield-maintenance.service # systemd oneshot: партиции events + ретеншен
├── shield-maintenance.timer   # systemd timer: ночной запуск обслуживания
└── README.md                # этот файл: runbook
```

Рядом в корне репозитория лежит `.env.example` — полный список переменных
окружения с безопасными дефолтами (`SHIELD_STORE=sqlite`, `AI_ENABLED=false`,
пустые секреты).

## 0. Что должно быть готово

| Компонент | Проверка |
| --- | --- |
| Python 3.12+ (версия в продакшн-образе — 3.12) | `python -V` |
| зависимости | `pip install -r requirements.txt -r web/requirements.txt asyncpg` |
| PostgreSQL 16 | `psql "$DSN" -c "select version()"` |
| Redis 7 (опционально) | `redis-cli -u "$SHIELD_REDIS_URL" ping` → `PONG` |
| Docker + compose (для стека) | `docker compose version` |

Секреты держим в `/etc/shield/shield.env` (systemd) или в `.env` рядом с
compose-файлом (Docker). Файл создаётся из шаблона:

```bash
cp .env.example /etc/shield/shield.env && chmod 600 /etc/shield/shield.env
# заполнить BOT_TOKEN, POSTGRES_PASSWORD, SHIELD_PG_DSN, WEBHOOK_SECRET
```

DSN выглядит так: `postgresql://shield:ПАРОЛЬ@db.internal:5432/shield`.
Пароль в открытом виде в отчётах не печатается — `check_cutover.py` и
`migrate_to_pg.py` маскируют его как `user:***@host`.

## 1. Запуск стека (Docker)

```bash
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build postgres redis
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build webhook site
# бот в режиме поллинга вместо webhook (одно из двух!):
docker compose --env-file .env -f deploy/docker-compose.yml --profile polling up -d worker
# TLS-терминация и лимиты (сертификаты в deploy/certs):
docker compose --env-file .env -f deploy/docker-compose.yml --profile edge up -d nginx
```

Проверка живости:

```bash
curl -fsS http://127.0.0.1:8090/api/health
curl -fsS http://127.0.0.1:8081/api/health
```

`postgres` слушает только `127.0.0.1`, пароль обязателен
(`${POSTGRES_PASSWORD:?...}` — без него стек не поднимется), а в
`db/pg/schema.sql` накатывается автоматически при инициализации пустого тома.
Если том уже существует — схему накатываем вручную (шаг 3).

## 2. Запуск без Docker (systemd)

```bash
sudo useradd --system --home /opt/shield --shell /usr/sbin/nologin shield
sudo install -d -o shield -g shield /opt/shield /opt/shield/data /var/log/shield /etc/shield
# код + venv
sudo -u shield git clone <repo> /opt/shield && sudo -u shield python3 -m venv /opt/shield/.venv
sudo -u shield /opt/shield/.venv/bin/pip install -r requirements.txt -r web/requirements.txt asyncpg

sudo cp deploy/shield-site.service deploy/shield-webhook.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now shield-site.service shield-webhook.service
systemctl status shield-site.service --no-pager
```

Юниты уже содержат `Restart=always`, `EnvironmentFile=/etc/shield/shield.env`,
`NoNewPrivileges=true`, `ProtectSystem=strict` (запись разрешена только в
`/opt/shield/data` и `/var/log/shield`).

## 2.1 Обслуживание партиций и ретеншен (после cutover — обязательно)

`events` партиционирована по месяцам, но `db/pg/schema.sql` создаёт только
`events_default`: без регулярного обслуживания вся история копится в
catch-all-партиции, а старые месяцы не удаляются. Обслуживание — отдельный
cron-джоб (`scripts/maintain_partitions.py`, реализация —
`app/db/pg/partitions.py`):

```bash
# посмотреть, что будет удалено, ничего не меняя
sudo -u shield /opt/shield/.venv/bin/python scripts/maintain_partitions.py --dry-run

# боевой прогон: добить месяцы (-1…+3), снести партиции старше 12 месяцев,
# почистить update_dedup / терминальный action_outbox / portal_sessions
sudo -u shield /opt/shield/.venv/bin/python scripts/maintain_partitions.py --purge
```

Скрипт печатает JSON `{"skipped": …, "created": […], "dropped": […], "purged": {…}}`
и возвращает `0`, в том числе при `skipped: true` — это значит, что лок
обслуживания занят другим прогоном (два cron-процесса не мешают друг другу).

Расписание — systemd-таймер (03:20 UTC, `Persistent=true`):

```bash
sudo cp deploy/shield-maintenance.service deploy/shield-maintenance.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now shield-maintenance.timer
systemctl list-timers shield-maintenance.timer --no-pager
journalctl -u shield-maintenance.service -n 20 --no-pager   # JSON-отчёт прошлого прогона
```

Параметры хранения (месяцы, TTL) задаются аргументами: `--months-back`,
`--months-ahead`, `--keep-months`; `--dry-run` отключает удаление и чистку,
создание недостающих партиций остаётся идемпотентным. `chat_counters` и
`stats_daily` — агрегаты «за всё время», удаление старых партиций `events` их
не трогает.

## 3. Cutover: порядок действий (не переставлять)

Главное правило: **сначала схема и данные, потом переключение env**. Пока
`SHIELD_STORE` не равен `pg`, приложение продолжает работать на SQLite — это и
есть точка отката.

### Шаг 1. Заморозить запись и снять бэкап демо-БД

```bash
# бот/webhook/site остановлены или в maintenance-режиме
docker compose -f deploy/docker-compose.yml stop webhook site worker
cp data/bot.db "data/bot.db.backup-$(date +%Y%m%d-%H%M%S)"
```

### Шаг 2. Накатить схему PG (идемпотентно)

```bash
export DSN="postgresql://shield:ПАРОЛЬ@db.internal:5432/shield"
psql "$DSN" -v ON_ERROR_STOP=1 -f db/pg/schema.sql
psql "$DSN" -c "\dt" | head -n 40      # ожидаем >= 28 таблиц
```

### Шаг 3. Пробный прогон миграции (ничего не пишет)

```bash
python scripts/migrate_to_pg.py --sqlite data/bot.db --dsn "$DSN" --dry-run
```

Смотрим план по таблицам: число строк в источнике не должно быть нулевым для
`chats`/`events`, если демо-данные нужны в проде.

### Шаг 4. Боевой перенос + верификация

```bash
python scripts/migrate_to_pg.py --sqlite data/bot.db --dsn "$DSN" --apply-schema --verify
```

* перенос идемпотентный (keyset-чанки + `ON CONFLICT DO NOTHING`), повторный
  запуск безопасен;
* `--verify` сверяет count и sha256-контрольные суммы по каждой таблице;
* `--truncate` использовать **только** при осознанном пересоздании приёмника:
  он делает `TRUNCATE ... RESTART IDENTITY CASCADE`.

### Шаг 5. Preflight-проверка (обязательный шаг перед переключением)

```bash
python scripts/check_cutover.py                     # полный отчёт, код 0 = можно
python scripts/check_cutover.py --json              # то же машинно (для CI)
python scripts/check_cutover.py --skip-db            # без подключения к PG
python scripts/check_cutover.py --dsn "$DSN" --sqlite data/bot.db
```

Формат строки отчёта стабилен: `"{status:<4} {check:<20} {detail}"`, статусы
`ok` / `warn` / `fail` / `skip`. Что проверяется:

| Чек | Что значит `fail` |
| --- | --- |
| `env.store` | — (неизвестное значение = `warn`, падение на sqlite) |
| `env.dsn` | `SHIELD_STORE=pg` без `SHIELD_PG_DSN` |
| `env.redis` | URL Redis без схемы `redis://` (или `rediss://`) |
| `ai.config` | — (`warn`: LLM включён без base_url/модели/бюджета) |
| `dsn.parse` | DSN не разбирается, пустой `dbname` |
| `dsn.host` | — (`warn`: `localhost`/`127.0.0.1` — похоже на не-прод) |
| `data.source` | — (`warn`: файл SQLite не найден или пуст) |
| `db.schema` | таблиц < 28, нет подключения, `events` не партиционирована |
| `db.partitions` | `events` не в `pg_partitioned_table` |
| `db.key_tables` | нет `chat_counters` / `stats_daily` / `action_outbox` / `events` |

Последняя строка отчёта: `ИТОГ: можно переключать` либо
`ИТОГ: есть блокеры (N)`. Код возврата: `0` — блокеров нет, `1` — есть.

### Шаг 6. Переключение окружения

`/etc/shield/shield.env` (или `.env` compose):

```dotenv
SHIELD_STORE=pg
SHIELD_PG_DSN=postgresql://shield:ПАРОЛЬ@db.internal:5432/shield
SHIELD_REDIS_URL=redis://redis:6379/0      # опционально
```

Применяем:

```bash
sudo systemctl restart shield-site.service shield-webhook.service
# либо
docker compose --env-file .env -f deploy/docker-compose.yml up -d webhook site
```

### Шаг 7. Smoke-тест после переключения

```bash
curl -fsS http://127.0.0.1:8090/api/health
curl -fsS http://127.0.0.1:8090/api/dashboard | head -c 200
psql "$DSN" -c "select count(*) from events;"
journalctl -u shield-webhook.service -n 50 --no-pager
```

Признаки успеха: `/api/health` отвечает `200`, в логах нет
`SHIELD_STORE=pg requires SHIELD_PG_DSN`, в `events` появляются новые строки
после первой модерации.

### Шаг 8. Откат (30 секунд)

Откат — это снятие переключателя, данные SQLite не удалялись:

```dotenv
SHIELD_STORE=sqlite        # либо вообще убрать переменную: дефолт = sqlite
DATABASE_PATH=data/bot.db
```

```bash
sudo systemctl restart shield-site.service shield-webhook.service
```

Повторная попытка cutover — с шага 3: миграция идемпотентна, `check_cutover.py`
перезапускается без изменений.

## 4. Типовые проблемы

| Симптом | Причина | Что делать |
| --- | --- | --- |
| `fail env.dsn  SHIELD_STORE=pg без SHIELD_PG_DSN` | забыли DSN | заполнить `SHIELD_PG_DSN` |
| `fail db.schema  таблиц 0` | схема не накатана / не та БД в DSN | шаг 2, проверить `dbname` |
| `fail db.partitions` | `events` создана не из `db/pg/schema.sql` | пересоздать из схемы репозитория |
| `warn dsn.host  host=localhost` | DSN указывает на локальную БД | взять прод-DSN |
| `fail env.redis  URL без схемы redis://` | указали `host:port` вместо URL | `redis://host:6379/0` |
| `ModuleNotFoundError: asyncpg` | зависимость не установлена | `pip install asyncpg==0.32.0` |
| `scripts/run_webhook.py: not found` | лаунчер webhook ещё не добавлен в репозиторий | см. «Что нужно от оркестратора» в отчёте H1 |

## 5. Чек-лист перед переключением (коротко)

1. `psql "$DSN" -f db/pg/schema.sql` — схема накатана.
2. `python scripts/migrate_to_pg.py --dry-run` — план сходится.
3. `python scripts/migrate_to_pg.py --verify` — данные перенесены и сверены.
4. `python scripts/check_cutover.py` — `ИТОГ: можно переключать`, код `0`.
5. `SHIELD_STORE=pg` + `SHIELD_PG_DSN` в env, рестарт сервисов.
6. Smoke: `/api/health`, `/api/dashboard`, `select count(*) from events`.
7. `systemctl enable --now shield-maintenance.timer` — иначе история копится в
   `events_default`, партиции не создаются, ретеншен не работает (§2.1).
8. Откат всегда доступен: убрать `SHIELD_STORE` (дефолт `sqlite`) и перезапустить.
