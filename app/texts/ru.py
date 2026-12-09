"""Все тексты интерфейса. Хендлеры не содержат строк напрямую."""

START = """<b>Бот модерации</b>
Версия: <code>{version}</code>

Я проверяю сообщения в группах: текст, ссылки и пересылки.
Добавь меня в группу, выдай права администратора и выбери режим:
/mode auto — удалять и наказывать, /mode review — только уведомлять.

Список команд: /help"""

# Справку собирает app.commands.render_help из реестра команд.
HELP_TITLE = "<b>Команды</b>"
HELP_STAFF = "<b>Сотрудникам</b>"
HELP_ADMIN = "<b>Администраторам</b>"
HELP_LINE = "{command} — {summary}"
HELP_SYNONYMS = " ({words})"
HELP_PREFIXES = (
    "Префиксы <code>/</code> <code>!</code> <code>.</code>, регистр не важен: "
    "<code>!пинг</code> = <code>/ping</code>."
)

HELP_ADMIN_TAIL = """<b>Режимы</b>
<code>off</code> — бот ничего не делает
<code>review</code> — спорное уходит админам, без наказаний
<code>auto</code> — удаляет и наказывает по матрице

<b>Как подключить</b>
1. Добавь бота в группу.
2. Выдай права администратора.
3. Узнай chat_id командой /id.
4. Включи /mode auto, когда будешь готов."""

PONG = "pong"

ID = """<b>ID</b>
chat_id: <code>{chat_id}</code>
chat_type: <code>{chat_type}</code>
user_id: <code>{user_id}</code>"""

HEALTH = """<b>Состояние</b>
Версия: <code>{version}</code>
БД: <code>ok</code>
Чатов: <code>{chats}</code>
Событий: <code>{events}</code>"""

HEALTH_FAIL = """<b>Состояние</b>
БД: <code>error</code>
Подробности в логах."""

BOT_ADDED = """<b>Подключено</b>
chat_id: <code>{chat_id}</code>

Я в чате. Для удаления сообщений и наказаний нужны права
администратора. Проверить связь: /ping, /id, /health.
Режим модерации: /mode review (по умолчанию) или /mode auto."""

# --- Проверка прав при старте (логи) -----------------------------------

RIGHT_DELETE = "delete_messages"
RIGHT_RESTRICT = "restrict_members"
RIGHT_MANAGE = "can_manage_chat"

RIGHTS_CHAT_OK = "права бота в чате %s в порядке"
RIGHTS_CHAT_MISSING = "в чате %s боту не хватает прав: %s (статус %s)"
RIGHTS_CHAT_UNREACHABLE = "не удалось проверить права бота в чате %s: %s"
RIGHTS_NO_CHATS = "ALLOWED_CHAT_IDS пуст: права при старте не проверяются"
RIGHTS_PRIVACY_ON = (
    "privacy mode включён: бот не видит обычные сообщения группы. "
    "Отключите его в BotFather (/setprivacy -> Disable) и передобавьте бота в чат заново, "
    "либо выдайте боту права администратора"
)
RIGHTS_PRIVACY_FAIL = "не удалось получить get_me для проверки privacy mode: %s"

# --- Модерация ---------------------------------------------------------
# Плейсхолдеры в стиле %name% подставляет services.strikes.render_template.

REVIEW_NOTIFY = """<b>На проверку</b>
Чат: <code>%chat_id%</code>
Сообщение: <code>%message_id%</code>
Пользователь: <code>%user_id%</code>
Score: <code>%score%</code>
Правила: <code>%rules%</code>"""

SELF_HARM_HELP = """<b>Нужна помощь</b>
Если тебе тяжело, не оставайся один: позвони 8-800-2000-122
(круглосуточно, бесплатно) или напиши близкому человеку."""

SELF_HARM_NOTIFY = """<b>Возможное самоповреждение</b>
Чат: <code>%chat_id%</code>
Пользователь: <code>%user_id%</code>
Сообщение: <code>%message_id%</code>
Сообщение не удалено: покажи человеку контакты помощи."""

STRIKE_REASON = "«%title%» (%rule_id%)"

WARN_TEXT = "Предупреждение %username%: %reason% (%count%/%limit%)"
MUTE_TEXT = "Мут %username% на %duration%: %reason%"
KICK_TEXT = "Кик %username%: %reason%"
BAN_TEXT = "Бан %username% (%duration%): %reason%"

# --- Админ-команды -----------------------------------------------------

ADMIN_ONLY = "Команда доступна только администраторам чата."

GROUP_ONLY = "Команда работает только в группе."

PRIVATE_ONLY = "Команда работает только в личке с ботом."

MODE_ON = "Модерация включена: режим <code>review</code>."
MODE_OFF = "Модерация выключена: режим <code>off</code>."
MODE_SAME = "Режим уже <code>{mode}</code>."

MODE_USAGE = """<b>Режим чата</b>
Как переключить: <code>/mode off|review|auto</code>"""

MODE_INVALID = """Неизвестный режим: <code>{mode}</code>
Доступно: <code>off</code>, <code>review</code>, <code>auto</code>."""

MODE_CURRENT = """<b>Режим чата</b>
Режим: <code>{mode}</code>
Review-порог: <code>{review}</code>
Block-порог: <code>{block}</code>

<code>off</code> — ничего не делать
<code>review</code> — уведомлять админов
<code>auto</code> — удалять и наказывать"""

MODE_SET = """<b>Режим изменён</b>
Было: <code>{old}</code>
Стало: <code>{new}</code>"""

