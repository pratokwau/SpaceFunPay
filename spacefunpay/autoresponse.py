"""Автоответчик: правила «триггер → ответ» с переменными в шаблоне."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0

from . import templates


@dataclass
class AutoResponseRule:
    trigger: str
    response: str
    mode: str = "exact"  # "exact" — сообщение целиком, "contains" — подстрока
    enabled: bool = True
    cooldown_seconds: int = 0   # пауза между срабатываниями в одном чате (0 = общая)
    only_first: bool = False    # только на первое сообщение чата
    notify: bool = True         # уведомлять админа о срабатывании команды
    notification_text: str = "" # свой текст уведомления (пусто = стандартный)
    allow_system: bool = False  # срабатывать на системные сообщения FunPay

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AutoResponseRule":
        mode = str(data.get("mode") or "exact").lower()
        return cls(
            trigger=str(data.get("trigger") or "").strip(),
            response=str(data.get("response") or ""),
            mode=mode if mode in ("exact", "contains") else "exact",
            enabled=bool(data.get("enabled", True)),
            cooldown_seconds=_int(data.get("cooldown_seconds")),
            only_first=bool(data.get("only_first", False)),
            notify=bool(data.get("notify", True)),
            notification_text=str(data.get("notification_text") or ""),
            allow_system=bool(data.get("allow_system", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger,
            "mode": self.mode,
            "response": self.response,
            "enabled": self.enabled,
            "cooldown_seconds": self.cooldown_seconds,
            "only_first": self.only_first,
            "notify": self.notify,
            "notification_text": self.notification_text,
            "allow_system": self.allow_system,
        }

    def matches(self, text: str | None) -> bool:
        if not self.enabled or not self.trigger or not text:
            return False
        message = text.strip().casefold()
        # Сет команд через "|": "привет|здравствуйте|добрый день".
        triggers = [t.strip().casefold() for t in self.trigger.split("|") if t.strip()]
        if self.mode == "contains":
            return any(trigger in message for trigger in triggers)
        return message in triggers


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
