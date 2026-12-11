"""Конфигурация SpaceFunPay: один JSON-файл, человекочитаемый и правится руками.

Структура (см. также ``config.example.json`` в корне репозитория)::

    {
      "funpay":   {"golden_key": "...", "user_agent": "...", "proxy": null,
                   "locale": "ru", "requests_delay": 6},
      "telegram": {"token": "...", "admin_ids": [123], "notification_chat_ids": []},
      "modules":  {"auto_delivery": true, "auto_response": true, "auto_raise": true,
                   "always_online": true, "greeting": false,
                   "restore_lots": true, "deactivate_empty": true},
      "raise":    {"check_interval_seconds": 300, "min_interval_seconds": 3600,
                   "exclude_category_ids": []},
      "delivery": {"rules": [...]},
      "auto_response": {"greeting_text": "...", "rules": [...]},
      "notifications": {"new_order": true, "new_message": true,
                        "delivery": true, "raise": true, "order_status": true}
    }

Правила автовыдачи и автоответов живут прямо в конфиге: так панель в Telegram
и ручная правка файла не расходятся между собой.
"""
from __future__ import annotations

import copy
import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "funpay": {
        "golden_key": "",
        "user_agent": "",
        "proxy": None,
        "locale": "ru",
        "requests_delay": 6,
    },
    "telegram": {
        "token": "",
        "admin_ids": [],
        "notification_chat_ids": [],
        "proxy": None,       # прокси для Telegram API (http:// или socks5://)
        "language": "ru",    # язык панели: "ru" | "en"
    },
    "modules": {
        "auto_delivery": True,
        "auto_response": True,
        "auto_raise": True,
        "always_online": True,
        "greeting": True,
        "restore_lots": True,
        "deactivate_empty": True,
        "thank_you": False,      # благодарность покупателю после автовыдачи
        "order_confirm_reply": True,  # спасибо+отзыв при подтверждении (CLOSED)
        "seller_done_command": True,   # команда продавца /готово в чате FunPay
        "after_payment_message": False,  # своё сообщение после оплаты (обычно
        # выключено: сообщение после оплаты уже настроено в самом лоте FunPay)
        "multi_delivery": True,  # выдавать по количеству единиц в заказе
        "review_reply": False,   # автоответ на отзыв покупателя
        "blacklist": True,       # чёрный список: не отвечать и не выдавать
        "low_stock": True,       # предупреждение о низком остатке склада
        "ai_chat_assistant": True,  # ИИ-помощник в чатах: #ai <вопрос> (1.9.24)
        "tg_username_message": True,  # сообщение с username из поля заказа (Stars)
    },
    # ИИ-помощник в чатах FunPay (#ai): лимит вопроса, кулдауна нет.
    # В конкретном чате продавец выключает/включает командами #aioff/#aion.
    "ai_chat": {"max_question_chars": 500},
    "raise": {
        "check_interval_seconds": 300,
        "min_interval_seconds": 3600,
        "exclude_category_ids": [],   # устаревший ключ, мигрирует в disabled
        "disabled_category_ids": [],  # категории, где поднятие выключено вручную
        "cache_ttl_seconds": 21600,   # как часто перечитывать свои лоты (6 часов)
        "stagger_seconds": 10,        # пауза между поднятиями разных категорий
    },
    "delivery": {
        # Правило: {"name": "...", "subcategory_id": 123|null, "lot_id": 456|null,
        #           "description_contains": "..."|null, "goods_file": "goods/xxx.txt",
        #           "template": "... $goods ...", "enabled": true}
        "rules": [],
        "out_of_stock_template": (
            "Здравствуйте, $username! Товар по заказу #$order_id временно закончился. "
            "Продавец уже получил уведомление и скоро всё решит."
        ),
        "delay_seconds": 0,        # задержка перед выдачей товара
        "low_stock_threshold": 3,  # предупреждать, когда осталось <= этого числа
    },
    "auto_response": {
        "greeting_text": "Здравствуйте, $username! Чем могу помочь?",
        # Правило: {"trigger": "привет", "mode": "exact"|"contains",
        #           "response": "...", "enabled": true}
        "rules": [],
        "cooldown_seconds": 0,     # мин. пауза между автоответами в одном чате
        "only_first_message": False,  # автоответ только на первое сообщение чата
    },
    # Шаблоны сообщений по событиям (редактируются в панели: Шаблоны).
    # greeting/out_of_stock при миграции подтягиваются из старых ключей.
    "templates": {
        "greeting": "Здравствуйте, $username! Чем могу помочь?",
        "out_of_stock": (
            "Здравствуйте, $username! Товар по заказу #$order_id временно закончился. "
            "Продавец уже получил уведомление и скоро всё решит."
        ),
        "thank_you": (
            "Спасибо за покупку, $username! Если товар подошёл, буду благодарен "
            "за отзыв по заказу #$order_id ⭐"
        ),
        "review_reply": "Спасибо за отзыв, $username! Рады, что всё понравилось ⭐",
        # Продавец написал /готово в чат -> бот шлёт этот текст покупателю.
        "order_done": (
            "✅ ▸ Заказ успешно выполнен! Пожалуйста, проверьте наличие товара "
            "в игре, затем зайдите в раздел «Покупки», выберите заказ в списке "
            "и нажмите кнопку «Подтвердить выполнение заказа», чтобы завершить "
            "процесс\n"
            "➡️ ▸ Войдите в игру, чтобы проверить купленные предметы. Если они "
            "не доставлены, перезапустите игру и проверьте ещё раз"
        ),
        # Покупатель подтвердил заказ (CLOSED) -> спасибо + просьба об отзыве.
        "order_confirm": (
            "🙏 ▸ Спасибо за заказ, $username!\n"
            "💫 ▸ Буду очень благодарен, если оставите отзыв к нашему заказу. "
            "Это поможет мне в работе и будет полезно будущим покупателям"
        ),
        # Отзыв уже оставлен до подтверждения -> только благодарность,
        # без просьбы оставить отзыв ещё раз (1.9.38). «-» в панели
        # делает шаблон пустым, и бот в этом случае ничего не пишет.
        "order_confirm_reviewed": "🙏 ▸ Спасибо за заказ и отзыв, $username!",
        # Только если включён модуль after_payment_message (по умолчанию выкл:
        # сообщение после оплаты обычно уже задано в самом лоте на FunPay).
        "after_payment": (
            "⚡️ ▸ Спасибо за оплату, $username! Пришлите, пожалуйста, данные "
            "для доната: ID и сервер (пример: 174273 (6392))"
        ),
        # Покупатель заполнил поле username при покупке (Telegram Stars):
        # бот подтверждает, куда уйдёт товар. Шлётся только если поле
        # реально заполнено в заказе.
        "tg_username": (
            "⭐ ▸ $stars звёзд будет отправлено на юз @$tg_username. "
            "Ожидайте их в течение 5 минут. На время отправки не меняйте "
            "свой юзернейм"
        ),
        "delivery": (
            "Здравствуйте, $username! Спасибо за покупку.\n"
            "Ваш товар по заказу #$order_id:\n$goods\n"
            "Если что-то не работает — напишите сюда, помогу."
        ),
    },
    # Чёрный список покупателей: ни автоответов, ни автовыдачи.
    "blacklist": {
        "usernames": [],
        "user_ids": [],
        # Независимые блокировки для покупателей из чёрного списка:
        "block_delivery": True,
        "block_response": True,
        "block_notify_messages": False,
        "block_notify_orders": False,
        "block_notify_commands": False,
    },
    # Заготовки ответов покупателям (отправка из уведомлений).
    "reply_templates": [],
    # Ответы на отзывы по оценке: {"1": {"enabled": bool, "text": "..."}, ...}
    "review_reply": {},
    # Команды продавца в чате FunPay (через запятую): написал /готово —
    # бот отправил шаблон order_done. exact=True — только точное совпадение.
    "seller_commands": {"commands": "/готово", "exact": True},
    # Дополнительные команды продавца со своими текстами:
    # {"/готовомлбб": "текст...", "/баланс": "текст..."}
    "seller_command_templates": {},
    # Единый список команд продавца 1.8.0:
    # {"/готово": {"text": "...", "enabled": true}, ...}
    # Старые ключи выше синхронизируются для отката.
    "seller_command_items": {},
    # Версия структуры панели/процесса; миграция 1.8.0 применяется один раз.
    "panel_version": 190,
    # Встроенные модули (бывшие плагины): напоминания, авто-возврат ЧС,
    # SRAS, демпинг. Всё, что трогает деньги/цены, по умолчанию выключено.
    "native": {},
    # Фоновый скан своих лотов по всем играм (включая деактивированные).
    # speed: "fast" (пауза 1.5→0.6 сек) или "normal" (2.5→1.2 сек),
    # темп адаптивный, при 429 скан сам замедляется. Старый ключ
    # delay_seconds (<=1.3.0) см. миграцию ниже.
    "lots_scan": {"speed": "fast"},
    # Расписания фоновых действий (раздел «⏰ Время»): интервал или
    # время суток по Москве; последние запуски — schedules_state.
    "schedules": {},
    "schedules_state": {},
    # Задержки сообщений по заказам, минуты (0 — сразу).
    # Загруженные на FunPay фото автовыдачи: [{"id": 123, "at": ts}].
    "uploaded_photos": [],
    "order_messages": {"after_payment_delay_minutes": 0,
                       "confirm_delay_minutes": 0},
    # Подпись в начале исходящих сообщений покупателям ("" — без подписи).
    "watermark": "",
    "greeting": {
        "cooldown_days": 1,
        "only_new_chats": False,
        "ignore_system": True,
    },
    # Список прокси FunPay для выбора в панели.
    "proxies": [],
    # Типы уведомлений по чатам: {"<chat_id>": {"new_order": false, ...}}
    "notification_chats": {},
    "plugins": {
        "disabled": [],  # имена файлов плагинов без .py, которые не загружать
        "pinned": [],    # закреплённые плагины (сверху списка)
    },
    "notifications": {
        "new_order": True,
        "new_message": True,
        "delivery": True,
        "raise": True,
        "order_status": True,
        "review": True,
        "low_stock": True,
        "system": True,
        "command": True,
        "bot_start": True,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


@dataclass
class Config:
    """Обёртка над словарём конфига с сохранением в файл."""

    path: Path
    data: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_CONFIG))
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # --- загрузка / сохранение -------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "Config":
        path = Path(path)
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"Конфиг {path} должен быть JSON-объектом.")
            data = _deep_merge(DEFAULT_CONFIG, raw)
            _migrate(data, raw)
            config = cls(path=path, data=data)
            # Одноразовую миграцию 1.8.0 записываем сразу, чтобы при
            # следующем запуске ручные тумблеры уже не перезатирались.
            try:
                if int(raw.get("panel_version") or 0) < 190:
                    config.save()
            except (TypeError, ValueError, OSError):
                pass
            return config
        data = copy.deepcopy(DEFAULT_CONFIG)
        return cls(path=path, data=data)

    def reload(self) -> None:
        """Перечитать конфиг с диска (после восстановления бэкапа)."""
        fresh = Config.load(self.path)
        with self._lock:
            self.data = fresh.data

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)  # в конфиге golden_key и токен бота
            except OSError:
                pass

    # --- доступ к секциям ------------------------------------------------------
    def section(self, name: str) -> dict[str, Any]:
        value = self.data.setdefault(name, {})
        if not isinstance(value, dict):
            raise ValueError(f"Секция конфига {name!r} должна быть объектом.")
        return value

    @property
    def golden_key(self) -> str:
        return str(self.section("funpay").get("golden_key") or "").strip()

    @property
    def user_agent(self) -> str:
        return str(self.section("funpay").get("user_agent") or "").strip()

    @property
    def proxy(self) -> dict[str, str] | None:
        proxy = self.section("funpay").get("proxy")
        if not proxy:
            return None
        if isinstance(proxy, str):
            return {"http": proxy, "https": proxy}
        if isinstance(proxy, dict):
            return {str(k): str(v) for k, v in proxy.items() if v} or None
        return None

    @property
    def locale(self) -> str:
        locale = str(self.section("funpay").get("locale") or "ru").lower()
        return locale if locale in ("ru", "en", "uk") else "ru"

    @property
    def requests_delay(self) -> float:
        try:
            return max(1.0, float(self.section("funpay").get("requests_delay") or 6))
        except (TypeError, ValueError):
            return 6.0

    @property
    def telegram_token(self) -> str:
        return str(self.section("telegram").get("token") or "").strip()

    @property
    def admin_ids(self) -> list[int]:
        return _int_list(self.section("telegram").get("admin_ids"))

    @property
    def notification_chat_ids(self) -> list[int]:
        ids = _int_list(self.section("telegram").get("notification_chat_ids"))
        # Если отдельные чаты уведомлений не заданы — шлём админам в личку.
        return ids or self.admin_ids

    def module_enabled(self, name: str) -> bool:
        return bool(self.section("modules").get(name, False))

    def set_module(self, name: str, enabled: bool) -> None:
        with self._lock:
            self.section("modules")[name] = bool(enabled)
            self.save()

    def notification_enabled_for_chat(self, chat_id: object,
                                      name: str | None) -> bool:
        """Включён ли тип уведомления для конкретного чата (поверх общих)."""
        if not name:
            return True
        per_chat = (self.data.get("notification_chats") or {}).get(str(chat_id)) or {}
        if name in per_chat:
            return bool(per_chat[name])
        return self.notification_enabled(name)

    def notification_enabled(self, name: str) -> bool:
        return bool(self.section("notifications").get(name, True))


    # --- язык и прокси Telegram ------------------------------------------------
    @property
    def language(self) -> str:
        lang = str(self.section("telegram").get("language") or "ru").lower()
        return lang if lang in ("ru", "en", "uk") else "ru"

    @property
    def telegram_proxy(self) -> str | None:
        proxy = self.section("telegram").get("proxy")
        if not proxy:
            return None
        if isinstance(proxy, dict):
            proxy = proxy.get("https") or proxy.get("http")
        proxy = str(proxy).strip()
        return proxy or None

    # --- шаблоны -----------------------------------------------------------------
    def template(self, name: str) -> str:
        """Текст шаблона события с откатом на старые ключи конфига."""
        section = self.section("templates")
        if name in section:
            # Явно пустой шаблон («-» в панели) — осознанно пусто,
            # не откатываемся на старые ключи и дефолты.
            return str(section.get(name) or "")
        if name == "greeting":
            return str(self.section("auto_response").get("greeting_text") or "")
        if name == "out_of_stock":
            return str(self.section("delivery").get("out_of_stock_template") or "")
        return ""

    def set_template(self, name: str, text: str) -> None:
        with self._lock:
            self.section("templates")[name] = text
            # Старые ключи держим в синхроне для отката на прошлую версию.
            if name == "greeting":
                self.section("auto_response")["greeting_text"] = text
            if name == "out_of_stock":
                self.section("delivery")["out_of_stock_template"] = text
            if name == "order_done":
                items = self.data.get("seller_command_items")
                if isinstance(items, dict) and "/готово" in items:
                    entry = items["/готово"]
                    if isinstance(entry, dict):
                        entry["text"] = text
            self.save()

    def seller_done_commands(self) -> list[str]:
        """Команды продавца («/готово» и т.п.), нормализованные к нижнему регистру."""
        raw = self.section("seller_commands").get("commands") or ""
        if isinstance(raw, (list, tuple)):
            raw = ",".join(str(x) for x in raw)
        commands = []
        for part in str(raw).replace(";", ",").replace("\n", ",").split(","):
            command = part.strip().casefold()
            if command and command not in commands:
                commands.append(command)
        return commands or ["/готово"]

    @staticmethod
    def normalize_seller_command(command: Any) -> str:
        command = str(command or "").strip().casefold()
        if command and not command.startswith("/"):
            command = "/" + command
        return command

    def seller_command_items(self) -> list[dict[str, Any]]:
        """Все команды продавца одним списком: команда, текст, вкл/выкл."""
        raw = self.data.get("seller_command_items")
        items: list[dict[str, Any]] = []
        if isinstance(raw, dict):
            for command, value in raw.items():
                command = self.normalize_seller_command(command)
                if not command:
                    continue
                if isinstance(value, dict):
                    text = str(value.get("text") or "")
                    enabled = bool(value.get("enabled", True))
                else:
                    text, enabled = str(value or ""), True
                if not text and command in self.seller_done_commands():
                    text = self.template("order_done")
                items.append({"command": command, "text": text,
                              "enabled": enabled})
        if items:
            # Ручная правка старых ключей после миграции тоже подхватывается.
            known = {i["command"] for i in items}
            extra = self.data.get("seller_command_templates") or {}
            for command in self.seller_done_commands():
                if command not in known:
                    items.append({
                        "command": command,
                        "text": str((extra.get(command)
                                     if isinstance(extra, dict) else "")
                                    or self.template("order_done")),
                        "enabled": True})
                    known.add(command)
            if isinstance(extra, dict):
                for command, text in extra.items():
                    command = self.normalize_seller_command(command)
                    if command and command not in known and str(text).strip():
                        items.append({"command": command, "text": str(text),
                                      "enabled": True})
            return items
        # Конфиг до миграции (например, создан вручную в тестах).
        extra = self.data.get("seller_command_templates") or {}
        seen: set[str] = set()
        for command in self.seller_done_commands():
            seen.add(command)
            items.append({"command": command,
                          "text": str(extra.get(command) or
                                      self.template("order_done")),
                          "enabled": True})
        if isinstance(extra, dict):
            for command, text in extra.items():
                command = self.normalize_seller_command(command)
                if command and command not in seen and str(text).strip():
                    items.append({"command": command, "text": str(text),
                                  "enabled": True})
        return items

    def seller_command_map(self) -> dict[str, str]:
        """Включённые команды продавца: команда -> текст заготовки."""
        return {item["command"]: item["text"]
                for item in self.seller_command_items()
                if item["enabled"] and item["text"].strip()}

    def _sync_seller_command_legacy(self, items: list[dict[str, Any]]) -> None:
        enabled = [i["command"] for i in items if i["enabled"]]
        self.section("seller_commands")["commands"] = \
            ", ".join(enabled) or "/готово"
        self.data["seller_command_templates"] = {
            i["command"]: i["text"] for i in items
            if i["command"] not in ("/готово",) and i["text"].strip()}
        for item in items:
            if item["command"] == "/готово" and item["text"].strip():
                self.section("templates")["order_done"] = item["text"]

    def save_seller_command_items(self, items: list[dict[str, Any]]) -> None:
        with self._lock:
            clean: dict[str, dict[str, Any]] = {}
            normalized: list[dict[str, Any]] = []
            for item in items:
                command = self.normalize_seller_command(item.get("command"))
                if not command or command in clean:
                    continue
                entry = {"command": command,
                         "text": str(item.get("text") or ""),
                         "enabled": bool(item.get("enabled", True))}
                clean[command] = {"text": entry["text"],
                                  "enabled": entry["enabled"]}
                normalized.append(entry)
            self.data["seller_command_items"] = clean
            self._sync_seller_command_legacy(normalized)
            self.save()

    def set_seller_command(self, command: str, text: str,
                           enabled: bool = True) -> str:
        command = self.normalize_seller_command(command)
        items = self.seller_command_items()
        for item in items:
            if item["command"] == command:
                item["text"] = text
                item["enabled"] = enabled
                break
        else:
            items.append({"command": command, "text": text,
                          "enabled": enabled})
        self.save_seller_command_items(items)
        return command

    def delete_seller_command(self, command: str) -> bool:
        command = self.normalize_seller_command(command)
        items = [i for i in self.seller_command_items()
                 if i["command"] != command]
        if len(items) == len(self.seller_command_items()):
            return False
        self.save_seller_command_items(items)
        return True

    # --- админы панели -------------------------------------------------------------
    def add_admin(self, user_id: int) -> tuple[bool, str]:
        user_id = int(user_id)
        with self._lock:
            ids = self.admin_ids
            if user_id in ids:
                return False, f"ID {user_id} уже в списке админов."
            ids.append(user_id)
            self.section("telegram")["admin_ids"] = ids
            self.save()
            return True, f"Админ {user_id} добавлен."

    def remove_admin(self, user_id: int, actor_id: int | None = None) -> tuple[bool, str]:
        """Убрать админа. Нельзя убрать последнего и самого себя."""
        user_id = int(user_id)
        with self._lock:
            ids = self.admin_ids
            if user_id not in ids:
                return False, f"ID {user_id} нет в списке админов."
            if actor_id is not None and int(actor_id) == user_id:
                return False, "Нельзя удалить самого себя из админов."
            if len(ids) <= 1:
                return False, "Нельзя удалить последнего админа — панель станет недоступна."
            ids.remove(user_id)
            self.section("telegram")["admin_ids"] = ids
            self.save()
            return True, f"Админ {user_id} удалён."

    # --- чёрный список ---------------------------------------------------------------
    def is_blacklisted(self, username: str | None = None,
                       user_id: Any = None) -> bool:
        if not self.module_enabled("blacklist"):
            return False
        blacklist = self.section("blacklist")
        if user_id not in (None, ""):
            try:
                if int(user_id) in _int_list(blacklist.get("user_ids")):
                    return True
            except (TypeError, ValueError):
                pass
        if username:
            names = {str(n).strip().casefold()
                     for n in blacklist.get("usernames") or []}
            return str(username).strip().casefold() in names
        return False

    def blacklist_add(self, entry: str) -> tuple[bool, str]:
        entry = str(entry).strip().lstrip("@")
        if not entry:
            return False, "Пустая запись."
        with self._lock:
            blacklist = self.section("blacklist")
            if entry.isdigit():
                ids = _int_list(blacklist.get("user_ids"))
                if int(entry) in ids:
                    return False, f"ID {entry} уже в чёрном списке."
                ids.append(int(entry))
                blacklist["user_ids"] = ids
            else:
                names = [str(n) for n in blacklist.get("usernames") or []]
                if entry.casefold() in {n.casefold() for n in names}:
                    return False, f"«{entry}» уже в чёрном списке."
                names.append(entry)
                blacklist["usernames"] = names
            self.save()
            return True, f"«{entry}» добавлен в чёрный список."

    def blacklist_remove(self, entry: str) -> tuple[bool, str]:
        entry = str(entry).strip().lstrip("@")
        with self._lock:
            blacklist = self.section("blacklist")
            if entry.isdigit():
                ids = _int_list(blacklist.get("user_ids"))
                if int(entry) not in ids:
                    return False, f"ID {entry} нет в чёрном списке."
                ids.remove(int(entry))
                blacklist["user_ids"] = ids
            else:
                names = [str(n) for n in blacklist.get("usernames") or []]
                kept = [n for n in names if n.casefold() != entry.casefold()]
                if len(kept) == len(names):
                    return False, f"«{entry}» нет в чёрном списке."
                blacklist["usernames"] = kept
            self.save()
            return True, f"«{entry}» убран из чёрного списка."

    # --- экспорт / импорт --------------------------------------------------------------
    def export_masked(self) -> dict[str, Any]:
        """Копия конфига для экспорта: секреты замаскированы."""
        data = copy.deepcopy(self.data)
        for section, key in SECRET_PATHS:
            if isinstance(data.get(section), dict) and data[section].get(key):
                data[section][key] = MASKED
        # Прокси могут содержать логин/пароль — маскируем целиком.
        for section in ("funpay", "telegram"):
            if isinstance(data.get(section), dict) and data[section].get("proxy"):
                data[section]["proxy"] = MASKED
        return data

    def import_data(self, incoming: Any) -> tuple[bool, str]:
        """Импорт конфига из файла. Текущие секреты сохраняются, если в
        импортируемом файле они замаскированы или отсутствуют."""
        if not isinstance(incoming, dict):
            return False, "Файл не похож на конфиг SpaceFunPay (нужен JSON-объект)."
        if not any(k in incoming for k in ("funpay", "telegram", "modules")):
            return False, "В файле нет секций SpaceFunPay — это не наш конфиг."
        with self._lock:
            current_secrets = {
                (section, key): (self.data.get(section) or {}).get(key)
                for section, key in SECRET_PATHS
            }
            current_proxies = {
                section: (self.data.get(section) or {}).get("proxy")
                for section in ("funpay", "telegram")
            }
            data = _deep_merge(DEFAULT_CONFIG, incoming)
            _migrate(data, incoming)
            for (section, key), value in current_secrets.items():
                incoming_value = (incoming.get(section) or {}).get(key)
                if not incoming_value or incoming_value == MASKED:
                    data[section][key] = value
            for section, value in current_proxies.items():
                incoming_value = (incoming.get(section) or {}).get("proxy")
                if not incoming_value or incoming_value == MASKED:
                    data[section]["proxy"] = value
            if not _int_list(data["telegram"].get("admin_ids")):
                # Импорт без админов отрезал бы доступ к панели.
                data["telegram"]["admin_ids"] = self.admin_ids
            self.data = data
            self.save()
            return True, "Конфиг импортирован. Секреты (golden_key, токен) сохранены текущие."

    # --- проверка готовности ---------------------------------------------------
    def problems(self) -> list[str]:
        """Чего не хватает для запуска (пустой список — можно стартовать)."""
        problems: list[str] = []
        if not self.golden_key:
            problems.append("не задан funpay.golden_key")
        if not self.user_agent:
            problems.append("не задан funpay.user_agent")
        if not self.telegram_token:
            problems.append("не задан telegram.token")
        if not self.admin_ids:
            problems.append("не задан ни один telegram.admin_ids")
        return problems

    @property
    def is_ready(self) -> bool:
        return not self.problems()


