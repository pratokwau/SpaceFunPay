"""Встроенные модули SpaceFunPay (бывшие плагины Cardinal, написаны с нуля).

Сюда переехали по функционалу, но собственным кодом:
- напоминание подтвердить заказ (confirm reminder);
- повторные напоминания об отзыве (review reminder; разовая просьба после
  подтверждения уже есть как order_confirm_reply, здесь только повторы);
- авто-возврат заказа покупателя из чёрного списка + ЧС за низкую оценку
  (autoback; возврат за отзыв сознательно НЕ автоматизируется);
- ограничения рейтинга SRAS (sras info);
- старые неподтверждённые заказы (list old orders);
- расширенная статистика профиля (adv profile stat);
- демпинг/оптимизатор цен (price optimizer): мониторинг конкурентов,
  правила мин/макс/шаг по лотам; по умолчанию только уведомления,
  цены меняет только после явного включения автоцен в панели.

Безопасность: всё, что трогает деньги/цены/сообщения покупателям,
по умолчанию выключено. Состояние переживает рестарт (storage/native_modules.json),
долгая работа — в фоновом потоке, ошибки логируются и бота не роняют.
"""
from __future__ import annotations

import html
import json
import logging
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import templates

logger = logging.getLogger("spacefunpay.native")

DEFAULT_NATIVE: dict[str, Any] = {
    "confirm_reminder": {
        "enabled": True,
        "delay_hours": 12,
        "template": (
            "⚠️ Напоминание: заказ всё ещё не подтверждён!\n\n"
            "Прошло более $delay часов с момента выполнения вашего заказа.\n"
            "Пожалуйста, подтвердите получение, чтобы сделка успешно завершилась.\n\n"
            "🔗 Подтвердить заказ: https://funpay.com/orders/$order_id\n\n"
            "Если всё в порядке — просто нажмите «Подтвердить выполнение "
            "заказа», это займёт пару секунд 🙌🏻"
        ),
        "notify_admin": True,
    },
    "review_reminder": {
        "enabled": False,          # повторы; первая просьба — order_confirm_reply
        "attempts": 1,             # сколько повторных напоминаний максимум
        "interval_hours": 24,
        "template": (
            "💫 ▸ Буду очень благодарен, если оставите отзыв к нашему заказу. "
            "Это поможет мне в работе и будет полезно будущим покупателям"
        ),
        "min_amount": 1,
        "max_amount": 100000,
        "ignore_list": [],
    },
    "auto_refund": {
        "enabled": False,
        "blacklist_refund": False,     # возврат заказа покупателя из ЧС
        "blacklist_max_amount": 0,     # потолок суммы возврата, 0 = не задан
        "blacklist_message": (
            "❌ Так как Вы в чёрном списке у продавца, ваша покупка была "
            "автоматически возвращена на ваш баланс\n"
            "————————————"
        ),
        "add_blacklist_max_stars": 0,  # ЧС за отзыв <= N звёзд, 0 = выключено
    },
    "sras": {"notify": False},
    "old_orders": {"threshold_hours": 24},
    "price_optimizer": {
        "enabled": False,
        "mode": "notify",          # notify | auto (auto — менять цены)
        "interval_minutes": 60,
        "competitors_limit": 10,
        "notify_admin": True,
    },
}


def _enum_name(value: Any) -> str:
    name = getattr(value, "name", None)
    return str(name if name is not None else (value or "")).upper()