CHECK_USAGE = "Использование: <code>/check текст сообщения</code>"

CHECK_EMPTY_RULES = "Правила не сработали."

CHECK_RESULT = """<b>Проверка</b>
Вердикт: <code>{action}</code>
Score: <code>{score}</code>
Категории: <code>{categories}</code>

<b>Правила</b>
{rules}"""

CHECK_RULE = "<code>{rule_id}</code> — {title} ({score})"

STATS_RULE = "<code>{rule_id}</code> — {count}"

STATS = """<b>Статистика чата</b>
Режим: <code>{mode}</code>
Событий: <code>{total}</code>
Разрешено: <code>{allow}</code>
На проверку: <code>{review}</code>
Заблокировано: <code>{block}</code>
Активных варнов: <code>{warnings}</code>

<b>Топ правил</b>
{rules}"""

STATS_FAIL = """<b>Статистика</b>
Не удалось прочитать БД. Подробности в логах."""

SETTINGS = """<b>Настройки чата</b>
Режим: <code>{mode}</code>
Порог review: <code>{review}</code>
Порог block: <code>{block}</code>
Варнов до мута: <code>{max_warnings}</code>
Мут: <code>{mute}</code>
Бан: <code>{ban}</code>
Первое сообщение: <code>{first}</code>
Редактирование: <code>{edit}</code>
Лог-канал: <code>{log}</code>
Белый список: <code>{whitelisted}</code>"""

THRESHOLD_CURRENT = """<b>Пороги</b>
Review: <code>{review}</code>
Block: <code>{block}</code>

Изменить: <code>/threshold 30 70</code>"""

THRESHOLD_SET = """<b>Пороги обновлены</b>
Review: <code>{review}</code>
Block: <code>{block}</code>"""

THRESHOLD_USAGE = "Использование: <code>/threshold review block</code>, например 30 70"

THRESHOLD_INVALID = """Нужно <code>0 &lt;= review &lt; block &lt;= 100</code>.
Например: <code>/threshold 30 70</code>"""

LASTLOG_USAGE = "Использование: <code>/lastlog [1-20]</code>"

LASTLOG_EMPTY = """<b>Журнал</b>
Событий пока нет."""

LASTLOG = """<b>Последние события</b>
{events}"""

LASTLOG_ENTRY = (
    "<code>#{event_id}</code> {time} · {verdict} · "
    "score <code>{score}</code> · {rule_id} · {action}"
)

DIAG = """<b>Диагностика</b>
Версия: <code>{version}</code>
БД: <code>{db}</code>
Чатов: <code>{chats}</code>
Событий: <code>{events}</code>
Активных варнов: <code>{warnings}</code>
Правил: <code>{rules}</code>
Запрещённых доменов: <code>{domains}</code>
Бот в чате: <code>{bot_status}</code>
Удаление: <code>{can_delete}</code>
Ограничение: <code>{can_restrict}</code>"""

DIAG_BOT_MISSING = """<b>Права бота</b>
Бот не администратор: удалять сообщения и наказывать не получится.
Выдай права администратора и проверь /diag снова."""

DIAG_FAIL = """<b>Диагностика</b>
Не удалось прочитать БД. Подробности в логах."""

WL_USAGE = """<b>Белый список</b>
<code>/wl</code> — показать список
<code>/wl add [user_id]</code> — добавить
<code>/wl remove [user_id]</code> — убрать

Можно ответить на сообщение пользователя и написать
<code>/wl add</code> или <code>/wl remove</code> без id."""

WL_EMPTY = """<b>Белый список</b>
Пока пуст."""

WL_LIST = """<b>Белый список</b>
Пользователей: <code>{count}</code>

{users}"""

WL_ENTRY = "<code>{user_id}</code>"

WL_ADDED = "Пользователь <code>{user_id}</code> добавлен в белый список."

WL_EXISTS = "Пользователь <code>{user_id}</code> уже в белом списке."

WL_REMOVED = "Пользователь <code>{user_id}</code> убран из белого списка."

WL_NOT_FOUND = "Пользователя <code>{user_id}</code> нет в белом списке."

WL_BAD_TARGET = """Не понял, кого добавить.
Укажи user_id или ответь на сообщение: <code>/wl add 123456789</code>"""

# --- Ручная проверка ---------------------------------------------------

BTN_KEEP = "Оставить"
BTN_DELETE = "Удалить"
BTN_WARN = "Предупредить"
BTN_MUTE = "Мут"
BTN_KICK = "Кик"
BTN_BAN = "Бан"
BTN_WHITELIST = "В белый список"

REVIEW_DONE = """<b>Решение по событию {event_id}</b>
{decision}
Модератор: <code>{user_id}</code>"""

REVIEW_KEEP_DONE = "Сообщение оставлено, санкций нет."
REVIEW_DELETE_DONE = "Сообщение удалено."
REVIEW_WARN_DONE = "Сообщение удалено, автору выдано предупреждение."
REVIEW_MUTE_DONE = "Сообщение удалено, автор ограничен в правах."
REVIEW_KICK_DONE = "Сообщение удалено, автор исключён из чата."
REVIEW_BAN_DONE = "Сообщение удалено, автор забанен."
REVIEW_WHITELIST_DONE = "Автор добавлен в белый список."

REVIEW_NO_TARGET = "Не хватает данных: у события нет автора или сообщения."
REVIEW_STALE = "Решение устарело: событие уже обработано или истекло."
REVIEW_BAD_ACTION = "Неизвестное действие."
