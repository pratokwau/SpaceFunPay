"""Автовыдача: правила привязки заказов к складу товаров и сама выдача.

Заказ FunPay (``OrderShortcut``/``Order`` из FunPayAPI) не содержит ID лота,
поэтому правило матчится по тому, что в заказе реально есть:

- ``subcategory_id`` — ID подкатегории (раздела) заказа;
- ``description_contains`` — подстрока названия лота (без учёта регистра);
- ``description_exact`` — название лота целиком.

Заполняется любое сочетание; пустые поля не участвуют в проверке.
Правило без единого условия матчит любой заказ (удобно, если лот один).
Порядок правил в конфиге = приоритет: срабатывает первое подошедшее.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import templates
from .storage import GoodsStock, StateStore

logger = logging.getLogger("spacefunpay.delivery")

DEFAULT_TEMPLATE = (
    "Здравствуйте, $username! Спасибо за покупку.\n"
    "Ваш товар по заказу #$order_id:\n$goods\n"
    "Если что-то не работает — напишите сюда, помогу."
)


@dataclass
class DeliveryRule:
    name: str
    goods_file: str
    template: str = DEFAULT_TEMPLATE
    subcategory_id: int | None = None
    description_contains: str | None = None
    description_exact: str | None = None
    lot_id: int | None = None  # для восстановления/деактивации лота, не для матчинга
    enabled: bool = True
    delay_seconds: int | None = None        # задержка выдачи (None = общая настройка)
    low_stock_threshold: int | None = None  # порог предупреждения (None = общий)
    multi_delivery: bool | None = None      # мультивыдача (None = глобальный модуль)
    auto_restore: bool | None = None        # восстановление лота (None = глобально)
    auto_deactivate: bool | None = None     # деактивация при пустом складе (None = глобально)
    infinite: bool = False                  # выдача без файла: только текст, остаток ∞
    photo_id: int | None = None             # фото FunPay (photo<номер>): уходит
    # покупателю при выдаче, как $photo=<id> в шаблоне

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DeliveryRule":
        def _int_or_none(value: Any) -> int | None:
            try:
                return int(value) if value not in (None, "") else None
            except (TypeError, ValueError):
                return None

        return cls(
            name=str(data.get("name") or "Без названия"),
            goods_file=str(data.get("goods_file") or ""),
            # Пустой шаблон — осознанный выбор («-» в панели): только фото.
            template=(str(data["template"]) if data.get("template") is not None
                      else DEFAULT_TEMPLATE),
            subcategory_id=_int_or_none(data.get("subcategory_id")),
            description_contains=(str(data["description_contains"]).strip()
                                  if data.get("description_contains") else None),
            description_exact=(str(data["description_exact"]).strip()
                               if data.get("description_exact") else None),
            lot_id=_int_or_none(data.get("lot_id")),
            enabled=bool(data.get("enabled", True)),
            delay_seconds=_int_or_none(data.get("delay_seconds")),
            low_stock_threshold=_int_or_none(data.get("low_stock_threshold")),
            multi_delivery=(None if data.get("multi_delivery") is None
                            else bool(data.get("multi_delivery"))),
            auto_restore=(None if data.get("auto_restore") is None
                          else bool(data.get("auto_restore"))),
            auto_deactivate=(None if data.get("auto_deactivate") is None
                             else bool(data.get("auto_deactivate"))),
            infinite=bool(data.get("infinite", False)),
            photo_id=_int_or_none(data.get("photo_id")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "subcategory_id": self.subcategory_id,
            "description_contains": self.description_contains,
            "description_exact": self.description_exact,
            "lot_id": self.lot_id,
            "goods_file": self.goods_file,
            "template": self.template,
            "enabled": self.enabled,
            "delay_seconds": self.delay_seconds,
            "low_stock_threshold": self.low_stock_threshold,
            "multi_delivery": self.multi_delivery,
            "auto_restore": self.auto_restore,
            "auto_deactivate": self.auto_deactivate,
            "infinite": self.infinite,
            "photo_id": self.photo_id,
        }

    def matches(self, order: Any) -> bool:
        if not self.enabled:
            return False
        if self.subcategory_id is not None:
            subcategory = getattr(order, "subcategory", None)
            order_sub_id = getattr(subcategory, "id", None)
            if order_sub_id is None or int(order_sub_id) != self.subcategory_id:
                return False
        title = order_title(order).casefold()
        if self.description_exact and title != self.description_exact.casefold():
            return False
        if self.description_contains and self.description_contains.casefold() not in title:
            return False
        return True


def order_title(order: Any) -> str:
    """Название лота из заказа: у полного Order это title, у shortcut — description."""
    title = getattr(order, "title", None)
    if callable(title):  # на всякий случай, если API поменяется
        title = title()
    return str(title or getattr(order, "description", "") or "")


def find_rule(rules: Iterable[DeliveryRule], order: Any) -> DeliveryRule | None:
    for rule in rules:
        if rule.matches(order):
            return rule
    return None


@dataclass
class DeliveryResult:
    status: str  # delivered | out_of_stock | no_rule | already_delivered
    #              | send_failed | empty_template
    rule: DeliveryRule | None = None
    goods: list[str] = field(default_factory=list)
    message_text: str = ""
    remaining: int | None = None


class DeliveryService:
    """Выдача товара по заказу: склад → шаблон → сообщение покупателю.

    ``send_message(chat_id, text)`` — колбэк отправки в чат FunPay
    (в проде это ``Account.send_message``, в тестах — фейк).
    """

    def __init__(
        self,
        rules: list[DeliveryRule],
        base_dir: str | Path,
        state: StateStore,
        out_of_stock_template: str = "",
        multi_delivery: bool = True,
    ):
        self.multi_delivery = multi_delivery
        self.rules = rules
        self.base_dir = Path(base_dir)
        self.state = state
        self.out_of_stock_template = out_of_stock_template
        self._stocks: dict[str, GoodsStock] = {}

    def stock_for(self, rule: DeliveryRule) -> GoodsStock:
        path = Path(rule.goods_file)
        if not path.is_absolute():
            path = self.base_dir / path
        key = str(path)
        if key not in self._stocks:
            self._stocks[key] = GoodsStock(path)
        return self._stocks[key]

    def template_values(self, order: Any, goods: list[str], seller: str = "") -> dict[str, Any]:
        subcategory = getattr(order, "subcategory", None)
        return {
            "username": getattr(order, "buyer_username", "") or "",
            "order_id": getattr(order, "id", ""),
            "lot_name": order_title(order),
            "subcategory": (getattr(subcategory, "name", None)
                            or getattr(order, "subcategory_name", "") or ""),
            "price": getattr(order, "price", getattr(order, "sum", "")),
            "amount": getattr(order, "amount", 1) or 1,
            "goods": "\n".join(goods),
            "chat_id": getattr(order, "chat_id", ""),
            "seller": seller,
        }

    def _with_photo(self, rule: DeliveryRule, text: str) -> str:
        """Фото правила — покупателю при выдаче (как $photo=<id>)."""
        if rule.photo_id and f"$photo={rule.photo_id}" not in text:
            return f"{text}\n$photo={rule.photo_id}" if text.strip() \
                else f"$photo={rule.photo_id}"
        return text

    def deliver(
        self,
        order: Any,
        send_message: Callable[[Any, str], Any],
        seller: str = "",
    ) -> DeliveryResult:
        order_id = str(getattr(order, "id", ""))
        if order_id and self.state.is_delivered(order_id):
            return DeliveryResult(status="already_delivered")

        rule = find_rule(self.rules, order)
        if rule is None:
            return DeliveryResult(status="no_rule")

        amount = max(1, int(getattr(order, "amount", 1) or 1))
        multi = rule.multi_delivery if rule.multi_delivery is not None else self.multi_delivery
        if not multi:
            amount = 1
        stock = self.stock_for(rule)
        if rule.infinite:
            goods = []
            text = self._with_photo(rule, templates.render(
                rule.template, self.template_values(order, goods, seller)))
            if not text.strip():
                # Пустой шаблон и фото не привязано: покупателю ничего
                # не шлём, админу — честное уведомление (engine).
                return DeliveryResult(status="empty_template", rule=rule,
                                      goods=goods, message_text="",
                                      remaining=None)
            try:
                send_message(order.chat_id, text)
            except Exception:
                logger.exception("Бесконечная выдача не ушла, заказ %s", order_id)
                return DeliveryResult(status="send_failed", rule=rule,
                                      message_text=text, remaining=None)
            if order_id:
                self.state.mark_delivered(order_id)
            self.state.bump("deliveries")
            return DeliveryResult(status="delivered", rule=rule, goods=goods,
                                  message_text=text, remaining=None)
        goods = stock.take(amount)
        if not goods:
            # Товара не хватило: покупателю — честное сообщение (если задано),
            # заказ НЕ помечаем выданным, чтобы можно было довыдать руками/после пополнения.
            text = ""
            if self.out_of_stock_template:
                text = templates.render(
                    self.out_of_stock_template,
                    self.template_values(order, [], seller),
                )
                try:
                    send_message(order.chat_id, text)
                except Exception:
                    logger.exception("Не удалось отправить сообщение о пустом складе, заказ %s", order_id)
            return DeliveryResult(status="out_of_stock", rule=rule,
                                  message_text=text, remaining=stock.count())

        text = self._with_photo(rule, templates.render(
            rule.template, self.template_values(order, goods, seller)))
        if not text.strip():
            stock.put_back(goods)
            return DeliveryResult(status="empty_template", rule=rule,
                                  goods=goods, message_text="",
                                  remaining=stock.count())
        try:
            send_message(order.chat_id, text)
        except Exception:
            logger.exception("Сообщение с товаром не ушло, возвращаю товар на склад, заказ %s", order_id)
            stock.put_back(goods)
            return DeliveryResult(status="send_failed", rule=rule, goods=goods,
                                  message_text=text, remaining=stock.count())

        if order_id:
            self.state.mark_delivered(order_id)
        self.state.bump("deliveries")
        return DeliveryResult(status="delivered", rule=rule, goods=goods,
                              message_text=text, remaining=stock.count())
