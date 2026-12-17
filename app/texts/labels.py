"""Подписи для Telegram. Коды в базе, логах и выгрузке остаются прежними."""

from functools import lru_cache

from app.analysis.rules import Ruleset, load_ruleset

CHAT_TYPES = {
    "private": "личный чат",
    "group": "группа",
    "supergroup": "супергруппа",
    "channel": "канал",
}
MODES = {"off": "выключена", "review": "ручная проверка", "auto": "автоматическая"}
VERDICTS = {"allow": "разрешено", "review": "нужна проверка", "block": "блокировка"}
FIRST_MESSAGE = {
    "none": "без дополнительных правил",
    "review": "отправлять на проверку",
    "block": "блокировать",
}
EDITS = {"ignore": "оставлять без проверки", "reanalyze": "проверять заново", "delete": "удалять"}

_ACTIONS = {
    "none": "без действий",
    "keep": "оставить сообщение",
    "delete": "удалить сообщение",
    "warn": "предупредить автора",
    "mute": "запретить писать",
    "ban": "заблокировать участника",
    "kick": "исключить из чата",
    "unmute": "вернуть право писать",
    "unban": "снять блокировку",
    "unwarn": "снять предупреждения",
    "dm": "удалить сообщение, на которое ответили",
    "unmuteall": "снять запреты писать за период",
    "unbanall": "снять блокировки за период",
    "notify_admins": "уведомить модераторов",
    "send_help": "поделиться контактами помощи",
    "whitelist": "добавить в белый список",
    "report": "передать жалобу модераторам",
    "lockdown:ro": "включить тишину в чате",
    "lockdown:rooff": "открыть чат для сообщений",
    "lockdown:raid": "включить защиту от рейда",
    "lockdown:raidoff": "выключить защиту от рейда",
    "lockdown:raidkick": "исключить нового участника: защита от рейда",
    "staff:added": "назначить в команду модерации",
    "staff:changed": "сменить роль в команде модерации",
    "staff:remove": "снять роль в команде модерации",
    "pin": "закрепить сообщение",
    "unpin": "открепить сообщение",
}

_REASONS = {
    "user_report": "жалоба на сообщение",
    "manual": "решение модератора",
    "chat_stopword": "стоп-слово чата",
    "profile_link_in_name": "ссылка в имени участника",
    "profile_spam_words": "рекламные слова в профиле",
    "staff_added": "назначение в команду модерации",
    "staff_changed": "смена роли в команде модерации",
    "staff_remove": "снятие роли в команде модерации",
}

_HISTORY_REASONS = {
    "manual": "решение модератора",
    "review": "по итогам проверки модератором",
    "force_action": "нарушение строгого правила",
    "warn": "нарушение правил чата",
    "mute": "лимит предупреждений достигнут",
    "kick": "лимит предупреждений достигнут",
    "ban": "лимит предупреждений достигнут",
    "лимит варнов (mute)": "лимит предупреждений достигнут",
    "лимит варнов (kick)": "лимит предупреждений достигнут",
    "лимит варнов (ban)": "лимит предупреждений достигнут",
}


@lru_cache(maxsize=1)
def _ruleset() -> Ruleset:
    return load_ruleset()


def category_label(category: str) -> str:
    info = _ruleset().categories.get(category.upper())
    return info.label if info is not None else "другое"


def reason_label(rule_id: str | None, title: str = "", category: str = "") -> str:
    if not rule_id:
        return "не указана"
    if rule_id.startswith("classifier_"):
        return category_label(rule_id.removeprefix("classifier_"))
    if rule_id.startswith("llm_"):
        return "подозрительное содержание"
    if rule_id.startswith("lockdown_"):
        return "защита чата"
    if rule_id.startswith("manual_"):
        return "решение модератора"
    if rule_id in _REASONS:
        return _REASONS[rule_id]
    if title and title != rule_id:
        return title
    rule = _ruleset().by_id.get(rule_id)
    if rule is not None:
        return rule.title
    return category_label(category) if category else "другая причина"


def action_label(action: str) -> str:
    parts = action.removeprefix("manual:").split("+")
    return ", ".join(_ACTIONS.get(part, "другое действие") for part in parts)


def history_reason(reason: str) -> str:
    return _HISTORY_REASONS.get(reason, reason)


def clip(text: str, limit: int) -> str:
    """Сократить отображаемый текст до экранирования HTML."""
    return text if len(text) <= limit else text[:limit - 1] + "…"
