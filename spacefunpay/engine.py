"""Движок FunPay: подключение, события, автовыдача, автоответы, поднятие лотов.

Модуль не импортирует FunPayAPI на уровне файла: библиотека подгружается
лениво при подключении. Благодаря этому логику событий можно тестировать
на фейковом аккаунте без установленной FunPayAPI, а Telegram-панель
работает ещё до того, как задан golden_key.
"""
from __future__ import annotations

import html
import re
from types import SimpleNamespace
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__, templates
from .ai_chat import (AI_OFF_TEXT, AI_ON_TEXT, EMPTY_QUESTION_TEXT,
                      ERROR_TEXT, NO_LOT_TEXT, ask_ai_about_lot,
                      lot_id_from_link, parse_ai_command, parse_ai_toggle,
                      with_signature)
from .autoresponse import AutoResponseRule, build_reply, find_rule as find_answer_rule
from .config import Config
from .delivery import DeliveryRule, DeliveryService, order_title
from .lots import (DEFAULT_SCAN_SPEED, SCAN_SPEEDS, LotsCache, LotsScanner,
                   catalog_entries, lot_namespace, lot_to_dict, order_entries,
                   scannable_entries)
from .plugins import PluginContext, PluginManager
from .schedules import Scheduler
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


def _split_message(text: str, limit: int = 2000) -> list[str]:
    """Порезать длинное сообщение на части по абзацам/строкам."""
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit and current:
            chunks.append(current)
            current = ""
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        current += line
    if current:
        chunks.append(current)
    return chunks


def _enum_name(value: Any) -> str:
    return str(getattr(value, "name", value) or "")



_USERNAME_FIELD_HINTS = ("username", "юзернейм", "telegram", "логин", "login")
_TELEGRAM_LOT_HINTS = ("telegram", "звёзд", "звезд", "stars")


def _clean_username(value: Any) -> str:
    """Юзернейм из поля заказа: без @, пробелов и мусора вокруг."""
    text = str(value or "").strip()
    if not text:
        return ""
    # Покупатель мог вписать «@name» или ссылку t.me/name.
    text = text.split()[0]
    text = re.sub(r"^(?:https?://)?(?:t\.me|telegram\.me)/", "", text,
                  flags=re.I)
    text = text.lstrip("@").strip("/.,;:")
    return text if re.fullmatch(r"[A-Za-z0-9_]{3,64}", text) else ""


def _field_value(field: Any) -> str:
    value = getattr(field, "value", field)
    if isinstance(value, dict):
        value = value.get("ru") or value.get("en") or ""
    return str(value or "")


def order_tg_username(order: Any) -> str:
    """Username, который покупатель заполнил в поле заказа, или "".

    FunPayAPI: значения полей лота лежат в ``Order.fields``
    (``type_data.fields`` ответа api/orders/get), а поле получателя
    («имя персонажа», у Telegram Stars — TELEGRAM USERNAME) приходит
    как ``Order.player`` (``type_data.player``). Player берём только
    для телеграмных лотов: у игр там ID/ник персонажа, и сообщение
    про юзернейм туда слать нельзя.
    """
    fields = getattr(order, "fields", None) or {}
    if isinstance(fields, dict):
        for key, field in fields.items():
            if str(key).casefold() in ("summary", "desc", "payment_msg"):
                continue
            label = f"{key} {getattr(field, 'name', '') or ''}".casefold()
            if any(hint in label for hint in _USERNAME_FIELD_HINTS):
                username = _clean_username(_field_value(field))
                if username:
                    return username
    subcategory = getattr(order, "subcategory", None)
    haystack = " ".join(str(x or "") for x in (
        order_title(order),
        getattr(subcategory, "name", ""),
        getattr(subcategory, "fullname", ""),
        getattr(order, "subcategory_name", ""),
    )).casefold()
    if any(hint in haystack for hint in _TELEGRAM_LOT_HINTS):
        return _clean_username(getattr(order, "player", ""))
    return ""


def order_stars_amount(order: Any) -> str:
    """Номинал звёзд из заказа: поле количества или название лота."""
    fields = getattr(order, "fields", None) or {}
    nominal = None
    if isinstance(fields, dict):
        for key, field in fields.items():
            label = f"{key} {getattr(field, 'name', '') or ''}".casefold()
            if "quantity" in label or "количество" in label:
                match = re.search(r"\d+", _field_value(field))
                if match:
                    nominal = int(match.group())
                    break
    if nominal is None:
        match = re.search(r"(\d+)\s*(?:звёзд|звезд|stars?)",
                          order_title(order), flags=re.I)
        if match:
            nominal = int(match.group(1))
    if nominal is None:
        return order_title(order)
    try:
        amount = max(1, int(getattr(order, "amount", 1) or 1))
    except (TypeError, ValueError):
        amount = 1
    return str(nominal * amount)


def load_funpay_api() -> Any:
    """Импортировать FunPayAPI или понятно объяснить, что её нет."""
    try:
        import FunPayAPI  # type: ignore

        if getattr(FunPayAPI, "__spacefunpay_stub__", False):
            raise ImportError("FunPayAPI — заглушка compat-слоя плагинов")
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


def parse_offers_hidden(html_text: str) -> bool | None:
    """Режим предложений со страницы funpay.com/account/settings.

    В разделе «Торговля» переключатель trade-lock: активный пункт
    megaswitch-radio data-value="0" — «Показывать мои предложения»,
    data-value="1" — «Скрывать мои предложения». None — не распознано.
    """
    for match in re.finditer(
            r'megaswitch-radio([^"]*)"\s+data-value="([01])".{0,400}?'
            r'(Показывать|Скрывать) мои предложения',
            html_text or "", re.S):
        if "active" in match.group(1):
            return match.group(2) == "1"
    return None


def parse_csrf_token(html_text: str) -> str | None:
    """csrf-token из data-app-data страницы FunPay (для POST настроек)."""
    match = re.search(r'csrf-token&quot;:&quot;([^&"]+)', html_text or "")
    if match:
        return match.group(1)
    match = re.search(r'"csrf-token"\s*:\s*"([^"]+)"', html_text or "")
    return match.group(1) if match else None


