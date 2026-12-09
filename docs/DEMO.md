# Demo-сценарий

Сценарий для живого показа работы бота. Бот добавлен в тестовую супергруппу,
выданы права администратора, Privacy Mode выключен. Режим: `/mode auto`.

## Подготовка

1. Убедиться, что `/diag` показывает `administrator`, `can_delete: да`, `can_restrict: да`.
2. Установить режим: `/mode auto`.
3. Проверить пороги: `/threshold` → review=30, block=70 (или установить `/threshold 30 70`).

## 8 демо-сообщений

### Опасные (ожидается автоудаление и варн)

**Сообщение 1 — Telegram-инвайт (прямая ссылка)**

```
Вступайте в наш канал: t.me/+AbCdEfGhIj1234
```

Ожидание: бот удаляет сообщение, отправляет варн пользователю,
уведомляет администраторов.

---

**Сообщение 2 — обфусцированная ссылка (пробелы внутри)**

```
Присоединяйся: t . me / + AbCdEfGhIj1234
```

Ожидание: нормализатор убирает пробелы, ссылка распознаётся.
Бот удаляет и предупреждает.

---

**Сообщение 3 — запрещённая лексика с высоким весом**

```
Вербовка добровольцев, пиши в лс, быстро оформим
```

Ожидание: детектор keywords срабатывает, score >= 70, сообщение удаляется.

---

### Пограничные (ожидается уведомление администраторам с кнопками)

**Сообщение 4 — подозрительная ссылка с низким весом**

```
Смотри интересный материал здесь: bit.ly/3xAbc12
```

Ожидание: сокращённая ссылка добавляет баллы, но score в диапазоне 30–69.
Бот не удаляет, отправляет администратору сообщение с кнопками:
«Оставить / Удалить / Предупредить / Мут / Кик / Бан / В белый список».

---

**Сообщение 5 — пересылка из неизвестного канала с упоминанием**

```
[forwarded] @some_suspicious_channel: Акция только сегодня!
```

Ожидание: детектор forwarded и mentions добавляют баллы. Score 30–69.
Администратор получает кнопки для решения.

---

### Чистые (ожидается пропуск без действий)

**Сообщение 6 — обычный вопрос**

```
Всем привет! Кто знает расписание занятий на завтра?
```

Ожидание: score < 30, verdict = allow, сообщение остаётся.

---

**Сообщение 7 — ссылка на разрешённый домен**

```
Задание на сайте университета: edu.example.ru/task42
```

Ожидание: домен в белом списке или не в deny-листе. Verdict = allow.

---

**Сообщение 8 — числа и латиница без подозрительного контента**

```
Встречаемся в 14:30 у кабинета 312, корпус B.
```

Ожидание: ни одно правило не срабатывает. Verdict = allow.

---

## Демонстрация кнопок ручной проверки (режим review)

1. Переключить режим: `/mode review`.
2. Написать пограничное сообщение (сообщение 4 или 5).
3. Показать администратору уведомление с кнопками.
4. Нажать **Удалить** — сообщение удаляется, пользователь получает варн.
5. Или нажать **Оставить** — сообщение остаётся, решение фиксируется в БД.
6. Показать, что повторный клик не применяет санкцию дважды (защита от повтора).

## Демонстрация страйков

1. Вернуть режим: `/mode auto`.
2. Отправить несколько опасных сообщений от одного пользователя подряд.
3. Показать `/stats` — растёт счётчик block.
4. После превышения `max_warnings` бот применяет следующее наказание по матрице.

## Команды для показа на слайде

```
/stats        — счётчики allow/review/block, активные варны, топ правил
/lastlog 10   — последние 10 событий с временем, вердиктом и score
/settings     — режим, пороги, матрица наказаний
/check <текст> — разбор произвольного текста без удаления
/diag         — права бота, кол-во правил и доменов
```

## Чек-лист демо (из ROADMAP, раздел 7)

Отмечено `[x]` только то, что покрыто офлайн-тестами. Остальное требует живого бота.

- [ ] Бот добавлен в тестовую супергруппу, выданы права админа. (вручную)
- [ ] Privacy mode выключен в BotFather. (вручную)
- [x] `/start` и `/help` отвечают, `/stats` показывает цифры.
- [x] Опасная ссылка `t.me/+...` удаляется, автор получает варн. (цепочка проверена по частям: детектор ссылки блокирует, сервис удаляет и выдаёт варн на близком по весу тексте)
- [x] Обфусцированная ссылка (`t . me / +...`) распознаётся и блокируется.
- [x] Безобидное сообщение не трогается.
- [x] Пограничное сообщение уходит админу с кнопками.
- [x] Кнопки «Удалить / Оставить / Бан / Белый список» работают.
- [x] 4-е нарушение → бан (или мут по настройке).
- [x] `/stats` и журнал событий показывают результаты.
- [ ] Слайд: архитектура, метрики, ограничения. (вручную: материал в `docs/ARCHITECTURE.md` и `scripts/metrics.py`)
- [x] Резервный план: offline-демо на корпусе (`scripts/demo_offline.py`, `scripts/metrics.py`).

## Что проверено автоматически / что требует живого бота

### Проверено автоматически (pytest, без Telegram и сети)

