"""Слой совместимости с плагинами FunPayCardinal (своя реализация).

Плагины Cardinal импортируют внутренности Cardinal (``handlers``,
``tg_bot``, ``locales.localizer``, ``Utils.cardinal_tools``) и получают
в ``BIND_TO_PRE_INIT`` объект Cardinal. Здесь мы подсовываем плагину
свои shim-модули и фасад поверх движка/панели SpaceFunPay, чтобы файл
плагина, загруженный через Telegram-бота, работал как есть.

Код Cardinal не копируется: это только имена и поведение API, которые
нужны плагинам. Реклама чужих проектов из описаний ботов плагина
вырезается, токены ботов маскируются в логах.
"""
from __future__ import annotations

import configparser
from contextlib import contextmanager
import html
import io
import logging
import os
import re
import sys
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import token as token_module
import tokenize
import traceback
import types as pytypes
from pathlib import Path
from typing import Any, Callable

from . import (
    GITHUB_SHORT,
    GITHUB_URL,
    MAIN_BOT_DESCRIPTION,
    MAIN_BOT_SHORT_DESCRIPTION,
    PROJECT_NAME,
    __version__,
)
from .system_info import redact

logger = logging.getLogger("spacefunpay.compat")


class InitialChatEvent:
    """Событие старта для init-обработчиков плагинов Cardinal.

    Свой класс с нужным именем: мутировать __class__ у чужих объектов
    (SimpleNamespace, события FunPayAPI со slots) нельзя — TypeError.
    """

BOT_TOKEN_RE = re.compile(r"\b\d{5,}:[A-Za-z0-9_\-]{10,}\b")
_AD_MARKERS = (
    "sidor0912", "sidor_donate", "funpaycardinal", "funpay_cardinal",
    "fpc_plugins", "fpc_updates", "github.com/sidor",
)
# Описания дополнительных ботов плагина: название проекта + ссылка на
# GitHub (лимиты Telegram: short — 120 символов, description — 512).
NEUTRAL_BOT_SHORT = (
    f"🪐 {PROJECT_NAME} · синхронизация чатов FunPay · {GITHUB_SHORT}"
)
NEUTRAL_BOT_DESCRIPTIONS = {
    "ru": (
        f"🪐 {PROJECT_NAME} — синхронизация чатов FunPay с Telegram.\n"
        "Бот плагина синхронизации чатов.\n\n"
        f"GitHub: {GITHUB_URL}"
    ),
    "uk": (
        f"🪐 {PROJECT_NAME} — синхронізація чатів FunPay з Telegram.\n"
        "Бот плагіна синхронізації чатів.\n\n"
        f"GitHub: {GITHUB_URL}"
    ),
    "en": (
        f"🪐 {PROJECT_NAME} — syncing FunPay chats with Telegram.\n"
        "Chat sync plugin bot.\n\n"
        f"GitHub: {GITHUB_URL}"
    ),
}
NEUTRAL_BOT_DESCRIPTION = NEUTRAL_BOT_DESCRIPTIONS["ru"]


def mask_tokens(text: Any) -> str:
    return BOT_TOKEN_RE.sub("***", str(text or ""))


# Чужие рекламные username/каналы/ссылки в плагинах: заменяем на
# SpaceFunPay и наш GitHub. API-имена (handlers, tg_bot, cardinal как
# объект в коде) не трогаем — это совместимость, пользователю не видно.
_AD_HANDLES = ("sidor_donate", "sidor0912", "fpc_plugins", "fpc_updates",
               "funpay_cardinal", "woopertail")
_AD_REPLACEMENTS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"https?://github\.com/sidor0912/FunPayCardinal"
                r"[^\s\"'\)\]]*", re.I), GITHUB_URL),
    (re.compile(r"github\.com/sidor0912/FunPayCardinal", re.I), GITHUB_SHORT),
    (re.compile(r"https?://t\.me/(?:" + "|".join(_AD_HANDLES) + r")\b",
                re.I), GITHUB_URL),
    (re.compile(r"\bt\.me/(?:" + "|".join(_AD_HANDLES) + r")\b", re.I),
     GITHUB_SHORT),
    # Fallback-username в коде вида else 'sidor_donate': ссылка строится
    # как t.me/<username>, поэтому подставляем нейтральный username.
    (re.compile(r"(?<=['\"])sidor_donate(?=['\"])"), "pratokwau"),
    (re.compile(r"@(?:" + "|".join(_AD_HANDLES) + r")\b", re.I),
     PROJECT_NAME),
    (re.compile(r"\b(?:sidor_donate|fpc_plugins|fpc_updates|"
                r"funpay_cardinal|funpaycardinal|woopertail)\b", re.I),
     PROJECT_NAME),
    (re.compile(r"FunPayCardinal"), PROJECT_NAME),
    (re.compile(r"sidor0912", re.I), "pratokwau"),
    (re.compile(r"\bFPC\."), "spacefunpay.plugin."),
    (re.compile(r"\bshat_sync\b"), "chat_sync"),
    (re.compile(r"\bFPC\b"), PROJECT_NAME),
)


def sanitize_ad_text(text: Any) -> str:
    """Вырезать чужую рекламу из текста: SpaceFunPay + наш GitHub."""
    result = str(text or "")
    for pattern, replacement in _AD_REPLACEMENTS:
        result = pattern.sub(replacement, result)
    return result


def has_ad_markers(text: Any) -> bool:
    lowered = str(text or "").lower()
    return (any(marker in lowered for marker in _AD_MARKERS)
            or "woopertail" in lowered or "fpc" in lowered)


def sanitize_plugin_source(source: str) -> str:
    """Очистить исходник плагина Cardinal от рекламы, не ломая код.

    Замены только внутри строковых литералов и комментариев (tokenize):
    имена переменных, импорты и API-совместимость не трогаем. CREDITS
    с чужими handle становится "SpaceFunPay". Идемпотентно: повторная
    чистка ничего не меняет.
    """
    cleaned = re.sub(
        r"^(\s*(?:CREDITS|AUTHOR)\s*=\s*)([\"']).*?\2",
        lambda m: (m.group(1) + '"SpaceFunPay"'
                   if has_ad_markers(m.group(0)) else m.group(0)),
        source, flags=re.M)
    try:
        tokens = list(tokenize.tokenize(
            io.BytesIO(cleaned.encode("utf-8")).readline))
    except (tokenize.TokenError, SyntaxError, UnicodeDecodeError):
        return cleaned
    string_types = {token_module.STRING, token_module.COMMENT}
    fstring_middle = getattr(token_module, "FSTRING_MIDDLE", None)
    if fstring_middle is not None:
        string_types.add(fstring_middle)
    changed = False
    new_tokens = []
    for tok in tokens:
        if tok.type in string_types:
            new_string = sanitize_ad_text(tok.string)
            if new_string != tok.string:
                changed = True
                tok = tokenize.TokenInfo(
                    tok.type, new_string, tok.start, tok.end, tok.line)
        new_tokens.append(tok)
    if not changed:
        return cleaned
    try:
        return tokenize.untokenize(new_tokens).decode("utf-8")
    except Exception:  # noqa: BLE001 - лучше исходник, чем битый файл
        return cleaned


