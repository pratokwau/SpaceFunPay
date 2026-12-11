"""Нативная синхронизация чатов FunPay с Telegram-группой-форумом.

Собственная реализация SpaceFunPay (без чужого плагина и compat-хаков):
на каждый FunPay-чат — тема форума, сообщения покупателя/продавца/бота и
системные события падают в тему, ответ админа в теме уходит покупателю.

Надёжность: вся долгая работа — в пуле потоков с очередью на чат, панель
не блокируется; ошибки Telegram/FunPay логируются коротко и бота не
роняют; flood control Telegram (429 + retry_after) уважается паузами и
ротацией дополнительных ботов. Основной бот работает сам по себе,
дополнительные боты — опциональный пул для скорости отправки в группу.

Данные: ``storage/chat_sync/{settings,threads,bots}.json`` (токены —
права 600). При первом старте подхватываются данные старого плагина
Chat Sync из ``storage/plugins/<UUID>/``, чтобы группа, темы и боты
сохранились и темы не пересоздавались.
"""
from __future__ import annotations

import html
import io
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import (
    GITHUB_SHORT,
    GITHUB_URL,
    MAIN_BOT_DESCRIPTION,
    MAIN_BOT_SHORT_DESCRIPTION,
    PROJECT_NAME,
    apply_bot_descriptions,
    templates,
)
from .ai_chat import (AI_OFF_TEXT, AI_ON_TEXT, parse_ai_toggle,
                      with_signature)

logger = logging.getLogger("spacefunpay.chat_sync")

OLD_PLUGIN_UUID = "745ed27e-3196-47c3-9483-e382c09fd2d8"
SPECIAL_SYMBOL = "⁢"  # невидимый маркер заготовок/эха старого плагина

# У доп-ботов синхронизации то же описание, что у головного бота:
# название проекта + GitHub, short и полное совпадают дословно.
SYNC_BOT_SHORT_DESCRIPTION = MAIN_BOT_SHORT_DESCRIPTION
SYNC_BOT_DESCRIPTION = MAIN_BOT_DESCRIPTION

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "chat_id": None,
    "watermark_is_hidden": False,
    "ad": True,               # рекламные сообщения FunPay в темах
    "image_name": True,       # показывать название изображения
    "mono": False,            # моноширинный шрифт сообщений
    "buyer_viewing": True,    # «покупатель смотрит»
    "edit_topic": True,       # название/иконка темы по статистике
    "self_notify": True,      # уведомление о своих сообщениях
    "tag_admins_on_reply": False,  # @ админам при сообщении покупателя
}

SETTING_TITLES = {
    "watermark_is_hidden": "Скрывать вотермарку",
    "ad": "Рекламные сообщения FunPay",
    "image_name": "Показывать название изображения",
    "mono": "Моноширинный шрифт",
    "edit_topic": "Изменять название и иконку темы",
    "buyer_viewing": "«Покупатель смотрит»",
    "self_notify": "Уведомление при сообщении от меня",
    "tag_admins_on_reply": "@ админам при сообщении покупателя",
}

TOPIC_COMMANDS = ("watch", "history", "full_history", "link")

# Системные сообщения FunPay о заказе/отзыве: после них счётчики
# «оплачено|закрыто|возвраты» и иконка темы обновляются сразу, без
# обычного 6-часового троттлинга (иначе тема часами висит «1|0|0»
# после подтверждения заказа покупателем).
ORDER_SYSTEM_TYPES = frozenset({
    "ORDER_PURCHASED", "ORDER_CONFIRMED", "ORDER_REOPENED",
    "ORDER_CONFIRMED_BY_ADMIN", "REFUND", "REFUND_BY_ADMIN",
    "PARTIAL_REFUND", "NEW_FEEDBACK", "FEEDBACK_CHANGED",
})
GROUP_COMMANDS = ("setup_sync_chat", "delete_sync_chat", "sync_chats")

_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")

# Название темы, созданной ещё старым плагином/Cardinal:
# «v1nbrownn (113813858)», «0|30|1 👤 denchuk47 (198056094)» —
# ник и числовой ID FunPay-чата в скобках в конце, иногда префикс
# статистики «оплачено|закрыто|возвраты» и эмодзи перед ником.
_TOPIC_TITLE_RE = re.compile(
    r"^(?:[^\w\s]+\s*)?(?:\d+\|\d+\|\d+\s*)?(?:[^\w\s]+\s*)?"
    r"(.+?)\s*\((\d+)\)\s*$")


def parse_topic_title(title: Any) -> tuple[str, str] | None:
    """(funpay_chat_id, ник) из названия темы или None."""
    match = _TOPIC_TITLE_RE.match(str(title or "").strip())
    if not match:
        return None
    name = match.group(1).strip(" 👤💎💰")
    chat_id = match.group(2)
    if not name or name.casefold() == "чат":
        name = ""
    return chat_id, name


def _esc(value: Any) -> str:
    return html.escape(str(value))


def _enum_name(value: Any) -> str:
    if value is None:
        return ""
    name = getattr(value, "name", None)
    return str(name) if name else str(value).rsplit(".", 1)[-1]


def _retry_after(exc: BaseException) -> float | None:
    """retry_after из ошибки Telegram (429 flood control), если есть."""
    for attr in ("result_json", "result"):
        payload = getattr(exc, attr, None)
        if isinstance(payload, dict):
            params = payload.get("parameters") or {}
            if isinstance(params, dict) and params.get("retry_after"):
                try:
                    return float(params["retry_after"])
                except (TypeError, ValueError):
                    pass
    match = re.search(r"retry after (\d+)", str(exc), re.I)
    if match:
        return float(match.group(1))
    if "429" in str(exc) or "too many requests" in str(exc).lower():
        return 5.0
    return None


