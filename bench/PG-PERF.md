# EXPLAIN-аудит горячих запросов PostgreSQL

Отчёт по `bench/pg_explain.py`: планы `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`
для запросов дашборда и журнала, поиск `Seq Scan` по крупным таблицам и замер
«до/после» предложенных индексов. Схема (`db/pg/schema.sql`) не менялась —
индексы создавались только на время замера флагом `--apply-suggested-indexes`.

## Стенд

- PostgreSQL 16.16, база `shield_r3`, DSN из `SHIELD_PG_DSN`;
- данные: `bench/synthetic.py`, 40 чатов × 500 событий = **20 000 событий**,
  40 участников на чат (**1 600** строк `seen_users`), глубина 60 суток;
- месячные партиции `events_2026_10..12` (+ пустой `events_default`), 4 организации;
- предагрегаты `chat_counters` и `stats_daily` заполнены, `ANALYZE` выполнен;
- страница выборок `--rows 100`, окно журнала `--window-days 7`,
  порог «крупной таблицы» `--seqscan-min-rows 1000`.

Воспроизведение:

```powershell
$env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_r3"

# «до»: индексы из SUGGESTED_INDEXES отсутствуют, гейт краснеет
python -m bench.pg_explain --populate-events 20000 --populate-chats 40 `
    --populate-users-per-chat 40 --populate-days 60 --drop-suggested-indexes `
    --report md --fail-on-seqscan

# «после»: те же данные, индексы созданы
python -m bench.pg_explain --apply-suggested-indexes --report md --fail-on-seqscan
```

## Результаты «до/после»

Время — `Execution Time` плана, мс (один прогон; на 20 тыс. строк это единицы
миллисекунд, важна форма плана, а не абсолютное значение).

| Запрос | Верхний узел (до) | Индексы (до) | Партиций | мс до | мс после | Что изменилось |
|---|---|---|---:|---:|---:|---|
| `list_chats` | Limit | `chats_pkey`, индексы `events_*_chat_id_*`, `idx_warnings_active`, `seen_users_pkey` | 6 | 0.25 | 0.40 | счётчики заполнены — fallback-`COUNT(*)` не выполняется |
| `list_events_org` | Limit | `events_2026_12_org_id_created_at_idx`, `events_default_*` | 2 | 0.65 | 0.50 | pruning: читаются только партиции окна |
| `list_events_chat` | Limit | `events_2026_12_chat_id_created_at_idx` | 2 | 0.41 | 0.38 | keyset по `(chat_id, created_at)` |
| `quarantine_page` | Limit | `events_*_org_id_created_at_idx` | 6 | 0.83 | 0.72 | после: частичный `idx_events_org_review_open` |
| `dashboard_daily` | Aggregate | `idx_stats_daily_org_day` | 0 | 0.26 | 0.35 | роллап, история не читается |
| `dashboard_categories` | Append | `events_2026_12_org_id_created_at_idx` | 2 | 0.51 | 0.50 | окно 7 дней + pruning |
| `counters_read` | Sort | — (10 строк) | 0 | 0.04 | 0.05 | таблица мала, скан допустим |
| `rules_top` | Limit | `events_*_org_id_created_at_idx` | 6 | 1.57 | 1.43 | после: `idx_events_org_rule` (без сортировки) |
| **`users_page`** | **Limit** | `idx_warnings_active`, `idx_punishments_active` | 0 | **1.34** | **1.41** | **было: `Seq Scan` + Sort по `seen_users` (1600 стр.); стало: `Index Scan` по `idx_seen_users_last_seen`** |
| `chat_events_total` | Aggregate | `events_2026_12_chat_id_created_at_idx` | 2 | 0.09 | 0.24 | fallback-счётчик |
| `quarantine_open` | Aggregate | `events_*` | 6 | 2.60 | 0.67 | fallback-`COUNT(*)`, `Seq Scan` ожидаем и разрешён |

Итог гейта: «до» — `EXIT=1` (1 запрос с `Seq Scan`), «после» — `EXIT=0`
(`Seq Scan по крупным таблицам не найден`).

## Найденные Seq Scan

| Запрос | Таблица | Строк | Причина | Решение |
|---|---|---:|---|---|
| `users_page` (`list_users`) | `seen_users` | 1 600 | в схеме нет индекса под `ORDER BY last_seen DESC, chat_id DESC, user_id DESC`; планировщик читает всю таблицу и сортирует | `idx_seen_users_last_seen` |

`quarantine_open` (`COUNT(*)` по истории организации) тоже может идти
`Seq Scan`, но это осознанный fallback без покрывающего индекса: в отчёте он
помечен `allow_seq_scan` и гейт не роняет.

## Предлагаемые индексы

Готовый сниппет (`python -m bench.pg_explain --print-indexes`); в `schema.sql`
не внесён — решение за оркестратором:

```sql
CREATE INDEX IF NOT EXISTS idx_seen_users_last_seen
    ON seen_users (last_seen DESC, chat_id DESC, user_id DESC);

CREATE INDEX IF NOT EXISTS idx_events_org_review_open
    ON events (org_id, created_at DESC, id DESC)
    WHERE verdict = 'review' AND action NOT LIKE 'manual:%';

CREATE INDEX IF NOT EXISTS idx_events_org_rule
    ON events (org_id, rule_id) WHERE rule_id IS NOT NULL;
```

- `idx_seen_users_last_seen` — убирает `Seq Scan`+Sort на странице участников
  (ключевая находка);
- `idx_events_org_review_open` — очередь ручной проверки читает только открытые
  инциденты организации (вместо индекса организации + фильтра);
- `idx_events_org_rule` — `GROUP BY rule_id` без чтения и сортировки всех
  событий организации.

## Тест

```powershell
$env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_r3"
python -m pytest tests/test_pg_explain.py -q -p no:warnings
```

Без DSN файл скипается; с DSN — 13 passed. Набор для теста маленький
(12 чатов × 120 событий), готовится один раз и переиспользуется по маркеру в
`settings` (`bench.pg_explain.dataset`), поэтому повторный прогон занимает
секунды.

## Ограничения

- Замеры одиночные, без прогрева и повторов: на 20 тыс. строк разница во
  времени в пределах шума, поэтому выводы делаются по форме плана.
- Синтетика однородна (одинаковые чаты/правила), распределение `org_id`
  детерминированное — на боевых данных селективность может отличаться.
- `quarantine_page` и `quarantine_open` не ограничены окном по времени
  (открытый карантин — за всё время), поэтому читают все непустые партиции.
- Индексы из `SUGGESTED_INDEXES` создаются только флагом
  `--apply-suggested-indexes`; `--drop-suggested-indexes` возвращает схему в
  исходное состояние.
