"""Хранилища SpaceFunPay: склад товаров и служебное состояние.

Склад — обычный текстовый файл: одна строка = одна единица товара
(ключ, аккаунт, код и т.п.). Выдача забирает строки сверху и сразу
переписывает файл, поэтому перезапуск бота не выдаст товар дважды.

Состояние (выданные заказы, поздоровавшиеся чаты, счётчики) — JSON-файл
в ``storage/state.json``.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any


class GoodsStock:
    """Склад товаров одного правила автовыдачи (текстовый файл построчно)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()

    def _read_lines(self) -> list[str]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [line.strip() for line in lines if line.strip()]

    def _write_lines(self, lines: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def count(self) -> int:
        with self._lock:
            return len(self._read_lines())

    def peek(self, amount: int = 1) -> list[str]:
        """Посмотреть первые ``amount`` товаров, не забирая их."""
        with self._lock:
            return self._read_lines()[: max(0, amount)]

    def add(self, items: list[str]) -> int:
        """Добавить товары в конец склада. Возвращает, сколько добавлено."""
        cleaned = [str(item).strip() for item in items if str(item).strip()]
        if not cleaned:
            return 0
        with self._lock:
            lines = self._read_lines()
            lines.extend(cleaned)
            self._write_lines(lines)
        return len(cleaned)

    def take(self, amount: int = 1) -> list[str]:
        """Забрать ``amount`` товаров со склада.

        Если товара не хватает, возвращается пустой список и склад не
        меняется: частичная выдача покупателю хуже, чем честное
        «товар закончился» админу.
        """
        amount = max(1, int(amount))
        with self._lock:
            lines = self._read_lines()
            if len(lines) < amount:
                return []
            taken, rest = lines[:amount], lines[amount:]
            self._write_lines(rest)
            return taken

    def put_back(self, items: list[str]) -> None:
        """Вернуть товары на склад (например, сообщение покупателю не ушло)."""
        cleaned = [str(item).strip() for item in items if str(item).strip()]
        if not cleaned:
            return
        with self._lock:
            self._write_lines(cleaned + self._read_lines())


class StateStore:
    """Служебное состояние бота в одном JSON-файле."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "delivered_orders": [],   # ID заказов, которым товар уже выдан
            "greeted_chats": [],      # чаты, где уже здоровались
            "stats": {"orders": 0, "deliveries": 0, "messages": 0, "raises": 0},
        }
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data.update(loaded)
            except (ValueError, OSError):
                pass  # битое состояние не должно ронять бота

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    # --- выданные заказы -------------------------------------------------------
    def is_delivered(self, order_id: str) -> bool:
        with self._lock:
            return str(order_id) in self._data["delivered_orders"]

    def mark_delivered(self, order_id: str) -> None:
        with self._lock:
            orders = self._data["delivered_orders"]
            if str(order_id) not in orders:
                orders.append(str(order_id))
                # Не даём файлу расти бесконечно: храним последние 5000 заказов.
                del orders[:-5000]
                self._save_locked()

    # --- приветствия -----------------------------------------------------------
    def is_greeted(self, chat_id: object) -> bool:
        with self._lock:
            return str(chat_id) in self._data["greeted_chats"]

    def mark_greeted(self, chat_id: object) -> None:
        with self._lock:
            chats = self._data["greeted_chats"]
            if str(chat_id) not in chats:
                chats.append(str(chat_id))
                del chats[:-5000]
                self._save_locked()

    # --- счётчики --------------------------------------------------------------
    def bump(self, name: str, amount: int = 1) -> int:
        with self._lock:
            stats = self._data.setdefault("stats", {})
            stats[name] = int(stats.get(name, 0)) + amount
            self._save_locked()
            return stats[name]

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {str(k): int(v) for k, v in self._data.get("stats", {}).items()}