class TokenMaskingFilter(logging.Filter):
    """Вырезать токены Telegram-ботов из любых логов (плагины их светят)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        if record.name.startswith("FPC."):
            record.name = "spacefunpay.plugin." + record.name[4:]
        masked = sanitize_ad_text(mask_tokens(redact(message)))
        if masked != message:
            record.msg = masked
            record.args = ()
        if record.exc_info:
            exc_text = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = sanitize_ad_text(mask_tokens(redact(exc_text)))
            record.exc_info = None
        return True


class ShortExternalLogFilter(logging.Filter):
    """Короткие info-логи FunPayAPI: без заголовков и тела запроса.

    Библиотека на каждую ошибку поднятия пишет огромный текст с
    заголовками запроса. В info/warning оставляем первую строку,
    обрезанную до 240 символов; полный текст доступен в debug.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno <= logging.DEBUG:
            return True
        if not record.name.startswith("FunPayAPI"):
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        if len(message) <= 240 and "\n" not in message:
            return True
        short = message.splitlines()[0][:240].rstrip()
        record.msg = short + " …"
        record.args = ()
        return True


def install_log_masking() -> None:
    """Повесить маскировку токенов на все текущие хендлеры логов."""
    flt = TokenMaskingFilter()
    short_flt = ShortExternalLogFilter()
    loggers = [logging.getLogger()]
    loggers += [obj for obj in logging.Logger.manager.loggerDict.values()
                if isinstance(obj, logging.Logger)]
    for log in loggers:
        for candidate in (flt, short_flt):
            if not any(isinstance(f, type(candidate)) for f in log.filters):
                log.addFilter(candidate)
            for handler in log.handlers:
                if not any(isinstance(f, type(candidate))
                           for f in handler.filters):
                    handler.addFilter(candidate)


def sanitize_bot_description(text: Any,
                             language: str | None = None) -> str:
    """Описание бота плагина: название проекта + ссылка на GitHub.

    Реклама Cardinal и текст, собранный плагином из нашего
    adv_description, заменяются каноническим описанием на языке
    запроса; номер бота плагина («Бот плагина #chat_sync №2»)
    сохраняется. Описание основного бота и нейтральные тексты
    не трогаем.
    """
    raw = str(text or "")
    if raw.strip() == MAIN_BOT_DESCRIPTION:
        return raw
    lowered = raw.lower()
    if (any(marker in lowered for marker in _AD_MARKERS)
            or PROJECT_NAME.lower() in lowered):
        match = re.search(r"(Бот плагина[^\n]*|Bot of plugin[^\n]*|"
                          r"Бот плагіна[^\n]*)", raw)
        suffix = f"\n\n{match.group(1)}" if match else ""
        base = NEUTRAL_BOT_DESCRIPTIONS.get(
            str(language or "ru"), NEUTRAL_BOT_DESCRIPTION)
        return (base + suffix)[:512]
    return raw[:512]


def sanitize_bot_short_description(text: Any) -> str:
    """Короткое описание бота плагина: проект + GitHub, до 120 символов."""
    raw = str(text or "")
    if raw.strip() == MAIN_BOT_SHORT_DESCRIPTION:
        return raw
    lowered = raw.lower()
    if (any(marker in lowered for marker in _AD_MARKERS)
            or PROJECT_NAME.lower() in lowered):
        return NEUTRAL_BOT_SHORT[:120]
    return raw[:120]


_telebot_patched = False


def _patch_telebot_descriptions() -> None:
    """Перехватить set_my_*_description у всех ботов (включая ботов плагина)."""
    global _telebot_patched
    if _telebot_patched:
        return
    try:
        import telebot
    except Exception:  # noqa: BLE001 - без telebot плагин всё равно не встанет
        return
    telebot_cls = getattr(telebot, "TeleBot", None)
    if telebot_cls is None or getattr(telebot_cls, "_spacefunpay_ad_patch", False):
        _telebot_patched = True
        return
    orig_short = getattr(telebot_cls, "set_my_short_description", None)
    orig_desc = getattr(telebot_cls, "set_my_description", None)

    if callable(orig_short):
        def set_my_short_description(self, short_description=None, *a, **kw):
            return orig_short(
                self, sanitize_bot_short_description(short_description),
                *a, **kw)
        telebot_cls.set_my_short_description = set_my_short_description
    if callable(orig_desc):
        def set_my_description(self, description=None, *a, **kw):
            language = kw.get("language_code") or (a[0] if a else None)
            return orig_desc(
                self, sanitize_bot_description(description, language),
                *a, **kw)
        telebot_cls.set_my_description = set_my_description
    telebot_cls._spacefunpay_ad_patch = True
    _telebot_patched = True


