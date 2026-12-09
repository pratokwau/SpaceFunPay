"""Движок FunPay: подключение, события, автовыдача, автоответы, поднятие лотов.

Модуль не импортирует FunPayAPI на уровне файла: библиотека подгружается
лениво при подключении. Благодаря этому логику событий можно тестировать
на фейковом аккаунте без установленной FunPayAPI, а Telegram-панель
работает ещё до того, как задан golden_key.
"""
from __future__ import annotations

import html
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__, templates
from .autoresponse import AutoResponseRule, build_reply
from .config import Config
from .delivery import DeliveryRule, DeliveryService, order_title
from .plugins import PluginContext, PluginManager
from .storage import StateStore

logger = logging.getLogger("spacefunpay.engine")

# notifier(text, funpay_chat_id=None, kind="info")
Notifier = Callable[..., Any]

STATUS_NAMES = {
    "PAID": "оплачен, ждёт выполнения",
    "CLOSED": "закрыт",
    "REFUNDED": "возврат средств",
    "PARTIALLY_REFUNDED": "частичный возврат",
    "UNPAID": "не оплачен",
}


def _enum_name(value: Any) -> str:
    return str(getattr(value, "name", value) or "")


def load_funpay_api() -> Any:
    """Импортировать FunPayAPI или понятно объяснить, что её нет."""
    try:
        import FunPayAPI  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Библиотека FunPayAPI не найдена. Запустите установку заново "
            "(install.sh скачивает FunPayAPI) или выполните "
            "bash scripts/fetch_funpayapi.sh в папке SpaceFunPay."
        ) from exc
    return FunPayAPI


def test_connection(config: Config) -> tuple[bool, str, Any | None]:
    """Проверить golden_key реальным подключением к FunPay.

    Возвращает ``(успех, сообщение для человека, аккаунт или None)``.
    """
    if not config.golden_key:
        return False, "golden_key не задан.", None
    try:
        api = load_funpay_api()
    except RuntimeError as exc:
        return False, str(exc), None
    try:
        account = api.Account(
            config.golden_key,
            user_agent=config.user_agent or None,
            proxy=config.proxy,
            locale=config.locale,
            client_name=f"SpaceFunPay/{__version__}",
        )
        account.get()
    except Exception as exc:  # noqa: BLE001 - ошибку показываем админу как есть
        name = type(exc).__name__
        if name in ("UnauthorizedError", "AccountBlockedError"):
            hint = ("FunPay не принял golden_key. Проверьте, что скопировали ключ целиком "
                    "и что user-agent совпадает с браузером, где вы залогинены.")
            if name == "AccountBlockedError":
                hint = "FunPay сообщает, что аккаунт заблокирован."
            return False, hint, None
        return False, f"Не удалось подключиться к FunPay: {exc}", None
    username = getattr(account, "username", None) or "?"
    return True, f"Подключение успешно: аккаунт {username} (ID {getattr(account, 'id', '?')}).", account


