"""Тексты рейтинга для Telegram и VK."""

USAGE = (
    "👤 Чей рейтинг показать?\nОтветьте командой /rating на сообщение участника.\n"
    "По @имени или {platform} ID: <code>/rating @username</code> или "
    "<code>/rating 123456789</code>."
)
DISABLED = "В этом чате отключили просмотр рейтинга через /rating."
SETTINGS_USAGE = (
    "Что изменить?\n• <code>lookup</code> — просмотр по команде\n"
    "• <code>join</code> — показ при первом вступлении\n\n"
    "Укажите значение: <code>on</code> — включить, <code>off</code> — выключить.\n"
    "Например: <code>/ratingsettings join on</code>."
)
SETTINGS = (
    "📊 <b>Рейтинг: настройки чата</b>\n\n"
    "• Просмотр через /rating: {lookup}\n"
    "• Показ при первом вступлении: {join}"
)
CARD = (
    "📊 <b>Рейтинг нарушений</b> · {who}\n\n"
    "В этом чате: <b>{local:g}/100</b>\n"
    "По всем чатам{platform}: <b>{overall:g}/100</b>\n\n"
    "Баллы зависят от вида и частоты наказаний. Снятие наказания может снизить балл."
)
