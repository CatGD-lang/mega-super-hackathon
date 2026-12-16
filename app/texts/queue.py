"""Тексты очереди проверки, карточки случая и экспорта (/queue, /case, /export).

Шаблоны HTML: подстановки экранирует вызывающая сторона.
"""

from __future__ import annotations

QUEUE_EMPTY = "Открытых случаев пока нет."
QUEUE_TITLE = "⚠️ <b>На проверке: {total}</b> (стр. {page}/{pages})\n"
QUEUE_LINE = "▫️ #{id} | {when} | {author} | балл {score} | {rules}"
QUEUE_FOOTER = "💬 Подробности: <code>/case &lt;id&gt;</code>. Решение — кнопками под уведомлением."
QUEUE_BAD_PAGE = "💬 Укажите номер страницы. Пример: <code>/queue 2</code>."
QUEUE_PREV = "‹ Назад"
QUEUE_NEXT = "Вперёд ›"

CASE_USAGE = "💬 Укажите номер события. Пример: <code>/case 15</code>."
CASE_NOT_FOUND = "Событие #{id} в этом чате не найдено."
CASE_TITLE = "<b>Случай #{id}</b> | {when}\n"
CASE_AUTHOR = "Автор: {author}"
CASE_VERDICT = "Вердикт: {verdict}, балл {score}"
CASE_RULES = "Правила: {rules}"
CASE_ACTION = "Действие бота: {action}"
CASE_STATUS = "Статус: {status}"
CASE_TEXT = "Текст:\n<blockquote>{text}</blockquote>"
CASE_TEXT_GONE = "Текст: не хранится (чистое сообщение или срок хранения истёк)."
CASE_HISTORY_TITLE = "История автора:"
CASE_HISTORY_EMPTY = "История автора: наказаний и предупреждений нет."
CASE_PUNISHMENT = "▫️ {when} | {kind}{until} ({source}){reason}{revoked}"
CASE_WARNING = "▫️ {when} | предупреждение{reason}{state}"
CASE_READ_ONLY = "Только чтение: решения принимают модераторы."
CASE_TEXT_IN_DM = "Текст нарушения отправлен в личные сообщения. В чате он не публикуется."
CASE_TEXT_NO_DM = "💬 Чтобы получить текст, напишите боту /start в личке и повторите команду."
CASE_NO_AUTHOR = "неизвестен"

STATUS_OPEN = "ждёт решения"
STATUS_AUTO = "решено автоматически"
STATUS_MANUAL = "решено вручную: {action}"

VERDICTS = {"allow": "чисто", "review": "на проверку", "block": "блокировка"}
KINDS = {"mute": "мут", "ban": "бан", "kick": "кик", "warn": "варн"}
SOURCES = {"auto": "авто", "manual": "вручную"}
REVOKED = ", снято"
WARNING_ACTIVE = ", действует"
WARNING_INACTIVE = ", не действует"
UNTIL_FOREVER = " бессрочно"
UNTIL_DATE = " до {when}"

EXPORT_USAGE = (
    "💬 Укажите период: <code>/export 7d</code> или <code>/export 2w</code>.\n"
    "По умолчанию — 7 дней, максимум — {max_days} дней."
)
EXPORT_TOO_LONG = "Слишком длинный период: максимум {max_days} дней."
EXPORT_EMPTY = "За этот период событий нет."
EXPORT_SENT = "🗓 Файл с журналом отправлен в личные сообщения."
EXPORT_NO_DM = "💬 Напишите боту /start в личных сообщениях и повторите команду."
EXPORT_NO_USER = "Экспорт отправляется в личку, а у анонимного админа её нет."
EXPORT_CAPTION = "🗓 Журнал событий чата {chat_id}\nПериод: {days} дн. | Строк: {rows}{truncated}"
EXPORT_TRUNCATED = " (обрезано по лимиту {limit})"
EXPORT_HEADER = ("время", "id", "автор", "вердикт", "категория", "риск", "действие", "статус")