class EventHandler:
    """Обработка событий FunPay. Вся бизнес-логика — здесь, транспорт снаружи."""

    def __init__(
        self,
        config: Config,
        base_dir: str | Path,
        state: StateStore,
        notifier: Notifier,
        plugins: PluginManager | None = None,
    ):
        self.config = config
        self.base_dir = Path(base_dir)
        self.state = state
        self.notify = notifier
        self.plugins = plugins
        self.account: Any = None

    # --- правила из конфига (перечитываются на каждое событие: правки из
    #     Telegram-панели применяются без рестарта) ---------------------------
    def delivery_rules(self) -> list[DeliveryRule]:
        raw = self.config.section("delivery").get("rules") or []
        return [DeliveryRule.from_dict(item) for item in raw if isinstance(item, dict)]

    def autoresponse_rules(self) -> list[AutoResponseRule]:
        raw = self.config.section("auto_response").get("rules") or []
        return [AutoResponseRule.from_dict(item) for item in raw if isinstance(item, dict)]

    def delivery_service(self) -> DeliveryService:
        return DeliveryService(
            self.delivery_rules(),
            self.base_dir,
            self.state,
            out_of_stock_template=str(
                self.config.section("delivery").get("out_of_stock_template") or ""
            ),
        )

    def send_to_buyer(self, chat_id: Any, text: str) -> Any:
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        return self.account.send_message(chat_id, text)

    # --- диспетчер -------------------------------------------------------------
    def handle(self, event: Any) -> None:
        kind = type(event).__name__
        try:
            if kind == "NewOrderEvent":
                self.on_new_order(event.order)
            elif kind == "OrderStatusChangedEvent":
                self.on_order_status(event.order)
            elif kind == "NewMessageEvent":
                self.on_new_message(event.message)
            # InitialChat/InitialOrder/ChatsListChanged и т.п. — служебные,
            # на них не реагируем: иначе при старте бот «выдаст» старые заказы.
        except Exception:
            logger.exception("Ошибка обработки события %s", kind)

    # --- заказы ----------------------------------------------------------------
    def on_new_order(self, order_shortcut: Any) -> None:
        self.state.bump("orders")
        order = self._full_order(order_shortcut)
        if self.plugins:
            self.plugins.emit("on_new_order", order)

        status = _enum_name(getattr(order, "status", None))
        title = order_title(order)
        buyer = getattr(order, "buyer_username", "") or "?"
        price = getattr(order, "price", getattr(order, "sum", ""))
        currency = getattr(order, "currency", "")
        if self.config.notification_enabled("new_order"):
            self.notify(
                "🛒 <b>Новый заказ</b> #{oid}\n"
                "Лот: {title}\nПокупатель: {buyer}\nСумма: {price} {currency}\n"
                "Статус: {status}".format(
                    oid=html.escape(str(getattr(order, "id", "?"))),
                    title=html.escape(title),
                    buyer=html.escape(str(buyer)),
                    price=html.escape(str(price)),
                    currency=html.escape(str(currency)),
                    status=html.escape(STATUS_NAMES.get(status, status or "?")),
                ),
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="new_order",
            )

        if status and status != "PAID":
            return  # выдаём только оплаченные заказы
        if not self.config.module_enabled("auto_delivery"):
            return

        service = self.delivery_service()
        result = service.deliver(
            order,
            self.send_to_buyer,
            seller=str(getattr(self.account, "username", "") or ""),
        )
        if result.status == "delivered":
            logger.info("Заказ %s: товар выдан (правило %s), осталось %s",
                        getattr(order, "id", "?"), result.rule.name if result.rule else "?",
                        result.remaining)
            if self.plugins:
                self.plugins.emit("on_delivery", order, result.goods)
            if self.config.notification_enabled("delivery"):
                self.notify(
                    "🚀 <b>Товар выдан</b> по заказу #{oid}\n"
                    "Правило: {rule}\nВыдано единиц: {n}\nОсталось на складе: {left}".format(
                        oid=html.escape(str(getattr(order, "id", "?"))),
                        rule=html.escape(result.rule.name if result.rule else "?"),
                        n=len(result.goods),
                        left=result.remaining,
                    ),
                    funpay_chat_id=getattr(order, "chat_id", None),
                    kind="delivery",
                )
            self._sync_lot_after_sale(result.rule, result.remaining)
        elif result.status == "out_of_stock":
            logger.warning("Заказ %s: склад пуст (правило %s)",
                           getattr(order, "id", "?"), result.rule.name if result.rule else "?")
            self.notify(
                "⚠️ <b>Товар закончился!</b> Заказ #{oid}, правило «{rule}».\n"
                "Пополните склад в панели: /menu → Автовыдача.".format(
                    oid=html.escape(str(getattr(order, "id", "?"))),
                    rule=html.escape(result.rule.name if result.rule else "?"),
                ),
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="delivery",
            )
            self._sync_lot_after_sale(result.rule, 0)
        elif result.status == "send_failed":
            self.notify(
                "❌ <b>Не удалось отправить товар</b> по заказу #{oid}. "
                "Товар возвращён на склад, выдайте вручную.".format(
                    oid=html.escape(str(getattr(order, "id", "?")))),
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="delivery",
            )
        elif result.status == "no_rule":
            logger.info("Заказ %s: нет правила автовыдачи", getattr(order, "id", "?"))

    def _full_order(self, order_shortcut: Any) -> Any:
        """Полный заказ (название лота, количество) с откатом на shortcut."""
        if self.account is None:
            return order_shortcut
        try:
            full = self.account.get_order(str(order_shortcut.id))
            return full or order_shortcut
        except Exception:
            logger.debug("get_order не удался, работаю с shortcut", exc_info=True)
            return order_shortcut

    def _sync_lot_after_sale(self, rule: DeliveryRule | None, remaining: int | None) -> None:
        """Восстановить лот после продажи / деактивировать при пустом складе."""
        if rule is None or not rule.lot_id or self.account is None:
            return
        want_active: bool | None = None
        if remaining is not None and remaining > 0 and self.config.module_enabled("restore_lots"):
            want_active = True
        if remaining == 0 and self.config.module_enabled("deactivate_empty"):
            want_active = False
        if want_active is None:
            return
        try:
            fields = self.account.get_lot_fields(int(rule.lot_id))
            if bool(getattr(fields, "active", False)) == want_active:
                return
            fields.active = want_active
            self.account.save_lot(fields.renew_fields())
            logger.info("Лот %s %s", rule.lot_id, "активирован" if want_active else "деактивирован")
        except Exception:
            logger.exception("Не удалось изменить активность лота %s", rule.lot_id)

    def on_order_status(self, order: Any) -> None:
        if self.plugins:
            self.plugins.emit("on_order_status", order)
        if not self.config.notification_enabled("order_status"):
            return
        status = _enum_name(getattr(order, "status", None))
        self.notify(
            "📦 Заказ #{oid}: статус — {status}\nЛот: {title}".format(
                oid=html.escape(str(getattr(order, "id", "?"))),
                status=html.escape(STATUS_NAMES.get(status, status or "?")),
                title=html.escape(order_title(order)),
            ),
            funpay_chat_id=getattr(order, "chat_id", None),
            kind="order_status",
        )

    # --- сообщения -------------------------------------------------------------
    def on_new_message(self, message: Any) -> None:
        author_id = getattr(message, "author_id", None)
        my_id = getattr(self.account, "id", None)
        if author_id is not None and my_id is not None and int(author_id) == int(my_id):
            return  # свои сообщения не обрабатываем
        if getattr(message, "by_bot", False):
            return
        msg_type = _enum_name(getattr(message, "type", None))
        if author_id == 0 or (msg_type and msg_type != "NON_SYSTEM"):
            return  # системные сообщения FunPay (оплата, отзыв и т.п.)

        self.state.bump("messages")
        if self.plugins:
            self.plugins.emit("on_new_message", message)

        chat_id = getattr(message, "chat_id", None)
        username = getattr(message, "author", "") or getattr(message, "chat_name", "") or ""
        text = getattr(message, "text", None) or ""
        values = {
            "username": username,
            "chat_id": chat_id,
            "seller": str(getattr(self.account, "username", "") or ""),
            "lot_name": "",
            "order_id": "",
        }

        greeted_now = False
        if (
            self.config.module_enabled("greeting")
            and chat_id is not None
            and not self.state.is_greeted(chat_id)
        ):
            greeting = str(self.config.section("auto_response").get("greeting_text") or "")
            if greeting:
                try:
                    self.send_to_buyer(chat_id, templates.render(greeting, values))
                    greeted_now = True
                except Exception:
                    logger.exception("Не удалось отправить приветствие в чат %s", chat_id)
            self.state.mark_greeted(chat_id)

        if self.config.module_enabled("auto_response") and not greeted_now:
            reply = build_reply(self.autoresponse_rules(), text, values)
            if reply:
                try:
                    self.send_to_buyer(chat_id, reply)
                    logger.info("Автоответ в чат %s", chat_id)
                except Exception:
                    logger.exception("Автоответ не отправился в чат %s", chat_id)

        if self.config.notification_enabled("new_message"):
            self.notify(
                "💬 <b>{user}</b>:\n{text}".format(
                    user=html.escape(str(username or "Покупатель")),
                    text=html.escape(text or "[изображение]"),
                ),
                funpay_chat_id=chat_id,
                kind="new_message",
            )


