# Ввод VK: runbook эксплуатации

Runbook для этапа 5 плана `ref/VK_PLAN.md` в родительской папке workspace
(§§4, 8–11): включение, наблюдение и откат отдельного процесса VK рядом с уже
работающим Telegram-ботом и inline-панелью на **одной** SQLite. Документ описывает
только существующие механизмы
(`app/vk/**`, `scripts/run_vk.py`, `web/**`, `migrations/**`). Включение рабочего VK
остаётся отдельным решением оператора: этот runbook ничего не включает сам.

## 1. Границы

* **Один транспорт — Bots Long Poll, `v=5.199`** (`app/vk/transport/client.py:API_VERSION`).
  Callback API в коде нет: не настраивайте его в сообществе, этот модуль его не
  обслуживает. Long Poll HTTP-поток вынесен в `app/vk/transport/long_poll.py`
  (`wait=25`, ответ не больше 2 MiB, пачка не больше 1000 событий).
* **VK — отдельный процесс**, не поток TG: `scripts/run_vk.py`. TG-бот (`main.py`) и
  панель (`web.app:app`) VK-транспорт не запускают: панель лишь отдаёт VK-строки
  ленты и принимает по ним действия при отдельном гранте (§7, §10).
* **Одна SQLite на три процесса**: общий `DATABASE_PATH`, отдельной `vk.db` нет
  (`app/vk/config.py`, `.env.example`). Миграции накатывает TG-старт, VK только
  проверяет схему (`check_schema`).
* **Эффекты закрыты по умолчанию.** В штатном CLI грантов нет вообще (§7), поэтому
  «включить VK» не означает «разрешить удаление/кик/мьют/пин».
* **Откат не выключает TG** и не удаляет VK-строки и аудит (§11).

## 2. Что проверено, а что нет

| Утверждение | Чем подтверждено |
|---|---|
| Падение до/после HTTP не даёт повторного эффекта; не начатый intent возобновляется | `tests/vk_e2e/test_recovery.py` (fake VK HTTP, disposable WAL-базы) |
| Scope и поток перепроверяются на границах БД; устаревшая аренда не пишет курсор | `tests/vk_e2e/test_recovery.py`, `tests/vk_transport/**` |
| Переполненный inbox останавливает `a_check`, разбирается по peer, старый poll fencing-ится через gap | `tests/vk_e2e/test_recovery.py` |
| Review-уведомление fencing-ится доставленным ответом; connect-код ведёт ровно в свой principal | `tests/vk_e2e/test_review_portal.py` |
| Матрица событий/неподдерживаемый ingress не выдаёт scope и не претендует на удаление | `tests/vk_e2e/test_event_matrix.py` |
| TG, VK и панель одновременно на одном файле SQLite (два `group_id`, два org, конкурентные claim/lease) | `tests/vk_e2e/test_processes.py` |
| Панель: SSE, восемь запросов ленты (unpin отклонён), изоляция org, CSRF/Origin | `tests/vk_web/**` |

Не доказано и не может быть доказано тестами: реальная доставка VK, фактическая
задержка ответа на кнопку, поведение при настоящих rate limit и правах сообщества.
Пороги p95 из §9 — **проектные**, измеряются на живом канале отдельно (§8).
Живые проверки — только в отдельном сообществе и отдельной беседе со своими
данными, без тестовых эффектов в рабочих чатах.

## 3. Топология и порядок запуска

| Процесс | Команда (из корня `bot/`) | Роль |
|---|---|---|
| TG-бот | `.\run.cmd` (или `.\run.cmd --check`) | модерация TG; **накатывает миграции** `init_db` |
| TG webhook (альтернатива polling) | `python scripts/run_webhook.py` с действующей TG-конфигурацией | прежний webhook, не транспорт VK; не запускайте одновременно TG polling для того же токена |
| Панель | `.\run-site.cmd` (`uvicorn web.app:app --host 127.0.0.1 --port 8090`) | inline-панель, SSE ленты, приём действий |
| VK | `.\.venv\Scripts\python.exe scripts\run_vk.py` | Bots Long Poll, приём, лента, ответы, воркеры |

Порядок обязателен: **TG → панель → VK**.

1. TG применяет `migrations/*.sql` (в том числе `027_vk_scope`, `028_vk_ingress`,
   `029_vk_report_scope`) и держит единственного писателя схемы.
2. Панель открывает тот же файл; без готовой БД её API отвечает `503`
   (`run-site.cmd`, `web/db_api.py`).
3. VK стартует последним: `check_schema` требует уже применённые 027–029 и таблицы
   `vk_poll_cursor`, `vk_inbox`, `vk_operations`, иначе `ConfigError` и код возврата 2.

