"""Шаблоны сообщений с переменными вида ``$username``.

Поддерживаемые переменные (передаются словарём в :func:`render`):

- ``$username`` — ник покупателя / собеседника;
- ``$order_id`` — ID заказа (без ``#``);
- ``$lot_name`` — название лота / описание заказа;
- ``$subcategory`` — название подкатегории;
- ``$price`` — цена заказа;
- ``$amount`` — количество товара;
- ``$goods`` — выданный товар (для автовыдачи, каждая единица с новой строки);
- ``$chat_id`` — ID чата FunPay;
- ``$seller`` — ник продавца (владельца аккаунта);
- ``$date`` — дата и время (локальные, ``ДД.ММ.ГГГГ ЧЧ:ММ``);
- ``$buyer_id`` — ID покупателя; ``$currency`` — валюта заказа;
- ``$rating`` / ``$review_text`` — оценка и текст отзыва (шаблон отзыва);
- ``$balance`` — баланс аккаунта, если известен; ``$time`` — время ``ЧЧ:ММ``.

Неизвестные переменные остаются в тексте как есть — так опечатку видно
сразу, а не по пустому месту в сообщении покупателю. ``$$`` превращается
в один знак ``$``.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Mapping

_VAR_RE = re.compile(r"\$(\$|[A-Za-z_][A-Za-z0-9_]*)")

KNOWN_VARIABLES = (
    "username",
    "order_id",
    "lot_name",
    "subcategory",
    "price",
    "amount",
    "goods",
    "chat_id",
    "seller",
    "date",
    "buyer_id",
    "currency",
    "rating",
    "review_text",
    "balance",
    "time",
    # Алиасы в стиле переменных, привычных пользователям Cardinal:
    "product", "order_title", "order_desc", "order_params",
    "order_desc_and_params", "order_desc_or_params", "order_link",
    "category", "category_fullname", "game",
    "message_text", "chat_name", "date_text", "full_date_text", "full_time",
)


def render(template: str, values: Mapping[str, object] | None = None) -> str:
    """Подставить переменные ``$имя`` в шаблон.

    :param template: текст шаблона.
    :param values: значения переменных; ``None`` трактуется как пустая строка.
    """
    data = dict(values or {})
    # Алиасы переменных (совместимость с шаблонами в стиле Cardinal).
    _aliases = {
        "product": "goods", "order_title": "lot_name", "order_desc": "lot_name",
        "category": "subcategory", "category_fullname": "subcategory",
        "game": "subcategory", "chat_name": "username",
    }
    for alias, source in _aliases.items():
        if alias not in data and source in data:
            data[alias] = data[source]
    if "order_link" not in data and data.get("order_id"):
        data["order_link"] = f"https://funpay.com/orders/{data['order_id']}/"
    if "order_desc_and_params" not in data:
        parts = [str(data.get(k) or "") for k in ("order_desc", "order_params")]
        data["order_desc_and_params"] = ", ".join(p for p in parts if p)
    if "order_desc_or_params" not in data:
        data["order_desc_or_params"] = data.get("order_desc") or data.get("order_params") or ""
    if "date" not in data:
        now = datetime.now()
        data["date"] = now.strftime("%d.%m.%Y %H:%M")
        data.setdefault("time", now.strftime("%H:%M"))
        data.setdefault("full_time", now.strftime("%H:%M:%S"))
        data.setdefault("date_text", now.strftime("%d.%m.%Y"))
        data.setdefault("full_date_text", now.strftime("%d.%m.%Y %H:%M"))

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name == "$":
            return "$"
        if name not in data:
            return match.group(0)
        value = data[name]
        return "" if value is None else str(value)

    return _VAR_RE.sub(_replace, template or "")


def variables_in(template: str) -> list[str]:
    """Список переменных, использованных в шаблоне (без повторов, по порядку)."""
    seen: list[str] = []
    for name in _VAR_RE.findall(template or ""):
        if name != "$" and name not in seen:
            seen.append(name)
    return seen