def _price(order: Any) -> float:
    try:
        return float(getattr(order, "price", getattr(order, "sum", 0)) or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_sras_html(text: str) -> dict[str, int]:
    """Ограничения SRAS из HTML: {ссылка раздела: допустимые звёзды}.

    Защитный парсинг без bs4: строки таблицы со ссылкой на раздел
    (lots/<id>/ или chips/<id>/) и числом звёзд рядом.
    """
    result: dict[str, int] = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", text or "", re.S | re.I):
        link = re.search(r'href="[^"]*/(lots|chips)/(\d+)/?"', row)
        if not link:
            continue
        stars = re.findall(r"(\d)\s*(?:⭐|зв)", row)
        if not stars:
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
            nums = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
            nums = [n for n in nums if re.fullmatch(r"[1-5]", n)]
            stars = nums[-1:] if nums else []
        if stars:
            result[f"{link.group(1)}/{link.group(2)}"] = int(stars[-1])
    return result


def trigger_matches(triggers: str, title: str) -> bool:
    """Совпадение названия лота конкурента с ключевыми словами правила.

    Формат из старых правил: запятая разделяет альтернативы, «|» внутри
    альтернативы — обязательные части («60 | алмазов» = в названии есть
    и «60», и «алмазов»). Без учёта регистра.
    """
    title_low = (title or "").casefold()
    alternatives = [a.strip() for a in (triggers or "").split(",")
                    if a.strip()]
    if not alternatives:
        return False
    for alternative in alternatives:
        parts = [p.strip().casefold() for p in alternative.split("|")
                 if p.strip()]
        if parts and all(part in title_low for part in parts):
            return True
    return False


def target_price(competitor_price: float | None, rule: dict[str, Any],
                 current_price: float | None) -> float | None:
    """Целевая цена по правилу демпинга или None, если менять не надо.

    Подрезаем самого дешёвого подходящего конкурента на шаг, но не ниже
    min_price и не выше max_price; без конкурентов — поднимаемся к max,
    если он задан осмысленно (< 99999). Округление к rounding.
    """
    step = float(rule.get("price_step") or 0.01)
    floor = float(rule.get("min_price") or 0)
    cap = float(rule.get("max_price") or 0)
    rounding = float(rule.get("rounding") or 0.01) or 0.01
    if competitor_price is not None:
        target = competitor_price - step
    elif cap and cap < 99999:
        target = cap
    else:
        return None
    if floor:
        target = max(target, floor)
    if cap:
        target = min(target, cap)
    target = round(math.floor(target / rounding) * rounding, 2)
    if floor and target < floor:
        target = round(floor, 2)
    if current_price is not None and abs(target - float(current_price)) < 0.005:
        return None
    return target


class NativeModules:
    """Фоновые встроенные модули; движок отдаёт события, панель — настройки."""

    def __init__(self, base_dir: str | Path, config: Any,
                 notify: Callable[..., Any] | None = None):
        self.base_dir = Path(base_dir)
        self.config = config
        self._notify = notify or (lambda *a, **k: None)
        self.engine: Any = None          # FunPayEngine (app)
        self.state_path = self.base_dir / "storage" / "native_modules.json"
        self.rules_path = self.base_dir / "storage" / "price_optimizer.json"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_price_cycle = 0.0
        self._last_sras_check = 0.0
        self._old_orders_cache: tuple[float, str] | None = None
        self._stats_cache: tuple[float, str] | None = None
        self.state: dict[str, Any] = {
            "confirm_queue": {},     # order_id -> {chat_id, buyer, due, title}
            "review_queue": {},      # order_id -> {chat_id, buyer, due, sent}
            "refund_attempted": [],
            "sras_snapshot": None,
            "price_last": {},        # lot_id -> {price, competitor, at}
        }
        self.load_state()

    # --- настройки -------------------------------------------------------------
    def settings(self, name: str) -> dict[str, Any]:
        raw = self.config.section("native").get(name)
        merged = dict(DEFAULT_NATIVE.get(name) or {})
        if isinstance(raw, dict):
            merged.update(raw)
        return merged

    def set_setting(self, name: str, key: str, value: Any) -> None:
        with self.config._lock:
            section = self.config.section("native").setdefault(name, {})
            if not isinstance(section, dict):
                section = {}
                self.config.section("native")[name] = section
            section[key] = value
            self.config.save()

    def toggle(self, name: str, key: str = "enabled") -> bool:
        value = not bool(self.settings(name).get(key))
        self.set_setting(name, key, value)
        return value

    # --- состояние ---------------------------------------------------------------
    def load_state(self) -> None:
        try:
            if self.state_path.exists():
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in self.state:
                        if key in data:
                            self.state[key] = data[key]
        except Exception:  # noqa: BLE001
            logger.warning("Состояние встроенных модулей не прочиталось",
                           exc_info=True)

    def save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception:  # noqa: BLE001
            logger.warning("Состояние встроенных модулей не сохранилось",
                           exc_info=True)

    def price_rules(self) -> dict[str, Any]:
        try:
            if self.rules_path.exists():
                data = json.loads(self.rules_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            logger.warning("Правила демпинга не прочитались", exc_info=True)
        return {}

    def save_price_rules(self, rules: dict[str, Any]) -> None:
        self.rules_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.rules_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.rules_path)

    # --- доступ к движку ---------------------------------------------------------
    @property
    def account(self) -> Any:
        return getattr(self.engine, "account", None)

    def _send(self, chat_id: Any, text: str) -> bool:
        handler = getattr(self.engine, "handler", None)
        if handler is None or chat_id is None:
            return False
        try:
            handler.send_to_buyer(int(chat_id), text)
            return True
        except Exception:  # noqa: BLE001
            logger.warning("Встроенный модуль: сообщение в чат %s не ушло",
                           chat_id, exc_info=True)
            return False

    def _notify_admin(self, text: str, **kwargs: Any) -> None:
        try:
            self._notify(text, **kwargs)
        except Exception:  # noqa: BLE001
            logger.debug("Уведомление встроенного модуля не ушло",
                         exc_info=True)

    # --- события движка ------------------------------------------------------------
    def on_new_order(self, order: Any) -> None:
        status = _enum_name(getattr(order, "status", None))
        order_id = str(getattr(order, "id", "") or "")
        if not order_id:
            return
        # Авто-возврат заказа покупателя из чёрного списка.
        self._maybe_blacklist_refund(order)
        # Напоминание подтвердить: таймер от оплаты (как в плагине).
        cfg = self.settings("confirm_reminder")
        if cfg.get("enabled") and status in ("PAID", ""):
            delay = max(1, int(cfg.get("delay_hours") or 12)) * 3600
            with self._lock:
                self.state["confirm_queue"][order_id] = {
                    "chat_id": getattr(order, "chat_id", None),
                    "buyer": str(getattr(order, "buyer_username", "") or ""),
                    "due": time.time() + delay,
                    "title": str(getattr(order, "title", "") or ""),
                }
                self.save_state()

    def on_order_status(self, order: Any) -> None:
        status = _enum_name(getattr(order, "status", None))
        order_id = str(getattr(order, "id", "") or "")
        if not order_id:
            return
        if status in ("CLOSED", "REFUNDED", "PARTIALLY_REFUNDED"):
            with self._lock:
                self.state["confirm_queue"].pop(order_id, None)
                if status != "CLOSED":
                    self.state["review_queue"].pop(order_id, None)
                self.save_state()
        if status == "CLOSED":
            cfg = self.settings("review_reminder")
            price = _price(order)
            buyer = str(getattr(order, "buyer_username", "") or "")
            if (cfg.get("enabled") and int(cfg.get("attempts") or 0) > 0
                    and float(cfg.get("min_amount") or 0) <= price
                    <= float(cfg.get("max_amount") or 10 ** 9)
                    and buyer.casefold() not in
                    [str(x).casefold() for x in cfg.get("ignore_list") or []]):
                interval = max(1, int(cfg.get("interval_hours") or 24)) * 3600
                with self._lock:
                    self.state["review_queue"][order_id] = {
                        "chat_id": getattr(order, "chat_id", None),
                        "buyer": buyer,
                        "due": time.time() + interval,
                        "sent": 0,
                        "price": price,
                    }
                    self.save_state()

    def on_review(self, review: Any) -> None:
        order_id = str(getattr(review, "order_id", "") or "")
        if order_id:
            with self._lock:
                if self.state["review_queue"].pop(order_id, None) is not None:
                    self.save_state()
        # ЧС за низкую оценку (если включено явно).
        cfg = self.settings("auto_refund")
        max_stars = int(cfg.get("add_blacklist_max_stars") or 0)
        if not cfg.get("enabled") or max_stars <= 0:
            return
        try:
            stars = int(float(getattr(review, "stars",
                                      getattr(review, "rating", 0)) or 0))
        except (TypeError, ValueError):
            stars = 0
        username = str(getattr(review, "buyer_username", None)
                       or getattr(review, "author", "") or "")
        if not username or stars <= 0 or stars > max_stars:
            return
        if self.config.is_blacklisted(username,
                                      getattr(review, "buyer_id", None)):
            return
        with self.config._lock:
            names = self.config.section("blacklist").setdefault(
                "usernames", [])
            if username not in names:
                names.append(username)
            self.config.save()
        logger.info("Авто-возврат: %s добавлен в ЧС за отзыв %s★",
                    username, stars)
        self._notify_admin(
            f"🚫 <b>{html.escape(username)}</b> добавлен в чёрный список "
            f"за отзыв {stars}★ (встроенный модуль). Убрать: /unban "
            f"{html.escape(username)}", kind="review")

    def _maybe_blacklist_refund(self, order: Any) -> None:
        cfg = self.settings("auto_refund")
        if not cfg.get("enabled") or not cfg.get("blacklist_refund"):
            return
        order_id = str(getattr(order, "id", "") or "")
        buyer = str(getattr(order, "buyer_username", "") or "")
        if not order_id or not self.config.is_blacklisted(
                buyer, getattr(order, "buyer_id", None)):
            return
        if _enum_name(getattr(order, "status", None)) not in ("PAID", ""):
            return
        price = _price(order)
        cap = float(cfg.get("blacklist_max_amount") or 0)
        if cap <= 0 or price > cap:
            self._notify_admin(
                f"🚫 Заказ #{html.escape(order_id)} от покупателя из ЧС "
                f"({html.escape(buyer)}, {price:g}) — авто-возврат не "
                "сделан: сумма выше заданного потолка. Вернуть вручную "
                "кнопкой в уведомлении о заказе.",
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="new_order", order_id=order_id)
            return
        if getattr(order, "order_secrets", None):
            return  # автовыдача уже могла уйти — деньги не трогаем
        with self._lock:
            if order_id in self.state["refund_attempted"]:
                return
            self.state["refund_attempted"].append(order_id)
            self.state["refund_attempted"] = \
                self.state["refund_attempted"][-500:]
            self.save_state()
        engine = self.engine
        if engine is None or self.account is None:
            return
        try:
            engine.refund(order_id)
        except Exception:  # noqa: BLE001
            logger.warning("Авто-возврат заказа %s не удался", order_id,
                           exc_info=True)
            self._notify_admin(
                f"❌ Авто-возврат заказа #{html.escape(order_id)} "
                f"({html.escape(buyer)}) не удался — верните вручную.",
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="new_order", order_id=order_id)
            return
        message = str(cfg.get("blacklist_message") or "")
        if message:
            self._send(getattr(order, "chat_id", None), message)
        logger.info("Авто-возврат заказа %s (покупатель из ЧС %s)",
                    order_id, buyer)
        self._notify_admin(
            f"♻️ Заказ #{html.escape(order_id)} покупателя из ЧС "
            f"({html.escape(buyer)}, {price:g}) автоматически возвращён.",
            funpay_chat_id=getattr(order, "chat_id", None),
            kind="new_order", order_id=order_id)

    # --- фоновый цикл ---------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="spacefunpay-native", daemon=True)
        self._thread.start()
        logger.info("Встроенные модули запущены (напоминания, SRAS, демпинг)")

    def shutdown(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(30):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("Встроенные модули: ошибка цикла")

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._due_confirm_reminders(now)
        self._due_review_reminders(now)
        if self.settings("sras").get("notify") \
                and now - self._last_sras_check >= 900:
            self._last_sras_check = now
            self.check_sras(notify=True)
        cfg = self.settings("price_optimizer")
        if cfg.get("enabled") and now - self._last_price_cycle >= \
                max(5, int(cfg.get("interval_minutes") or 60)) * 60:
            self._last_price_cycle = now
            self.price_cycle()

    def _order_status(self, order_id: str) -> str | None:
        if self.account is None:
            return None
        try:
            order = self.account.get_order(order_id)
            return _enum_name(getattr(order, "status", None)) or None
        except Exception:  # noqa: BLE001
            logger.debug("Проверка статуса заказа %s не удалась", order_id,
                         exc_info=True)
            return None

    def _due_confirm_reminders(self, now: float) -> None:
        cfg = self.settings("confirm_reminder")
        if not cfg.get("enabled"):
            return
        with self._lock:
            due = [(oid, dict(item)) for oid, item
                   in self.state["confirm_queue"].items()
                   if float(item.get("due") or 0) <= now]
        for order_id, item in due:
            status = self._order_status(order_id)
            if status is None:
                # Статус проверить не удалось: не спамим вслепую,
                # попробуем ещё раз через 15 минут.
                with self._lock:
                    entry = self.state["confirm_queue"].get(order_id)
                    if entry is not None:
                        entry["due"] = now + 900
                        self.save_state()
                continue
            with self._lock:
                self.state["confirm_queue"].pop(order_id, None)
                self.save_state()
            if status != "PAID":
                continue  # уже подтверждён (в т.ч. поддержкой)/возвращён
            text = templates.render(str(cfg.get("template") or ""), {
                "username": item.get("buyer", ""),
                "order_id": order_id,
                "delay": int(cfg.get("delay_hours") or 12),
                "lot_name": item.get("title", ""),
            })
            if text and self._send(item.get("chat_id"), text):
                logger.info("Напоминание подтвердить заказ %s отправлено",
                            order_id)
                if cfg.get("notify_admin"):
                    self._notify_admin(
                        f"⏰ Напоминание подтвердить заказ "
                        f"#{html.escape(order_id)} отправлено покупателю "
                        f"{html.escape(str(item.get('buyer') or ''))}.",
                        funpay_chat_id=item.get("chat_id"),
                        kind="order_status", order_id=order_id)

    def _due_review_reminders(self, now: float) -> None:
        cfg = self.settings("review_reminder")
        if not cfg.get("enabled"):
            return
        attempts = int(cfg.get("attempts") or 0)
        interval = max(1, int(cfg.get("interval_hours") or 24)) * 3600
        with self._lock:
            due = [(oid, dict(item)) for oid, item
                   in self.state["review_queue"].items()
                   if float(item.get("due") or 0) <= now]
        for order_id, item in due:
            # Отзыв уже есть — напоминать не надо.
            has_review = False
            if self.account is not None:
                try:
                    order = self.account.get_order(order_id)
                    has_review = getattr(order, "review", None) is not None
                except Exception:  # noqa: BLE001
                    pass
            sent = int(item.get("sent") or 0)
            if has_review or sent >= attempts:
                with self._lock:
                    self.state["review_queue"].pop(order_id, None)
                    self.save_state()
                continue
            text = templates.render(str(cfg.get("template") or ""), {
                "username": item.get("buyer", ""), "order_id": order_id})
            ok = bool(text) and self._send(item.get("chat_id"), text)
            with self._lock:
                entry = self.state["review_queue"].get(order_id)
                if entry is not None:
                    entry["sent"] = sent + (1 if ok else 0)
                    entry["due"] = now + interval
                    if entry["sent"] >= attempts:
                        self.state["review_queue"].pop(order_id, None)
                    self.save_state()
            if ok:
                logger.info("Напоминание об отзыве по заказу %s отправлено",
                            order_id)

    # --- SRAS -----------------------------------------------------------------------
    def fetch_sras(self) -> dict[str, int] | None:
        account = self.account
        if account is None:
            return None
        method = getattr(account, "method", None)
        if not callable(method):
            return None
        try:
            response = method("get", "sras/info", {"accept": "*/*"}, {},
                              raise_not_200=True)
            text = response.content.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            logger.warning("SRAS: страница ограничений не прочиталась",
                           exc_info=True)
            return None
        return parse_sras_html(text)

    def sras_text(self) -> str:
        data = self.fetch_sras()
        if data is None:
            return ("❌ Не удалось прочитать ограничения рейтинга "
                    "(FunPay не подключён или страница недоступна).")
        with self._lock:
            self.state["sras_snapshot"] = data
            self.save_state()
        if not data:
            return "✅ Ограничений рейтинга нет — все разделы доступны."
        lines = ["⭐ <b>Ограничения рейтинга (SRAS)</b>"]
        for section, stars in sorted(data.items()):
            lines.append(
                f"• <a href=\"https://funpay.com/{section}/\">"
                f"{html.escape(section)}</a> — от {stars}⭐")
        return "\n".join(lines)

    def check_sras(self, notify: bool = False) -> dict[str, int] | None:
        data = self.fetch_sras()
        if data is None:
            return None
        with self._lock:
            old = self.state.get("sras_snapshot")
            self.state["sras_snapshot"] = data
            self.save_state()
        if notify and isinstance(old, dict) and old != data:
            lines = ["⭐ <b>Ограничения рейтинга изменились</b>"]
            for section in sorted(set(old) | set(data)):
                before, after = old.get(section, 5), data.get(section, 5)
                if before != after:
                    mark = "🟢" if after < before else "🔴"
                    lines.append(f"{mark} {html.escape(section)}: "
                                 f"{before}⭐ → {after}⭐")
            self._notify_admin("\n".join(lines), kind="system")
        return data

    # --- старые заказы и статистика ---------------------------------------------------
    def _sales_pages(self, state: str | None = None,
                     max_pages: int = 40) -> list[Any]:
        account = self.account
        if account is None:
            return []
        sales: list[Any] = []
        cursor = None
        seen: set[str] = set()
        for _ in range(max_pages):
            try:
                kwargs: dict[str, Any] = {}
                if cursor:
                    kwargs["start_from"] = cursor
                if state:
                    kwargs["state"] = state
                result = account.get_sales(**kwargs)
            except Exception as exc:  # noqa: BLE001
                if "429" in str(exc):
                    logger.warning("get_sales: 429, пауза и стоп скана")
                else:
                    logger.warning("get_sales не удался", exc_info=True)
                break
            batch = result[1] if isinstance(result, tuple) else result
            if not batch:
                break
            fresh = [s for s in batch if str(getattr(s, "id", "")) not in seen]
            for sale in fresh:
                seen.add(str(getattr(sale, "id", "")))
            sales.extend(fresh)
            cursor = result[0] if isinstance(result, tuple) else None
            if not cursor or not fresh:
                break
            time.sleep(1)
        return sales

    def old_orders_text(self, force: bool = False) -> str:
        now = time.time()
        if not force and self._old_orders_cache \
                and now - self._old_orders_cache[0] < 900:
            return self._old_orders_cache[1]
        threshold = max(1, int(self.settings("old_orders")
                               .get("threshold_hours") or 24)) * 3600
        sales = self._sales_pages(state="paid")
        old = []
        for sale in sales:
            date = getattr(sale, "date", None)
            ts = date.timestamp() if hasattr(date, "timestamp") else None
            if ts is not None and now - ts >= threshold:
                old.append((ts, sale))
        old.sort(key=lambda x: x[0])
        if not old:
            text = (f"✅ Оплаченных заказов старше "
                    f"{threshold // 3600} ч нет.")
        else:
            lines = [f"🕰 <b>Неподтверждённые заказы старше "
                     f"{threshold // 3600} ч: {len(old)}</b>"]
            for ts, sale in old[:50]:
                age_h = int((now - ts) // 3600)
                lines.append(
                    f"• <a href=\"https://funpay.com/orders/"
                    f"{html.escape(str(sale.id))}/\">#{html.escape(str(sale.id))}</a> "
                    f"— {html.escape(str(getattr(sale, 'buyer_username', '') or '?'))}, "
                    f"{_price(sale):g} {html.escape(str(getattr(sale, 'currency', '') or ''))}, "
                    f"{age_h} ч назад")
            if len(old) > 50:
                lines.append(f"…и ещё {len(old) - 50}.")
            ids = ", ".join(f"#{sale.id}" for _, sale in old)
            lines.append("\nДля поддержки:\n<code>Здравствуйте. Список, где "
                         f"покупатели забыли подтвердить заказы: {ids}</code>")
            text = "\n".join(lines)
        self._old_orders_cache = (now, text)
        return text

    def full_stats_text(self, force: bool = False) -> str:
        now = time.time()
        if not force and self._stats_cache \
                and now - self._stats_cache[0] < 3600:
            return self._stats_cache[1]
        sales = self._sales_pages()
        periods = [(86400, "день"), (7 * 86400, "неделю"),
                   (30 * 86400, "месяц"), (None, "всё время")]
        lines = ["📊 <b>Полная статистика FunPay</b> "
                 f"(заказов в истории: {len(sales)})"]
        for span, name in periods:
            sold = [s for s in sales
                    if _enum_name(getattr(s, "status", None)) != "REFUNDED"
                    and (span is None or _sale_ts(s) >= now - span)]
            refunded = [s for s in sales
                        if _enum_name(getattr(s, "status", None)) == "REFUNDED"
                        and (span is None or _sale_ts(s) >= now - span)]
            lines.append(
                f"За {name}: продано {len(sold)} на "
                f"{sum(_price(s) for s in sold):,.0f}, возвращено "
                f"{len(refunded)} на {sum(_price(s) for s in refunded):,.0f}"
                .replace(",", " "))
        text = "\n".join(lines)
        self._stats_cache = (now, text)
        return text

    # --- демпинг / оптимизатор цен ------------------------------------------------------
    def price_cycle(self) -> dict[str, int]:
        """Один цикл демпинга. В режиме notify цены не трогает."""
        cfg = self.settings("price_optimizer")
        rules = self.price_rules()
        stats = {"checked": 0, "changed": 0, "notified": 0, "errors": 0}
        if not cfg.get("enabled") or self.account is None or not rules:
            return stats
        auto = str(cfg.get("mode") or "notify") == "auto"
        limit = max(1, int(cfg.get("competitors_limit") or 10))
        my_id = getattr(self.account, "id", None)
        by_subcategory: dict[int, list[tuple[str, dict[str, Any]]]] = {}
        # Подкатегорию лота знаем из кэша своих лотов; без неё лот пропускаем.
        cache = {}
        engine = self.engine
        if engine is not None:
            try:
                cache = {str(lot.get("id")): lot
                         for lot in engine.cached_lots()}
            except Exception:  # noqa: BLE001
                cache = {}
        for lot_id, rule in rules.items():
            if not isinstance(rule, dict) or not rule.get("active", True):
                continue
            sub_id = rule.get("subcategory_id") or \
                (cache.get(str(lot_id)) or {}).get("subcategory_id")
            if not sub_id:
                continue
            by_subcategory.setdefault(int(sub_id), []).append(
                (str(lot_id), rule))
        for sub_id, lots in by_subcategory.items():
            try:
                public = self._public_lots(sub_id)
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                if "429" in str(exc):
                    logger.warning("Демпинг: 429 на подкатегории %s, "
                                   "цикл остановлен", sub_id)
                    break
                logger.warning("Демпинг: лоты подкатегории %s не "
                               "прочитались", sub_id, exc_info=True)
                continue
            for lot_id, rule in lots:
                stats["checked"] += 1
                mine = next((lot for lot in public
                             if str(getattr(lot, "id", "")) == lot_id), None)
                current = float(getattr(mine, "price", 0) or 0) or None
                competitors = []
                for lot in public:
                    if str(getattr(lot, "id", "")) == lot_id:
                        continue
                    seller = getattr(lot, "seller", None)
                    if my_id is not None and \
                            getattr(seller, "id", None) == my_id:
                        continue
                    if not trigger_matches(str(rule.get("triggers") or ""),
                                           str(getattr(lot, "description",
                                                       "") or "")):
                        continue
                    stars = getattr(seller, "stars", None)
                    if rule.get("skip_no_rating", True) and stars is None:
                        continue
                    if stars is not None and stars < int(
                            rule.get("min_rating") or 0):
                        continue
                    if not rule.get("outbid_offline", False) and \
                            seller is not None and \
                            not getattr(seller, "online", True):
                        continue  # оффлайн-конкурентов не подрезаем
                    competitors.append(lot)
                competitors.sort(key=lambda lot: float(
                    getattr(lot, "price", 0) or 0))
                best = float(getattr(competitors[0], "price", 0)) \
                    if competitors[:limit] else None
                target = target_price(best, rule, current)
                if target is None:
                    continue
                with self._lock:
                    self.state["price_last"][lot_id] = {
                        "price": target, "competitor": best,
                        "at": time.time()}
                    self.save_state()
                if auto:
                    try:
                        self.engine.set_lot_price(int(lot_id), target)
                        stats["changed"] += 1
                        logger.info("Демпинг: лот %s цена %s → %s "
                                    "(конкурент %s)", lot_id, current,
                                    target, best)
                    except Exception:  # noqa: BLE001
                        stats["errors"] += 1
                        logger.warning("Демпинг: цена лота %s не изменилась",
                                       lot_id, exc_info=True)
                        continue
                if cfg.get("notify_admin"):
                    stats["notified"] += 1
                    self._notify_admin(
                        f"📉 <b>Демпинг</b>: лот "
                        f"<a href=\"https://funpay.com/lots/offer?id={lot_id}\">"
                        f"{lot_id}</a> цена {current} → {target} "
                        f"(конкурент {best})"
                        + ("" if auto else
                           "\nРежим уведомлений: цена не изменена."),
                        kind="system")
            time.sleep(2)  # пауза между подкатегориями, бережём 429
        logger.info("Демпинг: цикл завершён %s", stats)
        return stats

    def _public_lots(self, subcategory_id: int) -> list[Any]:
        account = self.account
        method = getattr(account, "get_subcategory_public_lots", None)
        if not callable(method):
            return []
        # Тип подкатегории: COMMON для обычных лотов; enum берём у аккаунта
        # через FunPayAPI, если доступен, иначе пробуем строкой/числом.
        sub_type: Any = None
        try:
            from FunPayAPI.common.enums import SubCategoryTypes
            sub_type = SubCategoryTypes.COMMON
        except Exception:  # noqa: BLE001
            sub_type = getattr(account, "subcategory_type_common", None)
        if sub_type is None:
            # Фолбэк: метод сам сравнит тип; передаём объект с именем COMMON.
            from types import SimpleNamespace
            sub_type = SimpleNamespace(name="COMMON")
            # FunPayAPI сравнивает `is`, поэтому такой фолбэк может уйти
            # в chips-ветку; честнее упасть, чем читать не то.
            raise RuntimeError("FunPayAPI недоступен для демпинга")
        return list(method(sub_type, int(subcategory_id)) or [])


def _sale_ts(sale: Any) -> float:
    date = getattr(sale, "date", None)
    return date.timestamp() if hasattr(date, "timestamp") else 0.0