Для всех процессов явно задайте `SHIELD_STORE=sqlite` и один абсолютный
`DATABASE_PATH` на локальном диске. Относительный `DATABASE_PATH` VK и панель
(`web/db_api.py:default_db_path`) разрешают от корня `bot/`, а TG
(`app/utils/settings.py:_read_database_path`) берёт значение как есть — от текущего
каталога запуска (`run.cmd` и `run-site.cmd` сами делают `cd` в корень `bot/`).
Поэтому абсолютный путь надёжнее. Локальный `config.py` TG не должен переопределять
путь. Готовность проверяйте на ожидаемом файле, а не только по HTTP-коду панели.

## 4. Конфигурация

### 4.1 Процесс VK (`app/vk/config.py`)

`scripts/run_vk.py` не загружает `.env`: передайте настройки через окружение
процесса или сервисный менеджер. Не передавайте VK-токен TG и панели.

| Переменная | По умолчанию | Смысл и проверки |
|---|---|---|
| `SHIELD_VK_ENABLED` | `false` | Главный выключатель. `true/1/yes/on/да` и `false/0/no/off/нет`; иное — `ConfigError` (код 2) |
| `SHIELD_VK_GROUP_ID` | пусто | Положительный ID сообщества (не отрицательный peer). Только цифры, ≤ `2^63-1`. Обязателен при `ENABLED=true` |
| `SHIELD_VK_TOKEN` | пусто | Токен сообщества. Обязателен при `ENABLED=true`; пробельные символы запрещены; в `repr`/логах — `<redacted>` |
| `SHIELD_VK_FEED_WEBHOOK_SECRET` | пусто | Необязательный секрет внутреннего сигнала ленты W26 (не токен провайдера). Перевод строки запрещён |
| `DATABASE_PATH` | `data/bot.db` | Общий файл для TG, панели и VK. Относительный путь VK и панели — от корня `bot/`, TG — от текущего каталога (§3) |

`SHIELD_VK_ENABLED=false` (или пусто) с корректной конфигурацией — процесс печатает
`VK: disabled` и выходит с кодом 0 без БД и сети. Удалите неиспользуемые VK-секреты
и ID из окружения: неверное значение может отклоняться и при выключенном VK.

### 4.2 Политика рантайма (`app/vk/runner.py:RuntimePolicy.from_env`)

Читается только при `SHIELD_VK_ENABLED=true`; флаги принимают **строго** `true`/`false`
(не `1`/`on`).

| Переменная | По умолчанию | Смысл и проверки |
|---|---|---|
| `SHIELD_VK_CONVERSATION_PEERS` | пусто | Allowlist бесед: VK peer ID через запятую, ≤ 256 значений, только цифры ≤ 16 знаков, каждое `2 000 000 000 < peer < 2^52` |
| `SHIELD_VK_DIRECT_MESSAGES` | `false` | Приём личных сообщений сообщества |
| `SHIELD_VK_COMMANDS` | `false` | Разбор команд, ответы, review, локальные меры. Без него процесс только принимает и пишет ленту |
| `SHIELD_VK_SHORTNAME` | пусто | Короткое имя сообщества для ссылок: `[A-Za-z0-9_.]{1,64}` |
| `SHIELD_VK_BRANDING_OWNER_ID` | пусто | ID пользователя VK — владелец бренда: цифры ≤ 10 знаков, `< 2 000 000 000` |
| `SHIELD_VK_CSV_UPLOAD_HOST` | пусто | Точный хост загрузки CSV; нужен только для выгрузки в ЛС |
| `SHIELD_VK_MEDIA_CDN_HOSTS` | пусто | Точные имена CDN VK через запятую, ≤ 32; без них медиа-воркер не создаётся |

`SITE_URL` (по умолчанию `http://127.0.0.1:8090/`) подставляется в ссылки портала
из VK-ответов (`PortalStore`).

### 4.3 Сторона панели (`web/message_feed.py`)

| Переменная | Зачем |
|---|---|
| `SHIELD_VK_GROUP_ID` | Тот же ID сообщества: панель берёт из него `bot_id` для VK-событий ленты |
| `SHIELD_VK_FEED_WEBHOOK_SECRET` | Тот же секрет, что у VK-процесса. **Обязан отличаться** от `SHIELD_FEED_WEBHOOK_SECRET` (иначе VK-секрет обнуляется и все VK-сигналы получают `403`) |
| `SHIELD_FEED_WEBHOOK_SECRET` | Только Telegram; VK им не аутентифицируется |
| `SHIELD_WEB_METRICS_TOKEN` | Если задан — `GET /metrics` требует `Authorization: Bearer <токен>` |

Внутренний publisher W26 аутентифицирует **один** VK `bot_id` на процесс панели;
просмотр SQLite не ограничен этим ID (см. §10).

### 4.4 Общая БД

`journal_mode=WAL` в файле выставляют TG-старт (`app/db/database.py`) и пишущий путь
панели (`web/db_api.py`); `busy_timeout=5000` стоит у TG, панели и VK-хранилища
(`app/db/vk_storage/**`), а читающие запросы панели идут с `PRAGMA query_only = ON`.
Используйте WAL на локальном диске (сетевые диски не подходят) и проверяйте SQLite
busy и размер WAL под нагрузкой. Не копируйте живой `.db` обычным `Copy-Item`:
снимайте согласованный снимок через SQLite backup API (§5), в том числе не прерывая TG.

