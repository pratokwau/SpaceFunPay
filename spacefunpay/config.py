"""Конфигурация SpaceFunPay: один JSON-файл, человекочитаемый и правится руками.

Структура (см. также ``config.example.json`` в корне репозитория)::

    {
      "funpay":   {"golden_key": "...", "user_agent": "...", "proxy": null,
                   "locale": "ru", "requests_delay": 6},
      "telegram": {"token": "...", "admin_ids": [123], "notification_chat_ids": []},
      "modules":  {"auto_delivery": true, "auto_response": true, "auto_raise": true,
                   "always_online": true, "greeting": false,
                   "restore_lots": true, "deactivate_empty": true},
      "raise":    {"check_interval_seconds": 300, "min_interval_seconds": 3600,
                   "exclude_category_ids": []},
      "delivery": {"rules": [...]},
      "auto_response": {"greeting_text": "...", "rules": [...]},
      "notifications": {"new_order": true, "new_message": true,
                        "delivery": true, "raise": true, "order_status": true}
    }

Правила автовыдачи и автоответов живут прямо в конфиге: так панель в Telegram
и ручная правка файла не расходятся между собой.
"""
from __future__ import annotations

import copy
import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "funpay": {
        "golden_key": "",
        "user_agent": "",
        "proxy": None,
        "locale": "ru",
        "requests_delay": 6,
    },
    "telegram": {
        "token": "",
        "admin_ids": [],
        "notification_chat_ids": [],
    },
    "modules": {
        "auto_delivery": True,
        "auto_response": True,
        "auto_raise": True,
        "always_online": True,
        "greeting": False,
        "restore_lots": True,
        "deactivate_empty": True,
    },
    "raise": {
        "check_interval_seconds": 300,
        "min_interval_seconds": 3600,
        "exclude_category_ids": [],
    },
    "delivery": {
        # Правило: {"name": "...", "subcategory_id": 123|null, "lot_id": 456|null,
        #           "description_contains": "..."|null, "goods_file": "goods/xxx.txt",
        #           "template": "... $goods ...", "enabled": true}
        "rules": [],
        "out_of_stock_template": (
            "Здравствуйте, $username! Товар по заказу #$order_id временно закончился. "
            "Продавец уже получил уведомление и скоро всё решит."
        ),
    },
    "auto_response": {
        "greeting_text": "Здравствуйте, $username! Чем могу помочь?",
        # Правило: {"trigger": "привет", "mode": "exact"|"contains",
        #           "response": "...", "enabled": true}
        "rules": [],
    },
    "notifications": {
        "new_order": True,
        "new_message": True,
        "delivery": True,
        "raise": True,
        "order_status": True,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


@dataclass
class Config:
    """Обёртка над словарём конфига с сохранением в файл."""

    path: Path
    data: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_CONFIG))
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # --- загрузка / сохранение -------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "Config":
        path = Path(path)
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"Конфиг {path} должен быть JSON-объектом.")
            data = _deep_merge(DEFAULT_CONFIG, raw)
        else:
            data = copy.deepcopy(DEFAULT_CONFIG)
        return cls(path=path, data=data)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)  # в конфиге golden_key и токен бота
            except OSError:
                pass

    # --- доступ к секциям ------------------------------------------------------
    def section(self, name: str) -> dict[str, Any]:
        value = self.data.setdefault(name, {})
        if not isinstance(value, dict):
            raise ValueError(f"Секция конфига {name!r} должна быть объектом.")
        return value

    @property
    def golden_key(self) -> str:
        return str(self.section("funpay").get("golden_key") or "").strip()

    @property
    def user_agent(self) -> str:
        return str(self.section("funpay").get("user_agent") or "").strip()

    @property
    def proxy(self) -> dict[str, str] | None:
        proxy = self.section("funpay").get("proxy")
        if not proxy:
            return None
        if isinstance(proxy, str):
            return {"http": proxy, "https": proxy}
        if isinstance(proxy, dict):
            return {str(k): str(v) for k, v in proxy.items() if v} or None
        return None

    @property
    def locale(self) -> str:
        locale = str(self.section("funpay").get("locale") or "ru").lower()
        return locale if locale in ("ru", "en", "uk") else "ru"

    @property
    def requests_delay(self) -> float:
        try:
            return max(1.0, float(self.section("funpay").get("requests_delay") or 6))
        except (TypeError, ValueError):
            return 6.0

    @property
    def telegram_token(self) -> str:
        return str(self.section("telegram").get("token") or "").strip()

    @property
    def admin_ids(self) -> list[int]:
        return _int_list(self.section("telegram").get("admin_ids"))

    @property
    def notification_chat_ids(self) -> list[int]:
        ids = _int_list(self.section("telegram").get("notification_chat_ids"))
        # Если отдельные чаты уведомлений не заданы — шлём админам в личку.
        return ids or self.admin_ids

    def module_enabled(self, name: str) -> bool:
        return bool(self.section("modules").get(name, False))

    def set_module(self, name: str, enabled: bool) -> None:
        with self._lock:
            self.section("modules")[name] = bool(enabled)
            self.save()

    def notification_enabled(self, name: str) -> bool:
        return bool(self.section("notifications").get(name, True))

    # --- проверка готовности ---------------------------------------------------
    def problems(self) -> list[str]:
        """Чего не хватает для запуска (пустой список — можно стартовать)."""
        problems: list[str] = []
        if not self.golden_key:
            problems.append("не задан funpay.golden_key")
        if not self.user_agent:
            problems.append("не задан funpay.user_agent")
        if not self.telegram_token:
            problems.append("не задан telegram.token")
        if not self.admin_ids:
            problems.append("не задан ни один telegram.admin_ids")
        return problems

    @property
    def is_ready(self) -> bool:
        return not self.problems()


def _int_list(value: Any) -> list[int]:
    result: list[int] = []
    for item in value or []:
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return result
