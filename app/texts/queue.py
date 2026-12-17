"""Тексты очереди проверки, карточки случая и экспорта (/queue, /case, /export).

Шаблоны HTML: подстановки экранирует вызывающая сторона.
"""

from __future__ import annotations

QUEUE_EMPTY = "В очереди нет сообщений, которые ждут решения."
QUEUE_TITLE = "📋 <b>Очередь проверки: {total}</b> · стр. {page}/{pages}\n"
QUEUE_LINE = "<b>№ {id}</b> · {author} · {when}\nРиск: {score}/100 · {rules}"
QUEUE_FOOTER = (
    "\nОткрыть карточку: /case и номер, например <code>/case 15</code>.\n"
    "Кнопки решения — под уведомлением о проверке."
)
QUEUE_BAD_PAGE = "Нужен номер страницы. Пример: <code>/queue 2</code>."
QUEUE_PREV = "‹ Назад"
QUEUE_NEXT = "Вперёд ›"

CASE_USAGE = "Нужен номер записи из журнала. Пример: <code>/case 15</code>."
CASE_NOT_FOUND = "Запись № {id} не найдена в журнале этого чата."
CASE_TITLE = "📄 <b>Запись № {id}</b> · {when}\n"
CASE_AUTHOR = "Автор: {author}"
CASE_VERDICT = "Оценка бота: {verdict} · Риск: {score}/100"
CASE_RULES = "💬 Причина: {rules}"
CASE_ACTION = "Действие: {action}"
CASE_STATUS = "Проверка: {status}"
CASE_TEXT = "\n<b>Сообщение</b>\n<blockquote>{text}</blockquote>"
CASE_TEXT_GONE = "Текст сообщения не сохранился или уже недоступен."
CASE_HISTORY_TITLE = "\n<b>Предупреждения и наказания</b>"
CASE_HISTORY_EMPTY = "В истории автора нет предупреждений и наказаний."
CASE_PUNISHMENT = "• {when} · {kind}{until} ({source}){reason}{revoked}"
CASE_WARNING = "• {when} · предупреждение{reason}{state}"
CASE_READ_ONLY = "Только просмотр. Решение принимает модератор."
CASE_TEXT_IN_DM = "📩 Текст сообщения отправлен вам в личку."
CASE_TEXT_NO_DM = "Текст не ушёл в личку. Напишите боту /start и повторите /case здесь."
CASE_NO_AUTHOR = "неизвестен"
CASE_HISTORY_MORE = "Ещё записей в истории: {count}"
CASE_STATUS_REVIEWED = "решение модератора записано"
CASE_STATUS_OPEN = "ждёт модератора"
CASE_STATUS_AUTO = "бот уже принял решение"

# Значения столбца «статус» в CSV. Не используются в Telegram-карточке.
STATUS_OPEN = "ждёт решения"
STATUS_AUTO = "решено автоматически"
STATUS_MANUAL = "решено вручную: {action}"

KINDS = {
    "mute": "запрет писать",
    "ban": "блокировка",
    "kick": "исключение",
    "warn": "предупреждение",
}
SOURCES = {"auto": "бот", "manual": "модератор"}
REVOKED = ", снято"
WARNING_ACTIVE = ", действует"
WARNING_INACTIVE = ", не действует"
UNTIL_FOREVER = " бессрочно"
UNTIL_DATE = " до {when}"

EXPORT_USAGE = (
    "Период выгрузки: <code>/export 7d</code> или <code>/export 2w</code>.\n"
    "Без периода — последние 7 дней. Максимум: {max_days} дн."
)
EXPORT_TOO_LONG = "Укажите период выгрузки — до {max_days} дней."
EXPORT_EMPTY = "За этот период в журнале нет записей."
EXPORT_SENT = "📩 <b>Журнал отправлен в личку.</b>"
EXPORT_NO_DM = "Журнал не ушёл в личку. Напишите боту /start и повторите /export в группе."
EXPORT_NO_USER = "Журнал отправляется только в личку. Повторите команду от своего имени."
EXPORT_CAPTION = (
    "📄 <b>Журнал модерации</b> · чат № {chat_id}\n"
    "Период в днях (округлённо): {days} · Записей: {rows}{truncated}"
)
EXPORT_TRUNCATED = "\nВ файл вошли только последние {limit} записей за этот период."
EXPORT_HEADER = ("время", "id", "автор", "вердикт", "категория", "риск", "действие", "статус")