## 5. Миграции, бэкап и восстановление

### 5.1 Кто накатывает схему

* Миграции применяет только TG-старт: `main.py` → `build_app` → `init_db`
  (`app/db/database.py`). `.\run.cmd --check` тоже вызывает `build_app`, поэтому
  накатывает миграции и **не** обращается к Telegram — это штатный способ
  подготовить БД перед первым запуском VK.
* `init_db` идемпотентен: применённые версии пропускаются по `schema_migrations`.
  Для `027_vk_scope` DDL и запись версии коммитятся одной транзакцией, `foreign_keys`
  снимается только на время rebuild и возвращается в `finally`.
* VK-процесс схему **не меняет**: `check_schema` открывает файл `mode=ro` и требует
  версии `027_vk_scope`, `028_vk_ingress`, `029_vk_report_scope` плюс читаемость
  `reports.org_id` и таблиц `vk_poll_cursor`, `vk_inbox`, `vk_operations`.
  Тексты ошибок: «SQLite VK не найдена; запустите штатный мигратор заранее»,
  «Не применены миграции SQLite VK 027–029», «Не удалось подтвердить схему SQLite VK».

### 5.2 Бэкап перед включением (WAL!)

1. Снимите согласованный снимок до миграции через SQLite backup API. Другие
   процессы могут продолжать работу; не запускайте параллельно миграцию.

```powershell
New-Item -ItemType Directory -Force backups | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$snapshot = "backups/before-vk-$stamp.db"
if (Test-Path $snapshot) { throw 'Snapshot already exists' }
@'
import os, sqlite3, sys
from contextlib import closing
from pathlib import Path

source = Path(os.environ.get("DATABASE_PATH") or "data/bot.db").resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(source, uri=True)) as src:
    with closing(sqlite3.connect(sys.argv[1])) as dst:
        src.backup(dst, pages=128)
'@ | .\.venv\Scripts\python.exe - $snapshot
if ($LASTEXITCODE) { throw 'SQLite backup failed' }
```

2. Проверьте снимок (целостность, внешние ключи, версии схемы):

```powershell
@'
import sqlite3, sys
from contextlib import closing
from pathlib import Path

source = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(source, uri=True)) as db:
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("Snapshot failed integrity_check")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SystemExit("Snapshot failed foreign_key_check")
    print([row[0] for row in db.execute("SELECT version FROM schema_migrations ORDER BY version")])
'@ | .\.venv\Scripts\python.exe - $snapshot
if ($LASTEXITCODE) { throw 'SQLite snapshot check failed' }
```

Снимок до миграции содержит только версии ≤ 026; после миграции должны быть
`027_vk_scope`, `028_vk_ingress` и `029_vk_report_scope`. Проверьте восстановление
снимка в отдельный файл с новым путём до использования на рабочей системе.

Каталог `backups/` в `.gitignore`. Ограничьте доступ к файлам снимков: в них
содержатся данные панели. Не переносите WAL/SHM старого файла к снимку.

### 5.3 Безопасное восстановление

Восстановление — крайняя мера: оно теряет строки, появившиеся после снимка.
Обычный откат (§11) снимок не трогает.

1. Проверьте согласованный снимок по §5.2, затем скопируйте его **в новый файл** на
   том же локальном диске. Повторите `integrity_check`, `foreign_key_check` и сверку
   ledger на восстановленном файле. Для репетиции используйте отдельное окружение с
   новым путём, без рабочих токенов, и не переключайте работающие процессы.

```powershell
$db = if ($env:DATABASE_PATH) { $env:DATABASE_PATH } else { 'data\bot.db' }
$restore = Join-Path (Split-Path -Parent $db) "restored-$stamp.db"   # $stamp и $snapshot — из §5.2
foreach ($file in @($restore, "$restore-wal", "$restore-shm")) {
    if (Test-Path -LiteralPath $file) { throw 'Restore target already exists' }
}
Copy-Item -LiteralPath $snapshot -Destination $restore -ErrorAction Stop
```

2. Только при подтверждённой аварии БД и согласованной потере новых данных
   остановите TG, панель и VK и переключите их на **один** новый `DATABASE_PATH`
   (`$restore`), включая локальный `config.py`, если он переопределяет путь.
   Старые `.db`, WAL и SHM оставьте на месте для разбора.
3. Запустите TG (`.\run.cmd --check` — идемпотентно доведёт схему, затем `.\run.cmd`),
   потом панель; проверьте `/api/health` и `/api/ready` (200).
