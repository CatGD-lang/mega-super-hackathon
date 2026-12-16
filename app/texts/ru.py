"""Все тексты интерфейса. Хендлеры не содержат строк напрямую."""

START = """<b>{project_name}</b> | Бот модерации
Версия: <code>{version}</code>

Проверяю текст, ссылки и пересылки в группах.

💬 Чтобы подключить модерацию, добавьте бота в группу и выдайте права администратора.
<code>/mode review</code> — только уведомлять
<code>/mode auto</code> — удалять и наказывать

Список команд: /help"""

# Справку собирает app.commands.render_help из реестра команд.
HELP_TITLE = "<b>Команды</b>"
HELP_STAFF = "<b>Сотрудникам</b>"
HELP_ADMIN = "<b>Администраторам</b>"
HELP_LINE = "{command} — {summary}"
HELP_SYNONYMS = " ({words})"
HELP_PREFIXES = (
    "💬 Команды принимаются с <code>/</code>, <code>!</code> и <code>.</code>. "
    "Регистр не важен: <code>!пинг</code> = <code>/ping</code>."
)

HELP_ADMIN_TAIL = """<b>Режимы</b>
<code>off</code> — бот ничего не делает
<code>review</code> — спорное уходит админам, без наказаний
<code>auto</code> — удаляет и наказывает по матрице

<b>Как подключить</b>
1. Добавьте бота в группу.
2. Выдайте права администратора.
3. Узнайте chat_id командой /id.
4. Когда всё готово, включите /mode auto."""

PONG = "🟢 Бот на связи"

ID = """🆔 <b>Данные чата и участника</b>

chat_id: <code>{chat_id}</code>
chat_type: <code>{chat_type}</code>
user_id: <code>{user_id}</code>"""

BOT_ADDED = """<b>Бот добавлен в чат</b>
chat_id: <code>{chat_id}</code>

Режим модерации: /mode review (по умолчанию) или /mode auto.

💬 Для удаления сообщений и наказаний выдайте боту права администратора.
Проверить связь: /ping"""

# --- Портал «Щит-Контур» (личные сообщения) ----------------------------

PORTAL_START = """<b>{project_name}</b>

Версия: <code>{version}</code>
Ваш Telegram ID: <code>{user_id}</code>
Панель: {site_url}

💬 Для регистрации на сайте укажите этот Telegram ID и задайте пароль на сайте.
Чтобы подключить организацию к панели, создайте её и получите код подключения.
Чаты, в которые вы добавили бота, привяжутся автоматически."""

PORTAL_BTN_CREATE = "Создать организацию"
PORTAL_BTN_CODE = "Получить код подключения"

PORTAL_ORG_CREATED = """<b>Организация создана</b>
Название: <b>{name}</b>
ID: <code>{org_id}</code>

💬 Нажмите «Получить код подключения» и введите код при регистрации на сайте {site_url}.
После этого организация появится в панели."""

PORTAL_ORG_LIMIT = """Достигнут лимит организаций: {limit} на владельца.

Выберите организацию для кода подключения."""

PORTAL_NO_ORGS = """Организаций пока нет.

Сначала нажмите «Создать организацию»."""

PORTAL_CODE = """<b>Код подключения</b>
Организация: <b>{name}</b>
Код: <code>{code}</code>

⏱ Срок действия: {minutes} мин. Код одноразовый.

💬 Введите код на сайте {site_url}: при регистрации (для своей организации)
или после входа в разделе «Организации»."""

PORTAL_CODE_CHOOSE = """<b>Выберите организацию</b>
Код подключения будет выдан для той, которую выберете."""

PORTAL_CALLBACK_FAILED = "Не получилось: {reason}"

BRANDING_USAGE = (
    "💬 Чтобы изменить название, введите <code>/change_name Новое название</code>.\n"
    "От 1 до 64 символов, без переносов строк."
)
BRANDING_UNAVAILABLE = "Не удалось сохранить название проекта. Попробуйте позже."
BRANDING_CHANGED = "<b>Название проекта изменено</b>\nТеперь: {name}"
BRANDING_TELEGRAM_PENDING = (
    "\nНазвание в сообщениях бота и на сайте сохранено. Telegram не подтвердил смену имени "
    "в профиле бота. Чтобы повторить попытку, отправьте эту же команду ещё раз."
)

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