def _is_thread_not_found(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "message thread not found" in text or "topic_deleted" in text \
        or "message thread is closed" in text


@dataclass
class SyncBot:
    token: str
    bot: Any = None
    username: str = ""
    bot_id: int | None = None
    status: str = "⏳ не проверен"  # ok / add / admin / rights / error
    error: str = ""

    @property
    def label(self) -> str:
        return f"@{self.username}" if self.username else "бот без username"


class ChatSyncService:
    """Синхронизация FunPay-чатов с форум-группой Telegram."""

    def __init__(self, base_dir: str | Path, config: Any,
                 engine: Any = None,
                 main_bot_getter: Callable[[], Any] | None = None,
                 bot_factory: Callable[[str], Any] | None = None):
        self.base_dir = Path(base_dir)
        self.config = config
        self.engine = engine
        self._main_bot_getter = main_bot_getter or (lambda: None)
        self._bot_factory = bot_factory or self._default_bot_factory
        self.data_dir = self.base_dir / "storage" / "chat_sync"
        self.settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.threads: dict[str, int] = {}        # funpay chat_id -> thread_id
        self._chat_names: dict[str, str] = {}
        self._chat_aliases: dict[str, str] = {}  # users-A-B -> числовой id чата
        self.bots: list[SyncBot] = []
        self.migrated = False
        self._lock = threading.RLock()
        self._chat_locks: dict[str, threading.RLock] = {}
        self._pool = ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="spacefunpay-chatsync")
        # Исходящие из тем — отдельный пул и отдельные замки на чат:
        # ответ админа покупателю не должен стоять в очереди за
        # входящими, массовой синхронизацией и статистикой тем.
        self._outgoing_locks: dict[str, threading.RLock] = {}
        self._outgoing_pool = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="spacefunpay-chatsync-out")
        self._rotation = 0
        self._seen_messages: dict[Any, float] = {}
        self._recent_sent: dict[str, list[tuple[float, str]]] = {}
        self._viewing_at: dict[str, float] = {}
        self._topic_stats_at: dict[str, float] = {}
        self._topic_force_at: dict[str, float] = {}
        self._topic_retry_pending: set[str] = set()
        self._topic_force_retry_delay = 20
        self._topic_stats_retry_delay = 90
        self._topic_titles: dict[str, str] = {}
        self._sync_running = False
        self._sync_stop = threading.Event()
        self.sync_status: dict[str, Any] = {"state": "idle"}
        self._bots_ready = threading.Event()
        self._sleep = time.sleep
        # Батчинг исходящих из темы: несколько сообщений подряд за пару
        # секунд уходят покупателю одним сообщением FunPay (части через
        # пустую строку), подтверждение в теме показывает итог.
        self.batch_delay = 2.5
        self._batches: dict[str, dict[str, Any]] = {}

    # --- жизненный цикл -----------------------------------------------------
    @staticmethod
    def _default_bot_factory(token: str) -> Any:
        import telebot

        return telebot.TeleBot(token, parse_mode="HTML",
                               allow_sending_without_reply=True,
                               threaded=False)

    @property
    def main_bot(self) -> Any:
        try:
            return self._main_bot_getter()
        except Exception:  # noqa: BLE001
            return None

    @property
    def group_id(self) -> int | None:
        value = self.settings.get("chat_id")
        try:
            return int(value) if value else None
        except (TypeError, ValueError):
            return None

    @property
    def enabled(self) -> bool:
        return bool(self.settings.get("enabled", True))

    @property
    def ready(self) -> bool:
        """Синк работает: включён, группа привязана, есть чем отправлять.

        Дополнительные боты не обязательны — основного бота достаточно,
        пул доп-ботов только ускоряет отправку в группу.
        """
        return self.enabled and self.group_id is not None \
            and self.main_bot is not None

    def load(self) -> None:
        """Миграция старых данных + загрузка настроек/тем/токенов."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._migrate_old_plugin()
        settings = self._read_json(self.data_dir / "settings.json", {})
        if isinstance(settings, dict):
            self.settings.update(settings)
        threads = self._read_json(self.data_dir / "threads.json", {})
        if isinstance(threads, dict):
            for key, value in threads.items():
                try:
                    self.threads[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
        names = self._read_json(self.data_dir / "chat_names.json", {})
        if isinstance(names, dict):
            self._chat_names = {str(k): str(v) for k, v in names.items()}
        aliases = self._read_json(self.data_dir / "chat_aliases.json", {})
        if isinstance(aliases, dict):
            self._chat_aliases = {str(k): str(v) for k, v in aliases.items()
                                  if str(v).isdigit()}
        self._collapse_duplicate_threads()
        tokens = self._read_json(self.data_dir / "bots.json", [])
        if isinstance(tokens, list):
            self.bots = [SyncBot(token=str(t)) for t in tokens
                         if _TOKEN_RE.match(str(t).strip())]
        if self.group_id is not None:
            logger.info(
                "Синхронизация чатов: группа %s, тем %s, доп-ботов %s%s",
                self.group_id, len(self.threads), len(self.bots),
                " (данные старого плагина подхвачены)" if self.migrated
                else "")

    def start_background(self) -> None:
        """Инициализация доп-ботов по сети — в фоне, панель не ждёт."""
        threading.Thread(target=self._init_bots, daemon=True,
                         name="spacefunpay-chatsync-bots").start()

    def _migrate_old_plugin(self) -> None:
        old_dir = self.base_dir / "storage" / "plugins" / OLD_PLUGIN_UUID
        if not old_dir.is_dir():
            return
        copied = []
        for name in ("settings.json", "threads.json", "bots.json"):
            target = self.data_dir / name
            source = old_dir / name
            if not target.exists() and source.is_file():
                try:
                    target.write_bytes(source.read_bytes())
                    copied.append(name)
                except OSError:
                    logger.warning("Не удалось перенести %s старого плагина "
                                   "синхронизации", name)
        if copied:
            self.migrated = True
            logger.info("Синхронизация чатов: перенесены данные старого "
                        "плагина (%s)", ", ".join(copied))
        self._chmod_bots_file()

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _write_json(self, name: str, payload: Any) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / name
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, path)

    def _chmod_bots_file(self) -> None:
        try:
            os.chmod(self.data_dir / "bots.json", 0o600)
        except OSError:
            pass

    def save_settings(self) -> None:
        with self._lock:
            self._write_json("settings.json", self.settings)

    def save_threads(self) -> None:
        with self._lock:
            self._write_json("threads.json", self.threads)
            self._write_json("chat_names.json", self._chat_names)
            self._write_json("chat_aliases.json", self._chat_aliases)

    def save_bots(self) -> None:
        with self._lock:
            self._write_json("bots.json", [b.token for b in self.bots])
            self._chmod_bots_file()

    # --- доп-боты -------------------------------------------------------------
    def _init_bots(self) -> None:
        for sync_bot in list(self.bots):
            self._init_one_bot(sync_bot)
        self._bots_ready.set()
        if self.bots:
            ok = sum(1 for b in self.bots if b.bot is not None)
            logger.info("Синхронизация чатов: доп-ботов готово %s из %s",
                        ok, len(self.bots))

    def _init_one_bot(self, sync_bot: SyncBot) -> bool:
        try:
            bot = self._bot_factory(sync_bot.token)
            me = bot.get_me()
            sync_bot.bot = bot
            sync_bot.username = str(getattr(me, "username", "") or "")
            sync_bot.bot_id = getattr(me, "id", None)
            sync_bot.status = "ok"
            sync_bot.error = ""
            self._ensure_bot_descriptions(bot)
            logger.info("Синхронизация чатов: бот @%s готов",
                        sync_bot.username or "?")
            return True
        except Exception as exc:  # noqa: BLE001 - токен в лог не пишем
            sync_bot.bot = None
            sync_bot.status = "error"
            sync_bot.error = type(exc).__name__
            logger.warning("Синхронизация чатов: доп-бот не инициализировался "
                           "(%s)", type(exc).__name__)
            return False

    @staticmethod
    def _ensure_bot_descriptions(bot: Any) -> None:
        """Описания доп-ботов — те же, что у головного, во всех языках."""
        apply_bot_descriptions(bot)

    def add_bot(self, token: str) -> tuple[bool, str]:
        token = str(token or "").strip()
        if not _TOKEN_RE.match(token):
            return False, "Не похоже на токен Telegram-бота."
        if any(b.token == token for b in self.bots):
            return False, "Бот с таким токеном уже добавлен."
        main = self.main_bot
        if main is not None and getattr(main, "token", None) == token:
            return False, "Основного бота сюда добавлять не нужно."
        sync_bot = SyncBot(token=token)
        if not self._init_one_bot(sync_bot):
            return False, ("Не удалось получить данные бота по этому токену. "
                           "Проверьте токен в @BotFather.")
        with self._lock:
            self.bots.append(sync_bot)
            self.save_bots()
        return True, f"✅ Бот {sync_bot.label} добавлен."

    def remove_bot(self, index: int) -> tuple[bool, str]:
        with self._lock:
            if not 0 <= index < len(self.bots):
                return False, "Бот не найден."
            removed = self.bots.pop(index)
            self.save_bots()
        return True, f"Бот {removed.label} удалён."

    def check_bots(self) -> list[dict[str, Any]]:
        """Проверка ботов: инициализация + права в группе (для панели)."""
        result: list[dict[str, Any]] = []
        main = self.main_bot
        entries: list[tuple[Any, str, bool]] = []
        if main is not None:
            username = ""
            bot_id = None
            try:
                me = main.get_me()
                username = str(getattr(me, "username", "") or "")
                bot_id = getattr(me, "id", None)
            except Exception:  # noqa: BLE001
                pass
            entries.append((main, f"@{username}" if username
                            else "основной бот", True))
            main_id = bot_id
        else:
            main_id = None
        for sync_bot in self.bots:
            if sync_bot.bot is None:
                self._init_one_bot(sync_bot)
            entries.append((sync_bot.bot, sync_bot.label, False))
        group_id = self.group_id
        for bot, label, is_main in entries:
            status, hint = "ok", "✅ готов"
            bot_id = main_id if is_main else next(
                (b.bot_id for b in self.bots if b.bot is bot), None)
            if bot is None:
                status, hint = "error", "💥 не инициализировался"
            elif group_id is None:
                status, hint = "nogroup", "⏳ группа ещё не привязана"
            elif bot_id is not None and main is not None:
                try:
                    member = main.get_chat_member(group_id, bot_id)
                    member_status = str(getattr(member, "status", "") or "")
                    if member_status in ("left", "kicked"):
                        status, hint = "add", "➕ нет в группе"
                    elif member_status != "administrator":
                        status, hint = "admin", "🔒 не администратор"
                    elif not is_main and not getattr(
                            member, "can_manage_topics", False):
                        status, hint = "rights", "📛 нет права управления темами"
                except Exception as exc:  # noqa: BLE001
                    if "PARTICIPANT_ID_INVALID" in str(exc) or \
                            "user not found" in str(exc).lower():
                        status, hint = "add", "➕ нет в группе"
                    else:
                        status, hint = "error", "💥 ошибка проверки прав"
            result.append({"label": label, "main": is_main,
                           "status": status, "hint": hint})
        return result

    # --- отправка в группу с ротацией и flood-паузами -------------------------
    def _senders(self) -> list[Any]:
        senders = [b.bot for b in self.bots if b.bot is not None]
        main = self.main_bot
        if main is not None:
            senders.append(main)
        return senders

    def _call_group(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """Вызов Telegram API в группу: ротация ботов, пауза при flood.

        При 429 ждём retry_after (с потолком) и пробуем следующего бота;
        тема удалена — пробрасываем наверх, вызывающий пересоздаст тему.
        """
        senders = self._senders()
        if not senders:
            raise RuntimeError("Нет доступного Telegram-бота для группы.")
        last_error: Exception | None = None
        for attempt in range(len(senders) * 2):
            with self._lock:
                self._rotation = (self._rotation + 1) % len(senders)
                bot = senders[self._rotation]
            try:
                return getattr(bot, method)(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                if _is_thread_not_found(exc):
                    raise
                last_error = exc
                wait = _retry_after(exc)
                if wait is not None:
                    logger.info("Синхронизация чатов: flood control, "
                                "пауза %.0f сек", min(wait, 60.0))
                    self._sleep(min(wait, 60.0))
                else:
                    logger.warning("Синхронизация чатов: %s не удалось (%s)",
                                   method, type(exc).__name__)
        raise last_error or RuntimeError("Отправка в группу не удалась.")

    def _send_to_topic(self, thread_id: int, text: str,
                       disable_notification: bool = False,
                       reply_markup: Any = None) -> Any:
        return self._call_group(
            "send_message", self.group_id, text[:4096],
            message_thread_id=thread_id, reply_markup=reply_markup,
            disable_notification=disable_notification)

    def send_to_general(self, text: str) -> bool:
        """Сообщение в General синк-группы (без message_thread_id).

        True — ушло в группу; False — группа не привязана/синк выключен/
        отправка не удалась, вызывающий делает фолбэк в личку админу.
        Ошибка логируется коротко и наружу не пробрасывается.
        """
        if not self.enabled or self.group_id is None:
            return False
        try:
            self._call_group("send_message", self.group_id, text[:4096])
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Синхронизация чатов: сообщение в General "
                           "не ушло (%s)", type(exc).__name__)
            return False

    # --- темы -------------------------------------------------------------------

    _NODE_NAME_RE = re.compile(r"^users-\d+-\d+$")

    def _canonical_chat_key(self, chat_id: Any, chat_name: str = "") -> str:
        """Один чат — один ключ темы: числовой ID узла.

        Сообщения FunPay несут числовой chat_id, а заказы — буквенный
        node_name вида users-<продавец>-<покупатель>. Без нормализации
        событие заказа создавало вторую тему того же покупателя.
        """
        key = str(chat_id)
        if key.isdigit() or not self._NODE_NAME_RE.match(key):
            return key
        alias = self._chat_aliases.get(key)
        if alias:
            return alias
        account = getattr(self.engine, "account", None)
        resolved = None
        if account is not None:
            try:
                chat = account.get_chat_by_node_name(key)
                resolved = getattr(chat, "id", None)
            except Exception:  # noqa: BLE001
                resolved = None
            if resolved is None and chat_name:
                try:
                    chat = account.get_chat_by_name(chat_name)
                    if chat is not None and getattr(chat, "node_name", None) in (None, key):
                        resolved = getattr(chat, "id", None)
                except Exception:  # noqa: BLE001
                    resolved = None
        if resolved is None:
            # Офлайн-резолв по известному нику: числовая тема того же
            # покупателя уже есть — буквенный ключ ведёт в неё.
            name = chat_name or self._chat_names.get(key, "")
            if name:
                for other, other_name in self._chat_names.items():
                    if other.isdigit() and other_name == name:
                        resolved = other
                        break
        if resolved is None:
            return key
        resolved = str(resolved)
        self._learn_alias(key, resolved, chat_name)
        return resolved

    def _learn_alias(self, node_name: str, numeric_key: str,
                     chat_name: str = "") -> None:
        """Запомнить users-A-B -> числовой id и схлопнуть дубль темы."""
        with self._lock:
            changed = self._chat_aliases.get(node_name) != numeric_key
            self._chat_aliases[node_name] = numeric_key
            dup_thread = self.threads.pop(node_name, None)
            if dup_thread is not None:
                changed = True
                if numeric_key not in self.threads:
                    # Числовой темы ещё нет — буквенная становится основной.
                    self.threads[numeric_key] = dup_thread
                else:
                    logger.info(
                        "Синхронизация чатов: дубль темы чата %s (%s) "
                        "схлопнут в тему %s", numeric_key, node_name,
                        self.threads[numeric_key])
            name = chat_name or self._chat_names.pop(node_name, "")
            if name and self._chat_names.get(numeric_key) != name:
                self._chat_names[numeric_key] = name
                changed = True
            if changed:
                self.save_threads()

    def _collapse_duplicate_threads(self) -> None:
        """При загрузке: users-ключи с числовым двойником того же ника
        убираются, остаётся тема с историей сообщений (числовая)."""
        collapsed = 0
        for key in list(self.threads):
            if not self._NODE_NAME_RE.match(key):
                continue
            canonical = self._canonical_chat_key(key)
            if canonical != key:
                collapsed += 1
        if collapsed:
            logger.info("Синхронизация чатов: схлопнуто дублей тем: %s",
                        collapsed)

    def _chat_lock(self, chat_id: Any) -> threading.RLock:
        key = str(chat_id)
        with self._lock:
            return self._chat_locks.setdefault(key, threading.RLock())

    def thread_for(self, funpay_chat_id: Any) -> int | None:
        return self.threads.get(self._canonical_chat_key(funpay_chat_id))

    def funpay_chat_for_thread(self, thread_id: Any) -> str | None:
        for chat_id, tid in self.threads.items():
            if str(tid) == str(thread_id):
                return chat_id
        return None

    def ensure_thread(self, funpay_chat_id: Any, chat_name: str = "") -> int | None:
        """Тема чата: существующая или новая. None — не получилось."""
        if self.group_id is None:
            return None
        key = self._canonical_chat_key(funpay_chat_id, chat_name)
        with self._chat_lock(key):
            existing = self.threads.get(key)
            if existing:
                if chat_name:
                    self._chat_names[key] = chat_name
                return existing
            name = (chat_name or self._chat_names.get(key)
                    or f"Чат {key}").strip()
            title = f"{name} ({key})"[:128]
            try:
                topic = self._call_group(
                    "create_forum_topic", self.group_id, title,
                    icon_custom_emoji_id="5417915203100613993")
            except Exception:  # noqa: BLE001
                logger.warning("Синхронизация чатов: не удалось создать "
                               "тему для чата %s", key)
                return None
            thread_id = int(getattr(topic, "message_thread_id"))
            with self._lock:
                self.threads[key] = thread_id
                if chat_name:
                    self._chat_names[key] = chat_name
                self.save_threads()
            logger.info("Синхронизация чатов: чат %s (%s) → тема %s",
                        name, key, thread_id)
            try:
                intro = (
                    f"<a href='https://funpay.com/chat/?node={key}'>"
                    f"{_esc(name)}</a>\n\n"
                    f"<a href='https://funpay.com/orders/trade?buyer="
                    f"{_esc(name)}'>Продажи</a> | "
                    f"<a href='https://funpay.com/orders/?seller="
                    f"{_esc(name)}'>Покупки</a>\n\n"
                    "Ответ в этой теме уйдёт покупателю в FunPay. "
                    "Команды: /watch, /history, /full_history")
                self._send_to_topic(thread_id, intro)
            except Exception:  # noqa: BLE001
                logger.debug("Приветствие темы чата %s не ушло", key,
                             exc_info=True)
            return thread_id

    def _drop_thread(self, funpay_chat_id: Any) -> None:
        with self._lock:
            self.threads.pop(self._canonical_chat_key(funpay_chat_id), None)
            self.save_threads()

    def _submit(self, funpay_chat_id: Any, fn: Callable[[], None]) -> None:
        """Фоновая работа с очередью на чат: порядок внутри чата сохранён."""
        lock = self._chat_lock(self._canonical_chat_key(funpay_chat_id))

        def work() -> None:
            with lock:
                try:
                    fn()
                except Exception:  # noqa: BLE001 - синк не роняет бота
                    logger.exception("Синхронизация чатов: ошибка чата %s",
                                     funpay_chat_id)

        try:
            self._pool.submit(work)
        except RuntimeError:  # пул закрыт при остановке
            pass

    def _submit_outgoing(self, key: Any, fn: Callable[[], None]) -> None:
        """Исходящая работа из темы: свой пул, порядок внутри чата сохранён,
        входящие/статистика/sync_all её не задерживают."""
        lock_key = str(key)
        with self._lock:
            lock = self._outgoing_locks.setdefault(
                lock_key, threading.RLock())

        def work() -> None:
            with lock:
                try:
                    fn()
                except Exception:  # noqa: BLE001 - синк не роняет бота
                    logger.exception(
                        "Синхронизация чатов: ошибка исходящего чата %s",
                        key)

        try:
            self._outgoing_pool.submit(work)
        except RuntimeError:  # пул закрыт при остановке
            logger.warning("Синхронизация чатов: исходящее сообщение чата "
                           "%s не отправлено, бот останавливается", key)

    # --- входящие из FunPay -------------------------------------------------------
    def is_echo(self, message: Any) -> bool:
        """Своё сообщение из темы/бота: движку пропустить без эха."""
        return bool(self.ready and self._is_echo(message))

    def handle_funpay_message(self, message: Any,
                              greeting_text: str | None = None) -> bool:
        """Новое сообщение FunPay → в тему. True — эхо, движку пропустить.

        greeting_text — приветствие, которое движок уже отправил
        покупателю по этому сообщению: в тему уходит одно объединённое
        сообщение «смотрит + сообщение + приветствие» с разделителями,
        а эхо самого приветствия потом подавляется.
        """
        if not self.ready:
            return False
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None:
            return False
        if self._is_echo(message):
            return True
        message_id = getattr(message, "id", None)
        if message_id is not None:
            with self._lock:
                if message_id in self._seen_messages:
                    return False
                self._seen_messages[message_id] = time.time()
                if len(self._seen_messages) > 5000:
                    for old in list(self._seen_messages)[:1000]:
                        self._seen_messages.pop(old, None)
        chat_name = str(getattr(message, "chat_name", "") or "")
        node_name = str(getattr(message, "node_name", "") or "")
        if str(chat_id).isdigit() and self._NODE_NAME_RE.match(node_name):
            self._learn_alias(node_name, str(chat_id), chat_name)
        if greeting_text:
            self._remember_sent(chat_id, greeting_text)
        self._submit(chat_id,
                     lambda: self._deliver_message(message, greeting_text))
        return False

    def _is_echo(self, message: Any) -> bool:
        """Своё сообщение, отправленное из Telegram-темы: не дублируем."""
        account = getattr(self.engine, "account", None)
        my_id = getattr(account, "id", None)
        author_id = getattr(message, "author_id", None)
        if my_id is None or author_id is None:
            return False
        try:
            if int(author_id) != int(my_id):
                return False
        except (TypeError, ValueError):
            return False
        text = str(getattr(message, "text", "") or "")
        if text.startswith(SPECIAL_SYMBOL):
            return True
        key = str(getattr(message, "chat_id", ""))
        now = time.time()
        with self._lock:
            recent = [(ts, sent) for ts, sent
                      in self._recent_sent.get(key, [])
                      if now - ts < 600]
            self._recent_sent[key] = recent
        normalized = self._normalize_sent(text)
        return any(normalized == self._normalize_sent(sent)
                   for _ts, sent in recent)

    def _normalize_sent(self, text: str) -> str:
        text = str(text or "").replace(SPECIAL_SYMBOL, "").strip()
        mark = str(self.config.data.get("watermark") or "").strip()
        if mark and text.startswith(mark):
            text = text[len(mark):].strip()
        return " ".join(text.split()).casefold()

    def _remember_sent(self, funpay_chat_id: Any, text: str) -> None:
        key = str(funpay_chat_id)
        with self._lock:
            self._recent_sent.setdefault(key, []).append(
                (time.time(), str(text or "")))
            self._recent_sent[key] = self._recent_sent[key][-20:]

    def _deliver_message(self, message: Any,
                         greeting_text: str | None = None) -> None:
        chat_id = getattr(message, "chat_id", None)
        chat_name = str(getattr(message, "chat_name", "") or "")
        thread_id = self.ensure_thread(chat_id, chat_name)
        if thread_id is None:
            return
        text, only_self = self._format_message(message)
        if text is None:
            return
        viewing = self._buyer_viewing_line(message)
        if greeting_text:
            # Одно сообщение темы: смотрит / сообщение покупателя /
            # приветствие, блоки разделены линией в стиле Maxim.
            separator = "\n————————————\n"
            greeting_block = ("🤖 <i><b>SpaceFunPay:</b></i> "
                              + _esc(greeting_text))
            parts = [part for part in (viewing, text, greeting_block)
                     if part]
            text = separator.join(parts)
        elif viewing:
            text = viewing + "\n\n" + text
        tag = ""
        if self.settings.get("tag_admins_on_reply") and not only_self:
            tag = " " + " ".join(
                f"<a href='tg://user?id={admin_id}'>{SPECIAL_SYMBOL}</a>"
                for admin_id in self.config.admin_ids)
        disable = bool(only_self and not self.settings.get("self_notify"))
        try:
            self._send_to_topic(thread_id, text + tag,
                                disable_notification=disable)
        except Exception as exc:  # noqa: BLE001
            if _is_thread_not_found(exc):
                # Тема удалена в Telegram — пересоздаём и шлём ещё раз.
                self._drop_thread(chat_id)
                thread_id = self.ensure_thread(chat_id, chat_name)
                if thread_id is not None:
                    self._send_to_topic(thread_id, text + tag,
                                        disable_notification=disable)
                return
            logger.warning("Синхронизация чатов: сообщение чата %s не ушло "
                           "в тему (%s)", chat_id, type(exc).__name__)
            return
        if self.settings.get("edit_topic"):
            force = (_enum_name(getattr(message, "type", None))
                     in ORDER_SYSTEM_TYPES)
            self._maybe_update_topic(chat_id, chat_name, thread_id,
                                     force=force)

    def _format_message(self, message: Any) -> tuple[str | None, bool]:
        """Текст сообщения для темы и флаг «только свои». None — пропустить."""
        account = getattr(self.engine, "account", None)
        my_id = getattr(account, "id", None)
        author_id = getattr(message, "author_id", None)
        author = str(getattr(message, "author", "") or "")
        chat_name = str(getattr(message, "chat_name", "") or "")
        badge = getattr(message, "badge", None)
        by_bot = bool(getattr(message, "by_bot", False))
        is_employee = bool(getattr(message, "is_employee", False))
        is_autoreply = bool(getattr(message, "is_autoreply", False))
        only_self = my_id is not None and author_id is not None \
            and str(author_id) == str(my_id)

        if only_self:
            if is_autoreply:
                label = f"📦 Вы ({badge})" if badge else "📦 Вы (автоответ)"
            elif by_bot:
                label = f"🤖 {PROJECT_NAME}"
            else:
                label = "🫵 Вы"
        elif str(author_id) == "0":
            label = f"🔵 {author or 'FunPay'}"
        elif is_employee:
            interlocutor = getattr(message, "interlocutor_id", None)
            if str(author_id) == "500" and str(interlocutor) != "500":
                if not self.settings.get("ad", True):
                    return None, False
                label = f"📣 {author}" + (f" ({badge})" if badge else "")
            else:
                label = f"🆘 {author}" + (f" ({badge})" if badge else "")
        elif author and author == chat_name:
            if is_autoreply:
                label = f"🛍️ {author}" + (f" ({badge})" if badge else "")
            elif self.config.is_blacklisted(author, author_id):
                label = f"🚷 {author}"
            elif by_bot:
                label = f"🐦 {author} (бот)"
            else:
                label = f"👤 {author}"
        else:
            label = f"🆘 {author or 'Поддержка'}"

        raw_text = getattr(message, "text", None)
        if not raw_text:
            link = str(getattr(message, "image_link", "") or message)
            image_name = getattr(message, "image_name", None)
            caption = image_name if (
                self.settings.get("image_name") and image_name
                and not (only_self and by_bot)) else "фото"
            body = f"<a href=\"{_esc(link)}\">{_esc(caption)}</a>"
        else:
            text = str(raw_text).replace(SPECIAL_SYMBOL, "")
            if only_self and by_bot and self.settings.get(
                    "watermark_is_hidden"):
                mark = str(self.config.data.get("watermark") or "").strip()
                if mark and text.startswith(mark):
                    text = text[len(mark):].lstrip("\n ")
            body = _esc(text)
            if self.settings.get("mono"):
                body = f"<code>{body}</code>"
            if str(author_id) == "0":
                body = f"<b><i>{body}</i></b>"
        return f"<i><b>{_esc(label)}:</b></i> {body}", only_self

    def _buyer_viewing_line(self, message: Any) -> str:
        if not self.settings.get("buyer_viewing"):
            return ""
        interlocutor = getattr(message, "interlocutor_id", None)
        author_id = getattr(message, "author_id", None)
        if not interlocutor or str(author_id) != str(interlocutor):
            return ""
        key = str(getattr(message, "chat_id", ""))
        now = time.time()
        if now - self._viewing_at.get(key, 0) < 24 * 3600:
            return ""
        self._viewing_at[key] = now
        account = getattr(self.engine, "account", None)
        if account is None:
            return ""
        try:
            viewing = account.get_buyer_viewing(int(interlocutor))
        except Exception:  # noqa: BLE001
            return ""
        text = str(getattr(viewing, "text", "")
                   or getattr(viewing, "description", "") or "")
        link = str(getattr(viewing, "link", "") or "")
        if text and link:
            return (f"<b><i>Смотрит:</i></b> "
                    f"<a href=\"{_esc(link)}\">{_esc(text)}</a>")
        return ""

    def _maybe_update_topic(self, chat_id: Any, chat_name: str,
                            thread_id: int, force: bool = False) -> None:
        """Название/иконка темы по статистике покупателя, с троттлингом.

        Обычные сообщения — не чаще раза в 6 часов на чат (get_sales
        дорогой и ловит 429). События заказа (force) — сразу, с
        антиспамом 15 секунд: подтверждение и отзыв приходят парой,
        второй вызов статистику уже не меняет.
        """
        key = self._canonical_chat_key(chat_id, chat_name)
        now = time.time()
        name = chat_name or self._chat_names.get(key, "")
        if not name:
            return
        if force:
            # Отдельный антиспам: подтверждение сразу после покупки
            # не должно резаться недавним обычным обновлением. Если
            # антиспам всё же сработал — обновление не теряется, а
            # повторяется через _topic_force_retry_delay секунд.
            if now - self._topic_force_at.get(key, 0) < 15:
                self._schedule_topic_retry(
                    key, name, thread_id,
                    delay=self._topic_force_retry_delay)
                return
        elif now - self._topic_stats_at.get(key, 0) < 6 * 3600:
            return
        self._topic_stats_at[key] = now
        if force:
            self._topic_force_at[key] = now
        self._pool.submit(self._update_topic_stats, key, name, thread_id,
                          force)

    def _schedule_topic_retry(self, chat_id: str, chat_name: str,
                              thread_id: int,
                              delay: float | None = None) -> None:
        """Повторная проверка темы через delay секунд (один раз).

        Нужна, если get_sales в момент подтверждения ещё отдаёт
        старый статус, словил 429 или сработал антиспам force:
        без повтора тема осталась бы со старыми счётчиками до
        следующего 6-часового окна.
        """
        if chat_id in self._topic_retry_pending:
            return
        self._topic_retry_pending.add(chat_id)
        if delay is None:
            delay = self._topic_stats_retry_delay

        def retry() -> None:
            self._topic_retry_pending.discard(chat_id)
            self._topic_stats_at[chat_id] = time.time()
            self._topic_force_at[chat_id] = time.time()
            try:
                self._pool.submit(self._update_topic_stats, chat_id,
                                  chat_name, thread_id, True, True)
            except RuntimeError:  # пул закрыт при остановке
                pass
        timer = threading.Timer(delay, retry)
        timer.daemon = True
        timer.start()

    def _update_topic_stats(self, chat_id: str, chat_name: str,
                            thread_id: int, force: bool = False,
                            retried: bool = False) -> None:
        account = getattr(self.engine, "account", None)
        if account is None:
            return
        paid = closed = refunded = 0
        try:
            start_from = None
            for _page in range(3):
                result = account.get_sales(buyer=chat_name,
                                           start_from=start_from)
                if isinstance(result, tuple):
                    start_from = result[0] if result else None
                    sales = result[1] if len(result) > 1 else []
                else:
                    start_from, sales = None, result or []
                for sale in sales or []:
                    status = _enum_name(getattr(sale, "status", None))
                    if status == "PAID":
                        paid += 1
                    elif status == "CLOSED":
                        closed += 1
                    elif status == "REFUNDED":
                        refunded += 1
                if not start_from:
                    break
                self._sleep(1.0)
        except Exception:  # noqa: BLE001 - при 429 просто пропуск
            logger.debug("Статистика покупателя %s не получена", chat_name,
                         exc_info=True)
            if force and not retried:
                self._schedule_topic_retry(chat_id, chat_name, thread_id)
            return
        if paid or closed or refunded:
            title = f"{paid}|{closed}|{refunded}👤{chat_name} ({chat_id})"
        else:
            title = f"{chat_name} ({chat_id})"
        title = title[:128]
        if self._topic_titles.get(chat_id) == title:
            if force and not retried:
                # Статус заказа мог ещё не долететь до get_sales.
                self._schedule_topic_retry(chat_id, chat_name, thread_id)
            return
        if paid:
            icon = "5431492767249342908"
        elif closed >= 50:
            icon = "5357107601584693888"
        elif closed >= 10:
            icon = "5309958691854754293"
        elif closed:
            icon = "5350452584119279096"
        elif refunded:
            icon = "5312424913615723286"
        else:
            icon = "5417915203100613993"
        try:
            self._call_group("edit_forum_topic", self.group_id, thread_id,
                             name=title, icon_custom_emoji_id=icon)
            self._topic_titles[chat_id] = title
        except Exception:  # noqa: BLE001
            logger.debug("Тема чата %s не переименована", chat_id,
                         exc_info=True)

    # --- заказы и уведомления -----------------------------------------------------
    def handle_order(self, order: Any) -> None:
        """Новый заказ: тема чата + сразу счётчики/иконка по заказу."""
        self._handle_order_event(order)

    def handle_order_status(self, order: Any) -> None:
        """Смена статуса заказа (подтверждение, возврат): тема сразу."""
        self._handle_order_event(order)

    def _handle_order_event(self, order: Any) -> None:
        if not self.ready:
            return
        buyer = str(getattr(order, "buyer_username", "") or "")
        chat_id = getattr(order, "chat_id", None)
        if chat_id is None and buyer:
            account = getattr(self.engine, "account", None)
            if account is not None:
                try:
                    chat = account.get_chat_by_name(buyer)
                    chat_id = getattr(chat, "id", None)
                except Exception:  # noqa: BLE001
                    chat_id = None
        if chat_id is None:
            return
        chat_id = self._canonical_chat_key(chat_id, buyer)

        def work() -> None:
            thread_id = self.ensure_thread(chat_id, buyer)
            if thread_id is not None and self.settings.get("edit_topic"):
                self._maybe_update_topic(chat_id, buyer, thread_id,
                                         force=True)

        self._submit(chat_id, work)

    def notify_to_topic(self, text: str, funpay_chat_id: Any,
                        order_id: Any = None) -> bool:
        """Уведомление в тему вместо лички. True — дубль в личке не нужен."""
        if not self.ready or funpay_chat_id is None:
            return False
        funpay_chat_id = self._canonical_chat_key(funpay_chat_id)

        def work() -> None:
            thread_id = self.ensure_thread(
                funpay_chat_id,
                self._chat_names.get(str(funpay_chat_id), ""))
            if thread_id is None:
                return
            markup = None
            if order_id:
                try:
                    from telebot import types

                    markup = types.InlineKeyboardMarkup()
                    markup.row(types.InlineKeyboardButton(
                        "💸 Вернуть деньги",
                        callback_data=f"refund:{order_id}"))
                except Exception:  # noqa: BLE001
                    markup = None
            try:
                self._send_to_topic(thread_id, text, reply_markup=markup)
            except Exception as exc:  # noqa: BLE001
                if _is_thread_not_found(exc):
                    self._drop_thread(funpay_chat_id)
                    thread_id = self.ensure_thread(funpay_chat_id, "")
                    if thread_id is not None:
                        self._send_to_topic(thread_id, text,
                                            reply_markup=markup)
                    return
                logger.warning("Синхронизация чатов: уведомление не ушло "
                               "в тему (%s)", type(exc).__name__)

        self._submit(funpay_chat_id, work)
        return True

    # --- массовая синхронизация -----------------------------------------------------
    def sync_all(self, progress: Callable[[dict[str, Any]], None] | None = None
                 ) -> bool:
        """Создать темы по всем существующим чатам в фоне. False — уже идёт."""
        if self._sync_running or self.group_id is None:
            return False
        self._sync_running = True
        self._sync_stop.clear()
        self.sync_status = {"state": "running", "done": 0, "total": 0,
                            "created": 0}

        def work() -> None:
            try:
                account = getattr(self.engine, "account", None)
                if account is None:
                    self.sync_status = {"state": "error",
                                        "error": "FunPay не подключён"}
                    return
                try:
                    chats = account.get_chats(update=True)
                except TypeError:
                    chats = account.get_chats()
                items = []
                if isinstance(chats, dict):
                    items = [(key, value) for key, value in chats.items()]
                else:
                    items = [(getattr(c, "id", None), c) for c in chats or []]
                self.sync_status["total"] = len(items)
                pause = 1.0 / max(1, len(self._senders()))
                for chat_id, chat in items:
                    if self._sync_stop.is_set():
                        self.sync_status["state"] = "stopped"
                        return
                    name = str(getattr(chat, "name", "") or "")
                    real_id = getattr(chat, "id", chat_id)
                    if str(real_id) not in self.threads:
                        if self.ensure_thread(real_id, name):
                            self.sync_status["created"] += 1
                    self.sync_status["done"] += 1
                    if progress:
                        progress(dict(self.sync_status))
                    self._sleep(pause)
                self.sync_status["state"] = "done"
                logger.info("Синхронизация чатов: тем создано %s, всего "
                            "чатов %s", self.sync_status["created"],
                            self.sync_status["total"])
            except Exception as exc:  # noqa: BLE001
                self.sync_status = {"state": "error",
                                    "error": type(exc).__name__}
                logger.warning("Массовая синхронизация чатов упала (%s)",
                               type(exc).__name__)
            finally:
                self._sync_running = False
                if progress:
                    progress(dict(self.sync_status))

        threading.Thread(target=work, daemon=True,
                         name="spacefunpay-chatsync-all").start()
        return True

    def stop_sync(self) -> None:
        self._sync_stop.set()

    def shutdown(self) -> None:
        """Быстрая остановка: пул не держит процесс при SIGTERM."""
        self._sync_stop.set()
        # Неотправленные батчи из тем не теряем: шлём сразу, синхронно.
        with self._lock:
            keys = list(self._batches)
        for key in keys:
            self._flush_batch_now(key)
        for pool in (self._pool, self._outgoing_pool):
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:  # старый Python без cancel_futures
                pool.shutdown(wait=False)

    # --- усыновление старых тем -------------------------------------------------
    @staticmethod
    def _topic_title_from_message(message: Any) -> str:
        """Название темы из служебных полей сообщения Telegram.

        У обычного сообщения в теме reply_to_message — служебное
        сообщение создания темы (forum_topic_created.name); после
        переименования может приходить forum_topic_edited. Проверяем
        все источники: само сообщение и reply_to_message.
        """
        for source in (message, getattr(message, "reply_to_message", None)):
            if source is None:
                continue
            for attr in ("forum_topic_edited", "forum_topic_created"):
                topic = getattr(source, attr, None)
                name = str(getattr(topic, "name", "") or "").strip()
                if name:
                    return name
        return ""

    @staticmethod
    def _is_topic_message(message: Any) -> bool:
        thread_id = getattr(message, "message_thread_id", None)
        if thread_id is None:
            return False
        is_topic = getattr(message, "is_topic_message", None)
        if is_topic is not None:
            return bool(is_topic)
        # General — тема с id 1, обычные сообщения там не топик-сообщения.
        return str(thread_id) != "1"

    def adopt_thread(self, thread_id: Any, title: str) -> str | None:
        """Привязать существующую (старую) тему к FunPay-чату по названию.

        Возвращает funpay_chat_id или None, если название не распознано.
        Если чат уже был привязан к другой (новой) теме, привязка
        переезжает на старую: админ пишет именно в неё.
        """
        parsed = parse_topic_title(title)
        if parsed is None or thread_id is None:
            return None
        chat_id, name = parsed
        with self._lock:
            previous = self.threads.get(chat_id)
            self.threads[chat_id] = int(thread_id)
            if name:
                self._chat_names[chat_id] = name
            self.save_threads()
        if previous is None or str(previous) != str(thread_id):
            logger.info(
                "Синхронизация чатов: старая тема %s усыновлена для чата "
                "%s (%s)", thread_id, name or "?", chat_id)
        return chat_id

    def link_thread(self, thread_id: Any, funpay_chat_id: Any,
                    chat_name: str = "") -> str:
        """Ручная привязка темы командой /link <chat_id> [ник]."""
        chat_id = str(funpay_chat_id).strip()
        with self._lock:
            self.threads[chat_id] = int(thread_id)
            if chat_name:
                self._chat_names[chat_id] = chat_name
            self.save_threads()
        logger.info("Синхронизация чатов: тема %s вручную привязана к "
                    "чату %s", thread_id, chat_id)
        return chat_id

    # --- группа: привязка ------------------------------------------------------------
    def set_group(self, chat_id: int) -> None:
        with self._lock:
            if self.group_id != int(chat_id):
                # Темы старой группы в новой не существуют.
                self.threads = {}
                self._chat_names = {}
                self.save_threads()
            self.settings["chat_id"] = int(chat_id)
            self.settings["enabled"] = True
            self.save_settings()
        logger.info("Синхронизация чатов: группа %s привязана", chat_id)

    def unbind_group(self) -> None:
        with self._lock:
            self.settings["chat_id"] = None
            self.threads = {}
            self._chat_names = {}
            self.save_settings()
            self.save_threads()
        logger.info("Синхронизация чатов: группа отвязана")

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.settings["enabled"] = bool(enabled)
            self.save_settings()

    def toggle_setting(self, name: str) -> bool:
        with self._lock:
            value = not bool(self.settings.get(name))
            self.settings[name] = value
            self.save_settings()
            return value

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "ready": self.ready,
            "group_id": self.group_id,
            "threads": len(self.threads),
            "bots": len(self.bots),
            "bots_ready": sum(1 for b in self.bots if b.bot is not None),
            "sync": dict(self.sync_status),
            "migrated": self.migrated,
        }

    # --- входящие из Telegram ---------------------------------------------------------
    def is_sync_message(self, message: Any) -> bool:
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        text = str(getattr(message, "text", "") or "")
        command = text.strip().split()[0].lstrip("/").split("@")[0] \
            if text.strip().startswith("/") else ""
        if command in GROUP_COMMANDS:
            return True
        if self.group_id is None or str(chat_id) != str(self.group_id):
            return False
        # Известная тема — наша; неизвестная тема синк-группы — возможно
        # старая тема Cardinal, её усыновим по названию в обработчике.
        return self._is_topic_message(message)

    def handle_telegram_message(self, message: Any) -> bool:
        """Сообщение из синк-группы. True — обработано, панели не отдаём."""
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        text = str(getattr(message, "text", "") or "")
        command = ""
        if text.strip().startswith("/"):
            command = text.strip().split()[0].lstrip("/").split("@")[0] \
                .casefold()
        if command in GROUP_COMMANDS:
            self._submit_outgoing(
                chat_id or "group",
                lambda: self._group_command(command, message))
            return True
        if self.group_id is None or str(chat_id) != str(self.group_id):
            return False
        if not self._is_topic_message(message):
            return False
        thread_id = getattr(message, "message_thread_id", None)
        funpay_chat_id = self.funpay_chat_for_thread(thread_id)
        if funpay_chat_id is None:
            # Старая тема, созданная ещё Cardinal: привязки в данных нет,
            # но в названии темы есть ник и ID FunPay-чата — усыновляем.
            funpay_chat_id = self.adopt_thread(
                thread_id, self._topic_title_from_message(message))
        if funpay_chat_id is None:
            if command == "link":
                self._submit_outgoing(
                    f"thread:{thread_id}",
                    lambda: self._link_command(message, thread_id))
                return True
            if getattr(message, "forum_topic_created", None) is not None \
                    or getattr(message, "forum_topic_edited", None) \
                    is not None:
                return True  # служебное сообщение темы, не покупателю
            self._submit_outgoing(
                f"thread:{thread_id}",
                lambda: self._reply(
                    message,
                    "❓ Эта тема не привязана к FunPay-чату, сообщение "
                    "покупателю не отправлено. Если это старая тема, "
                    "переименуйте её в «ник (ID чата)» или привяжите "
                    "командой /link <ID чата> [ник] прямо здесь."))
            return True
        if getattr(message, "forum_topic_created", None) is not None \
                or getattr(message, "forum_topic_edited", None) is not None:
            return True  # служебное сообщение темы, привязка уже есть
        self._submit_outgoing(
            funpay_chat_id,
            lambda: self._topic_message(message, funpay_chat_id))
        return True

    def _link_command(self, message: Any, thread_id: Any) -> None:
        """Ручная привязка темы: /link <ID FunPay-чата> [ник покупателя]."""
        parts = str(getattr(message, "text", "") or "").strip().split()
        if len(parts) < 2 or not parts[1].isdigit():
            self._reply(message, "Использование: /link <ID FunPay-чата> "
                                 "[ник покупателя]. ID виден в названии "
                                 "старой темы и в ссылке чата на FunPay.")
            return
        chat_name = " ".join(parts[2:]).strip()
        chat_id = self.link_thread(thread_id, parts[1], chat_name)
        self._reply(message, f"✅ Тема привязана к FunPay-чату "
                             f"<code>{_esc(chat_id)}</code>"
                             + (f" ({_esc(chat_name)})" if chat_name else "")
                             + ". Сообщения из этой темы теперь уходят "
                               "покупателю.")

    def _reply(self, message: Any, text: str,
               reply_markup: Any = None) -> None:
        try:
            self._call_group(
                "send_message", message.chat.id, text[:4096],
                message_thread_id=getattr(message, "message_thread_id", None),
                reply_markup=reply_markup)
        except Exception:  # noqa: BLE001
            logger.debug("Ответ в синк-группу не ушёл", exc_info=True)

    def _group_command(self, command: str, message: Any) -> None:
        chat = message.chat
        if command == "setup_sync_chat":
            if getattr(chat, "id", None) == getattr(
                    getattr(message, "from_user", None), "id", None):
                self._reply(message, "❌ Эту команду нужно вводить в "
                                     "созданной группе с темами!")
                return
            if not getattr(chat, "is_forum", False):
                self._reply(message, "❌ В группе должны быть включены "
                                     "«Темы» (настройки группы → Темы).")
                return
            if self.group_id is not None and self.group_id != chat.id:
                markup = self._confirm_markup("sync:setup_yes",
                                              "sync:setup_no")
                self._reply(
                    message,
                    "Группа синхронизации уже привязана. Сменить группу? "
                    "Пары «тема — FunPay-чат» сбросятся.", markup)
                return
            self.set_group(chat.id)
            self._reply(message, "✅ Группа для синхронизации чатов "
                                 "FunPay установлена! Теперь /sync_chats "
                                 "создаст темы по существующим чатам.")
            return
        if command == "delete_sync_chat":
            if self.group_id is None:
                self._reply(message, "❌ Группа синхронизации и так не "
                                     "привязана.")
                return
            markup = self._confirm_markup("sync:unbind_yes", "sync:setup_no")
            self._reply(message, "Отвязать группу синхронизации? Пары "
                                 "«тема — FunPay-чат» сбросятся.", markup)
            return
        if command == "sync_chats":
            if self.group_id is None:
                self._reply(message, "❌ Сначала привяжите группу: "
                                     "/setup_sync_chat в группе с темами.")
                return
            if not self.sync_all():
                self._reply(message, "❌ Синхронизация чатов уже запущена, "
                                     "дождитесь окончания.")
                return
            self._reply(message, "🔎 Синхронизация чатов запущена в фоне, "
                                 "темы будут появляться по ходу.")

    @staticmethod
    def _confirm_markup(yes_data: str, no_data: str) -> Any:
        try:
            from telebot import types

            markup = types.InlineKeyboardMarkup()
            markup.row(
                types.InlineKeyboardButton("✅ Да", callback_data=yes_data),
                types.InlineKeyboardButton("⬅️ Нет", callback_data=no_data))
            return markup
        except Exception:  # noqa: BLE001
            return None

    def handle_callback(self, call: Any) -> bool:
        """Кнопки синка в группе (подтверждения, заготовки)."""
        data = str(getattr(call, "data", "") or "")
        if not data.startswith("sync:"):
            return False
        message = getattr(call, "message", None)
        if data == "sync:setup_yes" and message is not None:
            self.set_group(message.chat.id)
            self._edit_group_message(
                message, "✅ Группа для синхронизации чатов FunPay "
                         "установлена! Теперь /sync_chats.")
        elif data == "sync:unbind_yes" and message is not None:
            self.unbind_group()
            self._edit_group_message(
                message, "✅ Группа синхронизации отвязана.")
        elif data == "sync:setup_no" and message is not None:
            self._edit_group_message(message, "Отменено.")
        elif data.startswith("sync:tpl:"):
            # «Заготовки ответов» убраны: старая кнопка ничего не шлёт.
            pass
        return True

    def _edit_group_message(self, message: Any, text: str) -> None:
        try:
            self._call_group("edit_message_text", text, message.chat.id,
                             message.message_id)
        except Exception:  # noqa: BLE001
            self._reply(message, text)

    def _topic_message(self, message: Any, funpay_chat_id: str) -> None:
        text = str(getattr(message, "text", "") or "")
        stripped = text.strip()
        # #aioff/#aion в теме: переключаем ИИ-помощника в этом чате,
        # сама команда покупателю не уходит.
        ai_enabled = parse_ai_toggle(stripped)
        if ai_enabled is not None:
            handler = getattr(self.engine, "handler", None)
            state = getattr(handler, "state", None)
            if state is None:
                self._reply(message, "❌ Движок FunPay не подключён, "
                                     "ИИ-помощник не переключён.")
                return
            state.set_ai_chat_enabled(funpay_chat_id, ai_enabled)
            # Покупателю уходит только уведомление о переключении,
            # сама команда #aioff/#aion в FunPay не пишется.
            try:
                handler.send_to_buyer(
                    int(funpay_chat_id)
                    if str(funpay_chat_id).isdigit() else funpay_chat_id,
                    with_signature(
                        AI_ON_TEXT if ai_enabled else AI_OFF_TEXT))
            except Exception:  # noqa: BLE001 - уведомление не критично
                logger.debug("Синхронизация чатов: уведомление о "
                             "переключении ИИ в чат %s не ушло",
                             funpay_chat_id, exc_info=True)
            logger.info("Синхронизация чатов: ИИ-помощник в чате %s %s "
                        "из темы", funpay_chat_id,
                        "включён" if ai_enabled else "выключен")
            self._reply(
                message,
                "🤖 ИИ-помощник в этом чате включён: покупатель может "
                "писать #ai <вопрос>." if ai_enabled else
                "🔕 ИИ-помощник в этом чате выключен: на #ai бот "
                "отвечать не будет. Включить обратно — #aion.")
            return
        # Команда продавца в теме (/готово и все остальные из «Автоответов»):
        # покупателю уходит заготовка, сама команда в FunPay не пишется.
        if self.config.module_enabled("seller_done_command"):
            command_map = self.config.seller_command_map()
            exact = bool(self.config.section("seller_commands")
                         .get("exact", True))
            lowered = stripped.casefold()
            matched = lowered if lowered in command_map else None
            if matched is None and not exact:
                for cmd in sorted(command_map, key=len, reverse=True):
                    if lowered.startswith(cmd + " ") or \
                            lowered.startswith(cmd + "\n"):
                        matched = cmd
                        break
            if matched is not None:
                template = command_map.get(matched) or ""
                if not template.strip():
                    logger.warning("Синхронизация чатов: команда %s в чате "
                                   "%s, но её текст пустой",
                                   matched, funpay_chat_id)
                    self._reply(message, f"❌ Текст команды {matched} "
                                         "пустой, покупателю ничего не "
                                         "отправлено. Заполните его в "
                                         "/menu → 💬 Автоответы → "
                                         "⌨️ Команды продавца.")
                    return
                rendered = templates.render(template, {
                    "username": self._chat_names.get(funpay_chat_id, ""),
                    "chat_id": funpay_chat_id,
                    "chat_name": self._chat_names.get(funpay_chat_id, ""),
                    "seller": getattr(self.engine, "username", ""),
                    "message_text": stripped,
                })
                # Заготовка — часть батча: встанет вместо команды.
                self._queue_text_to_buyer(funpay_chat_id, rendered, message)
                return
        if stripped.startswith("/"):
            self._flush_batch_now(funpay_chat_id)
            command = stripped.split()[0].lstrip("/").split("@")[0] \
                .casefold()
            if command in TOPIC_COMMANDS:
                self._topic_command(command, message, funpay_chat_id)
            elif command in GROUP_COMMANDS:
                self._group_command(command, message)
            else:
                self._reply(message, "❌ Неизвестная команда, покупателю "
                                     "она не отправлена. Команды темы: "
                                     "/watch, /history, /full_history, "
                                     "/link и команды продавца "
                                     "из /menu → 💬 Автоответы")
            return
        # Заготовка с reply-клавиатуры: «<невидимый>N)<невидимый> текст».
        if stripped.startswith(SPECIAL_SYMBOL):
            parsed = self._parse_template_button(stripped)
            if parsed is None:
                logger.warning("Синхронизация чатов: заготовка в чате %s "
                               "не распознана, не отправлена",
                               funpay_chat_id)
                self._reply(message, "❌ Заготовка не распознана, "
                                     "покупателю ничего не отправлено.")
                return
            self._queue_text_to_buyer(funpay_chat_id, parsed, message)
            return
        photo = getattr(message, "photo", None)
        document = getattr(message, "document", None)
        sticker = getattr(message, "sticker", None)
        if photo or document or sticker:
            # Фото/стикер идут отдельно; накопленный текст и подпись —
            # одним сообщением перед картинкой, порядок сохранён.
            caption = str(getattr(message, "caption", "") or "")
            if caption:
                self._queue_text_to_buyer(funpay_chat_id, caption, message)
            self._flush_batch_now(funpay_chat_id)
            self._send_image_to_buyer(message, funpay_chat_id)
            return
        if stripped:
            self._queue_text_to_buyer(funpay_chat_id, text, message)
            return
        logger.warning("Синхронизация чатов: сообщение в теме чата %s не "
                       "отправлено — неподдерживаемый тип содержимого",
                       funpay_chat_id)
        self._reply(message, "❌ Такое сообщение покупателю не отправлено: "
                             "поддерживаются текст, фото, документ-картинка "
                             "и стикер.")

    def _parse_template_button(self, text: str) -> str | None:
        match = re.match(rf"^{SPECIAL_SYMBOL}(\d+)\){SPECIAL_SYMBOL}\s*(.*)$",
                         text, re.S)
        if not match:
            return None
        index = int(match.group(1)) - 1
        templates_list = [str(t) for t in
                          self.config.data.get("reply_templates") or []]
        if 0 <= index < len(templates_list):
            return templates.render(templates_list[index], {
                "seller": getattr(self.engine, "username", "")})
        rest = match.group(2).strip()
        return rest if rest and not rest.endswith("…") else None

    def _queue_text_to_buyer(self, funpay_chat_id: Any, text: str,
                             message: Any = None) -> None:
        """Текст из темы в батч чата: дебаунс batch_delay секунд, потом
        все части одним сообщением FunPay через пустую строку."""
        key = str(funpay_chat_id)
        with self._lock:
            batch = self._batches.setdefault(key, {"parts": []})
            batch["parts"].append((str(text), message))
            timer = batch.get("timer")
            if timer is not None:
                timer.cancel()
            timer = threading.Timer(self.batch_delay,
                                    self._flush_batch, args=(key,))
            timer.daemon = True
            batch["timer"] = timer
            timer.start()

    def _pop_batch(self, key: str) -> tuple[str, Any] | None:
        with self._lock:
            batch = self._batches.pop(key, None)
        if not batch or not batch.get("parts"):
            return None
        timer = batch.get("timer")
        if timer is not None:
            timer.cancel()
        parts = batch["parts"]
        combined = "\n\n".join(part for part, _ in parts)
        return combined, parts[-1][1]

    def _flush_batch(self, key: str) -> None:
        popped = self._pop_batch(key)
        if popped is None:
            return
        combined, message = popped
        self._submit_outgoing(
            key, lambda: self._send_text_to_buyer(
                key, combined, message, confirm=True))

    def _flush_batch_now(self, key: Any) -> None:
        """Сразу отправить накопленный батч (перед фото/командой темы,
        чтобы порядок сообщений покупателю не перемешался)."""
        popped = self._pop_batch(str(key))
        if popped is None:
            return
        combined, message = popped
        self._send_text_to_buyer(str(key), combined, message, confirm=True)

    def _send_text_to_buyer(self, funpay_chat_id: Any, text: str,
                            message: Any = None,
                            confirm: bool = False) -> bool:
        handler = getattr(self.engine, "handler", None)
        if handler is None:
            logger.warning("Синхронизация чатов: сообщение в FunPay-чат %s "
                           "не ушло — движок FunPay не подключён",
                           funpay_chat_id)
            if message is not None:
                self._reply(message, "❌ Сообщение покупателю не "
                                     "отправилось: FunPay не подключён. "
                                     "Проверьте /menu → 🔑 FunPay.")
            return False
        # Эхо запоминаем до отправки: событие FunPay может прийти раньше,
        # чем send_to_buyer вернётся.
        self._remember_sent(funpay_chat_id, text)
        try:
            handler.send_to_buyer(int(funpay_chat_id), text)
        except Exception as exc:  # noqa: BLE001
            reason = str(exc).strip()[:200] or type(exc).__name__
            logger.warning("Синхронизация чатов: сообщение в FunPay-чат %s "
                           "не ушло (%s: %s)", funpay_chat_id,
                           type(exc).__name__, reason)
            if message is not None:
                self._reply(message, "❌ Сообщение покупателю не "
                                     f"отправилось: {_esc(reason)}")
            return False
        logger.info("Синхронизация чатов: сообщение из темы отправлено "
                    "покупателю в FunPay-чат %s (%s симв.)",
                    funpay_chat_id, len(str(text or "")))
        if confirm and message is not None:
            # Подтверждение в теме: видно, что именно ушло покупателю
            # (команда-заготовка сама не уходит, уходит её текст).
            shown = str(text or "")
            if len(shown) > 3000:
                shown = shown[:3000] + "…"
            self._reply(message, "✅ Отправлено покупателю:\n\n"
                                 f"{_esc(shown)}")
        return True

    def _send_image_to_buyer(self, message: Any,
                             funpay_chat_id: str) -> None:
        main = self.main_bot
        if main is None:
            logger.warning("Синхронизация чатов: картинка в FunPay-чат %s "
                           "не ушла — основной бот недоступен",
                           funpay_chat_id)
            self._reply(message, "❌ Картинка покупателю не отправилась: "
                                 "основной бот недоступен.")
            return
        photo = getattr(message, "photo", None)
        document = getattr(message, "document", None)
        sticker = getattr(message, "sticker", None)
        file_obj = (photo[-1] if photo else document or sticker)
        if file_obj is None:
            return
        if int(getattr(file_obj, "file_size", 0) or 0) >= 20 * 1024 * 1024:
            self._reply(message, "❌ Размер файла не должен превышать 20 МБ.")
            return
        try:
            info = main.get_file(file_obj.file_id)
            payload = main.download_file(info.file_path)
            if str(getattr(info, "file_path", "")).endswith(".webp"):
                payload = self._webp_to_jpeg(payload)
            image_id = self.engine.upload_image(payload, "chat")
            self.engine.send_image_to_buyer(int(funpay_chat_id), image_id)
        except Exception as exc:  # noqa: BLE001
            reason = str(exc).strip()[:200] or type(exc).__name__
            logger.warning("Синхронизация чатов: картинка в FunPay-чат %s "
                           "не ушла (%s: %s)", funpay_chat_id,
                           type(exc).__name__, reason)
            self._reply(message, "❌ Картинка покупателю не отправилась: "
                                 f"{_esc(reason)}")
            return
        logger.info("Синхронизация чатов: картинка из темы отправлена "
                    "покупателю в FunPay-чат %s", funpay_chat_id)

    @staticmethod
    def _webp_to_jpeg(payload: bytes) -> bytes:
        from PIL import Image

        image = Image.open(io.BytesIO(payload)).convert("RGBA")
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.split()[3])
        buffer = io.BytesIO()
        background.save(buffer, format="JPEG")
        return buffer.getvalue()

    def _topic_command(self, command: str, message: Any,
                       funpay_chat_id: str) -> None:
        chat_name = self._chat_names.get(funpay_chat_id, "")
        account = getattr(self.engine, "account", None)
        if command == "link":
            self._link_command(
                message, getattr(message, "message_thread_id", None))
            return
        if command == "watch":
            text = ""
            if account is not None:
                try:
                    chat = account.get_chat(int(funpay_chat_id),
                                            with_history=False)
                    looking = str(getattr(chat, "looking_text", "") or "")
                    link = str(getattr(chat, "looking_link", "") or "")
                    if looking and link:
                        text = (f"<b><i>Смотрит:</i></b> "
                                f"<a href=\"{_esc(link)}\">{_esc(looking)}</a>")
                except Exception:  # noqa: BLE001
                    logger.debug("watch чата %s не удался", funpay_chat_id,
                                 exc_info=True)
            self._reply(message, text or
                        f"<b>Пользователь <code>{_esc(chat_name or funpay_chat_id)}"
                        "</code> ничего не смотрит.</b>")
            return
        # history / full_history
        limit = 25 if command == "history" else 200
        messages = self._chat_history(funpay_chat_id, chat_name, limit)
        if not messages:
            self._reply(message, "🕘 История чата пуста или недоступна.")
            return
        lines: list[str] = []
        for msg in messages:
            formatted, _only_self = self._format_message(msg)
            if formatted:
                lines.append(formatted)
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) + 2 > 3800 and chunk:
                self._reply(message, chunk)
                chunk = ""
            chunk = f"{chunk}\n\n{line}" if chunk else line
        if chunk:
            self._reply(message, chunk)

    def _chat_history(self, funpay_chat_id: str, chat_name: str,
                      limit: int) -> list[Any]:
        account = getattr(self.engine, "account", None)
        if account is None:
            return []
        try:
            if limit <= 25:
                history = account.get_chat_history(
                    int(funpay_chat_id), interlocutor_username=chat_name)
                return list(history or [])[-limit:]
            collected: list[Any] = []
            last_id = None
            for _page in range(10):
                if last_id is None:
                    history = account.get_chat_history(
                        int(funpay_chat_id),
                        interlocutor_username=chat_name)
                else:
                    history = account.get_chat_history(
                        int(funpay_chat_id), last_id,
                        interlocutor_username=chat_name)
                history = list(history or [])
                if not history:
                    break
                collected = history + collected
                new_last = getattr(history[0], "id", None)
                if new_last is None or new_last == last_id \
                        or len(collected) >= limit:
                    break
                last_id = new_last
                self._sleep(0.5)
            return collected[-limit:]
        except Exception:  # noqa: BLE001
            logger.debug("История чата %s недоступна", funpay_chat_id,
                         exc_info=True)
            return []
