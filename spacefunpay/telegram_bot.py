"""Telegram-панель SpaceFunPay: уведомления, мастер настройки, управление.

Всё настраивается отсюда: golden_key и user-agent FunPay, прокси, модули,
автовыдача (правила по лотам продавца, склад, шаблоны), автоответы,
приветствие, чаты уведомлений, интервалы поднятия. Правки применяются
сразу, без ручного рестарта: движок перечитывает правила на каждое событие,
а при смене golden_key/user-agent/прокси сам переподключается.

Доступ — только у ID из ``telegram.admin_ids``.
"""
from __future__ import annotations

import html
import logging
import re
import threading
from pathlib import Path
from typing import Any

from . import __version__, templates
from .autoresponse import AutoResponseRule
from .config import Config
from .delivery import DEFAULT_TEMPLATE, DeliveryRule
from .engine import FunPayEngine, test_connection
from .plugins import PluginManager
from .storage import GoodsStock, StateStore
from .updater import BotUpdater, UpdateCheck

logger = logging.getLogger("spacefunpay.telegram")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MODULE_TITLES = {
    "auto_delivery": "🚀 Автовыдача",
    "auto_response": "💬 Автоответчик",
    "auto_raise": "⬆️ Автоподнятие лотов",
    "always_online": "🟢 Вечный онлайн",
    "greeting": "👋 Приветствие",
    "restore_lots": "♻️ Восстановление лотов",
    "deactivate_empty": "⏸ Деактивация при пустом складе",
}

NOTIFICATION_TITLES = {
    "new_order": "🛒 Новые заказы",
    "new_message": "💬 Новые сообщения",
    "delivery": "🚀 Выдача товара",
    "raise": "⬆️ Поднятие лотов",
    "order_status": "📦 Смена статуса заказа",
}


def _esc(value: Any) -> str:
    return html.escape(str(value))


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return slug[:40] or "goods"


