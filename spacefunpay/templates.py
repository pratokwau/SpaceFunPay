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
- ``$date`` — дата и время (локальные, ``ДД.ММ.ГГГГ ЧЧ:ММ``).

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
)


def render(template: str, values: Mapping[str, object] | None = None) -> str:
    """Подставить переменные ``$имя`` в шаблон.

    :param template: текст шаблона.
    :param values: значения переменных; ``None`` трактуется как пустая строка.
    """
    data = dict(values or {})
    if "date" not in data:
        data["date"] = datetime.now().strftime("%d.%m.%Y %H:%M")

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