4. Только после этого решайте, запускать ли VK. Снимок может содержать задачи до
   вызова, который уже произошёл после снимка: не возобновляйте старые гранты и
   воркеры эффектов без сверки с VK и сохранённым аудитом. Если снимок старше схемы,
   недостающие миграции применит TG; `schema_migrations` вручную не правьте.

## 6. Ступени включения

Каждая ступень — отдельные ворота: следующую открывают только после проверки
предыдущей (§10 плана). Переменные перечислены для VK-процесса; TG и панель
продолжают работать без изменений.

| Ступень | env VK | Что работает | Что закрыто |
|---|---|---|---|
| 0. TG-only baseline | VK-переменные не заданы | TG-модерация, панель, лента TG | весь VK |
| 1. Приём и лента | `ENABLED=true`, `GROUP_ID`, `TOKEN`, `CONVERSATION_PEERS=<peer>`, `COMMANDS=false`, `DIRECT_MESSAGES=false` | Long Poll, inbox, захват ленты в разрешённой беседе | ответы, команды, review, любые эффекты |
| 2. ЛС, команды, review | `COMMANDS=true`, `DIRECT_MESSAGES=true` (+ `SHORTNAME`, `BRANDING_OWNER_ID`, `CSV_UPLOAD_HOST`, `MEDIA_CDN_HOSTS` по необходимости) | команды, меню, review-кнопки, локальные меры и записи, портал-ссылки | внешние мутации: их блокирует отсутствие грантов |
| 3. Эффекты одной беседы | тот же env + грант в коде (§7) | разрешённые этому чату действия | остальные беседы и остальные действия |
| 4. Действия панели для VK | `vk_feed_grants` в сборке приложения и совпадающий допуск воркера (§7) | очередь `feed_actions` для VK | все прочие чаты/действия; `unpin` для VK всегда закрыт |

### Ступень 0 — TG-only baseline (обязательна)

```powershell
.\run.cmd --check     # конфиг + миграции, без сети Telegram
.\run.cmd             # TG polling
.\run-site.cmd        # второй терминал: панель на 127.0.0.1:8090
```

Проверьте: `schema_migrations` содержит 027–029; TG-модерация и панель работают как
до VK; `/api/health` и `/api/ready` отвечают 200. **Без прохождения этого гейта VK не
включать** (§10: «Без прохода TG-only gate ничего не включать»).

### Ступень 1 — приём и лента (эффектов нет)

```dotenv
SHIELD_VK_ENABLED=true
SHIELD_VK_GROUP_ID=<id сообщества>
SHIELD_VK_TOKEN=<токен сообщества>
SHIELD_VK_CONVERSATION_PEERS=<peer_id беседы>
SHIELD_VK_COMMANDS=false
SHIELD_VK_DIRECT_MESSAGES=false
```

Проверка настроек без побочных эффектов: сначала `check_schema` (read-only; схема
027–029 уже нужна), затем **read-only** вызовы VK — `groups.getLongPollSettings` и
`messages.getConversationMembers` по беседам allowlist. Ключ Long Poll не
запрашивается, аренда не берётся:

```powershell
.\.venv\Scripts\python.exe scripts\run_vk.py --check
```

Ожидаемая строка: `VK: settings verified; delivery and effects not verified`.
Перед ней может быть `VK: observed chat roles (admin=… non-admin=… unknown=…);
effects unverified` — наблюдение роли **не** является грантом.

Затем рабочий запуск (в отдельном терминале; логи идут в stderr, файлового
обработчика у VK нет — при необходимости перенаправьте: `2>> data\vk.log`):

```powershell
.\.venv\Scripts\python.exe scripts\run_vk.py
```

Лента требует уже привязанную к org, активную беседу с записью в `message_feed_groups`.
Текущий VK CLI не подтверждает пригласившего и не выполняет первичную привязку:
наличие беседы в allowlist не создаёт такой допуск. Если этого состояния ещё нет,
проверяйте только приём в песочнице и не считайте ступень пройденной. В offline E2E
привязка и допуск ленты подготовлены в тестовой БД; не воспроизводите это ручной
правкой рабочей БД. Для живого пилота сначала подтвердите доверенный способ
подготовки scope. На этой ступени новые операции санкций и ответов не ожидаются.

### Ступень 2 — ЛС, команды и review

Добавьте `SHIELD_VK_COMMANDS=true` и (если нужен портал) `SHIELD_VK_DIRECT_MESSAGES=true`.
Теперь работают разбор команд, меню, review-решения и безопасные локальные записи;
внешние модерационные мутации отклоняются: `SanctionExecutor.supports_action` требует
`capabilities`, а грантов нет (§7). Проверяйте отдельно безопасные ответы и
адресную доставку: `messages.send`, служебный ACK, разрешённый upload и локальные
записи не означают, что санкции или пин разрешены.

### Ступень 3 и 4 — только кодом

Переменной окружения для грантов нет: `scripts/run_vk.py` вызывает
`run_vk(config, policy, stop, check_only=check_only)` и не передаёт
`approved_capabilities`, а `app = create_app()` не передаёт `vk_feed_grants`.
Подробности — §7. Эти ступени требуют отдельного изменения конфигурации запуска;
штатный CLI не предназначен для обхода допуска.