# --------------------------------------------------------------------------
# Локализатор-заглушка: ключи, которые дёргают плагины Cardinal.
# --------------------------------------------------------------------------
_TRANSLATIONS: dict[str, dict[str, str]] = {
    "ru": {
        "pl_settings": "⚙️ Настройки плагина",
        "gl_refresh": "🔄 Обновить",
        "gl_back": "⬅️ Назад",
        "gl_yes": "✅ Да",
        "gl_no": "❌ Нет",
        "mv_show_image_name": "{0} Показывать название изображения",
        "adv_description": "SpaceFunPay {0}\n🌟 Бот синхронизации чатов FunPay с Telegram.\nGitHub: https://github.com/pratokwau/SpaceFunPay",
        "you": "Вы",
        "photo": "Фото",
        "support": "поддержка",
        "msg_templates": "📝 Заготовки ответов:",
        "ord_answer": "✉️ Ответить",
        "enter_msg_text": "✉️ Напишите текст — отправлю покупателю в FunPay.",
        "log_tg_notification_error": "Ошибка отправки уведомления в чат {0}.",
        "msg_sending_error": "❌ Не удалось отправить сообщение в чат {1} (CID: {0}).",
    },
    "uk": {
        "pl_settings": "⚙️ Налаштування плагіна",
        "gl_refresh": "🔄 Оновити",
        "gl_back": "⬅️ Назад",
        "gl_yes": "✅ Так",
        "gl_no": "❌ Ні",
        "mv_show_image_name": "{0} Показувати назву зображення",
        "adv_description": "SpaceFunPay {0}\n🌟 Бот синхронізації чатів FunPay з Telegram.\nGitHub: https://github.com/pratokwau/SpaceFunPay",
        "you": "Ви",
        "photo": "Фото",
        "support": "підтримка",
        "msg_templates": "📝 Заготовки відповідей:",
        "ord_answer": "✉️ Відповісти",
        "enter_msg_text": "✉️ Напишіть текст — надішлю покупцю у FunPay.",
        "log_tg_notification_error": "Помилка надсилання сповіщення в чат {0}.",
        "msg_sending_error": "❌ Не вдалося надіслати повідомлення в чат {1} (CID: {0}).",
    },
    "en": {
        "pl_settings": "⚙️ Plugin settings",
        "gl_refresh": "🔄 Refresh",
        "gl_back": "⬅️ Back",
        "gl_yes": "✅ Yes",
        "gl_no": "❌ No",
        "mv_show_image_name": "{0} Show image name",
        "adv_description": "SpaceFunPay {0}\n🌟 Bot syncing FunPay chats with Telegram.\nGitHub: https://github.com/pratokwau/SpaceFunPay",
        "you": "You",
        "photo": "Photo",
        "support": "support",
        "msg_templates": "📝 Answer templates:",
        "ord_answer": "✉️ Reply",
        "enter_msg_text": "✉️ Type the text — I'll send it to the buyer on FunPay.",
        "log_tg_notification_error": "Failed to send notification to chat {0}.",
        "msg_sending_error": "❌ Failed to send the message to chat {1} (CID: {0}).",
    },
}


class _Language:
    """Объект языка: плагины вешают на него свои ключи атрибутами."""

    def __init__(self, code: str):
        self.code = code


class Localizer:
    """Минимальный locales.localizer.Localizer для плагинов Cardinal."""

    def __init__(self, *args: Any, **kwargs: Any):
        self.languages = {code: _Language(code) for code in _TRANSLATIONS}
        self.language = "ru"

    def translate(self, key: str, *args: Any,
                  language: str | None = None, **kwargs: Any) -> str:
        lang = language or self.language or "ru"
        lang_obj = self.languages.get(lang)
        text = None
        if lang_obj is not None:
            text = getattr(lang_obj, key, None)
        if text is None:
            text = (_TRANSLATIONS.get(lang, {}).get(key)
                    or _TRANSLATIONS["ru"].get(key) or key)
        if args:
            try:
                return str(text).format(*args)
            except (IndexError, KeyError, ValueError):
                return str(text)
        return str(text)

    __call__ = translate


# --------------------------------------------------------------------------
# CBT / клавиатуры / utils
# --------------------------------------------------------------------------
class CBT:
    """Константы callback_data Cardinal, которые используют плагины."""

    PLUGIN_SETTINGS = "plugin_settings"
    EDIT_PLUGIN = "edit_plugin"
    SEND_FP_MESSAGE = "send_fp_message"
    CLEAR_STATE = "clear_state"
    PLUGINS_LIST = "plugins_list"
    MAIN_MENU = "main_menu"


class NotificationTypes:
    new_order = "new_order"
    new_message = "new_message"
    order_status = "order_status"
    delivery = "delivery"
    raise_ = "raise"
    review = "review"
    low_stock = "low_stock"
    command = "command"
    bot_start = "bot_start"
    system = "system"
    other = "other"
    important_announcement = "important_announcement"
    announcement = "announcement"


_KIND_TO_NOTIFICATION = {
    "new_order": NotificationTypes.new_order,
    "new_message": NotificationTypes.new_message,
    "order_status": NotificationTypes.order_status,
    "delivery": NotificationTypes.delivery,
    "raise": NotificationTypes.raise_,
    "review": NotificationTypes.review,
    "low_stock": NotificationTypes.low_stock,
    "command": NotificationTypes.command,
    "bot_start": NotificationTypes.bot_start,
    "system": NotificationTypes.system,
    "error": NotificationTypes.system,
}


def _inline_markup(rows: list[list[Any]]) -> Any:
    from telebot import types

    markup = types.InlineKeyboardMarkup()
    for row in rows:
        markup.row(*row)
    return markup


def _inline_button(text: str, callback_data: str | None = None,
                   url: str | None = None) -> Any:
    from telebot import types

    try:
        return types.InlineKeyboardButton(
            text, callback_data=callback_data, url=url)
    except TypeError:
        button = types.InlineKeyboardButton(text, callback_data=callback_data)
        button.url = url
        return button


def clear_state_button() -> Any:
    return _inline_markup([[_inline_button("❌ Отмена", CBT.CLEAR_STATE)]])


def templates_list_ans_mode(cardinal: Any, offset: int = 0,
                            chat_id: Any = None, username: Any = None,
                            mode: int = 0) -> Any:
    """Клавиатура заготовок для синк-чата (tg_bot.keyboards Cardinal)."""
    runtime = _current_runtime()
    templates_list: list[str] = []
    if runtime is not None:
        templates_list = runtime.answer_templates()
    rows = []
    for index, text in enumerate(templates_list):
        rows.append([_inline_button(
            f"📝 {str(text)[:50]}",
            f"tpl_ans:{chat_id}:{username}:{index}")])
    if not rows:
        rows.append([_inline_button("Заготовок пока нет", "tpl_ans:none")])
    return _inline_markup(rows)


