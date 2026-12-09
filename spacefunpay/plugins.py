"""Плагины SpaceFunPay: файлы ``plugins/*.py`` с функциями-хуками.

Плагин — обычный Python-модуль. Достаточно определить любую из функций:

- ``on_new_order(ctx, order)`` — новый оплаченный заказ (до автовыдачи);
- ``on_delivery(ctx, order, goods)`` — товар выдан покупателю;
- ``on_new_message(ctx, message)`` — новое сообщение покупателя;
- ``on_order_status(ctx, order)`` — статус заказа изменился;
- ``on_raise(ctx, category_name)`` — лоты категории подняты;
- ``on_start(ctx)`` — бот запущен и подключён к FunPay.

``ctx`` — объект :class:`PluginContext`: доступ к конфигу, аккаунту FunPay,
отправке сообщений покупателям и уведомлениям в Telegram.

Плагин, который упал с ошибкой, не роняет бота: ошибка пишется в лог,
остальные плагины и основная логика продолжают работу.

Внимание: плагин — это код с полным доступом к аккаунту и серверу.
Ставьте только плагины, которым доверяете.
"""
from __future__ import annotations

import importlib.util
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("spacefunpay.plugins")

HOOKS = (
    "on_start",
    "on_new_order",
    "on_delivery",
    "on_new_message",
    "on_order_status",
    "on_raise",
)


@dataclass
class PluginContext:
    """То, что плагин получает первым аргументом."""

    config: Any
    account: Any = None            # FunPayAPI.Account (после подключения)
    send_funpay_message: Callable[[Any, str], Any] | None = None
    notify_telegram: Callable[[str], Any] | None = None
    logger: logging.Logger = logger


class PluginManager:
    def __init__(self, plugins_dir: str | Path, context: PluginContext):
        self.plugins_dir = Path(plugins_dir)
        self.context = context
        self.plugins: list[tuple[str, Any]] = []

    def load(self) -> list[str]:
        """Загрузить все ``plugins/*.py`` (кроме файлов на ``_``). Возвращает имена."""
        self.plugins = []
        if not self.plugins_dir.is_dir():
            return []
        for path in sorted(self.plugins_dir.glob("*.py")):
            if path.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(
                    f"spacefunpay_plugin_{path.stem}", path
                )
                if spec is None or spec.loader is None:
                    raise ImportError(f"не удалось прочитать {path}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception:
                logger.exception("Плагин %s не загрузился", path.name)
                continue
            hooks = [name for name in HOOKS if callable(getattr(module, name, None))]
            if not hooks:
                logger.warning("Плагин %s: нет ни одного хука, пропускаю", path.name)
                continue
            self.plugins.append((path.stem, module))
            logger.info("Плагин загружен: %s (хуки: %s)", path.stem, ", ".join(hooks))
        return [name for name, _ in self.plugins]

    def emit(self, hook: str, *args: Any) -> None:
        """Вызвать хук у всех плагинов; ошибки плагинов не пробрасываются."""
        for name, module in self.plugins:
            func = getattr(module, hook, None)
            if not callable(func):
                continue
            try:
                func(self.context, *args)
            except Exception:
                logger.exception("Плагин %s упал в хуке %s", name, hook)