REVIEW_NOTIFY = """⚠️ <b>Сообщение на проверке</b>

Чат: <code>%chat_id%</code>
Сообщение: <code>%message_id%</code>
Пользователь: <code>%user_id%</code>
Балл: <code>%score%</code>
Правила: <code>%rules%</code>"""

REVIEW_DEGRADED_NOTIFY = """⚠️ <b>Нужна ручная проверка</b>

Чат: <code>%chat_id%</code>
Сообщение: <code>%message_id%</code>
Пользователь: <code>%user_id%</code>

Бот не удалял сообщение и не выдавал наказание: анализ не завершился вовремя.
💬 Проверьте сообщение вручную."""

SELF_HARM_HELP = """<b>Нужна помощь</b>
Если тебе тяжело, не оставайся один: позвони 8-800-2000-122
(круглосуточно, бесплатно) или напиши близкому человеку."""

SELF_HARM_NOTIFY = """⚠️ <b>Возможное самоповреждение</b>

Чат: <code>%chat_id%</code>
Пользователь: <code>%user_id%</code>
Сообщение: <code>%message_id%</code>

Сообщение не удалено. Покажите участнику контакты помощи."""

STRIKE_REASON = "«%title%» (%rule_id%)"

WARN_TEXT = "❗ %username% получает предупреждение (%count%/%limit%)\n💬 Причина: %reason%"
MUTE_TEXT = "🔇 %username% получает мут\n⏱ Срок: %duration%\n💬 Причина: %reason%"
KICK_TEXT = "%username% исключён из чата\n💬 Причина: %reason%"
BAN_TEXT = "🔴 %username% получает бан\n⏱ Срок: %duration%\n💬 Причина: %reason%"

# --- Админ-команды -----------------------------------------------------

ADMIN_ONLY = "⚠️ Команда доступна только администраторам чата."

GROUP_ONLY = "💬 Отправьте эту команду в группе."

PRIVATE_ONLY = "💬 Отправьте эту команду в личных сообщениях бота."

MODE_ON = "<b>Модерация включена</b>\nРежим: <code>review</code>"
MODE_OFF = "<b>Модерация выключена</b>\nРежим: <code>off</code>"
MODE_SAME = "В чате уже действует режим <code>{mode}</code>."

MODE_USAGE = """<b>Режим чата</b>

💬 Чтобы сменить режим, введите <code>/mode off|review|auto</code>."""

MODE_INVALID = """⚠️ Неизвестный режим: <code>{mode}</code>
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

CHECK_USAGE = "💬 Чтобы проверить текст, введите <code>/check текст сообщения</code>."

CHECK_EMPTY_RULES = "Правила не сработали."

CHECK_RESULT = """<b>Результат проверки</b>

Вердикт: <code>{action}</code>
Балл: <code>{score}</code>
Категории: <code>{categories}</code>

<b>Правила</b>
{rules}"""

CHECK_RULE = "▫️ <code>{rule_id}</code> — {title} ({score})"

STATS_RULE = "▫️ <code>{rule_id}</code> — {count}"

STATS = """📊 <b>Статистика чата</b>

Режим: <code>{mode}</code>
Событий: <code>{total}</code>
Разрешено: <code>{allow}</code>
На проверку: <code>{review}</code>
Заблокировано: <code>{block}</code>
Активных варнов: <code>{warnings}</code>

<b>Топ правил</b>
{rules}"""

STATS_FAIL = "⚠️ Не удалось загрузить статистику. Подробности в журнале бота."

SETTINGS = """<b>Настройки чата</b>

Режим: <code>{mode}</code>
Порог проверки: <code>{review}</code>
Порог блокировки: <code>{block}</code>

Лимит предупреждений: <code>{max_warnings}</code>
Действие при достижении лимита: <code>{limit_action}</code>
Мут: <code>{mute}</code>
Бан: <code>{ban}</code>
Первое сообщение: <code>{first}</code>
Редактирование: <code>{edit}</code>
Лог-канал: <code>{log}</code>
Белый список: <code>{whitelisted}</code>"""

THRESHOLD_CURRENT = """<b>Пороги</b>
Проверка: <code>{review}</code>
Блокировка: <code>{block}</code>