## 7. Допуски к эффектам: три независимых механизма

| Механизм | Где | Что разрешает | Как выдаётся |
|---|---|---|---|
| `approved_capabilities: Mapping[ChatRef, EffectCapabilities]` | параметр `run_vk()` (`app/vk/runner.py`) | действия VK-процесса в одной беседе | только вызовом `run_vk(..., approved_capabilities=...)`; штатный CLI не передаёт |
| `vk_feed_grants: Mapping[(bot_id, chat_id, org_id), Collection[str]]` | параметр `create_app()` (`web/app.py`) → `message_feed_router`/`feed_actions_router` | приём действий панели для VK-строк | только сборкой приложения с этим аргументом; `app = create_app()` не передаёт |
| `SHIELD_VK_FEED_WEBHOOK_SECRET` | env | только внутренний сигнал ленты (W26) | секрет; допуском к действиям не является |

Правила, зашитые в код:

* грант `approved` фильтруется: `chat.bot_id == group_id`, `peer_kind == "conversation"`
  и peer входит в `SHIELD_VK_CONVERSATION_PEERS`. Грант на беседу вне allowlist
  и любой грант на ЛС не действуют;
* поля `EffectCapabilities` независимы: `delete_for_all`, `kick`, `full_message_stream`,
  `verified_join_stream`, `raid_kick`, `pin` (+ `pin_org_id`), `feed_actions`
  (+ `feed_org_id`). Один выданный флаг не открывает остальные;
* наблюдения ничего не выдают: `VkChatCapabilities` жёстко фиксирует
  `full_message_stream`, `incoming_user_edits`, `delete_for_all`, `kick`, `pin`,
  `targeted_unpin` = `False` («read-only probes must never grant»);
* без гранта уже постановка возвращает `UNSUPPORTED` (`_enqueue` → `_enabled`,
  `_guard` → `supports`), а `dispatch_claim` → `verify_scope` → `DENIED` **до** вызова
  API; `FeedActionConsumer` включается только если есть хотя бы один грант с непустым
  `feed_actions` и разрешены команды. Перед включением W31 убедитесь, что оба
  допуска совпадают для точной org, беседы и действия; `202` — только `queued`;
* грант панели не выводится из роли портала, из браузера или из вебхук-секрета
  (docstring `feed_actions_router`); `_vk_action_grants` всегда вырезает `unpin` —
  реализация не подтверждает снятие пина по точному CMID, и грант это ограничение
  не обходит;
* действие по VK-строке без гранта отклоняется `403 «действие недоступно»`.

Ворота отдельные для каждого сообщества, беседы, org и действия. Сначала живая
проверка в выделенной песочнице с той же конфигурацией и ролями, затем отдельное
решение для целевого scope и согласие на эмуляцию, затем грант. Идентификаторы
scope, проверенную версию, дату, ожидаемое/наблюдаемое поведение и согласовавшего
запишите без токенов, секретов и тел сообщений. При rebind или потере прав сначала
отзовите затронутые гранты; не переносите разрешения в новую org. Если
проверка не пройдена — capability остаётся закрытой с формулировкой «не
поддерживается», а не подменяется другой операцией.

## 8. Ворота приёмки

### Нулевые эффекты

Перед включением эффектов (и перед каждым расширением грантов) прогоните
приёмочный набор — он полностью офлайн (fake VK HTTP, фиксированное время,
disposable WAL-базы, без токенов и реальных сообщений в fixtures):

```powershell
.\.venv\Scripts\python.exe scripts\vk_acceptance\check_matrix.py
.\.venv\Scripts\python.exe -m pytest -o addopts='' -q tests/vk_e2e tests/vk_transport tests/vk_storage tests/vk_bot tests/vk_web tests/test_transport_api.py tests/test_portal_moderation_permission.py
```

Браузерный `tests/vk_web/test_site_browser.py` без Playwright/Chromium
пропускается; чтобы он выполнился, задайте перед pytest
`$env:SHIELD_TEST_CHROMIUM = '<путь к chrome.exe>'` (остальным тестам это не нужно).

Ворота §9/§10, которые эти тесты подтверждают: **0 эффектов вне scope**, **0 ложных
success**, **0 дублей мутаций** в fault-сценариях. Опора — fencing аренды и claim,
CAS курсора, `operation_key`, уникальный `random_id`, терминальные статусы
(`succeeded`/`failed`/`unknown`) и аудит в `vk_operations`/`events`.

Валидатор сверяет все 421 ID с планом и pytest-коллекцией. Из чистого архива
передайте `--ref <каталог ref>`; коллекция не заменяет прогона и живых проверок.

### Живые проверки — не результат CI

