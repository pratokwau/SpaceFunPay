"""Автоответчик: правила «триггер → ответ» с переменными в шаблоне."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from . import templates


@dataclass
class AutoResponseRule:
    trigger: str
    response: str
    mode: str = "exact"  # "exact" — сообщение целиком, "contains" — подстрока
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AutoResponseRule":
        mode = str(data.get("mode") or "exact").lower()
        return cls(
            trigger=str(data.get("trigger") or "").strip(),
            response=str(data.get("response") or ""),
            mode=mode if mode in ("exact", "contains") else "exact",
            enabled=bool(data.get("enabled", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger,
            "mode": self.mode,
            "response": self.response,
            "enabled": self.enabled,
        }

    def matches(self, text: str | None) -> bool:
        if not self.enabled or not self.trigger or not text:
            return False
        message = text.strip().casefold()
        trigger = self.trigger.strip().casefold()
        if self.mode == "contains":
            return trigger in message
        return message == trigger


def find_rule(rules: Iterable[AutoResponseRule], text: str | None) -> AutoResponseRule | None:
    """Первое сработавшее правило (порядок в конфиге = приоритет)."""
    for rule in rules:
        if rule.matches(text):
            return rule
    return None


def build_reply(
    rules: Iterable[AutoResponseRule],
    text: str | None,
    values: Mapping[str, object] | None = None,
) -> str | None:
    """Готовый текст автоответа или ``None``, если ни одно правило не сработало."""
    rule = find_rule(rules, text)
    if rule is None:
        return None
    return templates.render(rule.response, values)
