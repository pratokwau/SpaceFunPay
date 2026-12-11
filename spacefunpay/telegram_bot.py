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
import io
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import (
    MAIN_BOT_DESCRIPTION,
    MAIN_BOT_SHORT_DESCRIPTION,
    apply_bot_descriptions,
    __version__,
    templates,
)
from .autoresponse import AutoResponseRule
from .config import Config
from .delivery import DEFAULT_TEMPLATE, DeliveryRule
from .engine import FunPayEngine, test_connection
from .i18n import tr
from .panel_extra import PanelExtraMixin, clip_label, page_nav_row, paginate
from .plugins import PluginManager
from .storage import GoodsStock, StateStore
from .updater import BotUpdater, UpdateCheck

# Команды бота в Telegram: свои, SpaceFunPay (без FPC/Cardinal).
# Ставятся при каждом старте/обновлении во все scope, чтобы старые
# списки от прежних ботов на этом токене не висели в клиенте.
BOT_COMMANDS = [
    ("menu", "🪐 Панель управления SpaceFunPay"),
    ("status", "📊 Статус и статистика"),
    ("profile", "👤 Аккаунт и баланс FunPay"),
    ("old_orders", "🕰 Старые неподтверждённые заказы"),
    ("sras_info", "⭐ Ограничения рейтинга SRAS"),
    ("black_list", "🚫 Чёрный список покупателей"),
    ("ban", "🚫 В чёрный список: /ban ник"),
    ("unban", "✅ Из чёрного списка: /unban ник"),
    ("create_backup", "🗄 Скачать бэкап SpaceFunPay"),
    ("upload_chat_img", "📷 Загрузить фото на FunPay (номер photo…)"),
    ("logs", "📜 Логи файлом"),
    ("sys", "🛠 Настройки и система"),
    ("setup_sync_chat", "💬 Синхронизация чатов: привязать группу"),
    ("delete_sync_chat", "💬 Синхронизация чатов: отвязать группу"),
    ("sync_chats", "💬 Синхронизация чатов: создать темы"),
    ("watch", "👀 В теме: что смотрит покупатель"),
    ("history", "🕘 В теме: последние сообщения чата"),
    ("full_history", "🕘 В теме: полная история чата"),
    ("check_updates", "🔄 Проверить обновления SpaceFunPay"),
    ("update", "🔄 Обновить SpaceFunPay"),
    ("restart", "♻️ Перезапустить SpaceFunPay"),
    ("about", "ℹ️ О SpaceFunPay"),
    ("help", "❓ Справка по командам"),
    ("cancel", "✖️ Отменить текущий ввод"),
]

logger = logging.getLogger("spacefunpay.telegram")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MODULE_TITLES = {
    "auto_delivery": "🚀 Автовыдача",
    "auto_response": "💬 Автоответчик",
    "auto_raise": "⬆️ Автоподнятие лотов",
    "greeting": "👋 Приветствие",
    "restore_lots": "♻️ Восстановление лотов",
    "deactivate_empty": "⏸ Деактивация при пустом складе",
    "thank_you": "🙏 Благодарность после автовыдачи",
    "seller_done_command": "✅ Команда /готово в чате",
    "after_payment_message": "💳 Своё сообщение после оплаты (обычно выкл)",
    "review_reply": "⭐ Автоответ на отзыв",
    "blacklist": "🚫 Чёрный список",
    "low_stock": "📉 Предупреждение о низком остатке",
    "order_confirm_reply": "🙏 Спасибо+отзыв после подтверждения",
    "multi_delivery": "📦 Мультивыдача по количеству",
    "ai_chat_assistant": "🤖 ИИ-помощник в чатах (#ai)",
    "tg_username_message": "⭐ Username из поля заказа (Stars)",
}

NOTIFICATION_TITLES = {
    "new_order": "🛒 Новые заказы",
    "new_message": "💬 Новые сообщения",
    "delivery": "🚀 Выдача товара",
    "raise": "⬆️ Поднятие лотов",
    "order_status": "📦 Смена статуса заказа",
    "review": "⭐ Новые отзывы",
    "low_stock": "📉 Низкий остаток товара",
    "system": "🖥 Системные события",
    "command": "🤖 Команды автоответчика",
    "bot_start": "🪐 Запуск бота",
}


def _esc(value: Any) -> str:
    return html.escape(str(value))


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return slug[:40] or "goods"


