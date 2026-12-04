"""Детектор пересланных сообщений.

Проверяет источник пересылки (forward_from / forward_from_chat / forward_sender_name)
против deny-списка из links_deny.json. Не требует доступа к API — работает с полями Message.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from pathlib import Path

from app.analysis.base import AnalysisInput, Finding
from app.analysis.rules import Rule

DENY_PATH = Path(__file__).parent.parent / "data" / "links_deny.json"


def _load_deny_channels() -> frozenset[str]:
    try:
        data = json.loads(DENY_PATH.read_text(encoding="utf-8"))
        return frozenset(ch.lower() for ch in data.get("channels", []))
    except Exception:
        return frozenset()


DENY_CHANNELS = _load_deny_channels()


class ForwardedDetector:
    name = "forwarded"

    def __init__(self, rules: Iterable[Rule]) -> None:
        self.rules = tuple(rules)
        invalid = [rule.id for rule in self.rules if rule.kind != "deny_source"]
        if invalid:
            raise ValueError(f"forwarded: правила без kind=deny_source: {invalid}")

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        if not content.forwarded:
            return ()

        if not DENY_CHANNELS:
            return ()

        findings: list[Finding] = []

        # Проверяем чат-источник
        source_chat = content.forwarded.get("forward_from_chat")
        if source_chat:
            username = source_chat.get("username")
            title = source_chat.get("title", "")

            for rule in self.rules:
                # Проверяем username канала
                if username and username.lower() in DENY_CHANNELS:
                    findings.append(rule.to_finding(self.name, f"username={username}"))
                    continue
                # Проверяем title канала (частичное совпадение)
                for deny_ch in DENY_CHANNELS:
                    if deny_ch in title.lower():
                        findings.append(rule.to_finding(self.name, f"title={title}"))
                        break

        # Проверяем пользователя-источника (forward_from) — может быть бот/канал
        source_user = content.forwarded.get("forward_from")
        if source_user:
            username = source_user.get("username")
            if username and username.lower() in DENY_CHANNELS:
                for rule in self.rules:
                    findings.append(rule.to_finding(self.name, f"username={username}"))

        # forward_sender_name — скрытый отправитель (нет ID, только имя)
        sender_name = content.forwarded.get("forward_sender_name")
        if sender_name:
            for rule in self.rules:
                for deny_ch in DENY_CHANNELS:
                    if deny_ch in sender_name.lower():
                        findings.append(rule.to_finding(self.name, f"sender_name={sender_name}"))
                        break

        return tuple(findings)