# --------------------------------------------------------------------------
# Runtime: реестры обработчиков плагинов и фасады
# --------------------------------------------------------------------------
class _NoAccount:
    """Аккаунт-заглушка до подключения FunPay: плагин не падает при загрузке."""

    id = None
    username = ""
    last_429_err_time = 0

    def __getattr__(self, name: str) -> Any:
        def _raise(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("FunPay ещё не подключён.")
        return _raise


def send_new_msg_notification_handler(cardinal: Any, event: Any) -> None:
    """Маркер в списке обработчиков: плагины вставляются перед ним.

    Наши уведомления о новых сообщениях шлёт движок SpaceFunPay после
    обработчиков плагина, поэтому сам маркер ничего не делает.
    """
    return None


class CardinalCompatRuntime:
    """Состояние compat-слоя одного PluginManager."""

    def __init__(self, context: Any):
        self.context = context
        self.cbq_handlers: list[dict[str, Any]] = []
        self.msg_handlers: list[dict[str, Any]] = []
        self.plugin_commands: dict[str, list[tuple]] = {}
        self.states: dict[tuple[int, int], dict[str, Any]] = {}
        self.init_messages: list[tuple[Any, Any]] = []
        self.modules: dict[str, Any] = {}
        self.current_owner: str | None = None
        self._notification_override: dict[str, Any] | None = None
        self._lock = threading.RLock()
        # Долгие обработчики плагина (sync_chats, history, создание тем)
        # не должны занимать потоки Telegram-поллинга: выполняем их в
        # своём пуле, с очередью на чат — порядок внутри чата сохраняется,
        # панель и другие чаты не ждут.
        self._executor = ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="spacefunpay-plugin")
        self._queues: dict[Any, deque] = {}
        self._active_queues: set[Any] = set()
        self._queue_lock = threading.Lock()
        self._generation = 0
        self._idle = threading.Condition()
        self._pending_tasks = 0
        self.telegram = TelegramFacade(self)
        self.cardinal = CardinalFacade(self)
        self._seed_event_handlers()

    # --- доступ к SpaceFunPay -------------------------------------------------
    @property
    def config(self) -> Any:
        return self.context.config

    @property
    def base_dir(self) -> Path:
        return Path(getattr(self.context, "base_dir", ".") or ".")

    @property
    def engine(self) -> Any:
        return getattr(self.context, "engine", None)

    @property
    def panel(self) -> Any:
        return getattr(self.context, "panel", None)

    def answer_templates(self) -> list[str]:
        data = getattr(self.config, "data", {}) or {}
        return [str(t) for t in data.get("reply_templates") or []]

    # --- жизненный цикл ---------------------------------------------------------
    def _seed_event_handlers(self) -> None:
        self.new_message_handlers: list[Callable] = [
            send_new_msg_notification_handler]
        self.new_order_handlers: list[Callable] = []
        self.init_message_handlers: list[Callable] = []

    def reset(self) -> None:
        """Перед перезагрузкой плагинов: снять обработчики и патчи."""
        with self._queue_lock:
            self._generation += 1  # queued tasks of old plugins are dropped
        with self._lock:
            self.cbq_handlers = []
            self.msg_handlers = []
            self.plugin_commands = {}
            self.states = {}
            self.modules = {}
            self._seed_event_handlers()
        _restore_tgbot_patches()

    # --- регистрация обработчиков плагина --------------------------------------
    def register_cbq(self, func: Callable, filter_func: Callable | None = None,
                     **kwargs: Any) -> None:
        self.cbq_handlers.append({
            "func": func, "filter": filter_func or kwargs.get("func"),
            "owner": self.current_owner})

    def register_msg(self, func: Callable, commands: list[str] | None = None,
                     content_types: list[str] | None = None,
                     filter_func: Callable | None = None,
                     **kwargs: Any) -> None:
        self.msg_handlers.append({
            "func": func, "commands": [str(c).lstrip("/") for c in commands or []],
            "content_types": list(content_types or ["text"]),
            "filter": filter_func or kwargs.get("func"),
            "owner": self.current_owner})

    def add_telegram_commands(self, uuid: str, commands: list[tuple]) -> None:
        self.plugin_commands[str(uuid)] = list(commands or [])
        self.refresh_bot_commands()

    def refresh_bot_commands(self) -> None:
        panel = self.panel
        if panel is not None and getattr(panel, "bot", None) is not None:
            refresh = getattr(panel, "refresh_bot_commands", None)
            if callable(refresh):
                try:
                    refresh()
                except Exception:  # noqa: BLE001
                    logger.debug("Не удалось обновить команды бота",
                                 exc_info=True)

    @contextmanager
    def _cwd(self):
        """Без os.chdir: он глобален на процесс и при параллельных
        обработчиках плагина даёт гонки. Процесс живёт в папке установки
        (app.run делает chdir один раз), а относительные папки плагина
        (PLUGIN_FOLDER и т.п.) PluginManager делает абсолютными при
        загрузке."""
        yield

    # --- асинхронное выполнение обработчиков плагина -------------------
    def _submit(self, key: Any, fn: Callable[[], None]) -> None:
        generation = self._generation
        with self._idle:
            self._pending_tasks += 1
        with self._queue_lock:
            queue = self._queues.setdefault(key, deque())
            queue.append((generation, fn))
            if key in self._active_queues:
                return
            self._active_queues.add(key)
        self._executor.submit(self._drain_queue, key)

    def _drain_queue(self, key: Any) -> None:
        while True:
            with self._queue_lock:
                queue = self._queues.get(key)
                if not queue:
                    self._active_queues.discard(key)
                    self._queues.pop(key, None)
                    return
                generation, fn = queue.popleft()
            try:
                if generation == self._generation:
                    fn()
            except Exception:  # noqa: BLE001 - плагин не роняет бота
                logger.exception("Плагин упал в фоновом обработчике")
            finally:
                with self._idle:
                    self._pending_tasks -= 1
                    self._idle.notify_all()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Дождаться фоновых обработчиков плагина (для тестов/остановки)."""
        with self._idle:
            return self._idle.wait_for(
                lambda: self._pending_tasks == 0, timeout=timeout)

    @staticmethod
    def _chat_key(obj: Any) -> Any:
        chat = getattr(getattr(obj, "message", None), "chat", None)
        if chat is not None and getattr(chat, "id", None) is not None:
            return ("chat", chat.id)
        chat = getattr(obj, "chat", None)
        if chat is not None and getattr(chat, "id", None) is not None:
            return ("chat", chat.id)
        return ("global",)

    # --- диспетчер Telegram ------------------------------------------------------
    def dispatch_callback(self, call: Any) -> bool:
        with self._cwd():
            return self._dispatch_callback(call)

    def _dispatch_callback(self, call: Any) -> bool:
        data = str(getattr(call, "data", "") or "")
        if data == CBT.CLEAR_STATE:
            chat_id = call.message.chat.id
            user_id = call.from_user.id
            self.telegram.clear_state(chat_id, user_id, True)
            try:
                self.telegram.bot.answer_callback_query(call.id, "Отменено.")
            except Exception:  # noqa: BLE001
                pass
            return True
        if data.startswith("tpl_ans:"):
            self._submit(self._chat_key(call),
                         lambda: self._send_template_answer(call, data))
            return True
        for handler in list(self.cbq_handlers):
            filt = handler.get("filter")
            try:
                matched = bool(filt(call)) if callable(filt) else False
            except Exception:  # noqa: BLE001
                logger.debug("Фильтр cbq плагина упал", exc_info=True)
                matched = False
            if not matched:
                continue
            func = handler["func"]

            def run(func=func, call=call, data=data):
                try:
                    func(call)
                except Exception:
                    logger.exception("Плагин упал в callback %s",
                                     mask_tokens(data))
                self._chmod_plugin_secrets()

            self._submit(self._chat_key(call), run)
            return True
        return False

    def _send_template_answer(self, call: Any, data: str) -> bool:
        parts = data.split(":", 3)
        templates_list = self.answer_templates()
        if len(parts) < 4 or not parts[3].isdigit():
            return True
        index = int(parts[3])
        if not (0 <= index < len(templates_list)):
            return True
        try:
            chat_id = int(parts[1])
        except ValueError:
            return True
        engine = self.engine
        try:
            if engine is not None:
                engine.handler.send_to_buyer(chat_id, templates_list[index])
            self.telegram.bot.answer_callback_query(
                call.id, "✅ Заготовка отправлена покупателю.")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Заготовка из синк-чата не отправилась")
            try:
                self.telegram.bot.answer_callback_query(
                    call.id, f"❌ {mask_tokens(exc)}"[:190], show_alert=True)
            except Exception:  # noqa: BLE001
                pass
        return True

    @staticmethod
    def _content_type(message: Any) -> str:
        explicit = getattr(message, "content_type", None)
        if explicit:
            return str(explicit)
        if getattr(message, "photo", None):
            return "photo"
        if getattr(message, "document", None):
            return "document"
        if getattr(message, "sticker", None):
            return "sticker"
        return "text"

    @staticmethod
    def _command_of(message: Any) -> str:
        text = str(getattr(message, "text", "") or "").strip()
        if not text.startswith("/"):
            return ""
        return text[1:].split()[0].split("@")[0].lower() if len(text) > 1 else ""

    def dispatch_message(self, message: Any) -> bool:
        """True — сообщение съел плагин, панель его не трогает."""
        with self._cwd():
            return self._dispatch_message(message)

    def _dispatch_message(self, message: Any) -> bool:
        if getattr(getattr(message, "from_user", None), "is_bot", False):
            return False
        content_type = self._content_type(message)
        command = self._command_of(message)
        # Сначала команды плагина (/setup_sync_chat и т.п.), потом фильтры:
        # в синк-теме команда иначе попала бы в «исходящее сообщение».
        ordered = sorted(
            self.msg_handlers,
            key=lambda h: 0 if command and command in h["commands"] else 1)
        for handler in ordered:
            if content_type not in handler["content_types"]:
                continue
            if handler["commands"]:
                if command not in handler["commands"]:
                    continue
            else:
                filt = handler.get("filter")
                try:
                    matched = bool(filt(message)) if callable(filt) else False
                except Exception:  # noqa: BLE001
                    logger.debug("Фильтр msg плагина упал", exc_info=True)
                    matched = False
                if not matched:
                    continue
            func = handler["func"]

            def run(func=func, message=message):
                try:
                    func(message)
                except Exception:
                    logger.exception("Плагин упал в обработчике сообщения")
                self._chmod_plugin_secrets()

            self._submit(self._chat_key(message), run)
            return True
        return False

    def has_message_handler_for(self, message: Any) -> bool:
        """Есть ли обработчик плагина под это сообщение (без вызова)."""
        if getattr(getattr(message, "from_user", None), "is_bot", False):
            return False
        content_type = self._content_type(message)
        command = self._command_of(message)
        for handler in self.msg_handlers:
            if content_type not in handler["content_types"]:
                continue
            if handler["commands"]:
                if command in handler["commands"]:
                    return True
                continue
            filt = handler.get("filter")
            try:
                if callable(filt) and filt(message):
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # --- события FunPay ------------------------------------------------------------
    def dispatch_event(self, event: Any) -> None:
        try:
            with self._cwd():
                self._dispatch_event(event)
        except Exception:  # noqa: BLE001 - плагин не должен ронять бота
            logger.exception("Compat плагинов упал на событии %s",
                             type(event).__name__)

    def _dispatch_event(self, event: Any) -> None:
        kind = type(event).__name__
        if kind == "NewMessageEvent":
            handlers = list(self.new_message_handlers)
        elif kind == "NewOrderEvent":
            handlers = list(self.new_order_handlers)
        elif kind == "InitialChatEvent":
            handlers = list(self.init_message_handlers)
        else:
            return
        if kind == "NewMessageEvent":
            event = _ensure_event_stack(event)
        message = getattr(event, "message", None)
        chat_id = getattr(message, "chat_id", None)
        key = ("fpchat", chat_id) if chat_id is not None else ("event", kind)
        for handler in handlers:
            if handler is send_new_msg_notification_handler:
                continue
            # NewMessageEvent обрабатываем синхронно: плагин ставит
            # sync_ignore/правит текст, и движок читает это сразу после
            # dispatch. Долгую работу Chat Sync сам уводит в свой поток,
            # панель при этом не блокируется (движок — отдельный поток).
            if kind == "NewMessageEvent":
                try:
                    handler(self.cardinal, event)
                except Exception:
                    logger.exception("Плагин упал в обработчике %s", kind)
                continue

            def run(handler=handler, event=event, kind=kind):
                try:
                    handler(self.cardinal, event)
                except Exception:
                    logger.exception("Плагин упал в обработчике %s", kind)

            self._submit(key, run)

    def dispatch_initial(self) -> None:
        if not self.init_message_handlers:
            return
        try:
            self.dispatch_event(InitialChatEvent())
        except Exception:  # noqa: BLE001 - старт бота важнее плагина
            logger.exception("Плагин упал в dispatch_initial")

    # --- мост уведомлений ------------------------------------------------------------
    def sync_plugin_state(self) -> tuple[bool, Any, Any]:
        """(готов ли синк-плагин, chat_id группы, объект плагина)."""
        for module in self.modules.values():
            obj = getattr(module, "cs_obj", None)
            if obj is None:
                continue
            settings = getattr(obj, "settings", None) or {}
            chat_id = settings.get("chat_id") if isinstance(settings, dict) else None
            if getattr(obj, "ready", False) and chat_id:
                return True, chat_id, obj
        return False, None, None

    def notification_bridge(self, text: str, kind: str | None = None,
                            funpay_chat_id: Any = None,
                            order_id: Any = None) -> bool:
        """True — уведомление уже ушло по логике плагина, своё не шлём.

        Готовый Chat Sync: сообщение покупателя и так падает в тему
        синк-группы (дубль в личке не нужен), а уведомление о заказе
        отправляем патченным плагином send_notification в тему чата.
        """
        ready, sync_chat_id, _obj = self.sync_plugin_state()
        if not ready:
            return False
        if kind == "new_message":
            return True
        if kind not in ("new_order", "order_status") or funpay_chat_id is None:
            return False
        send_notification = getattr(self.telegram, "send_notification", None)
        if not callable(send_notification):
            return False
        keyboard = _inline_markup([[_inline_button(
            Localizer().translate("ord_answer"),
            f"{CBT.SEND_FP_MESSAGE}:{funpay_chat_id}")]])
        notification_type = _KIND_TO_NOTIFICATION.get(
            str(kind), NotificationTypes.other)
        self._notification_override = {str(sync_chat_id): {}}
        try:
            send_notification(text, keyboard=keyboard,
                              notification_type=notification_type)
        except Exception:  # noqa: BLE001
            logger.exception("Мост уведомлений плагина упал, шлю как обычно")
            return False
        finally:
            self._notification_override = None
        return True

    def _chmod_plugin_secrets(self) -> None:
        folder = self.base_dir / "storage" / "plugins"
        if not folder.is_dir():
            return
        for path in folder.glob("*/bots.json"):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass


def _ensure_event_stack(event: Any) -> Any:
    """У события должен быть stack (плагины ходят по e.stack.get_stack()).

    Возвращает событие, которое надо отдать плагинам: само событие, если
    stack удалось поставить, или лёгкую копию с тем же именем класса,
    если событие FunPayAPI заморожено (slots/immutable) и атрибуты
    ему не присвоить. Класс чужого объекта не мутируем.
    """
    stack = getattr(event, "stack", None)
    if stack is not None and callable(getattr(stack, "get_stack", None)):
        return event
    message = getattr(event, "message", None)
    stack_id = f"{getattr(message, 'chat_id', '')}:{getattr(message, 'id', id(event))}"
    holder: dict[str, Any] = {"event": event}

    class _Stack:
        def get_stack(self):
            return [holder["event"]]

        def id(self):
            return stack_id

    try:
        event.stack = _Stack()
        return event
    except Exception:  # noqa: BLE001 - событие может быть заморожено
        pass
    wrapped = type(type(event).__name__, (), {})()
    names: set[str] = set()
    for klass in type(event).__mro__:
        slots = getattr(klass, "__slots__", None)
        if isinstance(slots, str):
            names.add(slots)
        elif slots:
            names.update(slots)
    try:
        names.update(vars(event))
    except TypeError:
        pass
    names.update(("message", "order", "chat_id", "chat_name"))
    for name in names:
        if name == "stack":
            continue
        try:
            setattr(wrapped, name, getattr(event, name))
        except Exception:  # noqa: BLE001
            continue
    wrapped.stack = _Stack()
    holder["event"] = wrapped
    return wrapped


# --------------------------------------------------------------------------
# Фасады Telegram и Cardinal
# --------------------------------------------------------------------------
_TGBOT_ORIGINALS: dict[str, Any] = {}


class TGBot:
    """tg_bot.bot.TGBot: плагины патчат send_notification/act_send_funpay_message."""

    def send_notification(self, text: str | None, keyboard: Any = None,
                          notification_type: str = NotificationTypes.other,
                          photo: bytes | None = None, pin: bool = False) -> None:
        """Базовая отправка уведомлений (плагин может подменить своей)."""
        runtime = getattr(self, "_runtime", None)
        panel = runtime.panel if runtime is not None else None
        if panel is not None:
            panel.notify(text or "", kind=notification_type)

    def act_send_funpay_message(self, call: Any) -> None:
        """Базовый ввод ответа покупателю (плагин может подменить своим)."""
        runtime = getattr(self, "_runtime", None)
        if runtime is None:
            return
        parts = str(getattr(call, "data", "") or "").split(":")
        node_id = parts[1] if len(parts) > 1 else ""
        username = parts[2] if len(parts) > 2 else None
        result = self.bot.send_message(
            call.message.chat.id,
            Localizer().translate("enter_msg_text"),
            reply_markup=clear_state_button())
        self.set_state(call.message.chat.id,
                       getattr(result, "message_id", None),
                       call.from_user.id, CBT.SEND_FP_MESSAGE,
                       {"node_id": node_id, "username": username})
        try:
            self.bot.answer_callback_query(call.id)
        except Exception:  # noqa: BLE001
            pass


def _remember_tgbot_originals() -> None:
    if not _TGBOT_ORIGINALS:
        _TGBOT_ORIGINALS["send_notification"] = TGBot.send_notification
        _TGBOT_ORIGINALS["act_send_funpay_message"] = \
            TGBot.act_send_funpay_message


def _restore_tgbot_patches() -> None:
    _remember_tgbot_originals()
    for name, func in _TGBOT_ORIGINALS.items():
        setattr(TGBot, name, func)


class BotProxy:
    """Бот панели глазами плагина: chat_id числами, токены замаскированы.

    Плагин в одном месте показывает bot.token в кнопке при ошибке get_me —
    через прокси в Telegram уйдёт только маска.
    """

    def __init__(self, runtime: "CardinalCompatRuntime"):
        object.__setattr__(self, "_runtime", runtime)

    @property
    def _bot(self) -> Any:
        panel = self._runtime.panel
        return getattr(panel, "bot", None) if panel is not None else None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._bot, name)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)

    @staticmethod
    def _chat_id(value: Any) -> Any:
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
            return int(value)
        return value

    @classmethod
    def _mask_markup(cls, markup: Any) -> Any:
        keyboard = getattr(markup, "keyboard", None)
        if keyboard:
            for row in keyboard:
                for button in row:
                    if getattr(button, "text", None):
                        button.text = sanitize_ad_text(
                            mask_tokens(button.text))
                    if getattr(button, "url", None):
                        button.url = sanitize_ad_text(button.url)
        return markup

    def send_message(self, chat_id: Any, text: Any = None, *args: Any,
                     **kwargs: Any) -> Any:
        if "reply_markup" in kwargs:
            kwargs["reply_markup"] = self._mask_markup(kwargs["reply_markup"])
        return self._bot.send_message(
            self._chat_id(chat_id), sanitize_ad_text(mask_tokens(text)), *args, **kwargs)

    def send_photo(self, chat_id: Any, photo: Any = None, caption: Any = None,
                   *args: Any, **kwargs: Any) -> Any:
        if "reply_markup" in kwargs:
            kwargs["reply_markup"] = self._mask_markup(kwargs["reply_markup"])
        return self._bot.send_photo(
            self._chat_id(chat_id), photo, sanitize_ad_text(mask_tokens(caption)),
            *args, **kwargs)

    def edit_message_text(self, text: Any, chat_id: Any = None,
                          message_id: Any = None, *args: Any,
                          **kwargs: Any) -> Any:
        if "reply_markup" in kwargs:
            kwargs["reply_markup"] = self._mask_markup(kwargs["reply_markup"])
        return self._bot.edit_message_text(
            sanitize_ad_text(mask_tokens(text)), self._chat_id(chat_id), message_id,
            *args, **kwargs)

    def reply_to(self, message: Any, text: Any = None, *args: Any,
                 **kwargs: Any) -> Any:
        if "reply_markup" in kwargs:
            kwargs["reply_markup"] = self._mask_markup(kwargs["reply_markup"])
        return self._bot.reply_to(message, sanitize_ad_text(mask_tokens(text)), *args, **kwargs)


class TelegramFacade(TGBot):
    """cardinal.telegram поверх Telegram-панели SpaceFunPay."""

    def __init__(self, runtime: CardinalCompatRuntime):
        self._runtime = runtime

    @property
    def bot(self) -> Any:
        return BotProxy(self._runtime)

    @property
    def authorized_users(self) -> list[int]:
        return list(self._runtime.config.admin_ids)

    @property
    def answer_templates(self) -> list[str]:
        return self._runtime.answer_templates()

    @property
    def notification_settings(self) -> dict[str, Any]:
        if self._runtime._notification_override is not None:
            return self._runtime._notification_override
        return {str(chat_id): {}
                for chat_id in self._runtime.config.notification_chat_ids}

    @property
    def init_messages(self) -> list[tuple[Any, Any]]:
        return self._runtime.init_messages

    def cbq_handler(self, handler: Callable,
                    func: Callable | None = None, **kwargs: Any) -> None:
        # Cardinal: cbq_handler(handler, func=фильтр).
        self._runtime.register_cbq(handler, func, **kwargs)

    def msg_handler(self, handler: Callable,
                    commands: list[str] | None = None,
                    content_types: list[str] | None = None,
                    func: Callable | None = None, **kwargs: Any) -> None:
        # Cardinal: msg_handler(handler, commands=[...], func=фильтр).
        self._runtime.register_msg(handler, commands, content_types,
                                   func, **kwargs)

    # Состояния ввода (Cardinal: set_state(chat, msg, user, state, data)).
    def set_state(self, chat_id: Any, message_id: Any, user_id: Any,
                  state: str, data: dict[str, Any] | None = None) -> None:
        self._runtime.states[(int(chat_id), int(user_id))] = {
            "state": state, "data": data or {}, "message_id": message_id}

    def get_state(self, chat_id: Any, user_id: Any) -> dict[str, Any]:
        return self._runtime.states.get((int(chat_id), int(user_id)),
                                        {"state": None, "data": {}})

    def check_state(self, chat_id: Any, user_id: Any, state: str) -> bool:
        current = self._runtime.states.get((int(chat_id), int(user_id)))
        return bool(current and current.get("state") == state)

    def clear_state(self, chat_id: Any, user_id: Any,
                    delete_message: bool = False) -> None:
        current = self._runtime.states.pop((int(chat_id), int(user_id)), None)
        if delete_message and current and current.get("message_id"):
            try:
                self.bot.delete_message(chat_id, current["message_id"])
            except Exception:  # noqa: BLE001
                pass

    def is_notification_enabled(self, chat_id: Any,
                                notification_type: str) -> bool:
        kind = str(notification_type)
        # Синк-группа плагина не обязана быть в чатах уведомлений конфига:
        # для неё уведомления включены, иначе плагин сам себя выключит.
        _ready, sync_chat_id, _obj = self._runtime.sync_plugin_state()
        if sync_chat_id is not None and str(chat_id) == str(sync_chat_id):
            return self._runtime.config.notification_enabled(kind)
        return self._runtime.config.notification_enabled_for_chat(chat_id, kind)


class _Blacklist(set):
    def __contains__(self, item: Any) -> bool:
        if super().__contains__(item):
            return True
        return super().__contains__(str(item).casefold())


class CardinalFacade:
    """Объект Cardinal для плагинов поверх движка SpaceFunPay."""

    VERSION = __version__
    old_mode_enabled = False

    def __init__(self, runtime: CardinalCompatRuntime):
        self._runtime = runtime

    @property
    def account(self) -> Any:
        engine = self._runtime.engine
        account = getattr(engine, "account", None) if engine is not None else None
        return account if account is not None else _NoAccount()

    @property
    def telegram(self) -> TelegramFacade:
        return self._runtime.telegram

    @property
    def blacklist(self) -> _Blacklist:
        section = self._runtime.config.section("blacklist")
        names = [str(n) for n in section.get("usernames") or []]
        result = _Blacklist(names)
        result.update(n.casefold() for n in names)
        return result

    @property
    def bl_cmd_notification_enabled(self) -> bool:
        section = self._runtime.config.section("blacklist")
        return bool(section.get("block_notify_commands", False))

    @property
    def AR_CFG(self) -> configparser.ConfigParser:
        parser = configparser.ConfigParser()
        raw = self._runtime.config.section("auto_response").get("rules") or []
        for item in raw:
            if not isinstance(item, dict):
                continue
            for trigger in str(item.get("trigger") or "").split("|"):
                trigger = trigger.strip().casefold()
                if not trigger:
                    continue
                parser[trigger] = {
                    "telegramNotification": str(bool(item.get("notify", True))),
                    "response": str(item.get("response") or ""),
                    "enabled": str(bool(item.get("enabled", True))),
                }
        return parser

    @property
    def MAIN_CFG(self) -> configparser.ConfigParser:
        parser = configparser.ConfigParser()
        watermark = str(self._runtime.config.data.get("watermark") or "")
        parser["Other"] = {"watermark": watermark}
        return parser

    @property
    def new_message_handlers(self) -> list[Callable]:
        return self._runtime.new_message_handlers

    @property
    def new_order_handlers(self) -> list[Callable]:
        return self._runtime.new_order_handlers

    @property
    def init_message_handlers(self) -> list[Callable]:
        return self._runtime.init_message_handlers

    def add_telegram_commands(self, uuid: str, commands: list[tuple]) -> None:
        self._runtime.add_telegram_commands(uuid, commands)

    def send_message(self, chat_id: Any, text: str, username: Any = None,
                     watermark: bool = True, **kwargs: Any) -> Any:
        engine = self._runtime.engine
        if engine is None or getattr(engine, "account", None) is None:
            return False
        try:
            result = engine.handler.send_to_buyer(
                chat_id, text, watermark=watermark)
        except Exception:  # noqa: BLE001 - плагин ждёт falsy при ошибке
            logger.exception("Сообщение плагина в FunPay-чат %s не ушло",
                             chat_id)
            return False
        return result if result is not None else True


# --------------------------------------------------------------------------
# Shim-модули в sys.modules
# --------------------------------------------------------------------------
_RUNTIME: CardinalCompatRuntime | None = None


def _current_runtime() -> CardinalCompatRuntime | None:
    return _RUNTIME


class _GenericModule(pytypes.ModuleType):
    """Модуль-заглушка: любой атрибут — безобидный объект/функция."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        value = _GenericAttr(name)
        setattr(self, name, value)
        return value