💬 Изменить пороги: <code>/threshold 30 70</code>"""

THRESHOLD_SET = """<b>Пороги обновлены</b>
Проверка: <code>{review}</code>
Блокировка: <code>{block}</code>"""

THRESHOLD_USAGE = (
    "💬 Укажите пороги проверки и блокировки: <code>/threshold review block</code>.\n"
    "Пример: <code>/threshold 30 70</code>"
)

THRESHOLD_INVALID = """Нужно <code>0 &lt;= review &lt; block &lt;= 100</code>.
Например: <code>/threshold 30 70</code>"""

DURATION_USAGE = """⚠️ Срок не распознан.
Примеры: <code>30m</code>, <code>2h</code>,
<code>1d</code>, <code>1w</code>. <code>0</code> или <code>off</code> — бессрочно."""

MUTEDURATION_CURRENT = """<b>Мут по умолчанию</b>
⏱ Срок: <code>{duration}</code>

💬 Изменить срок: <code>/muteduration 2h</code>; <code>0</code> — бессрочно."""

MUTEDURATION_SET = """<b>Мут по умолчанию обновлён</b>
⏱ Срок: <code>{duration}</code>"""

BANDURATION_CURRENT = """<b>Бан по умолчанию</b>
⏱ Срок: <code>{duration}</code>

💬 Изменить срок: <code>/banduration 1d</code>; <code>0</code> — навсегда."""

BANDURATION_SET = """<b>Бан по умолчанию обновлён</b>
⏱ Срок: <code>{duration}</code>"""

EDITPOLICY_CURRENT = """<b>Политика правок</b>
Сейчас: <code>{policy}</code>

<code>ignore</code> — правки не проверяются
<code>reanalyze</code> — правка проверяется как новое сообщение
<code>delete</code> — правка удаляется без проверки

💬 Изменить политику: <code>/editpolicy reanalyze</code>"""

EDITPOLICY_SET = """<b>Политика правок обновлена</b>
Теперь: <code>{policy}</code>"""

EDITPOLICY_INVALID = """⚠️ Неизвестная политика: <code>{value}</code>.
Допустимо: <code>ignore</code>, <code>reanalyze</code>, <code>delete</code>."""

LASTLOG_USAGE = "💬 Чтобы посмотреть журнал, введите <code>/lastlog [1-20]</code>."

LASTLOG_EMPTY = """<b>Журнал</b>
Событий пока нет."""

LASTLOG = """🗓 <b>Последние события</b>

{events}"""

LASTLOG_ENTRY = (
    "▫️ <code>#{event_id}</code> {time} | {verdict} | "
    "балл <code>{score}</code> | {rule_id} | {action}"
)

WL_USAGE = """<b>Белый список</b>
<code>/wl</code> — показать список
<code>/wl add @username</code> — добавить
<code>/wl remove @username</code> — убрать

💬 Вместо @username можно указать числовой ID или отправить
<code>/wl add</code> / <code>/wl remove</code> ответом на сообщение участника."""

WL_EMPTY = """<b>Белый список</b>
В списке пока никого нет."""

WL_LIST = """<b>Белый список</b>
Пользователей: <code>{count}</code>

{users}"""

WL_ENTRY = "▫️ <code>{user_id}</code>"

WL_ADDED = "Пользователь <code>{user_id}</code> добавлен в белый список."

WL_EXISTS = "Пользователь <code>{user_id}</code> уже в белом списке."

WL_REMOVED = "Пользователь <code>{user_id}</code> убран из белого списка."

WL_NOT_FOUND = "Пользователя <code>{user_id}</code> нет в белом списке."

WL_BAD_TARGET = """Участник не указан.