class TelegramPanel(PanelExtraMixin):
    def __init__(
        self,
        config: Config,
        base_dir: str | Path,
        state: StateStore,
        engine: FunPayEngine,
        plugins: PluginManager | None = None,
        updater: BotUpdater | None = None,
        restart_argv: list[str] | None = None,
        on_stop=None,
        chat_sync: Any = None,
        native: Any = None,
    ):
        self.config = config
        self.base_dir = Path(base_dir)
        self.state = state
        self.engine = engine
        self.plugins = plugins
        self.updater = updater or BotUpdater(self.base_dir)
        self.chat_sync = chat_sync
        self.native = native
        # Аргументы исходного запуска для execv-перезапуска после обновления.
        self.restart_argv = restart_argv
        self.on_stop = on_stop
        self._update_in_progress = False
        self.bot: Any = None
        self._pending: dict[int, dict[str, Any]] = {}
        self._reply_tokens: dict[str, Any] = {}
        self._reply_counter = 0
        self._lots_cache: dict[int, list[Any]] = {}
        self._lock = threading.RLock()
        # Панель живёт в ОДНОМ сообщении на чат: помним его id и все
        # переходы/подтверждения/прогресс редактируют именно его.
        self._panel_message: dict[int, int] = {}
        self._panel_notes: dict[int, list[str]] = {}
        self._panel_screen: dict[int, str] = {}
        # Страница пагинации игр «Мои лоты» на чат: авто-прогресс скана
        # перерисовывает экран на той же странице, а не сбрасывает на первую.
        self._lots_page: dict[int, int] = {}
        # Иерархия лотов игра → раздел → лоты: страницы и сортировка на чат,
        # чтобы возврат назад не сбрасывал список на первую страницу.
        self._game_sections_page: dict[tuple[int, str], int] = {}
        self._section_lots_page: dict[tuple[int, str], int] = {}
        self._lots_sort: dict[int, str] = {}
        self._lots_filter: dict[int, str] = {}
        self._demp_from_lot: dict[int, str] = {}
        self._lot_return: dict[int, str] = {}
        self._lot_search: dict[int, dict[str, Any]] = {}
        self._lot_pct: dict[int, float] = {}
        # Мультивыбор игр/лотов (1.9.37): на чат — множество offer id
        # и экран, откуда вошли в режим выбора.
        self._lot_selection: dict[int, dict[str, Any]] = {}
        self._callback_toast: dict[int, Any] = {}
        # Стек навигации панели на чат: «Назад» возвращает именно в то
        # меню, откуда нажали кнопку действия (требование Maxim).
        self._nav_stack: dict[int, list[dict]] = {}
        self._nav_current: dict[int, dict] = {}
        self._nav_transient: dict[int, tuple] = {}
        self._nav_ctx: dict[int, dict] = {}
        self._rendering_for: dict[int, str] = {}

    # ------------------------------------------------------------------ запуск
    def prepare(self) -> None:
        """Создать Telegram-бота и обработчики (без polling).

        Плагины Cardinal при инициализации уже дёргают telegram.bot,
        поэтому бот создаётся до загрузки плагинов, polling — после.
        """
        import telebot  # pyTelegramBotAPI, импорт здесь — чтобы тесты жили без него

        proxy = self.config.telegram_proxy
        if proxy:
            from telebot import apihelper
            apihelper.proxy = {"http": proxy, "https": proxy}
            logger.info("Telegram API через прокси")
        self.bot = telebot.TeleBot(self.config.telegram_token, parse_mode="HTML",
                                   threaded=True, num_threads=8)
        self._register_handlers()

    def ensure_bot_profile(self) -> None:
        """Описание основного бота во всех языках: SpaceFunPay + GitHub.

        Старое описание прежнего бота могло висеть в языковом варианте
        (ru/uk/en) — обновляем каждый. Имя бота не трогаем.
        """
        if self.bot is None:
            return
        apply_bot_descriptions(self.bot)

    def start_polling(self) -> None:
        # Команды/описание — сетевые вызовы, панель их не ждёт.
        threading.Thread(
            target=self._refresh_profile_bg,
            name="spacefunpay-tg-profile", daemon=True).start()
        thread = threading.Thread(
            target=self._poll, name="spacefunpay-telegram", daemon=True
        )
        thread.start()
        logger.info("Telegram-панель запущена")

    def _refresh_profile_bg(self) -> None:
        try:
            self.refresh_bot_commands()
            self.ensure_bot_profile()
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось обновить профиль бота", exc_info=True)

    def start(self) -> None:
        self.prepare()
        self.start_polling()

    def refresh_bot_commands(self) -> None:
        """Список команд бота в Telegram: свой, SpaceFunPay.

        Ставится при старте (и после обновления — бот перезапускается)
        во все scope: default, личные чаты и группы. Так старые
        команды прежнего бота на этом токене (FPC/Cardinal) не
        остаются висеть в клиенте. Команды плагинов не добавляем:
        плагинов в панели нет, функции встроены.
        """
        if self.bot is None or not hasattr(self.bot, "set_my_commands"):
            return
        try:
            try:
                from telebot import types
            except ImportError:  # тесты без telebot
                types = None
            if types is not None and hasattr(types, "BotCommand"):
                commands = [types.BotCommand(name, description)
                            for name, description in BOT_COMMANDS]
            else:
                from types import SimpleNamespace
                commands = [SimpleNamespace(command=name,
                                            description=description)
                            for name, description in BOT_COMMANDS]
            scopes = [None]
            for scope_name in ("BotCommandScopeAllPrivateChats",
                               "BotCommandScopeAllGroupChats",
                               "BotCommandScopeAllChatAdministrators"):
                scope_type = getattr(types, scope_name, None) \
                    if types is not None else None
                if scope_type is not None:
                    scopes.append(scope_type())
            if len(scopes) == 1:
                scopes += ["all_private_chats", "all_group_chats"]
            for scope in scopes:
                try:
                    if scope is None:
                        self.bot.set_my_commands(commands)
                    else:
                        self.bot.set_my_commands(commands, scope=scope)
                except Exception:  # noqa: BLE001
                    logger.debug("Команды бота для scope %s не встали",
                                 type(scope).__name__, exc_info=True)
            logger.info("Команды бота обновлены: %s команд SpaceFunPay",
                        len(commands))
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось обновить команды бота", exc_info=True)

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
            # Worker pool telebot — не-демонные потоки, без закрытия
            # держат процесс при остановке.
            pool = getattr(self.bot, "worker_pool", None)
            close = getattr(pool, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    # ------------------------------------------------------------- уведомления
    def notify(self, text: str, funpay_chat_id: Any = None,
               kind: str | None = None, order_id: Any = None) -> None:
        """Отправить уведомление во все чаты уведомлений (+кнопка «Ответить»)."""
        if self.bot is None:
            logger.info("Уведомление (Telegram ещё не запущен): %s", text)
            return
        # Нативная синхронизация чатов: сообщение покупателя и так падает
        # в тему синк-группы, уведомление о заказе уходит туда же —
        # дублей в личке админа нет.
        if kind == "donatov_cart" and self.chat_sync is not None \
                and self.chat_sync.ready and funpay_chat_id is not None:
            # Корзина Donatov: и в тему покупателя, и админу в личку.
            self.chat_sync.notify_to_topic(text, funpay_chat_id,
                                           order_id=order_id)
        if self.chat_sync is not None and self.chat_sync.ready \
                and funpay_chat_id is not None:
            if kind == "new_message":
                return
            if kind == "new_order" and self.chat_sync.notify_to_topic(
                    text, funpay_chat_id, order_id=order_id):
                return
        if self.plugins is not None and self.plugins.compat.notification_bridge(
                text, kind=kind, funpay_chat_id=funpay_chat_id,
                order_id=order_id):
            return
        markup = None
        if funpay_chat_id is None and order_id:
            from telebot import types

            markup = types.InlineKeyboardMarkup()
            markup.row(types.InlineKeyboardButton(
                "💸 Вернуть деньги", callback_data=f"refund:{order_id}"))
        if funpay_chat_id is not None:
            from telebot import types

            with self._lock:
                self._reply_counter += 1
                token = str(self._reply_counter)
                self._reply_tokens[token] = funpay_chat_id
                if len(self._reply_tokens) > 500:
                    self._reply_tokens.pop(next(iter(self._reply_tokens)))
            markup = types.InlineKeyboardMarkup()
            markup.row(
                types.InlineKeyboardButton(
                    "✉️ Ответить", callback_data=f"reply:{token}"),
                types.InlineKeyboardButton(
                    "🕘 История", callback_data=f"replyhist:{token}"),
            )
            if order_id:
                markup.row(types.InlineKeyboardButton(
                    "💸 Вернуть деньги", callback_data=f"refund:{order_id}"))
        for chat_id in self.config.notification_chat_ids:
            if not self.config.notification_enabled_for_chat(chat_id, kind):
                continue
            try:
                self.bot.send_message(chat_id, text, reply_markup=markup)
            except Exception:
                logger.exception("Не удалось отправить уведомление в чат %s", chat_id)

    def greet_admins(self) -> None:
        """Единственное стартовое сообщение админам.

        Версия, аккаунт FunPay, панель /menu и — если запуск после
        обновления кнопкой — коммиты до/после: всё в одном сообщении,
        дублей при рестарте/обновлении нет.
        """
        update_line, update_chat_id = self._pending_update_line()
        if (self.config.golden_key and not update_line
                and not self.config.notification_enabled("bot_start")):
            return  # стартовые уведомления выключены в настройках
        if not self.config.golden_key:
            text = (f"🪐 <b>SpaceFunPay {__version__} установлен!</b>\n\n"
                    "Осталось подключить FunPay. Нажмите /start — проведу по настройке "
                    "прямо здесь, в Telegram.")
        elif self.engine.running:
            text = (f"🪐 <b>SpaceFunPay {__version__} запущен</b> и подключён "
                    f"к FunPay как {_esc(self.engine.username)}.\n"
                    "Панель управления: /menu")
        else:
            text = (f"🪐 <b>SpaceFunPay {__version__} запущен</b>, но к FunPay "
                    "пока не подключён.\n"
                    "Откройте /menu → FunPay и проверьте golden_key.")
            error = str(getattr(self.engine, "last_error", "") or "").strip()
            if error:
                text += f"\nОшибка подключения: {_esc(error)}"
        if update_line:
            text += f"\n{update_line}"
        targets = list(self.config.admin_ids)
        if update_chat_id and update_chat_id not in targets:
            targets.append(update_chat_id)
        for admin_id in targets:
            try:
                self.bot.send_message(admin_id, text)
            except Exception:
                logger.exception("Не удалось написать админу %s", admin_id)

    def _pending_update_line(self) -> tuple[str, int | None]:
        """Строка про обновление для стартового сообщения.

        Возвращает (строка, chat_id нажавшего обновление) и очищает
        update_pending.json, чтобы отчёт не повторялся при рестартах.
        """
        try:
            pending = self.updater.read_and_clear_pending()
        except Exception:
            logger.exception("Не удалось прочитать update_pending.json")
            return "", None
        if not pending:
            return "", None
        from_commit = str(pending.get("from_commit") or "")[:7] or "—"
        to_commit = str(pending.get("to_commit") or "")[:7] or "—"
        if from_commit == to_commit:
            line = f"♻️ Перезапуск выполнен, коммит <code>{to_commit}</code>."
        else:
            line = (f"✅ Обновлён: <code>{from_commit}</code> → "
                    f"<code>{to_commit}</code>.")
        chat_id = pending.get("chat_id")
        return line, int(chat_id) if chat_id else None

    # ----------------------------------------------------------------- хелперы
    def _is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and int(user_id) in self.config.admin_ids

    def _keyboard(self, rows: list[list[tuple[str, str]]]) -> Any:
        from telebot import types

        markup = types.InlineKeyboardMarkup()
        for row in rows:
            buttons = []
            for text, data in row:
                if str(data).startswith("url:"):
                    try:
                        buttons.append(types.InlineKeyboardButton(
                            text, url=str(data)[4:]))
                        continue
                    except TypeError:
                        data = "lot:noop"
                buttons.append(types.InlineKeyboardButton(
                    text, callback_data=data))
            markup.row(*buttons)
        return markup

    # --- навигация панели: явный стек кадров -------------------------------
    # 1.9.40: прежняя модель «подпись экрана по кнопкам» была хрупкой:
    # экраны с одинаковыми кнопками сливались, подтверждения с >2 строк
    # считались разделами, результат действия мог увести назад в чужой
    # раздел, а переигрывание callback по «Назад» дёргало FunPay API
    # (кнопка «тупила»). Теперь стек — явные кадры экранов со
    # снапшотами: callback классифицируется при нажатии (навигация /
    # действие на том же экране / transient ввод-подтверждение-прогресс),
    # «Назад» мгновенно рендерит снапшот предыдущего кадра и никогда
    # не выполняет действие второй раз.

    # Действия: экран-владелец остаётся текущим, стек не растёт.
    _NAV_ACTION_RE = re.compile(
        r"^(mod:|lot:(speed|scan|scan_stop|scan_game|refresh|sort|filter|"
        r"desc|das|toggle|grefresh|secrefresh|rulecreate|noop)|"
        r"lot:sel:(game|gameall|allgames|allsec|lot|clear|cancel)|"
        r"nat:(price_toggle|price_mode|price_notify|demp_currency|"
        r"price_interval|sbp_interval|demp_cb_toggle|demp_cb_mode|"
        r"demp_tpl_(apply|rating|norating|offline)|"
        r"demp_r_(toggle|rating|norating|offline)|confirm_toggle|"
        r"confirm_notify|confirm_delay|review_toggle|review_interval|"
        r"review_attempts|refund_toggle|refund_bl_toggle|refund_stars|"
        r"support_toggle|support_ai_toggle|sras_toggle)|"
        r"ans:(toggle|mode_toggle|only_first|notify_toggle|mode:|delete|cmd_toggle|cmd_exact)|"
        r"del:(toggle|deact|restore|infinite|multi|outofstock|photo_view|pick)|"
        r"blk:(toggle|block)|ntf:(toggle|ctoggle|add_this)|"
        r"ord:delay_set|set:(lang|greet_ignore_system|review_toggle|time_preset|time_daily_preset|time_off)|"
        r"csync:(toggle_enabled$|setting:)|raise:(min|check)|"
        r"funpay:(restart)|upd:(restart)$|sys:(restart|stop)$)")
    # Подтверждения/прогресс: transient поверх экрана-владельца.
    _NAV_TRANSIENT_RE = re.compile(
        r"^(lot:(del|bulk|pct|raise_game):|lot:sel:act:|lot:bulkdo:|"
        r"lot:pctdo:|lot:sel:do:|lot:editdo:|lot:deldo:|lot:toggle:|"
        r"lot:das:|funpay:trade:|trade:|refund:[^:]+$|"
        r"nat:demp_r_del:|nat:demp_mass:|ans:cmd_del:|del:delete:|"
        r"blk:del:|usr:del:|csync:(bot_del|unbind):|don:unbind:|"
        r"plg:delete:|upd:confirm|csync:check|funpay:test|don:check|"
        r"set:proxy_check|set:locale$|raise:refresh|nat:support_preview|raise:now|csync:sync_all)")
    # Действия, после которых экран может смениться на список-владелец
    # (удаления): если рендер совпал с кадром стека — возвращаемся на него.
    _NAV_RETURN_RE = re.compile(
        r"(_yes|delete_yes|deldo|bulkdo|pctdo|sel:do|mass_yes|"
        r"ans:delete|rulecreate|sel:cancel)")
    # Дешёвые экраны из кэша/конфига: по «Назад» можно перерисовать
    # свежими данными. Всё остальное — только снапшот, без API.
    _NAV_REPLAY_RE = re.compile(
        r"^(menu:(lots|answers|delivery|orders|blacklist|users|notify|"
        r"raise|greeting|settings|funpay|donatov|chatsync)|"
        r"lot:(games|game|sec|searchres)|nat:(demp_game|demp_section|"
        r"demp_cashback|demp_cb_games|demp_tpl|demp_add|demp_mass_pick|"
        r"demp_mass_game|confirm|review|refund|support|sras)|"
        r"ans:(commands|rules|cmd|rule)|del:(page|photos|photo|rule|"
        r"thankyou)|ord:|blk:page|usr:(page|info)|set:(time|proxies|"
        r"locale|backup|about)|sys:logs$|don:)")
    _NAV_ALIAS = {
        "menu:demping": "menu:lots", "nat:price": "menu:lots",
        "menu:stats": "menu:status", "menu:system": "menu:settings",
        "menu:modules": "menu:main", "menu:templates": "menu:main",
        "menu:native": "menu:main", "menu:plugins": "menu:main",
    }

    @classmethod
    def _nav_route(cls, data: str) -> str:
        """Маршрут экрана: пагинация/фильтр/сортировка — тот же экран."""
        data = cls._NAV_ALIAS.get(data, data)
        parts = data.split(":")
        if data.startswith(("lot:games:", "lot:page")):
            return "menu:lots"
        if len(parts) >= 3 and parts[0] == "lot" and parts[1] in (
                "game", "gpage", "grefresh"):
            return f"lot:game:{parts[2]}"
        if len(parts) >= 3 and parts[0] == "lot" and parts[1] in (
                "sec", "spage", "filter", "sort", "secrefresh"):
            return f"lot:sec:{parts[2]}"
        if data.startswith("lot:searchres"):
            return "lot:searchres"
        if len(parts) >= 4 and parts[:2] == ["nat", "demp_section"]:
            return f"nat:demp_section:{parts[2]}:{parts[3]}"
        if len(parts) >= 3 and parts[:2] == ["nat", "demp_game"]:
            return f"nat:demp_game:{parts[2]}"
        if len(parts) >= 3 and parts[:2] == ["nat", "demp_cb_games"]:
            return f"nat:demp_cb_games:{parts[2]}"
        if data.startswith(("nat:demp_add", "nat:demp_mass_pick")):
            return data.rsplit(":", 1)[0]
        if data.startswith("del:photos"):
            return "del:photos"
        if data.startswith("del:add_lot"):
            return "del:add_lot"
        if data.startswith("del:page"):
            return "menu:delivery"
        if data.startswith("blk:page"):
            return "menu:blacklist"
        if data.startswith("usr:page"):
            return "menu:users"
        if data.startswith("ans:cmd_page"):
            return "ans:commands"
        if data.startswith("ans:page"):
            return "ans:rules"
        if data.startswith("plg:page"):
            return "menu:main"
        return data

    @classmethod
    def _nav_kind(cls, data: str) -> str:
        if data == "menu:main" or data.startswith("plg:"):
            return "reset"
        if cls._NAV_TRANSIENT_RE.search(data):
            return "transient"
        if cls._NAV_ACTION_RE.search(data):
            return "action"
        if re.search(r":(page|spage|gpage|filter|sort)(:|$)", data) \
                or data.startswith(("lot:games:", "del:photos:",
                                    "nat:demp_add:", "nat:demp_mass_pick:")):
            return "same"
        return "nav"

    @staticmethod
    def _nav_head(text: str) -> str:
        plain = re.sub(r"<[^>]+>", "", text or "").strip()
        return plain.split("\n")[0][:80] if plain else ""

    def _nav_frame(self, chat_id: int, route: str, callback: str,
                   text: str, rows) -> dict:
        return {
            "route": route, "callback": callback, "text": text,
            "rows": [list(row) for row in (rows or [])],
            "head": self._nav_head(text),
            "selecting": getattr(self, "_lot_selection", {}).get(
                chat_id) is not None,
        }

    def _nav_record(self, chat_id: int, text: str, rows,
                    screen_id: str | None, fresh: bool = False,
                    transient: bool = False) -> None:
        """Записать показанный экран в явный стек кадров чата."""
        if not hasattr(self, "_nav_transient"):
            self._nav_transient = {}
            self._nav_ctx = {}
        plain = re.sub(r"<[^>]+>", "", text or "").lstrip()
        # Прогресс/загрузка поверх владельца — transient, кроме экрана
        # лота: его «⏳ читаю параметры» — сам кадр лота.
        loading = ("⏳" in plain.split("\n")[1][:3]
                   if "\n" in plain else plain.startswith("⏳"))
        if plain.startswith("⏳"):
            loading = True
        if screen_id and str(screen_id).startswith("lot:info:"):
            loading = False
        # Подтверждение с кнопками «Да/Нет» — transient в любом разделе.
        labels = [str(label) for row in (rows or []) for label, _d in row]
        confirm = len(rows or []) <= 3 and any(
            "Отмена" in label or label.startswith("⬅️ Нет")
            for label in labels)
        if fresh:
            self._nav_stack[chat_id] = []
            self._nav_transient.pop(chat_id, None)
            self._nav_current[chat_id] = self._nav_frame(
                chat_id, "menu:main", "menu:main", text, rows)
            return
        ctx = self._nav_ctx.get(chat_id)
        if ctx and ctx.get("kind") == "reset":
            self._nav_stack[chat_id] = []
            self._nav_transient.pop(chat_id, None)
            if getattr(self, "_lot_selection", None):
                self._lot_selection.pop(chat_id, None)
            self._nav_current[chat_id] = self._nav_frame(
                chat_id, "menu:main", "menu:main", text, rows)
            return
        if transient or loading or confirm or (
                ctx and ctx.get("kind") == "transient"):
            if self._nav_current.get(chat_id) is not None:
                self._nav_transient[chat_id] = (text, rows)
            return
        current = self._nav_current.get(chat_id)
        if ctx is None:
            # Фоновый рендер (прогресс скана, финал массовой операции,
            # результат из потока): стек не трогаем. Совпал с текущим
            # экраном — обновили снапшот и сняли transient; нет —
            # это результат поверх текущего, назад вернёт на него.
            if current is None:
                self._nav_current[chat_id] = self._nav_frame(
                    chat_id, screen_id or "menu:main",
                    screen_id or "menu:main", text, rows)
            elif screen_id and screen_id == current["route"] or \
                    self._nav_head(text) == current["head"]:
                current.update(text=text, rows=[list(r) for r in rows or []],
                               head=self._nav_head(text))
                self._nav_transient.pop(chat_id, None)
            else:
                self._nav_transient[chat_id] = (text, rows)
            return
        if ctx.get("kind") == "replay":
            ctx["head"] = self._nav_head(text)
            if current is not None:
                current.update(text=text,
                               rows=[list(r) for r in rows or []],
                               head=self._nav_head(text))
            return
        data = ctx.get("data") or ""
        kind = ctx.get("kind") or "nav"
        route = self._nav_route(screen_id or data)
        if kind == "same" and current is not None \
                and route != current["route"]:
            # Вход в список с пагинацией — навигация, а не листание:
            # листанием считается только тот же маршрут.
            kind = "nav"
        if kind in ("action", "same", "input"):
            if data == "lot:sel:cancel" and current is not None and \
                    self._nav_head(text) == current["head"]:
                # Отмена выбора на том же списке: кадры режима выбора
                # из стека убираем, иначе «Назад» вернёт в выбор.
                stack = self._nav_stack.get(chat_id) or []
                self._nav_stack[chat_id] = [
                    f for f in stack if not f.get("selecting")]
                current["selecting"] = False
                current.update(text=text,
                               rows=[list(r) for r in rows or []],
                               head=self._nav_head(text))
                self._nav_transient.pop(chat_id, None)
                return
            # Действие/пагинация/ввод: владелец остаётся текущим.
            # Исключение — возврат на экран из стека после удаления
            # или создания: тогда снимаем кадры до него.
            if kind != "same" and (kind == "input" or self._NAV_RETURN_RE.search(data)):
                stack = self._nav_stack.get(chat_id) or []
                for idx in range(len(stack) - 1, -1, -1):
                    if stack[idx]["route"] == route or \
                            stack[idx]["head"] == self._nav_head(text):
                        self._nav_current[chat_id] = stack[idx]
                        del stack[idx:]
                        current = self._nav_current[chat_id]
                        current.update(
                            text=text, rows=[list(r) for r in rows or []],
                            head=self._nav_head(text),
                            callback=screen_id or data)
                        self._nav_transient.pop(chat_id, None)
                        return
            if current is None:
                self._nav_current[chat_id] = self._nav_frame(
                    chat_id, route, screen_id or data, text, rows)
            else:
                # Ввод мог увести на новый экран (результаты поиска,
                # подтверждение создания правила): explicit screen_id
                # или другой заголовок при input — новый кадр.
                if kind == "input" and (
                        (screen_id and route != current["route"]) or
                        self._nav_head(text) != current["head"]):
                    self._nav_stack.setdefault(chat_id, []).append(current)
                    self._nav_current[chat_id] = self._nav_frame(
                        chat_id, route, screen_id or data, text, rows)
                else:
                    current.update(
                        text=text, rows=[list(r) for r in rows or []],
                        head=self._nav_head(text))
                    if kind == "same":
                        current["callback"] = data
            self._nav_transient.pop(chat_id, None)
            return
        # Навигация: новый кадр, прежний — в стек. Тот же маршрут
        # (обновить, старая кнопка раздела) — просто перерисовка.
        if current is not None and current["route"] == route:
            current.update(text=text, rows=[list(r) for r in rows or []],
                           head=self._nav_head(text),
                           callback=screen_id or data)
            self._nav_transient.pop(chat_id, None)
            return
        if current is not None:
            stack = self._nav_stack.setdefault(chat_id, [])
            if not stack or stack[-1] is not current:
                stack.append(current)
            del stack[:-30]
        self._nav_current[chat_id] = self._nav_frame(
            chat_id, route, screen_id or data, text, rows)
        self._nav_transient.pop(chat_id, None)

    def _nav_render_snapshot(self, call: Any, frame: dict) -> None:
        chat_id = call.message.chat.id
        self._panel_screen[chat_id] = frame["callback"]
        self._rendering_for[chat_id] = frame["callback"]
        # Снапшот рендерим напрямую, без записи в стек и без API:
        # назад мгновенный и ровно туда, откуда пришли.
        self._nav_ctx[chat_id] = {"kind": "replay", "data": frame["callback"]}
        try:
            self._show(chat_id, frame["text"], frame["rows"],
                       call.message.message_id,
                       screen_id=frame["callback"])
        finally:
            self._nav_ctx.pop(chat_id, None)

    def _nav_back(self, call: Any) -> None:
        """Кнопка «Назад»/«Отмена»: предыдущий кадр стека, точно и сразу."""
        chat_id = call.message.chat.id
        self._pending.pop(call.from_user.id, None)
        if not hasattr(self, "_nav_transient"):
            self._nav_transient = {}
            self._nav_ctx = {}
        current = self._nav_current.get(chat_id)
        if chat_id in self._nav_transient and current is not None:
            # Ввод/подтверждение/прогресс/результат: назад — владелец.
            self._nav_transient.pop(chat_id, None)
            self._nav_render_snapshot(call, current)
            return
        stack = self._nav_stack.get(chat_id) or []
        if not stack:
            self._nav_stack[chat_id] = []
            self._nav_transient.pop(chat_id, None)
            self._nav_current.pop(chat_id, None)
            if getattr(self, "_lot_selection", None):
                self._lot_selection.pop(chat_id, None)
            self.show_main_menu(chat_id, call.message.message_id)
            return
        target = stack.pop()
        # Вышли из режима выбора назад — выбор сбрасывается.
        if current is not None and current.get("selecting") \
                and not target.get("selecting"):
            if getattr(self, "_lot_selection", None):
                self._lot_selection.pop(chat_id, None)
        self._nav_current[chat_id] = target
        self._nav_transient.pop(chat_id, None)
        callback = target["callback"]
        if self._NAV_REPLAY_RE.search(str(callback)) \
                and not target.get("selecting"):
            # Дешёвый экран из кэша: перерисуем свежими данными, но
            # стек заморожен, а если рендер ушёл не туда — снапшот.
            self._panel_screen[chat_id] = callback
            self._rendering_for[chat_id] = callback
            ctx = {"kind": "replay", "data": callback}
            self._nav_ctx[chat_id] = ctx
            try:
                self._handle_callback(_FakeCall(call, callback))
            except Exception:  # noqa: BLE001
                logger.debug("Свежий рендер по Назад не удался",
                             exc_info=True)
                ctx["head"] = None
            finally:
                self._nav_ctx.pop(chat_id, None)
            if ctx.get("head") == target["head"]:
                return
            # Рендер не совпал с кадром: показываем точный снапшот.
            self._nav_current[chat_id] = target
        self._nav_render_snapshot(call, target)


    def _show(self, chat_id: int, text: str, rows: list[list[tuple[str, str]]] | None = None,
              message_id: int | None = None, fresh: bool = False,
              screen_id: str | None = None,
              transient: bool = False) -> None:
        """Показать экран панели.

        Обычные переходы редактируют текущее панельное сообщение.
        fresh=True (/menu, /start) — всегда НОВОЕ сообщение главного
        меню, чтобы панель не тонула в старом сообщении чата; новое
        становится текущим, стек навигации сбрасывается.
        Кнопки «⬅️ …» (кроме «В меню») ведут по стеку навигации.
        """
        notes = self._panel_notes.pop(chat_id, [])
        clean_text = text
        if notes:
            text = "\n".join(notes) + "\n\n" + text
        original_rows = rows
        if rows:
            rows = [[(label, "panel:back"
                       if str(label).startswith("⬅️")
                       and "В меню" not in str(label)
                       and "To menu" not in str(label)
                       and str(label).strip() != "⬅️"
                       else data)
                      for label, data in row] for row in rows]
        self._nav_record(chat_id, clean_text, original_rows,
                         screen_id, fresh=fresh, transient=transient)
        markup = self._keyboard(rows) if rows else None
        if fresh:
            sent = self.bot.send_message(chat_id, text, reply_markup=markup)
            sent_id = getattr(sent, "message_id", None)
            if sent_id is not None:
                self._panel_message[chat_id] = sent_id
            return
        target = message_id if message_id is not None \
            else self._panel_message.get(chat_id)
        if target is not None:
            try:
                self.bot.edit_message_text(text, chat_id, target,
                                           reply_markup=markup)
                self._panel_message[chat_id] = target
                return
            except Exception as exc:  # noqa: BLE001
                if "not modified" in str(exc).lower():
                    self._panel_message[chat_id] = target
                    return
                # Сообщение удалено/слишком старое — отправим новое ниже.
        sent = self.bot.send_message(chat_id, text, reply_markup=markup)
        sent_id = getattr(sent, "message_id", None)
        if sent_id is not None:
            self._panel_message[chat_id] = sent_id

    def _toast(self, chat_id: int, text: str) -> bool:
        """Всплывашка answer_callback_query вместо отдельного сообщения."""
        call_id = self._callback_toast.pop(chat_id, None)
        if call_id is None or self.bot is None:
            return False
        plain = re.sub(r"<[^>]+>", "", text).strip()
        try:
            self.bot.answer_callback_query(call_id, plain[:190])
            return True
        except Exception:  # noqa: BLE001
            return False

    def _note(self, chat_id: int, text: str) -> None:
        """Короткое подтверждение: всплывашка + строка сверху следующего экрана.

        Следующий _show (экран раздела) покажет заметку в том же панельном
        сообщении, отдельное сообщение не плодится.
        """
        self._toast(chat_id, text)
        self._panel_notes.setdefault(chat_id, []).append(text)

    def _screen(self, chat_id: int, text: str,
                rows: list[list[tuple[str, str]]] | None = None) -> None:
        """Самостоятельный экран панели (ошибка, результат, приглашение ввода).

        Редактирует панельное сообщение; кнопка внизу — «Отмена», если
        ждём ввод админа, иначе «В меню».
        """
        if rows is None:
            rows = [[("⬅️ Отмена", "panel:cancel")]] if self._pending \
                else [[("⬅️ Назад", "panel:back")]]
        self._show(chat_id, text, rows, transient=True)

    def _on_panel_screen(self, chat_id: int, *prefixes: str) -> bool:
        """Админ сейчас именно на одном из этих экранов и не ждёт ввода.

        Фоновые авто-edit-ы (прогресс скана/обновления, проверка
        подключения) обязаны проверять это перед перерисовкой: иначе они
        затирают чужой экран, на который админ уже ушёл.
        """
        if chat_id in self._pending:
            return False
        screen = self._panel_screen.get(chat_id, "")
        return any(screen == prefix or screen.startswith(prefix)
                   for prefix in prefixes)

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
    def _offers_mode_line(self) -> str:
        hidden = getattr(self.engine, "offers_hidden", None)
        if hidden is None:
            return "Предложения: режим ещё не прочитан с сайта"
        if hidden:
            return ("🙈 Предложения скрыты на сайте: вечный онлайн, "
                    "автовыдача/заказы и приветствие выключены, "
                    "команды продавца работают")
        return "👀 Предложения показываются на сайте: бот работает полностью"

    def status_text(self) -> str:
        stats = self.state.stats
        rules = self._delivery_rules()
        # Бесконечные правила (выдача без файла, $photo) в сумму склада
        # не входят: у них остаток ∞, а не число единиц в файле.
        stock_total = sum(self._stock(r).count() for r in rules
                          if not r.infinite and r.goods_file)
        infinite_total = sum(1 for r in rules if r.infinite)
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
            f"FunPay: {engine_line}\n{self._offers_mode_line()}\n\n"
            f"<b>Модули:</b>\n{modules}\n\n"
            f"<b>Статистика:</b> заказов {stats.get('orders', 0)}, "
            f"выдач {stats.get('deliveries', 0)}, сообщений {stats.get('messages', 0)}, "
            f"поднятий {stats.get('raises', 0)}\n"
            f"Правил автовыдачи: {len(rules)}, товара на складах: {stock_total}"
            + (f", бесконечных правил (∞): {infinite_total}"
               if infinite_total else "")
        )

    def main_menu_rows(self) -> list[list[tuple[str, str]]]:
        """Главное меню 1.8.0: каждая функция в своём разделе, без дублей.

        Нет отдельных «Модулей», «Шаблонов» и «Встроенных модулей»:
        тумблер и все настройки функции живут на её собственном экране.
        """
        lang = self.config.language
        return [
            [(tr(lang, "status"), "menu:status"),
             (tr(lang, "greeting"), "menu:greeting")],
            [(tr(lang, "answers"), "menu:answers"),
             (tr(lang, "delivery"), "menu:delivery")],
            [(tr(lang, "lots"), "menu:lots"), (tr(lang, "raise"), "menu:raise")],
            [(tr(lang, "orders"), "menu:orders"),
             (tr(lang, "chatsync"), "menu:chatsync")],
            [(tr(lang, "blacklist"), "menu:blacklist"),
             (tr(lang, "notify"), "menu:notify")],
            [(tr(lang, "funpay"), "menu:funpay"),
             (tr(lang, "users"), "menu:users")],
            [(tr(lang, "update"), "menu:update"),
             (tr(lang, "settings"), "menu:settings")],
            [("🏪 Donatov", "menu:donatov")],
        ]

    def show_status(self, chat_id: int,
                    message_id: int | None = None) -> None:
        """Статус и статистика одним экраном, edit текущего сообщения."""
        self._panel_screen[chat_id] = "menu:status"
        text = ("📊 <b>Статус и статистика</b>\n\n" + self.status_text()
                + "\n\n" + self._stats_text())
        self._show(chat_id, text,
                   [[("🔁 Обновить", "menu:status"),
                     ("📊 Полная статистика FunPay", "nat:stats")],
                    [self._trade_button()],
                    [("🕰 Старые заказы", "nat:old")],
                    [("⬅️ Назад", "menu:main")]], message_id)

    def show_main_menu(self, chat_id: int, message_id: int | None = None,
                       fresh: bool = False) -> None:
        self._panel_screen[chat_id] = "menu:main"
        self._show(chat_id, tr(self.config.language, "menu_title"),
                   self.main_menu_rows(), message_id, fresh=fresh,
                   screen_id="menu:main")

    def _dispatch_chat_sync_message(self, message: Any) -> bool:
        """Сообщение синк-группы нативному модулю (только админы)."""
        if self.chat_sync is None:
            return False
        user = getattr(message, "from_user", None)
        if user is None or getattr(user, "is_bot", False):
            return False
        if not self._is_admin(getattr(user, "id", None)):
            return False
        if not self.chat_sync.is_sync_message(message):
            return False
        return self.chat_sync.handle_telegram_message(message)

    def _dispatch_plugin_message(self, message: Any) -> bool:
        """Сообщение обработчикам плагинов Cardinal (только админы панели).

        В синк-группе плагина писать покупателям могут только админы
        SpaceFunPay, чужие сообщения плагину не отдаём.
        """
        if self.plugins is None:
            return False
        user = getattr(message, "from_user", None)
        if user is None or getattr(user, "is_bot", False):
            return False
        if not self._is_admin(getattr(user, "id", None)):
            return False
        compat = self.plugins.compat
        # /готово прямо в теме синк-группы: шаблон «Заказ выполнен»
        # покупателю, сама команда покупателю не уходит.
        text = str(getattr(message, "text", "") or "").strip()
        command_map = self.config.seller_command_map() \
            if self.config.module_enabled("seller_done_command") else {}
        if text.casefold() in command_map:
            ready, sync_chat_id, sync_obj = compat.sync_plugin_state()
            thread_id = getattr(message, "message_thread_id", None)
            threads = getattr(sync_obj, "threads", {}) or {}
            funpay_chat_id = next(
                (fp_id for fp_id, tid in threads.items()
                 if str(tid) == str(thread_id)), None)
            if ready and str(message.chat.id) == str(sync_chat_id) \
                    and funpay_chat_id is not None:
                template = command_map.get(text.casefold()) or ""
                if template:
                    try:
                        self.engine.handler.send_to_buyer(
                            int(funpay_chat_id), templates.render(template, {
                                "chat_id": funpay_chat_id,
                                "seller": self.engine.username,
                            }))
                    except Exception:
                        logger.exception(
                            "Шаблон «Заказ выполнен» из синк-темы не ушёл")
                return True
        # Ввод ответа покупателю после кнопки «Ответить» (состояние
        # SEND_FP_MESSAGE из compat-слоя) завершаем сами.
        if compat.telegram.check_state(message.chat.id, user.id,
                                       "send_fp_message"):
            state = compat.telegram.get_state(message.chat.id, user.id)
            compat.telegram.clear_state(message.chat.id, user.id, True)
            data = state.get("data") or {}
            try:
                self.engine.handler.send_to_buyer(
                    int(data.get("node_id")), message.text or "")
                self._note(message.chat.id, "✅ Отправлено покупателю в FunPay.")
                self.show_main_menu(message.chat.id)
            except Exception as exc:  # noqa: BLE001
                self._screen(message.chat.id,
                             f"❌ Не отправилось: {_esc(exc)}")
            return True
        return compat.dispatch_message(message)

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
                # /start — свежее сообщение главного меню, статус только
                # по кнопке «Статус и статистика».
                self.show_main_menu(message.chat.id, fresh=True)

        @bot.message_handler(commands=["menu"])
        def _menu(message: Any) -> None:
            if self._is_admin(message.from_user.id):
                # /menu — НОВОЕ сообщение панели, а не edit утонувшего.
                self.show_main_menu(message.chat.id, fresh=True)

        @bot.message_handler(commands=["status"])
        def _status(message: Any) -> None:
            if self._is_admin(message.from_user.id):
                self.show_status(message.chat.id)

        @bot.message_handler(commands=["cancel"])
        def _cancel(message: Any) -> None:
            if self._is_admin(message.from_user.id):
                self._pending.pop(message.from_user.id, None)
                self._note(message.chat.id, "Отменено.")
                self.show_main_menu(message.chat.id)

        @bot.message_handler(commands=["help"])
        def _help(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                return
            self._screen(
                message.chat.id,
                "🪐 <b>SpaceFunPay</b>\n"
                "/menu — панель управления (всё настраивается там)\n"
                "/status — состояние бота, /profile — баланс FunPay\n"
                "/ban ник, /unban ник, /black_list — чёрный список\n"
                "/logs — логи файлом, /sys — система, /about — о боте\n"
                "/watermark текст — подпись сообщений («-» убрать)\n"
                "/upload_chat_img, /upload_offer_img — загрузить картинку на FunPay\n"
                "/create_backup — бэкап, /check_updates — обновления\n"
                "/restart — перезапуск, /power_off — остановка\n"
                "/cancel — отменить текущий ввод\n\n"
                "На уведомление о сообщении покупателя можно ответить прямо "
                "кнопкой «Ответить покупателю» или reply на само уведомление — "
                "текст уйдёт покупателю в FunPay.")

        @bot.message_handler(commands=[
            "profile", "logs", "sys", "ban", "unban", "black_list",
            "watermark", "restart", "power_off", "about",
            "check_updates", "update", "upload_plugin", "golden_key",
            "upload_chat_img", "upload_offer_img", "del_logs",
            "create_backup", "get_backup", "upload_backup", "test_lot",
            "old_orders", "sras_info",
        ])
        def _extra_commands(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                return
            try:
                self._handle_command(message)
            except Exception:
                logger.exception("Ошибка команды %s", message.text)
                self._screen(message.chat.id, "❌ Ошибка, смотрите логи.")

        @bot.message_handler(content_types=["photo"])
        def _photo(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                return
            if self._dispatch_chat_sync_message(message):
                return
            if self._dispatch_plugin_message(message):
                return
            try:
                self._handle_photo(message)
            except Exception:
                logger.exception("Ошибка обработки фото")
                self._screen(message.chat.id, "❌ Не удалось обработать фото.")

        @bot.callback_query_handler(func=lambda call: True)
        def _callback(call: Any) -> None:
            if not self._is_admin(call.from_user.id):
                bot.answer_callback_query(call.id, "⛔ Нет доступа")
                return
            try:
                self._handle_callback(call)
            except Exception:
                logger.exception("Ошибка обработки кнопки %s", call.data)
                # Пользователь не должен остаться без экрана: ошибка
                # показывается в том же панельном сообщении с кнопкой назад.
                try:
                    message = getattr(call, "message", None)
                    chat_id = message.chat.id
                    self._show(chat_id,
                               "❌ <b>Ошибка</b>\n\nНе удалось открыть раздел, "
                               "подробности в логах (Настройки и система).",
                               [[("⬅️ Назад", "menu:main")]],
                               getattr(message, "message_id", None))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    bot.answer_callback_query(call.id, "Ошибка, смотрите логи")
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    bot.answer_callback_query(call.id)
                except Exception:
                    pass

        @bot.message_handler(content_types=[
            "forum_topic_created", "forum_topic_edited",
            "forum_topic_closed", "forum_topic_reopened"])
        def _topic_service(message: Any) -> None:
            # Служебные сообщения тем: по названию старой темы Cardinal
            # нативная синхронизация усыновляет её (ник + ID чата).
            self._dispatch_chat_sync_message(message)

        @bot.message_handler(content_types=["sticker"])
        def _sticker(message: Any) -> None:
            if self._is_admin(message.from_user.id):
                if not self._dispatch_chat_sync_message(message):
                    self._dispatch_plugin_message(message)

        @bot.message_handler(content_types=["document"])
        def _document(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                return
            if self._dispatch_chat_sync_message(message):
                return
            # Документ в синк-теме плагина — картинка покупателю, а не
            # файл для панели; плагин сам решает по своему фильтру.
            if self.plugins is not None and \
                    self.plugins.compat.has_message_handler_for(message) and \
                    message.from_user.id not in self._pending:
                if self._dispatch_plugin_message(message):
                    return
            try:
                self._handle_document(message)
            except Exception:
                logger.exception("Ошибка обработки документа")
                self._screen(message.chat.id, "❌ Не удалось обработать файл, смотрите логи.")

        @bot.message_handler(content_types=["text"])
        def _text(message: Any) -> None:
            if not self._is_admin(message.from_user.id):
                return
            # Нативная синхронизация чатов: команды группы и ответы в
            # темах. Панельный ввод в личке важнее, в группе его нет.
            if message.from_user.id not in self._pending and \
                    self._dispatch_chat_sync_message(message):
                return
            # Плагины Cardinal: команды в синк-группе, ввод токена бота
            # плагина (его состояние), ответы в темах. Если панель ждёт
            # свой ввод и плагин это сообщение не ждёт — ввод панели важнее.
            if self.plugins is not None:
                compat = self.plugins.compat
                plugin_waits = bool(compat.states.get(
                    (message.chat.id, message.from_user.id)))
                if plugin_waits or message.from_user.id not in self._pending:
                    if self._dispatch_plugin_message(message):
                        return
            if message.text.startswith("/"):
                return
            pending = self._pending.get(message.from_user.id)
            if pending:
                try:
                    self._handle_pending(message, pending)
                except Exception:
                    logger.exception("Ошибка ввода %s", pending.get("action"))
                    self._screen(message.chat.id, "❌ Что-то пошло не так, смотрите логи.")
                return
            # Reply на уведомление = ответ покупателю в FunPay.
            reply = getattr(message, "reply_to_message", None)
            if reply is not None:
                chat_id = self._funpay_chat_from_notification(reply)
                if chat_id is not None:
                    self._send_reply_to_buyer(message, chat_id)
                    return
            self.show_main_menu(message.chat.id)

    def _handle_command(self, message: Any) -> None:
        chat_id = message.chat.id
        user_id = message.from_user.id
        parts = (message.text or "").split(maxsplit=1)
        command = parts[0].lstrip("/").split("@")[0]
        arg = parts[1].strip() if len(parts) > 1 else ""
        if command == "profile":
            def _work() -> None:
                balance = self.engine.balance_text() or "не удалось получить"
                self._screen(
                    chat_id,
                    f"👤 <b>{_esc(self.engine.username or 'FunPay не подключён')}</b>\n"
                    f"💰 Баланс: {_esc(balance)}")
            threading.Thread(target=_work, daemon=True).start()
        elif command in ("old_orders", "sras_info"):
            native = getattr(self, "native", None)
            if native is None:
                self._screen(chat_id, "🧩 Встроенные модули недоступны.")
                return
            self._screen(chat_id, "⏳ Загружаю с FunPay…")

            def _work() -> None:
                text = native.old_orders_text() if command == "old_orders" \
                    else native.sras_text()
                self._screen(chat_id, text)
            threading.Thread(target=_work, daemon=True).start()
        elif command == "logs":
            self._callback_system("sys:logs_file", chat_id, None, user_id)
        elif command == "del_logs":
            log_dir = self.base_dir / "logs"
            removed = 0
            for path in log_dir.glob("*.log*"):
                if path.name == "spacefunpay.log":
                    continue
                path.unlink(missing_ok=True)
                removed += 1
            self._screen(chat_id, f"🧹 Удалено старых логов: {removed}")
        elif command == "sys":
            self._show_system(chat_id)
        elif command in ("ban", "unban"):
            if not arg:
                self._screen(chat_id, f"Использование: /{command} ник_покупателя")
                return
            if command == "ban":
                self.config.blacklist_add(arg)
                self._screen(chat_id, f"🚫 {_esc(arg)} добавлен в чёрный список.")
            else:
                self.config.blacklist_remove(arg)
                self._screen(chat_id, f"✅ {_esc(arg)} убран из чёрного списка.")
        elif command == "black_list":
            self._show_blacklist(chat_id)
        elif command == "watermark":
            self.config.data["watermark"] = "" if arg in ("", "-") else arg
            self.config.save()
            self._screen(
                chat_id, "✍️ Подпись: " + (_esc(arg) if arg and arg != "-" else "убрана"))
        elif command == "restart":
            self._show(chat_id, "🔄 Перезапустить SpaceFunPay?",
                       [[("🔄 Да, перезапустить", "sys:restart"),
                         ("⬅️ Нет", "menu:main")]])
        elif command == "power_off":
            self._show(chat_id,
                       "⏻ <b>Остановить SpaceFunPay?</b>\n\nБот перестанет работать "
                       "до ручного запуска на сервере (systemctl start spacefunpay).",
                       [[("⏻ Да, остановить", "sys:stop"),
                         ("⬅️ Нет", "menu:main")]])
        elif command == "about":
            self._callback_settings("set:about", chat_id, None, user_id)
        elif command in ("check_updates", "update"):
            self._callback_update("upd:check", chat_id, None, user_id)
        elif command == "upload_plugin":
            # Загрузка плагинов файлом из панели убрана: функции встроены.
            self.show_main_menu(chat_id)
        elif command == "golden_key":
            self._show_funpay(chat_id)
        elif command in ("upload_chat_img", "upload_offer_img"):
            image_type = "chat" if command == "upload_chat_img" else "offer"
            self._pending[user_id] = {"action": "upload_image",
                                      "data": {"type": image_type}}
            self._screen(
                chat_id,
                f"Пришлите фото — загружу на FunPay ({image_type}) и верну ID "
                "для вставки $photo=ID в тексты. /cancel — отмена.")
        elif command in ("create_backup", "get_backup"):
            self._callback_settings("set:backup_get", chat_id, None, user_id)
        elif command == "upload_backup":
            self._callback_settings("set:backup_put", chat_id, None, user_id)
        elif command == "test_lot":
            self._show_delivery(chat_id)

    def _photo_uploaded(self, chat_id: int, image_id: Any,
                        data: dict, payload: bytes | None = None) -> None:
        """Фото загружено на FunPay: номер photo<id>, реестр, привязка.

        Локальная копия файла хранится в storage/delivery_photos/ —
        по ней фото можно посмотреть в панели по номеру.
        """
        number = self._register_photo(image_id, payload)
        rule_index = data.get("rule_index")
        bound = ""
        if rule_index is not None:
            rules = self._delivery_rules()
            if 0 <= int(rule_index) < len(rules):
                rules[int(rule_index)].photo_id = int(image_id)
                self._save_delivery_rules(rules)
                bound = (f"\nПривязано к правилу "
                         f"«{_esc(rules[int(rule_index)].name)}»: при "
                         "автовыдаче фото уйдёт покупателю в чат.")
        self._screen(
            chat_id,
            f"📷 Фото загружено на FunPay, присвоен номер "
            f"<code>{number}</code>.{bound}\n"
            f"Номер можно указать в правиле автовыдачи "
            f"(«📷 Фото») или вставить в текст: "
            f"<code>$photo={_esc(image_id)}</code>")
        if rule_index is not None:
            self._show_rule_photo(chat_id, int(rule_index))
        elif data.get("register"):
            self._show_delivery_photos(chat_id)

    def _handle_photo(self, message: Any) -> None:
        chat_id = message.chat.id
        user_id = message.from_user.id
        pending = self._pending.get(user_id) or {}
        action = pending.get("action")
        photos = getattr(message, "photo", None) or []
        if not photos:
            return
        file_id = photos[-1].file_id
        if action == "reply_buyer":
            funpay_chat_id = (pending.get("data") or {}).get("chat_id")
            self._pending.pop(user_id, None)
            def _send() -> None:
                try:
                    payload = self._download_file_id(file_id)
                    image_id = self.engine.upload_image(payload, "chat")
                    self.engine.send_image_to_buyer(funpay_chat_id, image_id)
                    self._screen(chat_id, "✅ Фото отправлено покупателю в FunPay.")
                except Exception as exc:
                    self._screen(chat_id, f"❌ Фото не отправилось: {_esc(exc)}")
            threading.Thread(target=_send, daemon=True).start()
        elif action == "upload_image":
            data = pending.get("data") or {}
            image_type = data.get("type", "chat")
            self._pending.pop(user_id, None)
            def _upload() -> None:
                try:
                    payload = self._download_file_id(file_id)
                    image_id = self.engine.upload_image(payload, image_type)
                    self._photo_uploaded(chat_id, image_id, data, payload)
                except Exception as exc:
                    self._screen(chat_id, f"❌ Загрузка не удалась: {_esc(exc)}")
            threading.Thread(target=_upload, daemon=True).start()
        else:
            self._screen(
                chat_id,
                "Фото получено, но непонятно, что с ним делать. Чтобы отправить "
                "покупателю — нажмите «Ответить» под уведомлением и пришлите фото; "
                "чтобы получить ID картинки — /upload_chat_img.")

    def _download_file_id(self, file_id: str) -> bytes:
        info = self.bot.get_file(file_id)
        return self.bot.download_file(info.file_path)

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
            self.self._screen(message.chat.id, "✅ Отправлено покупателю в FunPay.")
        except Exception as exc:
            self.self._screen(message.chat.id, f"❌ Не отправилось: {_esc(exc)}")

    # ------------------------------------------------------------------- мастер
    def _wizard_start(self, chat_id: int, user_id: int) -> None:
        self._pending[user_id] = {"action": "wizard_golden", "data": {}}
        self._screen(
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
        self._show(chat_id, "⏳ Проверяю подключение к FunPay…",
                   [[("⬅️ В меню", "menu:main")]])

        def _work() -> None:
            ok, message, _account = test_connection(self.config)
            if not ok:
                self._screen(
                    chat_id,
                    f"❌ {_esc(message)}\n\nНажмите /start и попробуйте ещё раз "
                    "с другим golden_key.")
                return
            started, start_message = self.engine.start()
            if not started:
                self._screen(chat_id, f"❌ {_esc(start_message)}")
                return
            self._note(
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
        # Контекст нажатия для навигации: классификация callback
        # определяет, вырастет ли стек, останется владелец или
        # покажется transient. Вложенные вызовы (модуль → экран
        # функции, перерисовка по Назад) контекст не перезатирают.
        chat_id = call.message.chat.id
        if not hasattr(self, "_nav_ctx"):
            self._nav_ctx = {}
            self._nav_transient = {}
        if chat_id in self._nav_ctx:
            self._handle_callback_inner(call)
            return
        data = call.data or ""
        self._nav_ctx[chat_id] = {"kind": self._nav_kind(data),
                                  "data": data}
        try:
            self._handle_callback_inner(call)
        finally:
            self._nav_ctx.pop(chat_id, None)

    def _handle_callback_inner(self, call: Any) -> None:
        data = call.data or ""
        # Кнопки нативной синхронизации в группе (подтверждения,
        # заготовки) — не панельное сообщение, обрабатывает модуль.
        if data.startswith("sync:") and self.chat_sync is not None:
            self.chat_sync.handle_callback(call)
            return
        chat_id = call.message.chat.id
        message_id = call.message.message_id
        user_id = call.from_user.id
        # Всплывашка для коротких подтверждений этого нажатия.
        self._callback_toast[chat_id] = getattr(call, "id", None)
        # Кнопки под уведомлениями — не панель: уведомление не трогаем,
        # приглашение/история/подтверждение живут в панельном сообщении.
        if not data.startswith(("reply:", "replytpl:", "replyhist:",
                                "sendtpl:", "refund:")):
            self._panel_message[chat_id] = message_id
            self._panel_screen[chat_id] = data
            self._rendering_for[chat_id] = data
        if data in ("panel:back", "panel:cancel"):
            self._nav_back(call)
            return

        # Плагины Cardinal: свои callback-и (настройки плагина, кнопки в
        # синк-группе) маршрутизируются в их обработчики.
        if self.plugins is not None:
            compat = self.plugins.compat
            if data.startswith("edit_plugin:"):
                # Страниц настроек плагинов в панели больше нет.
                self.show_main_menu(chat_id, message_id)
                return
            if data.startswith("send_fp_message:"):
                # Метод мог подменить плагин (Chat Sync блокирует ответ
                # кнопкой внутри синк-темы) — вызываем именно его.
                compat.telegram.act_send_funpay_message(call)
                return
            if compat.dispatch_callback(call):
                return

        if data.startswith("reply:"):
            funpay_chat_id = self._reply_tokens.get(data.split(":", 1)[1])
            if funpay_chat_id is None:
                self._toast(chat_id, "Это уведомление устарело, ответить уже нельзя.")
                return
            self._pending[user_id] = {"action": "reply_buyer",
                                      "data": {"chat_id": funpay_chat_id}}
            self._screen(chat_id, "✉️ Напишите текст — отправлю покупателю в FunPay. /cancel — отмена.")
            return

        if data.startswith(("replytpl:", "sendtpl:")):
            # «Заготовки ответов» убраны: старые кнопки ведут в Автоответы.
            self._show_answers(chat_id)
            return

        if data.startswith("replyhist:"):
            token = data.split(":", 1)[1]
            funpay_chat_id = self._reply_tokens.get(token)
            if funpay_chat_id is None:
                self._toast(chat_id, "Это уведомление устарело.")
                return
            def _hist() -> None:
                try:
                    messages = self.engine.chat_history(funpay_chat_id)
                except Exception as exc:
                    self._screen(chat_id, f"❌ История недоступна: {_esc(exc)}")
                    return
                if not messages:
                    self._screen(chat_id, "🕘 История чата пуста или недоступна.")
                    return
                lines = []
                for msg in messages:
                    author = getattr(msg, "author", "") or getattr(msg, "chat_name", "") or "?"
                    text = getattr(msg, "text", "") or "[изображение]"
                    lines.append(f"<b>{_esc(author)}</b>: {_esc(text)}")
                self._screen(chat_id, "🕘 <b>Последние сообщения чата</b>\n\n"
                                      + "\n".join(lines))
            threading.Thread(target=_hist, daemon=True).start()
            return

        if data.startswith("refund:"):
            order_id = data.split(":", 1)[1]
            if order_id.endswith(":yes"):
                real_id = order_id[:-4]
                def _refund() -> None:
                    try:
                        self.engine.refund(real_id)
                        self._screen(
                            chat_id, f"💸 Деньги по заказу #{_esc(real_id)} возвращены покупателю.")
                    except Exception as exc:
                        self._screen(chat_id, f"❌ Возврат не удался: {_esc(exc)}")
                threading.Thread(target=_refund, daemon=True).start()
            else:
                self._show(
                    chat_id,
                    f"💸 Вернуть деньги покупателю по заказу <b>#{_esc(order_id)}</b>?\n\n"
                    "Действие необратимо.",
                    [[("💸 Да, вернуть", f"refund:{order_id}:yes"),
                      ("⬅️ Нет", "menu:main")]])
            return

        if data == "wizard:ua_default":
            self.config.section("funpay")["user_agent"] = DEFAULT_USER_AGENT
            self.config.save()
            self._pending.pop(user_id, None)
            self._wizard_finish(chat_id)
            return
        if data == "wizard:cancel":
            self._pending.pop(user_id, None)
            self._screen(chat_id, "Настройка отменена. /start — начать заново.")
            return

        if data == "menu:main":
            self.show_main_menu(chat_id, message_id)
        elif data in ("menu:status", "menu:stats"):
            self.show_status(chat_id, message_id)
        elif data == "menu:greeting":
            self._show_greeting(chat_id, message_id)
        elif data == "menu:orders":
            self._show_orders(chat_id, message_id)
        elif data == "menu:demping":
            # Отдельного раздела демпинга больше нет (1.9.36): старая
            # кнопка из сообщения прошлой версии ведёт в объединённый
            # раздел «Мои лоты и демпинг».
            self._show_lots(chat_id, message_id)
        elif data == "menu:donatov":
            self._show_donatov(chat_id, message_id)
        elif data.startswith("don:"):
            self._callback_donatov(data, chat_id, message_id, user_id)
        elif data in ("menu:modules", "menu:templates", "menu:native"):
            # Старые кнопки из сообщения прошлой версии: разделов-дублей
            # больше нет, ведём в главное меню новой структуры.
            self.show_main_menu(chat_id, message_id)
        elif data.startswith("mod:"):
            name = data.split(":", 1)[1]
            if name in MODULE_TITLES:  # always_online сюда не входит
                self.config.set_module(name, not self.config.module_enabled(name))
                self._toast(chat_id, "✅ Включено" if self.config.module_enabled(name)
                            else "⬜ Выключено")
            # Возврат на экран самой функции, а не в общий список модулей.
            owner = {
                "greeting": "menu:greeting",
                "auto_delivery": "menu:delivery",
                "multi_delivery": "menu:delivery",
                "restore_lots": "menu:delivery",
                "deactivate_empty": "menu:delivery",
                "thank_you": "del:thankyou",
                "low_stock": "menu:delivery",
                "auto_response": "ans:rules",
                "ai_chat_assistant": "menu:answers",
                "seller_done_command": "ans:commands",
                "auto_raise": "menu:raise",
                "always_online": "menu:funpay",
                "after_payment_message": "ord:after_payment",
                "tg_username_message": "ord:tg_username",
                "order_confirm_reply": "ord:confirm_reply",
                "review_reply": "ord:review_reply",
                "blacklist": "menu:blacklist",
            }.get(name, "menu:main")
            self._handle_callback(_FakeCall(call, owner))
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
            # Раздела «Плагины» больше нет: Chat Sync и остальные бывшие
            # плагины — встроенные функции. Старая кнопка ведёт в меню.
            self.show_main_menu(chat_id, message_id)
        elif data == "menu:chatsync":
            self._show_chat_sync(chat_id, message_id)
        elif data.startswith("csync:"):
            self._callback_chat_sync(data, chat_id, message_id, user_id)
        elif data.startswith("nat:"):
            self._callback_native(data, chat_id, message_id, user_id)
        elif data.startswith("tpl:"):
            self._callback_templates(data, chat_id, message_id, user_id)
        elif data == "menu:users":
            self._show_users(chat_id, message_id, user_id)
        elif data.startswith("usr:"):
            self._callback_users(data, chat_id, message_id, user_id)
        elif data == "menu:blacklist":
            self._show_blacklist(chat_id, message_id)
        elif data.startswith("blk:"):
            self._callback_blacklist(data, chat_id, message_id, user_id)
        elif data.startswith("ord:"):
            self._callback_orders(data, chat_id, message_id, user_id)
        elif data == "menu:settings":
            self._show_settings(chat_id, message_id)
        elif data.startswith("set:"):
            self._callback_settings(data, chat_id, message_id, user_id)
        elif data == "menu:system":
            # Старый раздел объединён с настройками.
            self._show_settings(chat_id, message_id)
        elif data.startswith("sys:"):
            self._callback_system(data, chat_id, message_id, user_id)
        elif data.startswith("plg:"):
            # Старые callback раздела плагинов не падают и ведут в меню.
            self.show_main_menu(chat_id, message_id)
        elif data == "menu:lots":
            self._show_lots(chat_id, message_id)
        elif data.startswith("lot:"):
            self._callback_lots(data, chat_id, message_id, user_id)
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
    def _trade_button(self) -> tuple[str, str]:
        hidden = getattr(self.engine, "offers_hidden", None)
        if hidden:
            return ("🛒 Торговля: скрыты — показывать", "funpay:trade:show")
        if hidden is False:
            return ("🛒 Торговля: показываются — скрыть", "funpay:trade:hide")
        return ("🛒 Торговля: режим не прочитан", "funpay:trade:hide")

    def _show_trade_confirm(self, chat_id: int, hide: bool) -> None:
        text = (
            "🛒 <b>Торговля на FunPay</b>\n\n"
            + ("Скрыть все твои предложения на FunPay?\n"
               "Покупатели их не увидят. Бот перейдёт в тихий режим: "
               "вечный онлайн, автовыдача и приветствие выключатся, "
               "команды продавца продолжат работать."
               if hide else
               "Показывать твои предложения на FunPay?\n"
               "Покупатели снова их увидят, бот заработает полностью.")
        )
        self._show(chat_id, text,
                   [[("✅ Да, " + ("скрыть" if hide else "показывать"),
                      "funpay:trade_go:" + ("hide" if hide else "show"))],
                    [("⬅️ Отмена", "menu:funpay")]])

    def _show_funpay(self, chat_id: int, message_id: int | None = None) -> None:
        funpay = self.config.section("funpay")
        golden = "задан" if self.config.golden_key else "не задан"
        proxy = self.config.proxy
        text = (
            "🔑 <b>FunPay</b>\n\n"
            f"Состояние: {'🟢 подключён как ' + _esc(self.engine.username) if self.engine.running else '🔴 не подключён'}\n"
            f"golden_key: {golden}\n"
            f"user-agent: {_esc((self.config.user_agent or 'не задан')[:60])}\n"
            f"прокси: {_esc(proxy['https'] if proxy else 'нет')}\n"
            f"Локаль FunPay: {self.config.locale}\n"
            f"Задержка запросов: {self.config.requests_delay:g} сек\n"
            "Вечный онлайн: "
            + ("🙈 выключен режимом торговли (предложения скрыты)"
               if getattr(self.engine, "offers_hidden", None)
               else "✅ включён всегда, пока бот активен") + "\n"
            f"{self._offers_mode_line()}\n"
            "Торговлю можно переключать прямо здесь кнопкой ниже — "
            "бот сам меняет настройку на FunPay."
        )
        rows = [
            [self._trade_button()],
            [("🔑 Сменить golden_key", "funpay:golden")],
            [("🌐 Сменить user-agent", "funpay:ua"),
             ("🧦 Прокси FunPay", "set:proxies")],
            [("🌍 Локаль FunPay", "set:locale")],
            [("⏱ Задержка запросов", "set:req_delay"),
             ("⭐ Ограничения SRAS", "nat:sras")],
            [("🔌 Проверить подключение", "funpay:test"),
             ("♻️ Переподключиться", "funpay:restart")],
            [("⬅️ Назад", "menu:main")],
        ]
        self._show(chat_id, text, rows, message_id)

    def _callback_funpay(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        action = data.split(":", 1)[1]
        if action == "golden":
            self._pending[user_id] = {"action": "set_golden", "data": {}}
            self._screen(chat_id, "Пришлите новый golden_key. /cancel — отмена.")
        elif action == "ua":
            self._pending[user_id] = {"action": "set_ua", "data": {}}
            self._screen(chat_id, "Пришлите новый user-agent. /cancel — отмена.")
        elif action == "proxy":
            self._pending[user_id] = {"action": "set_proxy", "data": {}}
            self._screen(
                chat_id,
                "Пришлите прокси для FunPay в виде "
                "<code>http://логин:пароль@хост:порт</code> или "
                "<code>socks5://хост:порт</code>.\n"
                "Чтобы выключить прокси, пришлите слово <b>выкл</b>. /cancel — отмена.")
        elif action.startswith("trade:"):
            self._show_trade_confirm(chat_id, action == "trade:hide")
        elif action.startswith("trade_go:"):
            hide = action == "trade_go:hide"
            self._show(chat_id, "⏳ Переключаю торговлю на FunPay…",
                       [[("⬅️ Назад", "menu:funpay")]])

            def _work_trade() -> None:
                ok, message = self.engine.set_offers_hidden(hide)
                self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
                if self._on_panel_screen(chat_id, "menu:funpay", "funpay:"):
                    self._show_funpay(chat_id)

            threading.Thread(target=_work_trade, daemon=True).start()
        elif action in ("test", "restart"):
            self._show(chat_id, "⏳ Проверяю подключение к FunPay…",
                       [[("⬅️ Назад", "menu:funpay")]])

            def _work() -> None:
                if action == "restart":
                    ok, message = self.engine.restart()
                else:
                    ok, message, _ = test_connection(self.config)
                self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
                # Админ мог уйти в другой раздел, пока шла проверка, —
                # не затираем его экран результатом.
                if self._on_panel_screen(chat_id, "menu:funpay", "funpay:"):
                    self._show_funpay(chat_id)

            threading.Thread(target=_work, daemon=True).start()

    # --- автовыдача ---------------------------------------------------------------
    def _show_delivery(self, chat_id: int, message_id: int | None = None,
                       page: int = 0) -> None:
        rules = self._delivery_rules()
        page_rules, page, total = paginate(list(enumerate(rules)), page)
        rows: list[list[tuple[str, str]]] = []
        for index, rule in page_rules:
            mark = "✅" if rule.enabled else "⬜"
            stock = "∞" if rule.infinite else str(self._stock(rule).count())
            rows.append([(f"{mark} {clip_label(rule.name, 44)} — на складе {stock}",
                          f"del:rule:{index}")])
        nav = page_nav_row("del:page", page, total)
        if nav:
            rows.append(nav)
        rows.append([("➕ Правило по моему лоту", "del:add_lot")])
        rows.append([("➕ Правило вручную", "del:add_manual"),
                     ("📷 Фото", "del:photos")])
        section = self.config.section("delivery")
        enabled = self.config.module_enabled("auto_delivery")
        rows.append([(f"{'✅' if enabled else '⬜'} Автовыдача",
                      "mod:auto_delivery"),
                     ("✏️ Текст при пустом складе", "del:outofstock")])
        rows.append([(f"⏳ Задержка выдачи: {section.get('delay_seconds', 0)} сек",
                      "set:delivery_delay"),
                     (f"📉 Порог остатка: {section.get('low_stock_threshold', 3)}",
                      "set:low_stock")])
        rows.append([(f"{'✅' if self.config.module_enabled('multi_delivery') else '⬜'} "
                      "Мультивыдача", "mod:multi_delivery"),
                     (f"{'✅' if self.config.module_enabled('restore_lots') else '⬜'} "
                      "Восстановление лотов", "mod:restore_lots")])
        rows.append([(f"{'✅' if self.config.module_enabled('deactivate_empty') else '⬜'} "
                      "Деактивация пустого", "mod:deactivate_empty"),
                     (f"{'✅' if self.config.module_enabled('low_stock') else '⬜'} "
                      "Предупреждение об остатке", "mod:low_stock")])
        rows.append([(f"{'✅' if self.config.module_enabled('thank_you') else '⬜'} "
                      "Благодарность после выдачи", "del:thankyou"),
                     ("🧪 Тест автовыдачи", "del:test_info")])
        rows.append([("⬅️ В меню", "menu:main")])
        text = ("🚀 <b>Автовыдача</b>\n\n"
                f"Состояние: {'✅ включена' if enabled else '⬜ выключена'}. "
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
        def _flag(value, global_name):
            effective = value if value is not None else self.config.module_enabled(global_name)
            return "✅" if effective else "⬜"
        photo_label = (f"photo{rule.photo_id}" if rule.photo_id
                       else "не привязано")
        # Полное название целиком: у импортированных правил name мог
        # быть обрезан при импорте, а description_exact хранит целиком.
        full_title = rule.name
        exact = (rule.description_exact or "").strip()
        if exact and exact.startswith(rule.name) and len(exact) > len(rule.name):
            full_title = exact
        text = (
            f"🚀 <b>Правило автовыдачи</b>\n\n"
            f"🏷 {_esc(full_title)}\n\n"
            f"{'✅ Состояние: включено' if rule.enabled else '⬜ Состояние: выключено'}\n"
            f"📦 На складе: {'∞ (без файла)' if rule.infinite else str(self._stock(rule).count()) + ' ед.'}\n"
            f"📷 Фото: {photo_label}\n\n"
            f"📂 Подкатегория: {rule.subcategory_id or 'любая'}\n"
            f"🔎 Название лота содержит: {_esc(rule.description_contains or rule.description_exact or '—')}\n\n"
            f"⏳ Задержка выдачи: {rule.delay_seconds if rule.delay_seconds is not None else 'общая'} сек\n"
            f"📉 Порог низкого остатка: {rule.low_stock_threshold if rule.low_stock_threshold is not None else 'общий'}\n\n"
            "<b>Шаблон сообщения:</b>\n" + (
                f"<code>{_esc(rule.template)}</code>" if rule.template.strip()
                else "<i>пусто — только картинка</i>"
                if rule.photo_id else "<i>пусто</i>")
        )
        rows = [
            [("➕ Добавить товар", f"del:goods:{index}"),
             ("📄 Товар файлом", f"del:goods_file:{index}")],
            [("⬇️ Выгрузить склад", f"del:export:{index}"),
             ("🔎 Поиск по складу", f"del:search:{index}")],
            [("✏️ Шаблон", f"del:template:{index}"),
             ("🏷 Переименовать", f"del:rename:{index}")],
            [(f"📷 Фото: {photo_label}", f"del:photo:{index}")] + (
                [("👁 Посмотреть", f"del:photo_view:{rule.photo_id}")]
                if rule.photo_id else []),
            [(f"{_flag(rule.multi_delivery, 'multi_delivery')} Мультивыдача", f"del:multi:{index}"),
             (f"{'✅' if rule.infinite else '⬜'} Без файла (∞)", f"del:infinite:{index}")],
            [(f"{_flag(rule.auto_restore, 'restore_lots')} Восстановление лота", f"del:restore:{index}"),
             (f"{_flag(rule.auto_deactivate, 'deactivate_empty')} Деактивация пустого", f"del:deact:{index}")],
            [("⏳ Задержка", f"del:delay:{index}"),
             ("📉 Порог остатка", f"del:lowstock:{index}")],
            [("🧪 Тестовая выдача", f"del:test:{index}")],
            [("⬜ Выключить" if rule.enabled else "✅ Включить", f"del:toggle:{index}"),
             ("🗑 Удалить правило", f"del:delete:{index}")],
            [("⬅️ К списку", "menu:delivery")],
        ]
        self._show(chat_id, text, rows, message_id,
                   screen_id=f"del:rule:{index}")

    # --- фото автовыдачи ------------------------------------------------------
    def _uploaded_photos(self) -> list[dict]:
        photos = self.config.data.get("uploaded_photos") or []
        return [ph for ph in photos if isinstance(ph, dict)
                and str(ph.get("id") or "").isdigit()]

    def _photo_dir(self) -> Path:
        return self.base_dir / "storage" / "delivery_photos"

    @staticmethod
    def _photo_ext(payload: bytes) -> str:
        if payload.startswith(b"\x89PNG"):
            return "png"
        if payload.startswith(b"\xff\xd8"):
            return "jpg"
        if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
            return "webp"
        if payload.startswith((b"GIF87a", b"GIF89a")):
            return "gif"
        return "jpg"

    def _save_photo_copy(self, photo_id: int,
                         payload: bytes) -> str | None:
        """Локальная копия фото для превью; возвращает имя файла."""
        try:
            folder = self._photo_dir()
            folder.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(folder, 0o700)
            except OSError:
                pass
            name = f"{photo_id}.{self._photo_ext(payload)}"
            path = folder / name
            path.write_bytes(payload)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return name
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось сохранить копию фото %s", photo_id)
            return None

    def _register_photo(self, image_id: Any,
                        payload: bytes | None = None) -> str:
        """Запомнить загруженное фото; возвращает номер вида photo123."""
        photo_id = int(image_id)
        filename = self._save_photo_copy(photo_id, payload) if payload else None
        with self.config._lock:
            photos = self._uploaded_photos()
            entry = next((ph for ph in photos
                          if int(ph["id"]) == photo_id), None)
            if entry is None:
                entry = {"id": photo_id, "at": int(time.time())}
                photos.append(entry)
            if filename:
                entry["file"] = filename
            self.config.data["uploaded_photos"] = photos
            self.config.save()
        return f"photo{photo_id}"

    def _photo_preview_path(self, photo_id: Any) -> Path | None:
        """Локальная копия фото для превью, если она есть."""
        try:
            pid = int(photo_id)
        except (TypeError, ValueError):
            return None
        folder = self._photo_dir()
        for ph in self._uploaded_photos():
            if int(ph["id"]) == pid and ph.get("file"):
                path = folder / Path(str(ph["file"])).name
                if path.is_file():
                    return path
        for ext in ("png", "jpg", "jpeg", "webp", "gif"):
            path = folder / f"{pid}.{ext}"
            if path.is_file():
                return path
        return None

    def _all_delivery_photos(self) -> list[dict]:
        """Все фото автовыдачи: загруженные + привязанные к правилам."""
        merged: dict[int, dict] = {}
        for ph in self._uploaded_photos():
            merged[int(ph["id"])] = {"id": int(ph["id"]),
                                     "registered": True}
        for rule in self._delivery_rules():
            ids = []
            if rule.photo_id:
                ids.append(int(rule.photo_id))
            ids += [int(m) for m in
                    re.findall(r"\$photo=(\d+)", rule.template or "")]
            for pid in ids:
                merged.setdefault(pid, {"id": pid, "registered": False})
        return [merged[pid] for pid in sorted(merged)]

    def _send_photo_preview(self, chat_id: int, photo_id: Any) -> None:
        """Прислать само фото отдельным сообщением с подписью номера.

        Панельное сообщение не трогается. Без локальной копии (старое
        фото) — честный текст отдельным сообщением.
        """
        pid = int(photo_id)
        path = self._photo_preview_path(pid)
        if path is None:
            self.bot.send_message(
                chat_id,
                f"📷 <code>photo{pid}</code>\n\n"
                "Превью нет: это фото загружено раньше, локальной копии "
                "у бота не осталось — есть только номер на FunPay. "
                "Загрузи фото заново через «📷 Фото» в автовыдаче, и "
                "дальше его можно будет смотреть по номеру.")
            return
        try:
            buffer = io.BytesIO(path.read_bytes())
            buffer.name = path.name
            self.bot.send_photo(
                chat_id, buffer,
                caption=f"📷 <code>photo{pid}</code> — фото автовыдачи")
        except Exception as exc:  # noqa: BLE001
            self.bot.send_message(
                chat_id,
                f"❌ Не удалось прислать превью photo{pid}: {_esc(exc)}")

    def _show_delivery_photos(self, chat_id: int,
                              message_id: int | None = None,
                              page: int = 0) -> None:
        photos = self._all_delivery_photos()
        page_photos, page, total = paginate(photos, page)
        lines = ["📷 <b>Фото автовыдачи</b>", "",
                 "Отправь фото боту — он загрузит его на FunPay и "
                 "присвоит номер вида photo1234567890. Номер можно "
                 "привязать к правилу автовыдачи: при выдаче фото "
                 "сразу уйдёт покупателю в чат.", "",
                 "Нажми «👁» у номера, чтобы посмотреть само фото.", ""]
        rows = [[("➕ Загрузить фото", "del:photo_upload")]]
        if photos:
            lines.append(f"Фото автовыдачи ({len(photos)}):")
            for ph in page_photos:
                has_preview = self._photo_preview_path(ph["id"]) is not None
                lines.append(
                    f"📷 photo{ph['id']}"
                    + ("" if has_preview else " — превью нет (старое фото)"))
                row = [(f"👁 photo{ph['id']}",
                        f"del:photo_view:{ph['id']}")]
                if ph["registered"]:
                    row.append((f"🗑 photo{ph['id']}",
                                f"del:photo_del:{ph['id']}"))
                rows.append(row)
            nav = page_nav_row("del:photos", page, total)
            if nav:
                rows.append(nav)
        else:
            lines.append("Загруженных фото пока нет.")
        rows.append([("⬅️ Назад", "menu:delivery")])
        self._show(chat_id, "\n".join(lines), rows, message_id)

    def _show_rule_photo(self, chat_id: int, index: int,
                         message_id: int | None = None) -> None:
        rules = self._delivery_rules()
        if not (0 <= index < len(rules)):
            self._show_delivery(chat_id, message_id)
            return
        rule = rules[index]
        photos = self._uploaded_photos()
        lines = ["📷 <b>Фото правила</b>", "",
                 f"🏷 {_esc(rule.description_exact or rule.name)}",
                 f"Сейчас: {('photo' + str(rule.photo_id)) if rule.photo_id else 'не привязано'}",
                 "",
                 "При автовыдаче фото сразу отправится покупателю "
                 "в чат. Выбери из загруженных, укажи номер "
                 "(photo123… или просто число) или загрузи новое.", ""]
        rows = [[("➕ Загрузить фото", f"del:photo_upload_rule:{index}")],
                [("✏️ Указать номер", f"del:photo_number:{index}")]]
        if rule.photo_id:
            rows.append([(f"👁 Посмотреть photo{rule.photo_id}",
                          f"del:photo_view:{rule.photo_id}")])
        for ph in photos:
            mark = "✅ " if int(ph["id"]) == rule.photo_id else ""
            rows.append([(f"{mark}📷 photo{ph['id']}",
                          f"del:photo_pick:{index}:{ph['id']}"),
                         ("👁", f"del:photo_view:{ph['id']}")])
        if rule.photo_id:
            rows.append([("⬜ Отвязать фото", f"del:photo_clear:{index}")])
        rows.append([("⬅️ Назад", f"del:rule:{index}")])
        self._show(chat_id, "\n".join(lines), rows, message_id)

    def _callback_delivery(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        parts = data.split(":")
        action = parts[1]
        rules = self._delivery_rules()

        if action == "add_lot":
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            if not self.engine.running and not self.engine.cached_lots():
                self._screen(
                    chat_id, "Сначала подключите FunPay: /menu → 🔑 FunPay.")
                return
            self._show(chat_id, "⏳ Загружаю ваши лоты…")

            def _work() -> None:
                try:
                    # Кэш скана (включая деактивированные 🔴) + профиль.
                    lots = self.engine.my_lots_for_picker()
                except Exception as exc:
                    self._screen(chat_id, f"❌ Не удалось получить лоты: {_esc(exc)}")
                    return
                if not lots:
                    self._screen(
                        chat_id,
                        "Лотов пока не нашлось. Откройте /menu → 🏷 Мои лоты и демпинг — "
                        "бот просканирует все игры (деактивированные лоты в "
                        "профиле FunPay не видны), затем вернитесь сюда.")
                    return
                self._lots_cache[user_id] = lots
                page_items, page_now, total = paginate(lots, page)
                offset = page_now * 8
                rows = []
                for i, lot in enumerate(page_items):
                    title = str(getattr(lot, "description", "") or f"Лот {getattr(lot, 'id', i)}")
                    mark = "🟢" if getattr(lot, "active", False) else "🔴"
                    game = getattr(getattr(lot, "subcategory", None), "category", None)
                    game_name = getattr(game, "name", "") if game else ""
                    label = f"{mark} {clip_label(title, 45)}" + (f" · {clip_label(game_name, 20)}" if game_name else "")
                    rows.append([(label, f"del:pick:{offset + i}")])
                nav = page_nav_row("del:add_lot", page_now, total)
                if nav:
                    rows.append(nav)
                rows.append([("⬅️ Назад", "menu:delivery")])
                self._show(
                    chat_id,
                    f"Выберите лот для автовыдачи ({len(lots)}):\n"
                    "🟢 активен, 🔴 деактивирован (правило можно создать и на него).",
                    rows)

            threading.Thread(target=_work, daemon=True).start()
            return

        if action == "pick":
            lots = self._lots_cache.get(user_id) or []
            index = int(parts[2])
            if not (0 <= index < len(lots)):
                self._screen(chat_id, "Список лотов устарел, откройте заново.")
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
            self._screen(
                chat_id,
                f"✅ Правило «{_esc(title)}» создано.\n\n"
                "Теперь пришлите товар: одна строка = одна единица "
                "(ключ, аккаунт, код). Можно одним сообщением много строк.\n"
                "/cancel — добавить позже из панели.")
            return

        if action == "page":
            self._show_delivery(chat_id, message_id,
                                int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
            return

        if action == "test_info":
            self._screen(
                chat_id,
                "🧪 Тест автовыдачи: в карточке правила нажмите «Тестовая выдача» — "
                "бот покажет точное сообщение покупателю с первым товаром склада, "
                "ничего не списывая и никому не отправляя.")
            return

        if action == "thankyou":
            enabled = self.config.module_enabled("thank_you")
            self._show(
                chat_id,
                "🙏 <b>Благодарность после автовыдачи</b>\n\n"
                f"Состояние: {'✅ включена' if enabled else '⬜ выключена'}\n"
                "Отправляется покупателю сразу после автоматической "
                "выдачи товара.\n\n"
                f"<b>Текст:</b>\n<code>{_esc(self.config.template('thank_you'))}</code>",
                [[(f"{'✅' if enabled else '⬜'} Благодарность",
                   "mod:thank_you")],
                 [("✏️ Текст", "tpl:edit:thank_you")],
                 [("⬅️ Назад", "menu:delivery")]], message_id)
            return

        if action == "add_manual":
            self._pending[user_id] = {"action": "manual_rule_name", "data": {}}
            self._screen(chat_id, "Название правила (для себя, например «Ключи Steam»):")
            return

        if action == "outofstock":
            current = self.config.section("delivery").get("out_of_stock_template") or ""
            self._pending[user_id] = {"action": "set_outofstock", "data": {}}
            self._screen(
                chat_id,
                "Текст покупателю, когда товар закончился. Сейчас:\n"
                f"<code>{_esc(current)}</code>\n\n"
                "Пришлите новый текст. Переменные: $username, $order_id, $lot_name. "
                "Пришлите «-», чтобы ничего не отправлять. /cancel — отмена.")
            return

        if action == "photos":
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            self._show_delivery_photos(chat_id, message_id, page)
            return
        if action == "photo_view" and len(parts) > 2 \
                and parts[2].isdigit():
            # Отдельное сообщение с фото, панель и стек не трогаем.
            self._send_photo_preview(chat_id, int(parts[2]))
            return
        if action == "photo_upload":
            self._pending[user_id] = {
                "action": "upload_image",
                "data": {"type": "chat", "register": True}}
            self._screen(
                chat_id,
                "📷 Пришли фото (PNG/JPG, можно файлом) — загружу на "
                "FunPay и присвою номер вида photo1234567890. "
                "/cancel — отмена.",
                [[("⬅️ Отмена", "del:photos")]])
            return
        if action == "photo_del" and len(parts) > 2:
            photo_id = parts[2]
            with self.config._lock:
                self.config.data["uploaded_photos"] = [
                    ph for ph in self._uploaded_photos()
                    if str(ph["id"]) != photo_id]
                self.config.save()
            preview = self._photo_preview_path(photo_id)
            if preview is not None:
                try:
                    preview.unlink()
                except OSError:
                    pass
            self._note(chat_id, f"🗑 photo{_esc(photo_id)} убрано из списка "
                                "(правила с этим фото не тронуты).")
            self._show_delivery_photos(chat_id, message_id)
            return

        index = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        if not (0 <= index < len(rules)):
            self._show_delivery(chat_id, message_id)
            return
        rule = rules[index]

        if action == "photo":
            self._show_rule_photo(chat_id, index, message_id)
            return
        if action == "photo_upload_rule":
            self._pending[user_id] = {
                "action": "upload_image",
                "data": {"type": "chat", "register": True,
                         "rule_index": index}}
            self._screen(
                chat_id,
                "📷 Пришли фото (PNG/JPG, можно файлом) — загружу на "
                "FunPay, присвою номер и привяжу к этому правилу. "
                "/cancel — отмена.",
                [[("⬅️ Отмена", f"del:photo:{index}")]])
            return
        if action == "photo_pick" and len(parts) > 3 \
                and parts[3].isdigit():
            rule.photo_id = int(parts[3])
            self._save_delivery_rules(rules)
            self._note(chat_id, f"📷 К правилу привязано photo{parts[3]}.")
            self._show_rule_photo(chat_id, index, message_id)
            return
        if action == "photo_clear":
            rule.photo_id = None
            self._save_delivery_rules(rules)
            self._show_rule_photo(chat_id, index, message_id)
            return
        if action == "photo_number":
            self._pending[user_id] = {
                "action": "del_photo_number",
                "data": {"rule_index": index}}
            self._screen(
                chat_id,
                "Пришли номер фото: photo1234567890 или просто число. "
                "/cancel — отмена.",
                [[("⬅️ Отмена", f"del:photo:{index}")]])
            return

        if action == "rule":
            self._show_delivery_rule(chat_id, index, message_id)
        elif action == "goods":
            self._pending[user_id] = {"action": "add_goods", "data": {"rule_index": index}}
            self._screen(
                chat_id,
                f"Пришлите товар для «{_esc(rule.name)}»: одна строка = одна единица. "
                f"Сейчас на складе: {self._stock(rule).count()}. /cancel — отмена.")
        elif action == "template":
            self._pending[user_id] = {"action": "set_template", "data": {"rule_index": index}}
            self._screen(
                chat_id,
                "Шаблон сообщения покупателю. Переменные: $username, $order_id, "
                "$lot_name, $price, $amount, $goods (сам товар), $seller, $date.\n\n"
                "Сейчас:\n" + (
                    f"<code>{_esc(rule.template)}</code>"
                    if rule.template.strip()
                    else "<i>пусто — только картинка</i>") + "\n\n"
                "Пришлите новый шаблон. «-» — пусто, только картинка. "
                "/cancel — отмена.")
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
        elif action == "goods_file":
            self._pending[user_id] = {"action": "goods_file",
                                      "data": {"rule_index": index}}
            self._screen(
                chat_id,
                f"Пришлите файл .txt с товаром для «{_esc(rule.name)}»: "
                "одна строка = одна единица. /cancel — отмена.")
        elif action == "export":
            lines = self._stock(rule).lines()
            self._send_document(
                chat_id, f"goods_{index}.txt",
                ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8"),
                caption=f"📦 Склад «{rule.name}»: {len(lines)} ед. "
                        "Файл содержит товар — не пересылайте посторонним.")
            self._note(chat_id, "📄 Склад отправлен файлом ниже.")
            self._show_delivery_rule(chat_id, index, message_id)
        elif action == "search":
            self._pending[user_id] = {"action": "goods_search",
                                      "data": {"rule_index": index}}
            self._screen(chat_id, "Что искать на складе? Пришлите часть строки товара. /cancel — отмена.")
        elif action == "rename":
            self._pending[user_id] = {"action": "rule_rename",
                                      "data": {"rule_index": index}}
            self._screen(chat_id, "Новое название правила. /cancel — отмена.")
        elif action in ("multi", "restore", "deact", "infinite"):
            if action == "infinite":
                rule.infinite = not rule.infinite
            else:
                attr, global_name = {
                    "multi": ("multi_delivery", "multi_delivery"),
                    "restore": ("auto_restore", "restore_lots"),
                    "deact": ("auto_deactivate", "deactivate_empty"),
                }[action]
                current = getattr(rule, attr)
                effective = current if current is not None else self.config.module_enabled(global_name)
                setattr(rule, attr, not effective)
            self._save_delivery_rules(rules)
            self._show_delivery_rule(chat_id, index, message_id)
        elif action in ("delay", "lowstock"):
            self._pending[user_id] = {"action": f"rule_{action}",
                                      "data": {"rule_index": index}}
            self._screen(
                chat_id,
                ("Задержка выдачи для этого правила в секундах (0 — сразу, "
                 "«-» — общая настройка)." if action == "delay" else
                 "Порог низкого остатка для этого правила (0 — не предупреждать, "
                 "«-» — общий порог)") + " /cancel — отмена.")
        elif action == "test":
            stock = self._stock(rule)
            goods = [] if rule.infinite else stock.peek(1)
            if not rule.infinite and not goods:
                self._screen(chat_id, "🧪 Склад пуст — тестовую выдачу показать не с чем.")
                return
            from .delivery import DeliveryService
            service = DeliveryService(rules, self.base_dir, self.state)
            fake_order = type("FakeOrder", (), {
                "id": "TEST123", "title": rule.name, "description": rule.name,
                "buyer_username": "test_buyer", "buyer_id": 0, "price": 0,
                "sum": 0, "currency": "₽", "amount": 1,
                "chat_id": "test", "subcategory": None,
            })()
            text = service._with_photo(rule, templates.render(
                rule.template,
                service.template_values(fake_order, goods, self.engine.username)))
            self._screen(
                chat_id,
                "🧪 <b>Тестовая выдача</b> (товар не списан, покупателю ничего не ушло):\n\n"
                + (_esc(text) if text.strip()
                   else "<i>пусто — покупателю ничего не уйдёт</i>"))

    # --- автоответы ---------------------------------------------------------------
    def _show_answers(self, chat_id: int, message_id: int | None = None,
                      page: int = 0) -> None:
        """Автоответы: команды продавца и правила покупателям."""
        commands = self.config.seller_command_items()
        rules = self._answer_rules()
        ai_enabled = self.config.module_enabled("ai_chat_assistant")
        rows = [
            [(f"⌨️ Команды продавца ({len(commands)})", "ans:commands")],
            [(f"💬 Автоответы покупателям ({len(rules)})", "ans:rules")],
            [(f"{'✅' if ai_enabled else '⬜'} ИИ-помощник в чатах (#ai)",
              "mod:ai_chat_assistant")],
            [("⬅️ Назад", "menu:main")],
        ]
        self._show(
            chat_id,
            "💬 <b>Автоответы</b>\n\n"
            "⌨️ <b>Команды продавца</b> — вы пишете /готово или другую "
            "команду в чат FunPay или в тему синк-группы, бот сразу "
            "отправляет покупателю её заготовку (сама команда не уходит).\n"
            "💬 <b>Автоответы покупателям</b> — бот сам отвечает на фразы "
            "покупателя, включая «продавец вернул деньги».\n"
            "🤖 <b>ИИ-помощник в чатах</b> — покупатель пишет "
            "<code>#ai вопрос</code>, бот отвечает по названию и описанию "
            "лота, который покупатель смотрит; если лот не открыт — "
            "просит открыть лот и задать вопрос ещё раз. В конкретном "
            "чате выключается командой <code>#aioff</code> и включается "
            "<code>#aion</code> (в чате FunPay или в теме синк-группы).",
            rows, message_id)

    def _show_seller_commands(self, chat_id: int,
                              message_id: int | None = None,
                              page: int = 0) -> None:
        items = self.config.seller_command_items()
        page_items, page, total = paginate(list(enumerate(items)), page)
        rows: list[list[tuple[str, str]]] = []
        for index, item in page_items:
            mark = "✅" if item["enabled"] else "⬜"
            rows.append([(f"{mark} {item['command']}", f"ans:cmd:{index}")])
        nav = page_nav_row("ans:cmd_page", page, total)
        if nav:
            rows.append(nav)
        enabled = self.config.module_enabled("seller_done_command")
        exact = bool(self.config.section("seller_commands").get("exact", True))
        rows.append([("➕ Добавить команду", "ans:cmd_add")])
        rows.append([(f"{'✅' if enabled else '⬜'} Команды продавца",
                      "mod:seller_done_command"),
                     (f"{'✅' if exact else '⬜'} Только точное совпадение",
                      "ans:cmd_exact")])
        rows.append([("⬅️ Назад", "menu:answers")])
        self._show(
            chat_id,
            "⌨️ <b>Команды продавца</b>\n\n"
            f"Состояние: {'✅ включены' if enabled else '⬜ выключены'}. "
            "Вы пишете команду в чат с покупателем на FunPay или в тему "
            "синк-группы — бот сразу отправляет покупателю текст команды, "
            "сама команда ему не уходит. Нажмите команду, чтобы изменить "
            "текст, выключить или удалить.",
            rows, message_id)

    def _show_seller_command(self, chat_id: int, index: int,
                             message_id: int | None = None) -> None:
        items = self.config.seller_command_items()
        if not (0 <= index < len(items)):
            self._show_seller_commands(chat_id, message_id)
            return
        item = items[index]
        self._show(
            chat_id,
            f"⌨️ <b>{_esc(item['command'])}</b>\n\n"
            f"Состояние: {'✅ включена' if item['enabled'] else '⬜ выключена'}\n\n"
            f"<b>Текст покупателю:</b>\n<code>{_esc(item['text'] or '— пустой —')}</code>",
            [[("✏️ Текст", f"ans:cmd_text:{index}"),
              (f"{'⬜ Выключить' if item['enabled'] else '✅ Включить'}",
               f"ans:cmd_toggle:{index}")],
             [("🗑 Удалить команду", f"ans:cmd_del:{index}")],
             [("⬅️ К командам", "ans:commands")]],
            message_id)

    def _show_answer_rules(self, chat_id: int,
                           message_id: int | None = None,
                           page: int = 0) -> None:
        rules = self._answer_rules()
        page_rules, page, total = paginate(list(enumerate(rules)), page)
        rows: list[list[tuple[str, str]]] = []
        for index, rule in page_rules:
            mark = "✅" if rule.enabled else "⬜"
            mode = "точно" if rule.mode == "exact" else "содержит"
            rows.append([(f"{mark} «{rule.trigger}» ({mode})",
                          f"ans:rule:{index}")])
        nav = page_nav_row("ans:page", page, total)
        if nav:
            rows.append(nav)
        section = self.config.section("auto_response")
        enabled = self.config.module_enabled("auto_response")
        rows.append([("➕ Добавить автоответ", "ans:add")])
        rows.append([(f"{'✅' if enabled else '⬜'} Автоответчик",
                      "mod:auto_response"),
                     (f"⏱ Кулдаун: {section.get('cooldown_seconds', 0)} сек",
                      "ans:global_cooldown")])
        rows.append([(f"{'✅' if section.get('only_first_message') else '⬜'} "
                      "Только первое сообщение", "ans:only_first")])
        rows.append([("⬅️ Назад", "menu:answers")])
        text = ("💬 <b>Автоответы покупателям</b>\n\n"
                f"Состояние: {'✅ включён' if enabled else '⬜ выключен'}. "
                + ("Правил пока нет." if not rules
                   else "Нажмите на правило, чтобы изменить, включить/"
                        "выключить или удалить."))
        self._show(chat_id, text, rows, message_id)

    def _callback_answers(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        parts = data.split(":")
        action = parts[1]
        rules = self._answer_rules()

        # --- команды продавца (/готово и остальные) ---
        if action == "commands":
            self._show_seller_commands(chat_id, message_id)
            return
        if action == "cmd_page":
            self._show_seller_commands(
                chat_id, message_id,
                int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
            return
        if action == "cmd_exact":
            section = self.config.section("seller_commands")
            section["exact"] = not bool(section.get("exact", True))
            self.config.save()
            self._show_seller_commands(chat_id, message_id)
            return
        if action == "cmd_add":
            self._pending[user_id] = {"action": "seller_command_name",
                                      "data": {}}
            self._screen(chat_id, "Новая команда продавца, например "
                                  "<code>/готово</code> или "
                                  "<code>/готовомлбб</code>. /cancel — отмена.")
            return
        if action in ("cmd", "cmd_toggle", "cmd_text", "cmd_del",
                      "cmd_del_yes"):
            items = self.config.seller_command_items()
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            if not (0 <= idx < len(items)):
                self._show_seller_commands(chat_id, message_id)
                return
            item = items[idx]
            if action == "cmd":
                self._show_seller_command(chat_id, idx, message_id)
            elif action == "cmd_toggle":
                item["enabled"] = not item["enabled"]
                self.config.save_seller_command_items(items)
                self._show_seller_command(chat_id, idx, message_id)
            elif action == "cmd_text":
                self._pending[user_id] = {
                    "action": "seller_command_text",
                    "data": {"command": item["command"]}}
                self._screen(
                    chat_id,
                    f"Текст команды <b>{_esc(item['command'])}</b> покупателю. "
                    "Переменные: $username, $chat_id, $seller.\n\n"
                    f"Сейчас:\n<code>{_esc(item['text'])}</code>\n\n"
                    "Пришлите новый текст. /cancel — отмена.")
            elif action == "cmd_del":
                self._show(chat_id,
                           f"Удалить команду <b>{_esc(item['command'])}</b>?",
                           [[("🗑 Да, удалить", f"ans:cmd_del_yes:{idx}"),
                             ("⬅️ Нет", f"ans:cmd:{idx}")]], message_id)
            else:
                self.config.delete_seller_command(item["command"])
                self._note(chat_id, f"✅ Команда {_esc(item['command'])} удалена.")
                self._show_seller_commands(chat_id, message_id)
            return
        if action == "rules":
            self._show_answer_rules(chat_id, message_id)
            return
        if action == "global_cooldown":
            self._pending[user_id] = {"action": "set_cooldown", "data": {}}
            self._screen(chat_id, "Кулдаун автоответов в одном чате в "
                                  "секундах (0 — без кулдауна). /cancel — отмена.")
            return
        if action == "only_first":
            section = self.config.section("auto_response")
            section["only_first_message"] = not bool(
                section.get("only_first_message"))
            self.config.save()
            self._show_answer_rules(chat_id, message_id)
            return
        if action == "add":
            self._pending[user_id] = {"action": "ans_trigger", "data": {}}
            self._screen(
                chat_id,
                "На какую фразу покупателя отвечать? Например: <code>привет</code> "
                "или <code>когда выдача</code>. /cancel — отмена.")
            return
        if action == "mode":
            pending = self._pending.get(user_id) or {}
            pending.setdefault("data", {})["mode"] = parts[2]
            pending["action"] = "ans_response"
            self._pending[user_id] = pending
            self._screen(
                chat_id,
                "Теперь текст ответа. Переменные: $username, $seller, $date. /cancel — отмена.")
            return
        if action in ("greeting_toggle", "greeting_text"):
            # Приветствие живёт в своём разделе главного меню.
            self._show_greeting(chat_id, message_id)
            return

        if action == "page":
            self._show_answer_rules(chat_id, message_id,
                               int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
            return
        if action in ("tpl_list", "tpl_add", "tpl_del", "tpl_del_yes"):
            # «Заготовки ответов» убраны: старые callback — в Автоответы.
            self._show_answers(chat_id, message_id)
            return

        index = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        if not (0 <= index < len(rules)):
            self._show_answer_rules(chat_id, message_id)
            return
        rule = rules[index]
        if action in ("edit_trigger", "edit_response", "notify_text", "cooldown"):
            self._pending[user_id] = {"action": f"ans_{action}",
                                      "data": {"rule_index": index}}
            prompts = {
                "edit_trigger": "Новая фраза-триггер (сет через «|»: привет|здравствуйте).",
                "edit_response": "Новый текст автоответа. Переменные: $username, $message_text, $seller, $date.",
                "notify_text": "Текст уведомления вам о срабатывании команды («-» — стандартный). Переменные: $username, $message_text.",
                "cooldown": "Кулдаун этого правила в одном чате, секунды (0 — общий).",
            }
            self._screen(chat_id, prompts[action] + " /cancel — отмена.")
            return
        if action == "mode_toggle":
            rule.mode = "contains" if rule.mode == "exact" else "exact"
            self._save_answer_rules(rules)
            self._callback_answers(f"ans:rule:{index}", chat_id, message_id, user_id)
            return
        if action == "notify_toggle":
            rule.notify = not rule.notify
            self._save_answer_rules(rules)
            self._callback_answers(f"ans:rule:{index}", chat_id, message_id, user_id)
            return
        if action == "only_first":
            rule.only_first = not rule.only_first
            self._save_answer_rules(rules)
            self._callback_answers(f"ans:rule:{index}", chat_id, message_id, user_id)
            return
        if action == "rule":
            self._show(
                chat_id,
                f"💬 <b>«{_esc(rule.trigger)}»</b> "
                f"({'точное совпадение' if rule.mode == 'exact' else 'содержит фразу'})\n\n"
                f"Ответ:\n<code>{_esc(rule.response)}</code>",
                [[("✏️ Фраза", f"ans:edit_trigger:{index}"),
                  ("✏️ Ответ", f"ans:edit_response:{index}")],
                 [(f"Режим: {'точно' if rule.mode == 'exact' else 'содержит'}", f"ans:mode_toggle:{index}"),
                  (f"{'✅' if rule.notify else '⬜'} Уведомлять", f"ans:notify_toggle:{index}")],
                 [("✏️ Текст уведомления", f"ans:notify_text:{index}"),
                  (f"{'✅' if rule.only_first else '⬜'} Только первое", f"ans:only_first:{index}")],
                 [("⏱ Кулдаун", f"ans:cooldown:{index}")],
                 [("⬜ Выключить" if rule.enabled else "✅ Включить", f"ans:toggle:{index}"),
                  ("🗑 Удалить", f"ans:delete:{index}")],
                 [("⬅️ К списку", "ans:rules")]],
                message_id)
        elif action == "toggle":
            rule.enabled = not rule.enabled
            self._save_answer_rules(rules)
            self._show_answer_rules(chat_id, message_id)
        elif action == "delete":
            del rules[index]
            self._save_answer_rules(rules)
            self._show_answer_rules(chat_id, message_id)

    # --- уведомления ----------------------------------------------------------------
    def _show_notify(self, chat_id: int, message_id: int | None = None) -> None:
        rows = [[(f"{'✅' if self.config.notification_enabled(name) else '⬜'} {title}",
                  f"ntf:toggle:{name}")] for name, title in NOTIFICATION_TITLES.items()]
        chats = self.config.section("telegram").get("notification_chat_ids") or []
        rows.append([("➕ Добавить этот чат", "ntf:add_this"),
                     ("➕ Добавить чат по ID", "ntf:add_chat")])
        for target in chats:
            rows.append([(f"⚙️ Типы для чата {target}", f"ntf:chat:{target}"),
                         (f"🗑 Убрать чат {target}", f"ntf:del_chat:{target}")])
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
        elif action in ("chat", "ctoggle"):
            target = parts[2]
            per_chat_all = self.config.data.setdefault("notification_chats", {})
            per_chat = per_chat_all.setdefault(str(target), {})
            if action == "ctoggle":
                name = parts[3]
                current = per_chat.get(name, self.config.notification_enabled(name))
                per_chat[name] = not bool(current)
                self.config.save()
            rows = [[(f"{'✅' if self.config.notification_enabled_for_chat(target, name) else '⬜'} {title}",
                      f"ntf:ctoggle:{target}:{name}")]
                    for name, title in NOTIFICATION_TITLES.items()]
            rows.append([("⬅️ К уведомлениям", "menu:notify")])
            self._show(chat_id,
                       f"🔔 <b>Типы уведомлений для чата {target}</b>\n\n"
                       "Настройки этого чата поверх общих.",
                       rows, message_id)
        elif action == "add_this":
            if chat_id not in chats:
                chats.append(chat_id)
                telegram["notification_chat_ids"] = chats
                self.config.save()
            self._show_notify(chat_id, message_id)
        elif action == "add_chat":
            self._pending[user_id] = {"action": "add_notify_chat", "data": {}}
            self._screen(chat_id, "Пришлите ID чата (число, для групп — отрицательное). /cancel — отмена.")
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
            "бот подождёт столько, сколько скажет FunPay. Категории, где "
            "все лоты деактивированы, не поднимаются."
        )
        status = self.engine.raise_status()
        if status:
            lines = []
            for item in status[:15]:
                if item.get("disabled"):
                    mark = "⬜ выключено вручную"
                elif item.get("active_lots") is False:
                    mark = "🔴 нет активных лотов — пропуск"
                elif item.get("active_lots"):
                    mark = "🟢 есть активные лоты"
                else:
                    mark = "❔ активность неизвестна"
                lines.append(f"• {_esc(item['name'])}: {mark}")
            if len(status) > 15:
                lines.append(f"…и ещё {len(status) - 15} категорий")
            text += "\n\n" + "\n".join(lines)
        rows = [
            [(f"{'✅' if self.config.module_enabled('auto_raise') else '⬜'} "
              "Автоподнятие", "mod:auto_raise")],
            [("⬆️ Поднять сейчас", "raise:now"),
             ("🔄 Обновить категории", "raise:refresh")],
            [("⏱ Интервал проверки", "raise:check"),
             ("⏱ Мин. интервал поднятия", "raise:min")],
            [("⬅️ Назад", "menu:main")],
        ]
        self._show(chat_id, text, rows, message_id)

    def _callback_raise(self, data: str, chat_id: int, message_id: int, user_id: int) -> None:
        action = data.split(":", 1)[1]
        if action == "now":
            if not self.engine.running:
                self._screen(chat_id, "FunPay не подключён.")
                return
            self._show(chat_id, "⏳ Поднимаю лоты…")

            def _work() -> None:
                self.engine._next_raise.clear()
                raised = self.engine.raise_due_categories()
                self._screen(
                    chat_id,
                    "⬆️ Поднято: " + _esc(", ".join(raised)) if raised
                    else "Поднимать пока нечего или FunPay просит подождать.")

            threading.Thread(target=_work, daemon=True).start()
        elif action == "refresh":
            # Категории берутся из кэша скана лотов, trade-страницы не дёргаем.
            self.engine.refresh_lots_cache(force=True)
            games = self.engine.cached_games()
            self._note(chat_id, f"🔄 Категорий с лотами в кэше: {len(games)}. "
                                "Обновить список — 🏷 Мои лоты и демпинг → сканировать.")
            self._show_raise(chat_id, message_id)
        elif action in ("check", "min"):
            self._pending[user_id] = {"action": f"raise_{action}", "data": {}}
            self._screen(chat_id, "Пришлите интервал в секундах (число). /cancel — отмена.")

    # --- обновление бота с GitHub ---------------------------------------------------
    def _show_update(self, chat_id: int, message_id: int | None = None) -> None:
        self._show(chat_id, "🔄 <b>Обновление бота</b>\n\n⏳ Проверяю GitHub…",
                   [[("⬅️ Назад", "menu:main")]], message_id)

        def _work() -> None:
            check = self.updater.check_updates()
            if self._on_panel_screen(chat_id, "menu:update", "upd:"):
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
                self._toast(chat_id, "⏳ Обновление уже идёт, подождите.")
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
                self._toast(chat_id, "⏳ Обновление уже идёт, подождите.")
                return
            current = self.updater.current_commit()
            commit = current.sha if current else ""
            self.updater.write_pending(chat_id, commit, commit)
            self._show(chat_id, "♻️ Перезапускаюсь…")
            self.updater.schedule_restart(self.restart_argv)

    def _perform_update_work(self, chat_id: int) -> None:
        try:
            def progress(text: str) -> None:
                # Прогресс обновления — edit того же панельного сообщения,
                # но только пока админ на экране обновления: чужой экран
                # голым текстом прогресса не затираем.
                if self._on_panel_screen(chat_id, "menu:update", "upd:"):
                    self._show(chat_id, text,
                               [[("⬅️ В меню", "menu:main")]])

            result = self.updater.perform_update(progress=progress)
            on_update = self._on_panel_screen(chat_id, "menu:update", "upd:")
            if not result.success:
                if on_update:
                    self._show(
                        chat_id,
                        f"❌ <b>Обновление не удалось.</b>\n{_esc(result.error or '')}",
                        [[("🔄 К обновлению", "menu:update")],
                         [("⬅️ В меню", "menu:main")]])
                else:
                    self._note(chat_id, "❌ Обновление не удалось: "
                               + _esc(result.error or ""))
                return
            self.updater.write_pending(
                chat_id, result.from_commit, result.to_commit,
                version=result.version or None)
            if on_update:
                self._show(
                    chat_id,
                    "♻️ Перезапускаюсь на новой версии… "
                    "Как поднимусь, напишу сюда.",
                    [[("⬅️ В меню", "menu:main")]])
            self.updater.schedule_restart(self.restart_argv)
        except Exception:
            logger.exception("Ошибка обновления бота")
            try:
                if self._on_panel_screen(chat_id, "menu:update", "upd:"):
                    self._screen(
                        chat_id,
                        "❌ Обновление упало с неожиданной ошибкой, смотрите логи. "
                        "Бот продолжает работать на старой версии.")
                else:
                    self._note(
                        chat_id,
                        "❌ Обновление упало с неожиданной ошибкой, смотрите логи. "
                        "Бот продолжает работать на старой версии.")
            except Exception:
                pass
        finally:
            self._update_in_progress = False

    # ------------------------------------------------------------------ текстовый ввод
    def _handle_pending(self, message: Any, pending: dict[str, Any]) -> None:
        chat_id = message.chat.id
        if not hasattr(self, "_nav_ctx"):
            self._nav_ctx = {}
            self._nav_transient = {}
        if chat_id in self._nav_ctx:
            self._handle_pending_inner(message, pending)
            return
        self._nav_ctx[chat_id] = {"kind": "input", "data": "input"}
        try:
            self._handle_pending_inner(message, pending)
        finally:
            self._nav_ctx.pop(chat_id, None)

    def _handle_pending_inner(self, message: Any, pending: dict[str, Any]) -> None:
        if self._handle_pending_extra(message, pending):
            return
        action = pending.get("action")
        data = pending.get("data") or {}
        text = (message.text or "").strip()
        chat_id = message.chat.id
        user_id = message.from_user.id

        def done() -> None:
            self._pending.pop(user_id, None)

        if action == "wizard_golden":
            if len(text) < 10 or " " in text:
                self._screen(chat_id, "Это не похоже на golden_key. Пришлите ключ целиком, без пробелов.")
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
            self._show(chat_id, "⏳ Проверяю новый golden_key и переподключаюсь…")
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
                self._screen(chat_id, "Не похоже на прокси. Формат: http://хост:порт или socks5://хост:порт, либо слово «выкл».")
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
                self._screen(chat_id, "Правило уже удалено.")
                return
            added = self._stock(rules[index]).add(text.splitlines())
            self._note(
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
                if text == "-":
                    # Пустой шаблон: только картинка. Фото из старого
                    # шаблона ($photo=<id>) привязываем к правилу,
                    # чтобы картинка не потерялась.
                    import re as _re
                    photo = _re.search(r"\$photo=(\d+)",
                                       rules[index].template or "")
                    if photo and not rules[index].photo_id:
                        rules[index].photo_id = int(photo.group(1))
                    rules[index].template = ""
                else:
                    rules[index].template = message.text
                self._save_delivery_rules(rules)
                preview = templates.render(rules[index].template, {
                    "username": "Покупатель", "order_id": "ABC123",
                    "lot_name": rules[index].name, "goods": "TEST-KEY-0000",
                    "price": "100", "amount": 1, "seller": self.engine.username,
                })
                if rules[index].template.strip():
                    self._note(chat_id, "✅ Шаблон сохранён. Пример:\n\n"
                                        f"{_esc(preview)}")
                elif rules[index].photo_id:
                    self._note(chat_id, "✅ Шаблон пустой — при выдаче "
                                        "уйдёт только картинка "
                                        f"photo{rules[index].photo_id}.")
                else:
                    self._note(chat_id, "✅ Шаблон пустой. Фото к правилу "
                                        "не привязано — покупателю ничего "
                                        "не уйдёт.")
                self._show_delivery_rule(chat_id, index)
        elif action == "set_outofstock":
            self.config.section("delivery")["out_of_stock_template"] = "" if text == "-" else message.text
            self.config.save()
            done()
            self._note(chat_id, "✅ Сохранено.")
            self._show_delivery(chat_id)
        elif action == "manual_rule_name":
            pending["action"] = "manual_rule_contains"
            pending["data"] = {"name": text}
            self._screen(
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
            self._note(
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
            self._note(chat_id, "✅ Автоответ добавлен и уже работает.")
            self._show_answer_rules(chat_id)
        elif action == "greeting_text":
            self.config.section("auto_response")["greeting_text"] = message.text
            self.config.save()
            done()
            self._note(chat_id, "✅ Приветствие сохранено.")
            self._show_greeting(chat_id)
        elif action == "add_notify_chat":
            try:
                target = int(text)
            except ValueError:
                self._screen(chat_id, "ID чата должен быть числом. Попробуйте ещё раз или /cancel.")
                return
            telegram = self.config.section("telegram")
            chats = [int(c) for c in telegram.get("notification_chat_ids") or []]
            if target not in chats:
                chats.append(target)
                telegram["notification_chat_ids"] = chats
                self.config.save()
            done()
            self._note(chat_id, f"✅ Чат {target} добавлен в уведомления.")
            self._show_notify(chat_id)
        elif action in ("raise_check", "raise_min"):
            try:
                seconds = int(text)
                if seconds < 30:
                    raise ValueError
            except ValueError:
                self._screen(chat_id, "Нужно число секунд, минимум 30.")
                return
            key = "check_interval_seconds" if action == "raise_check" else "min_interval_seconds"
            self.config.section("raise")[key] = seconds
            self.config.save()
            if action == "raise_check":
                # Та же настройка, что расписание поднятия в «⏰ Время».
                from .schedules import Scheduler
                Scheduler(self.config).set_interval_mode("raise")
            done()
            self._note(chat_id, "✅ Сохранено, применяется сразу.")
            self._show_raise(chat_id)
        else:
            done()
            self.show_main_menu(chat_id)

    def _reconnect_and_report(self, chat_id: int) -> None:
        if not self.config.golden_key:
            self._note(chat_id, "✅ Сохранено. golden_key пока не задан — /start для настройки.")
            return
        ok, message = self.engine.restart()
        self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
        if self._on_panel_screen(chat_id, "menu:funpay", "funpay:",
                                 "menu:settings", "set:"):
            self._show_funpay(chat_id)


class _FakeCall:
    """Подмена callback-вызова для перехода между экранами внутри панели."""

    def __init__(self, original: Any, data: str):
        self.data = data
        self.message = original.message
        self.from_user = original.from_user
        self.id = original.id