- Сверьте полноту `message_new`, reply, `/!.`, собственные/чужие правки,
  кнопки на поддерживаемых клиентах, add/remove/admin-loss, вход по ссылке и
  deny/allow для ЛС. Не выводите из первого наблюдения личность пригласившего.
- Проверяйте отдельно удаление по типу/возрасту и авторству, kick/rejoin,
  mute/ro и задержку эмуляций, pin при нескольких закрепах, CDN-фото и загрузку
  CSV в собственный DM. Пин не обещает тишину; точечный unpin закрыт.
- При неподтверждённом результате оставьте действие закрытым. Поля допуска не
  включают поддержку входящих правок, если её нет в реализации.

### Пороги p95 (проектные, не гарантия VK SLA)

* p95 DB→SSE ≤ 5 с при живом канале (`GET /api/messages/stream`);
* p95 ответа на нажатие кнопки ≤ 2 с, без просроченных ответов из-за внутренней
  очереди (документированная минута на `messages.sendMessageEventAnswer`).

Это пороги для измерения на живом канале; `--check` их не измеряет и ничего о них не
доказывает. Где метрика применима к обеим платформам, замеряйте раздельно.

## 9. Наблюдение

### 9.1 Liveness (процесс жив)

У VK-процесса нет HTTP-порта: его живость — это сам процесс и удерживаемая им аренда
Long Poll. Аренда `vk_poll_cursor(group_id, epoch)` берётся на 45 с и продлевается
каждые 10 с; потеря аренды поднимает `RuntimeError("VK Long Poll lease lost")` и
завершает процесс. Штатная остановка освобождает аренду сразу (`inbox.release`),
аварийная — истекает не позднее 45 с.

| Код возврата `scripts/run_vk.py` | Когда | Реакция |
|---|---|---|
| 0 | `VK: disabled`, успешный `--check` или штатная остановка | норма |
| 1 | `settings not ready`, `another Long Poll leader is active`, ошибка запуска | разобрать причину, не перезапускать «в цикле» |
| 2 | `ConfigError` (неверные env, нет схемы 027–029) | исправить конфиг/миграции |
| 130 | необработанный `KeyboardInterrupt` | проверить lease; штатный обработчик сигнала обычно завершает с 0 |

Сообщения в логе (без секретов, курсора и тел сообщений): `VK: temporary Long Poll
failure` (retry с jitter, база 0.25→20 с), `VK: Long Poll gap; coverage incomplete`,
`VK: another Long Poll leader is active`,
`VK: settings not ready (<issue>)`, `VK: inbox handler did not finish normally
(request=<12 hex>)`, `VK: operation completion was fenced`,
`VK: temporary notice completion was fenced`, `VK: private portal delivery not
confirmed` (и аналогичные для ЛС, кейса и экспорта). Потеря аренды
(`RuntimeError("VK Long Poll lease lost")`), `VkAuthError` и прочие фатальные ошибки
не печатаются с деталями: `scripts/run_vk.py` пишет общую строку «VK: остановлен
из-за ошибки; проверьте настройки и состояние SQLite» и выходит с кодом 1.

### 9.2 Readiness (готов принимать)

`--check` проверяет **только настройки**: `VkReadiness.configured` — это
«settings only; it is not runtime/stream readiness». Он подтверждает: токен
сообщества рабочий, Bots Long Poll включён, `api_version == 5.199`, включены все
обязательные события (`message_new`, `message_reply`, `message_edit`,
`message_allow`, `message_deny`, `message_event`). Коды проблем: `api_failure`,
`temporary_failure`, `invalid_settings`, `disabled`, `version_mismatch`,
`missing_events`.

Для потока проверьте рост `vk_poll_cursor.revision`, отметки `gap_reason` (§9.4) и
сквозную доставку контрольных событий. Рост revision сам по себе не доказывает
полноту потока. `/api/ready` проверяет доступность БД и совместимость схемы панели,
`/api/health` — её HTTP-процесс, не соединение с VK.

### 9.3 Метрики

`GET /metrics` панели отдаёт только HTTP/Telegram/AI/DB-метрики
(`app/observability/metrics.py`); **VK-специфичных счётчиков там нет**. Поэтому
эксплуатационное наблюдение VK — это лог процесса плюс read-only запросы к SQLite
ниже. Если задан `SHIELD_WEB_METRICS_TOKEN`, `/metrics` требует
`Authorization: Bearer <токен>`.

Оповещать по устойчивому отклонению, а не по одиночному всплеску; labels — только
низкой кардинальности, без чатов, пользователей, токенов, фрагментов сообщений и
произвольного `error_msg`.

### 9.4 Read-only запросы (курсор не печатать)

Открывайте файл в `mode=ro`. `vk_poll_cursor.ts` — часть курсора Long Poll: его и
ключ Long Poll не выводите ни в лог, ни в отчёты. Смотрите только метаданные
точного сообщества (обозначенный параметр `:group_id` привяжите локально):

