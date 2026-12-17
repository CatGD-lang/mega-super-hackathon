# Бенчмарк Phylax Chat Manager (`bench/`)

Стенд для воспроизводимой нагрузки: генерирует синтетическую базу и мерит
p50/p95/p99 горячих запросов дашборда. Нужен, чтобы видеть деградацию на
росте данных и сравнивать бэкенды (SQLite → PostgreSQL) на **одном сценарии**.

## Что внутри

- `bench/synthetic.py` — генератор. Пишет строки **прямыми INSERT пачками**,
  минуя репозитории (так быстрее и не тянет бизнес-логику).
  - `SyntheticConfig(chats, events_per_chat, users_per_chat, seed, days, now)`;
  - `generate_rows(cfg, batch=...)` — потоковая отдача пачек `(table, columns, rows)`;
  - `populate_sqlite(conn, cfg, *, batch=1000, progress=None)` — WAL, `synchronous=NORMAL`,
    одна транзакция на батч;
  - `populate_pg(conn, cfg, *, batch=1000, progress=None)` — то же для `asyncpg`
    (`executemany`, JSONB через `::jsonb`, имена колонок по `db/pg/schema.sql`);
  - `data_profile(cfg)` — что будет сгенерировано (для логов/отчёта).
- `bench/run.py` — замеры и CLI.
  - `timeit(fn, *, iters, warmup) -> Stats(p50,p95,p99,mean,max,n)` на `time.perf_counter`;
  - `bench_reads(conn, *, kind="sqlite"|"pg", profile="small"|"full")` —
    `list_chats`, `list_events`, `dashboard_stats`;
  - `main(argv)` — CLI с `--report json|md` и `--assert-sla`.
- `tests/test_bench_smoke.py` — быстрый smoke на временном SQLite.

## Быстрый старт

```powershell
$env:PYTHONIOENCODING="utf-8"
cd O:\main\college\projects\hackathon-prep\wt-a12
& O:\main\college\projects\hackathon-prep\bot\.venv\Scripts\python.exe -m bench.run `
    --profile smoke --backend sqlite --report md --assert-sla
