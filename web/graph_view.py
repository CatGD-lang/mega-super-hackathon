"""Presentation metadata shared by the graph API adapters."""

from functools import lru_cache
from typing import Any

from app.analysis.rules import load_ruleset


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
        return "Классификатор текста"
    return {
        "chat_stopword": "Стоп-слово чата",
        "profile_link_in_name": "Ссылка в имени профиля",
        "profile_spam_words": "Спам-слова в имени профиля",
        "llm_review": "ИИ-проверка: на модерацию",
        "llm_block": "ИИ-проверка: рекомендация блокировки",
    }.get(rule_id, rule_id)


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