def parse_trade_lock_user(html_text: str) -> str | None:
    """userId из блока trade-lock-setting-box страницы настроек."""
    match = re.search(r'trade-lock-setting-box"\s+data-user="(\d+)"',
                      html_text or "")
    return match.group(1) if match else None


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
        self._notify_raw = notifier
        self.plugins = plugins
        self.chat_sync: Any = None  # нативная синхронизация чатов (app)
        # Предложения скрыты на сайте (account/settings → Торговля):
        # фон почти выключен, команды продавца продолжают работать.
        self.offers_hidden: bool | None = None
        self.native: Any = None     # встроенные модули (app)
        self.account: Any = None
        # ИИ-помощник #ai: create подменяется в тестах, запрос к g4f
        # уходит в отдельный поток, чтобы не тормозить события FunPay.
        self.ai_create: Any = None
        self.ai_async = True

    def notify(self, text: str, **kwargs: Any) -> Any:
        try:
            return self._notify_raw(text, **kwargs)
        except TypeError:
            kwargs.pop("order_id", None)
            return self._notify_raw(text, **kwargs)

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
            out_of_stock_template=self.config.template("out_of_stock"),
            multi_delivery=self.config.module_enabled("multi_delivery"),
        )

    def blacklist_blocks(self, username: str, user_id: Any, what: str) -> bool:
        """Заблокировано ли действие для покупателя из чёрного списка."""
        if not self.config.module_enabled("blacklist"):
            return False
        if not self.config.is_blacklisted(username, user_id):
            return False
        return bool(self.config.section("blacklist").get(f"block_{what}", True))

    def send_to_buyer(self, chat_id: Any, text: str,
                      watermark: bool = True) -> Any:
        """Отправить сообщение покупателю с обработкой служебных вставок.

        Поддерживаются, как привычно пользователям Cardinal:
        - подпись (watermark) в начале, если задана в конфиге;
        - ``$photo=<ID>`` — отправить картинку FunPay по ID;
        - ``$sleep=<секунды>`` — пауза между частями сообщения;
        - длинные тексты режутся на части.
        """
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        text = str(text or "")
        mark = str(self.config.data.get("watermark") or "").strip()
        # Подпись не ставим, если сообщение — только фото/паузы:
        # «только картинка» должна уйти без лишнего текста.
        only_service = not re.sub(
            r"\$photo=\d+|\$sleep=\d+(?:\.\d+)?", "", text).strip()
        if watermark and mark and not only_service \
                and not text.startswith(mark):
            text = f"{mark} {text}"
        parts = re.split(r"(\$photo=\d+|\$sleep=\d+(?:\.\d+)?)", text)
        result = None
        sent_any = False
        for part in parts:
            if not part:
                continue
            photo = re.fullmatch(r"\$photo=(\d+)", part)
            sleep = re.fullmatch(r"\$sleep=(\d+(?:\.\d+)?)", part)
            if photo:
                send_image = getattr(self.account, "send_image", None)
                if callable(send_image):
                    result = send_image(chat_id, int(photo.group(1)))
                    sent_any = True
                continue
            if sleep:
                time.sleep(min(60.0, float(sleep.group(1))))
                continue
            for chunk in _split_message(part):
                if not chunk.strip():
                    continue
                result = self.account.send_message(chat_id, chunk)
                sent_any = True
        if not sent_any and text.strip():
            result = self.account.send_message(chat_id, text)
        return result

    # --- диспетчер -------------------------------------------------------------
    def handle(self, event: Any) -> None:
        kind = type(event).__name__
        try:
            # Нативная синхронизация чатов: сообщение в тему форума,
            # эхо своих сообщений из Telegram помечается sync_ignore.
            if self.chat_sync is not None and kind == "NewOrderEvent":
                try:
                    self.chat_sync.handle_order(event.order)
                except Exception:  # noqa: BLE001
                    logger.exception("Синхронизация чатов упала на заказе")
            if self.chat_sync is not None \
                    and kind == "OrderStatusChangedEvent":
                try:
                    self.chat_sync.handle_order_status(event.order)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "Синхронизация чатов упала на статусе заказа")
            # Плагины Cardinal первыми: они могут пометить событие
            # sync_ignore (своё сообщение из Telegram-темы) и создать
            # тему чата до наших уведомлений.
            if self.plugins and kind in ("NewMessageEvent", "NewOrderEvent",
                                         "InitialChatEvent"):
                self.plugins.dispatch_cardinal_event(event)
            if kind == "NewOrderEvent":
                self.on_new_order(event.order)
            elif kind == "OrderStatusChangedEvent":
                self.on_order_status(event.order)
            elif kind == "NewMessageEvent":
                # Сначала обработка (приветствие уходит покупателю),
                # потом сообщение в тему синка: если приветствие было,
                # синк объединит «смотрит + сообщение + приветствие»
                # в одно сообщение темы с разделителями, а эхо самого
                # приветствия подавит.
                native_ignore = False
                if self.chat_sync is not None:
                    try:
                        native_ignore = bool(
                            self.chat_sync.is_echo(event.message))
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "Синхронизация чатов упала на проверке эха")
                greeting_sink: list[str] = []
                try:
                    self.on_new_message(
                        event.message,
                        sync_ignore=native_ignore or bool(
                            getattr(event, "sync_ignore", False)),
                        greeting_sink=greeting_sink)
                finally:
                    if self.chat_sync is not None:
                        try:
                            self.chat_sync.handle_funpay_message(
                                event.message,
                                greeting_text=(greeting_sink[0]
                                               if greeting_sink else None))
                        except Exception:  # noqa: BLE001
                            logger.exception(
                                "Синхронизация чатов упала на сообщении")
            elif "Review" in kind:
                review = (getattr(event, "review", None)
                          or getattr(event, "order", None) or event)
                self.on_review(review)
            # InitialChat/InitialOrder/ChatsListChanged и т.п. — служебные,
            # на них не реагируем: иначе при старте бот «выдаст» старые заказы.
        except Exception:
            logger.exception("Ошибка обработки события %s", kind)

    # --- заказы ----------------------------------------------------------------
    def _note_order_chat_state(self, order: Any, status: str = "") -> None:
        """Оплаченный заказ в чате: приветствие там больше не уместно.

        Покупатель уже оплатил и прислал данные — «продавец скоро
        подключится» выглядит глупо (жалоба Maxim 11.12). Закрытие или
        возврат снимают отметку, приветствие снова разрешено.
        """
        chat_id = getattr(order, "chat_id", None)
        if chat_id is None:
            return
        status = status or _enum_name(getattr(order, "status", None))
        if status == "PAID":
            self.state.mark_chat_paid_order(
                chat_id, getattr(order, "id", ""))
        elif status in ("CLOSED", "REFUNDED", "PARTIALLY_REFUNDED"):
            self.state.clear_chat_paid_order(chat_id)

    def on_new_order(self, order_shortcut: Any) -> None:
        self.state.bump("orders")
        order = self._full_order(order_shortcut)
        if self.plugins:
            self.plugins.emit("on_new_order", order)
        if self.offers_hidden:
            # Предложения скрыты на сайте: автовыдача и обработка заказов
            # выключены. Уведомление о заказе ниже всё равно уйдёт админу,
            # команды продавца в чате продолжают работать.
            logger.info("Заказ %s: предложения скрыты, автовыдача пропущена",
                        getattr(order, "id", "?"))
        elif self.native is not None:
            try:
                self.native.on_new_order(order)
            except Exception:  # noqa: BLE001
                logger.exception("Встроенные модули упали на новом заказе")

        status = _enum_name(getattr(order, "status", None))
        self._note_order_chat_state(order, status)
        title = order_title(order)
        buyer = getattr(order, "buyer_username", "") or "?"
        self.state.record_sale(
            getattr(order, "id", ""), getattr(order, "price", getattr(order, "sum", 0)),
            currency=str(getattr(order, "currency", "") or ""), title=title,
            buyer=str(buyer), status=status)
        if self.config.is_blacklisted(str(buyer), getattr(order, "buyer_id", None)):
            self.notify(
                f"🚫 Заказ #{html.escape(str(getattr(order, 'id', '?')))} от "
                f"{html.escape(str(buyer))} — покупатель в чёрном списке, "
                "автовыдача пропущена.",
                funpay_chat_id=getattr(order, "chat_id", None), kind="new_order")
            return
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
                order_id=getattr(order, "id", None),
            )

        if status and status != "PAID":
            return  # выдаём только оплаченные заказы
        if self.offers_hidden:
            return
        self._maybe_after_payment(order)
        self._maybe_tg_username_message(order)
        if self.native is not None:
            try:
                self.native.maybe_donatov_cart(
                    order, order_tg_username(order))
            except Exception:  # noqa: BLE001
                logger.exception("Корзина Donatov по заказу упала")
        if not self.config.module_enabled("auto_delivery"):
            return
        delay = self._delivery_delay(order)
        if delay > 0:
            logger.info("Заказ %s: выдача через %s сек", getattr(order, "id", "?"), delay)
            threading.Timer(delay, self._deliver_order, args=(order,)).start()
            return
        self._deliver_order(order)

    def _delivery_delay(self, order: Any) -> int:
        """Задержка выдачи: правило важнее общей настройки."""
        service = self.delivery_service()
        from .delivery import find_rule as find_delivery_rule
        rule = find_delivery_rule(service.rules, order)
        if rule is not None and rule.delay_seconds is not None:
            return max(0, int(rule.delay_seconds))
        try:
            return max(0, int(self.config.section("delivery").get("delay_seconds") or 0))
        except (TypeError, ValueError):
            return 0

    def _deliver_order(self, order: Any) -> None:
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
            self._maybe_thank_you(order)
            self._maybe_low_stock(result.rule, result.remaining)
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
        elif result.status == "empty_template":
            logger.warning("Заказ %s: шаблон автовыдачи пустой и фото "
                           "не привязано (правило %s)",
                           getattr(order, "id", "?"),
                           result.rule.name if result.rule else "?")
            self.notify(
                "⚠️ <b>Автовыдача: пустой шаблон</b> по заказу #{oid}, "
                "правило «{rule}». Фото не привязано — покупателю ничего "
                "не отправлено, выдайте вручную или привяжите фото "
                "в панели: /menu → Автовыдача.".format(
                    oid=html.escape(str(getattr(order, "id", "?"))),
                    rule=html.escape(result.rule.name if result.rule else "?"),
                ),
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="delivery",
            )
        elif result.status == "no_rule":
            logger.info("Заказ %s: нет правила автовыдачи", getattr(order, "id", "?"))


    def _order_message_delay(self, key: str) -> float:
        """Задержка сообщения по заказу из панели, секунды (0 — сразу)."""
        try:
            minutes = float(self.config.section("order_messages")
                            .get(key) or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        return max(0.0, minutes) * 60

    def _send_order_message(self, chat_id: Any, text: str,
                            delay_seconds: float, what: str,
                            order_id: Any, text_factory=None) -> None:
        def send() -> None:
            try:
                # text_factory собирает текст в момент отправки: за время
                # задержки обстоятельства могли измениться (например,
                # покупатель успел оставить отзыв). Пустой результат —
                # осознанная тишина, ничего не отправляем.
                final = text_factory() if text_factory is not None else text
                if final:
                    self.send_to_buyer(chat_id, final)
            except Exception:
                logger.exception("%s по заказу %s не ушло", what, order_id)

        if delay_seconds > 0:
            timer = threading.Timer(delay_seconds, send)
            timer.daemon = True
            timer.start()
            logger.info("%s по заказу %s уйдёт через %.0f сек",
                        what, order_id, delay_seconds)
        else:
            send()

    def _maybe_after_payment(self, order: Any) -> None:
        """Своё сообщение после оплаты. По умолчанию ВЫКЛЮЧЕНО: у продавца
        оно обычно уже настроено в самом лоте на FunPay, дублировать нельзя."""
        if not self.config.module_enabled("after_payment_message"):
            return
        order_id = getattr(order, "id", None)
        chat_id = getattr(order, "chat_id", None)
        if chat_id is None or self.account is None:
            return
        if order_id is not None and self.state.is_paid_message_sent(order_id):
            return
        text_template = self.config.template("after_payment")
        if not text_template:
            return
        if order_id is not None:
            self.state.mark_paid_message_sent(order_id)
        self._send_order_message(
            chat_id, templates.render(text_template, {
                "username": getattr(order, "buyer_username", "") or "",
                "buyer_id": getattr(order, "buyer_id", "") or "",
                "order_id": order_id or "",
                "lot_name": order_title(order),
                "price": getattr(order, "price", getattr(order, "sum", "")),
                "currency": getattr(order, "currency", "") or "",
                "chat_id": chat_id,
                "seller": str(getattr(self.account, "username", "") or ""),
            }),
            self._order_message_delay("after_payment_delay_minutes"),
            "Сообщение после оплаты", order_id)

    def _maybe_tg_username_message(self, order: Any) -> None:
        """Подтверждение покупателю с username из поля заказа (Stars).

        Только если поле реально заполнено; один раз на заказ.
        Сообщение лота после оплаты не дублирует — это отдельный текст
        про юзернейм получателя.
        """
        if not self.config.module_enabled("tg_username_message"):
            return
        order_id = getattr(order, "id", None)
        chat_id = getattr(order, "chat_id", None)
        if chat_id is None or self.account is None:
            return
        if order_id is not None and self.state.is_tg_username_sent(order_id):
            return
        tg_username = order_tg_username(order)
        if not tg_username:
            return
        text_template = self.config.template("tg_username")
        if not text_template:
            return
        if self.blacklist_blocks(
                str(getattr(order, "buyer_username", "") or ""),
                getattr(order, "buyer_id", None), "response"):
            return
        if order_id is not None:
            self.state.mark_tg_username_sent(order_id)
        self._send_order_message(
            chat_id, templates.render(text_template, {
                "tg_username": tg_username,
                "stars": order_stars_amount(order),
                "username": getattr(order, "buyer_username", "") or "",
                "buyer_id": getattr(order, "buyer_id", "") or "",
                "order_id": order_id or "",
                "lot_name": order_title(order),
                "price": getattr(order, "price", getattr(order, "sum", "")),
                "currency": getattr(order, "currency", "") or "",
                "chat_id": chat_id,
                "seller": str(getattr(self.account, "username", "") or ""),
            }),
            0, "Сообщение с username из поля заказа", order_id)

    def _is_seller_message(self, message: Any) -> bool:
        author_id = getattr(message, "author_id", None)
        my_id = getattr(self.account, "id", None)
        if author_id is not None and my_id is not None:
            try:
                return int(author_id) == int(my_id)
            except (TypeError, ValueError):
                pass
        author = str(getattr(message, "author", "") or "").casefold()
        me = str(getattr(self.account, "username", "") or "").casefold()
        return bool(author and me and author == me)

    def _maybe_seller_done_command(self, message: Any) -> bool:
        """Продавец написал /готово в чат -> шаблон «Заказ выполнен» туда же.

        Только свои сообщения, точное совпадение команды (если не выключено
        в настройках), защита от петли (by_bot и сам шаблон не триггерят)
        и от дублей по id сообщения. True — команда обработана.
        """
        if not self.config.module_enabled("seller_done_command"):
            return False
        if getattr(message, "by_bot", False):
            return False
        if not self._is_seller_message(message):
            return False
        text = str(getattr(message, "text", "") or "").strip()
        if not text:
            return False
        command_map = self.config.seller_command_map()
        exact = bool(self.config.section("seller_commands").get("exact", True))
        lowered = text.casefold()
        matched_command = lowered if lowered in command_map else None
        if matched_command is None and not exact:
            for cmd in sorted(command_map, key=len, reverse=True):
                if lowered.startswith(cmd + " ") or \
                        lowered.startswith(cmd + "\n"):
                    matched_command = cmd
                    break
        if matched_command is None:
            return False
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None or self.account is None:
            return False
        message_id = getattr(message, "id", None)
        if message_id is not None and self.state.is_seller_command_seen(message_id):
            return True  # дубль события: второй раз не шлём
        text_template = command_map.get(matched_command) or \
            self.config.template("order_done")
        if not text_template or text_template.strip().casefold() == lowered:
            return False  # антипетля: шаблон не равен команде
        chat_name = str(getattr(message, "chat_name", "") or "")
        me = str(getattr(self.account, "username", "") or "")
        username = chat_name if chat_name.casefold() != me.casefold() else ""
        try:
            self.send_to_buyer(chat_id, templates.render(text_template, {
                "username": username,
                "chat_id": chat_id,
                "chat_name": username,
                "seller": me,
                "message_text": text,
            }))
        except Exception:
            logger.exception("Шаблон «Заказ выполнен» не отправился в чат %s",
                             chat_id)
            return True
        if message_id is not None:
            self.state.mark_seller_command_seen(message_id)
        logger.info("Команда продавца %r в чате %s: шаблон отправлен",
                    text, chat_id)
        if self.config.notification_enabled("command"):
            self.notify(
                f"✅ Команда «{html.escape(text)}» в чате с "
                f"{html.escape(username or 'покупателем')}: сообщение "
                "«Заказ выполнен» отправлено.",
                funpay_chat_id=chat_id, kind="command")
        return True

    def _maybe_ai_toggle(self, message: Any) -> bool:
        """Продавец написал #aioff/#aion в чат FunPay: переключить ИИ.

        Сама команда в чате уже видна покупателю (продавец написал её
        сам на FunPay), бот только меняет состояние и уведомляет админа.
        Из темы синк-группы команда покупателю не уходит — там её
        перехватывает chat_sync.
        """
        if getattr(message, "by_bot", False):
            return False
        if not self._is_seller_message(message):
            return False
        enabled = parse_ai_toggle(getattr(message, "text", ""))
        if enabled is None:
            return False
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None:
            return False
        message_id = getattr(message, "id", None)
        if message_id is not None and \
                self.state.is_seller_command_seen(message_id):
            return True
        self.state.set_ai_chat_enabled(chat_id, enabled)
        if message_id is not None:
            self.state.mark_seller_command_seen(message_id)
        try:
            self.send_to_buyer(
                chat_id,
                with_signature(AI_ON_TEXT if enabled else AI_OFF_TEXT))
        except Exception:  # noqa: BLE001 - уведомление не критично
            logger.debug("ИИ-помощник: уведомление о переключении "
                         "в чат %s не ушло", chat_id, exc_info=True)
        logger.info("ИИ-помощник в чате %s %s командой продавца",
                    chat_id, "включён" if enabled else "выключен")
        self.notify(
            f"{'🤖' if enabled else '🔕'} ИИ-помощник в чате с "
            f"{html.escape(str(getattr(message, 'chat_name', '') or 'покупателем'))} "
            f"{'включён (#aion)' if enabled else 'выключен (#aioff)'}.",
            funpay_chat_id=chat_id, kind="command")
        return True

    def _maybe_ai_question(self, message: Any, username: str,
                           author_id: Any) -> bool:
        """Покупатель написал «#ai <вопрос>»: ответ ИИ по просматриваемому лоту.

        True — команда обработана (ответ ушёл или сознательно молчим:
        выключено в чате/глобально, чёрный список).
        """
        question = parse_ai_command(getattr(message, "text", ""))
        if question is None:
            return False
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None or self.account is None:
            return True
        if not self.config.module_enabled("ai_chat_assistant"):
            return True
        if not self.state.ai_chat_enabled(chat_id):
            return True  # продавец выключил #aioff — молчим полностью
        if self.blacklist_blocks(str(username), author_id, "response"):
            return True
        ai_cfg = self.config.section("ai_chat")
        max_chars = int(ai_cfg.get("max_question_chars", 500) or 500)
        question = question[:max_chars]
        if self.ai_async:
            threading.Thread(
                target=self._answer_ai_question,
                args=(chat_id, question, username),
                name="spacefunpay-ai-chat", daemon=True).start()
        else:
            self._answer_ai_question(chat_id, question, username)
        return True

    def _answer_ai_question(self, chat_id: Any, question: str,
                            username: str) -> None:
        """Ответ на #ai: лот из looking_link чата или просьба открыть лот."""
        try:
            if not question:
                self.send_to_buyer(chat_id, with_signature(EMPTY_QUESTION_TEXT))
                return
            lot_id = None
            try:
                chat = self.account.get_chat(chat_id, with_history=False)
                lot_id = lot_id_from_link(
                    getattr(chat, "looking_link", ""))
            except Exception:  # noqa: BLE001 - чат недоступен = лота нет
                logger.debug("ИИ-помощник: get_chat %s не удался",
                             chat_id, exc_info=True)
            if lot_id is None:
                self.send_to_buyer(chat_id, with_signature(NO_LOT_TEXT))
                return
            # Кулдауна нет (приказ Maxim): каждый вопрос получает ответ,
            # от спама защищают только чёрный список и лимиты длины.
            fields = self.account.get_lot_fields(lot_id)
            title = (getattr(fields, "title_ru", "")
                     or getattr(fields, "title_en", "") or "")
            description = (getattr(fields, "description_ru", "")
                           or getattr(fields, "description_en", "") or "")
            answer = ask_ai_about_lot(
                str(title), str(description),
                getattr(fields, "price", None), question,
                create=self.ai_create)
            if not answer:
                logger.warning("ИИ-помощник: g4f не дал ответ в чате %s",
                               chat_id)
                self.send_to_buyer(chat_id, with_signature(ERROR_TEXT))
                self.notify(
                    f"🤖 ИИ-помощник не смог ответить покупателю "
                    f"{html.escape(str(username or '?'))} (g4f недоступен). "
                    f"Вопрос: {html.escape(question[:300])}",
                    funpay_chat_id=chat_id, kind="command")
                return
            self.send_to_buyer(chat_id, with_signature(answer))
            logger.info("ИИ-помощник ответил в чате %s по лоту %s",
                        chat_id, lot_id)
        except Exception:
            logger.exception("ИИ-помощник упал в чате %s", chat_id)

    def _maybe_thank_you(self, order: Any) -> None:
        if not self.config.module_enabled("thank_you"):
            return
        text_template = self.config.template("thank_you")
        if not text_template:
            return
        service = self.delivery_service()
        text = templates.render(
            text_template,
            service.template_values(order, [], str(getattr(self.account, "username", "") or "")))
        try:
            self.send_to_buyer(getattr(order, "chat_id", None), text)
        except Exception:
            logger.exception("Благодарность не отправилась, заказ %s", getattr(order, "id", "?"))

    def _maybe_low_stock(self, rule: DeliveryRule | None, remaining: int | None) -> None:
        if rule is None or remaining is None:
            return
        if not self.config.module_enabled("low_stock"):
            return
        threshold = rule.low_stock_threshold
        if threshold is None:
            try:
                threshold = int(self.config.section("delivery").get("low_stock_threshold") or 0)
            except (TypeError, ValueError):
                threshold = 0
        if threshold <= 0 and remaining > 0:
            return
        if not self.state.low_stock_should_warn(rule.name, remaining, threshold):
            return
        if self.config.notification_enabled("low_stock"):
            self.notify(
                f"📉 <b>Товар заканчивается:</b> правило «{html.escape(rule.name)}», "
                f"осталось {remaining} ед. Пополните склад: /menu → Автовыдача.",
                kind="low_stock")
        if self.plugins:
            self.plugins.emit("on_low_stock", rule, remaining)

    def _on_feedback_message(self, message: Any) -> None:
        text = getattr(message, "text", "") or ""
        match = re.search(r"#([A-Za-z0-9]+)", text)
        order_id = match.group(1) if match else ""
        if order_id:
            # Системное сообщение само по себе значит: отзыв по заказу
            # оставлен (или изменён). Запоминаем до get_order, чтобы при
            # подтверждении заказа не просить отзыв второй раз.
            self.state.mark_order_reviewed(order_id)
        review = None
        if order_id and self.account is not None:
            try:
                order = self.account.get_order(order_id)
                review = getattr(order, "review", None)
                if review is not None:
                    if not getattr(review, "order_id", None):
                        review.order_id = order_id
                    if not getattr(review, "author", None):
                        review.author = (getattr(message, "initiator_username", "")
                                         or getattr(order, "buyer_username", ""))
            except Exception:
                logger.debug("get_order для отзыва %s не удался", order_id,
                             exc_info=True)
        if review is None:
            review = SimpleNamespace(
                id=order_id or getattr(message, "id", None),
                order_id=order_id,
                author=getattr(message, "initiator_username", "") or "",
                author_id=getattr(message, "initiator_id", None),
                stars="", text=text)
        self.on_review(review)

    def on_review(self, review: Any) -> None:
        """Новый отзыв: уведомление, плагины, автоответ (если API позволяет)."""
        reviewed_order_id = getattr(review, "order_id", None)
        if reviewed_order_id:
            # До дедупа ниже: изменённый отзыв (FEEDBACK_CHANGED) не должен
            # слать второе уведомление, но факт отзыва по заказу важен.
            self.state.mark_order_reviewed(reviewed_order_id)
        review_id = getattr(review, "id", None) or getattr(review, "order_id", None)
        if review_id is not None and self.state.is_review_seen(review_id):
            return
        if review_id is not None:
            self.state.mark_review_seen(review_id)
        self.state.bump("reviews")
        if self.plugins:
            self.plugins.emit("on_review", review)
        if self.native is not None:
            try:
                self.native.on_review(review)
            except Exception:  # noqa: BLE001
                logger.exception("Встроенные модули упали на отзыве")
        username = (getattr(review, "buyer_username", None)
                    or getattr(review, "author", None)
                    or getattr(review, "chat_name", None)
                    or getattr(review, "username", "") or "")
        rating = getattr(review, "stars", None)
        if rating is None:
            rating = getattr(review, "rating", "")
        text = getattr(review, "text", "") or getattr(review, "comment", "") or ""
        order_id = getattr(review, "order_id", "") or ""
        if self.config.notification_enabled("review"):
            self.notify(
                "⭐ <b>Новый отзыв</b>"
                + (f" по заказу #{html.escape(str(order_id))}" if order_id else "")
                + f"\nПокупатель: {html.escape(str(username or '?'))}"
                + (f"\nОценка: {html.escape(str(rating))}" if rating != "" else "")
                + (f"\n{html.escape(str(text))}" if text else ""),
                kind="review", order_id=order_id or None)
        if not self.config.module_enabled("review_reply"):
            return
        if self.blacklist_blocks(str(username),
                                 getattr(review, "buyer_id", None), "response"):
            return
        # Отдельный текст/тумблер для каждой оценки 1-5; общий шаблон — фолбэк.
        reply_template = ""
        try:
            star = int(float(rating)) if rating != "" else 0
        except (TypeError, ValueError):
            star = 0
        per_star = (self.config.data.get("review_reply") or {}).get(str(star)) or {}
        if per_star:
            if not per_star.get("enabled", True):
                return
            reply_template = str(per_star.get("text") or "")
        if not reply_template:
            reply_template = self.config.template("review_reply")
        if not reply_template or self.account is None:
            return
        reply = templates.render(reply_template, {
            "username": username, "order_id": order_id, "rating": rating,
            "review_text": text,
            "seller": str(getattr(self.account, "username", "") or ""),
            "lot_name": order_title(review) if hasattr(review, "title") else "",
        })
        # FunPayAPI: account.send_review(order_id, text); остальные имена —
        # фолбэк для других версий библиотеки.
        reply = "\n".join(reply.splitlines()[:10])[:999]
        for method_name in ("send_review", "reply_to_review",
                            "send_review_reply", "review_reply", "answer_review"):
            method = getattr(self.account, method_name, None)
            if callable(method):
                try:
                    method(order_id or review_id, reply)
                    logger.info("Автоответ на отзыв %s отправлен", review_id)
                except Exception:
                    logger.exception("Автоответ на отзыв не отправился")
                return
        logger.warning("FunPayAPI не отдаёт метод ответа на отзыв — "
                       "автоответ пропущен, уведомление отправлено")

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
        restore = rule.auto_restore if rule.auto_restore is not None \
            else self.config.module_enabled("restore_lots")
        deactivate = rule.auto_deactivate if rule.auto_deactivate is not None \
            else self.config.module_enabled("deactivate_empty")
        want_active: bool | None = None
        if remaining is not None and remaining > 0 and restore:
            want_active = True
        if remaining == 0 and deactivate:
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

    def _order_has_review(self, order: Any) -> bool:
        """Есть ли уже отзыв по заказу.

        Источники по порядку: сам объект заказа, запомненные события
        NEW_FEEDBACK/FEEDBACK_CHANGED в state (переживают рестарт) и
        живой get_order().review — на случай, если отзыв оставили,
        пока бот был выключен.
        """
        order_id = getattr(order, "id", None)
        if getattr(order, "review", None) is not None:
            if order_id is not None:
                self.state.mark_order_reviewed(order_id)
            return True
        if order_id is not None and self.state.has_order_review(order_id):
            return True
        if order_id is not None and self.account is not None:
            get_order = getattr(self.account, "get_order", None)
            if callable(get_order):
                try:
                    full = get_order(str(order_id))
                except Exception:
                    logger.debug("get_order для проверки отзыва %s не удался",
                                 order_id, exc_info=True)
                    return False
                if full is not None and getattr(full, "review", None) is not None:
                    self.state.mark_order_reviewed(order_id)
                    return True
        return False

    def _maybe_order_confirm_reply(self, order: Any) -> None:
        """Ответ покупателю при подтверждении заказа (статус CLOSED), один раз.

        Если отзыв по заказу уже оставлен до подтверждения, просьбу об
        отзыве не повторяем: уходит отдельный шаблон благодарности
        order_confirm_reviewed (пустой шаблон — тишина).
        """
        if not self.config.module_enabled("order_confirm_reply"):
            return
        order_id = getattr(order, "id", None)
        chat_id = getattr(order, "chat_id", None)
        if chat_id is None or self.account is None:
            return
        if order_id is not None and self.state.is_order_confirmed(order_id):
            return
        if self.blacklist_blocks(
                str(getattr(order, "buyer_username", "") or ""),
                getattr(order, "buyer_id", None), "response"):
            return
        # Отдельный шаблон «спасибо + отзыв»; thank_you — только фолбэк,
        # если order_confirm стёрли, чтобы не было дубля с автовыдачей.
        # Для уже оставленного отзыва фолбэка нет: thank_you тоже просит
        # отзыв, а пустой order_confirm_reviewed — осознанная тишина.
        ask_template = (self.config.template("order_confirm")
                        or self.config.template("thank_you"))
        reviewed_template = self.config.template("order_confirm_reviewed")
        if not ask_template and not reviewed_template:
            return
        if order_id is not None:
            self.state.mark_order_confirmed(order_id)
        values = {
            "username": getattr(order, "buyer_username", "") or "",
            "buyer_id": getattr(order, "buyer_id", "") or "",
            "order_id": order_id or "",
            "lot_name": order_title(order),
            "price": getattr(order, "price", getattr(order, "sum", "")),
            "currency": getattr(order, "currency", "") or "",
            "seller": str(getattr(self.account, "username", "") or ""),
        }

        def build_text() -> str:
            # Выбор шаблона — в момент отправки: за время задержки
            # покупатель мог успеть оставить отзыв.
            template = (reviewed_template if self._order_has_review(order)
                        else ask_template)
            return templates.render(template, values) if template else ""

        self._send_order_message(
            chat_id, "", self._order_message_delay("confirm_delay_minutes"),
            "Ответ на подтверждение заказа", order_id,
            text_factory=build_text)

    def on_order_status(self, order: Any) -> None:
        self.state.record_sale(
            getattr(order, "id", ""), getattr(order, "price", getattr(order, "sum", 0)),
            currency=str(getattr(order, "currency", "") or ""),
            title=order_title(order),
            buyer=str(getattr(order, "buyer_username", "") or ""),
            status=_enum_name(getattr(order, "status", None)))
        if self.plugins:
            self.plugins.emit("on_order_status", order)
        if self.native is not None:
            try:
                self.native.on_order_status(order)
            except Exception:  # noqa: BLE001
                logger.exception("Встроенные модули упали на статусе заказа")
        status = _enum_name(getattr(order, "status", None))
        self._note_order_chat_state(order, status)
        if status == "CLOSED":
            self._maybe_order_confirm_reply(order)
        if not self.config.notification_enabled("order_status"):
            return
        if self.blacklist_blocks(
                str(getattr(order, "buyer_username", "") or ""),
                getattr(order, "buyer_id", None), "notify_orders"):
            return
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
    def _maybe_system_autoresponse(self, message: Any) -> None:
        """Автоответ на системное сообщение (правила с allow_system)."""
        if not self.config.module_enabled("auto_response"):
            return
        text = getattr(message, "text", None) or ""
        chat_id = getattr(message, "chat_id", None)
        if not text or chat_id is None:
            return
        rules = [r for r in self.autoresponse_rules() if r.allow_system]
        rule = find_answer_rule(rules, text)
        if rule is None:
            return
        cooldown = rule.cooldown_seconds or 60
        if self.state.cooldown_left(chat_id, cooldown) > 0:
            return
        values = {
            "username": getattr(message, "chat_name", "") or "",
            "chat_id": chat_id,
            "seller": str(getattr(self.account, "username", "") or ""),
            "message_text": text,
        }
        try:
            self.send_to_buyer(chat_id, templates.render(rule.response, values))
            self.state.mark_cooldown(chat_id)
            logger.info("Автоответ на системное сообщение в чат %s", chat_id)
        except Exception:
            logger.exception("Автоответ на системное сообщение не ушёл")

    def _maybe_greeting(self, message: Any,
                        greeting_sink: list | None = None) -> bool:
        """Приветствие покупателю с кулдауном; True — отправлено."""
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None or self.offers_hidden:
            return False
        if not self.config.module_enabled("greeting"):
            return False
        author_id = getattr(message, "author_id", None)
        # У системных сообщений автор — FunPay, покупатель — имя чата.
        username = (getattr(message, "chat_name", "")
                    if author_id == 0 else
                    getattr(message, "author", "")) or \
            getattr(message, "chat_name", "") or ""
        if self.blacklist_blocks(str(username), author_id, "response"):
            return False
        if self.state.chat_has_paid_order(chat_id):
            # В чате уже оплаченный заказ: покупатель прислал данные
            # для выполнения, приветствие «продавец скоро подключится»
            # тут не к месту.
            return False
        greeting_cfg = self.config.section("greeting")
        if not self.state.greeting_due(
                chat_id,
                cooldown_days=float(
                    greeting_cfg.get("cooldown_days", 1) or 0),
                only_new_chats=bool(
                    greeting_cfg.get("only_new_chats", False))):
            return False
        greeting = self.config.template("greeting")
        if not greeting:
            return False
        values = {
            "username": username,
            "chat_id": chat_id,
            "seller": str(getattr(self.account, "username", "") or ""),
            "lot_name": "",
            "order_id": "",
            "message_text": getattr(message, "text", None) or "",
        }
        rendered = templates.render(greeting, values)
        try:
            self.send_to_buyer(chat_id, rendered)
        except Exception:
            logger.exception(
                "Не удалось отправить приветствие в чат %s", chat_id)
            return False
        self.state.mark_greeting_sent(chat_id)
        if greeting_sink is not None:
            greeting_sink.append(rendered)
        return True

    def on_new_message(self, message: Any, sync_ignore: bool = False,
                       greeting_sink: list | None = None) -> None:
        # #aioff/#aion продавца и команда продавца (/готово) — до
        # пропуска своих сообщений. Работает и из Telegram-темы
        # синк-плагина (sync_ignore её не глушит).
        if self._maybe_ai_toggle(message):
            return
        if self._maybe_seller_done_command(message):
            return
        if sync_ignore:
            # Своё сообщение, отправленное из Telegram через плагин
            # синхронизации: ни уведомлений, ни автоответов — без эха.
            return
        author_id = getattr(message, "author_id", None)
        my_id = getattr(self.account, "id", None)
        if author_id is not None and my_id is not None and int(author_id) == int(my_id):
            return  # остальные свои сообщения не обрабатываем
        if getattr(message, "by_bot", False):
            return
        msg_type = _enum_name(getattr(message, "type", None))
        if msg_type in ("NEW_FEEDBACK", "FEEDBACK_CHANGED"):
            # Системное сообщение об отзыве: order_id только в тексте,
            # сам отзыв достаём через get_order(include_review=True).
            self._on_feedback_message(message)
            return
        if author_id == 0 or (msg_type and msg_type != "NON_SYSTEM"):
            # Системное сообщение об оплате/закрытии заказа: даже если
            # событие заказа потерялось, по нему видно контекст чата.
            sys_chat = getattr(message, "chat_id", None)
            sys_text = (getattr(message, "text", None) or "").casefold()
            if msg_type in ("ORDER_PURCHASED", "ORDER_REOPENED") or (
                    "оплатил" in sys_text and "заказ" in sys_text):
                self.state.mark_chat_paid_order(sys_chat)
            elif msg_type in ("ORDER_CONFIRMED", "ORDER_CONFIRMED_BY_ADMIN",
                              "REFUND", "REFUND_BY_ADMIN",
                              "PARTIAL_REFUND"):
                self.state.clear_chat_paid_order(sys_chat)
            # Системные сообщения FunPay: обычные автоответы не срабатывают,
            # но правила с allow_system — да (например, сообщение о возврате).
            # Приветствие на системные — только если Maxim включил тумблер
            # «Отвечать на системные сообщения» (по умолчанию выкл).
            if not bool(self.config.section("greeting")
                        .get("ignore_system", True)):
                self._maybe_greeting(message, greeting_sink)
            self._maybe_system_autoresponse(message)
            return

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
            "message_text": text,
        }

        block_response = self.blacklist_blocks(str(username), author_id, "response")
        first_message = chat_id is not None and not self.state.is_greeted(chat_id)
        # #ai <вопрос> — ИИ-помощник по просматриваемому лоту; приветствие
        # и автоответчик на эту команду не срабатывают, чтобы не было дубля.
        ai_handled = self._maybe_ai_question(message, str(username),
                                             author_id)
        greeted_now = False if ai_handled else self._maybe_greeting(
            message, greeting_sink)

        if (not ai_handled and not block_response
                and self.config.module_enabled("auto_response")
                and not greeted_now):
            rule = find_answer_rule(self.autoresponse_rules(), text)
            if rule is not None:
                only_first = rule.only_first or bool(
                    self.config.section("auto_response").get("only_first_message"))
                cooldown = rule.cooldown_seconds or int(
                    self.config.section("auto_response").get("cooldown_seconds") or 0)
                if only_first and not first_message:
                    rule = None
                elif chat_id is not None and self.state.cooldown_left(chat_id, cooldown) > 0:
                    logger.debug("Автоответ в чат %s пропущен: кулдаун", chat_id)
                    rule = None
            if rule is not None:
                reply = templates.render(rule.response, values)
                try:
                    self.send_to_buyer(chat_id, reply)
                    if chat_id is not None:
                        self.state.mark_cooldown(chat_id)
                    logger.info("Автоответ в чат %s", chat_id)
                except Exception:
                    logger.exception("Автоответ не отправился в чат %s", chat_id)
                if (rule.notify and self.config.notification_enabled("command")
                        and not self.blacklist_blocks(
                            str(username), author_id, "notify_commands")):
                    notify_text = (templates.render(rule.notification_text, values)
                                   if rule.notification_text else
                                   f"🤖 Команда «{rule.trigger}» от {username}")
                    self.notify(html.escape(notify_text),
                                funpay_chat_id=chat_id, kind="command")

        if first_message and chat_id is not None:
            # Фиксируем первый контакт чата независимо от модуля приветствия:
            # на этом завязаны greeting и only_first автоответов.
            self.state.mark_greeted(chat_id)

        if (self.config.notification_enabled("new_message")
                and not self.blacklist_blocks(str(username), author_id,
                                              "notify_messages")):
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
        chat_sync: Any = None,
    ):
        self.config = config
        self.base_dir = Path(base_dir)
        self.state = state
        self.notify = notifier
        self.plugins = plugins
        self.chat_sync = chat_sync
        self.handler = EventHandler(config, base_dir, state, notifier, plugins)
        self.handler.chat_sync = chat_sync
        self.scheduler = Scheduler(config)
        self.account: Any = None
        self.runner: Any = None
        self.offers_hidden: bool | None = None
        self._offers_checked_at = 0.0
        self.running = False
        self.last_error = ""
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._next_raise: dict[int, float] = {}
        self._last_raise: dict[int, float] = {}
        self._lots_cache_at: float = 0.0
        self._category_has_lots: dict[int, bool] = {}
        # Есть ли в категории АКТИВНЫЕ лоты: True/False/None (неизвестно).
        # Категории, где все лоты деактивированы, не поднимаем вовсе:
        # запрос впустую и ловит 429.
        self._category_active_lots: dict[int, bool | None] = {}
        self._category_names: dict[int, str] = {}
        self._raise_backoff_until: float = 0.0
        self._raise_failures: int = 0
        self._sleep = time.sleep
        # Кэш своих лотов (включая деактивированные) и фоновый скан игр.
        self.lots_cache = LotsCache(self.base_dir / "storage" / "lots_cache.json")
        self._scan_thread: threading.Thread | None = None
        self._scan_stop = threading.Event()
        self._scan_lock = threading.Lock()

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

        session_thread = threading.Thread(
            target=self._session_loop, name="spacefunpay-session", daemon=True)
        session_thread.start()
        self._threads.append(session_thread)

        if self.plugins:
            try:
                self.plugins.emit("on_start")
                self.plugins.dispatch_initial()
            except Exception:  # noqa: BLE001 - плагин не роняет старт
                logger.exception("Плагин упал при старте движка")
        logger.info("SpaceFunPay подключён к FunPay как %s", self.username)
        threading.Thread(target=lambda: self.check_offers_hidden(force=True),
                         name="spacefunpay-offers", daemon=True).start()
        return True, message

    def check_offers_hidden(self, force: bool = False) -> bool | None:
        """Прочитать режим предложений с account/settings.

        Период — расписание «Режим торговли» (дефолт 5 минут).

        Сайт — источник правды: скрыты предложения — фон почти выключен
        (вечный онлайн, автовыдача/заказы, приветствие), команды продавца
        работают. При смене режима уведомление админу один раз.
        """
        now = time.time()
        spec = self.scheduler.get_spec("trade_mode")
        ttl = float(spec["seconds"]) if spec.get("mode") == "interval" \
            else 300.0
        if not force and now - self._offers_checked_at < ttl:
            return self.offers_hidden
        if self.account is None:
            return self.offers_hidden
        self._offers_checked_at = now
        try:
            response = self.account.method(
                "get", "account/settings", {"accept": "*/*"}, {},
                raise_not_200=True)
            html_text = response.content.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            logger.warning("Режим предложений не прочитался", exc_info=True)
            return self.offers_hidden
        hidden = parse_offers_hidden(html_text)
        if hidden is None:
            logger.warning("Режим предложений на странице настроек "
                           "не распознан")
            return self.offers_hidden
        previous = self.offers_hidden
        self.offers_hidden = hidden
        self.handler.offers_hidden = hidden
        if previous != hidden:
            logger.info("Предложения на FunPay: %s",
                        "скрыты" if hidden else "показываются")
            if previous is not None or hidden:
                self.notify(
                    ("🙈 <b>Предложения скрыты на FunPay.</b>\n"
                     "Фон почти выключен: вечный онлайн, автовыдача/"
                     "обработка заказов и приветствие не работают. "
                     "Команды продавца (/готово и остальные) работают."
                     if hidden else
                     "👀 <b>Предложения снова показываются на FunPay.</b>\n"
                     "Бот функционирует полностью."),
                    kind="system")
        return hidden

    def set_offers_hidden(self, hidden: bool) -> tuple[bool, str]:
        """Переключить торговлю на FunPay: скрыть/показывать предложения.

        Тот же запрос, что делает сайт в account/settings → Торговля:
        POST trade/tradeLockSettings (csrf_token, userId, mode 0/1).
        После переключения режим перечитывается с сайта — сайт источник
        правды, уведомление о смене шлёт check_offers_hidden.
        """
        if self.account is None:
            return False, "FunPay не подключён."
        try:
            response = self.account.method(
                "get", "account/settings", {"accept": "*/*"}, {},
                raise_not_200=True)
            html_text = response.content.decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            return False, f"Не прочиталась страница настроек FunPay: {exc}"
        current = parse_offers_hidden(html_text)
        if current is hidden:
            self.offers_hidden = hidden
            self.handler.offers_hidden = hidden
            return True, ("Предложения уже скрыты." if hidden
                          else "Предложения уже показываются.")
        csrf = parse_csrf_token(html_text)
        user_id = parse_trade_lock_user(html_text) or getattr(
            self.account, "id", None)
        if not csrf or not user_id:
            return False, ("Не нашёл csrf/аккаунт на странице настроек — "
                           "переключить не получилось, режим не изменён.")
        try:
            self.account.method(
                "post", "trade/tradeLockSettings",
                {"accept": "application/json, text/javascript, */*",
                 "x-requested-with": "XMLHttpRequest"},
                {"csrf_token": csrf, "userId": str(user_id),
                 "mode": "1" if hidden else "0"},
                raise_not_200=True)
        except Exception as exc:  # noqa: BLE001
            return False, f"FunPay не принял переключение торговли: {exc}"
        # Перечитываем режим с сайта; смена даст обычное уведомление.
        if self.offers_hidden is None and current is not None:
            self.offers_hidden = current
            self.handler.offers_hidden = current
        actual = self.check_offers_hidden(force=True)
        if actual is not hidden:
            return False, ("Запрос отправлен, но сайт показывает прежний "
                           "режим — проверь торговлю на FunPay вручную.")
        return True, ("Предложения скрыты." if hidden
                      else "Предложения показываются.")

    def stop(self) -> None:
        """Остановить движок. Поток runner замораживается через pause().

        Runner.listen() блокируется внутри генератора, поэтому поток нельзя
        завершить снаружи; он остаётся демоном на паузе и не делает запросов.
        При перезапуске создаётся новый Account+Runner.
        """
        self._stop.set()
        self._scan_stop.set()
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
        # Вечный онлайн всегда включён, пока бот активен и предложения
        # показываются: runner регулярно дёргает FunPay, аккаунт виден
        # онлайн. Ручного тумблера нет (старый always_online в конфиге
        # игнорируется); при скрытых предложениях опрос реже, но
        # события и команды продавца продолжают приходить.
        try:
            api = load_funpay_api()
            self.runner = api.Runner(self.account)
            # FunPayAPI: все запросы через runner/ (события listen() и
            # отправка сообщений account.send_message) кладутся в очередь
            # Runner.payload_queue и выполняются только потоком
            # runner.loop(). Без него get_result() ждёт вечно: события не
            # приходят, а сообщения покупателям молча зависают в очереди
            # (живой баг 1.6.1 — стэки висели в Runner.get_result).
            loop = getattr(self.runner, "loop", None)
            if callable(loop):
                loop_thread = threading.Thread(
                    target=loop, name="spacefunpay-runner-loop",
                    daemon=True)
                loop_thread.start()
                self._threads.append(loop_thread)
            delay = self.config.requests_delay
            if self.offers_hidden:
                # Предложения скрыты: вечный онлайн выключен режимом
                # торговли, опрос реже.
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

    def _session_loop(self) -> None:
        """Сессия и режим предложений.

        По расписанию «Режим торговли» (дефолт 5 минут) смотрим
        account/settings (скрыты ли предложения), раз в час обновляем
        сессию (вечный онлайн; при скрытых предложениях не обновляем).
        При ошибке авторизации бэкофф.
        """
        failures = 0
        last_refresh = 0.0
        while not self._stop.wait(5):
            if self.account is None:
                continue
            if self.scheduler.due_and_mark("trade_mode"):
                self.check_offers_hidden(force=True)
            if self.offers_hidden:
                continue
            if time.time() - last_refresh < \
                    (3600 if failures == 0
                     else min(3600, 300 * (2 ** (failures - 1)))):
                continue
            last_refresh = time.time()
            try:
                self.account.get()
                failures = 0
                logger.debug("Сессия FunPay обновлена")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                logger.warning("Обновление сессии FunPay не удалось: %s", exc)
                if failures == 1 and self.config.notification_enabled("system"):
                    self.notify(
                        "⚠️ SpaceFunPay: не удалось обновить сессию FunPay "
                        f"({html.escape(str(exc))}). Проверьте golden_key: "
                        "/menu → 🔑 FunPay.", kind="system")

    def _raise_loop(self) -> None:
        # Период проверки — расписание «Поднятие лотов» (та же настройка,
        # что интервал в разделе поднятия; дефолт 5 минут).
        while not self._stop.wait(5):
            if not self.config.module_enabled("auto_raise") \
                    or self.account is None:
                continue
            if not self.scheduler.due_and_mark("raise"):
                continue
            try:
                self.raise_due_categories()
            except Exception:
                logger.exception("Ошибка автоподнятия лотов")

    # --- кэш своих лотов и защита от 429 -----------------------------------------
    @staticmethod
    def _is_rate_limit(exc: BaseException) -> bool:
        status = getattr(exc, "status_code", None)
        if status is None:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
        if status == 429:
            return True
        text = str(exc)
        return "429" in text or "Too Many Requests" in text

    def _note_rate_limit(self, now: float) -> float:
        """Экспоненциальный бэкофф при 429: 5 мин → 10 → 20 → ... до часа."""
        self._raise_failures += 1
        delay = min(3600.0, 300.0 * (2 ** (self._raise_failures - 1)))
        self._raise_backoff_until = now + delay
        logger.warning("FunPay вернул 429, поднятие на паузе %.0f сек", delay)
        return delay

    def refresh_lots_cache(self, now: float | None = None,
                           force: bool = False) -> dict[int, bool]:
        """Какие категории содержат мои лоты — для поднятия.

        Источники: персистентный кэш скана лотов (включая деактивированные)
        и один запрос профиля (активные), не чаще TTL. Полный обход
        trade-страниц отсюда НЕ запускается: раньше именно он долбил
        lots/*/trade и ловил 429. Скан всех игр — отдельная фоновая задача
        из раздела «Мои лоты» с паузами и бэкоффом.
        """
        now = time.time() if now is None else now
        ttl = int(self.config.section("raise").get("cache_ttl_seconds") or 21600)
        if (not force and self._category_has_lots
                and now - self._lots_cache_at < ttl):
            return self._category_has_lots
        categories = list(getattr(self.account, "categories", []) or []) \
            if self.account is not None else []
        for category in categories:
            try:
                self._category_names[int(category.id)] = str(
                    getattr(category, "name", category.id))
            except (TypeError, ValueError):
                continue
        has_lots: dict[int, bool] = {int(c.id): False for c in categories
                                     if str(getattr(c, "id", "")).isdigit()}
        # Кэш скана: игры, где лоты уже найдены (в т.ч. деактивированные),
        # и активность лотов по категориям из того же кэша.
        for category_id, name in self.lots_cache.categories_with_lots().items():
            has_lots[category_id] = True
            self._category_names.setdefault(category_id, name)
        active_lots: dict[int, bool | None] = {}
        for entry in self.lots_cache.all_lots():
            category_id = entry.get("category_id")
            if category_id is None:
                continue
            category_id = int(category_id)
            if "active" not in entry or entry.get("active") is None:
                active_lots.setdefault(category_id, None)
            elif entry.get("active"):
                active_lots[category_id] = True
            else:
                active_lots.setdefault(category_id, False)
        profile_ok = False
        profile_active: set[int] = set()
        if self.account is not None:
            try:
                profile_lots = self.my_lots()
            except Exception as exc:  # noqa: BLE001
                if self._is_rate_limit(exc):
                    self._note_rate_limit(now)
                else:
                    logger.debug("Профиль лотов не прочитался: %s", exc)
                profile_lots = None
            if profile_lots is not None:
                # Профиль прочитался: в нём видны только активные лоты,
                # значит категории вне профиля активных лотов не имеют
                # (даже если старый кэш скана считал иначе).
                profile_ok = True
            if profile_lots:
                entries = []
                for lot in profile_lots:
                    try:
                        entry = lot_to_dict(lot, source="profile", now=now)
                    except Exception:
                        continue
                    entries.append(entry)
                    if entry.get("category_id") is not None:
                        has_lots[int(entry["category_id"])] = True
                        profile_active.add(int(entry["category_id"]))
                        if entry.get("category_name"):
                            self._category_names[int(entry["category_id"])] = \
                                entry["category_name"]
                if entries:
                    self.lots_cache.upsert_lots(entries)
        if profile_ok:
            for category_id in has_lots:
                if has_lots[category_id]:
                    active_lots[category_id] = category_id in profile_active
        self._category_active_lots = active_lots
        self._category_has_lots = has_lots
        self._lots_cache_at = now
        return has_lots

    def raise_status(self, now: float | None = None) -> list[dict[str, Any]]:
        """Состояние поднятия по категориям для панели."""
        now = time.time() if now is None else now
        disabled = {int(i) for i in
                    self.config.section("raise").get("disabled_category_ids") or []}
        result = []
        for category_id, has_lots in sorted(self._category_has_lots.items()):
            if not has_lots:
                continue
            result.append({
                "id": category_id,
                "name": self._category_names.get(category_id, str(category_id)),
                "active_lots": self._category_active_lots.get(category_id),
                "disabled": category_id in disabled,
                "next_raise_at": self._next_raise.get(category_id, 0),
                "last_raise_at": self._last_raise.get(category_id, 0),
                "backoff_until": self._raise_backoff_until,
            })
        return result

    def raise_due_categories(self, now: float | None = None,
                             force: bool = False) -> list[str]:
        """Поднять лоты категорий, у которых подошёл срок. Возвращает имена.

        Уважает wait/wait_time/unlock_at от FunPay, выключенные категории,
        паузу между категориями и глобальный бэкофф после 429.
        """
        if self.account is None:
            return []
        now = time.time() if now is None else now
        if now < self._raise_backoff_until:
            logger.debug("Поднятие пропущено: бэкофф после 429 до %.0f",
                         self._raise_backoff_until)
            return []
        raise_cfg = self.config.section("raise")
        disabled = {int(i) for i in raise_cfg.get("disabled_category_ids") or []}
        disabled.update(int(i) for i in raise_cfg.get("exclude_category_ids") or [])
        min_interval = int(raise_cfg.get("min_interval_seconds") or 3600)
        # Пауза между категориями всегда: подряд без паузы FunPay
        # отвечает «Подождите» и 429 на lots/raise.
        try:
            stagger = float(raise_cfg.get("stagger_seconds"))
        except (TypeError, ValueError):
            stagger = 10.0
        stagger = min(max(stagger, 5.0), 120.0)
        has_lots = self.refresh_lots_cache(now=now, force=force)
        if now < self._raise_backoff_until:
            return []
        raised: list[str] = []
        attempted = 0
        for category_id in sorted(has_lots):
            if not has_lots[category_id] or category_id in disabled:
                continue
            if self._category_active_lots.get(category_id) is False:
                # Все лоты категории деактивированы — поднимать нечего.
                continue
            if not force and now < self._next_raise.get(category_id, 0):
                continue
            if attempted:
                self._sleep(stagger)
            attempted += 1
            name = self._category_names.get(category_id, str(category_id))
            try:
                wait = self.account.raise_lots(category_id)
            except Exception as exc:  # noqa: BLE001
                if self._is_rate_limit(exc):
                    self._note_rate_limit(now)
                    logger.debug("Полный текст ошибки поднятия %s: %s",
                                 name, exc)
                    break
                wait_seconds = self._extract_wait(exc, now)
                self._next_raise[category_id] = now + (
                    wait_seconds if wait_seconds else min_interval)
                if wait_seconds:
                    until = time.strftime(
                        "%H:%M", time.localtime(now + wait_seconds))
                    logger.info("Поднятие %s: подождите до %s (wait %d сек)",
                                name, until, wait_seconds)
                else:
                    short = str(exc).splitlines()[0][:160] if str(exc) else ""
                    logger.info("Поднятие %s отложено: %s", name, short)
                logger.debug("Полный текст ошибки поднятия %s: %s",
                             name, exc)
                continue
            self._raise_failures = 0
            wait_seconds = self._extract_wait(wait, now)
            self._next_raise[category_id] = now + max(
                wait_seconds or 0, min_interval)
            self._last_raise[category_id] = now
            raised.append(name)
            self.state.bump("raises")
            if self.plugins:
                self.plugins.emit("on_raise", name)
        if raised and self.config.notification_enabled("raise"):
            self.notify("⬆️ Лоты подняты: " + html.escape(", ".join(raised)), kind="raise")
        return raised

    @staticmethod
    def _extract_wait(value: Any, now: float) -> int | None:
        """Секунды ожидания из ответа/ошибки FunPay.

        FunPayAPI часто отдаёт ошибку строкой с JSON внутри
        (``{"error":true,"msg":"Подождите 2 часа.","wait":8494,
        "unlock_at":"2026-12-09T14:43:45Z"}``) и заголовками запроса,
        поэтому wait/unlock_at парсим и из текста, не только из
        атрибутов объекта.
        """
        candidates: list[Any] = [value]
        if isinstance(value, dict):
            candidates += [value.get("wait"), value.get("wait_time"),
                           value.get("unlock_at")]
        for attr in ("wait_time", "wait", "retry_after", "unlock_at"):
            candidates.append(getattr(value, attr, None))
        for raw in candidates:
            if isinstance(raw, (int, float)) and raw:
                # unlock_at числом — это epoch, wait — секунды.
                return int(raw - now) if raw > now + 86400 else int(raw)
            if isinstance(raw, str) and raw.strip():
                parsed = FunPayEngine._parse_wait_text(raw, now)
                if parsed is not None:
                    return parsed
        return FunPayEngine._parse_wait_text(str(value or ""), now)

    @staticmethod
    def _parse_wait_text(text: str, now: float) -> int | None:
        if not text:
            return None
        match = re.search(r'"(?:wait|wait_time|retry_after)"\s*:\s*(\d+)',
                          text)
        if match:
            return int(match.group(1))
        match = re.search(
            r'"unlock_at"\s*:\s*"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})'
            r'(Z|[+-]\d{2}:?\d{2})?"', text)
        if match:
            from datetime import datetime, timezone
            try:
                moment = datetime.fromisoformat(match.group(1))
                offset = match.group(2)
                if offset and offset != "Z":
                    sign = 1 if offset[0] == "+" else -1
                    digits = offset[1:].replace(":", "")
                    shift = sign * (int(digits[:2]) * 3600
                                    + int(digits[2:]) * 60)
                    epoch = moment.replace(
                        tzinfo=timezone.utc).timestamp() - shift
                else:
                    epoch = moment.replace(
                        tzinfo=timezone.utc).timestamp()
                return max(0, int(epoch - now))
            except ValueError:
                pass
        # «Подождите 2 часа» / «подождите 15 минут» без JSON.
        match = re.search(
            r"[Пп]одождите\s+(\d+)\s*(час|минут|секунд)", text)
        if match:
            amount = int(match.group(1))
            unit = match.group(2)
            factor = 3600 if unit == "час" else 60 if unit == "минут" else 1
            return amount * factor
        return None

    def my_lots(self) -> list[Any]:
        """Активные лоты из профиля (деактивированных тут нет — см. кэш)."""
        if self.account is None:
            return []
        profile = self.account.get_user(int(self.account.id))
        return list(profile.get_lots())

    def cached_games(self) -> list[dict[str, Any]]:
        return self.lots_cache.games()

    def cached_lots(self) -> list[dict[str, Any]]:
        return self.lots_cache.all_lots()

    def my_lots_for_picker(self) -> list[Any]:
        """Лоты для правила автовыдачи: кэш скана (включая деактивированные)
        + активные из профиля. Объекты с атрибутами, как лоты FunPayAPI."""
        merged: dict[str, dict[str, Any]] = {
            str(e["id"]): e for e in self.lots_cache.all_lots()}
        if self.account is not None:
            try:
                entries = [lot_to_dict(lot, source="profile")
                           for lot in self.my_lots()]
            except Exception as exc:  # noqa: BLE001
                logger.debug("Профиль для выбора лота не прочитался: %s", exc)
                entries = []
            if entries:
                self.lots_cache.upsert_lots(entries)
                for entry in entries:
                    merged[str(entry["id"])] = {
                        **merged.get(str(entry["id"]), {}), **entry}
        lots = [lot_namespace(e) for e in merged.values()]
        return sorted(lots, key=lambda lot: (
            not lot.active, str(lot.subcategory.category.name or ""),
            str(lot.description or "")))

    # --- фоновый скан всех игр ---------------------------------------------------
    @property
    def lots_scan_running(self) -> bool:
        return bool(self._scan_thread and self._scan_thread.is_alive())

    def lots_scan_status(self) -> dict[str, Any]:
        status = self.lots_cache.scan_state
        if status.get("state") == "running" and not self.lots_scan_running:
            status = {**status, "state": "stopped",
                      "message": "Скан был прерван (перезапуск), можно продолжить."}
        status["running"] = self.lots_scan_running
        status["cached_lots"] = len(self.lots_cache.all_lots())
        status["checked_total"] = len(self.lots_cache.checked())
        status["configured_speed"] = self.lots_scan_speed()
        return status

    def lots_scan_speed(self) -> str:
        speed = str(self.config.section("lots_scan").get("speed") or "").lower()
        return speed if speed in SCAN_SPEEDS else DEFAULT_SCAN_SPEED

    def set_lots_scan_speed(self, speed: str) -> str:
        speed = str(speed).lower()
        if speed not in SCAN_SPEEDS:
            speed = DEFAULT_SCAN_SPEED
        section = self.config.section("lots_scan")
        section["speed"] = speed
        # Явный выбор режима отменяет ручную legacy-паузу <=1.3.0.
        section.pop("delay_seconds", None)
        self.config.save()
        return speed

    def _sales_priority(self, max_pages: int = 5) -> tuple[set[int], set[int]]:
        """Подкатегории/игры из продаж и профиля — быстрый первый проход.

        get_sales листаем глубже первой страницы (курсор start_from —
        id последнего заказа страницы), защитно: дубли/ошибка/пустая
        страница останавливают листание, первая страница уже в деле.
        """
        sub_ids: set[int] = set()
        cat_ids: set[int] = set()
        if self.account is None:
            return sub_ids, cat_ids

        def absorb(orders: list[Any], subcategories: dict[str, Any]) -> None:
            for sub in subcategories.values():
                if getattr(sub, "id", None) is not None:
                    sub_ids.add(int(sub.id))
                category = getattr(sub, "category", None)
                if category is not None and getattr(category, "id", None) is not None:
                    cat_ids.add(int(category.id))
            for order in orders:
                sub = getattr(order, "subcategory", None)
                if sub is not None and getattr(sub, "id", None) is not None:
                    sub_ids.add(int(sub.id))
                    category = getattr(sub, "category", None)
                    if category is not None and getattr(category, "id", None) is not None:
                        cat_ids.add(int(category.id))

        def unpack(result: Any) -> tuple[list[Any], dict[str, Any]]:
            if isinstance(result, tuple):
                orders = list(result[1]) if len(result) > 1 and result[1] else []
                subcategories = result[3] if len(result) > 3 \
                    and isinstance(result[3], dict) else {}
                return orders, subcategories
            return (list(result) if result else []), {}

        seen_order_ids: set[str] = set()
        cursor: str | None = None
        for _page in range(max(1, max_pages)):
            try:
                result = (self.account.get_sales(start_from=cursor)
                          if cursor else self.account.get_sales())
            except TypeError:
                break  # старая сигнатура без пагинации
            except Exception as exc:  # noqa: BLE001
                if cursor is None:
                    logger.debug("get_sales для приоритета скана не удался: %s", exc)
                    try:
                        absorb(*unpack(self.account.get_sells()))
                    except Exception:
                        pass
                break
            orders, subcategories = unpack(result)
            fresh = [o for o in orders
                     if str(getattr(o, "id", "")) not in seen_order_ids]
            if not fresh:
                break
            seen_order_ids.update(str(getattr(o, "id", "")) for o in fresh)
            absorb(fresh, subcategories)
            last_id = getattr(fresh[-1], "id", None)
            if last_id is None or str(last_id) == cursor:
                break
            cursor = str(last_id)
        # Активные лоты профиля — их разделы тоже в быстрый проход.
        try:
            for lot in self.my_lots():
                sub = getattr(lot, "subcategory", None)
                if sub is not None and getattr(sub, "id", None) is not None:
                    sub_ids.add(int(sub.id))
                    category = getattr(sub, "category", None)
                    if category is not None and getattr(category, "id", None) is not None:
                        cat_ids.add(int(category.id))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Профиль для приоритета скана не прочитался: %s", exc)
        return sub_ids, cat_ids

    def start_lots_scan(self, progress: Callable[[dict[str, Any]], None] | None = None,
                        only_category_id: int | None = None,
                        force: bool = False) -> tuple[bool, str]:
        """Запустить фоновый скан. only_category_id — быстро обновить одну игру."""
        if self.account is None:
            return False, "FunPay не подключён."
        with self._scan_lock:
            if self.lots_scan_running:
                return False, "Скан лотов уже идёт."
            self._scan_stop = threading.Event()
            stop_event = self._scan_stop

            def _work() -> None:
                try:
                    self._run_lots_scan(progress, only_category_id, force,
                                        stop_event)
                except Exception:
                    logger.exception("Скан лотов упал")
                    self.lots_cache.set_scan_state(
                        state="stopped", message="Скан упал, можно продолжить.")

            self._scan_thread = threading.Thread(
                target=_work, name="spacefunpay-lots-scan", daemon=True)
            self._scan_thread.start()
        return True, "Скан запущен."

    def _run_lots_scan(self, progress, only_category_id, force, stop_event):
        account = self.account
        entries, skipped = scannable_entries(catalog_entries(account))
        if only_category_id is not None:
            entries = [e for e in entries
                       if e["category_id"] == int(only_category_id)]
            ordered = order_entries(entries, self.lots_cache)
            resume_since = None
        else:
            sales_subs, sales_cats = self._sales_priority()
            previous = self.lots_cache.scan_state
            resume_since = None
            if (not force and previous.get("state") in ("stopped", "running")
                    and previous.get("started_at")):
                # Возобновление прерванного скана: проверенное в нём пропускаем.
                resume_since = float(previous["started_at"])
            ordered = order_entries(entries, self.lots_cache, sales_subs,
                                    sales_cats, resume_since=resume_since)
        scan_cfg = self.config.section("lots_scan")
        try:
            raw_delay = scan_cfg.get("delay_seconds")
            # delay_seconds остался только как ручная настройка <=1.3.0
            # (дефолтные 6 сек миграция убрала) — уважаем как стартовую паузу.
            legacy_delay = None if raw_delay is None else float(raw_delay)
        except (TypeError, ValueError):
            legacy_delay = None
        scanner = LotsScanner(
            account, self.lots_cache, delay_seconds=legacy_delay,
            speed=self.lots_scan_speed(), skipped=skipped,
            is_rate_limit=self._is_rate_limit, progress=progress,
            stop_event=stop_event)
        status = scanner.run(ordered)
        # Поднятие сразу подхватит найденные категории.
        self._lots_cache_at = 0.0
        logger.info("Скан лотов: %s, проверено %s, лотов в кэше %s",
                    status.get("state"), scanner.checked_count,
                    len(self.lots_cache.all_lots()))
        return status

    def stop_lots_scan(self) -> bool:
        if not self.lots_scan_running:
            return False
        self._scan_stop.set()
        return True

    # --- лоты, баланс, возвраты, чаты (для панели) --------------------------------
    def lot_fields(self, lot_id: int) -> Any:
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        return self.account.get_lot_fields(int(lot_id))

    def _save_lot_fields(self, fields: Any) -> Any:
        renew = getattr(fields, "renew_fields", None)
        return self.account.save_lot(renew() if callable(renew) else fields)

    def set_lot_active(self, lot_id: int, active: bool) -> None:
        fields = self.lot_fields(lot_id)
        fields.active = bool(active)
        self._save_lot_fields(fields)
        self.lots_cache.update_lot(lot_id, active=bool(active))

    def set_lot_price(self, lot_id: int, price: float) -> None:
        fields = self.lot_fields(lot_id)
        if not hasattr(fields, "price"):
            raise RuntimeError("FunPayAPI не отдаёт цену лота для редактирования.")
        fields.price = float(price)
        self._save_lot_fields(fields)
        # Базовая цена — отдельным полем: price в кэше это цена
        # покупателя из профиля/скана, смешивать нельзя (1.9.17).
        self.lots_cache.update_lot(lot_id, base_price=float(price))

    def set_lot_amount(self, lot_id: int, amount: int) -> None:
        fields = self.lot_fields(lot_id)
        if not hasattr(fields, "amount"):
            raise RuntimeError("FunPayAPI не отдаёт количество лота для редактирования.")
        fields.amount = int(amount)
        self._save_lot_fields(fields)
        self.lots_cache.update_lot(lot_id, amount=int(amount))

    # --- детальное управление лотами (1.4.0) ------------------------------------
    # Поля LotFields, которые панель вправе показывать/менять. csrf_token и
    # secrets (товар автовыдачи) сюда сознательно не входят.
    LOT_EDITABLE_FIELDS = (
        "title_ru", "description_ru", "payment_msg_ru",
        "price", "amount", "active", "deactivate_after_sale",
    )

    def lot_detail(self, lot_id: int) -> dict[str, Any]:
        """Живые параметры лота безопасным dict (без csrf/секретов)."""
        fields = self.lot_fields(int(lot_id))
        subcategory = getattr(fields, "subcategory", None)
        detail = {
            "id": int(lot_id),
            "title_ru": str(getattr(fields, "title_ru", "") or ""),
            "title_en": str(getattr(fields, "title_en", "") or ""),
            "description_ru": str(getattr(fields, "description_ru", "") or ""),
            "description_en": str(getattr(fields, "description_en", "") or ""),
            "payment_msg_ru": str(getattr(fields, "payment_msg_ru", "") or ""),
            "payment_msg_en": str(getattr(fields, "payment_msg_en", "") or ""),
            "images": list(getattr(fields, "images", None) or []),
            "auto_delivery": bool(getattr(fields, "auto_delivery", False)),
            "price": getattr(fields, "price", None),
            "amount": getattr(fields, "amount", None),
            "active": bool(getattr(fields, "active", False)),
            "deactivate_after_sale": bool(
                getattr(fields, "deactivate_after_sale", False)),
            "currency": str(getattr(getattr(fields, "currency", ""), "name",
                                    getattr(fields, "currency", "") or "")),
            "subcategory_id": getattr(subcategory, "id", None),
            "subcategory_name": str(getattr(subcategory, "name", "") or ""),
        }
        cache_fields: dict[str, Any] = {"active": detail["active"]}
        if detail["title_ru"]:
            cache_fields["title"] = detail["title_ru"]
        if detail["price"] is not None:
            cache_fields["base_price"] = detail["price"]
        if detail["amount"] is not None:
            cache_fields["amount"] = detail["amount"]
        self.lots_cache.update_lot(lot_id, **cache_fields)
        return detail

    def update_lot_field(self, lot_id: int, field: str, value: Any) -> Any:
        """Изменить одно поле лота: get_lot_fields → поле → save_lot.

        Возвращает прежнее значение (для «было → стало»). Кэш обновляется,
        чтобы списки показывали актуальное без перескана.
        """
        if field not in self.LOT_EDITABLE_FIELDS:
            raise RuntimeError(f"Поле {field} панель не редактирует.")
        fields = self.lot_fields(int(lot_id))
        if not hasattr(fields, field):
            raise RuntimeError(f"FunPayAPI не отдаёт поле {field} лота.")
        old = getattr(fields, field)
        setattr(fields, field, value)
        self._save_lot_fields(fields)
        cache_map = {"title_ru": "title", "price": "base_price"}
        if field in ("title_ru", "price", "amount", "active"):
            self.lots_cache.update_lot(
                lot_id, **{cache_map.get(field, field): value})
        return old

    def delete_lot(self, lot_id: int) -> None:
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        self.account.delete_lot(int(lot_id))
        self.lots_cache.remove_lot(lot_id)

    def raise_game(self, category_id: int) -> Any:
        """Поднять лоты одной игры вручную. Возвращает ответ FunPay (wait)."""
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        return self.account.raise_lots(int(category_id))

    def refresh_section(self, subcategory_id: int) -> list[dict[str, Any]]:
        """Пересканировать один раздел (подкатегорию) прямо сейчас."""
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        subcategory_id = int(subcategory_id)
        known = self.lots_cache.lots_of_section(subcategory_id)
        checked = self.lots_cache.checked().get(str(subcategory_id)) or {}
        category_id = (known[0].get("category_id") if known
                       else checked.get("category_id"))
        category_name = (known[0].get("category_name") if known
                         else checked.get("category_name") or "")
        subcategory_name = (known[0].get("subcategory_name") if known
                            else checked.get("subcategory_name") or "")
        raw_lots = self.account.get_my_subcategory_lots(subcategory_id) or []
        entries = [lot_to_dict(
            lot, category_id=category_id, category_name=category_name or "",
            subcategory_id=subcategory_id,
            subcategory_name=subcategory_name or "", source="scan")
            for lot in raw_lots]
        self.lots_cache.replace_subcategory_lots(subcategory_id, entries)
        self.lots_cache.mark_checked(
            {"subcategory_id": subcategory_id, "category_id": category_id,
             "category_name": category_name or "",
             "subcategory_name": subcategory_name or ""}, len(entries))
        return entries

    def _bulk_lots(self, lot_ids: list[int],
                   apply_one: Callable[[int], str],
                   progress: Callable[[dict[str, Any]], None] | None = None,
                   pause_seconds: float = 1.5,
                   sleep: Callable[[float], None] | None = None
                   ) -> dict[str, Any]:
        """Массовая операция по лотам: последовательно, с паузами и 429.

        apply_one(lot_id) возвращает "ok" или "skipped" и бросает при
        ошибке. Ошибка одного лота не валит всю операцию; при 429 —
        нарастающая пауза и повтор того же лота, а не шквал запросов.
        """
        sleep = sleep or time.sleep
        result: dict[str, Any] = {"total": len(lot_ids), "ok": 0,
                                  "skipped": 0, "errors": 0,
                                  "error_texts": []}
        pause = max(0.0, float(pause_seconds))
        for index, lot_id in enumerate(lot_ids):
            if index and pause:
                sleep(pause)
            backoff = 60.0
            retries = 0
            while True:
                try:
                    outcome = apply_one(int(lot_id))
                    result["ok" if outcome == "ok" else "skipped"] += 1
                    break
                except Exception as exc:  # noqa: BLE001
                    if self._is_rate_limit(exc) and retries < 10:
                        retries += 1
                        pause = min(30.0, max(pause * 2, 3.0))
                        logger.warning(
                            "Массовая операция лотов: 429 на лоте %s, "
                            "пауза %.0f сек", lot_id, backoff)
                        sleep(backoff)
                        backoff = min(600.0, backoff * 2)
                        continue
                    result["errors"] += 1
                    if len(result["error_texts"]) < 3:
                        result["error_texts"].append(
                            f"лот {lot_id}: {exc}")
                    logger.warning("Массовая операция: лот %s не обработался: %s",
                                   lot_id, exc)
                    break
            if progress:
                try:
                    progress({**result, "done": index + 1})
                except Exception:
                    logger.debug("Прогресс массовой операции не отправился",
                                 exc_info=True)
        return result

    def bulk_set_lots_active(
            self, lot_ids: list[int], active: bool,
            progress: Callable[[dict[str, Any]], None] | None = None,
            pause_seconds: float = 1.5,
            sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
        """Включить/выключить много лотов. Уже в нужном состоянии — пропуск."""
        def apply_one(lot_id: int) -> str:
            fields = self.lot_fields(lot_id)
            if bool(getattr(fields, "active", False)) == bool(active):
                self.lots_cache.update_lot(lot_id, active=bool(active))
                return "skipped"
            fields.active = bool(active)
            try:
                self._save_lot_fields(fields)
            except Exception:
                fields.active = not bool(active)  # повтор при 429 — с чистого
                raise
            self.lots_cache.update_lot(lot_id, active=bool(active))
            return "ok"

        return self._bulk_lots(lot_ids, apply_one, progress,
                               pause_seconds, sleep)

    def bulk_adjust_lots_price(
            self, lot_ids: list[int], percent: float,
            progress: Callable[[dict[str, Any]], None] | None = None,
            pause_seconds: float = 1.5,
            sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
        """Цены лотов на ±percent%. Без цены/нулевая цена — пропуск."""
        factor = 1.0 + float(percent) / 100.0

        def apply_one(lot_id: int) -> str:
            fields = self.lot_fields(lot_id)
            price = getattr(fields, "price", None)
            if not isinstance(price, (int, float)) or price <= 0:
                return "skipped"
            new_price = max(0.01, round(float(price) * factor, 2))
            if new_price == float(price):
                return "skipped"
            fields.price = new_price
            try:
                self._save_lot_fields(fields)
            except Exception:
                fields.price = price  # повтор при 429 не должен удвоить %
                raise
            self.lots_cache.update_lot(lot_id, base_price=new_price)
            return "ok"

        return self._bulk_lots(lot_ids, apply_one, progress,
                               pause_seconds, sleep)

    def balance_text(self) -> str:
        """Баланс аккаунта текстом или пустая строка, если API не отдаёт."""
        if self.account is None:
            return ""
        try:
            get_api_balance = getattr(self.account, "get_api_balance", None)
            balance = get_api_balance() if callable(get_api_balance) else None
            if balance is None:
                balance = getattr(self.account, "balance", None)
        except Exception:
            logger.debug("get_api_balance не удался", exc_info=True)
            return ""
        if balance is None:
            return ""
        if isinstance(balance, dict):
            parts = []
            for currency, value in balance.items():
                if isinstance(value, dict):
                    total = value.get("total", value.get("balance", ""))
                    available = value.get("available", "")
                    parts.append(f"{total} {currency}"
                                 + (f" (доступно {available})" if available != "" else ""))
                else:
                    parts.append(f"{value} {currency}")
            return ", ".join(parts)
        # types.Balance: total_rub/available_rub/total_usd/.../deals
        parts = []
        for attr, sign in (("total_rub", "₽"), ("total_usd", "$"),
                           ("total_eur", "€")):
            total = getattr(balance, attr, None)
            if total is None:
                continue
            available = getattr(balance, attr.replace("total", "available"), None)
            part = f"{total:g} {sign}" if isinstance(total, (int, float)) else f"{total} {sign}"
            if available is not None:
                part += f" (доступно {available:g})" if isinstance(available, (int, float)) else f" (доступно {available})"
            parts.append(part)
        deals = getattr(balance, "deals", None)
        if deals:
            parts.append(f"в сделках {deals:g} ₽" if isinstance(deals, (int, float)) else f"в сделках {deals} ₽")
        if parts:
            return ", ".join(parts)
        total = getattr(balance, "total", None)
        if total is not None:
            currency = getattr(balance, "currency", "")
            available = getattr(balance, "available", None)
            text = f"{total} {currency}".strip()
            if available is not None:
                text += f" (доступно {available})"
            return text
        return str(balance)

    def refund(self, order_id: str) -> Any:
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        return self.account.refund(str(order_id))

    def chat_history(self, chat_id: Any, chat_name: str = "",
                     limit: int = 10) -> list[Any]:
        """Последние сообщения чата (кнопка «Больше» в уведомлении)."""
        if self.account is None:
            return []
        histories = self.account.get_chats_histories({chat_id: chat_name})
        messages: list[Any] = []
        if isinstance(histories, dict):
            for value in histories.values():
                messages.extend(list(value or []))
        elif histories:
            messages = list(histories)
        return messages[-limit:]

    def buyer_viewing(self, user_id: Any) -> str:
        if self.account is None or not user_id:
            return ""
        try:
            viewing = self.account.get_buyer_viewing(int(user_id))
        except Exception:
            return ""
        return str(getattr(viewing, "description", "") or viewing or "")

    def upload_image(self, data: bytes, image_type: str = "chat") -> Any:
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        return self.account.upload_image(data, type_=image_type)

    def send_image_to_buyer(self, chat_id: Any, image_id: Any) -> Any:
        if self.account is None:
            raise RuntimeError("Аккаунт FunPay не подключён.")
        return self.account.send_image(chat_id, image_id)
