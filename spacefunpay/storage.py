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
import time
from pathlib import Path
from typing import Any


class GoodsStock:
    """Склад товаров одного правила автовыдачи (текстовый файл построчно)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()

    def _read_lines(self) -> list[str]:
        # Правило без файла (бесконечная выдача, $photo) даёт путь-папку
        # (base_dir): склада нет, остаток 0, а не IsADirectoryError.
        if not self.path.is_file():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [line.strip() for line in lines if line.strip()]

    def _write_lines(self, lines: list[str]) -> None:
        if self.path.is_dir():
            raise ValueError("у правила автовыдачи нет файла склада "
                             "(бесконечная выдача без файла)")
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


    def lines(self) -> list[str]:
        """Все строки склада (для выгрузки/поиска в панели)."""
        with self._lock:
            return self._read_lines()

    def remove_at(self, index: int) -> str | None:
        """Удалить строку склада по индексу. Возвращает удалённую строку."""
        with self._lock:
            lines = self._read_lines()
            if not (0 <= index < len(lines)):
                return None
            removed = lines.pop(index)
            self._write_lines(lines)
            return removed

    def find(self, query: str) -> list[tuple[int, str]]:
        """Поиск по складу: (индекс, строка), подстрока без учёта регистра."""
        needle = str(query).strip().casefold()
        if not needle:
            return []
        with self._lock:
            return [(i, line) for i, line in enumerate(self._read_lines())
                    if needle in line.casefold()]


class StateStore:
    """Служебное состояние бота в одном JSON-файле."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "delivered_orders": [],   # ID заказов, которым товар уже выдан
            "greeted_chats": [],      # чаты, где уже здоровались
            "stats": {"orders": 0, "deliveries": 0, "messages": 0, "raises": 0},
            "sales": [],            # журнал продаж для статистики по периодам
            "cooldowns": {},        # чат -> время последнего автоответа
            "low_stock_warned": {}, # правило -> остаток, о котором уже предупреждали
            "seen_reviews": [],     # ID отзывов, о которых уже уведомляли
            "reviewed_orders": [],  # заказы, по которым отзыв уже оставлен
            "started_at": None,     # первый запуск (для аптайма/статистики)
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

    def mark_greeted(self, chat_id: object, ts: float | None = None) -> None:
        """Зафиксировать контакт с чатом.

        Время приветствия пишется только при явном ts (реально отправленное
        приветствие): сам факт первого сообщения кулдаун не запускает.
        """
        with self._lock:
            chats = self._data["greeted_chats"]
            if str(chat_id) not in chats:
                chats.append(str(chat_id))
                del chats[:-5000]
            if ts is not None:
                greeted_at = self._data.setdefault("greeted_at", {})
                greeted_at[str(chat_id)] = float(ts)
            self._save_locked()

    def mark_greeting_sent(self, chat_id: object,
                           ts: float | None = None) -> None:
        self.mark_greeted(chat_id, ts=time.time() if ts is None else ts)

    def greeting_due(self, chat_id: object, cooldown_days: float = 1,
                     only_new_chats: bool = False,
                     now: float | None = None) -> bool:
        """Пора ли здороваться: кулдаун от прошлого приветствия истёк.

        По умолчанию чат не обязан быть новым: здороваемся с любым
        покупателем, но не чаще раза в cooldown_days.
        """
        now = time.time() if now is None else now
        with self._lock:
            seen = str(chat_id) in self._data.get("greeted_chats", [])
            last = float((self._data.get("greeted_at") or {}).get(str(chat_id)) or 0)
        if only_new_chats and seen:
            return False
        if not last:
            return True
        if cooldown_days <= 0:
            return True
        return now - last >= cooldown_days * 86400

    # --- оплаченные заказы по чатам (приветствие после оплаты не шлём) -------
    def mark_chat_paid_order(self, chat_id: object,
                             order_id: object = "",
                             ts: float | None = None) -> None:
        """В чате есть оплаченный, ещё не закрытый заказ покупателя."""
        if chat_id is None:
            return
        with self._lock:
            chats = self._data.setdefault("paid_order_chats", {})
            chats[str(chat_id)] = {
                "order_id": str(order_id or ""),
                "ts": float(ts if ts is not None else time.time()),
            }
            if len(chats) > 5000:
                for key in sorted(chats, key=lambda k: chats[k].get("ts", 0))[:-5000]:
                    del chats[key]
            self._save_locked()

    def clear_chat_paid_order(self, chat_id: object) -> None:
        """Заказ в чате закрыт/возвращён — приветствие снова можно."""
        if chat_id is None:
            return
        with self._lock:
            chats = self._data.setdefault("paid_order_chats", {})
            if str(chat_id) in chats:
                del chats[str(chat_id)]
                self._save_locked()

    def chat_has_paid_order(self, chat_id: object,
                            now: float | None = None,
                            max_age_days: float = 3) -> bool:
        """Есть ли в чате свежий оплаченный заказ.

        Страховка от зависшей записи (событие закрытия потерялось):
        старше max_age_days запись не считается активной.
        """
        if chat_id is None:
            return False
        now = time.time() if now is None else now
        with self._lock:
            record = (self._data.get("paid_order_chats") or {}).get(
                str(chat_id))
        if not isinstance(record, dict):
            return False
        ts = float(record.get("ts") or 0)
        return bool(ts) and now - ts <= max_age_days * 86400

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
    # --- журнал продаж и статистика по периодам --------------------------------
    def record_sale(self, order_id: Any, price: Any, currency: str = "",
                    title: str = "", buyer: str = "", status: str = "",
                    ts: float | None = None) -> None:
        """Записать продажу в журнал (один заказ — одна запись, статус обновляется)."""
        try:
            amount = float(price or 0)
        except (TypeError, ValueError):
            amount = 0.0
        with self._lock:
            sales = self._data.setdefault("sales", [])
            for record in sales:
                if str(record.get("order_id")) == str(order_id):
                    if status:
                        record["status"] = status
                    self._save_locked()
                    return
            sales.append({
                "order_id": str(order_id),
                "ts": float(ts if ts is not None else time.time()),
                "price": amount,
                "currency": str(currency or ""),
                "title": str(title or ""),
                "buyer": str(buyer or ""),
                "status": str(status or ""),
            })
            del sales[:-10000]
            self._save_locked()

    def sales_since(self, since_ts: float) -> dict[str, Any]:
        """Сводка продаж с момента since_ts: число заказов и выручка по валютам.

        Возвраты (REFUNDED) в выручку не входят.
        """
        with self._lock:
            records = [r for r in self._data.get("sales", [])
                       if float(r.get("ts") or 0) >= since_ts
                       and str(r.get("status") or "").upper() != "REFUNDED"]
        by_currency: dict[str, float] = {}
        for record in records:
            currency = str(record.get("currency") or "₽")
            by_currency[currency] = by_currency.get(currency, 0.0) + float(record.get("price") or 0)
        return {"orders": len(records), "revenue": by_currency}

    # --- кулдауны автоответчика ---------------------------------------------------
    def cooldown_left(self, chat_id: Any, cooldown_seconds: float,
                      now: float | None = None) -> float:
        if cooldown_seconds <= 0:
            return 0.0
        now = time.time() if now is None else now
        with self._lock:
            last = float((self._data.get("cooldowns") or {}).get(str(chat_id)) or 0)
        return max(0.0, last + cooldown_seconds - now)

    def mark_cooldown(self, chat_id: Any, now: float | None = None) -> None:
        with self._lock:
            cooldowns = self._data.setdefault("cooldowns", {})
            cooldowns[str(chat_id)] = float(now if now is not None else time.time())
            if len(cooldowns) > 5000:  # чистим самые старые
                for key in sorted(cooldowns, key=cooldowns.get)[:-5000]:
                    del cooldowns[key]
            self._save_locked()

    # --- предупреждения о низком остатке --------------------------------------------
    def low_stock_should_warn(self, rule_key: str, remaining: int,
                              threshold: int) -> bool:
        """Предупреждать один раз при падении остатка до порога и ниже;
        после пополнения выше порога предупреждение снова вооружено."""
        with self._lock:
            warned = self._data.setdefault("low_stock_warned", {})
            if remaining > threshold:
                if rule_key in warned:
                    del warned[rule_key]
                    self._save_locked()
                return False
            if warned.get(rule_key) == remaining:
                return False
            warned[rule_key] = remaining
            self._save_locked()
            return True

    # --- подтверждение заказа (ответ покупателю один раз) -------------------------
    def is_order_confirmed(self, order_id: object) -> bool:
        with self._lock:
            return str(order_id) in self._data.get("confirmed_orders", [])

    def mark_order_confirmed(self, order_id: object) -> None:
        with self._lock:
            orders = self._data.setdefault("confirmed_orders", [])
            if str(order_id) not in orders:
                orders.append(str(order_id))
                del orders[:-5000]
                self._save_locked()

    # --- отзывы ------------------------------------------------------------------------
    def is_review_seen(self, review_id: Any) -> bool:
        with self._lock:
            return str(review_id) in self._data.get("seen_reviews", [])

    def mark_review_seen(self, review_id: Any) -> None:
        with self._lock:
            seen = self._data.setdefault("seen_reviews", [])
            if str(review_id) not in seen:
                seen.append(str(review_id))
                del seen[:-5000]
                self._save_locked()

    def has_order_review(self, order_id: object) -> bool:
        """Отзыв по заказу уже был (NEW_FEEDBACK/FEEDBACK_CHANGED)."""
        if order_id in (None, ""):
            return False
        with self._lock:
            return str(order_id) in self._data.get("reviewed_orders", [])

    def mark_order_reviewed(self, order_id: object) -> None:
        if order_id in (None, ""):
            return
        with self._lock:
            orders = self._data.setdefault("reviewed_orders", [])
            if str(order_id) not in orders:
                orders.append(str(order_id))
                del orders[:-5000]
                self._save_locked()

    # --- команды продавца / сообщение после оплаты (один раз) -----------------------
    def _seen_in(self, key: str, value: object) -> bool:
        with self._lock:
            return str(value) in self._data.get(key, [])

    def _mark_seen(self, key: str, value: object) -> None:
        with self._lock:
            items = self._data.setdefault(key, [])
            if str(value) not in items:
                items.append(str(value))
                del items[:-5000]
                self._save_locked()

    def is_seller_command_seen(self, message_id: object) -> bool:
        return self._seen_in("seller_command_messages", message_id)

    def mark_seller_command_seen(self, message_id: object) -> None:
        self._mark_seen("seller_command_messages", message_id)

    def is_paid_message_sent(self, order_id: object) -> bool:
        return self._seen_in("paid_message_orders", order_id)

    def mark_paid_message_sent(self, order_id: object) -> None:
        self._mark_seen("paid_message_orders", order_id)

    def is_tg_username_sent(self, order_id: object) -> bool:
        return self._seen_in("tg_username_orders", order_id)

    def mark_tg_username_sent(self, order_id: object) -> None:
        self._mark_seen("tg_username_orders", order_id)

    # --- ИИ-помощник в чатах (#ai): выключенные чаты ----------------------
    def ai_chat_enabled(self, chat_id: object) -> bool:
        """ИИ в чате включён, пока продавец не написал #aioff."""
        with self._lock:
            return str(chat_id) not in self._data.get(
                "ai_chat_disabled", [])

    def set_ai_chat_enabled(self, chat_id: object, enabled: bool) -> None:
        with self._lock:
            disabled = self._data.setdefault("ai_chat_disabled", [])
            key = str(chat_id)
            if enabled and key in disabled:
                disabled.remove(key)
                self._save_locked()
            elif not enabled and key not in disabled:
                disabled.append(key)
                del disabled[:-5000]
                self._save_locked()


    # --- аптайм --------------------------------------------------------------------------
    def mark_started(self, ts: float | None = None) -> float:
        with self._lock:
            if not self._data.get("started_at"):
                self._data["started_at"] = float(ts if ts is not None else time.time())
                self._save_locked()
            return float(self._data["started_at"])