💬 Укажите @username, числовой ID или ответьте на сообщение участника."""

# --- pins & warn settings ---

PIN_NEED_REPLY = "💬 Ответьте командой на сообщение, которое нужно закрепить."
PIN_DONE = "📌 Сообщение закреплено без уведомления."
NPIN_DONE = "📌 Сообщение закреплено, участники уведомлены."
UNPIN_DONE = "Сообщение откреплено."
UNPIN_LAST_DONE = "Последнее закреплённое сообщение откреплено."
UNPINALL_DONE = "Все сообщения откреплены."
PIN_BOT_NO_RIGHT = """У бота нет права закреплять сообщения.
Выдай боту право «Закреплять сообщения» в настройках администраторов чата."""
PIN_BOT_NOT_ADMIN = "Бот не администратор чата: закреплять сообщения он не может."
PIN_FAILED = "⚠️ Не удалось выполнить действие\nПричина: {error}"

WARNLIMIT_CURRENT = """<b>Лимит предупреждений</b>
Сейчас: <code>{limit}</code>
Действие на лимите: {action}

💬 Изменить лимит: <code>/warnlimit 3</code> (от 1 до 20)"""
WARNLIMIT_SET = """Лимит предупреждений: <code>{limit}</code>
Действие на лимите: {action}"""
WARNLIMIT_INVALID = "⚠️ Укажите целое число от 1 до 20. Пример: <code>/warnlimit 3</code>."

WARNACTION_CURRENT = """<b>Действие при достижении лимита предупреждений</b>
Сейчас: {action}