class FunPayEngine:
    """Жизненный цикл подключения к FunPay: runner, вечный онлайн, поднятие."""

    def __init__(
        self,
        config: Config,
        base_dir: str | Path,
        state: StateStore,
        notifier: Notifier,
        plugins: PluginManager | None = None,
    ):
        self.config = config
        self.base_dir = Path(base_dir)
        self.state = state
        self.notify = notifier
        self.plugins = plugins
        self.handler = EventHandler(config, base_dir, state, notifier, plugins)
        self.account: Any = None
        self.runner: Any = None
        self.running = False
        self.last_error = ""
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._next_raise: dict[int, float] = {}

    @property
    def username(self) -> str:
        return str(getattr(self.account, "username", "") or "")

    def start(self) -> tuple[bool, str]:
        if self.running:
            return True, "Движок FunPay уже запущен."
        ok, message, account = test_connection(self.config)
        if not ok or account is None:
            self.last_error = message
            return False, message
        self.account = account
        self.handler.account = account
        if self.plugins:
            self.plugins.context.account = account
            self.plugins.context.send_funpay_message = self.handler.send_to_buyer
        self._stop.clear()
        self.running = True
        self.last_error = ""

        thread = threading.Thread(target=self._event_loop, name="spacefunpay-runner", daemon=True)
        thread.start()
        self._threads.append(thread)

        raise_thread = threading.Thread(target=self._raise_loop, name="spacefunpay-raise", daemon=True)
        raise_thread.start()
        self._threads.append(raise_thread)

        if self.plugins:
            self.plugins.emit("on_start")
        logger.info("SpaceFunPay подключён к FunPay как %s", self.username)
        return True, message

    def stop(self) -> None:
        """Остановить движок. Поток runner замораживается через pause().

        Runner.listen() блокируется внутри генератора, поэтому поток нельзя
        завершить снаружи; он остаётся демоном на паузе и не делает запросов.
        При перезапуске создаётся новый Account+Runner.
        """
        self._stop.set()
        self.running = False
        if self.runner is not None:
            try:
                self.runner.pause()
            except Exception:
                pass
        self.runner = None
        self.account = None
        self.handler.account = None

    def restart(self) -> tuple[bool, str]:
        self.stop()
        return self.start()

    def _event_loop(self) -> None:
        # Вечный онлайн: сам runner регулярно дёргает FunPay, аккаунт виден
        # онлайн, пока включён модуль always_online. Если модуль выключен,
        # события всё равно нужны для автовыдачи/уведомлений, поэтому опрос
        # продолжается, но с увеличенным интервалом.
        try:
            api = load_funpay_api()
            self.runner = api.Runner(self.account)
            delay = self.config.requests_delay
            if not self.config.module_enabled("always_online"):
                delay = max(delay, 30.0)
            for event in self.runner.listen(requests_delay=delay):
                if self._stop.is_set():
                    break
                self.handler.handle(event)
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.last_error = str(exc)
                logger.exception("Цикл событий FunPay упал")
                self.notify(f"❌ SpaceFunPay: цикл событий FunPay упал: {html.escape(str(exc))}",
                            kind="error")
                self.running = False

    def _raise_loop(self) -> None:
        while not self._stop.wait(5):
            if not self.config.module_enabled("auto_raise") or self.account is None:
                continue
            try:
                self.raise_due_categories()
            except Exception:
                logger.exception("Ошибка автоподнятия лотов")
            interval = int(self.config.section("raise").get("check_interval_seconds") or 300)
            if self._stop.wait(max(30, interval)):
                break

    def raise_due_categories(self, now: float | None = None) -> list[str]:
        """Поднять лоты категорий, у которых подошёл срок. Возвращает имена."""
        if self.account is None:
            return []
        now = time.time() if now is None else now
        exclude = {int(i) for i in self.config.section("raise").get("exclude_category_ids") or []}
        min_interval = int(self.config.section("raise").get("min_interval_seconds") or 3600)
        raised: list[str] = []
        for category in list(getattr(self.account, "categories", []) or []):
            category_id = int(getattr(category, "id"))
            if category_id in exclude or now < self._next_raise.get(category_id, 0):
                continue
            # Поднимаем только категории, где у продавца реально есть лоты:
            # проверяем через подкатегории категории и свои лоты в них.
            if not self._category_has_my_lots(category):
                self._next_raise[category_id] = now + min_interval
                continue
            try:
                wait = self.account.raise_lots(category_id)
                wait_seconds = int(wait) if wait else min_interval
                self._next_raise[category_id] = now + max(wait_seconds, min_interval)
                raised.append(str(getattr(category, "name", category_id)))
                self.state.bump("raises")
                if self.plugins:
                    self.plugins.emit("on_raise", str(getattr(category, "name", category_id)))
            except Exception as exc:  # noqa: BLE001 - RaiseError с wait_time и прочие
                wait_time = getattr(exc, "wait_time", None)
                self._next_raise[category_id] = now + (int(wait_time) if wait_time else min_interval)
                logger.info("Поднятие категории %s отложено: %s", category_id, exc)
        if raised and self.config.notification_enabled("raise"):
            self.notify("⬆️ Лоты подняты: " + html.escape(", ".join(raised)), kind="raise")
        return raised

    def _category_has_my_lots(self, category: Any) -> bool:
        try:
            subcategories = category.get_subcategories()
        except Exception:
            return True  # не смогли проверить — пробуем поднять, FunPay сам скажет
        for subcategory in subcategories:
            # Валютные подкатегории (chips) не поднимаются.
            if _enum_name(getattr(subcategory, "type", None)) == "CURRENCY":
                continue
            try:
                lots = self.account.get_my_subcategory_lots(int(subcategory.id))
            except Exception:
                continue
            if lots:
                return True
        return False

    def my_lots(self) -> list[Any]:
        """Лоты продавца для выбора в Telegram-панели."""
        if self.account is None:
            return []
        profile = self.account.get_user(int(self.account.id))
        return list(profile.get_lots())
