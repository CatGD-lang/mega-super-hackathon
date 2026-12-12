# Handoff: SYNC-QUEUE-COMMANDS

- Для `/queue`, `/case`, `/export` и lookup исходного чата `review:*` используется `repos.queue_store`; `ContextMiddleware` уже передаёт `PgStore`/`SqliteStore` как `repos`. Не добавлять `db` в PG-контекст.
- При интеграции с `arch/SYNC-STAFF-CMD` (`ce88994`) сохранить lookup через `queue_store_for(repos).get_review_chat(event_id)` и проверку `user_access(bot, chat_id, user.id, staff_for(repos, db))` в `app/handlers/admin.py`. Команды получают `access` от `CommandGate`; для прямых вызовов используется фасет `staff`, если он есть.
- Не менять чат проверки прав на чат уведомления: кнопки могут жить в лог-канале. Неоднозначный ID считается устаревшим. Текст инцидента и CSV не отправляются в группу.
- Проверка: целевые SQLite/PG-fake тесты, `ruff check`, `ruff format --check`; live PG и push не выполнялись.
