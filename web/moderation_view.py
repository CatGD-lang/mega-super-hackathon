"""Readable moderation labels for both web API adapters; preserve raw codes."""

from functools import lru_cache
from typing import Any

from app.analysis.rules import load_ruleset

_ACTIONS = {
    "allow": "Разрешение сообщения",
    "review": "Отправка на проверку",
    "block": "Блокировка",
    "delete": "Удаление сообщения",
    "warn": "Предупреждение",
    "mute": "Запрет писать в чат",
    "kick": "Исключение из чата",
    "ban": "Блокировка участника",
    "unwarn": "Снятие предупреждения",
    "unmute": "Снятие запрета писать",
    "unban": "Разблокировка участника",
    "unmuteall": "Снятие запрета писать у всех",
    "unbanall": "Разблокировка всех участников",
    "keep": "Сообщение оставлено в чате",
    "whitelist": "Добавление в список исключений",
    "notify_admins": "Уведомление администраторов",
    "send_help": "Отправка информации о помощи",
    "report": "Жалоба участника",
    "none": "Без действий",
}


def js_safe_id(value: int | None) -> int | str | None:
    return str(value) if type(value) is int and abs(value) > 2**53 - 1 else value


def platform_view(item: dict[str, Any]) -> dict[str, Any]:
    """Decorate SQLite rows without changing legacy Telegram field types."""
    platform = item.get("platform", "telegram")
    item["platform"] = platform
    item["platform_label"] = "VK" if platform == "vk" else "Telegram"
    if platform == "vk":
        user_id = item.get("user_id")
        if type(user_id) is int and user_id > 0:
            item["profile_url"] = f"https://vk.com/id{user_id}"
        for key, value in item.items():
            if key == "id" or key.endswith("_id") or key == "added_by":
                item[key] = js_safe_id(value)
    return item


def action_label(action: str | None) -> str | None:
    if not action:
        return None
    prefix, _, detail = action.partition(":")
    if prefix == "manual":
        label = _ACTIONS.get(detail)
        return f"Решение модератора: {label.lower()}" if label else "Решение модератора"
    if prefix == "lockdown":
        return {
            "ro": "Запрет писать в чат для всех",
            "rooff": "Снятие общего запрета писать",
            "raid": "Включение защиты от массовых вступлений",
            "raidoff": "Выключение защиты от массовых вступлений",
            "raidkick": "Исключение участника системой защиты",
        }.get(detail, "Изменение режима защиты чата")
    if prefix == "staff":
        return "Изменение роли в команде чата"
    parts = action.replace(",", "+").split("+")  # Older events used commas.
    return ", ".join(_ACTIONS.get(part.strip(), "Действие не уточнено") for part in parts)


@lru_cache(maxsize=1)
def _rule_labels() -> dict[str, str]:
    try:
        return {rule.id: rule.title for rule in load_ruleset().rules}
    except (OSError, ValueError, KeyError):
        return {}


def _rule_title(rule_id: str, labels: dict[str, str]) -> str:
    if rule_id in labels:
        return labels[rule_id]
    if rule_id.startswith("classifier_"):
        return "Автоматическая проверка текста"
    if rule_id == "manual" or rule_id.startswith("manual_"):
        return "Решение модератора"
    if rule_id.startswith("staff_"):
        return "Изменение роли в команде чата"
    if rule_id.startswith("lockdown_"):
        return "Защита чата"
    return {
        "user_report": "Жалоба участника",
        "chat_stopword": "Стоп-слово чата",
        "profile_link_in_name": "Ссылка в имени профиля",
        "profile_spam_words": "Спам-слова в имени профиля",
        "llm_review": "ИИ-проверка: на модерацию",
        "llm_block": "ИИ-проверка: рекомендация блокировки",
    }.get(rule_id, "Правило без описания")


def events_view(data: dict[str, Any]) -> dict[str, Any]:
    labels = _rule_labels()
    return {
        **data,
        "items": [
            {
                **item,
                "action_label": action_label(item.get("action")),
                "rule_title": _rule_title(item["rule_id"], labels) if item.get("rule_id") else None,
            }
            for item in data["items"]
        ],
    }


def rules_view(data: dict[str, Any]) -> dict[str, Any]:
    labels = _rule_labels()
    return {
        **data,
        "top_rules": [
            {**rule, "title": _rule_title(rule["rule_id"], labels)}
            for rule in data["top_rules"]
        ],
    }


def graph_view(data: dict[str, Any]) -> dict[str, Any]:
    labels = _rule_labels()
    return {
        **data,
        "nodes": [
            {**node, "title": _rule_title(node["label"], labels)}
            if node["type"] == "rule" else node
            for node in data["nodes"]
        ],
    }
