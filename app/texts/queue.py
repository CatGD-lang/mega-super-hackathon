"""Тексты очереди проверки, карточки случая и экспорта (/queue, /case, /export).

Шаблоны HTML: подстановки экранирует вызывающая сторона.
"""

from __future__ import annotations

QUEUE_EMPTY = "Очередь проверки пуста: открытых случаев нет."
QUEUE_TITLE = "<b>На проверке: {total}</b> (стр. {page}/{pages})"
QUEUE_LINE = "#{id} · {when} · {author} · балл {score} · {rules}"
QUEUE_FOOTER = "Подробности: <code>/case &lt;id&gt;</code>. Решение — кнопками под уведомлением."
QUEUE_BAD_PAGE = "Страница — это число: <code>/queue 2</code>."
QUEUE_PREV = "‹ Назад"
QUEUE_NEXT = "Вперёд ›"

CASE_USAGE = "Укажи номер события: <code>/case 15</code>."
CASE_NOT_FOUND = "Событие #{id} в этом чате не найдено."
CASE_TITLE = "<b>Случай #{id}</b> · {when}"
CASE_AUTHOR = "Автор: {author}"
CASE_VERDICT = "Вердикт: {verdict}, балл {score}"
CASE_RULES = "Правила: {rules}"
CASE_ACTION = "Действие бота: {action}"
CASE_STATUS = "Статус: {status}"
CASE_TEXT = "Текст:\n<blockquote>{text}</blockquote>"
CASE_TEXT_GONE = "Текст: не хранится (чистое сообщение или срок хранения истёк)."
CASE_HISTORY_TITLE = "История автора:"
CASE_HISTORY_EMPTY = "История автора: наказаний и предупреждений нет."
CASE_PUNISHMENT = "• {when} {kind}{until} ({source}){reason}{revoked}"
CASE_WARNING = "• {when} предупреждение{reason}{state}"
CASE_READ_ONLY = "Только чтение: решения принимают модераторы."
CASE_TEXT_IN_DM = "Текст нарушения отправлен тебе в личку, в чат бот его не повторяет."
CASE_TEXT_NO_DM = "Текст нарушения бот шлёт только в личку: напиши боту /start и повтори."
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
    "Период как у мута: <code>/export 7d</code>, <code>/export 2w</code>; "
    "по умолчанию 7d, максимум {max_days} дней."
)
EXPORT_TOO_LONG = "Слишком длинный период: максимум {max_days} дней."
EXPORT_EMPTY = "За этот период событий нет."
EXPORT_SENT = "Файл с журналом отправлен тебе в личку."
EXPORT_NO_DM = "Не могу написать тебе в личку: напиши боту /start и повтори команду."
EXPORT_NO_USER = "Экспорт отправляется в личку, а у анонимного админа её нет."
EXPORT_CAPTION = "Журнал событий чата {chat_id} за {days} дн.: {rows} строк{truncated}"
EXPORT_TRUNCATED = " (обрезано по лимиту {limit})"
EXPORT_HEADER = ("время", "id", "автор", "вердикт", "категория", "риск", "действие", "статус")