class TelegramPanel:
    def __init__(
        self,
        config: Config,
        base_dir: str | Path,
        state: StateStore,
        engine: FunPayEngine,
        plugins: PluginManager | None = None,
        updater: BotUpdater | None = None,
        restart_argv: list[str] | None = None,
    ):
        self.config = config
        self.base_dir = Path(base_dir)
        self.state = state
        self.engine = engine
        self.plugins = plugins
        self.updater = updater or BotUpdater(self.base_dir)
        # Аргументы исходного запуска для execv-перезапуска после обновления.
        self.restart_argv = restart_argv
        self._update_in_progress = False
        self.bot: Any = None
        self._pending: dict[int, dict[str, Any]] = {}
        self._reply_tokens: dict[str, Any] = {}
        self._reply_counter = 0
        self._lots_cache: dict[int, list[Any]] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ запуск
    def start(self) -> None:
        import telebot  # pyTelegramBotAPI, импорт здесь — чтобы тесты жили без него

        self.bot = telebot.TeleBot(self.config.telegram_token, parse_mode="HTML")
        self._register_handlers()
        thread = threading.Thread(
            target=self._poll, name="spacefunpay-telegram", daemon=True
        )
        thread.start()
        logger.info("Telegram-панель запущена")

    def _poll(self) -> None:
        try:
            self.bot.infinity_polling(skip_pending=True, timeout=30)
        except Exception:
            logger.exception("Telegram polling упал")

    def stop(self) -> None:
        if self.bot is not None:
            try:
                self.bot.stop_polling()
            except Exception:
                pass

    # ------------------------------------------------------------- уведомления
    def notify(self, text: str, funpay_chat_id: Any = None, kind: str | None = None) -> None:
        """Отправить уведомление во все чаты уведомлений (+кнопка «Ответить»)."""
        if self.bot is None:
            logger.info("Уведомление (Telegram ещё не запущен): %s", text)
            return
        markup = None
        if funpay_chat_id is not None:
            from telebot import types

            with self._lock:
                self._reply_counter += 1
                token = str(self._reply_counter)
                self._reply_tokens[token] = funpay_chat_id
                if len(self._reply_tokens) > 500:
                    self._reply_tokens.pop(next(iter(self._reply_tokens)))
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton(
                "✉️ Ответить покупателю", callback_data=f"reply:{token}"))
        for chat_id in self.config.notification_chat_ids:
            try:
                self.bot.send_message(chat_id, text, reply_markup=markup)
            except Exception:
                logger.exception("Не удалось отправить уведомление в чат %s", chat_id)

    def greet_admins(self) -> None:
        """Первое сообщение админам после установки/запуска."""
        self._report_pending_update()
        if not self.config.golden_key:
            text = ("🪐 <b>SpaceFunPay установлен!</b>\n\n"
                    "Осталось подключить FunPay. Нажмите /start — проведу по настройке "
                    "прямо здесь, в Telegram.")
        elif self.engine.running:
            text = (f"🪐 <b>SpaceFunPay запущен</b> и подключён к FunPay "
                    f"как {_esc(self.engine.username)}.\nПанель управления: /menu")
        else:
            text = ("🪐 <b>SpaceFunPay запущен</b>, но к FunPay пока не подключён.\n"
                    "Откройте /menu → FunPay и проверьте golden_key.")
        for admin_id in self.config.admin_ids:
            try:
                self.bot.send_message(admin_id, text)
            except Exception:
                logger.exception("Не удалось написать админу %s", admin_id)

    def _report_pending_update(self) -> None:
        """После перезапуска с обновлением: «✅ Обновлён: старый → новый»."""
        try:
            pending = self.updater.read_and_clear_pending()
        except Exception:
            logger.exception("Не удалось прочитать update_pending.json")
            return
        if not pending or self.bot is None:
            return
        from_commit = str(pending.get("from_commit") or "")[:7] or "—"
        to_commit = str(pending.get("to_commit") or "")[:7] or "—"
        if from_commit == to_commit:
            text = (f"♻️ <b>SpaceFunPay перезапущен</b> и работает.\n"
                    f"Версия {__version__}, коммит <code>{to_commit}</code>.")
        else:
            text = (f"✅ <b>SpaceFunPay обновлён:</b> "
                    f"<code>{from_commit}</code> → <code>{to_commit}</code>\n"
                    f"Версия {__version__}, бот перезапущен и работает.")
        chat_id = pending.get("chat_id")
        targets = [int(chat_id)] if chat_id else list(self.config.admin_ids)
        for target in targets:
            try:
                self.bot.send_message(target, text)
            except Exception:
                logger.exception("Не удалось сообщить об обновлении в чат %s", target)

    # ----------------------------------------------------------------- хелперы
    def _is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and int(user_id) in self.config.admin_ids

    def _keyboard(self, rows: list[list[tuple[str, str]]]) -> Any:
        from telebot import types

        markup = types.InlineKeyboardMarkup()
        for row in rows:
            markup.row(*[types.InlineKeyboardButton(text, callback_data=data)
                         for text, data in row])
        return markup

    def _show(self, chat_id: int, text: str, rows: list[list[tuple[str, str]]] | None = None,
              message_id: int | None = None) -> None:
        markup = self._keyboard(rows) if rows else None
        if message_id is not None:
            try:
                self.bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
                return
            except Exception:
                pass
        self.bot.send_message(chat_id, text, reply_markup=markup)

    def _delivery_rules(self) -> list[DeliveryRule]:
        raw = self.config.section("delivery").get("rules") or []
        return [DeliveryRule.from_dict(i) for i in raw if isinstance(i, dict)]

    def _save_delivery_rules(self, rules: list[DeliveryRule]) -> None:
        self.config.section("delivery")["rules"] = [r.to_dict() for r in rules]
        self.config.save()

    def _answer_rules(self) -> list[AutoResponseRule]:
        raw = self.config.section("auto_response").get("rules") or []
        return [AutoResponseRule.from_dict(i) for i in raw if isinstance(i, dict)]

    def _save_answer_rules(self, rules: list[AutoResponseRule]) -> None:
        self.config.section("auto_response")["rules"] = [r.to_dict() for r in rules]
        self.config.save()

    def _stock(self, rule: DeliveryRule) -> GoodsStock:
        path = Path(rule.goods_file)
        if not path.is_absolute():
            path = self.base_dir / path
        return GoodsStock(path)

    # ------------------------------------------------------------------ экраны
    def status_text(self) -> str:
        stats = self.state.stats
        rules = self._delivery_rules()
        stock_total = sum(self._stock(r).count() for r in rules)
        modules = "\n".join(
            f"{'✅' if self.config.module_enabled(name) else '⬜'} {title}"
            for name, title in MODULE_TITLES.items()
        )
        engine_line = (
            f"🟢 подключён как <b>{_esc(self.engine.username)}</b>"
            if self.engine.running else "🔴 не подключён"
        )
        if self.engine.last_error and not self.engine.running:
            engine_line += f"\nОшибка: {_esc(self.engine.last_error)}"
        return (
            "🪐 <b>SpaceFunPay</b>\n\n"
            f"FunPay: {engine_line}\n\n"
            f"<b>Модули:</b>\n{modules}\n\n"
            f"<b>Статистика:</b> заказов {stats.get('orders', 0)}, "
            f"выдач {stats.get('deliveries', 0)}, сообщений {stats.get('messages', 0)}, "
            f"поднятий {stats.get('raises', 0)}\n"
            f"Правил автовыдачи: {len(rules)}, товара на складах: {stock_total}"
        )

    def main_menu_rows(self) -> list[list[tuple[str, str]]]:
        return [
            [("📊 Статус", "menu:status"), ("⚙️ Модули", "menu:modules")],
            [("🚀 Автовыдача", "menu:delivery"), ("💬 Автоответы", "menu:answers")],
            [("🔑 FunPay", "menu:funpay"), ("🔔 Уведомления", "menu:notify")],
            [("⬆️ Поднятие лотов", "menu:raise"), ("🧩 Плагины", "menu:plugins")],
            [("🔄 Обновить бота", "menu:update")],
        ]

    def show_main_menu(self, chat_id: int, message_id: int | None = None) -> None:
        self._show(chat_id, "🪐 <b>SpaceFunPay — панель управления</b>\nВыберите раздел:",
                   self.main_menu_rows(), message_id)

    # --------------------------------------------------------------- обработчики
    def _register_handlers(self) -> None:
        bot = self.bot

        @bot.message_handler(commands=["start"])
        def _start(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                bot.send_message(
                    message.chat.id,
                    "⛔ Доступ только для админа SpaceFunPay.\n"
                    f"Ваш Telegram ID: <code>{message.from_user.id}</code>")
                return
            self._pending.pop(message.from_user.id, None)
            if not self.config.golden_key:
                self._wizard_start(message.chat.id, message.from_user.id)
            else:
                self._show(message.chat.id, self.status_text(), self.main_menu_rows())

        @bot.message_handler(commands=["menu"])
        def _menu(message: Any) -> None:
            if self._is_admin(message.from_user.id):
                self.show_main_menu(message.chat.id)

        @bot.message_handler(commands=["status"])
        def _status(message: Any) -> None:
            if self._is_admin(message.from_user.id):
                self._show(message.chat.id, self.status_text(), self.main_menu_rows())

        @bot.message_handler(commands=["cancel"])
        def _cancel(message: Any) -> None:
            if self._is_admin(message.from_user.id):
                self._pending.pop(message.from_user.id, None)
                bot.send_message(message.chat.id, "Отменено.")
                self.show_main_menu(message.chat.id)

        @bot.message_handler(commands=["help"])
        def _help(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                return
            bot.send_message(
                message.chat.id,
                "🪐 <b>SpaceFunPay</b>\n"
                "/menu — панель управления (всё настраивается там)\n"
                "/status — состояние бота\n"
                "/cancel — отменить текущий ввод\n\n"
                "На уведомление о сообщении покупателя можно ответить прямо "
                "кнопкой «Ответить покупателю» или reply на само уведомление — "
                "текст уйдёт покупателю в FunPay.")

        @bot.callback_query_handler(func=lambda call: True)
        def _callback(call: Any) -> None:
            if not self._is_admin(call.from_user.id):
                bot.answer_callback_query(call.id, "⛔ Нет доступа")
                return
            try:
                self._handle_callback(call)
            except Exception:
                logger.exception("Ошибка обработки кнопки %s", call.data)
                bot.answer_callback_query(call.id, "Ошибка, смотрите логи")
            else:
                try:
                    bot.answer_callback_query(call.id)
                except Exception:
                    pass

        @bot.message_handler(content_types=["text"])
        def _text(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                return
            if message.text.startswith("/"):
                return
            pending = self._pending.get(message.from_user.id)
            if pending:
                try:
                    self._handle_pending(message, pending)
                except Exception:
                    logger.exception("Ошибка ввода %s", pending.get("action"))
                    bot.send_message(message.chat.id, "❌ Что-то пошло не так, смотрите логи.")
                return
            # Reply на уведомление = ответ покупателю в FunPay.
            reply = getattr(message, "reply_to_message", None)
            if reply is not None:
                chat_id = self._funpay_chat_from_notification(reply)
                if chat_id is not None:
                    self._send_reply_to_buyer(message, chat_id)
                    return
            self.show_main_menu(message.chat.id)

    def _funpay_chat_from_notification(self, reply_message: Any) -> Any:
        """Достать FunPay chat_id из кнопок уведомления, на которое ответили."""
        markup = getattr(reply_message, "reply_markup", None)
        if not markup:
            return None
        for row in markup.keyboard or []:
            for button in row:
                data = getattr(button, "callback_data", "") or ""
                if data.startswith("reply:"):
                    return self._reply_tokens.get(data.split(":", 1)[1])
        return None

    def _send_reply_to_buyer(self, message: Any, funpay_chat_id: Any) -> None:
        try:
            self.engine.handler.send_to_buyer(funpay_chat_id, message.text)
            self.bot.send_message(message.chat.id, "✅ Отправлено покупателю в FunPay.")
        except Exception as exc:
            self.bot.send_message(message.chat.id, f"❌ Не отправилось: {_esc(exc)}")

    # ------------------------------------------------------------------- мастер
    def _wizard_start(self, chat_id: int, user_id: int) -> None:
        self._pending[user_id] = {"action": "wizard_golden", "data": {}}
        self.bot.send_message(
            chat_id,
            "🪐 <b>Первичная настройка SpaceFunPay</b>\n\n"
            "Шаг 1 из 2. Пришлите <b>golden_key</b> вашего аккаунта FunPay.\n\n"
            "Где взять: зайдите на funpay.com в браузере → F12 → вкладка "
            "«Приложение/Application» → Cookies → funpay.com → значение "
            "<code>golden_key</code>.\n\n"
            "Ключ хранится только на вашем сервере в конфиге с правами 600 "
            "и никуда больше не отправляется.")

    def _wizard_user_agent(self, chat_id: int, user_id: int) -> None:
        self._pending[user_id] = {"action": "wizard_ua", "data": {}}
        self._show(
            chat_id,
            "Шаг 2 из 2. Пришлите <b>user-agent</b> браузера, в котором вы "
            "залогинены на FunPay (посмотреть можно на сайте whoer.net или "
            "в консоли браузера: <code>navigator.userAgent</code>).\n\n"
            "Или нажмите кнопку — подставлю стандартный Chrome. Обычно "
            "этого достаточно, но свой надёжнее.",
            [[("Использовать стандартный Chrome", "wizard:ua_default")],
             [("Отмена", "wizard:cancel")]],
        )

    def _wizard_finish(self, chat_id: int) -> None:
        self.bot.send_message(chat_id, "⏳ Проверяю подключение к FunPay…")

        def _work() -> None:
            ok, message, _account = test_connection(self.config)
            if not ok:
                self.bot.send_message(
                    chat_id,
                    f"❌ {_esc(message)}\n\nНажмите /start и попробуйте ещё раз "
                    "с другим golden_key.")
                return
            started, start_message = self.engine.start()
            if not started:
                self.bot.send_message(chat_id, f"❌ {_esc(start_message)}")
                return
            self.bot.send_message(
                chat_id,
                f"✅ {_esc(message)}\n\n"
                "SpaceFunPay работает: вечный онлайн, уведомления и "
                "автоподнятие уже включены.\n\n"
                "Дальше настройте автовыдачу: /menu → 🚀 Автовыдача → "
                "добавить правило по вашему лоту и загрузить товар. "
                "Автоответы — там же, в /menu → 💬 Автоответы.")
            self.show_main_menu(chat_id)

        threading.Thread(target=_work, daemon=True).start()

    # ------------------------------------------------------------------ кнопки
    def _handle_callback(self, call: Any) -> None:
        data = call.data or ""
        chat_id = call.message.chat.id
        message_id = call.message.message_id
        user_id = call.from_user.id

        if data.startswith("reply:"):
            funpay_chat_id = self._reply_tokens.get(data.split(":", 1)[1])
            if funpay_chat_id is None:
                self.bot.send_message(chat_id, "Это уведомление устарело, ответить уже нельзя.")
                return
            self._pending[user_id] = {"action": "reply_buyer",
                                      "data": {"chat_id": funpay_chat_id}}
            self.bot.send_message(chat_id, "✉️ Напишите текст — отправлю покупателю в FunPay. /cancel — отмена.")
            return

        if data == "wizard:ua_default":
            self.config.section("funpay")["user_agent"] = DEFAULT_USER_AGENT
            self.config.save()
            self._pending.pop(user_id, None)
            self._wizard_finish(chat_id)
            return
        if data == "wizard:cancel":
            self._pending.pop(user_id, None)
            self.bot.send_message(chat_id, "Настройка отменена. /start — начать заново.")
            return

        if data == "menu:main":
            self.show_main_menu(chat_id, message_id)
        elif data == "menu:status":
            self._show(chat_id, self.status_text(), self.main_menu_rows(), message_id)
        elif data == "menu:modules":
            rows = [[(f"{'✅' if self.config.module_enabled(name) else '⬜'} {title}",
                      f"mod:{name}")] for name, title in MODULE_TITLES.items()]
            rows.append([("⬅️ Назад", "menu:main")])
            self._show(chat_id, "⚙️ <b>Модули</b> (нажмите, чтобы включить/выключить):",
                       rows, message_id)
        elif data.startswith("mod:"):
            name = data.split(":", 1)[1]
            if name in MODULE_TITLES:
                self.config.set_module(name, not self.config.module_enabled(name))
            self._handle_callback(_FakeCall(call, "menu:modules"))
        elif data == "menu:funpay":
            self._show_funpay(chat_id, message_id)
        elif data == "menu:delivery":
            self._show_delivery(chat_id, message_id)
        elif data == "menu:answers":
            self._show_answers(chat_id, message_id)
        elif data == "menu:notify":
            self._show_notify(chat_id, message_id)
        elif data == "menu:raise":
            self._show_raise(chat_id, message_id)
        elif data == "menu:update":
            self._show_update(chat_id, message_id)
        elif data.startswith("upd:"):
            self._callback_update(data, chat_id, message_id, user_id)
        elif data == "menu:plugins":
            names = [name for name, _ in self.plugins.plugins] if self.plugins else []
            text = ("🧩 <b>Плагины</b>\n\n" +
                    ("\n".join(f"• {_esc(n)}" for n in names) if names
                     else "Плагинов нет. Положите .py файл в папку plugins/ на сервере "
                          "и перезапустите сервис. Пример — plugins/example_plugin.py."))
            self._show(chat_id, text, [[("⬅️ Назад", "menu:main")]], message_id)
        elif data.startswith("funpay:"):
            self._callback_funpay(data, chat_id, message_id, user_id)
        elif data.startswith("del:"):
            self._callback_delivery(data, chat_id, message_id, user_id)
        elif data.startswith("ans:"):
            self._callback_answers(data, chat_id, message_id, user_id)
        elif data.startswith("ntf:"):
            self._callback_notify(data, chat_id, message_id, user_id)
        elif data.startswith("raise:"):
            self._callback_raise(data, chat_id, message_id, user_id)

    # --- FunPay -----------------------------------------------------------------
    def _show_funpay(self, chat_id: int, message_id: int | None = None) -> None:
        funpay = self.config.section("funpay")
        golden = "задан" if self.config.golden_key else "не задан"
        proxy = self.config.proxy
        text = (
            "🔑 <b>FunPay</b>\n\n"
            f"Состояние: {'🟢 подключён как ' + _esc(self.engine.username) if self.engine.running else '🔴 не подключён'}\n"
            f"golden_key: {golden}\n"
            f"user-agent: {_esc((self.config.user_agent or 'не задан')[:60])}\n"
            f"прокси: {_esc(proxy['https'] if proxy else 'нет')}"
        )
        rows = [
            [("🔑 Сменить golden_key", "funpay:golden")],
            [("🌐 Сменить user-agent", "funpay:ua"), ("🧦 Прокси", "funpay:proxy")],
            [("🔌 Проверить подключение", "funpay:test"),
             ("♻️ Переподключиться", "funpay:restart")],
            [("⬅️ Назад", "menu:main")],
        ]
        self._show(chat_id, text, rows, message_id)

    def _callback_funpay(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        action = data.split(":", 1)[1]
        if action == "golden":
            self._pending[user_id] = {"action": "set_golden", "data": {}}
            self.bot.send_message(chat_id, "Пришлите новый golden_key. /cancel — отмена.")
        elif action == "ua":
            self._pending[user_id] = {"action": "set_ua", "data": {}}
            self.bot.send_message(chat_id, "Пришлите новый user-agent. /cancel — отмена.")
        elif action == "proxy":
            self._pending[user_id] = {"action": "set_proxy", "data": {}}
            self.bot.send_message(
                chat_id,
                "Пришлите прокси для FunPay в виде "
                "<code>http://логин:пароль@хост:порт</code> или "
                "<code>socks5://хост:порт</code>.\n"
                "Чтобы выключить прокси, пришлите слово <b>выкл</b>. /cancel — отмена.")
        elif action in ("test", "restart"):
            self.bot.send_message(chat_id, "⏳ Проверяю подключение к FunPay…")

            def _work() -> None:
                if action == "restart":
                    ok, message = self.engine.restart()
                else:
                    ok, message, _ = test_connection(self.config)
                self.bot.send_message(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
                self._show_funpay(chat_id)

            threading.Thread(target=_work, daemon=True).start()

    # --- автовыдача ---------------------------------------------------------------
    def _show_delivery(self, chat_id: int, message_id: int | None = None) -> None:
        rules = self._delivery_rules()
        rows: list[list[tuple[str, str]]] = []
        for index, rule in enumerate(rules):
            mark = "✅" if rule.enabled else "⬜"
            rows.append([(f"{mark} {rule.name} — на складе {self._stock(rule).count()}",
                          f"del:rule:{index}")])
        rows.append([("➕ Правило по моему лоту", "del:add_lot")])
        rows.append([("➕ Правило вручную", "del:add_manual")])
        rows.append([("✏️ Текст при пустом складе", "del:outofstock")])
        rows.append([("⬅️ Назад", "menu:main")])
        text = ("🚀 <b>Автовыдача</b>\n\n"
                + ("Правил пока нет. Добавьте правило по вашему лоту — "
                   "бот сам подтянет лоты с FunPay." if not rules
                   else "Нажмите на правило, чтобы управлять складом и шаблоном."))
        self._show(chat_id, text, rows, message_id)

    def _show_delivery_rule(self, chat_id: int, index: int,
                            message_id: int | None = None) -> None:
        rules = self._delivery_rules()
        if not (0 <= index < len(rules)):
            self._show_delivery(chat_id, message_id)
            return
        rule = rules[index]
        text = (
            f"🚀 <b>{_esc(rule.name)}</b>\n\n"
            f"Состояние: {'✅ включено' if rule.enabled else '⬜ выключено'}\n"
            f"На складе: <b>{self._stock(rule).count()}</b> ед.\n"
            f"Подкатегория: {rule.subcategory_id or 'любая'}\n"
            f"Название лота содержит: {_esc(rule.description_contains or rule.description_exact or '—')}\n\n"
            f"<b>Шаблон сообщения:</b>\n<code>{_esc(rule.template)}</code>"
        )
        rows = [
            [("➕ Добавить товар", f"del:goods:{index}"),
             ("✏️ Шаблон", f"del:template:{index}")],
            [("⬜ Выключить" if rule.enabled else "✅ Включить", f"del:toggle:{index}"),
             ("🗑 Удалить правило", f"del:delete:{index}")],
            [("⬅️ К списку", "menu:delivery")],
        ]
        self._show(chat_id, text, rows, message_id)

    def _callback_delivery(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        parts = data.split(":")
        action = parts[1]
        rules = self._delivery_rules()

        if action == "add_lot":
            if not self.engine.running:
                self.bot.send_message(
                    chat_id, "Сначала подключите FunPay: /menu → 🔑 FunPay.")
                return
            self.bot.send_message(chat_id, "⏳ Загружаю ваши лоты с FunPay…")

            def _work() -> None:
                try:
                    lots = self.engine.my_lots()
                except Exception as exc:
                    self.bot.send_message(chat_id, f"❌ Не удалось получить лоты: {_esc(exc)}")
                    return
                if not lots:
                    self.bot.send_message(chat_id, "Лотов на аккаунте не нашлось.")
                    return
                self._lots_cache[user_id] = lots[:30]
                rows = []
                for i, lot in enumerate(self._lots_cache[user_id]):
                    title = str(getattr(lot, "description", "") or f"Лот {getattr(lot, 'id', i)}")
                    rows.append([(title[:60], f"del:pick:{i}")])
                rows.append([("⬅️ Назад", "menu:delivery")])
                self._show(chat_id, "Выберите лот для автовыдачи:", rows)

            threading.Thread(target=_work, daemon=True).start()
            return

        if action == "pick":
            lots = self._lots_cache.get(user_id) or []
            index = int(parts[2])
            if not (0 <= index < len(lots)):
                self.bot.send_message(chat_id, "Список лотов устарел, откройте заново.")
                return
            lot = lots[index]
            title = str(getattr(lot, "description", "") or f"Лот {getattr(lot, 'id', '')}")
            subcategory = getattr(lot, "subcategory", None)
            goods_file = f"goods/{_slug(title)}_{getattr(lot, 'id', index)}.txt"
            rule = DeliveryRule(
                name=title,
                goods_file=goods_file,
                template=DEFAULT_TEMPLATE,
                subcategory_id=int(subcategory.id) if subcategory is not None else None,
                description_exact=title,
                lot_id=int(lot.id) if str(getattr(lot, "id", "")).isdigit() else None,
            )
            rules.append(rule)
            self._save_delivery_rules(rules)
            self._pending[user_id] = {"action": "add_goods",
                                      "data": {"rule_index": len(rules) - 1}}
            self.bot.send_message(
                chat_id,
                f"✅ Правило «{_esc(title)}» создано.\n\n"
                "Теперь пришлите товар: одна строка = одна единица "
                "(ключ, аккаунт, код). Можно одним сообщением много строк.\n"
                "/cancel — добавить позже из панели.")
            return

        if action == "add_manual":
            self._pending[user_id] = {"action": "manual_rule_name", "data": {}}
            self.bot.send_message(chat_id, "Название правила (для себя, например «Ключи Steam»):")
            return

        if action == "outofstock":
            current = self.config.section("delivery").get("out_of_stock_template") or ""
            self._pending[user_id] = {"action": "set_outofstock", "data": {}}
            self.bot.send_message(
                chat_id,
                "Текст покупателю, когда товар закончился. Сейчас:\n"
                f"<code>{_esc(current)}</code>\n\n"
                "Пришлите новый текст. Переменные: $username, $order_id, $lot_name. "
                "Пришлите «-», чтобы ничего не отправлять. /cancel — отмена.")
            return

        index = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        if not (0 <= index < len(rules)):
            self._show_delivery(chat_id, message_id)
            return
        rule = rules[index]

        if action == "rule":
            self._show_delivery_rule(chat_id, index, message_id)
        elif action == "goods":
            self._pending[user_id] = {"action": "add_goods", "data": {"rule_index": index}}
            self.bot.send_message(
                chat_id,
                f"Пришлите товар для «{_esc(rule.name)}»: одна строка = одна единица. "
                f"Сейчас на складе: {self._stock(rule).count()}. /cancel — отмена.")
        elif action == "template":
            self._pending[user_id] = {"action": "set_template", "data": {"rule_index": index}}
            self.bot.send_message(
                chat_id,
                "Шаблон сообщения покупателю. Переменные: $username, $order_id, "
                "$lot_name, $price, $amount, $goods (сам товар), $seller, $date.\n\n"
                f"Сейчас:\n<code>{_esc(rule.template)}</code>\n\n"
                "Пришлите новый шаблон. /cancel — отмена.")
        elif action == "toggle":
            rule.enabled = not rule.enabled
            self._save_delivery_rules(rules)
            self._show_delivery_rule(chat_id, index, message_id)
        elif action == "delete":
            self._show(chat_id,
                       f"Удалить правило «{_esc(rule.name)}»? Файл склада останется на сервере.",
                       [[("🗑 Да, удалить", f"del:delete_yes:{index}"),
                         ("⬅️ Нет", f"del:rule:{index}")]], message_id)
        elif action == "delete_yes":
            del rules[index]
            self._save_delivery_rules(rules)
            self._show_delivery(chat_id, message_id)

    # --- автоответы ---------------------------------------------------------------
    def _show_answers(self, chat_id: int, message_id: int | None = None) -> None:
        rules = self._answer_rules()
        greeting_on = self.config.module_enabled("greeting")
        rows: list[list[tuple[str, str]]] = []
        for index, rule in enumerate(rules):
            mark = "✅" if rule.enabled else "⬜"
            mode = "точно" if rule.mode == "exact" else "содержит"
            rows.append([(f"{mark} «{rule.trigger}» ({mode})", f"ans:rule:{index}")])
        rows.append([("➕ Добавить автоответ", "ans:add")])
        rows.append([(f"{'✅' if greeting_on else '⬜'} Приветствие нового чата",
                      "ans:greeting_toggle"),
                     ("✏️ Текст приветствия", "ans:greeting_text")])
        rows.append([("⬅️ Назад", "menu:main")])
        text = ("💬 <b>Автоответы</b>\n\n"
                + ("Правил пока нет." if not rules
                   else "Нажмите на правило, чтобы включить/выключить или удалить."))
        self._show(chat_id, text, rows, message_id)

    def _callback_answers(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        parts = data.split(":")
        action = parts[1]
        rules = self._answer_rules()

        if action == "add":
            self._pending[user_id] = {"action": "ans_trigger", "data": {}}
            self.bot.send_message(
                chat_id,
                "На какую фразу покупателя отвечать? Например: <code>привет</code> "
                "или <code>когда выдача</code>. /cancel — отмена.")
            return
        if action == "mode":
            pending = self._pending.get(user_id) or {}
            pending.setdefault("data", {})["mode"] = parts[2]
            pending["action"] = "ans_response"
            self._pending[user_id] = pending
            self.bot.send_message(
                chat_id,
                "Теперь текст ответа. Переменные: $username, $seller, $date. /cancel — отмена.")
            return
        if action == "greeting_toggle":
            self.config.set_module("greeting", not self.config.module_enabled("greeting"))
            self._show_answers(chat_id, message_id)
            return
        if action == "greeting_text":
            current = self.config.section("auto_response").get("greeting_text") or ""
            self._pending[user_id] = {"action": "greeting_text", "data": {}}
            self.bot.send_message(
                chat_id,
                f"Приветствие при первом сообщении покупателя. Сейчас:\n"
                f"<code>{_esc(current)}</code>\n\nПришлите новый текст "
                "(переменные: $username, $seller). /cancel — отмена.")
            return

        index = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        if not (0 <= index < len(rules)):
            self._show_answers(chat_id, message_id)
            return
        rule = rules[index]
        if action == "rule":
            self._show(
                chat_id,
                f"💬 <b>«{_esc(rule.trigger)}»</b> "
                f"({'точное совпадение' if rule.mode == 'exact' else 'содержит фразу'})\n\n"
                f"Ответ:\n<code>{_esc(rule.response)}</code>",
                [[("⬜ Выключить" if rule.enabled else "✅ Включить", f"ans:toggle:{index}"),
                  ("🗑 Удалить", f"ans:delete:{index}")],
                 [("⬅️ К списку", "menu:answers")]],
                message_id)
        elif action == "toggle":
            rule.enabled = not rule.enabled
            self._save_answer_rules(rules)
            self._show_answers(chat_id, message_id)
        elif action == "delete":
            del rules[index]
            self._save_answer_rules(rules)
            self._show_answers(chat_id, message_id)

    # --- уведомления ----------------------------------------------------------------
    def _show_notify(self, chat_id: int, message_id: int | None = None) -> None:
        rows = [[(f"{'✅' if self.config.notification_enabled(name) else '⬜'} {title}",
                  f"ntf:toggle:{name}")] for name, title in NOTIFICATION_TITLES.items()]
        chats = self.config.section("telegram").get("notification_chat_ids") or []
        rows.append([("➕ Добавить этот чат", "ntf:add_this"),
                     ("➕ Добавить чат по ID", "ntf:add_chat")])
        for target in chats:
            rows.append([(f"🗑 Убрать чат {target}", f"ntf:del_chat:{target}")])
        rows.append([("⬅️ Назад", "menu:main")])
        text = ("🔔 <b>Уведомления</b>\n\n"
                f"Чаты уведомлений: {_esc(', '.join(str(c) for c in chats) or 'личка админов')}\n"
                "Чтобы уведомления шли в группу, добавьте бота в группу и нажмите "
                "там «Добавить этот чат» (панель доступна только админу).")
        self._show(chat_id, text, rows, message_id)

    def _callback_notify(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        parts = data.split(":")
        action = parts[1]
        telegram = self.config.section("telegram")
        chats = [int(c) for c in telegram.get("notification_chat_ids") or []]
        if action == "toggle":
            name = parts[2]
            notifications = self.config.section("notifications")
            notifications[name] = not bool(notifications.get(name, True))
            self.config.save()
            self._show_notify(chat_id, message_id)
        elif action == "add_this":
            if chat_id not in chats:
                chats.append(chat_id)
                telegram["notification_chat_ids"] = chats
                self.config.save()
            self._show_notify(chat_id, message_id)
        elif action == "add_chat":
            self._pending[user_id] = {"action": "add_notify_chat", "data": {}}
            self.bot.send_message(chat_id, "Пришлите ID чата (число, для групп — отрицательное). /cancel — отмена.")
        elif action == "del_chat":
            target = int(parts[2])
            telegram["notification_chat_ids"] = [c for c in chats if c != target]
            self.config.save()
            self._show_notify(chat_id, message_id)

    # --- поднятие ---------------------------------------------------------------------
    def _show_raise(self, chat_id: int, message_id: int | None = None) -> None:
        raise_cfg = self.config.section("raise")
        text = (
            "⬆️ <b>Автоподнятие лотов</b>\n\n"
            f"Модуль: {'✅ включён' if self.config.module_enabled('auto_raise') else '⬜ выключен'}\n"
            f"Проверка каждые: {raise_cfg.get('check_interval_seconds')} сек\n"
            f"Минимум между поднятиями категории: {raise_cfg.get('min_interval_seconds')} сек\n\n"
            "FunPay сам ограничивает частоту поднятия: если поднять ещё рано, "
            "бот подождёт столько, сколько скажет FunPay."
        )
        rows = [
            [("⬆️ Поднять сейчас", "raise:now")],
            [("⏱ Интервал проверки", "raise:check"),
             ("⏱ Мин. интервал поднятия", "raise:min")],
            [("⬅️ Назад", "menu:main")],
        ]
        self._show(chat_id, text, rows, message_id)

    def _callback_raise(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        action = data.split(":", 1)[1]
        if action == "now":
            if not self.engine.running:
                self.bot.send_message(chat_id, "FunPay не подключён.")
                return
            self.bot.send_message(chat_id, "⏳ Поднимаю лоты…")

            def _work() -> None:
                self.engine._next_raise.clear()
                raised = self.engine.raise_due_categories()
                self.bot.send_message(
                    chat_id,
                    "⬆️ Поднято: " + _esc(", ".join(raised)) if raised
                    else "Поднимать пока нечего или FunPay просит подождать.")

            threading.Thread(target=_work, daemon=True).start()
        elif action in ("check", "min"):
            self._pending[user_id] = {"action": f"raise_{action}", "data": {}}
            self.bot.send_message(chat_id, "Пришлите интервал в секундах (число). /cancel — отмена.")

    # --- обновление бота с GitHub ---------------------------------------------------
    def _show_update(self, chat_id: int, message_id: int | None = None) -> None:
        self._show(chat_id, "🔄 <b>Обновление бота</b>\n\n⏳ Проверяю GitHub…",
                   [[("⬅️ Назад", "menu:main")]], message_id)

        def _work() -> None:
            check = self.updater.check_updates()
            self._render_update(chat_id, check, message_id)

        threading.Thread(target=_work, name="spacefunpay-update-check",
                         daemon=True).start()

    def _render_update(self, chat_id: int, check: UpdateCheck,
                       message_id: int | None = None) -> None:
        current_line = (f"Коммит: <code>{_esc(check.current.describe())}</code>"
                        if check.current else "Коммит: неизвестен")
        head = (f"🔄 <b>Обновление бота</b>\n\n"
                f"Текущая версия: <b>{__version__}</b>\n{current_line}\n\n")
        if check.error:
            self._show(chat_id, head + f"❌ {_esc(check.error)}",
                       [[("🔁 Проверить ещё раз", "upd:check")],
                        [("♻️ Просто перезапустить", "upd:restart_confirm")],
                        [("⬅️ Назад", "menu:main")]], message_id)
            return
        if not check.has_updates:
            self._show(
                chat_id,
                head + "✅ Установлена последняя версия, обновлений на GitHub нет.",
                [[("🔁 Проверить ещё раз", "upd:check")],
                 [("♻️ Просто перезапустить", "upd:restart_confirm")],
                 [("⬅️ Назад", "menu:main")]], message_id)
            return
        lines = "\n".join(
            f"• <code>{_esc(commit.short)}</code> {_esc(commit.subject)}"
            for commit in check.commits)
        self._show(
            chat_id,
            head + f"⬇️ На GitHub есть обновление: новых коммитов — {check.behind}.\n\n"
                   f"{lines}",
            [[("⬇️ Обновить и перезапустить", "upd:confirm")],
             [("⬅️ Назад", "menu:main")]], message_id)

    def _callback_update(self, data: str, chat_id: int, message_id: int,
                         user_id: int) -> None:
        action = data.split(":", 1)[1]
        if action == "check":
            self._show_update(chat_id, message_id)
        elif action == "confirm":
            self._show(
                chat_id,
                "⬇️ <b>Точно обновить бота?</b>\n\n"
                "Скачаю новый код с GitHub, обновлю зависимости и "
                "перезапущу бота. Настройки, товары, данные и плагины "
                "сохранятся. На время перезапуска бот будет недоступен "
                "несколько секунд.",
                [[("✅ Да, обновить", "upd:do"), ("⬅️ Отмена", "menu:update")]],
                message_id)
        elif action == "do":
            if self._update_in_progress:
                self.bot.send_message(chat_id, "⏳ Обновление уже идёт, подождите.")
                return
            self._update_in_progress = True
            threading.Thread(target=self._perform_update_work, args=(chat_id,),
                             name="spacefunpay-update", daemon=True).start()
        elif action == "restart_confirm":
            self._show(
                chat_id,
                "♻️ <b>Перезапустить бота?</b>\n\n"
                "Без обновления, просто рестарт. Настройки и товары сохранятся.",
                [[("✅ Да, перезапустить", "upd:restart"),
                  ("⬅️ Отмена", "menu:update")]],
                message_id)
        elif action == "restart":
            if self._update_in_progress:
                self.bot.send_message(chat_id, "⏳ Обновление уже идёт, подождите.")
                return
            current = self.updater.current_commit()
            commit = current.sha if current else ""
            self.updater.write_pending(chat_id, commit, commit)
            self.bot.send_message(chat_id, "♻️ Перезапускаюсь…")
            self.updater.schedule_restart(self.restart_argv)

    def _perform_update_work(self, chat_id: int) -> None:
        try:
            def progress(text: str) -> None:
                self.bot.send_message(chat_id, text)

            result = self.updater.perform_update(progress=progress)
            if not result.success:
                self.bot.send_message(
                    chat_id,
                    f"❌ <b>Обновление не удалось.</b>\n{_esc(result.error or '')}",
                    reply_markup=self._keyboard(
                        [[("🔄 К обновлению", "menu:update")],
                         [("⬅️ В меню", "menu:main")]]))
                return
            self.updater.write_pending(
                chat_id, result.from_commit, result.to_commit,
                version=result.version or None)
            self.bot.send_message(
                chat_id,
                "♻️ Перезапускаюсь на новой версии… "
                "Как поднимусь, напишу сюда.")
            self.updater.schedule_restart(self.restart_argv)
        except Exception:
            logger.exception("Ошибка обновления бота")
            try:
                self.bot.send_message(
                    chat_id,
                    "❌ Обновление упало с неожиданной ошибкой, смотрите логи. "
                    "Бот продолжает работать на старой версии.")
            except Exception:
                pass
        finally:
            self._update_in_progress = False

    # ------------------------------------------------------------------ текстовый ввод
    def _handle_pending(self, message: Any, pending: dict[str, Any]) -> None:
        action = pending.get("action")
        data = pending.get("data") or {}
        text = (message.text or "").strip()
        chat_id = message.chat.id
        user_id = message.from_user.id

        def done() -> None:
            self._pending.pop(user_id, None)

        if action == "wizard_golden":
            if len(text) < 10 or " " in text:
                self.bot.send_message(chat_id, "Это не похоже на golden_key. Пришлите ключ целиком, без пробелов.")
                return
            self.config.section("funpay")["golden_key"] = text
            self.config.save()
            done()
            self._wizard_user_agent(chat_id, user_id)
        elif action == "wizard_ua":
            self.config.section("funpay")["user_agent"] = text
            self.config.save()
            done()
            self._wizard_finish(chat_id)
        elif action == "set_golden":
            self.config.section("funpay")["golden_key"] = text
            self.config.save()
            done()
            self.bot.send_message(chat_id, "⏳ Проверяю новый golden_key и переподключаюсь…")
            threading.Thread(target=lambda: self._reconnect_and_report(chat_id), daemon=True).start()
        elif action == "set_ua":
            self.config.section("funpay")["user_agent"] = text
            self.config.save()
            done()
            threading.Thread(target=lambda: self._reconnect_and_report(chat_id), daemon=True).start()
        elif action == "set_proxy":
            if text.casefold() in ("выкл", "нет", "-", "off"):
                self.config.section("funpay")["proxy"] = None
            elif re.match(r"^(https?|socks5h?)://", text):
                self.config.section("funpay")["proxy"] = {"http": text, "https": text}
            else:
                self.bot.send_message(chat_id, "Не похоже на прокси. Формат: http://хост:порт или socks5://хост:порт, либо слово «выкл».")
                return
            self.config.save()
            done()
            threading.Thread(target=lambda: self._reconnect_and_report(chat_id), daemon=True).start()
        elif action == "reply_buyer":
            done()
            self._send_reply_to_buyer(message, data.get("chat_id"))
        elif action == "add_goods":
            rules = self._delivery_rules()
            index = int(data.get("rule_index", -1))
            done()
            if not (0 <= index < len(rules)):
                self.bot.send_message(chat_id, "Правило уже удалено.")
                return
            added = self._stock(rules[index]).add(text.splitlines())
            self.bot.send_message(
                chat_id,
                f"✅ Добавлено единиц: {added}. "
                f"Теперь на складе «{_esc(rules[index].name)}»: "
                f"{self._stock(rules[index]).count()}.")
            self._show_delivery_rule(chat_id, index)
        elif action == "set_template":
            rules = self._delivery_rules()
            index = int(data.get("rule_index", -1))
            done()
            if 0 <= index < len(rules):
                rules[index].template = message.text
                self._save_delivery_rules(rules)
                preview = templates.render(rules[index].template, {
                    "username": "Покупатель", "order_id": "ABC123",
                    "lot_name": rules[index].name, "goods": "TEST-KEY-0000",
                    "price": "100", "amount": 1, "seller": self.engine.username,
                })
                self.bot.send_message(chat_id, f"✅ Шаблон сохранён. Пример:\n\n{_esc(preview)}")
                self._show_delivery_rule(chat_id, index)
        elif action == "set_outofstock":
            self.config.section("delivery")["out_of_stock_template"] = "" if text == "-" else message.text
            self.config.save()
            done()
            self.bot.send_message(chat_id, "✅ Сохранено.")
            self._show_delivery(chat_id)
        elif action == "manual_rule_name":
            pending["action"] = "manual_rule_contains"
            pending["data"] = {"name": text}
            self.bot.send_message(
                chat_id,
                "Какая фраза содержится в названии лота? По ней бот узнает заказы "
                "этого лота. Например: <code>Steam ключ</code>. "
                "Пришлите «-», если правило должно срабатывать на любой заказ.")
        elif action == "manual_rule_contains":
            name = str(data.get("name") or "Правило")
            rules = self._delivery_rules()
            rule = DeliveryRule(
                name=name,
                goods_file=f"goods/{_slug(name)}_{len(rules) + 1}.txt",
                template=DEFAULT_TEMPLATE,
                description_contains=None if text == "-" else text,
            )
            rules.append(rule)
            self._save_delivery_rules(rules)
            self._pending[user_id] = {"action": "add_goods",
                                      "data": {"rule_index": len(rules) - 1}}
            self.bot.send_message(
                chat_id,
                f"✅ Правило «{_esc(name)}» создано. Пришлите товар: одна строка = одна единица. "
                "/cancel — добавить позже.")
        elif action == "ans_trigger":
            pending["action"] = "ans_mode_wait"
            pending["data"] = {"trigger": text}
            self._show(chat_id, "Как срабатывать?",
                       [[("Сообщение целиком равно фразе", "ans:mode:exact")],
                        [("Фраза встречается в сообщении", "ans:mode:contains")],
                        [("Отмена", "menu:answers")]])
        elif action == "ans_response":
            rules = self._answer_rules()
            rules.append(AutoResponseRule(
                trigger=str(data.get("trigger") or ""),
                response=message.text,
                mode=str(data.get("mode") or "exact"),
            ))
            self._save_answer_rules(rules)
            done()
            self.bot.send_message(chat_id, "✅ Автоответ добавлен и уже работает.")
            self._show_answers(chat_id)
        elif action == "greeting_text":
            self.config.section("auto_response")["greeting_text"] = message.text
            self.config.save()
            done()
            self.bot.send_message(chat_id, "✅ Приветствие сохранено.")
            self._show_answers(chat_id)
        elif action == "add_notify_chat":
            try:
                target = int(text)
            except ValueError:
                self.bot.send_message(chat_id, "ID чата должен быть числом. Попробуйте ещё раз или /cancel.")
                return
            telegram = self.config.section("telegram")
            chats = [int(c) for c in telegram.get("notification_chat_ids") or []]
            if target not in chats:
                chats.append(target)
                telegram["notification_chat_ids"] = chats
                self.config.save()
            done()
            self.bot.send_message(chat_id, f"✅ Чат {target} добавлен в уведомления.")
            self._show_notify(chat_id)
        elif action in ("raise_check", "raise_min"):
            try:
                seconds = int(text)
                if seconds < 30:
                    raise ValueError
            except ValueError:
                self.bot.send_message(chat_id, "Нужно число секунд, минимум 30.")
                return
            key = "check_interval_seconds" if action == "raise_check" else "min_interval_seconds"
            self.config.section("raise")[key] = seconds
            self.config.save()
            done()
            self.bot.send_message(chat_id, "✅ Сохранено, применяется сразу.")
            self._show_raise(chat_id)
        else:
            done()
            self.show_main_menu(chat_id)

    def _reconnect_and_report(self, chat_id: int) -> None:
        if not self.config.golden_key:
            self.bot.send_message(chat_id, "✅ Сохранено. golden_key пока не задан — /start для настройки.")
            return
        ok, message = self.engine.restart()
        self.bot.send_message(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
        self._show_funpay(chat_id)


class _FakeCall:
    """Подмена callback-вызова для перехода между экранами внутри панели."""

    def __init__(self, original: Any, data: str):
        self.data = data
        self.message = original.message
        self.from_user = original.from_user
        self.id = original.id