def _migrate(data: dict[str, Any], raw: dict[str, Any]) -> None:
    """Миграция конфига старых версий (<=1.1.x) на месте, без потери данных.

    - шаблоны приветствия/пустого склада переезжают в секцию templates,
      если там ещё дефолт, а в старых ключах задан свой текст;
    - raise.exclude_category_ids объединяется в disabled_category_ids.
    Старые ключи не удаляем: откат на старую версию продолжит работать.
    """
    templates = data.setdefault("templates", {})
    raw_templates = raw.get("templates") if isinstance(raw.get("templates"), dict) else {}
    old_greeting = (raw.get("auto_response") or {}).get("greeting_text")
    if old_greeting and "greeting" not in raw_templates:
        templates["greeting"] = old_greeting
    old_oos = (raw.get("delivery") or {}).get("out_of_stock_template")
    if old_oos and "out_of_stock" not in raw_templates:
        templates["out_of_stock"] = old_oos
    raise_cfg = data.setdefault("raise", {})
    disabled = {int(i) for i in _int_list(raise_cfg.get("disabled_category_ids"))}
    disabled.update(int(i) for i in _int_list(raise_cfg.get("exclude_category_ids")))
    raise_cfg["disabled_category_ids"] = sorted(disabled)
    # Скан лотов 1.3.1: вместо фиксированной паузы delay_seconds — режим
    # скорости. Значение 6 было дефолтом 1.3.0 (не ручной настройкой):
    # убираем его, чтобы применился быстрый адаптивный темп, а не старые
    # 6 сек. Другое значение считаем ручным: режим normal, а сама пауза
    # сохраняется как стартовая (движок читает её как legacy override).
    raw_scan = raw.get("lots_scan") if isinstance(raw.get("lots_scan"), dict) else {}
    scan_cfg = data.setdefault("lots_scan", {})
    if "speed" not in raw_scan and "delay_seconds" in raw_scan:
        try:
            legacy_delay = float(raw_scan["delay_seconds"])
        except (TypeError, ValueError):
            legacy_delay = 6.0
        if legacy_delay == 6.0:
            scan_cfg.pop("delay_seconds", None)
        else:
            scan_cfg["speed"] = "normal"
            scan_cfg["delay_seconds"] = legacy_delay
    # 1.8.0: единый список команд продавца из старых ключей. Тексты и
    # сами команды Maxim сохраняются; /готово берёт шаблон order_done.
    if not isinstance(data.get("seller_command_items"), dict) \
            or not data.get("seller_command_items"):
        items: dict[str, dict[str, Any]] = {}
        extra = data.get("seller_command_templates") or {}
        raw_commands = (data.get("seller_commands") or {}).get("commands") or ""
        if isinstance(raw_commands, (list, tuple)):
            raw_commands = ",".join(str(x) for x in raw_commands)
        order_done = str(templates.get("order_done") or "")
        for part in str(raw_commands).replace(";", ",").split(","):
            command = Config.normalize_seller_command(part)
            if command:
                items[command] = {
                    "text": str((extra.get(command) if isinstance(extra, dict)
                                 else "") or order_done),
                    "enabled": True,
                }
        if isinstance(extra, dict):
            for command, text in extra.items():
                command = Config.normalize_seller_command(command)
                if command and str(text).strip():
                    items[command] = {"text": str(text), "enabled": True}
        if not items:
            items["/готово"] = {"text": order_done, "enabled": True}
        data["seller_command_items"] = items
    # 1.8.0: рабочий процесс Maxim одним разом (дальше тумблеры его):
    # приветствие любому покупателю, кулдаун 1 день, системные игнорим;
    # после оплаты не дублируем сообщение лота; после подтверждения —
    # спасибо+отзыв; ответ на отзыв выключен; напоминание через 12 ч.
    try:
        panel_version = int(raw.get("panel_version") or 0)
    except (TypeError, ValueError):
        panel_version = 0
    if panel_version < 180:
        modules = data.setdefault("modules", {})
        modules["greeting"] = True
        modules["order_confirm_reply"] = True
        modules["after_payment_message"] = False
        modules["review_reply"] = False
        greeting = data.setdefault("greeting", {})
        greeting["cooldown_days"] = 1
        greeting["only_new_chats"] = False
        greeting["ignore_system"] = True
        native = data.setdefault("native", {})
        confirm = native.setdefault("confirm_reminder", {})
        if isinstance(confirm, dict):
            confirm["enabled"] = True
            confirm["delay_hours"] = 12
        data["panel_version"] = 180
    # 1.9.0: интервал демпинга задаёт Maxim сам, по умолчанию 1 минута
    # (60 было нашим старым дефолтом, а не его настройкой).
    if panel_version < 190:
        native = data.setdefault("native", {})
        price = native.setdefault("price_optimizer", {})
        if isinstance(price, dict) and price.get("interval_minutes") in (60, 60.0):
            price["interval_minutes"] = 1
        data["panel_version"] = 190
    # 1.9.9: группа кэшбека «без изменения цены» убрана; старый ключ
    # удаляем, чтобы игры из неё больше не считались замороженными.
    native = data.setdefault("native", {})
    if isinstance(native, dict):
        price = native.get("price_optimizer")
        if isinstance(price, dict):
            price.pop("cashback_frozen_games", None)


# Ключи, которые нельзя отдавать в экспорте конфига открытым текстом.
SECRET_PATHS = (("funpay", "golden_key"), ("telegram", "token"))
MASKED = "***"


def _int_list(value: Any) -> list[int]:
    result: list[int] = []
    for item in value or []:
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return result