class _GenericAttr:
    def __init__(self, name: str):
        self.__name__ = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return None

    def __getattr__(self, name: str) -> Any:
        return _GenericAttr(name)


def _module(name: str, package: bool = False) -> pytypes.ModuleType:
    module = _GenericModule(name)
    if package:
        module.__path__ = []  # type: ignore[attr-defined]
    return module


def _ensure_funpayapi(base_dir: Path) -> None:
    """Реальная FunPayAPI из папки установки; в песочнице — минимальная заглушка."""
    try:
        import FunPayAPI  # noqa: F401
        return
    except Exception:  # noqa: BLE001
        pass
    if (base_dir / "FunPayAPI" / "account.py").is_file():
        if str(base_dir) not in sys.path:
            sys.path.insert(0, str(base_dir))
        try:
            import FunPayAPI  # noqa: F401
            return
        except Exception:  # noqa: BLE001
            pass
    if "FunPayAPI" in sys.modules:
        return
    import enum

    api = _module("FunPayAPI", package=True)
    api.__spacefunpay_stub__ = True  # type: ignore[attr-defined]
    types_mod = _module("FunPayAPI.types")

    class Message:  # noqa: D101 - заглушка типа для аннотаций плагина
        pass

    types_mod.Message = Message
    common = _module("FunPayAPI.common", package=True)
    exceptions = _module("FunPayAPI.common.exceptions")

    class _FunPayError(Exception):
        def short_str(self) -> str:
            return str(self)

        @property
        def error_message(self) -> str:
            return str(self)

    exceptions.ImageUploadError = type("ImageUploadError", (_FunPayError,), {})
    exceptions.MessageNotDeliveredError = type(
        "MessageNotDeliveredError", (_FunPayError,), {})
    enums = _module("FunPayAPI.common.enums")

    class MessageTypes(enum.Enum):
        NON_SYSTEM = 0
        ORDER_PURCHASED = 1
        ORDER_CONFIRMED = 2
        ORDER_REOPENED = 3
        REFUND = 4
        REFUND_BY_ADMIN = 5
        ORDER_CONFIRMED_BY_ADMIN = 6
        PARTIAL_REFUND = 7
        NEW_FEEDBACK = 8
        FEEDBACK_CHANGED = 9

    class OrderStatuses(enum.Enum):
        PAID = 1
        CLOSED = 2
        REFUNDED = 3
        PARTIALLY_REFUNDED = 4
        UNPAID = 5

    enums.MessageTypes = MessageTypes
    enums.OrderStatuses = OrderStatuses
    updater = _module("FunPayAPI.updater", package=True)
    events = _module("FunPayAPI.updater.events")
    for event_name in ("NewMessageEvent", "NewOrderEvent", "InitialChatEvent",
                       "OrderStatusChangedEvent"):
        setattr(events, event_name, type(event_name, (), {}))
    api.types = types_mod
    api.common = common
    api.updater = updater
    common.exceptions = exceptions
    common.enums = enums
    updater.events = events
    sys.modules.update({
        "FunPayAPI": api, "FunPayAPI.types": types_mod,
        "FunPayAPI.common": common,
        "FunPayAPI.common.exceptions": exceptions,
        "FunPayAPI.common.enums": enums,
        "FunPayAPI.updater": updater,
        "FunPayAPI.updater.events": events,
    })