💬 Изменить действие: <code>/warnaction mute 2h</code>, <code>/warnaction kick</code>,
<code>/warnaction ban 7d</code>. Вернуть поведение по умолчанию: <code>/warnaction default</code>.
Срок: <code>30m</code>, <code>2h</code>, <code>1d</code>, <code>1w</code>, <code>2d 3h</code>
(от 1 минуты до 366 дней)."""
WARNACTION_SET = """<b>Действие при достижении лимита предупреждений изменено</b>
Теперь: {action}"""
WARNACTION_USAGE = (
    "💬 Укажите действие: <code>/warnaction mute|kick|ban [срок]</code> или "
    "<code>/warnaction default</code>."
)
WARNACTION_BAD_DURATION = (
    "⚠️ Срок не распознан. Примеры: <code>30m</code>, <code>2h</code>, <code>1d</code>, "
    "<code>1w</code>, <code>2d 3h</code>; от 1 минуты до 366 дней."
)
WARNACTION_KICK_NO_DURATION = "У кика нет срока: <code>/warnaction kick</code>."

LIMIT_ACTION_DEFAULT = "мут на лимите, бан сверх лимита (по умолчанию)"
LIMIT_ACTION_MUTE = "мут на {duration}, счётчик обнуляется"
LIMIT_ACTION_KICK = "кик, счётчик обнуляется"
LIMIT_ACTION_BAN = "бан ({duration}), счётчик сохраняется"

# --- Ручная проверка ---------------------------------------------------

BTN_KEEP = "Оставить"
BTN_DELETE = "Удалить"
BTN_WARN = "Предупредить"
BTN_MUTE = "Мут"
BTN_KICK = "Кик"
BTN_BAN = "Бан"
BTN_WHITELIST = "В белый список"

REVIEW_DONE = """<b>Решение по событию №{event_id}</b>
{decision}
👮 Модератор: <code>{user_id}</code>"""

REVIEW_KEEP_DONE = "Сообщение оставлено, санкций нет."
REVIEW_DELETE_DONE = "Сообщение удалено."
REVIEW_WARN_DONE = "Сообщение удалено, автору выдано предупреждение."
REVIEW_MUTE_DONE = "Сообщение удалено, автор ограничен в правах."
REVIEW_KICK_DONE = "Сообщение удалено, автор исключён из чата."
REVIEW_BAN_DONE = "Сообщение удалено, автор забанен."
REVIEW_WHITELIST_DONE = "Автор добавлен в белый список."

REVIEW_NO_TARGET = "Не хватает данных: у события нет автора или сообщения."
REVIEW_STALE = "Событие уже обработано или срок проверки истёк."
REVIEW_BAD_ACTION = "Неизвестное действие."
REVIEW_FAILED = "Не удалось применить решение, попробуйте ещё раз."

# --- manual moderation ---
# Ответы короткие и живут NOTICE_TTL секунд. {who} уже экранирован и оформлен ссылкой.

MANUAL_NO_TARGET = (
    "💬 Укажите @ник, числовой ID или ответьте командой на сообщение участника."
)
MANUAL_UNKNOWN_USERNAME = (
    "Бот ещё не видел {username}.\n\n"
    "💬 Ответь командой на сообщение человека или укажи id (числом)."
)
MANUAL_BAD_DURATION = (
    "Не понял срок «{value}».\n💬 Примеры: <code>30m</code>, <code>2h</code>, <code>1d</code>, "
    "<code>1w</code>, <code>2d 3h</code> (по-русски: м, ч, д, н)."
)
MANUAL_DURATION_RANGE = "Срок должен быть от 1 минуты до 366 дней."
MANUAL_DM_NEEDS_REPLY = "💬 Ответьте командой на сообщение, которое нужно удалить."

MANUAL_PROTECT_ADMIN = "⚠️ Администраторы и владелец чата защищены от наказаний."
MANUAL_PROTECT_SELF = "Нельзя наказать самого себя."
MANUAL_PROTECT_BOT = "Нельзя наказать этого бота."
MANUAL_CANT_VERIFY = "⚠️ Не удалось проверить участника. Попробуйте позже."

MANUAL_BOT_NOT_ADMIN = (
    "⚠️ Бот не администратор чата.\n\n"
    "💬 Выдайте боту права администратора ({rights}) и повторите команду."
)
MANUAL_BOT_NO_RIGHT = (
    "⚠️ У бота нет права «{rights}».\n\n💬 Включите его и повторите команду."
)
MANUAL_RIGHT_RESTRICT = "блокировка участников"
MANUAL_RIGHT_DELETE = "удаление сообщений"

MANUAL_TG_NO_RIGHTS = "Telegram отказал: у бота не хватает прав или цель защищена."
MANUAL_TG_NOT_FOUND = "Telegram не нашёл такого участника в этом чате."
MANUAL_TG_ERROR = "Telegram отклонил команду: {error}"

MANUAL_REASON = "\n💬 Причина: {reason}"
MANUAL_MUTED = "🔇 {who} получает мут\n⏱ Срок: {duration}{reason}"
MANUAL_UNMUTED = "🔊 С {who} сняты ограничения."
MANUAL_BANNED = "🔴 {who} получает бан\n⏱ Срок: {duration}{reason}"
MANUAL_UNBANNED = "С {who} снят бан."
MANUAL_KICKED = "{who} исключён из чата\nВернуться можно по ссылке.{reason}"
MANUAL_KICK_PARTIAL = "⚠️ {who} исключён из чата\nСнять бан не удалось: участник остался забанен."
MANUAL_WARNED = "❗ {who} получает предупреждение ({count}/{limit}){reason}"
MANUAL_WARNED_LIMIT = (
    "❗ {who} получает предупреждение ({count}/{limit})\n"
    "Лимит достигнут: {action}{reason}"
)
MANUAL_LIMIT_MUTE = "Мут на {duration}"
MANUAL_LIMIT_BAN = "Бан: {duration}"
MANUAL_LIMIT_KICK = "исключение из чата"
MANUAL_UNWARNED = "С {who} сняты предупреждения\nКоличество: {count}"
MANUAL_UNWARN_NONE = "У {who} нет активных предупреждений."

# --- stopwords, immunity, log channel ---

STOPWORD_USAGE = """<b>Стоп-слова чата</b>
<code>/stopword list</code> — список
<code>/stopword add слово или фраза</code> — добавить
<code>/stopword del слово или фраза</code> — убрать
<code>/stopword weight 1-100</code> — вес срабатывания

Слово ищется целиком, регистр, leet и похожие буквы не важны.
<code>казин*</code> — любое продолжение слова.
Лимит: {limit} слов, до {max_length} символов каждое."""

STOPWORD_EMPTY = """<b>Стоп-слова чата</b>
В списке пока нет слов.

💬 Добавить слово: <code>/stopword add слово</code>"""

STOPWORD_LIST = """<b>Стоп-слова чата</b>
Слов: <code>{count}</code> из {limit}, вес: <code>{score}</code>