```sql
-- лидер, свежесть, разрыв покрытия
SELECT group_id, epoch, lease_expires_at, revision, generation,
       gap_reason IS NOT NULL AS has_gap, gap_revision, retained_count
FROM vk_poll_cursor WHERE group_id = :group_id;

-- глубина приёма и возраст головы очереди
SELECT status, count(*) FROM vk_inbox WHERE group_id = :group_id GROUP BY status;
SELECT count(*), min(received_at), max(received_at) FROM vk_inbox
WHERE group_id = :group_id AND status IN ('pending', 'claimed');

-- очередь эффектов
SELECT status, count(*) FROM vk_operations WHERE group_id = :group_id GROUP BY status;
SELECT status, count(*) FROM feed_actions
WHERE platform = 'vk' AND bot_id = :group_id GROUP BY status;
```

Что с чем сверять:

* `lease_expires_at IS NULL` или в прошлом при работающем процессе → лидер потерян
  (или процесс мёртв): смотрите код возврата и лог;
* `has_gap = 1` → покрытие интервала неполное. Gap не очищается успешным poll'ом,
  это отметка, а не ошибка; ретроспективно не модерируется;
* `pending`/`claimed` в `vk_inbox` растут к 5000 → backpressure: процесс перестаёт
  запрашивать `a_check` и не двигает `ts` (курсор не сбрасывать!);
* `dead` в `vk_inbox` → диагностика `malformed_update`/`processing_failed`;
* `unknown`/`failed` в `vk_operations` растут → разбирать по аудиту; `unknown`
  слепо не повторяется;
* `retained_count` близко к 250 000 → новые коммиты вернут `FULL` (backpressure):
  `maintain` чистит prune'ом по 1000 строк раз в 60 с, разберите, почему очередь не
  разбирается.

### 9.5 Гигиена секретов

Не помещайте токен, ключ Long Poll, курсор и access keys в командную строку,
диагностические URL, логи и отчёты. Не записывайте исходящие URL/тела запросов:
протокол Long Poll передаёт `key` и `ts` в HTTPS query. Передавайте токен и
вебхук-секрет через окружение процесса. `VKConfig.__repr__` печатает
`<redacted>`; `scripts/run_vk.py` при любой неожиданной ошибке пишет одну общую
строку «VK: остановлен из-за ошибки; проверьте настройки и состояние SQLite»;
`FeedPublisher` пишет на уровне debug только код ответа или факт недоставки;
`.env` в `.gitignore`.
Снимки БД (`backups/`) тоже не коммитятся.

## 10. Ограничение группового веб-паблишера

После коммита записи ленты VK-процесс посылает **внутренний сигнал** на панель:
`POST http://127.0.0.1:8090/api/internal/messages/events`, заголовок
`X-Shield-Feed-Token`, таймаут 1.5 с, без редиректов, не более 64 задач в полёте,
ответ не `204` — только debug-строка. Это не приём событий от VK и не источник
истины: панель перечитывает строку из SQLite.

Ограничения, зашитые в код:

* адрес панели **захардкожен** (`http://127.0.0.1:8090` в `app/vk/runner.py`); в
  отличие от TG, переменной вида `SHIELD_FEED_WEBHOOK_URL` для VK нет. Если панель
  слушает другой порт, сигнал не доходит. Сохранённые строки остаются доступны из
  SQLite, но мгновенная доставка SSE в этом случае не обещана;
* панель принимает VK-сигнал, только если у неё в окружении есть корректный
  `SHIELD_VK_GROUP_ID` (из него берётся `bot_id`) и `SHIELD_VK_FEED_WEBHOOK_SECRET`,
  причём этот секрет **не равен** `SHIELD_FEED_WEBHOOK_SECRET`; иначе — `403`;
* событие должно совпасть с уже закоммиченной строкой (`platform='vk'`,
  `bot_id`, `chat_id`, `org_id`, `message_id`, `edit_id`, свежесть); иначе — `204`
  без записи;
* один процесс панели принимает сигнал только от одного VK `bot_id`. Второму
  VK-процессу можно не задавать publisher-секрет: его scoped история читается той
  же панелью из общей SQLite, а SSE `refresh` предлагает перечитать данные.
  Отдельный стек не нужен для просмотра; второй независимый publisher не доказан;
* секрет — сервисный, не токен провайдера; он ничего не разрешает в эффектах (§7).

## 11. Откат и выключение

### 11.1 Ступени (TG не выключается)

| Уровень | Действие | Результат |
|---|---|---|
| 0 | ничего | эффекты и так закрыты (§7) |
| 1 | остановить VK-процесс (Ctrl+C) | приём и ответы VK прекращены; аренда освобождается сразу или истекает ≤ 45 с; TG и панель работают |
| 2 | `SHIELD_VK_COMMANDS=false` | нет ответов, команд, review; приём и лента могут остаться |
| 3 | `SHIELD_VK_ENABLED=false` | процесс печатает `VK: disabled`, код 0 |
| 4 | очистить `SHIELD_VK_CONVERSATION_PEERS`, `SHIELD_VK_DIRECT_MESSAGES=false` | scope сужен до нуля: приём есть, чатов нет |
| 5 | полное выключение VK (и VK-грантов панели, если они были) | VK-строки и аудит остаются в БД |