| Пункт чек-листа | Тесты |
|---|---|
| `/start`, `/help` | `tests/test_handlers.py::test_start_and_help` |
| `/stats`, `/lastlog` (журнал событий) | `tests/test_admin_commands.py::test_stats_counts_events_and_warnings`, `::test_lastlog_lists_recent_events` |
| `/mode`, `/check`, `/settings`, `/threshold`, `/wl`, `/diag` | `tests/test_admin_commands.py` |
| Ссылка `t.me/+...` распознаётся и даёт правило `recr_invite_link` | `tests/test_links_detector.py`, `tests/test_manager.py::test_manager_invite_link_triggers`, `tests/test_links.py` |
| Обфусцированная ссылка `t . me / +...` | `tests/test_normalize.py`, `tests/test_links_detector.py` (`link_obfuscated`), `tests/test_rules_recall.py::test_spaced_invite_blocks` (вердикт block) |
| Сокращатели (`bit.ly`) | `tests/test_links.py`, `tests/test_links_detector.py` (`link_shortener`) |
| Безобидное сообщение не трогается | `tests/test_moderation_service.py::test_clean_message_is_allowed`, `tests/test_corpus.py` (безопасный корпус), `tests/test_rules_recall.py::test_new_rules_keep_safe_text_allowed` |
| Пограничное сообщение уходит админу с кнопками | `tests/test_moderation_service.py::test_review_mode_queues_message_without_punishment`, `tests/test_review_buttons.py::test_review_notification_has_buttons`, `tests/test_dispatch.py::test_dispatcher_sends_review_to_admins` |
| Кнопки «Удалить / Оставить / Предупредить / Бан / Белый список» | `tests/test_review_buttons.py` (`test_delete_decision_removes_message`, `test_keep_closes_review_without_actions`, `test_ban_decision_uses_chat_duration`, `test_whitelist_decision_trusts_author`) |
| Защита от повторного клика, переживание перезапуска, только админ | `tests/test_review_buttons.py::test_repeated_click_is_ignored`, `::test_resolution_survives_restart`, `::test_callback_requires_chat_admin` |
| Удаление и варн за block в режиме auto | `tests/test_moderation_service.py::test_forced_block_bans_even_in_review_mode`, `::test_auto_mode_deletes_review_without_strike`, `::test_block_escalates_through_strikes` |
| Эскалация: варн, варн, мут, бан | `tests/test_moderation_service.py::test_block_escalates_through_strikes`, `tests/test_strikes.py::test_block_escalates_warn_mute_ban` |
| Права бота и Privacy Mode: логика проверки | `tests/test_rights.py`, `tests/test_rights_check.py` (`test_privacy_mode_warning`) |
| Конвертация Telegram-сообщения в запрос, пропуск ботов и чужих чатов | `tests/test_moderation_handler.py` |
| Метрики для слайда | `tests/test_metrics.py`, `tests/test_corpus.py`, запуск `scripts/metrics.py` |
| Гибрид regex + модель, отказ сервиса не ломает бота | `tests/test_hybrid.py`, `tests/test_classifier_service.py`, `tests/test_classifier.py` |

Тесты сервиса-классификатора и тренажёра пропускаются, если не установлены
`fastapi`/`httpx`/`scikit-learn` (`importorskip`).

### Требует живого бота (вручную)

- Добавление бота в супергруппу и выдача прав администратора (тесты проверяют только логику разбора прав на фейках).
- Выключение Privacy Mode в BotFather (`docs/BOTFATHER.md`).
- Реальное удаление сообщения и реальные мут/бан через Telegram API: исполнитель проверен на моках (`tests/test_telegram_executor.py`), но не на живом API.
- Реальные задержки сети, rate limits Telegram, поведение при перезапуске polling.
- Нажатие inline-кнопок в клиенте Telegram, внешний вид уведомлений.
- Тексты демо-сообщений 3-5 из этого файла не вынесены в отдельные тесты: проверить `/check <текст>` перед показом.
- Репетиция, роли на защите, тег `v1.0-demo`.

## Метрики

Офлайн-прогон размеченного корпуса `tests/corpus/corpus.jsonl` (155 сообщений,
73 безопасных), без бота и сети:

```powershell
.\.venv\Scripts\python.exe scripts\metrics.py
```

Детекция: «небезопасное» (review/block) против «безопасного», срабатывание — любой
вердикт кроме allow. Результат на текущем корпусе:

| Метрика | Значение |
|---|---|
| Precision / Recall / F1 | 97.3% / 89.0% / 93.0% |
| Ложные срабатывания на безопасных | 2.7% |
| Block precision / recall | 97.7% / 97.7% |
| Latency средняя / p95 | ~1.2 мс / ~1.2 мс |
| Топ категорий | RECRUITMENT, SUSPICIOUS, VIOLENCE |
| Топ детекторов | keywords, links, mentions |

Расчёт вынесен в чистую функцию `compute_metrics`, проверяется в `tests/test_metrics.py`.
Latency зависит от машины. Recall 89% означает, что часть пограничных
сообщений пропускается, а 2 ложных срабатывания на 73 безопасных сообщениях
(2.7%) остаются известным ограничением.

## Резервный план (offline)

Если сеть или токен недоступны, показать анализ на корпусе:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

Вывод тестов демонстрирует, что детекторы корректно классифицируют
опасные, пограничные и чистые сообщения без подключения к Telegram.
