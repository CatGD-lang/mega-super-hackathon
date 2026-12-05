# Референс: ChatKeeperBot (изучено 2026-12-04)

Источники:
- https://docs.tg.chatkeeper.app/ru/instruction/commands.html
- https://docs.tg.chatkeeper.app/ru/instruction/auto-moderation.html
- https://docs.tg.chatkeeper.app/ru/instruction/manual-moderation.html
- https://docs.tg.chatkeeper.app/ru/instruction/triggers.html
- https://docs.tg.chatkeeper.app/ru/instruction/journal.html

Использовались только для изучения. Код/тексты не копируются.

## 1. Что подтвердилось в нашей архитектуре

- Фильтры — независимые модули с общими настройками (вкл/выкл, порог,
  наказание, белый список). Это ровно наш `Detector` + `analysis/manager`.
- Наказания эскалируются: варн → мут → бан, с настраиваемым лимитом варнов.
- Ссылки — отдельный класс фильтров: обычные, Telegram-ссылки (инвайты,
  упоминания, репосты, ссылки на сообщения), email, IP. У Telegram-фильтра
  отдельный белый список каналов с точным совпадением.
- Журнал событий и диагностика («почему фильтр не сработал») — обязательная
  часть UX, а не приятный бонус.
- Защита от редактирования: пользователь может отправить безобидное фото,
  а потом заменить его запрещённым контентом.

## 2. Что берём в MVP

| # | Идея | Как у ChatKeeper | Что делаем у нас | Куда |
|---|------|------------------|------------------|------|
| 1 | Матрица наказаний | не наказывать / kick / mute / ban | enum `Punishment` в конфиге фильтра, а не «всегда delete» | `services/strikes.py`, `actions.py` |
| 2 | Варны с TTL и лимитом | N варнов → бан, срок хранения варна | `warnings.expires_at`, `max_warnings`, срок бана на чат | БД, `strikes.py` |
| 3 | Шаблоны текстов | `%username%`, `%bantime%`, `%total_warning_count%` | те же плейсхолдеры в `texts/ru.py` | `texts/`, `actions.py` |
| 4 | Модификаторы условий | не учитывать регистр/символы/emoji, инверсия, строгий/нестрогий режим | опции детектора: `ignore_case`, `ignore_symbols`, `ignore_emoji`, `invert`, `strict` | `analysis/normalize.py`, `detectors/keywords.py` |
| 5 | Подтипы ссылок | отдельно любые ссылки, Telegram, email, IP | `LinkKind`: invite / mention / message_link / repost / url / email / ip | `detectors/links_detector.py` |
| 6 | Точный белый список каналов | `@name` ≠ `@name2`, отдельно для репостов и ссылок | точное сравнение username, allowlist домены + каналы | `data/links_allow.json` |
| 7 | Защита от редактирования | удалять edited media, «грейс» N минут / N сообщений | повторный анализ `edited_message`, политика `edit_policy` | `handlers/moderation.py`, `services/moderation.py` |
| 8 | Анти-спам предупреждений | не слать варны подряд, интервал, авто-удаление своих сообщений | cooldown на уведомления + `auto_delete_after` | `actions.py` |
| 9 | Первое сообщение под фильтр | отдельное действие для «первого сообщения» | policy `first_message_action` | `services/moderation.py` |
| 10 | Журнал | отдельный канал, `/setlog`, `/lastlog` | `log_channel_id` на чат + таблица `events` + команда | БД, `handlers/admin.py` |
| 11 | Диагностика | `/test` удаляет сообщение и шлёт диагностику в ЛС | `/check` (реплай) → вердикт, score, все findings и сработавшие правила | `analysis/manager.explain()` |
| 12 | Импорт/экспорт правил | JSON-экспорт триггеров между чатами | JSON-файл правил `rules.json`, импорт в другой чат/репозиторий | `analysis/data/`, `registry.py` |
| 13 | Иммунитет | белый список пользователей, админы не фильтруются | whitelist + admin-check до анализа (уже в плане) | `filters/roles.py` |

## 3. Что берём после MVP (если останется время)

- **Триггеры как rules-engine**: сигнал → группы условий (И внутри, ИЛИ между)
  → группы действий (И внутри, ИЛИ/шанс между), кулдаун на пользователя/чат,
  задержка, цепочки. У нас это будет не UI, а JSON-правила:
  `{signal, when, score, action, cooldown, chance}`.
- **Face-контроль**: длина ника, CJK/RTL, смешанные алфавиты, мут на входе.
  Ложится как `detectors/profile.py` + `ChatMemberUpdated`.
- **Временные окна фильтров** (работать с 23:00 до 07:00).
- **Лимиты контента** (N стикеров/фото в час) — только если успеем.
- **Чистка**: `/purge_user` за 48 ч, `/purge`, `/dm` — полезно при рейде.
- **Экспорт/импорт настроек чата** целиком.
- **`/un`** — иммунитет пользователю на 5 минут (для проверки/отладки).

## 4. Что сознательно НЕ берём

Медиа-фильтры на 9 типов, репутация/XP/очки/ранги, экономика и ириски,
кабинет и сетки чатов, формы/опросы, розыгрыши, каталог, бизнес-бот,
инлайн-режим, приветствия/автоответы, платные тарифы, визуальный
конструктор триггеров. Это не про нашу задачу и съест время.

## 5. Правки в модели данных

- `chats`: `mode`, `threshold`, `max_warnings`, `mute_duration`,
  `ban_duration`, `log_channel_id`, `first_message_action`, `edit_policy`.
- `chat_filters(chat_id, detector, enabled, weight, threshold, options_json)` —
  настройки каждого фильтра на чат (было просто `settings`).
- `warnings(chat_id, user_id, reason, created_at, expires_at)` вместо
  безликих `strikes`; счётчик считаем по неистёкшим.
- `events`: `verdict`, `score`, `findings_json`, `action`, `rule_id`,
  `message_id`, `created_at` — для журнала и `/stats`.
- Индекс `events(chat_id, created_at)` и `warnings(chat_id, user_id)`.

## 6. Правки в плане (этапы)

- Этап 2: новая схема (`chat_filters`, `warnings.expires_at`, `log_channel_id`).
- Этап 3: опции детекторов, подтипы ссылок, `explain()`, `profile.py` (опц.).
- Этап 4: матрица наказаний, TTL варнов, cooldown уведомлений, политика
  редактирования и первого сообщения, авто-удаление сообщений бота.
- Этап 5: `/check`, `/wl`, `/lastlog`, `/diag`, кнопка «не наказывать».
- Этап 6: тесты на модификаторы, TTL варнов, edit-policy, cooldown.
- Этап 7: демо строится вокруг `/check` (объяснимость) и журнала.

## 7. Вывод для тем №2 и №3

Rules-engine и `explain()` — это готовый интерфейс для модели из темы №2:
модель возвращает `Finding`-и, агрегатор не меняется. Корпус и JSON-правила
переиспользуются в тренажёре темы №3 как «эталонные» ответы.