{words}"""

STOPWORD_ADDED = "Стоп-слово <code>{word}</code> добавлено ({count} из {limit})."
STOPWORD_EXISTS = "Стоп-слово <code>{word}</code> уже в списке."
STOPWORD_LIMIT = "Список заполнен: не больше {limit} слов. Сначала убери ненужные."
STOPWORD_REMOVED = "Стоп-слово <code>{word}</code> убрано."
STOPWORD_NOT_FOUND = "Такого стоп-слова нет в списке."
STOPWORD_NEED_WORD = "💬 Укажите слово или фразу: <code>/stopword {action} слово</code>."
STOPWORD_TOO_LONG = "Слишком длинно: не больше {max_length} символов."
STOPWORD_TOO_SHORT = "Слишком коротко: не меньше {min_length} символов."
STOPWORD_BLANK = "В слове нет ни букв, ни цифр."
STOPWORD_WEIGHT_CURRENT = "Вес стоп-слов: <code>{score}</code> (1-100)."
STOPWORD_WEIGHT_SET = "Вес стоп-слов: <code>{score}</code>."
STOPWORD_WEIGHT_BAD = "Вес — целое число от {min_score} до {max_score}."

UN_USAGE = """<b>Иммунитет</b>
⏱ Срок: {minutes} мин. В это время автоматическая модерация не трогает участника.

💬 Ответьте на сообщение участника или укажите его:
<code>/un @ник</code> или <code>/un 123456789</code>."""

UN_GRANTED = "У {who} действует иммунитет\n⏱ Срок: {minutes} мин. (до {until})"
UN_LIFTED = "Ограничение с {who} снято."
UN_LIFT_FAILED = "Ограничение снять не удалось: проверь права бота в настройках группы."

LOG_USAGE = """🗓 <b>Канал журнала</b>

<code>/setlog -1001234567890</code> или <code>/setlog @канал</code> — привязать
<code>/testlog</code> — пробная запись
<code>/dellog</code> — отвязать

💬 Для привязки нужны права администратора канала. Боту также нужно право публикации."""

LOG_BAD_TARGET = "Не понял канал. Укажи id (<code>-1001234567890</code>) или <code>@имя</code>."
LOG_NOT_FOUND = "Канал не найден или бот его не видит. Добавь бота в канал админом."
LOG_PRIVATE_CHAT = "Журнал можно вести только в канале или группе, не в личном чате."
LOG_NOT_ADMIN = "Привязать журнал может только админ этого канала."
LOG_CANT_WRITE = "Бот не может писать в этот канал: {reason}. Дай ему право публикации."
LOG_LINKED_NOTE = "Журнал модерации чата «{title}» привязан к этому каналу."
LOG_SET = "Журнал привязан\nКанал уведомлений: <code>{channel_id}</code>"
LOG_REPLACED = "Журнал перепривязан: <code>{old}</code> -> <code>{channel_id}</code>."
LOG_TEST_NOTE = "Тестовая запись журнала. Чат: «{title}» (<code>{chat_id}</code>)."
LOG_TEST_OK = "🗓 Пробная запись отправлена в <code>{channel_id}</code>."
LOG_TEST_FAILED = "Не удалось записать в журнал: {reason}. Проверь права бота в канале."
LOG_NOT_SET = "Журнал не привязан: <code>/setlog</code>."
LOG_DELETED = "Журнал отвязан, уведомления снова идут в этот чат."

# --- staff, rules, report ---------------------------------------------

TARGET_BAD = "💬 Укажите @ник, числовой ID или ответьте на сообщение участника."
TARGET_UNKNOWN_USERNAME = (
    "Бот ещё не видел @{username}.\n\n"
    "💬 Ответьте на сообщение участника или укажите его числовой ID."
)

ROLE_MODERATOR = "модератор"
ROLE_AUDITOR = "аудитор"

STAFF_EMPTY = """<b>Сотрудники чата</b>
Назначенных сотрудников пока нет. У администраторов Telegram всегда есть полный доступ.

💬 Назначить сотрудника: <code>/staffadd moderator</code> ответом на его сообщение."""
STAFF_LIST = """<b>Сотрудники чата</b>

{members}