При утрате прав бота, эффекте вне scope, ложном success, разрыве курсора (`has_gap`)
или росте `unknown` остановите затронутый VK-процесс, запретите его автозапуск и
отзовите связанный `vk_feed_grants`, чтобы панель не принимала новые задачи. Флаги
читаются при старте, не меняют уже запущенный процесс. TG не останавливайте.
После остановки проверьте истечение аренды затронутой группы, `/api/ready` и
работу TG на той же совместимой версии; выполните безопасный `/stats` в TG.

### 11.2 Очереди и аренда при откате

При штатной остановке VK прекращает приём и claims, даёт уже работающим задачам
до 8 с, затем снимает аренду. Внешний вызов, уже принятый VK, отменить нельзя.
При аварийном завершении дождитесь истечения аренды; не пускайте второго лидера
до подтверждения. `maintain` и `claim` обрабатывают протухшие операции, только
когда воркер работает: `claimed` с истёкшей арендой
возвращается в `queued`, `running` переводится в `unknown` с `finished_at` и
аудитом, `queued`/`claimed` с истёкшим `deadline` — в `failed`. `unknown` повторно
не отправляется. `vk_inbox` (`pending`/`claimed`) prune не удаляет: после рестарта
записи разбираются FIFO по peer. Просроченный `running` в `feed_actions` уже
показывается как `unknown/unconfirmed`; запись обновляет VK-потребитель при
сверке lease. Оставшиеся `queued` не считайте выполненными и не запускайте
прежние допуски ради очистки: сначала сверка scope, прав, времени жизни и
результата. `unknown` сверяйте по точному объекту read-only; если данных нет,
не меняйте на success и не повторяйте. Ручных `UPDATE`/`DELETE` по `vk_inbox`,
`vk_operations`, `vk_poll_cursor`, `feed_actions` быть не должно.

### 11.3 Чего не делать

* не удалять VK-строки и аудит и не откатывать `schema_migrations` вручную;
* не запускать старый бинарник на новой схеме (только на снимке старой схемы с
  учётом потери новых записей либо после отдельной forward-миграции);
* не выключать TG и не трогать TG-only пути;
* не «чинить» курсор сбросом `ts`: gap — отметка неполного покрытия;
* не включать Callback API как обход и не публиковать внутренний маршрут
  `/api/internal/messages/events` через внешний прокси.

## 12. Чек-лист включения

- [ ] TG-only baseline пройден: `.\run.cmd --check`, `.\run.cmd`, `.\run-site.cmd`,
      `/api/health` и `/api/ready` = 200, TG-модерация без изменений.
- [ ] Снят согласованный бэкап (`backups/before-vk-*.db`), `integrity_check` = `ok`,
      `foreign_key_check` пуст, восстановление отрепетировано отдельно.
- [ ] В `schema_migrations` есть `027_vk_scope`, `028_vk_ingress`, `029_vk_report_scope`.
- [ ] В env VK заданы `SHIELD_VK_ENABLED=true`, `SHIELD_VK_GROUP_ID`, `SHIELD_VK_TOKEN`;
      `DATABASE_PATH` один для всех трёх процессов.
- [ ] `scripts/run_vk.py --check` → `VK: settings verified; delivery and effects not verified`.
- [ ] Ступень 1: лента наполняется, `vk_operations` не содержит мутаций, gap отсутствует.
- [ ] Ступень 2: команды/review работают, внешних модерационных мутаций нет
      (грантов нет); отдельно проверены разрешённые ответы и адресная доставка.
- [ ] Для ступеней 3–4: грант выдан кодом, отдельно для каждой беседы и каждого
      действия, после живой проверки; `unpin` для VK не обещается.
- [ ] `pytest tests/vk_e2e` и профильные наборы зелёные.
- [ ] Пороги p95 (§8) измерены на живом канале и согласованы.
- [ ] Порядок отката (§11) отрепетирован: VK выключается, TG продолжает работать.

## 13. Источники фактов

`app/vk/config.py`, `app/vk/runner.py`, `app/vk/transport/{client,capabilities,long_poll,inbox}.py`,
`app/vk/domain/effects.py`, `app/db/vk_storage/{ingress,operations}.py`,
`app/db/database.py`, `app/services/feed_delivery.py`, `scripts/run_vk.py`, `main.py`,
`web/{app,message_feed,feed_actions,db_api,runtime}.py`, `migrations/027_vk_scope.sql`,
`migrations/028_vk_ingress.sql`, `migrations/029_vk_report_scope.sql`, `.env.example`,
`run.cmd`, `run-site.cmd`, `deploy/README.md`.