```

Основные флаги:

| Флаг | Значение |
|---|---|
| `--profile` | `smoke` / `small` / `full` (см. ниже) |
| `--backend` | `sqlite` (реальные замеры) / `pg` (заготовка) |
| `--dsn` | DSN PostgreSQL для `--backend pg` |
| `--report` | `json` или `md` (по умолчанию — только консольная таблица) |
| `--rows N` | переопределить число чатов для точечной проверки |
| `--iters` / `--warmup` | число замеров / прогревочных прогонов на функцию |
| `--batch` | размер батча вставки |
| `--db` | путь к SQLite-файлу (иначе временный, создаётся заново) |
| `--assert-sla` | код выхода 1, если p95 любого замера выше SLA |

## Профили

| Профиль | Чатов | Событий | Пользователей/чат | Дней | Назначение |
|---|---:|---:|---:|---:|---|
| `smoke` | 1 000 | 100 000 | 25 | 30 | быстрая проверка на ноутбуке, < 20 c генерации |
| `small` | 10 000 | 1 000 000 | 50 | 90 | средний прогон, десятки секунд генерации |
| `full` | 100 000 | 10 000 000 | 50 | 90 | полный набор из постановки (оценка ниже) |

`events_per_chat` фиксирован (100), поэтому события = `chats × events_per_chat`.
Число пользователей/чат в профилях уменьшено относительно дефолта `500`, иначе
`full` давал бы десятки миллионов строк `seen_users` без пользы для замеров чтений.

## Распределение вердиктов

Схема событий допускает только `allow/review/block`, поэтому исход «delete»
кодируется как `block` с действием `delete`:

| Исход | Доля | verdict | action |
|---|---:|---|---|
| allow | 70% | `allow` | `none` |
| review | 20% | `review` | `review` |
| block | 8% | `block` | `delete,ban` |
| delete | 2% | `block` | `delete` |

Итог по `verdict`: `allow ≈ 70%`, `review ≈ 20%`, `block ≈ 10%`.
Правила (`rule_id` + `category`) берутся из `app/analysis/data/rules.json`,
время — равномерно по `days` с повышенным весом рабочих часов (9–18).

**Детерминизм:** один `random.Random(seed)` на весь обход. При фиксированном
`seed` счётчики строк и распределение вердиктов совпадают между запусками.

## SLA и что мы мерим

Порог p95 из постановки: `dashboard_stats < 300 мс`, `list_events < 120 мс`,
`list_chats < 200 мс` (ориентир при 100 rps на 100k чатов).

**Важно про SQLite.** Это эталон корректности, а не производительности:
`dashboard_stats` в `web.db_api` честно сканирует `events` за окно и парсит
`findings_json` в Python — на 100k событий это сотни миллисекунд и на `full`
гарантированно превысит 300 мс. В PostgreSQL этот же экран читает
`stats_daily`/`chat_counters` (см. `db/pg/schema.sql`), поэтому SLA рассчитан
на PG-бэкенд. На SQLite `--assert-sla` на профиле `smoke` по `dashboard_stats`
ожидаемо падает — это демонстрация разрыва, а не баг стенда.
Показатели `list_events`/`list_chats` на SQLite индексированы и укладываются.

## Как добавить PostgreSQL

PG-путь — заготовка в `bench/run.py::_bench_reads_pg` и рабочий
`bench/synthetic.py::populate_pg`.

1. Поднимите PG 16 и примените схему: `db/pg/schema.sql` (+ партиции событий
   создаёт `app/db/pg/migrate.py`, задача A1).
2. Убедитесь, что стоит драйвер `asyncpg` (в боте он уже есть).
3. Насыпьте данные и замерьте:

```powershell
& ...python.exe -m bench.run --profile small --backend pg `
    --dsn "postgresql://user:pass@localhost:5432/shield" --populate-pg --report md
```

`populate_pg` работает через `executemany`. Для `full` быстрее `COPY`
(`copy_records_to_table`) — замените цикл вставки в `populate_pg`, если нужно
минуты сократить до десятков секунд. Замеры PG читают `chats`/`events` напрямую;
для полноценного PG-эквивалента `web.db_api` используйте `chat_counters` и
`stats_daily` — это следующий шаг после появления PG-адаптера дашборда.

Если `--dsn` не задан или нет `asyncpg`, PG-профиль помечается `SKIP` и код
выхода 0 — стенд не падает на машинах без PostgreSQL.

## Аппаратные допущения

Замеры — однопроцессные, один поток, локальный диск, «холодный» старт процесса,
но с прогревочными прогонами. Цифры сильно зависят от SSD/CPU (особенно от
скорости `PRAGMA synchronous` и размера page cache). Оценка времени генерации
`full` (≈10M событий + ~5M пользователей ≈ 18M строк): на этой машине `smoke`
(≈143k строк) вставляется за ≈4 c, то есть `full` — ориентировочно
**8–12 минут** записи (линейно по строкам), плюс чтение/замеры.

## Известные ограничения

- `incident_texts` заполняется только в PG-режиме (`populate_pg`): после каждой
  пачки `events` тексты флаговых событий (review/block) пишутся одним
  `INSERT ... SELECT ... FROM unnest(...) JOIN events`, `event_id` резолвится по
  `(chat_id, message_id)`. Объём ограничен окном `--incident-texts-days`
  (по умолчанию 30 дней — как ретеншен `/case`); выключается `--no-incident-texts`.
  SQLite-путь тексты не пишет (SLA чтений они не меняют).
- SQLite `dashboard_stats` не показатель production-скорости (см. выше).
- Замеры одиночные, без параллельной нагрузки 100 rps — p95 latency как прокси
  пропускной способности; для честного rps нужен нагрузочный генератор (locust).