У администраторов Telegram всегда есть полный доступ."""
STAFF_ENTRY = "▫️ {who} — {role}"

STAFF_ADD_USAGE = """Использование: <code>/staffadd moderator|auditor</code> ответом на сообщение,
либо <code>/staffadd moderator @ник</code> или <code>/staffadd auditor 123456789</code>.
<code>moderator</code> — ручные санкции и карточки жалоб, <code>auditor</code> — только чтение."""
STAFF_DEL_USAGE = (
    "Использование: <code>/staffdel</code> ответом на сообщение, либо с @ником или id."
)
STAFF_ADDED = "{who} назначен сотрудником\nРоль: {role}"
STAFF_CHANGED = "У {who} изменена роль\nТеперь: {role}"
STAFF_SAME = "{who} уже {role}."
STAFF_REMOVED = "{who} больше не сотрудник."
STAFF_NOT_FOUND = "{who} не числится сотрудником."
STAFF_IS_BOT = "Ботов в сотрудники не назначают."

RULES_EMPTY = "Правила чата пока не заданы."
RULES_SHOW = """<b>Правила чата</b>

{text}"""
SETRULES_USAGE = """<b>Правила чата</b>
💬 Задать: <code>/setrules текст правил</code> (до {limit} символов, переносы строк сохраняются).
HTML: <code>&lt;b&gt;жирный&lt;/b&gt;</code>, <code>&lt;i&gt;курсив&lt;/i&gt;</code>,
<code>&lt;a href="https://example.com"&gt;ссылка&lt;/a&gt;</code>.
Очистить: <code>/setrules off</code>.
Сейчас: {current}"""
SETRULES_CURRENT_NONE = "не заданы"
SETRULES_CURRENT_SET = "заданы ({length} символов)"
SETRULES_SET = "Правила сохранены ({length} символов)\n\n💬 Посмотреть: /rules"
SETRULES_CLEARED = "Правила чата очищены."
SETRULES_NOTHING = "Правила и так не заданы."
SETRULES_TOO_LONG = "Слишком длинно: {length} символов, максимум {limit}."
SETRULES_BAD_HTML = (
    "Правила не изменены: проверь HTML. Закрывай теги в обратном порядке, "
    "для ссылок используй http:// или https://. Чтобы показать тег как текст, "
    "замени угловые скобки на <code>&amp;lt;</code> и <code>&amp;gt;</code>."
)

STATUS_SELF = "👤 <b>Ваш статус в чате</b>"
STATUS_OTHER = "👤 <b>Статус участника:</b> {who}"
STATUS = """{title}

Вход в чат: {joined}
Предупреждения: {warnings}/{limit}
Наказания: {punishments}"""
STATUS_UNKNOWN = "неизвестно"
STATUS_NO_PUNISHMENTS = "нет"
STATUS_PUNISHMENT = "{kind} {until}"
STATUS_FOREVER = "бессрочно"
STATUS_UNTIL = "до {time}"
STATUS_KINDS = {"mute": "мут", "ban": "бан"}
STATUS_NO_TARGET = "💬 Укажите @ник, ID или ответьте на сообщение участника."

REPORT_LINK = '\nСсылка: <a href="{url}">перейти</a>'
REPORT_CARD = """⚠️ <b>Жалоба участника</b> (событие №{event_id})

Чат: <code>{chat_id}</code>
Сообщение: <code>{message_id}</code>{link}
Автор сообщения: <code>{target_id}</code>
Отправитель жалобы: <code>{reporter_id}</code>
💬 Причина: {reason}
Текст: {excerpt}

Бот не выдавал наказание. Решение за вами."""
REPORT_ACCEPTED = "Жалоба отправлена администраторам."
REPORT_NEED_REPLY = "💬 Чтобы пожаловаться, ответьте командой /report на нужное сообщение."
REPORT_NO_AUTHOR = "На это сообщение пожаловаться нельзя: у него нет автора-участника."
REPORT_SELF = "Жаловаться на свои сообщения нельзя."
REPORT_STAFF = "На администраторов и сотрудников жалобы не принимаются."
REPORT_BOT = "На бота пожаловаться нельзя."
REPORT_COOLDOWN = "Жалобы можно отправлять раз в минуту.\n⏱ До следующей жалобы: {seconds} с."
REPORT_DUPLICATE = "На это сообщение уже пожаловались, администраторы в курсе."