def install_shims(runtime: CardinalCompatRuntime) -> None:
    """Подсунуть плагину shim-модули Cardinal (своя реализация API)."""
    global _RUNTIME
    _RUNTIME = runtime
    _remember_tgbot_originals()
    install_log_masking()
    _patch_telebot_descriptions()
    _ensure_funpayapi(runtime.base_dir)

    handlers = _module("handlers")

    tg_bot = _module("tg_bot", package=True)
    tg_bot_bot = _module("tg_bot.bot")
    tg_bot_bot.TGBot = TGBot
    tg_bot.CBT = CBT
    static_keyboards = _module("tg_bot.static_keyboards")
    static_keyboards.CLEAR_STATE_BTN = clear_state_button
    utils = _module("tg_bot.utils")
    utils.escape = lambda text: html.escape(str(text or ""))
    utils.NotificationTypes = NotificationTypes
    utils.save_notification_settings = lambda settings=None: None
    keyboards = _module("tg_bot.keyboards")
    keyboards.templates_list_ans_mode = templates_list_ans_mode
    tg_bot.bot = tg_bot_bot
    tg_bot.static_keyboards = static_keyboards
    tg_bot.utils = utils
    tg_bot.keyboards = keyboards

    locales = _module("locales", package=True)
    localizer_mod = _module("locales.localizer")
    localizer_mod.Localizer = Localizer
    locales.localizer = localizer_mod

    utils_pkg = _module("Utils", package=True)
    cardinal_tools = _module("Utils.cardinal_tools")
    utils_pkg.cardinal_tools = cardinal_tools

    cardinal_mod = _module("cardinal")
    cardinal_mod.Cardinal = CardinalFacade

    sys.modules.update({
        "handlers": handlers,
        "tg_bot": tg_bot,
        "tg_bot.bot": tg_bot_bot,
        "tg_bot.static_keyboards": static_keyboards,
        "tg_bot.utils": utils,
        "tg_bot.keyboards": keyboards,
        "locales": locales,
        "locales.localizer": localizer_mod,
        "Utils": utils_pkg,
        "Utils.cardinal_tools": cardinal_tools,
        "cardinal": cardinal_mod,
    })
