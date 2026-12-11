"""Дополнительные разделы Telegram-панели SpaceFunPay (1.2.0).

Шаблоны, пользователи, чёрный список, настройки/конфиг, статистика,
система и логи, плагины, лоты. Вынесено из telegram_bot.py, чтобы файлы
оставались читаемыми; класс подмешивается в TelegramPanel.
"""
from __future__ import annotations

import html
import io
import json
import re
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from . import __version__, system_info as sysinfo, templates
from .i18n import tr
from .chat_sync import SETTING_TITLES as CHAT_SYNC_SETTING_TITLES
from .lots import format_eta
from .schedules import ACTIONS as SCHEDULE_ACTIONS
from .schedules import Scheduler, format_spec, parse_schedule_input

logger = logging.getLogger("spacefunpay.telegram")

TEMPLATE_TITLES = {
    "greeting": "👋 Приветствие покупателя",
    "order_done": "✅ Заказ выполнен (команда /готово)",
    "order_confirm": "🙏 Спасибо + отзыв после подтверждения",
    "order_confirm_reviewed": "🙏 Спасибо, если отзыв уже оставлен",
    "delivery": "🚀 Выдача товара (шаблон по умолчанию)",
    "out_of_stock": "📭 Товар закончился",
    "thank_you": "🙏 Благодарность после автовыдачи",
    "after_payment": "💳 После оплаты (необязательно, модуль по умолчанию выкл)",
    "tg_username": "⭐ Username из поля заказа (Telegram Stars)",
    "review_reply": "⭐ Ответ на отзыв",
}

PAGE_SIZE = 8

# Поля лота, редактируемые из панели (только RU: EN не трогаем).
LOT_FIELD_LABELS = {
    "price": "Цена",
    "amount": "Количество",
    "title_ru": "Название (RU)",
    "description_ru": "Описание (RU)",
    "payment_msg_ru": "Сообщение после оплаты (RU)",
}

LOT_SORTS = [
    ("active", "🟢 активные первыми"),
    ("price_asc", "💰 цена ↑"),
    ("price_desc", "💰 цена ↓"),
    ("title", "🔤 по названию"),
]


def _short_value(value: Any, limit: int = 300) -> str:
    if value in (None, ""):
        return "—"
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _esc(value: Any) -> str:
    return html.escape(str(value))

def clip_label(text: Any, limit: int) -> str:
    """Обрезка только для кнопок (лимит Telegram) — с многоточием.

    В тексте сообщения названия лотов показываются целиком.
    """
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"



def paginate(items: list, page: int, per_page: int = PAGE_SIZE):
    """(срез страницы, номер страницы, всего страниц)."""
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = min(max(0, page), total_pages - 1)
    start = page * per_page
    return items[start:start + per_page], page, total_pages


def page_nav_row(prefix: str, page: int, total_pages: int):
    """Строка навигации по страницам или None, если страница одна."""
    if total_pages <= 1:
        return None
    row = []
    if page > 0:
        row.append(("⬅️", f"{prefix}:{page - 1}"))
    row.append((f"{page + 1}/{total_pages}", f"{prefix}:{page}"))
    if page < total_pages - 1:
        row.append(("➡️", f"{prefix}:{page + 1}"))
    return row


class PanelExtraMixin:
    """Экраны панели 1.2.0. Требует атрибутов TelegramPanel."""

    # --- общее ------------------------------------------------------------------
    def _lang(self) -> str:
        return self.config.language

    def _back_row(self, target: str = "menu:main"):
        return [(tr(self._lang(), "back"), target)]

    def _send_document(self, chat_id: int, filename: str, data: bytes,
                       caption: str = "") -> None:
        buffer = io.BytesIO(data)
        buffer.name = filename
        self.bot.send_document(chat_id, buffer, caption=caption or None)

    def _download_document(self, message: Any) -> tuple[str, bytes]:
        document = message.document
        file_info = self.bot.get_file(document.file_id)
        data = self.bot.download_file(file_info.file_path)
        return str(getattr(document, "file_name", "") or "file"), bytes(data)

    # --- шаблоны (живут на экранах своих функций, раздела-дубля нет) -------------
    TEMPLATE_OWNERS = {
        "greeting": "menu:greeting",
        "order_done": "ans:commands",
        "order_confirm": "ord:confirm_reply",
        "order_confirm_reviewed": "ord:confirm_reply",
        "delivery": "menu:delivery",
        "out_of_stock": "menu:delivery",
        "thank_you": "del:thankyou",
        "after_payment": "ord:after_payment",
        "tg_username": "ord:tg_username",
        "review_reply": "ord:review_reply",
    }

    def _template_owner(self, name: str) -> str:
        return self.TEMPLATE_OWNERS.get(name, "menu:main")

    def _open_owner_screen(self, data: str, chat_id: int,
                           user_id: int) -> None:
        """Открыть экран-владелец по его callback-данным."""
        from types import SimpleNamespace
        call = SimpleNamespace(
            data=data, id="cb",
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(
                message_id=self._panel_message.get(chat_id),
                chat=SimpleNamespace(id=chat_id)))
        self._handle_callback(call)

    def _show_templates(self, chat_id: int, message_id: int | None = None) -> None:
        # Совместимость со старыми кнопками: отдельного раздела шаблонов нет.
        self.show_main_menu(chat_id, message_id)

    def _callback_templates(self, data: str, chat_id: int, message_id: int,
                            user_id: int) -> None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        name = parts[2] if len(parts) > 2 else ""
        if name not in TEMPLATE_TITLES:
            self.show_main_menu(chat_id, message_id)
            return
        if action in ("edit", "set"):
            # Одно нажатие — сразу ввод нового текста (текущий и пример
            # показаны в приглашении), без промежуточного экрана.
            current = self.config.template(name)
            preview = templates.render(current, {
                "username": "Покупатель", "order_id": "ABC123",
                "lot_name": "Пример лота", "goods": "TEST-KEY-0000",
                "price": "199", "amount": 1, "rating": 5,
                "review_text": "Всё супер!", "seller": self.engine.username,
                "subcategory": "Ключи", "currency": "₽", "buyer_id": 555,
                "chat_id": "users-555-777", "tg_username": "username",
                "stars": 50,
            })
            self._pending[user_id] = {"action": "set_template_event",
                                      "data": {"name": name}}
            self._screen(
                chat_id,
                f"{TEMPLATE_TITLES[name]}\n\n"
                f"<b>Сейчас:</b>\n<code>{_esc(current)}</code>\n\n"
                f"<b>Пример:</b>\n{_esc(preview)}\n\n"
                "Пришлите новый текст. Переменные вида $username "
                "подставятся автоматически. «-» — пусто, сообщение "
                "не отправляется. /cancel — отмена.",
                [[("⬅️ Отмена", self._template_owner(name))]])

    # --- пользователи (админы панели) ----------------------------------------------
    def _show_users(self, chat_id: int, message_id: int | None = None,
                    user_id: int | None = None, page: int = 0) -> None:
        admins, page, total = paginate(self.config.admin_ids, page)
        rows = []
        for admin_id in admins:
            mark = " (вы)" if user_id is not None and admin_id == user_id else ""
            rows.append([(f"👤 {admin_id}{mark}", f"usr:info:{admin_id}")])
        nav = page_nav_row("usr:page", page, total)
        if nav:
            rows.append(nav)
        rows.append([("➕ Добавить админа", "usr:add")])
        rows.append(self._back_row())
        self._show(
            chat_id,
            "👥 <b>Пользователи панели</b>\n\n"
            "Эти Telegram ID имеют полный доступ к панели. "
            "Нажмите на пользователя, чтобы удалить его "
            "(последнего админа и самого себя удалить нельзя).",
            rows, message_id)

    def _callback_users(self, data: str, chat_id: int, message_id: int,
                        user_id: int) -> None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "add":
            self._pending[user_id] = {"action": "add_admin", "data": {}}
            self._screen(
                chat_id,
                "Пришлите числовой Telegram ID нового админа "
                "(узнать можно у @userinfobot). /cancel — отмена.")
            return
        target = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
        if action == "page":
            # Пагинация списка админов (раньше кнопка страницы
            # ничего не делала).
            self._show_users(chat_id, message_id, user_id,
                             page=target or 0)
            return
        if target is None:
            self._show_users(chat_id, message_id, user_id)
            return
        if action == "info":
            self._show(chat_id, f"👤 Админ <code>{target}</code>",
                       [[("🗑 Удалить из админов", f"usr:del:{target}")],
                        [("⬅️ К списку", "menu:users")]], message_id)
        elif action == "del":
            self._show(chat_id,
                       f"Удалить {target} из админов? Доступ к панели у него пропадёт сразу.",
                       [[("🗑 Да, удалить", f"usr:del_yes:{target}"),
                         ("⬅️ Нет", "menu:users")]], message_id)
        elif action == "del_yes":
            ok, message = self.config.remove_admin(target, actor_id=user_id)
            self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
            self._show_users(chat_id, message_id, user_id)

    # --- чёрный список -----------------------------------------------------------------
    def _blacklist_entries(self) -> list[str]:
        blacklist = self.config.section("blacklist")
        entries = [str(n) for n in blacklist.get("usernames") or []]
        entries += [str(i) for i in blacklist.get("user_ids") or []]
        return entries

    BLOCK_TITLES = {
        "block_delivery": "Не выдавать товар",
        "block_response": "Не отвечать автоответами",
        "block_notify_messages": "Не уведомлять о сообщениях",
        "block_notify_orders": "Не уведомлять о заказах",
        "block_notify_commands": "Не уведомлять о командах",
    }

    def _show_blacklist(self, chat_id: int, message_id: int | None = None,
                        page: int = 0) -> None:
        entries = self._blacklist_entries()
        page_items, page, total = paginate(entries, page)
        rows = []
        offset = page * PAGE_SIZE
        for i, entry in enumerate(page_items):
            rows.append([(f"🚫 {entry}", f"blk:del:{offset + i}")])
        nav = page_nav_row("blk:page", page, total)
        if nav:
            rows.append(nav)
        enabled = self.config.module_enabled("blacklist")
        section = self.config.section("blacklist")
        rows.append([("➕ Добавить", "blk:add"),
                     (f"{'✅' if enabled else '⬜'} Чёрный список", "blk:toggle")])
        for key, title in self.BLOCK_TITLES.items():
            rows.append([(f"{'✅' if section.get(key) else '⬜'} {title}",
                          f"blk:block:{key}")])
        rows.append([("♻️ Авто-возврат и ЧС за отзыв", "nat:refund")])
        rows.append(self._back_row())
        self._show(
            chat_id,
            "🚫 <b>Чёрный список покупателей</b>\n\n"
            f"Состояние: {'✅ включён' if enabled else '⬜ выключен'}. "
            "Нажмите запись, чтобы убрать её. Ниже — что именно "
            "блокировать покупателям из списка.\n\n"
            + ("Список пуст." if not entries else f"Записей: {len(entries)}"),
            rows, message_id)

    def _callback_blacklist(self, data: str, chat_id: int, message_id: int,
                            user_id: int) -> None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "toggle":
            self.config.set_module("blacklist",
                                   not self.config.module_enabled("blacklist"))
            self._show_blacklist(chat_id, message_id)
        elif action == "block" and len(parts) > 2 \
                and parts[2] in self.BLOCK_TITLES:
            section = self.config.section("blacklist")
            section[parts[2]] = not bool(section.get(parts[2]))
            self.config.save()
            self._show_blacklist(chat_id, message_id)
        elif action == "add":
            self._pending[user_id] = {"action": "blacklist_add", "data": {}}
            self._screen(
                chat_id,
                "Пришлите ник покупателя на FunPay или его числовой ID. /cancel — отмена.")
        elif action == "page":
            self._show_blacklist(chat_id, message_id,
                                 int(parts[2]) if len(parts) > 2 else 0)
        elif action in ("del", "del_yes"):
            entries = self._blacklist_entries()
            index = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            if not (0 <= index < len(entries)):
                self._show_blacklist(chat_id, message_id)
                return
            entry = entries[index]
            if action == "del":
                self._show(chat_id, f"Убрать «{_esc(entry)}» из чёрного списка?",
                           [[("🗑 Да, убрать", f"blk:del_yes:{index}"),
                             ("⬅️ Нет", "menu:blacklist")]], message_id)
            else:
                ok, message = self.config.blacklist_remove(entry)
                self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
                self._show_blacklist(chat_id, message_id)

    # --- настройки и конфиг ---------------------------------------------------------------
    def _scheduler(self) -> Scheduler:
        native = getattr(self, "native", None)
        if native is not None and getattr(native, "scheduler", None):
            return native.scheduler
        return Scheduler(self.config)

    def _show_settings(self, chat_id: int, message_id: int | None = None) -> None:
        """«Настройки и система» одним разделом (1.9.2): общие настройки,
        расписание фоновых действий, логи и управление процессом."""
        proxy = self.config.telegram_proxy
        commit = ""
        try:
            current = self.updater.current_commit()
            commit = current.describe() if current else ""
        except Exception:
            commit = ""
        info = sysinfo.system_info(self.base_dir, __version__, commit)
        lines = [
            "🛠 <b>Настройки и система</b>", "",
            f"Язык панели: {'русский' if self._lang() == 'ru' else 'English'}",
            f"Прокси Telegram: {_esc(proxy or 'нет')}",
            f"Подпись сообщений покупателям: "
            f"{_esc(self.config.data.get('watermark') or 'нет')}",
            "",
            f"SpaceFunPay {info['version']}"
            + (f" · коммит <code>{_esc(info['commit'])}</code>"
               if info["commit"] else ""),
            f"FunPay: {'🟢 ' + _esc(self.engine.username) if self.engine.running else '🔴 не подключён'}",
            f"Аптайм процесса: {sysinfo.format_uptime(info['process_uptime_seconds'])}",
            f"Python {info['python']} · PID {info['pid']}",
        ]
        if info.get("process_rss"):
            lines.append(f"Память бота: {info['process_rss']}")
        if info.get("memory"):
            lines.append(f"Память сервера: {info['memory']}")
        if info.get("disk"):
            lines.append(f"Диск: {info['disk']}")
        if info.get("load_average"):
            lines.append(f"Нагрузка (1/5/15 мин): {info['load_average']}")
        lines += ["",
                  "Настройки каждой функции (приветствие, автовыдача, "
                  "команды, заказы и т.д.) живут в её собственном "
                  "разделе главного меню."]
        rows = [
            [("⏰ Время", "set:time")],
            [("🌐 Язык панели", "set:lang"),
             ("🧦 Прокси Telegram", "set:tgproxy")],
            [("✍️ Подпись сообщений", "set:watermark")],
            [("⬇️ Экспорт конфига", "set:export"),
             ("⬆️ Импорт конфига", "set:import")],
            [("🗄 Бэкап", "set:backup"), ("ℹ️ О боте", "set:about")],
            [("📜 Последние логи", "sys:logs"),
             ("📄 Лог файлом", "sys:logs_file")],
            [("♻️ Перезапустить бота", "sys:restart_confirm"),
             ("⏹ Остановить бота", "sys:stop_confirm")],
            self._back_row(),
        ]
        self._show(chat_id, "\n".join(lines), rows, message_id)

    # --- ⏰ Время: расписания фоновых действий ---------------------------------
    def _show_time(self, chat_id: int,
                   message_id: int | None = None) -> None:
        scheduler = self._scheduler()
        lines = ["⏰ <b>Время</b>", "",
                 "Расписания всех периодических действий бота. "
                 "Нажми действие, чтобы настроить: интервал "
                 "(«каждые 12 часов») или время суток («23:59», "
                 "московское). Применяется сразу, без рестарта.", ""]
        rows = []
        for key, action in SCHEDULE_ACTIONS.items():
            spec = scheduler.get_spec(key)
            lines.append(f"{action['title']}: {format_spec(spec)}"
                         f" · следующий запуск: "
                         f"{scheduler.next_run_label(key)}")
            rows.append([(f"{action['title']} — {format_spec(spec)}",
                          f"set:time:{key}")])
        rows.append(self._back_row())
        self._show(chat_id, "\n".join(lines), rows, message_id)

    def _show_time_action(self, chat_id: int, key: str,
                          message_id: int | None = None) -> None:
        action = SCHEDULE_ACTIONS.get(key)
        if action is None:
            self._show_time(chat_id, message_id)
            return
        scheduler = self._scheduler()
        spec = scheduler.get_spec(key)
        note = ""
        if key == "sbp_rates":
            note = ("\nТа же настройка, что интервал проверки ставок "
                    "СБП в разделе «🏷 Мои лоты и демпинг»: изменишь здесь — "
                    "там сразу то же значение, и наоборот.\n")
        elif key == "demping":
            note = ("\nТа же настройка, что интервал проверки цен в "
                    "разделе «🏷 Мои лоты и демпинг».\n")
        elif key == "raise":
            note = ("\nТа же настройка, что интервал проверки в "
                    "разделе «⬆️ Поднятие лотов».\n")
        elif key == "donatov":
            note = ("\nТа же настройка, что интервал проверки в "
                    "разделе «🏪 Donatov».\n")
        elif key == "lots_scan":
            note = ("\nПолный скан всех игр обновляет кэш своих лотов "
                    "(как ручная сверка в «Мои лоты»). Скан долгий, "
                    "интервал — не чаще раза в час.\n")
        elif key == "backup":
            note = ("\nБэкап придёт файлом в личку админу.\n")
        rows = [
            [("⏱ Интервал…", f"set:time_interval:{key}"),
             ("🕐 Время суток…", f"set:time_daily:{key}")],
        ]
        presets = {
            "lots_scan": [("Каждые 12 часов", 12 * 3600),
                          ("Каждые 24 часа", 24 * 3600)],
            "backup": [("Каждые 24 часа", 24 * 3600),
                       ("Ежедневно в 23:59", None)],
            "sbp_rates": [("Каждые 15 минут", 900),
                          ("Каждый час", 3600)],
            "demping": [("Каждую минуту", 60), ("Каждые 5 минут", 300)],
            "raise": [("Каждые 5 минут", 300), ("Каждые 15 минут", 900)],
            "trade_mode": [("Каждые 5 минут", 300),
                           ("Каждые 15 минут", 900)],
            "sras": [("Каждые 15 минут", 900), ("Каждый час", 3600)],
            "donatov": [("Каждый час", 3600), ("Каждые 6 часов", 21600)],
        }.get(key, [])
        preset_row = []
        for label, seconds in presets:
            if seconds is None:
                preset_row.append((label, f"set:time_daily_preset:{key}"))
            else:
                preset_row.append((label, f"set:time_preset:{key}:{seconds}"))
        if preset_row:
            rows.append(preset_row)
        if action["optional"]:
            rows.append([("⬜ Выключить расписание", f"set:time_off:{key}")])
        rows.append(self._back_row())
        self._show(
            chat_id,
            f"⏰ <b>{action['title']}</b>\n\n"
            f"Сейчас: {format_spec(spec)}\n"
            f"Следующий запуск: {scheduler.next_run_label(key)}\n"
            f"{note}\n"
            "Интервал: «каждые 12 часов», «каждые 5 минут». "
            "Время суток: «23:59» (можно несколько через запятую, "
            "московское время).",
            rows, message_id)

    def _callback_settings(self, data: str, chat_id: int, message_id: int,
                           user_id: int) -> None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "time":
            if len(parts) > 2 and parts[2] in SCHEDULE_ACTIONS:
                self._show_time_action(chat_id, parts[2], message_id)
            else:
                self._show_time(chat_id, message_id)
        elif action in ("time_interval", "time_daily") and len(parts) > 2:
            key = parts[2]
            title = SCHEDULE_ACTIONS.get(key, {}).get("title", key)
            self._pending[user_id] = {
                "action": "schedule_input", "data": {"key": key}}
            if action == "time_interval":
                prompt = (f"⏱ <b>{title}: интервал</b>\n\n"
                          "Пришли интервал: «каждые 12 часов», "
                          "«каждые 5 минут», «30 секунд». "
                          "/cancel — отмена.")
            else:
                prompt = (f"🕐 <b>{title}: время суток</b>\n\n"
                          "Пришли время по Москве: «23:59» или "
                          "несколько через запятую «12:00, 23:59». "
                          "/cancel — отмена.")
            self._screen(chat_id, prompt,
                         [[("⬅️ Отмена", f"set:time:{key}")]])
        elif action == "time_preset" and len(parts) > 3:
            key = parts[2]
            self._scheduler().set_spec(
                key, {"mode": "interval", "seconds": float(parts[3])})
            self._note(chat_id, "⏰ Расписание сохранено.")
            self._show_time_action(chat_id, key, message_id)
        elif action == "time_daily_preset" and len(parts) > 2:
            key = parts[2]
            self._scheduler().set_spec(
                key, {"mode": "daily", "times": ["23:59"]})
            self._note(chat_id, "⏰ Расписание сохранено.")
            self._show_time_action(chat_id, key, message_id)
        elif action == "time_off" and len(parts) > 2:
            key = parts[2]
            try:
                self._scheduler().set_spec(key, {"mode": "off"})
                self._note(chat_id, "⏰ Расписание выключено.")
            except ValueError as exc:
                self._note(chat_id, f"❌ {_esc(exc)}")
            self._show_time_action(chat_id, key, message_id)
        elif action == "lang":
            self._show(chat_id, "🌐 Язык панели / Panel language",
                       [[("🇷🇺 Русский", "set:lang_ru"), ("🇬🇧 English", "set:lang_en")],
                        [("🇺🇦 Українська", "set:lang_uk")],
                        [("⬅️ Назад", "menu:settings")]], message_id)
        elif action in ("lang_ru", "lang_en", "lang_uk"):
            self.config.section("telegram")["language"] = action[-2:]
            self.config.save()
            self.show_main_menu(chat_id, message_id)
        elif action == "locale":
            order = ["ru", "en", "uk"]
            current = self.config.locale
            nxt = order[(order.index(current) + 1) % len(order)]
            self.config.section("funpay")["locale"] = nxt
            self.config.save()
            self._show(
                chat_id, f"🌍 Локаль FunPay: {nxt}. Переподключаюсь…")
            threading.Thread(target=lambda: self._reconnect_and_report(chat_id),
                             daemon=True).start()
        elif action == "only_first":
            section = self.config.section("auto_response")
            section["only_first_message"] = not bool(section.get("only_first_message"))
            self.config.save()
            self._show_answer_rules(chat_id, message_id)
        elif action == "export":
            payload = json.dumps(self.config.export_masked(),
                                 ensure_ascii=False, indent=2).encode("utf-8")
            self._send_document(
                chat_id, "spacefunpay-config.json", payload,
                caption="⚙️ Конфиг SpaceFunPay. golden_key, токен бота и прокси "
                        "в файле замаскированы (***) — при импорте текущие "
                        "секреты сохранятся.")
            self._note(chat_id, "📄 Конфиг отправлен файлом ниже.")
            self._show_settings(chat_id, message_id)
        elif action == "import":
            self._pending[user_id] = {"action": "config_import", "data": {}}
            self._screen(
                chat_id,
                "Пришлите файл конфига .json документом. Текущие golden_key, "
                "токен и прокси сохранятся, если в файле они замаскированы. "
                "/cancel — отмена.")
        elif action == "watermark":
            self._pending[user_id] = {"action": "set_watermark", "data": {}}
            self._screen(
                chat_id,
                "Подпись в начале каждого сообщения покупателям (например 🪐). "
                "Слово «выкл» — убрать подпись. /cancel — отмена.")
        elif action == "greeting":
            self._show_greeting(chat_id, message_id)
        elif action in ("greet_only_new", "greet_ignore_system"):
            section = self.config.section("greeting")
            key = "only_new_chats" if action == "greet_only_new" else "ignore_system"
            section[key] = not bool(section.get(key, True))
            self.config.save()
            self._show_greeting(chat_id, message_id)
        elif action == "greet_cooldown":
            self._pending[user_id] = {"action": "set_greet_cooldown", "data": {}}
            self._screen(
                chat_id, "Кулдаун приветствия в днях: повторно в том же чате бот "
                         "поздоровается не раньше этого срока (0 — каждый раз). "
                         "/cancel — отмена.")
        elif action == "seller_done":
            self._show_seller_commands(chat_id, message_id)
        elif action == "seller_exact":
            section = self.config.section("seller_commands")
            section["exact"] = not bool(section.get("exact", True))
            self.config.save()
            self._show_seller_commands(chat_id, message_id)
        elif action == "seller_commands":
            self._pending[user_id] = {"action": "set_seller_commands", "data": {}}
            self._screen(
                chat_id,
                "Команды продавца через запятую, например: /готово, /done\n"
                "Вы напишете команду в чат с покупателем на FunPay — бот сразу "
                "отправит туда шаблон «Заказ выполнен». /cancel — отмена.")
        elif action == "reviews":
            self._show_review_reply(chat_id, message_id)
        elif action.startswith("review_star"):
            star = parts[2]
            per_star = self.config.data.setdefault("review_reply", {})
            entry = per_star.setdefault(star, {"enabled": False, "text": ""})
            rows = [
                [("⬜ Выключить" if entry.get("enabled") else "✅ Включить",
                  f"set:review_toggle:{star}"),
                 ("✏️ Текст ответа", f"set:review_text:{star}")],
                [("⬅️ Назад", "ord:review_reply")],
            ]
            self._show(chat_id,
                       f"⭐ <b>Ответ на отзыв {'⭐' * int(star)}</b>\n\n"
                       f"Состояние: {'✅ включён' if entry.get('enabled') else '⬜ выключен'}\n"
                       f"Текст: <code>{_esc(entry.get('text') or '— (общий шаблон)')}</code>",
                       rows, message_id)
        elif action == "review_toggle":
            star = parts[2]
            entry = self.config.data.setdefault("review_reply", {}).setdefault(
                star, {"enabled": False, "text": ""})
            entry["enabled"] = not bool(entry.get("enabled"))
            self.config.save()
            self._callback_settings(f"set:review_star:{star}", chat_id, message_id, user_id)
        elif action == "review_text":
            star = parts[2]
            self._pending[user_id] = {"action": "set_review_text",
                                      "data": {"star": star}}
            self._screen(
                chat_id,
                f"Текст ответа на отзыв {'⭐' * int(star)}. Переменные: $username, "
                "$order_id, $rating, $review_text, $lot_name. /cancel — отмена.")
        elif action == "proxies":
            self._show_proxies(chat_id, message_id)
        elif action == "proxy_add":
            self._pending[user_id] = {"action": "proxy_add", "data": {}}
            self._screen(
                chat_id,
                "Прокси FunPay: http://логин:пароль@хост:порт или socks5://хост:порт. "
                "/cancel — отмена.")
        elif action in ("proxy_use", "proxy_del", "proxy_check"):
            proxies = [str(x) for x in self.config.data.get("proxies") or []]
            idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            if action == "proxy_check":
                self._show(chat_id, "⏳ Проверяю прокси…",
                           [[("⬅️ Назад", "menu:funpay")]])
                threading.Thread(target=lambda: self._check_proxies(chat_id),
                                 daemon=True).start()
                return
            if not (0 <= idx < len(proxies)):
                self._show_proxies(chat_id, message_id)
                return
            if action == "proxy_del":
                del proxies[idx]
                self.config.data["proxies"] = proxies
                self.config.save()
                self._show_proxies(chat_id, message_id)
            else:
                self.config.section("funpay")["proxy"] = proxies[idx]
                self.config.save()
                self._show(chat_id, "🧦 Прокси выбран, переподключаюсь к FunPay…",
                           [[("⬅️ Назад", "menu:funpay")]])
                threading.Thread(target=lambda: self._reconnect_and_report(chat_id),
                                 daemon=True).start()
        elif action == "proxy_off":
            self.config.section("funpay")["proxy"] = None
            self.config.save()
            self._show(chat_id, "🧦 Прокси FunPay выключен, переподключаюсь…",
                           [[("⬅️ Назад", "menu:funpay")]])
            threading.Thread(target=lambda: self._reconnect_and_report(chat_id),
                             daemon=True).start()
        elif action == "backup":
            rows = [
                [("⬇️ Скачать бэкап", "set:backup_get")],
                [("⬆️ Восстановить из бэкапа", "set:backup_put")],
                [("⬅️ Назад", "menu:settings")],
            ]
            self._show(
                chat_id,
                "🗄 <b>Бэкап SpaceFunPay</b>\n\n"
                "Архив с конфигом, данными, товарами и плагинами. "
                "⚠️ Внутри golden_key, токен бота и товар — храните как пароль.",
                rows, message_id)
        elif action == "backup_get":
            from .backup import create_backup
            self._send_document(
                chat_id, "spacefunpay-backup.zip", create_backup(self.base_dir),
                caption="🗄 Бэкап SpaceFunPay. ⚠️ Внутри golden_key, токен и товар — "
                        "не пересылайте посторонним.")
            self._note(chat_id, "📄 Бэкап отправлен файлом ниже.")
            self._show_settings(chat_id, message_id)
        elif action == "backup_put":
            self._pending[user_id] = {"action": "backup_restore", "data": {}}
            self._screen(
                chat_id,
                "Пришлите файл бэкапа .zip документом. Текущие конфиг, данные, "
                "товары и плагины будут перезаписаны. /cancel — отмена.")
        elif action == "about":
            from . import __version__
            self._show(
                chat_id,
                f"🪐 <b>SpaceFunPay {__version__}</b>\n\n"
                "Бот автоматизации FunPay: автовыдача, автоподнятие, автоответы, "
                "вечный онлайн, уведомления и панель в Telegram.\n"
                "Работает на FunPayAPI. Без рекламы и рассылок.\n"
                "GitHub: https://github.com/pratokwau/SpaceFunPay",
                [[("⬅️ Назад", "menu:settings")]], message_id)
        elif action in ("req_delay", "delivery_delay", "low_stock", "cooldown",
                        "tgproxy"):
            self._pending[user_id] = {"action": f"set_{action}", "data": {}}
            prompts = {
                "req_delay": "Задержка между запросами к FunPay в секундах "
                             "(минимум 1, обычно 6). Меньше — быстрее онлайн, "
                             "но выше риск 429 от FunPay.",
                "delivery_delay": "Задержка перед автовыдачей в секундах (0 — сразу).",
                "low_stock": "Предупреждать о низком остатке, когда товара "
                             "осталось столько единиц или меньше (0 — не предупреждать).",
                "cooldown": "Кулдаун автоответов в одном чате в секундах (0 — без кулдауна).",
                "tgproxy": "Прокси для Telegram API: http://хост:порт или "
                           "socks5://хост:порт. Слово «выкл» — отключить. "
                           "Применится после перезапуска бота.",
            }
            self._screen(chat_id, prompts[action] + " /cancel — отмена.")

    # --- приветствие: тумблер, текст и кулдаун на одном экране -------------------
    def _show_greeting(self, chat_id: int,
                       message_id: int | None = None) -> None:
        section = self.config.section("greeting")
        enabled = self.config.module_enabled("greeting")
        cooldown = section.get("cooldown_days", 1)
        respond_system = not bool(section.get("ignore_system", True))
        rows = [
            [(f"{'✅' if enabled else '⬜'} Приветствие", "mod:greeting")],
            [("✏️ Текст приветствия", "tpl:edit:greeting")],
            [(f"{'✅' if respond_system else '⬜'} "
              "Отвечать на системные сообщения",
              "set:greet_ignore_system")],
            [(f"⏳ Кулдаун: {cooldown:g} дн.", "set:greet_cooldown")],
            self._back_row(),
        ]
        self._show(
            chat_id,
            "👋 <b>Приветствие покупателя</b>\n\n"
            f"Состояние: {'✅ включено' if enabled else '⬜ выключено'}\n"
            "Покупатель пишет в чат (новый или старый) — бот отправляет "
            "приветствие. "
            + ("На системные сообщения FunPay бот тоже отвечает "
               "приветствием. " if respond_system else
               "Системные сообщения FunPay игнорируются. ")
            + f"Повторно в том же чате — не чаще раза в {cooldown:g} дн.\n\n"
            f"<b>Текст:</b>\n<code>{_esc(self.config.template('greeting'))}</code>",
            rows, message_id)

    # --- заказы и отзывы: каждая функция своим экраном -----------------------------
    def _show_orders(self, chat_id: int,
                     message_id: int | None = None) -> None:
        native = getattr(self, "native", None)
        confirm = native.settings("confirm_reminder") if native else {}
        review = native.settings("review_reminder") if native else {}
        on = lambda v: "✅" if v else "⬜"  # noqa: E731
        rows = [
            [(f"{on(self.config.module_enabled('after_payment_message'))} "
              "Сообщение после оплаты", "ord:after_payment")],
            [(f"{on(self.config.module_enabled('tg_username_message'))} "
              "Username из поля заказа (Stars)", "ord:tg_username")],
            [(f"{on(self.config.module_enabled('order_confirm_reply'))} "
              "После подтверждения заказа", "ord:confirm_reply")],
            [(f"{on(confirm.get('enabled'))} Напоминание подтвердить "
              f"({confirm.get('delay_hours', 12)} ч)", "nat:confirm")],
            [(f"{on(self.config.module_enabled('review_reply'))} "
              "Ответ на отзыв", "ord:review_reply")],
            [(f"{on(review.get('enabled'))} Повторные напоминания об отзыве",
              "nat:review")],
            [(f"{on(native.settings('support_tickets').get('enabled') if native else False)} "
              "Тикеты в поддержку (24 ч+)", "nat:support")],
            self._back_row(),
        ]
        self._show(
            chat_id,
            "📦 <b>Заказы и отзывы</b>\n\n"
            "Сообщение после оплаты обычно уже настроено в самом лоте на "
            "FunPay и отправляется самим FunPay — бот его не дублирует. "
            "После подтверждения заказа (покупателем или поддержкой) бот "
            "пишет «спасибо + отзыв», а если заказ не подтверждён — "
            "напоминает со ссылкой на заказ. Текст и время каждого "
            "сообщения настраиваются на его экране.",
            rows, message_id)

    def _order_delay_label(self, key: str) -> str:
        try:
            minutes = float(self.config.section("order_messages")
                            .get(key) or 0)
        except (TypeError, ValueError):
            minutes = 0.0
        return "сразу" if minutes <= 0 else f"через {minutes:g} мин"

    def _callback_orders(self, data: str, chat_id: int,
                         message_id: int | None, user_id: int) -> None:
        action = data.split(":", 1)[1] if ":" in data else ""
        if action.startswith("delay:"):
            key = action.split(":", 1)[1]
            back = ("ord:after_payment"
                    if key == "after_payment_delay_minutes"
                    else "ord:confirm_reply")
            self._pending[user_id] = {
                "action": "order_delay",
                "data": {"key": key, "back": back}}
            self._screen(
                chat_id,
                "⏰ <b>Задержка сообщения</b>\n\n"
                f"Сейчас: {self._order_delay_label(key)}.\n"
                "Пришли время: «30 минут», «2 часа» или «сразу» "
                "(голое число — минуты). Применяется без рестарта. "
                "/cancel — отмена.",
                [[("Сразу", f"ord:delay_set:{key}:0"),
                  ("15 мин", f"ord:delay_set:{key}:15"),
                  ("1 час", f"ord:delay_set:{key}:60")],
                 [("⬅️ Отмена", back)]])
            return
        if action.startswith("delay_set:"):
            _a, key, minutes = action.split(":", 2)
            self.config.section("order_messages")[key] = float(minutes)
            self.config.save()
            self._pending.pop(user_id, None)
            back = ("ord:after_payment"
                    if key == "after_payment_delay_minutes"
                    else "ord:confirm_reply")
            self._callback_orders(back, chat_id, message_id, user_id)
            return
        if action == "after_payment":
            enabled = self.config.module_enabled("after_payment_message")
            self._show(
                chat_id,
                "💳 <b>Своё сообщение после оплаты</b>\n\n"
                f"Состояние: {'✅ включено' if enabled else '⬜ выключено'}\n"
                "Обычно выключено: сообщение после оплаты уже задано в "
                "поле лота на FunPay и приходит покупателю от FunPay "
                "сразу после оплаты. Включайте, только если хотите "
                "дополнительное сообщение от бота.\n\n"
                f"<b>Текст:</b>\n<code>{_esc(self.config.template('after_payment'))}</code>",
                [[(f"{'✅' if enabled else '⬜'} Своё сообщение после оплаты",
                   "mod:after_payment_message")],
                 [("✏️ Текст", "tpl:edit:after_payment"),
                  (f"⏰ Задержка: {self._order_delay_label('after_payment_delay_minutes')}",
                   "ord:delay:after_payment_delay_minutes")],
                 [("⬅️ Назад", "menu:orders")]], message_id)
        elif action == "tg_username":
            enabled = self.config.module_enabled("tg_username_message")
            self._show(
                chat_id,
                "⭐ <b>Username из поля заказа</b>\n\n"
                f"Состояние: {'✅ включено' if enabled else '⬜ выключено'}\n"
                "Если покупатель заполнил поле username при покупке "
                "(например TELEGRAM USERNAME у лотов Stars), бот после "
                "оплаты один раз пишет ему это сообщение с его юзернеймом. "
                "Если поле пустое — ничего не отправляется.\n\n"
                "Переменные: $tg_username — юзернейм из поля заказа, "
                "$stars — номинал из названия лота, $lot_name, "
                "$username, $order_id.\n\n"
                f"<b>Текст:</b>\n<code>{_esc(self.config.template('tg_username'))}</code>",
                [[(f"{'✅' if enabled else '⬜'} Username из поля заказа",
                   "mod:tg_username_message")],
                 [("✏️ Текст", "tpl:edit:tg_username")],
                 [("⬅️ Назад", "menu:orders")]], message_id)
        elif action == "confirm_reply":
            enabled = self.config.module_enabled("order_confirm_reply")
            self._show(
                chat_id,
                "🙏 <b>После подтверждения заказа</b>\n\n"
                f"Состояние: {'✅ включено' if enabled else '⬜ выключено'}\n"
                "Покупатель подтвердил заказ (или поддержка подтвердила "
                "за него) — бот один раз пишет сообщение. Если отзыв по "
                "заказу уже оставлен до подтверждения, просьба об отзыве "
                "не повторяется: уходит второй текст (пустой — тишина).\n\n"
                f"<b>Текст, если отзыва ещё нет:</b>\n"
                f"<code>{_esc(self.config.template('order_confirm'))}</code>\n\n"
                f"<b>Текст, если отзыв уже есть:</b>\n"
                f"<code>{_esc(self.config.template('order_confirm_reviewed'))}</code>",
                [[(f"{'✅' if enabled else '⬜'} После подтверждения",
                   "mod:order_confirm_reply")],
                 [("✏️ Текст (отзыва нет)", "tpl:edit:order_confirm")],
                 [("✏️ Текст (отзыв уже есть)",
                   "tpl:edit:order_confirm_reviewed")],
                 [(f"⏰ Задержка: {self._order_delay_label('confirm_delay_minutes')}",
                   "ord:delay:confirm_delay_minutes")],
                 [("⬅️ Назад", "menu:orders")]], message_id)
        elif action == "review_reply":
            self._show_review_reply(chat_id, message_id)
        else:
            self._show_orders(chat_id, message_id)

    def _show_review_reply(self, chat_id: int,
                           message_id: int | None = None) -> None:
        per_star = self.config.data.get("review_reply") or {}
        enabled = self.config.module_enabled("review_reply")
        rows = [[(f"{'✅' if enabled else '⬜'} Ответ на отзыв",
                  "mod:review_reply")]]
        for star in range(1, 6):
            entry = per_star.get(str(star)) or {}
            mark = "✅" if entry.get("enabled") else "⬜"
            rows.append([(f"{mark} Ответ на {'⭐' * star}",
                          f"set:review_star:{star}")])
        rows.append([("✏️ Общий текст", "tpl:edit:review_reply")])
        rows.append([("⬅️ Назад", "menu:orders")])
        self._show(chat_id,
                   "⭐ <b>Ответ на отзыв</b>\n\n"
                   f"Состояние: {'✅ включён' if enabled else '⬜ выключен'}\n"
                   "Сообщение покупателю после оставления отзыва. Отдельный "
                   "текст и тумблер для каждой оценки; если для оценки текст "
                   "не задан — используется общий.",
                   rows, message_id)

    def _mask_proxy(self, proxy: str) -> str:
        return re.sub(r"(://[^:/@]+):[^@]+@", r"\1:***@", proxy)

    def _show_proxies(self, chat_id: int, message_id: int | None = None) -> None:
        proxies = [str(x) for x in self.config.data.get("proxies") or []]
        active = self.config.section("funpay").get("proxy")
        rows = []
        for i, proxy in enumerate(proxies):
            mark = "🟢" if proxy == active else "⚪"
            rows.append([(f"{mark} {self._mask_proxy(proxy)}", f"set:proxy_use:{i}"),
                         ("🗑", f"set:proxy_del:{i}")])
        rows.append([("➕ Добавить прокси", "set:proxy_add"),
                     ("🔎 Проверить все", "set:proxy_check")])
        if active:
            rows.append([("⬜ Выключить прокси", "set:proxy_off")])
        rows.append([("⬅️ Назад", "menu:funpay")])
        self._show(chat_id,
                   "🧦 <b>Прокси FunPay</b>\n\n"
                   f"Активный: {_esc(self._mask_proxy(active) if active else 'нет')}\n"
                   "Нажмите прокси, чтобы сделать его активным (бот переподключится).",
                   rows, message_id)

    def _check_proxies(self, chat_id: int) -> None:
        proxies = [str(x) for x in self.config.data.get("proxies") or []]
        if not proxies:
            if self._on_panel_screen(chat_id, "menu:funpay", "set:"):
                self._screen(chat_id, "Список прокси пуст.")
            return
        lines = []
        for proxy in proxies:
            ok = False
            try:
                import urllib.request
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
                with opener.open("https://funpay.com/", timeout=10) as response:
                    ok = response.status < 500
            except Exception:
                ok = False
            lines.append(f"{'🟢' if ok else '🔴'} {_esc(self._mask_proxy(proxy))}")
        if self._on_panel_screen(chat_id, "menu:funpay", "set:"):
            self._screen(chat_id, "🧦 <b>Проверка прокси</b>\n" + "\n".join(lines))

    # --- статистика ---------------------------------------------------------------------------
    def _stats_text(self) -> str:
        now = datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        periods = [
            ("Сегодня", today.timestamp()),
            ("7 дней", (now - timedelta(days=7)).timestamp()),
            ("30 дней", (now - timedelta(days=30)).timestamp()),
        ]
        lines = ["📈 <b>Статистика продаж</b>", ""]
        balance = self.engine.balance_text() if hasattr(self.engine, "balance_text") else ""
        if balance:
            lines.append(f"💰 Баланс FunPay: {_esc(balance)}")
            lines.append("")
        for title, since in periods:
            summary = self.state.sales_since(since)
            revenue = ", ".join(f"{amount:g} {currency}"
                                 for currency, amount in summary["revenue"].items())
            lines.append(f"{title}: заказов {summary['orders']}"
                         + (f", выручка {revenue}" if revenue else ""))
        stats = self.state.stats
        lines += [
            "",
            f"Всего с запуска учёта: заказов {stats.get('orders', 0)}, "
            f"выдач {stats.get('deliveries', 0)}, сообщений {stats.get('messages', 0)}, "
            f"поднятий {stats.get('raises', 0)}, отзывов {stats.get('reviews', 0)}",
            "",
            "Выручка считается по локальному журналу заказов бота "
            "(возвраты не учитываются).",
        ]
        return "\n".join(lines)

    def _show_stats(self, chat_id: int, message_id: int | None = None) -> None:
        # Статус и статистика — один экран (1.8.0).
        self.show_status(chat_id, message_id)

    # --- система и логи ---------------------------------------------------------------------------
    def _show_system(self, chat_id: int, message_id: int | None = None) -> None:
        # «Система и логи» объединена с настройками в один раздел.
        self._show_settings(chat_id, message_id)

    def _secrets_for_redaction(self) -> list[str]:
        secrets = [self.config.golden_key, self.config.telegram_token]
        proxy = self.config.proxy
        if proxy:
            secrets += list(proxy.values())
        if self.config.telegram_proxy:
            secrets.append(self.config.telegram_proxy)
        return [s for s in secrets if s]

    def _callback_system(self, data: str, chat_id: int, message_id: int,
                         user_id: int) -> None:
        action = data.split(":", 1)[1] if ":" in data else ""
        if action == "logs":
            text = sysinfo.tail_log(self.base_dir, 40, self._secrets_for_redaction())
            # Telegram режет сообщения на 4096 символов.
            if len(text) > 3500:
                text = "…" + text[-3500:]
            self._show(chat_id, f"📜 <b>Последние логи</b>\n\n<code>{_esc(text)}</code>",
                       [[("📄 Лог файлом", "sys:logs_file")],
                        [("⬅️ Назад", "menu:settings")]], message_id)
        elif action == "logs_file":
            text = sysinfo.tail_log(self.base_dir, 500, self._secrets_for_redaction())
            self._send_document(chat_id, "spacefunpay.log",
                                text.encode("utf-8"),
                                caption="📜 Логи SpaceFunPay (секреты вырезаны)")
            self._note(chat_id, "📄 Лог отправлен файлом ниже.")
            self._show_system(chat_id, message_id)
        elif action == "restart_confirm":
            self._show(chat_id, "♻️ <b>Перезапустить бота?</b>\nНастройки и товары сохранятся.",
                       [[("✅ Да, перезапустить", "sys:restart"),
                         ("⬅️ Отмена", "menu:settings")]], message_id)
        elif action == "restart":
            current = self.updater.current_commit()
            commit = current.sha if current else ""
            self.updater.write_pending(chat_id, commit, commit)
            self._show(chat_id, "♻️ Перезапускаюсь…")
            self.updater.schedule_restart(self.restart_argv)
        elif action == "stop_confirm":
            self._show(chat_id,
                       "⏹ <b>Остановить бота?</b>\n\n"
                       "Автовыдача, автоответы и вечный онлайн перестанут работать. "
                       "Поднять бота обратно можно только на сервере "
                       "(systemctl start spacefunpay) или повторной установкой.",
                       [[("⏹ Да, остановить", "sys:stop"),
                         ("⬅️ Отмена", "menu:settings")]], message_id)
        elif action == "stop":
            self._show(chat_id, "⏹ Останавливаюсь. До связи!")
            stop = getattr(self, "on_stop", None)
            if callable(stop):
                threading.Timer(1.0, stop).start()
            else:
                threading.Timer(1.0, lambda: os._exit(0)).start()

    # --- плагины -------------------------------------------------------------------------------------
    def _show_plugins(self, chat_id: int, message_id: int | None = None,
                      page: int = 0) -> None:
        infos = self.plugins.list_plugins() if self.plugins else []
        page_items, page, total = paginate(infos, page)
        rows = []
        for info in page_items:
            mark = "✅" if info.enabled and info.loaded else ("⬜" if not info.enabled else "⚠️")
            rows.append([(f"{mark} {info.title}", f"plg:info:{info.stem}")])
        nav = page_nav_row("plg:page", page, total)
        if nav:
            rows.append(nav)
        rows.append([("➕ Установить плагин файлом", "plg:install"),
                     ("♻️ Перезагрузить плагины", "plg:reload")])
        rows.append(self._back_row())
        self._show(
            chat_id,
            "🧩 <b>Плагины</b>\n\n"
            + ("⏳ Плагины ещё загружаются в фоне…"
               if self.plugins is not None and self.plugins.loading
               else "Плагинов нет. Пришлите файл .py кнопкой ниже."
               if not infos else "Нажмите плагин для управления.")
            + "\n\n⚠️ Плагин — код с полным доступом к аккаунту и серверу. "
              "Ставьте только те, которым доверяете.",
            rows, message_id)

    def _show_plugin(self, chat_id: int, stem: str,
                     message_id: int | None = None) -> None:
        infos = {i.stem: i for i in (self.plugins.list_plugins() if self.plugins else [])}
        info = infos.get(stem)
        if info is None:
            self._show_plugins(chat_id, message_id)
            return
        lines = [f"🧩 <b>{_esc(info.title)}</b>", f"Файл: <code>{_esc(info.stem)}.py</code>"]
        if info.version:
            lines.append(f"Версия: {_esc(info.version)}")
        if info.author:
            lines.append(f"Автор: {_esc(info.author)}")
        if info.credits:
            lines.append(f"Авторы: {_esc(info.credits)}")
        if info.format == "cardinal":
            lines.append("Формат: плагин для SpaceFunPay (совместимость)")
        if info.uuid:
            lines.append(f"UUID: <code>{_esc(info.uuid)}</code>")
        if info.description:
            lines.append(f"\n{_esc(info.description)}")
        pinned = [str(x) for x in self.config.section("plugins").get("pinned") or []]
        lines.append(f"\nСостояние: {'✅ включён и загружен' if info.loaded else ('⬜ выключен' if not info.enabled else '⚠️ не загрузился')}")
        if info.hooks:
            lines.append("Хуки: " + ", ".join(info.hooks))
        if info.error:
            lines.append(f"Ошибка: {_esc(info.error)}")
        rows = []
        if info.settings_page and info.loaded and info.uuid:
            rows.append([("⚙️ Настройки плагина",
                          f"plugin_settings:{info.uuid}:0")])
        rows += [
            [("⬜ Выключить" if info.enabled else "✅ Включить", f"plg:toggle:{stem}"),
             ("📌 Открепить" if stem in pinned else "📌 Закрепить", f"plg:pin:{stem}")],
            [("🗑 Удалить", f"plg:delete:{stem}")],
            [("⬅️ К списку", "menu:plugins")],
        ]
        self._show(chat_id, "\n".join(lines), rows, message_id)

    def _callback_plugins(self, data: str, chat_id: int, message_id: int,
                          user_id: int) -> None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        stem = parts[2] if len(parts) > 2 else ""
        if action == "page":
            self._show_plugins(chat_id, message_id,
                               int(stem) if stem.isdigit() else 0)
        elif action == "install":
            self._pending[user_id] = {"action": "plugin_install", "data": {}}
            self._screen(
                chat_id,
                "Пришлите файл плагина .py документом. Он сразу загрузится "
                "без перезапуска бота. Поддерживаются плагины SpaceFunPay "
                "и плагины совместимости (BIND_TO_PRE_INIT).\n\n⚠️ Плагин получит "
                "полный доступ к аккаунту FunPay и серверу. /cancel — отмена.")
        elif action == "reload":
            loaded = self.plugins.reload() if self.plugins else []
            self._note(
                chat_id,
                f"♻️ Плагины перезагружены. Активно: {len(loaded)}"
                + (f" ({', '.join(loaded)})" if loaded else ""))
            self._show_plugins(chat_id, message_id)
        elif action == "info":
            self._show_plugin(chat_id, stem, message_id)
        elif action == "pin":
            pinned = [str(x) for x in self.config.section("plugins").get("pinned") or []]
            if stem in pinned:
                pinned.remove(stem)
            else:
                pinned.append(stem)
            self.config.section("plugins")["pinned"] = pinned
            self.config.save()
            self._show_plugin(chat_id, stem, message_id)
        elif action == "toggle":
            disabled = [str(n) for n in self.config.section("plugins").get("disabled") or []]
            infos = {i.stem: i for i in
                     (self.plugins.list_plugins() if self.plugins else [])}
            info = infos.get(stem)
            if info is not None and self.plugins \
                    and self.plugins.old_chat_sync_blocked(info):
                # Старый Chat Sync нельзя включить параллельно с
                # встроенной синхронизацией — будут дубли в темах.
                self._note(chat_id, "⛔ Этот плагин заменён встроенной "
                                    "«Синхронизацией чатов» SpaceFunPay и "
                                    "не включается, пока она включена. "
                                    "Сначала выключите её: /menu → 💬 "
                                    "Синхронизация чатов.")
                self._show_plugin(chat_id, stem, message_id)
                return
            if stem in disabled:
                disabled.remove(stem)
            else:
                disabled.append(stem)
            self.config.section("plugins")["disabled"] = disabled
            self.config.save()
            if self.plugins:
                self.plugins.reload()
            self._show_plugin(chat_id, stem, message_id)
        elif action == "delete":
            self._show(chat_id, f"Удалить плагин «{_esc(stem)}» с сервера?",
                       [[("🗑 Да, удалить", f"plg:delete_yes:{stem}"),
                         ("⬅️ Нет", f"plg:info:{stem}")]], message_id)
        elif action == "delete_yes":
            ok, message = (self.plugins.delete(stem) if self.plugins
                           else (False, "Плагины недоступны."))
            disabled = [str(n) for n in self.config.section("plugins").get("disabled") or []]
            if stem in disabled:
                disabled.remove(stem)
                self.config.section("plugins")["disabled"] = disabled
                self.config.save()
            self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message))
            self._show_plugins(chat_id, message_id)


    # --- синхронизация чатов (нативная) -----------------------------------------
    def _show_chat_sync(self, chat_id: int, message_id: int | None = None,
                        checked: list | None = None) -> None:
        sync = getattr(self, "chat_sync", None)
        if sync is None:
            self._show(chat_id, "💬 Синхронизация чатов недоступна.",
                       [self._back_row()], message_id)
            return
        status = sync.status()
        lines = ["💬 <b>Синхронизация чатов</b>", "",
                 "Встроенная функция SpaceFunPay: темы на покупателей, "
                 "ответы из темы и команды в теме работают без плагинов.",
                 ""]
        if not status["enabled"]:
            lines.append("Состояние: ⬜ выключена")
        elif status["group_id"] is None:
            lines.append("Состояние: ⏳ группа ещё не привязана")
        elif status["ready"]:
            lines.append("Состояние: ✅ работает")
        else:
            lines.append("Состояние: ⚠️ группа привязана, бот ещё запускается")
        lines.append("Группа: " + (
            f"<code>{status['group_id']}</code>"
            if status["group_id"] is not None else "не привязана"))
        lines.append(f"Тем чатов: {status['threads']}")
        lines.append(
            f"Дополнительные боты: {status['bots_ready']} из "
            f"{status['bots']} готово (основного бота достаточно, "
            "дополнительные ускоряют отправку в группу)")
        sync_state = status.get("sync") or {}
        if sync_state.get("state") == "running":
            lines.append(
                f"🔎 Идёт синхронизация: {sync_state.get('done', 0)} из "
                f"{sync_state.get('total', 0)}, тем создано "
                f"{sync_state.get('created', 0)}")
        if checked:
            lines.append("")
            lines.append("<b>Проверка ботов:</b>")
            for entry in checked:
                lines.append(
                    f"{'🤖' if entry['main'] else '🧩'} "
                    f"{_esc(entry['label'])} — {_esc(entry['hint'])}")
        if status["group_id"] is None:
            lines += ["", "Как включить:",
                      "1. Создайте Telegram-группу и включите «Темы».",
                      "2. Добавьте этого бота и дополнительных (если есть) "
                      "администраторами с правом управления темами.",
                      "3. В группе выполните /setup_sync_chat, затем "
                      "/sync_chats."]
        rows = []
        for index, sync_bot in enumerate(sync.bots):
            rows.append([(f"🧩 {sync_bot.label}", "csync:noop"),
                         ("🗑️", f"csync:bot_del:{index}")])
        rows.append([("➕ Добавить бота токеном", "csync:bot_add"),
                     ("🔎 Проверить ботов", "csync:check")])
        rows.append([("⚙️ Настройки", "csync:settings"),
                     ("🔄 Синхронизировать чаты", "csync:sync_all")])
        rows.append([("⬜ Выключить" if status["enabled"]
                      else "✅ Включить", "csync:toggle_enabled")])
        if status["group_id"] is not None:
            rows.append([("🔌 Отвязать группу", "csync:unbind")])
        rows.append(self._back_row())
        self._show(chat_id, "\n".join(lines), rows, message_id)

    def _show_chat_sync_settings(self, chat_id: int,
                                 message_id: int | None = None) -> None:
        sync = self.chat_sync
        rows = []
        for name, title in CHAT_SYNC_SETTING_TITLES.items():
            mark = "🟢" if sync.settings.get(name) else "🔴"
            rows.append([(f"{mark} {title}", f"csync:setting:{name}")])
        rows.append([("⬅️ Назад", "menu:chatsync")])
        self._show(chat_id, "💬 <b>Синхронизация чатов — настройки</b>",
                   rows, message_id)

    def _callback_chat_sync(self, data: str, chat_id: int,
                            message_id: int, user_id: int) -> None:
        sync = getattr(self, "chat_sync", None)
        if sync is None:
            self._show_chat_sync(chat_id, message_id)
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "noop":
            return
        if action == "settings":
            self._show_chat_sync_settings(chat_id, message_id)
        elif action == "setting" and len(parts) > 2:
            name = parts[2]
            if name in CHAT_SYNC_SETTING_TITLES:
                value = sync.toggle_setting(name)
                self._toast(chat_id, "🟢 Включено" if value else "🔴 Выключено")
            self._show_chat_sync_settings(chat_id, message_id)
        elif action == "toggle_enabled":
            sync.set_enabled(not sync.enabled)
            if sync.enabled and self.plugins is not None:
                # Старый плагин Chat Sync не должен работать параллельно:
                # перезагрузка плагинов его выгрузит/заблокирует.
                threading.Thread(target=self.plugins.reload,
                                 daemon=True).start()
            self._show_chat_sync(chat_id, message_id)
        elif action == "bot_add":
            self._pending[user_id] = {"action": "sync_add_bot", "data": {}}
            self._screen(
                chat_id,
                "Пришлите токен дополнительного Telegram-бота из "
                "@BotFather. Он будет помогать отправлять сообщения в "
                "группу синхронизации. После ввода сообщение с токеном "
                "лучше удалить. /cancel — отмена.")
        elif action == "bot_del" and len(parts) > 2 and parts[2].isdigit():
            index = int(parts[2])
            label = sync.bots[index].label if index < len(sync.bots) else "?"
            self._show(
                chat_id, f"Удалить дополнительного бота {_esc(label)}?",
                [[("🗑 Да, удалить", f"csync:bot_del_yes:{index}"),
                  ("⬅️ Нет", "menu:chatsync")]], message_id)
        elif action == "bot_del_yes" and len(parts) > 2 and parts[2].isdigit():
            ok, text = sync.remove_bot(int(parts[2]))
            self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(text))
            self._show_chat_sync(chat_id, message_id)
        elif action == "check":
            def _work() -> None:
                checked = sync.check_bots()
                if self._on_panel_screen(chat_id, "menu:chatsync", "csync:"):
                    self._show_chat_sync(chat_id, checked=checked)
            threading.Thread(target=_work, daemon=True).start()
            self._note(chat_id, "🔎 Проверяю ботов и права в группе…")
            self._show_chat_sync(chat_id, message_id)
        elif action == "sync_all":
            if sync.group_id is None:
                self._note(chat_id, "❌ Сначала привяжите группу: "
                                    "/setup_sync_chat в группе с темами.")
            elif sync.sync_all():
                self._note(chat_id, "🔎 Синхронизация чатов запущена в фоне.")
            else:
                self._note(chat_id, "🔎 Синхронизация уже идёт.")
            self._show_chat_sync(chat_id, message_id)
        elif action == "unbind":
            self._show(
                chat_id,
                "🔌 Отвязать группу синхронизации? Пары «тема — FunPay-чат» "
                "сбросятся, темы в группе останутся.",
                [[("🔌 Да, отвязать", "csync:unbind_yes"),
                  ("⬅️ Нет", "menu:chatsync")]], message_id)
        elif action == "unbind_yes":
            sync.unbind_group()
            self._note(chat_id, "✅ Группа синхронизации отвязана.")
            self._show_chat_sync(chat_id, message_id)
        else:
            self._show_chat_sync(chat_id, message_id)

    # --- встроенные функции: каждая на экране своего раздела -------------------
    NATIVE_OWNERS = {
        "confirm": "menu:orders", "review": "menu:orders",
        "refund": "menu:blacklist", "price": "menu:main",
        "support": "menu:orders",
        "sras": "menu:funpay", "old": "menu:status", "stats": "menu:status",
    }


    # --- Donatov: поставщик части товаров (1.9.35) -------------------------
    def _show_donatov(self, chat_id: int,
                      message_id: int | None = None) -> None:
        native = self.native
        cfg = native.settings("donatov")
        bindings = native.donatov.load()
        rules = native.price_rules()
        lines = ["🏪 <b>Donatov</b>", "",
                 "Цены поставщика donatov.net для выбранных лотов: "
                 "бот сверяет их по расписанию и сам обновляет закуп "
                 "в демпинге, цена продажи пересчитывается по твоей "
                 "формуле.", ""]
        rows = []
        if not bindings:
            lines.append("Привязок пока нет.")
        for lot_id, binding in sorted(bindings.items()):
            cached = {}
            try:
                cached = self.engine.lots_cache.get_lot(lot_id) or {}
            except Exception:  # noqa: BLE001
                cached = {}
            title = str(cached.get("title") or binding.get("title")
                        or f"Лот {lot_id}")
            purchase = float((rules.get(lot_id) or {})
                             .get("purchase_price") or 0)
            last = binding.get("last_check")
            when = (datetime.fromtimestamp(float(last)).strftime(
                "%d.%m %H:%M") if last else "ещё не проверялось")
            lines.append(
                f"🏷 {_esc(title)} (#{lot_id})\n"
                f"   donatov.net/{_esc(binding.get('slug') or '')} · "
                f"пакет {_esc(binding.get('label') or binding.get('nominal') or '—')}\n"
                f"   🛒 закуп: {purchase:g} ₽ · проверка: {when}")
            rows.append([(f"🗑 Отвязать: {clip_label(title, 40)}",
                          f"don:unbind:{lot_id}")])
        connected = native.donatov.has_session()
        cart_on = bool(cfg.get("cart_enabled", True))
        lines += ["",
                  "👤 Аккаунт donatov: "
                  + ("✅ подключён" if connected else "⬜ не подключён"),
                  "🛒 Корзина по заказу FunPay: "
                  + ("вкл — пакет сам ляжет в корзину, оплачиваешь ты"
                     if cart_on and connected else
                     "вкл, но нужен подключённый аккаунт"
                     if cart_on else "выкл"),
                  f"⏱ Проверка: {format_spec(self._scheduler().get_spec('donatov'))}",
                  f"🎚 Порог изменения: {float(cfg.get('threshold', 1)):g} ₽ "
                  "(мельче не дёргаем закуп)"]
        rows.append([("➕ Привязать лот", "don:add"),
                     ("🔄 Проверить сейчас", "don:check")])
        rows.append([("⏱ Интервал проверки", "don:interval"),
                     ("🎚 Порог изменения", "don:threshold")])
        rows.append([(("✅" if cart_on else "⬜")
                      + " 🛒 Корзина по заказу: "
                      + ("вкл" if cart_on else "выкл"), "don:cart")])
        if connected:
            rows.append([("🔎 Проверить сессию", "don:session_check"),
                         ("🔌 Отключить аккаунт", "don:session_off")])
        else:
            rows.append([("🔑 Подключить аккаунт donatov",
                          "don:session_on")])
        rows.append(self._back_row())
        self._show(chat_id, "\n".join(lines), rows, message_id,
                   screen_id="menu:donatov")

    def _callback_donatov(self, data: str, chat_id: int,
                          message_id: int, user_id: int) -> None:
        native = self.native
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "add":
            self._pending[user_id] = {"action": "don_lot_search",
                                      "data": {}}
            self._screen(chat_id, "🏪 Напиши название лота или его ID — "
                                  "найду в кэше своих лотов. "
                                  "/cancel — отмена.")
        elif action == "pick" and len(parts) > 2:
            lot_id = parts[2]
            cached = self.engine.lots_cache.get_lot(lot_id) or {}
            self._pending[user_id] = {
                "action": "don_bind",
                "data": {"lot_id": lot_id,
                         "title": str(cached.get("title") or "")}}
            self._screen(
                chat_id,
                f"🏷 {_esc(cached.get('title') or lot_id)}\n\n"
                "Пришли страницу donatov и номинал пакета, например:\n"
                "<code>telegram-stars 50</code>\n"
                "или ссылку: <code>https://donatov.net/telegram-stars 50</code>"
                "\n/cancel — отмена.")
        elif action == "unbind" and len(parts) > 2:
            native.donatov.unbind(parts[2])
            self._toast(chat_id, "✅ Привязка удалена, закуп остался как был")
            self._show_donatov(chat_id, message_id)
        elif action == "check":
            self._show(chat_id, "🏪 Проверяю цены donatov.net…",
                       [[("⬅️ Назад", "menu:donatov")]], message_id)

            def _work() -> None:
                stats = native.check_donatov()
                self._note(chat_id,
                           f"🏪 Donatov: проверено {stats['checked']}, "
                           f"закупов обновлено {stats['changed']}, "
                           f"ошибок {stats['errors']}.")
                if self._on_panel_screen(chat_id, "menu:donatov", "don:"):
                    self._show_donatov(chat_id)
            threading.Thread(target=_work, daemon=True).start()
        elif action == "interval":
            self._pending[user_id] = {"action": "don_interval", "data": {}}
            self._screen(chat_id, "⏱ Как часто проверять цены donatov? "
                                  "Например «каждый час» или «30 минут» "
                                  "(минимум 15 минут). /cancel — отмена.")
        elif action == "threshold":
            self._pending[user_id] = {"action": "don_threshold", "data": {}}
            self._screen(chat_id, "🎚 Порог изменения цены в рублях: "
                                  "закуп обновится, только если цена "
                                  "donatov изменилась больше порога. "
                                  "Например 1. /cancel — отмена.")
        elif action == "cart":
            native.toggle("donatov", "cart_enabled")
            self._show_donatov(chat_id, message_id)
        elif action == "session_on":
            self._pending[user_id] = {"action": "don_cookie", "data": {}}
            self._screen(
                chat_id,
                "🔑 <b>Подключение аккаунта donatov</b>\n\n"
                "Пароля у donatov нет, бот работает под твоей живой "
                "сессией — нужна кука <code>donat</code> из браузера, "
                "где ты вошёл в donatov.net.\n\n"
                "На компе: открой donatov.net → F12 → Application → "
                "Cookies → https://donatov.net → строка "
                "<code>donat</code> → скопируй значение и пришли сюда "
                "одним сообщением (можно всю строку "
                "<code>donat=...</code>).\n"
                "С телефона куку достать сложно — нужен комп.\n\n"
                "Сообщение с кукой бот сразу удалит из чата, хранит "
                "только на сервере. /cancel — отмена.")
        elif action == "session_off":
            native.donatov.clear_session()
            self._toast(chat_id, "🔌 Аккаунт donatov отключён, кука удалена")
            self._show_donatov(chat_id, message_id)
        elif action == "session_check":
            self._toast(chat_id, "🔎 Проверяю сессию donatov…")

            def _check() -> None:
                ok = native.donatov.check_session()
                self._note(chat_id, "👤 Donatov: сессия "
                           + ("жива ✅" if ok else
                              "протухла ❌ — подключи куку заново"))
            threading.Thread(target=_check, daemon=True).start()
        else:
            self._show_donatov(chat_id, message_id)

    def _show_native(self, chat_id: int, message_id: int | None = None) -> None:
        # Совместимость: раздела «Встроенные модули» больше нет.
        self._show_orders(chat_id, message_id)


    # --- демпинг цен (1.9.0, по скриншотам AutoDemping) -------------------------
    def _demp_lot_title(self, lot_id: str, rule: dict) -> str:
        cached = {}
        try:
            cached = self.engine.lots_cache.get_lot(lot_id) or {}
        except Exception:  # noqa: BLE001
            cached = {}
        return str(cached.get("title") or rule.get("title")
                   or rule.get("triggers") or f"Лот {lot_id}")

    def _demping_home_block(self) -> tuple[str, list]:
        """Общие настройки демпинга для объединённого раздела (1.9.36).

        Всё, что жило на главном экране «📉 Демпинг цен»: тумблер,
        режим, интервал, уведомления, ставки СБП, мин. прибыль,
        кэшбек, массовое добавление и шаблон. Игры ниже показывает
        уже сам объединённый экран «Мои лоты и демпинг».
        """
        native = self.native
        cfg = native.settings("price_optimizer")
        rules = native.price_rules()
        active = sum(1 for r in rules.values()
                     if isinstance(r, dict) and r.get("active", True))
        interval = cfg.get("interval_minutes", 1)
        interval_label = (f"{interval:g} мин" if isinstance(interval, (int, float))
                          else f"{interval} мин")
        rows = [
            [(f"{'✅' if cfg.get('enabled') else '⬜'} Демпинг",
              "nat:price_toggle"),
             ("💱 ₽", "nat:demp_currency")],
            [(f"⏱ Интервал: {interval_label}", "nat:demp_interval")],
            [(f"{'✅' if cfg.get('notify_admin', True) else '⬜'} "
              f"🔔 Уведомления демпинга: "
              f"{'вкл' if cfg.get('notify_admin', True) else 'выкл'}",
              "nat:price_notify")],
            [(f"📊 Ставки СБП: {format_spec(self._scheduler().get_spec('sbp_rates'))}",
              "nat:demp_sbp_interval"),
             (f"💵 Мин. прибыль: {float(cfg.get('min_profit') or 0):g} ₽",
              "nat:demp_min_profit")],
            [("Режим: уведомления" + (" ✅" if cfg.get("mode") != "auto" else ""),
              "nat:price_mode:notify"),
             ("Режим: автоцены" + (" ✅" if cfg.get("mode") == "auto" else ""),
              "nat:price_mode:auto")],
            [("🔄 Обновить (цикл сейчас)", "nat:price_run"),
             ("ℹ️ Инструкция", "nat:demp_help")],
            [(f"💳 Кэшбек: {'с кэшбеком' if cfg.get('cashback_mode') == 'with' else 'без кэшбека'}",
              "nat:demp_cashback")],
            [("➕ Добавить лот в демпинг", "nat:demp_add:0"),
             ("⚡ Добавить все мои лоты", "nat:demp_mass:all:0")],
            [("🎮 Массово по игре/разделу", "nat:demp_mass_pick:0"),
             ("🧩 Шаблон по умолчанию", "nat:demp_tpl")],
        ]
        mode = ("🔴 автоцены: цены меняются сами"
                if cfg.get("mode") == "auto"
                else "только уведомления, цены не трогаются")
        sync = getattr(self, "chat_sync", None)
        notify_dest = ("General синк-группы"
                       if sync is not None and sync.enabled
                       and sync.group_id is not None
                       else "личка админа (группа не привязана)")
        text = (
            "📉 <b>Демпинг цен</b>\n"
            f"{'✅ Состояние: включён' if cfg.get('enabled') else '⬜ Состояние: выключен'}\n"
            f"🎛 Режим: {mode}\n"
            f"⏱ Проверка цен: "
            f"{format_spec(self._scheduler().get_spec('demping'))}\n"
            f"📊 Проверка ставок СБП: "
            f"{format_spec(self._scheduler().get_spec('sbp_rates'))}\n"
            f"🔔 Уведомления: {'вкл' if cfg.get('notify_admin') else 'выкл'}"
            f" → {notify_dest}\n"
            f"💵 Мин. прибыль: {float(cfg.get('min_profit') or 0):g} ₽"
            + (" (пол не ниже цена + прибыль по СБП)"
               if float(cfg.get('min_profit') or 0) > 0
               else " (выключена)") + "\n"
            f"💳 Кэшбек: режим "
            f"{'с кэшбеком' if cfg.get('cashback_mode') == 'with' else 'без кэшбека'}"
            f" · комиссия на вывод "
            f"{float(cfg.get('withdraw_fee_percent', 3)):g}%\n"
            f"📦 Правил демпинга: {len(rules)} · активных: {active}")
        return text, rows

    def _show_demping(self, chat_id: int, message_id: int | None = None,
                      page: int = 0) -> None:
        """Совместимость: демпинг объединён с «Мои лоты» (1.9.36).

        Старые callback (nat:price, возвраты из настроек демпинга,
        кнопки из сообщений прошлой версии) ведут на объединённый
        главный экран раздела.
        """
        self._show_lots(chat_id, message_id, page)

    # --- кэшбек банка в демпинге (1.9.7, подписи 1.9.8, две группы 1.9.9) ---
    CASHBACK_GROUP_TITLES = {
        "cashback_games": "💳 Игры, где кэшбек применяется",
        "cashback_no_games": "🚫 Игры, где кэшбек не применяется",
    }

    def _cashback_games_list(self) -> dict:
        """Игры для выбора групп кэшбека: только игры из демпинга.

        Только игры, у которых есть правила демпинга (1.9.10: игры из
        кэша своих лотов без правил в выборе не показываются — зачем
        они в демпинге). У импортированных правил нет названия игры —
        игра берётся из кэша своих лотов по offer id внутри
        _demp_hierarchy. Правила, чей лот не в кэше, — «Без игры»,
        и только если такие правила реально есть.
        """
        return self._demp_hierarchy(self.native.price_rules())

    def _show_demp_cashback(self, chat_id: int,
                            message_id: int | None = None) -> None:
        native = self.native
        cfg = native.settings("price_optimizer")
        mode = native.cashback_mode()
        games = self._cashback_games_list()
        available = len(games)
        rows = []
        for group, title in self.CASHBACK_GROUP_TITLES.items():
            # Считаем только игры из текущего списка демпинга:
            # устаревшие ключи (например «none» после удаления
            # правил «Без игры») счётчик не раздувают (1.9.15).
            count = len({str(x) for x in (cfg.get(group) or [])}
                        & set(games))
            rows.append([(f"{title}: выбрано {count} из {available}",
                          f"nat:demp_cb_games:{group}:0")])
        rows.append([
            ("Режим: с кэшбеком" + (" ✅" if mode == "with" else ""),
             "nat:demp_cb_mode:with"),
            ("Режим: без кэшбека" + (" ✅" if mode != "with" else ""),
             "nat:demp_cb_mode:without")])
        rows.append([(
            f"🏦 Комиссия на вывод: {native.withdraw_fee_percent():g}%",
            "nat:demp_cb_fee")])
        rows.append([("⬅️ Назад", "nat:price")])
        self._show(
            chat_id,
            "💳 <b>Кэшбек в демпинге</b>\n\n"
            "Кэшбек банка: 1 ₽ за каждые целые 100 ₽ покупки.\n"
            f"Режим сейчас: "
            f"{'с кэшбеком' if mode == 'with' else 'без кэшбека'} · "
            f"комиссия на вывод {native.withdraw_fee_percent():g}%.\n\n"
            "Открой группу и отметь игры тапами. Игра — только в "
            "одной группе.",
            rows, message_id)

    def _show_demp_cashback_games(self, chat_id: int, group: str,
                                  message_id: int | None = None,
                                  page: int = 0) -> None:
        if group not in self.CASHBACK_GROUP_TITLES:
            self._show_demp_cashback(chat_id, message_id)
            return
        games = self._cashback_games_list()
        items = sorted(games.items(),
                       key=lambda kv: (kv[0] == "none",
                                       kv[1]["name"].casefold()))
        page_items, page, total = paginate(items, page, per_page=10)
        rows = []
        for cat_key, game in page_items:
            current = self.native.cashback_group_of(cat_key)
            # Игра из другой группы заблокирована: выбрать её здесь
            # нельзя, сначала убрать из той группы (1.9.15).
            mark = ("✅" if current == group
                    else "🔒" if current else "⬜")
            other = ""
            if current and current != group:
                other = " · сейчас: " + self.CASHBACK_GROUP_TITLES[
                    current].split(" ", 1)[1]
            name = ("Без игры (лоты не в кэше)" if cat_key == "none"
                    else game["name"])
            rows.append([(
                f"{mark} 🎮 {clip_label(name, 32)} · "
                f"правил: {game['total']}{other}",
                f"nat:demp_cb_toggle:{group}:{cat_key}:{page}")])
        nav = page_nav_row(f"nat:demp_cb_games:{group}", page, total)
        if nav:
            rows.append(nav)
        rows.append([("⬅️ Назад", "nat:demp_cashback")])
        cfg = self.native.settings("price_optimizer")
        selected = len({str(x) for x in (cfg.get(group) or [])}
                       & set(games))
        self._show(
            chat_id,
            f"{self.CASHBACK_GROUP_TITLES[group]}\n\n"
            f"Выбрано {selected} из {len(items)} игр. "
            "Тапай игру, чтобы добавить или убрать. "
            "🔒 — игра уже в другой группе, здесь её выбрать нельзя.",
            rows, message_id)

    def _demp_hierarchy(self, rules: dict) -> dict:
        """Правила демпинга деревом: игра → раздел → лоты.

        Игра/раздел берутся из кэша своих лотов; правило, чей лот не в
        кэше, попадает в «Без игры» / «Раздел <id>» по subcategory_id
        из импортированных правил.
        """
        cache = {}
        try:
            cache = {str(lot.get("id")): lot
                     for lot in self.engine.cached_lots()}
        except Exception:  # noqa: BLE001
            cache = {}
        games: dict[str, dict] = {}
        for lot_id, rule in rules.items():
            if not isinstance(rule, dict):
                continue
            cached = cache.get(str(lot_id)) or {}
            cat_id = cached.get("category_id")
            cat_key = str(cat_id) if cat_id else "none"
            sub_id = rule.get("subcategory_id") or \
                cached.get("subcategory_id")
            sub_key = str(sub_id) if sub_id else "none"
            game = games.setdefault(cat_key, {
                "name": cached.get("category_name") or "Без игры",
                "sections": {}, "active": 0, "total": 0,
                "lot_on": 0, "lot_off": 0, "lot_unknown": 0})
            if cached.get("category_name"):
                game["name"] = cached["category_name"]
            section = game["sections"].setdefault(sub_key, {
                "name": cached.get("subcategory_name")
                        or (f"Раздел {sub_id}" if sub_id else "Без раздела"),
                "items": [], "active": 0, "total": 0,
                "lot_on": 0, "lot_off": 0, "lot_unknown": 0})
            if cached.get("subcategory_name"):
                section["name"] = cached["subcategory_name"]
            activity = self.native.lot_activity(cached)
            section["items"].append((str(lot_id), rule, activity))
            game["total"] += 1
            section["total"] += 1
            if rule.get("active", True):
                game["active"] += 1
                section["active"] += 1
            key = ("lot_on" if activity is True else
                   "lot_off" if activity is False else "lot_unknown")
            game[key] += 1
            section[key] += 1
        return games

    def _show_demp_game(self, chat_id: int, cat_key: str,
                        message_id: int | None = None,
                        page: int = 0) -> None:
        games = self._demp_hierarchy(self.native.price_rules())
        game = games.get(str(cat_key))
        if game is None:
            self._show_demping(chat_id, message_id)
            return
        if len(game["sections"]) == 1:
            # Один раздел — сразу в его лоты, без экрана выбора.
            # Экран игры не рисуется, поэтому «Назад» по стеку вернёт
            # в список игр, а не в пропущенный выбор раздела.
            sub_key = next(iter(game["sections"]))
            self._show_demp_section(chat_id, cat_key, sub_key,
                                    message_id, page=0)
            return
        items = sorted(game["sections"].items(),
                       key=lambda kv: kv[1]["name"].casefold())
        page_items, page, total = paginate(items, page, per_page=10)
        rows = [[(f"📂 {clip_label(section['name'], 36)} · 🟢{section['active']} "
                  f"🔴{section['total'] - section['active']} · "
                  f"лотов: {section['total']}",
                  f"nat:demp_section:{cat_key}:{sub_key}:0")]
                for sub_key, section in page_items]
        nav = page_nav_row(f"nat:demp_game:{cat_key}", page, total)
        if nav:
            rows.append(nav)
        rows.append([("⬅️ Назад", "nat:price")])
        self._show(
            chat_id,
            f"🎮 <b>{_esc(game['name'])}</b>\n\n"
            f"📦 Правил: {game['total']} · включено: {game['active']}\n"
            f"🏷 Лотов включено: 🟢{game['lot_on']} · "
            f"деактивировано: 🔴{game['lot_off']}"
            + (f" · активность неизвестна: ❔{game['lot_unknown']}"
               if game["lot_unknown"] else "") + "\n"
            f"📂 Разделов: {len(game['sections'])}\n\n"
            "Демпятся только включённые лоты, деактивированные "
            "демпинг пропускает.\n\n"
            "Выбери раздел.",
            rows, message_id)

    def _show_demp_section(self, chat_id: int, cat_key: str,
                           sub_key: str,
                           message_id: int | None = None,
                           page: int = 0) -> None:
        games = self._demp_hierarchy(self.native.price_rules())
        game = games.get(str(cat_key)) or {}
        section = (game.get("sections") or {}).get(str(sub_key))
        if section is None:
            self._show_demping(chat_id, message_id)
            return
        items = sorted(
            section["items"],
            key=lambda kv: (kv[2] is not True,
                            not kv[1].get("active", True),
                            self._demp_lot_title(kv[0], kv[1]).casefold()))
        page_items, page, total = paginate(items, page, per_page=10)
        rows = []
        for lot_id, rule, activity in page_items:
            # 🟢/🔴 — включён ли сам лот на FunPay; деактивированные
            # и с неизвестной активностью демпинг пропускает.
            mark = ("🟢" if activity is True else
                    "🔴" if activity is False else "❔")
            title = self._demp_lot_title(lot_id, rule)
            suffix = ("" if activity is True else
                      " · демпинг пропускает")
            rows.append([(f"{mark} #{lot_id} · "
                          f"{clip_label(title, 36)}{suffix}",
                          f"nat:demp_rule:{lot_id}")])
        nav = page_nav_row(
            f"nat:demp_section:{cat_key}:{sub_key}", page, total)
        if nav:
            rows.append(nav)
        rows.append([("⬅️ Назад", f"nat:demp_game:{cat_key}:0")])
        coef_line = ""
        if str(sub_key).isdigit():
            coef = (self.native.state.get("sbp_coef") or {}).get(
                str(sub_key)) or {}
            if coef.get("coef"):
                coef_line = (f"\n📊 Ставка СБП категории: "
                             f"+{(float(coef['coef']) - 1) * 100:.2f}%"
                             f"\n🔁 Перепроверка ставки: "
                             f"{format_spec(self._scheduler().get_spec('sbp_rates'))}")
        self._show(
            chat_id,
            f"🎮 <b>{_esc(game.get('name') or '')}</b>\n"
            f"📂 <b>{_esc(section['name'])}</b>\n\n"
            f"📦 Правил: {section['total']} · включено: "
            f"{section['active']}\n"
            f"🏷 Лотов включено: 🟢{section['lot_on']} · "
            f"деактивировано: 🔴{section['lot_off']}"
            + (f" · активность неизвестна: ❔{section['lot_unknown']}"
               if section["lot_unknown"] else "")
            + f"{coef_line}"
            "\n\n🟢 лот включён — демпится · 🔴 деактивирован / "
            "❔ активность неизвестна — демпинг пропускает."
            "\n\nВыбери лот для настройки.",
            rows, message_id)

    def _demp_rule_block(self, lot_id: str, cached: dict | None = None):
        """Блок демпинга лота целиком: (строки текста, кнопки) или None.

        Один и тот же блок живёт на объединённом экране лота и на
        старом экране правила (callback совместимости). Цена продажи
        только текстом, кнопка ввода одна — закуп.
        """
        native = getattr(self, "native", None)
        if native is None:
            return None
        rule = native.price_rules().get(str(lot_id))
        if not isinstance(rule, dict):
            return None
        title = self._demp_lot_title(str(lot_id), rule)
        if cached is None:
            try:
                cached = self.engine.lots_cache.get_lot(lot_id) or {}
            except Exception:  # noqa: BLE001
                cached = {}
        last = (native.state.get("price_last") or {}).get(str(lot_id)) or {}
        sub_id = rule.get("subcategory_id") or cached.get("subcategory_id")
        coef = None
        if sub_id:
            coef = (native.state.get("sbp_coef") or {}).get(
                str(sub_id)) or {}
            coef = float(coef["coef"]) if coef.get("coef") else None
        base_price = float(rule.get("min_base_price") or 0)
        purchase_price = float(rule.get("purchase_price") or 0)
        min_profit = native.min_profit()
        game_key = str(cached.get("category_id") or "none")
        floor = native.effective_min_price(
            rule, coef, min_profit,
            cashback_applies=native.cashback_applies(game_key),
            fee_percent=native.withdraw_fee_percent())
        breakdown = native.floor_breakdown(rule, coef, game_key)
        # Аккуратными блоками: лот, место, деньги, подсказка. Каждая
        # величина своей подписанной строкой, между блоками пустая.
        activity = native.lot_activity(cached)
        activity_line = (
            "🟢 Лот включён на FunPay — демпинг работает по нему."
            if activity is True else
            "🔴 Лот деактивирован на FunPay — демпинг его пропускает."
            if activity is False else
            "❔ Активность лота неизвестна (нет в кэше лотов) — "
            "демпинг его не трогает, нужна сверка лотов.")
        info_lines = [f"🏷 {_esc(title)}", activity_line]
        if cached.get("category_name"):
            info_lines.append(
                f"🎮 Игра: {_esc(cached['category_name'])}")
        if cached.get("subcategory_name"):
            info_lines.append(
                f"📂 Раздел: {_esc(cached['subcategory_name'])}")
        if cached.get("server"):
            info_lines.append(f"🖥 Сервер: {_esc(cached['server'])}")
        if cached.get("side"):
            info_lines.append(f"🧭 Сторона: {_esc(cached['side'])}")
        if cached.get("amount") is not None:
            amount = cached["amount"]
            amount_label = (f"{amount:g}" if isinstance(amount, (int, float))
                            else str(amount))
            info_lines.append(f"📦 Количество: {_esc(amount_label)}")
        # Цена продажи не вводится кнопкой: она рассчитывается из
        # закупа и показывается только текстом (1.9.11).
        money_lines = []
        if breakdown is None:
            money_lines += [
                "🛒 Цена закупа: не задана — задай кнопкой ниже, "
                "бот сам посчитает цену продажи.",
                f"🏷 Цена продажи (базовая): {base_price:.2f} ₽",
                "📊 Ставка СБП категории: "
                + (f"+{(coef - 1) * 100:.2f}%" if coef
                   else "ещё не проверена"),
                f"🛡 Мин. цена по СБП: {floor:.2f} ₽"
                + (f" (цена {base_price:.2f} + мин. прибыль "
                   f"{min_profit:g} ₽, по СБП)" if min_profit > 0 else ""),
                f"💰 Макс. цена по СБП: {rule.get('max_price', 99999)} ₽",
            ]
        if breakdown is not None:
            group = native.cashback_group_of(game_key)
            group_label = {
                "cashback_games": "кэшбек применяется",
                "cashback_no_games": "кэшбек не применяется",
            }.get(group or "", "игра не в группах кэшбека")
            money_lines += [
                f"🛒 Цена закупа без кэшбека: {purchase_price:.2f} ₽",
                f"💳 Кэшбек: −{breakdown['cashback']:.2f} ₽ "
                f"(режим {'с кэшбеком' if native.cashback_mode() == 'with' else 'без кэшбека'}, "
                f"{group_label})",
                f"🧾 Себестоимость: {breakdown['cost']:.2f} ₽",
                f"💵 Мин. прибыль: +{breakdown['min_profit']:g} ₽",
                f"🏦 Комиссия на вывод {breakdown['fee_percent']:g}% "
                f"от цены продажи: +{breakdown['fee']:.2f} ₽",
                f"🏷 Цена продажи (базовая): "
                f"{breakdown['base_needed']:.2f} ₽",
                "📊 Ставка СБП от цены продажи: "
                + (f"+{(coef - 1) * 100:.2f}%" if coef
                   else "ещё не проверена"),
                f"🛡 Итоговый мин по СБП: {floor:.2f} ₽",
                f"💰 Макс. цена по СБП: {rule.get('max_price', 99999)} ₽",
            ]
        if last.get("price") is not None:
            money_lines.append(
                f"🎯 Последняя цель: {float(last['price']):.2f} ₽")
            if last.get("competitor") is not None:
                money_lines.append(
                    f"👀 Конкурент был: {float(last['competitor']):.2f} ₽")
        lines = (["", f"📉 <b>Демпинг лота #{_esc(lot_id)}</b>"]
                 + info_lines[1:]
                 + [f"🔑 Ключевые слова: "
                    f"{_esc(str(rule.get('triggers') or '— не заданы'))}"]
                 + money_lines
                 + ["", "Вводи только цену закупа — цену продажи и пол "
                    "по СБП бот посчитает сам."])
        rows = [
            [(f"🔑 Ключевые слова: {clip_label(str(rule.get('triggers') or '—'), 34)}",
              f"nat:demp_r_edit:{lot_id}:triggers")],
            [(f"🆔 ID: {lot_id}", f"nat:demp_r_edit:{lot_id}:offer_id"),
             (f"{'🟢 Активно' if rule.get('active', True) else '🔴 Выключено'}",
              f"nat:demp_r_toggle:{lot_id}")],
            [(f"🛒 Цена закупа: {purchase_price:.2f} ₽"
              if purchase_price > 0 else "🛒 Цена закупа: не задана",
              f"nat:demp_r_edit:{lot_id}:purchase_price"),
             (f"💰 Макс: {rule.get('max_price', 99999)} ₽",
              f"nat:demp_r_edit:{lot_id}:max_price")],
            [(f"📏 Шаг: {rule.get('price_step', 0.01)}",
              f"nat:demp_r_edit:{lot_id}:price_step"),
             (f"🔢 Округл.: {rule.get('rounding', 0.01)}",
              f"nat:demp_r_edit:{lot_id}:rounding")],
            [(f"🙈 Без рейтинга: {'нет' if rule.get('skip_no_rating', True) else 'да'}",
              f"nat:demp_r_norating:{lot_id}"),
             (f"⭐ Мин. рейтинг: {rule.get('min_rating', 0)}★",
              f"nat:demp_r_rating:{lot_id}")],
            [(f"🌙 Обгонять оффлайн: {'да' if rule.get('outbid_offline') else 'нет'}",
              f"nat:demp_r_offline:{lot_id}")],
            [("🗑 Удалить правило", f"nat:demp_r_del:{lot_id}")],
        ]
        return lines, rows

    def _show_demp_rule(self, chat_id: int, lot_id: str,
                        message_id: int | None = None) -> None:
        """Старый экран правила демпинга (callback совместимости).

        Основной путь теперь — объединённый экран лота с тем же
        блоком; сюда ведут старые кнопки и правила без лота в кэше.
        """
        if hasattr(self, "_demp_from_lot"):
            self._demp_from_lot.pop(chat_id, None)
        block = self._demp_rule_block(lot_id)
        if block is None:
            self._note(chat_id, "❌ Правило уже удалено.")
            self._show_demping(chat_id, message_id)
            return
        lines, rows = block
        title = self._demp_lot_title(
            str(lot_id), self.native.price_rules().get(str(lot_id)) or {})
        text = (f"📉 <b>Настройки лота #{_esc(lot_id)}</b>\n\n"
                f"🏷 {_esc(title)}\n"
                + "\n".join(lines[2:])
                + "\n\nВыбери параметр ниже.")
        self._show(chat_id, text,
                   rows + [[("⬅️ Назад", "nat:price")]], message_id,
                   screen_id=f"nat:demp_rule:{lot_id}")

    def _show_rule_or_lot(self, chat_id: int, lot_id: str,
                          message_id: int | None = None) -> None:
        """После правки демпинга — туда, откуда пришли.

        С объединённого экрана лота возврат на лот, со старого экрана
        правила — на правило.
        """
        if getattr(self, "_demp_from_lot", {}).get(chat_id) == str(lot_id):
            self._show_lot(chat_id, lot_id, message_id)
        else:
            self._show_demp_rule(chat_id, lot_id, message_id)

    def _show_demp_add(self, chat_id: int, message_id: int | None = None,
                       page: int = 0) -> None:
        native = self.native
        rules = native.price_rules()
        lots = []
        try:
            lots = [lot for lot in self.engine.cached_lots()
                    if str(lot.get("id")) not in rules]
        except Exception:  # noqa: BLE001
            lots = []
        lots.sort(key=lambda lot: (not lot.get("active"),
                                   str(lot.get("title") or "").casefold()))
        page_items, page, total = paginate(lots, page, per_page=10)
        rows = []
        for lot in page_items:
            mark = "🟢" if lot.get("active") else "🔴"
            rows.append([(f"{mark} #{lot.get('id')} · "
                          f"{clip_label(str(lot.get('title') or ''), 44)}",
                          f"nat:demp_add_lot:{lot.get('id')}")])
        nav = page_nav_row("nat:demp_add", page, total)
        if nav:
            rows.append(nav)
        rows.append([("🆔 Ввести offer id вручную", "nat:demp_add_manual")])
        rows.append([("⬅️ Назад", "nat:price")])
        self._show(
            chat_id,
            "➕ <b>Добавить лот в демпинг</b>\n\n"
            + (f"Твоих лотов без правила: {len(lots)}. Выбери лот — "
               "offer id привяжется сам, дальше введёшь ключевые слова."
               if lots else
               "Свободных лотов в кэше нет. Введи offer id вручную или "
               "пересканируй лоты в «🏷 Мои лоты и демпинг»."),
            rows, message_id)


    def _demp_free_lots(self) -> list[dict]:
        rules = self.native.price_rules()
        try:
            return [lot for lot in self.engine.cached_lots()
                    if str(lot.get("id")) not in rules]
        except Exception:  # noqa: BLE001
            return []

    def _show_demp_mass_pick(self, chat_id: int,
                             message_id: int | None = None,
                             page: int = 0) -> None:
        lots = self._demp_free_lots()
        games: dict[Any, dict] = {}
        for lot in lots:
            game = games.setdefault(lot.get("category_id"), {
                "name": lot.get("category_name") or "Без игры",
                "count": 0})
            game["count"] += 1
        items = sorted(games.items(), key=lambda kv: -kv[1]["count"])
        page_items, page, total = paginate(items, page, per_page=10)
        rows = [[(f"🎮 {clip_label(game['name'], 36)} · лотов без правила: "
                  f"{game['count']}",
                  f"nat:demp_mass_game:{cat_id}:0")]
                for cat_id, game in page_items]
        nav = page_nav_row("nat:demp_mass_pick", page, total)
        if nav:
            rows.append(nav)
        rows.append([("⚡ Добавить вообще все мои лоты",
                      "nat:demp_mass:all:0")])
        rows.append([("⬅️ Назад", "nat:price")])
        self._show(
            chat_id,
            "🎮 <b>Массовое добавление по игре</b>\n\n"
            f"Лотов без правила: {len(lots)}. Выбери игру — дальше "
            "можно добавить всю игру или один раздел. Ключи и мин. цена "
            "заполнятся автоматически.",
            rows, message_id)

    def _show_demp_mass_game(self, chat_id: int, category_id: str,
                             message_id: int | None = None,
                             page: int = 0) -> None:
        lots = [lot for lot in self._demp_free_lots()
                if str(lot.get("category_id")) == str(category_id)]
        sections: dict[Any, dict] = {}
        for lot in lots:
            section = sections.setdefault(lot.get("subcategory_id"), {
                "name": lot.get("subcategory_name") or "Раздел",
                "count": 0})
            section["count"] += 1
        items = sorted(sections.items(), key=lambda kv: -kv[1]["count"])
        page_items, page, total = paginate(items, page, per_page=10)
        rows = [[(f"📂 {clip_label(section['name'], 36)} · {section['count']}",
                  f"nat:demp_mass:sec:{sub_id}")]
                for sub_id, section in page_items]
        nav = page_nav_row(f"nat:demp_mass_game:{category_id}", page, total)
        if nav:
            rows.append(nav)
        rows.append([(f"⚡ Добавить всю игру ({len(lots)})",
                      f"nat:demp_mass:game:{category_id}")])
        rows.append([("⬅️ Назад", "nat:demp_mass_pick:0")])
        name = lots[0].get("category_name") if lots else "Игра"
        self._show(
            chat_id,
            f"🎮 <b>{_esc(name)}</b>\n\nЛотов без правила: {len(lots)}. "
            "Добавь всю игру или один раздел — вручную ничего вбивать "
            "не надо.",
            rows, message_id)

    def _demp_mass_lots(self, scope: str, scope_id: str) -> list[dict]:
        lots = self._demp_free_lots()
        if scope == "game":
            return [lot for lot in lots
                    if str(lot.get("category_id")) == scope_id]
        if scope == "sec":
            return [lot for lot in lots
                    if str(lot.get("subcategory_id")) == scope_id]
        return lots

    def _show_demp_mass_confirm(self, chat_id: int, scope: str,
                                scope_id: str,
                                message_id: int | None = None) -> None:
        lots = self._demp_mass_lots(scope, scope_id)
        cfg = self.native.settings("price_optimizer")
        self._show(
            chat_id,
            "⚡ <b>Массовое добавление в демпинг</b>\n\n"
            f"Лотов без правила: <b>{len(lots)}</b>.\n"
            "Для каждого автоматически:\n"
            "• ключевые слова из названия (номинал + валюта, варианты "
            "через «|»);\n"
            f"• мин. цена — текущая СБП-цена минус "
            f"{cfg.get('tpl_min_percent', 10)}% (шаблон);\n"
            f"• шаг {cfg.get('tpl_price_step', 0.01)}, рейтинг "
            f"{cfg.get('tpl_min_rating', 3)}★ и остальные настройки — "
            "из шаблона по умолчанию.\n"
            "Существующие правила не трогаются. Цены лотов не меняются: "
            "режим демпинга остаётся как есть.",
            [[(f"⚡ Да, добавить {len(lots)}",
               f"nat:demp_mass_yes:{scope}:{scope_id}"),
              ("⬅️ Нет", "nat:price")]], message_id)

    def _show_demp_template(self, chat_id: int,
                            message_id: int | None = None) -> None:
        cfg = self.native.settings("price_optimizer")
        rows = [
            [(f"📏 Шаг: {cfg.get('tpl_price_step', 0.01)}",
              "nat:demp_tpl_edit:tpl_price_step"),
             (f"🔢 Округл.: {cfg.get('tpl_rounding', 0.01)}",
              "nat:demp_tpl_edit:tpl_rounding")],
            [(f"⭐ Мин. рейтинг: {cfg.get('tpl_min_rating', 3)}★",
              "nat:demp_tpl_rating"),
             (f"🙈 Без рейтинга: "
              f"{'нет' if cfg.get('tpl_skip_no_rating', True) else 'да'}",
              "nat:demp_tpl_norating")],
            [(f"🌙 Обгонять оффлайн: "
              f"{'да' if cfg.get('tpl_outbid_offline') else 'нет'}",
              "nat:demp_tpl_offline"),
             (f"💵 Мин. цена: −{cfg.get('tpl_min_percent', 10)}%",
              "nat:demp_tpl_edit:tpl_min_percent")],
            [(f"💰 Макс: {cfg.get('tpl_max_price', 99999)} ₽",
              "nat:demp_tpl_edit:tpl_max_price")],
            [("⚡ Применить шаблон ко всем правилам",
              "nat:demp_tpl_apply")],
            [("⬅️ Назад", "nat:price")],
        ]
        self._show(
            chat_id,
            "🧩 <b>Шаблон демпинга по умолчанию</b>\n\n"
            "Задаётся один раз. Новые правила (массово и по одному) "
            "заполняются из него автоматически: шаг, рейтинг, без "
            "рейтинга, оффлайн, макс. цена, а мин. цена считается от "
            "текущей СБП-цены лота минус процент. Ключевые слова "
            "генерируются из названия лота.\n"
            "Кнопка ниже применяет шаблон ко всем существующим "
            "правилам (ключи и мин. цены лотов не трогаются).",
            rows, message_id)

    def _callback_demping(self, action: str, chat_id: int,
                          message_id: int | None, user_id: int) -> None:
        native = self.native
        if action in ("price", "demp"):
            self._show_demping(chat_id, message_id)
        elif action.startswith("demp_page:"):
            self._show_demping(chat_id, message_id,
                               int(action.rsplit(":", 1)[1] or 0))
        elif action.startswith("demp_game:"):
            _, cat_key, page = action.split(":", 2)
            self._show_demp_game(chat_id, cat_key, message_id,
                                 int(page or 0))
        elif action.startswith("demp_section:"):
            _, cat_key, sub_key, page = action.split(":", 3)
            self._show_demp_section(chat_id, cat_key, sub_key,
                                    message_id, int(page or 0))
        elif action == "price_toggle":
            native.toggle("price_optimizer")
            self._show_demping(chat_id, message_id)
        elif action == "price_notify":
            native.toggle("price_optimizer", "notify_admin")
            self._show_demping(chat_id, message_id)
        elif action.startswith("price_mode:"):
            native.set_setting("price_optimizer", "mode",
                               action.rsplit(":", 1)[1])
            self._show_demping(chat_id, message_id)
        elif action.startswith("price_interval:"):
            native.set_setting("price_optimizer", "interval_minutes",
                               float(action.rsplit(":", 1)[1]))
            self._scheduler().set_interval_mode("demping")
            self._show_demping(chat_id, message_id)
        elif action.startswith("sbp_interval:"):
            native.set_setting("price_optimizer", "sbp_interval_minutes",
                               float(action.rsplit(":", 1)[1]))
            self._scheduler().set_interval_mode("sbp_rates")
            self._show_demping(chat_id, message_id)
        elif action == "demp_sbp_interval":
            cfg = native.settings("price_optimizer")
            self._pending[user_id] = {"action": "demp_sbp_interval",
                                      "data": {}}
            self._screen(
                chat_id,
                "📊 <b>Интервал проверки ставок СБП</b>\n\n"
                f"Сейчас: {format_spec(self._scheduler().get_spec('sbp_rates'))}.\n"
                "Ставки разные у игр и меняются в течение дня; бот "
                "перепроверяет их по категориям с правилами и "
                "пересчитывает мин. цены по СБП. Пришли своё время: "
                "«15 минут», «1 час», «каждые 2 часа». Минимум "
                "5 минут, применяется сразу. Та же настройка — в "
                "«🛠 Настройки и система» → «⏰ Время». "
                "/cancel — отмена.",
                [[("15 мин", "nat:sbp_interval:15"),
                  ("1 час", "nat:sbp_interval:60"),
                  ("3 часа", "nat:sbp_interval:180")],
                 [("⬅️ Отмена", "nat:price")]])
        elif action == "demp_interval":
            cfg = native.settings("price_optimizer")
            self._pending[user_id] = {"action": "demp_interval", "data": {}}
            self._screen(
                chat_id,
                "⏱ <b>Интервал проверки цен</b>\n\n"
                f"Сейчас: {cfg.get('interval_minutes', 1)} мин.\n"
                "Пришли своё время: число минут (например 1, 2, 5) или "
                "«30 сек». Минимум 30 секунд, применяется сразу, "
                "без рестарта. /cancel — отмена.",
                [[("1 мин", "nat:price_interval:1"),
                  ("5 мин", "nat:price_interval:5"),
                  ("15 мин", "nat:price_interval:15"),
                  ("60 мин", "nat:price_interval:60")],
                 [("⬅️ Отмена", "nat:price")]])
        elif action == "demp_min_profit":
            cfg = native.settings("price_optimizer")
            self._pending[user_id] = {"action": "demp_min_profit",
                                      "data": {}}
            self._screen(
                chat_id,
                "💵 <b>Мин. прибыль демпинга</b>\n\n"
                f"Сейчас: {float(cfg.get('min_profit') or 0):g} ₽.\n"
                "Сумма в рублях, которую бот прибавляет к цене лота "
                "при расчёте пола: демпинг не опустит цену ниже "
                "(цена + мин. прибыль) в СБП-цене покупателя по "
                "ставке категории. Если у правила свой пол выше — "
                "действует больший. Применяется ко всем правилам "
                "сразу, без рестарта. 0 — выключить.\n\n"
                "Пришли сумму, например 50 или 12.5. /cancel — отмена.",
                [[("⬅️ Отмена", "nat:price")]])
        elif action == "demp_cashback":
            self._show_demp_cashback(chat_id, message_id)
        elif action.startswith("demp_cb_games:"):
            _, group, page = action.split(":", 2)
            self._show_demp_cashback_games(chat_id, group, message_id,
                                           int(page or 0))
        elif action.startswith("demp_cb_toggle:"):
            _, group, cat_key, page = action.split(":", 3)
            current = native.cashback_group_of(cat_key)
            if current and current != group:
                self._note(
                    chat_id,
                    "🔒 Игра уже выбрана в группе «"
                    + self.CASHBACK_GROUP_TITLES[current].split(
                        " ", 1)[1]
                    + "». Сначала убери её там, потом выбирай здесь.")
            else:
                native.toggle_cashback_game(group, cat_key)
            self._show_demp_cashback_games(chat_id, group, message_id,
                                           int(page or 0))
        elif action.startswith("demp_cb_mode:"):
            mode = action.rsplit(":", 1)[1]
            native.set_setting("price_optimizer", "cashback_mode",
                               "with" if mode == "with" else "without")
            self._show_demp_cashback(chat_id, message_id)
        elif action == "demp_cb_fee":
            self._pending[user_id] = {"action": "demp_cashback_fee",
                                      "data": {}}
            self._screen(
                chat_id,
                "🏦 <b>Комиссия на вывод</b>\n\n"
                f"Сейчас: {native.withdraw_fee_percent():g}%.\n"
                "Процент, который бот добавляет к себестоимости "
                "товара при расчёте пола цены. Пришли число, "
                "например 3 или 2.5. /cancel — отмена.",
                [[("⬅️ Отмена", "nat:demp_cashback")]])
        elif action == "demp_currency":
            self._note(chat_id, "💱 Цены демпинга в рублях: мин. цена "
                                "задаётся просто ценой, пол по СБП бот "
                                "считает по ставке категории.")
            self._show_demping(chat_id, message_id)
        elif action == "price_run":
            if not native.settings("price_optimizer").get("enabled"):
                self._note(chat_id, "ℹ️ Демпинг выключен — сначала включи "
                                    "тумблер, потом цикл.")
            else:
                self._note(chat_id, "📉 Цикл демпинга запущен в фоне.")
                threading.Thread(target=native.price_cycle,
                                 daemon=True).start()
            self._show_demping(chat_id, message_id)
        elif action == "demp_help":
            self._show(
                chat_id,
                "ℹ️ <b>Как работает демпинг</b>\n\n"
                "1. Лоты добавляются массово (все/по игре/по разделу) или по одному — offer id, ключевые слова и мин. цена заполняются автоматически из лота и шаблона. Вручную вбивать по каждому не надо.\n"
                "2. Ключевые слова через «|»: бот ищет в разделе лоты "
                "конкурентов с таким описанием.\n"
                "3. Мин. цена задаётся просто ценой, которую хочешь "
                "получать: бот сам проверяет ставку СБП категории лота "
                "и ставит пол по СБП. Ставки у игр разные и меняются, "
                "поэтому бот перепроверяет их по расписанию "
                "(интервал — кнопка «📊 Ставки СБП» и «⏰ Время») и сам "
                "пересчитывает полы. Макс — цена покупателя по СБП, "
                "выше неё бот не поднимет, даже если конкурентов нет.\n"
                "4. Шаг — на сколько подрезаем самого дешёвого "
                "подходящего конкурента.\n"
                "5. Мин. рейтинг: демпим только продавцов не ниже него; "
                "«без рейтинга» — демпить ли тех, у кого рейтинга нет; "
                "«обгонять оффлайн» — учитывать ли оффлайн-конкурентов.\n"
                "6. 💵 Мин. прибыль на главном экране демпинга "
                "прибавляется к цене лота в расчёте пола: ниже "
                "(цена + прибыль) по СБП бот не опустит.\n"
                "7. 💳 Кэшбек на главном экране демпинга: игры, "
                "где кэшбек применяется, где не применяется и без "
                "изменения цены, "
                "режим с/без кэшбека и комиссия на вывод. В лоте "
                "укажи обычную цену покупки без кэшбека — пол бот "
                "посчитает сам: минус кэшбек, плюс комиссия, прибыль "
                "и ставка СБП.\n"
                "8. Проверка — по интервалу, который ты задал сам. "
                "В режиме уведомлений цены не трогаются, автоцены "
                "включаются отдельным режимом.",
                [[("⬅️ Назад", "nat:price")]], message_id)
        elif action.startswith("demp_mass_pick:"):
            self._show_demp_mass_pick(
                chat_id, message_id, int(action.rsplit(":", 1)[1] or 0))
        elif action.startswith("demp_mass_game:"):
            _, cat_id, page = action.split(":", 2)
            self._show_demp_mass_game(chat_id, cat_id, message_id,
                                      int(page or 0))
        elif action.startswith("demp_mass_yes:"):
            _parts = action.split(":")
            scope, scope_id = _parts[1], _parts[2] if len(_parts) > 2 else "0"
            lots = self._demp_mass_lots(scope, scope_id)

            def run() -> None:
                def progress(done: int, total: int, added: int) -> None:
                    self._note(chat_id, f"⚡ Демпинг: обработано "
                                        f"{done}/{total}, добавлено "
                                        f"{added}…")
                stats = native.mass_add_rules(lots, progress=progress)
                self._note(chat_id, f"✅ Добавлено правил: "
                                    f"{stats['added']}, пропущено "
                                    f"(уже были): {stats['skipped']}.")
                self._show_demping(chat_id)
            self._note(chat_id, f"⚡ Добавляю {len(lots)} лотов в "
                                "демпинг, всё заполняется само…")
            threading.Thread(target=run, daemon=True).start()
            self._show_demping(chat_id, message_id)
        elif action.startswith("demp_mass:"):
            _parts = action.split(":")
            scope, scope_id = _parts[1], _parts[2] if len(_parts) > 2 else "0"
            self._show_demp_mass_confirm(chat_id, scope, scope_id,
                                         message_id)
        elif action == "demp_tpl":
            self._show_demp_template(chat_id, message_id)
        elif action == "demp_tpl_apply":
            count = native.apply_template_to_rules()
            self._note(chat_id, f"🧩 Шаблон применён к правилам: {count}.")
            self._show_demp_template(chat_id, message_id)
        elif action == "demp_tpl_rating":
            cfg = native.settings("price_optimizer")
            native.set_setting("price_optimizer", "tpl_min_rating",
                               (int(cfg.get("tpl_min_rating") or 0) + 1) % 6)
            self._show_demp_template(chat_id, message_id)
        elif action == "demp_tpl_norating":
            native.toggle("price_optimizer", "tpl_skip_no_rating")
            self._show_demp_template(chat_id, message_id)
        elif action == "demp_tpl_offline":
            native.toggle("price_optimizer", "tpl_outbid_offline")
            self._show_demp_template(chat_id, message_id)
        elif action.startswith("demp_tpl_edit:"):
            field = action.rsplit(":", 1)[1]
            labels = {
                "tpl_price_step": "📏 Шаг шаблона",
                "tpl_rounding": "🔢 Округление шаблона",
                "tpl_min_percent": "💵 Процент мин. цены",
                "tpl_max_price": "💰 Макс. цена шаблона (СБП)",
            }
            cfg = native.settings("price_optimizer")
            self._pending[user_id] = {"action": "demp_tpl_field",
                                      "data": {"field": field}}
            hint = ("Пришли процент: мин. цена нового правила = текущая "
                    "СБП-цена лота минус этот процент."
                    if field == "tpl_min_percent"
                    else "Пришли число.")
            self._screen(chat_id,
                         f"{labels.get(field, field)}\n"
                         f"Сейчас: <code>{_esc(cfg.get(field, ''))}</code>"
                         f"\n\n{hint} /cancel — отмена.")
        elif action.startswith("demp_add:"):
            self._show_demp_add(chat_id, message_id,
                                int(action.rsplit(":", 1)[1] or 0))
        elif action.startswith("demp_add_lot:"):
            lot_id = action.rsplit(":", 1)[1]
            cached = {}
            try:
                cached = self.engine.lots_cache.get_lot(lot_id) or {}
            except Exception:  # noqa: BLE001
                cached = {}
            # Автозаполнение: ключи из названия, мин. цена из текущей
            # СБП-цены минус процент шаблона, остальное из шаблона.
            stats = native.mass_add_rules([cached] if cached else
                                          [{"id": lot_id}])
            self._note(chat_id, f"⚡ Лот #{lot_id} добавлен, всё "
                                "заполнено автоматически. Правки — "
                                "точечно ниже.")
            if cached:
                self._show_lot(chat_id, lot_id, message_id)
            else:
                self._show_demp_rule(chat_id, lot_id, message_id)
        elif action == "demp_add_manual":
            self._pending[user_id] = {"action": "demp_add_manual", "data": {}}
            self._screen(chat_id, "🆔 Пришли offer id лота (число из "
                                  "ссылки лота). /cancel — отмена.")
        elif action.startswith("demp_rule:"):
            self._show_demp_rule(chat_id, action.rsplit(":", 1)[1],
                                 message_id)
        elif action.startswith("demp_r_toggle:"):
            lot_id = action.rsplit(":", 1)[1]
            rule = native.price_rules().get(lot_id) or {}
            native.update_price_rule(lot_id,
                                     active=not rule.get("active", True))
            self._show_rule_or_lot(chat_id, lot_id, message_id)
        elif action.startswith("demp_r_norating:"):
            lot_id = action.rsplit(":", 1)[1]
            rule = native.price_rules().get(lot_id) or {}
            native.update_price_rule(
                lot_id, skip_no_rating=not rule.get("skip_no_rating", True))
            self._show_rule_or_lot(chat_id, lot_id, message_id)
        elif action.startswith("demp_r_offline:"):
            lot_id = action.rsplit(":", 1)[1]
            rule = native.price_rules().get(lot_id) or {}
            native.update_price_rule(
                lot_id, outbid_offline=not rule.get("outbid_offline", False))
            self._show_rule_or_lot(chat_id, lot_id, message_id)
        elif action.startswith("demp_r_rating:"):
            lot_id = action.rsplit(":", 1)[1]
            rule = native.price_rules().get(lot_id) or {}
            native.update_price_rule(
                lot_id, min_rating=(int(rule.get("min_rating") or 0) + 1) % 6)
            self._show_rule_or_lot(chat_id, lot_id, message_id)
        elif action.startswith("demp_r_del_yes:"):
            lot_id = action.rsplit(":", 1)[1]
            native.delete_price_rule(lot_id)
            self._note(chat_id, f"🗑 Правило лота #{lot_id} удалено.")
            if getattr(self, "_demp_from_lot", {}).get(chat_id) == str(lot_id):
                self._show_lot(chat_id, lot_id, message_id)
            else:
                self._show_demping(chat_id, message_id)
        elif action.startswith("demp_r_del:"):
            lot_id = action.rsplit(":", 1)[1]
            self._show(
                chat_id,
                f"🗑 Удалить правило демпинга лота #{_esc(lot_id)}?",
                [[("🗑 Да, удалить", f"nat:demp_r_del_yes:{lot_id}"),
                  ("⬅️ Нет",
                   f"lot:info:{lot_id}"
                   if getattr(self, "_demp_from_lot", {}).get(chat_id)
                   == str(lot_id) else f"nat:demp_rule:{lot_id}")]],
                message_id)
        elif action.startswith("demp_r_edit:"):
            _, lot_id, field = action.split(":", 2)
            labels = {
                "triggers": ("🔍 Ключевые слова",
                             "Пришли ключевые слова через «|», например: "
                             "300 gold | 300 золота. Запятая внутри — "
                             "обязательные части."),
                "offer_id": ("🆔 Offer id",
                             "Пришли новый offer id лота (число). Правило "
                             "переедет на этот лот."),
                "min_price": ("💵 Цена",
                              "Пришли просто цену в рублях, которую хочешь "
                              "получать. Бот сам проверит ставку СБП "
                              "категории этого лота и поставит мин. цену "
                              "по СБП; ставка перепроверяется по расписанию, "
                              "пол пересчитывается сам."),
                "purchase_price": ("🛒 Цена закупа без кэшбека",
                                   "Пришли обычную цену в рублях, за "
                                   "которую покупаешь товар без кэшбека. "
                                   "Бот сам вычтет кэшбек (если режим и "
                                   "игра позволяют), добавит комиссию на "
                                   "вывод, мин. прибыль и ставку СБП — и "
                                   "поставит пол цены. 0 — убрать."),
                "max_price": ("💰 Макс. цена (СБП)",
                              "Пришли макс. цену покупателя по СБП в рублях. "
                              "Выше неё бот не поднимет, даже без конкурентов."),
                "price_step": ("📏 Шаг",
                               "Пришли шаг подрезания в рублях, например 0.01."),
                "rounding": ("🔢 Округление",
                             "Пришли округление цены покупателя, например 0.01."),
            }
            label, hint = labels.get(field, (field, "Пришли значение."))
            rule = native.price_rules().get(lot_id) or {}
            current = lot_id if field == "offer_id" else (
                rule.get("min_base_price") or rule.get("min_price", "")
                if field == "min_price" else rule.get(field, ""))
            self._pending[user_id] = {
                "action": "demp_rule_field",
                "data": {"lot_id": lot_id, "field": field,
                         **({"return": "lot"}
                            if getattr(self, "_demp_from_lot", {})
                            .get(chat_id) == str(lot_id) else {})}}
            self._screen(
                chat_id,
                f"{label}\nСейчас: <code>{_esc(current)}</code>\n\n"
                f"{hint} /cancel — отмена.")
        else:
            self._show_demping(chat_id, message_id)

    def _callback_support(self, action: str, chat_id: int,
                          message_id: int | None, user_id: int) -> None:
        """Экран текстов тикетов в поддержку (1.9.20/1.9.23).

        Бот сам в поддержку ничего не отправляет: выдаёт готовые
        тексты отдельными сообщениями, Maxim вставляет вручную.
        """
        import datetime as _dt
        native = self.native
        cfg = native.settings("support_tickets")
        on = lambda v: "✅" if v else "⬜"  # noqa: E731

        def fmt(ts: float) -> str:
            if not ts:
                return "—"
            return _dt.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")

        def show(extra: str = "") -> None:
            st = native.support_status()
            preview = ""
            if st["preview_at"]:
                reasons = st.get("reasons") or {}

                def _lines(ids):
                    if not ids:
                        return "—"
                    return "\n".join(
                        f"#{o} — {_esc(reasons.get(o, 'причина не записана'))}"
                        for o in ids)
                preview = (
                    f"\n\nПредпросмотр от {fmt(st['preview_at'])}:\n"
                    f"1. Забыли подтвердить ({len(st['list1'])}):\n"
                    + _lines(st["list1"])
                    + f"\n2. Неоднозначные ({len(st['list2'])}):\n"
                    + _lines(st["list2"]))
            self._show(
                chat_id,
                "🎫 <b>Тикеты в поддержку FunPay</b>\n\n"
                f"Состояние: {'✅ включено' if st['enabled'] else '⬜ выключено'}\n"
                f"Заказы старше {st['threshold_hours']} ч собираются пачкой, "
                "бот выдаёт готовые тексты — тикет отправляешь вручную "
                "на support.funpay.com/tickets/new.\n"
                "Список 1 — чат безусловно показывает, что покупатель "
                "забыл подтвердить; список 2 — неоднозначные ситуации "
                "(претензии, вопросы, нет сообщения о выполнении).\n"
                "Раз в сутки, если появились новые старые заказы, бот "
                "сам пришлёт тексты.\n\n"
                f"Последняя выдача текстов: {fmt(st['last_issued'])}\n"
                f"Выдано и ждёт закрытия: {st['issued_waiting']}"
                + preview + extra,
                [[(f"{on(cfg.get('enabled'))} Автоуведомление с текстами",
                   "nat:support_toggle")],
                 [(f"{on(cfg.get('ai_enabled', True))} ИИ-анализ чатов",
                   "nat:support_ai_toggle")],
                 [("👁 Предпросмотр списков", "nat:support_preview")],
                 [("📋 Текст для тикета", "nat:support_text")],
                 [("⬅️ Назад", "menu:orders")]], message_id)

        if action == "support":
            show()
        elif action == "support_toggle":
            native.toggle("support_tickets")
            self._callback_support("support", chat_id, message_id, user_id)
        elif action == "support_ai_toggle":
            native.toggle("support_tickets", "ai_enabled")
            self._callback_support("support", chat_id, message_id, user_id)
        elif action == "support_preview":
            self._show(chat_id, "⏳ Собираю заказы и анализирую чаты…",
                       [[("⬅️ Назад", "nat:support")]], message_id)

            def _preview() -> None:
                try:
                    native.collect_support_lists()
                except Exception as exc:  # noqa: BLE001
                    show(f"\n\n❌ Не удалось собрать: {_esc(str(exc))}")
                    return
                show()
            threading.Thread(target=_preview, daemon=True).start()
        elif action == "support_text":
            self._show(chat_id, "⏳ Собираю заказы и анализирую чаты…",
                       [[("⬅️ Назад", "nat:support")]], message_id)

            def _text() -> None:
                try:
                    _ok, message = native.issue_support_texts(manual=True)
                except Exception as exc:  # noqa: BLE001
                    show(f"\n\n❌ Не удалось собрать: {_esc(str(exc))}")
                    return
                show(f"\n\n{_esc(message)}")
            threading.Thread(target=_text, daemon=True).start()
        else:
            show()

    def _callback_native(self, data: str, chat_id: int,
                         message_id: int | None, user_id: int) -> None:
        native = getattr(self, "native", None)
        if native is None:
            self._show(chat_id, "Функция недоступна.",
                       [self._back_row()], message_id)
            return
        action = data.split(":", 1)[1] if ":" in data else ""
        on = lambda v: "✅ Включено" if v else "⬜ Выключено"  # noqa: E731
        owner = self.NATIVE_OWNERS.get(action.split("_")[0].split(":")[0],
                                       "menu:main")
        # price_* / confirm_* и т.п. относятся к той же функции.
        for prefix, target in self.NATIVE_OWNERS.items():
            if action.startswith(prefix):
                owner = target
                break

        def screen(text: str, rows: list) -> None:
            self._show(chat_id, text, rows + [[("⬅️ Назад", owner)]],
                       message_id)

        if action == "price" or action.startswith(("price_", "demp")):
            self._callback_demping(action, chat_id, message_id, user_id)
        elif action == "support" or action.startswith("support_"):
            self._callback_support(action, chat_id, message_id, user_id)
        elif action == "confirm":
            cfg = native.settings("confirm_reminder")
            screen(
                "⏰ <b>Напоминание подтвердить заказ</b>\n\n"
                f"Состояние: {on(cfg.get('enabled'))}\n"
                f"Задержка после оплаты: {cfg.get('delay_hours')} ч\n"
                f"В очереди заказов: {len(native.state['confirm_queue'])}\n\n"
                "Если заказ к сроку не подтверждён, покупателю уйдёт "
                "напоминание со ссылкой на заказ (один раз). После "
                "подтверждения покупателем или поддержкой напоминание "
                "не отправляется.\n"
                + ("Перед отправкой ИИ проверяет чат: напоминание "
                   "уходит, только если чётко видно, что заказ "
                   "выполнен. Если открыта проблема или ты ждёшь "
                   "данные покупателя — не отправляет, пишет тебе и "
                   "проверяет ещё раз через 6 часов.\n"
                   if cfg.get("ai_check", True) else
                   "ИИ-проверка чата выключена: напоминание уходит "
                   "по сроку без чтения чата.\n")
                + "\n"
                f"<b>Текст:</b>\n<code>{_esc(cfg.get('template') or '')}</code>",
                [[(f"{'✅' if cfg.get('enabled') else '⬜'} Напоминание",
                   "nat:confirm_toggle"),
                  ("✏️ Текст", "nat:confirm_text")],
                 [("12 ч", "nat:confirm_delay:12"),
                  ("24 ч", "nat:confirm_delay:24"),
                  ("48 ч", "nat:confirm_delay:48"),
                  ("⏰ Своё время", "nat:confirm_delay_custom")],
                 [(f"{'✅' if cfg.get('ai_check', True) else '⬜'} "
                   "🤖 ИИ-проверка перед напоминанием",
                   "nat:confirm_ai_toggle")],
                 [(f"{'✅' if cfg.get('notify_admin') else '⬜'} "
                   "Уведомлять меня", "nat:confirm_notify")]])
        elif action == "confirm_toggle":
            native.toggle("confirm_reminder")
            self._callback_native("nat:confirm", chat_id, message_id, user_id)
        elif action == "confirm_notify":
            native.toggle("confirm_reminder", "notify_admin")
            self._callback_native("nat:confirm", chat_id, message_id, user_id)
        elif action == "confirm_ai_toggle":
            native.toggle("confirm_reminder", "ai_check")
            self._callback_native("nat:confirm", chat_id, message_id, user_id)
        elif action == "confirm_text":
            self._pending[user_id] = {
                "action": "native_text",
                "data": {"module": "confirm_reminder", "key": "template",
                         "back": "nat:confirm"}}
            self._screen(chat_id, "Текст напоминания подтвердить заказ. "
                                  "Переменные: $username, $order_id, "
                                  "$delay, $lot_name. /cancel — отмена.")
        elif action == "confirm_delay_custom":
            self._pending[user_id] = {
                "action": "native_hours",
                "data": {"module": "confirm_reminder",
                         "key": "delay_hours", "back": "nat:confirm"}}
            self._screen(chat_id, "⏰ Задержка напоминания подтвердить "
                                  "заказ после оплаты: «6 часов», "
                                  "«30 минут», «2 дня» (голое число — "
                                  "часы). Применяется без рестарта, "
                                  "для уже оплаченных заказов срок "
                                  "пересчитается. /cancel — отмена.",
                         [[("⬅️ Отмена", "nat:confirm")]])
        elif action.startswith("confirm_delay:"):
            native.set_setting("confirm_reminder", "delay_hours",
                               float(action.rsplit(":", 1)[1]))
            self._callback_native("nat:confirm", chat_id, message_id, user_id)
        elif action == "review":
            cfg = native.settings("review_reminder")
            screen(
                "⭐ <b>Повторные напоминания об отзыве</b>\n\n"
                f"Состояние: {on(cfg.get('enabled'))}\n"
                f"Повторов: {cfg.get('attempts')}, интервал "
                f"{cfg.get('interval_hours')} ч\n\n"
                "Первая просьба об отзыве — «После подтверждения заказа» "
                "в этом же разделе. Здесь только повторы, если отзыва "
                "так и нет.\n\n"
                f"<b>Текст:</b>\n<code>{_esc(cfg.get('template') or '')}</code>",
                [[(f"{'✅' if cfg.get('enabled') else '⬜'} Повторные "
                   "напоминания", "nat:review_toggle"),
                  ("✏️ Текст", "nat:review_text")],
                 [("1 повтор", "nat:review_attempts:1"),
                  ("2 повтора", "nat:review_attempts:2"),
                  ("3 повтора", "nat:review_attempts:3"),
                  ("✏️ Своё число", "nat:review_attempts_custom")],
                 [("Каждые 24 ч", "nat:review_interval:24"),
                  ("Каждые 48 ч", "nat:review_interval:48"),
                  ("Каждые 72 ч", "nat:review_interval:72"),
                  ("⏰ Своё время", "nat:review_interval_custom")]])
        elif action == "review_toggle":
            native.toggle("review_reminder")
            self._callback_native("nat:review", chat_id, message_id, user_id)
        elif action == "review_text":
            self._pending[user_id] = {
                "action": "native_text",
                "data": {"module": "review_reminder", "key": "template",
                         "back": "nat:review"}}
            self._screen(chat_id, "Текст повторного напоминания об отзыве. "
                                  "Переменные: $username, $order_id. "
                                  "/cancel — отмена.")
        elif action == "review_interval_custom":
            self._pending[user_id] = {
                "action": "native_hours",
                "data": {"module": "review_reminder",
                         "key": "interval_hours", "back": "nat:review"}}
            self._screen(chat_id, "⏰ Интервал повторных напоминаний об "
                                  "отзыве: «12 часов», «2 дня» (голое "
                                  "число — часы). /cancel — отмена.",
                         [[("⬅️ Отмена", "nat:review")]])
        elif action == "review_attempts_custom":
            self._pending[user_id] = {
                "action": "native_int",
                "data": {"module": "review_reminder", "key": "attempts",
                         "min": 0, "max": 20, "back": "nat:review"}}
            self._screen(chat_id, "Сколько повторных напоминаний об "
                                  "отзыве максимум (0–20)? "
                                  "/cancel — отмена.",
                         [[("⬅️ Отмена", "nat:review")]])
        elif action.startswith("review_interval:"):
            native.set_setting("review_reminder", "interval_hours",
                               float(action.rsplit(":", 1)[1]))
            self._callback_native("nat:review", chat_id, message_id, user_id)
        elif action.startswith("review_attempts:"):
            native.set_setting("review_reminder", "attempts",
                               int(action.rsplit(":", 1)[1]))
            self._callback_native("nat:review", chat_id, message_id, user_id)
        elif action == "refund":
            cfg = native.settings("auto_refund")
            screen(
                "♻️ <b>Авто-возврат и ЧС за отзыв</b>\n\n"
                f"Модуль: {on(cfg.get('enabled'))}\n"
                f"Возврат заказа из ЧС: {on(cfg.get('blacklist_refund'))}, "
                f"потолок суммы: {cfg.get('blacklist_max_amount') or 'не задан'}\n"
                f"ЧС за отзыв ≤ {cfg.get('add_blacklist_max_stars') or '—'}★\n\n"
                "⚠️ Возврат за плохой отзыв автоматически не делается — "
                "кнопка возврата есть в уведомлении об отзыве.\n\n"
                f"<b>Текст покупателю после авто-возврата:</b>\n"
                f"<code>{_esc(cfg.get('blacklist_message') or '')}</code>",
                [[(f"{'✅' if cfg.get('enabled') else '⬜'} Модуль",
                   "nat:refund_toggle"),
                  ("💰 Потолок суммы", "nat:refund_cap")],
                 [(f"{'✅' if cfg.get('blacklist_refund') else '⬜'} "
                   "Возврат заказа из ЧС", "nat:refund_bl_toggle"),
                  ("✏️ Текст покупателю", "nat:refund_text")],
                 [("ЧС за ≤3★", "nat:refund_stars:3"),
                  ("ЧС за ≤4★", "nat:refund_stars:4"),
                  ("ЧС за отзыв выкл", "nat:refund_stars:0"),
                  ("✏️ Свой порог", "nat:refund_stars_custom")]])
        elif action == "refund_toggle":
            native.toggle("auto_refund")
            self._callback_native("nat:refund", chat_id, message_id, user_id)
        elif action == "refund_cap":
            self._pending[user_id] = {
                "action": "native_number",
                "data": {"module": "auto_refund",
                         "key": "blacklist_max_amount",
                         "back": "nat:refund"}}
            self._screen(chat_id, "Потолок суммы авто-возврата заказа "
                                  "покупателя из ЧС (0 — авто-возврат не "
                                  "делается). /cancel — отмена.")
        elif action == "refund_text":
            self._pending[user_id] = {
                "action": "native_text",
                "data": {"module": "auto_refund",
                         "key": "blacklist_message", "back": "nat:refund"}}
            self._screen(chat_id, "Текст покупателю после авто-возврата "
                                  "заказа из ЧС. /cancel — отмена.")
        elif action == "refund_bl_toggle":
            native.toggle("auto_refund", "blacklist_refund")
            self._callback_native("nat:refund", chat_id, message_id, user_id)
        elif action == "refund_stars_custom":
            self._pending[user_id] = {
                "action": "native_int",
                "data": {"module": "auto_refund",
                         "key": "add_blacklist_max_stars",
                         "min": 0, "max": 5, "back": "nat:refund"}}
            self._screen(chat_id, "Порог звёзд отзыва для чёрного "
                                  "списка: 1–5 (0 — выключено). "
                                  "/cancel — отмена.",
                         [[("⬅️ Отмена", "nat:refund")]])
        elif action.startswith("refund_stars:"):
            native.set_setting("auto_refund", "add_blacklist_max_stars",
                               int(action.rsplit(":", 1)[1]))
            self._callback_native("nat:refund", chat_id, message_id, user_id)
        elif action == "price":
            cfg = native.settings("price_optimizer")
            rules = native.price_rules()
            screen(
                "📉 <b>Демпинг / оптимизатор цен</b>\n\n"
                f"Состояние: {on(cfg.get('enabled'))}\n"
                f"Режим: {'🔴 автоцены (цены меняются сами)' if cfg.get('mode') == 'auto' else 'только уведомления, цены не трогаются'}\n"
                f"Правил по лотам: {len(rules)}, интервал "
                f"{cfg.get('interval_minutes')} мин\n\n"
                "Правило лота: ключевые слова конкурентов, мин/макс цена, "
                "шаг подрезания, мин. рейтинг конкурента. Цена никогда не "
                "уходит ниже мин. цены правила.",
                [[(f"{'✅' if cfg.get('enabled') else '⬜'} Демпинг",
                   "nat:price_toggle"),
                  (f"{'✅' if cfg.get('notify_admin') else '⬜'} "
                   "Уведомлять меня", "nat:price_notify")],
                 [("Режим: уведомления", "nat:price_mode:notify"),
                  ("Режим: автоцены", "nat:price_mode:auto")],
                 [("Каждые 30 мин", "nat:price_interval:30"),
                  ("Каждые 60 мин", "nat:price_interval:60"),
                  ("Каждые 180 мин", "nat:price_interval:180")],
                 [("▶️ Цикл сейчас", "nat:price_run")]])
        elif action == "price_toggle":
            native.toggle("price_optimizer")
            self._callback_native("nat:price", chat_id, message_id, user_id)
        elif action == "price_notify":
            native.toggle("price_optimizer", "notify_admin")
            self._callback_native("nat:price", chat_id, message_id, user_id)
        elif action.startswith("price_interval:"):
            native.set_setting("price_optimizer", "interval_minutes",
                               int(action.rsplit(":", 1)[1]))
            self._callback_native("nat:price", chat_id, message_id, user_id)
        elif action.startswith("price_mode:"):
            native.set_setting("price_optimizer", "mode",
                               action.rsplit(":", 1)[1])
            self._callback_native("nat:price", chat_id, message_id, user_id)
        elif action == "price_run":
            self._note(chat_id, "📉 Цикл демпинга запущен в фоне.")
            threading.Thread(target=native.price_cycle, daemon=True).start()
            self._callback_native("nat:price", chat_id, message_id, user_id)
        elif action == "sras":
            cfg = native.settings("sras")
            screen(
                "⭐ <b>Ограничения рейтинга (SRAS)</b>\n\n"
                f"Уведомления об изменениях: {on(cfg.get('notify'))}\n\n"
                "Команда /sras_info показывает текущие ограничения.",
                [[("Уведомления вкл/выкл", "nat:sras_toggle")],
                 [("Показать сейчас", "nat:sras_show")]])
        elif action == "sras_toggle":
            native.toggle("sras", "notify")
            self._callback_native("nat:sras", chat_id, message_id, user_id)
        elif action in ("sras_show", "old", "stats"):
            self._show(chat_id, "⏳ Загружаю с FunPay…",
                       [[("⬅️ Назад", owner)]], message_id)

            def _work() -> None:
                if action == "sras_show":
                    text = native.sras_text()
                elif action == "old":
                    text = native.old_orders_text()
                else:
                    text = native.full_stats_text()
                self._show(chat_id, text,
                           [[("⬅️ Назад", owner)]], message_id)
            threading.Thread(target=_work, daemon=True).start()
        else:
            self.show_main_menu(chat_id, message_id)

    # --- документы и текстовый ввод новых разделов ------------------------------------------------------
    def _handle_document(self, message: Any) -> bool:
        """Обработка присланного документа. True — документ обработан."""
        user_id = message.from_user.id
        chat_id = message.chat.id
        pending = self._pending.get(user_id)
        if not pending:
            # Плагины файлом из панели не ставятся: Chat Sync и остальные
            # бывшие плагины — встроенные функции SpaceFunPay.
            filename = str(getattr(message.document, "file_name", "") or "")
            if filename.lower().endswith(".py"):
                self._screen(
                    chat_id,
                    "🧩 Плагины файлом больше не ставятся: синхронизация "
                    "чатов и остальные функции уже встроены в SpaceFunPay "
                    "и настраиваются в своих разделах панели.")
                return True
            self._screen(
                chat_id,
                "📄 Файл получил, но не знаю, что с ним делать. Сначала выберите "
                "действие в панели: товар файлом — в правиле автовыдачи, "
                "конфиг — в «Настройках».")
            return True
        action = pending.get("action")
        data = pending.get("data") or {}
        try:
            filename, content = self._download_document(message)
        except Exception as exc:  # noqa: BLE001
            self._screen(chat_id, f"❌ Не удалось скачать файл: {_esc(exc)}")
            return True
        self._pending.pop(user_id, None)
        if action == "upload_image":
            if not filename.lower().endswith(
                    (".png", ".jpg", ".jpeg", ".webp")):
                self._screen(chat_id, "❌ Фото должно быть PNG/JPG "
                                      "(файлом .png/.jpg/.jpeg).")
                return True
            try:
                image_id = self.engine.upload_image(
                    content, data.get("type", "chat"))
            except Exception as exc:  # noqa: BLE001
                self._screen(chat_id, f"❌ Загрузка не удалась: {_esc(exc)}")
                return True
            self._photo_uploaded(chat_id, image_id, data, content)
            return True
        if action == "goods_file":
            rules = self._delivery_rules()
            index = int(data.get("rule_index", -1))
            if not (0 <= index < len(rules)):
                self._screen(chat_id, "Правило уже удалено.")
                return True
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                self._screen(chat_id, "❌ Файл товара должен быть текстом UTF-8, одна строка = одна единица.")
                return True
            added = self._stock(rules[index]).add(text.splitlines())
            self._note(
                chat_id,
                f"✅ Из файла «{_esc(filename)}» добавлено единиц: {added}. "
                f"Теперь на складе «{_esc(rules[index].name)}»: "
                f"{self._stock(rules[index]).count()}.")
            self._show_delivery_rule(chat_id, index)
            return True
        if action == "plugin_install":
            # Старое ожидание ввода из прошлой версии: плагины не ставим.
            self.show_main_menu(chat_id)
            return True
        if action == "backup_restore":
            from .backup import restore_backup
            ok, message_text = restore_backup(self.base_dir, content)
            if ok:
                self.config.reload()
            self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message_text))
            self._show_settings(chat_id)
            return True
        if action == "config_import":
            try:
                incoming = json.loads(content.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._screen(chat_id, "❌ Файл не является JSON-конфигом.")
                return True
            ok, message_text = self.config.import_data(incoming)
            self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message_text))
            if ok:
                self._note(
                    chat_id,
                    "Если в импорте другой golden_key/прокси — бот переподключится сам.")
                threading.Thread(target=lambda: self._reconnect_and_report(chat_id),
                                 daemon=True).start()
            else:
                self._show_settings(chat_id)
            return True
        self._screen(chat_id, "📄 Этот файл сейчас не ожидался.")
        return True

    def _handle_pending_extra(self, message: Any, pending: dict[str, Any]) -> bool:
        """Текстовый ввод новых разделов. True — обработано."""
        action = pending.get("action")
        data = pending.get("data") or {}
        text = (message.text or "").strip()
        chat_id = message.chat.id
        user_id = message.from_user.id

        def done() -> None:
            self._pending.pop(user_id, None)


        if action in ("don_lot_search", "don_bind", "don_interval",
                      "don_threshold", "don_cookie"):
            native = getattr(self, "native", None)
            if native is None:
                done()
                return True
            if action == "don_cookie":
                # Кука — секрет: сообщение сразу удаляем из чата.
                try:
                    self.bot.delete_message(chat_id, message.message_id)
                except Exception:  # noqa: BLE001
                    pass
                if not native.donatov.set_session(text):
                    self._screen(chat_id, "Не распознал куку. Пришли "
                                          "значение куки <code>donat</code> "
                                          "или всю строку "
                                          "<code>donat=...</code>. "
                                          "Ещё раз или /cancel.")
                    return True
                done()
                self._note(chat_id, "🔑 Кука сохранена, проверяю сессию…")

                def _verify() -> None:
                    ok = native.donatov.check_session()
                    self._note(
                        chat_id,
                        "👤 Donatov: аккаунт подключён ✅ Корзина по "
                        "заказу FunPay будет собираться сама, оплачиваешь "
                        "ты." if ok else
                        "👤 Donatov: кука не подошла ❌ Сессия не жива — "
                        "возьми свежую куку donat из браузера, где ты "
                        "вошёл, и подключи ещё раз.")
                    if self._on_panel_screen(chat_id, "menu:donatov",
                                             "don:"):
                        self._show_donatov(chat_id)
                threading.Thread(target=_verify, daemon=True).start()
                self._show_donatov(chat_id)
                return True
            if action == "don_lot_search":
                results = self.engine.lots_cache.search_lots(text)
                if not results:
                    self._screen(chat_id, "Ничего не нашлось в кэше лотов. "
                                          "Ещё раз или /cancel.")
                    return True
                done()
                rows = []
                for lot in results[:8]:
                    where = " → ".join(
                        x for x in (lot.get("category_name"),
                                    lot.get("subcategory_name")) if x)
                    rows.append([(
                        clip_label(f"{lot.get('title') or lot.get('id')}"
                                   + (f" · {where}" if where else ""), 60),
                        f"don:pick:{lot.get('id')}")])
                rows.append([("⬅️ Назад", "menu:donatov")])
                self._show(chat_id,
                           f"🏪 <b>Какой лот привязать к Donatov?</b>\n\n"
                           f"Найдено: {len(results)}", rows)
                return True
            if action == "don_bind":
                from .donatov import normalize_slug
                bits = text.split()
                slug = normalize_slug(bits[0]) if bits else ""
                nominal = None
                if len(bits) > 1:
                    try:
                        nominal = float(bits[1].replace(",", "."))
                    except ValueError:
                        nominal = None
                if not slug or nominal is None:
                    self._screen(chat_id, "Нужно: страница и номинал, "
                                          "например <code>telegram-stars "
                                          "50</code>. Ещё раз или /cancel.")
                    return True
                lot_id = str(data.get("lot_id") or "")
                cached = self.engine.lots_cache.get_lot(lot_id) or {}
                # Правило демпинга нужно, чтобы было куда писать закуп:
                # нет — создаём из лота и шаблона, как массовое добавление.
                if lot_id not in native.price_rules():
                    from .native_modules import build_rule_from_lot
                    sub_id = cached.get("subcategory_id")
                    coef = (native.sbp_coefficient(int(sub_id))
                            if sub_id else None)
                    rule = build_rule_from_lot(
                        cached, native.settings("price_optimizer"), coef)
                    rules = native.price_rules()
                    rules[lot_id] = rule
                    native.save_price_rules(rules)
                native.donatov.bind(lot_id, slug, nominal=nominal,
                                    title=str(cached.get("title")
                                              or data.get("title") or ""))
                done()
                self._note(chat_id, "✅ Привязано. Проверяю цену…")

                def _first_check() -> None:
                    stats = native.check_donatov()
                    self._note(chat_id,
                               f"🏪 Donatov: проверено {stats['checked']}, "
                               f"закупов обновлено {stats['changed']}, "
                               f"ошибок {stats['errors']}.")
                    if self._on_panel_screen(chat_id, "menu:donatov",
                                             "don:"):
                        self._show_donatov(chat_id)
                threading.Thread(target=_first_check, daemon=True).start()
                self._show_donatov(chat_id)
                return True
            if action == "don_interval":
                spec = parse_schedule_input(text)
                if not spec or spec.get("mode") != "interval":
                    self._screen(chat_id, "Не понял интервал. Например "
                                          "«каждый час». /cancel — отмена.")
                    return True
                self._scheduler().set_spec("donatov", spec)
                done()
                self._note(chat_id, "⏱ Проверка Donatov: "
                                    + format_spec(
                                        self._scheduler().get_spec(
                                            "donatov")))
                self._show_donatov(chat_id)
                return True
            if action == "don_threshold":
                try:
                    value = float(text.replace(",", ".").replace("₽", "")
                                  .strip())
                    if value < 0:
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Нужна сумма от 0, например 1. "
                                          "Ещё раз или /cancel.")
                    return True
                native.set_setting("donatov", "threshold", round(value, 2))
                done()
                self._note(chat_id, f"🎚 Порог изменения Donatov: {value:g} ₽")
                self._show_donatov(chat_id)
                return True

        if action == "seller_command_name":
            command = self.config.normalize_seller_command(text)
            if not command or " " in command or len(command) < 2:
                self._screen(chat_id, "Команда должна быть одним словом со "
                                      "слэшем, например /готово. Ещё раз "
                                      "или /cancel.")
                return True
            if command in self.config.seller_command_map() or any(
                    i["command"] == command
                    for i in self.config.seller_command_items()):
                self._screen(chat_id, f"Команда {command} уже есть — "
                                      "измените её текст в списке команд. "
                                      "/cancel — отмена.")
                return True
            pending["action"] = "seller_command_text"
            pending["data"] = {"command": command, "new": True}
            self._screen(chat_id, f"Текст команды <b>{_esc(command)}</b> "
                                  "покупателю. Переменные: $username, "
                                  "$chat_id, $seller. /cancel — отмена.")
            return True
        if action == "seller_command_text":
            command = str(data.get("command") or "")
            if not command or not (message.text or "").strip():
                self._screen(chat_id, "Пустой текст. Пришлите текст команды "
                                      "или /cancel.")
                return True
            existing = {i["command"]: i
                        for i in self.config.seller_command_items()}
            enabled = existing.get(command, {}).get("enabled", True)
            self.config.set_seller_command(command, message.text, enabled)
            done()
            self._note(chat_id, f"✅ Команда {_esc(command)} сохранена.")
            items = self.config.seller_command_items()
            index = next((i for i, item in enumerate(items)
                          if item["command"] == command), 0)
            self._show_seller_command(chat_id, index)
            return True
        if action in ("demp_interval", "demp_rule_field", "demp_add_manual",
                      "demp_tpl_field", "demp_min_profit",
                      "demp_cashback_fee"):
            native = getattr(self, "native", None)
            if native is None:
                done()
                return True
            if action == "demp_min_profit":
                try:
                    value = float(text.replace(",", ".").replace("₽", "")
                                  .strip())
                    if value < 0:
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Нужна сумма от 0, например "
                                          "50. Ещё раз или /cancel.")
                    return True
                native.set_setting("price_optimizer", "min_profit",
                                   round(value, 2))
                done()
                self._note(chat_id, f"💵 Мин. прибыль: {value:g} ₽"
                                    + (" (выключена)." if not value
                                       else ", пол пересчитан."))
                self._show_demping(chat_id)
                return True
            if action == "demp_cashback_fee":
                try:
                    value = float(text.replace(",", ".").replace("%", "")
                                  .strip())
                    if value < 0 or value > 100:
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Нужен процент от 0 до 100, "
                                          "например 3. Ещё раз или "
                                          "/cancel.")
                    return True
                native.set_setting("price_optimizer",
                                   "withdraw_fee_percent", round(value, 2))
                done()
                self._note(chat_id, f"🏦 Комиссия на вывод: {value:g}%.")
                self._show_demp_cashback(chat_id)
                return True
            if action == "demp_tpl_field":
                field = str(data.get("field") or "")
                try:
                    value = float(text.replace(",", ".").replace("%", "")
                                  .strip())
                    if value < 0 or (field == "tpl_min_percent"
                                     and value > 90):
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Нужно число"
                                          + (" от 0 до 90." if field ==
                                             "tpl_min_percent" else ".")
                                          + " Ещё раз или /cancel.")
                    return True
                native.set_setting("price_optimizer", field, value)
                done()
                self._note(chat_id, "🧩 Шаблон обновлён.")
                self._show_demp_template(chat_id)
                return True
            if action == "demp_interval":
                raw = text.casefold().replace(",", ".")
                try:
                    if "сек" in raw:
                        minutes = float(re.search(r"[\d.]+", raw).group()) / 60
                    else:
                        minutes = float(re.search(r"[\d.]+", raw).group())
                except (ValueError, AttributeError):
                    self._screen(chat_id, "Нужно время, например 1, 2, 5 "
                                          "или «30 сек». Ещё раз или /cancel.")
                    return True
                if minutes < 0.5 or minutes > 1440:
                    self._screen(chat_id, "Интервал от 30 секунд до 1440 "
                                          "минут. Ещё раз или /cancel.")
                    return True
                native.set_setting("price_optimizer", "interval_minutes",
                                   minutes)
                self._scheduler().set_interval_mode("demping")
                done()
                self._note(chat_id, f"⏱ Интервал проверки цен: "
                                    f"{minutes:g} мин.")
                self._show_demping(chat_id)
                return True
            if action == "demp_add_manual":
                if not text.isdigit():
                    self._screen(chat_id, "Offer id — число. Ещё раз "
                                          "или /cancel.")
                    return True
                cached = {}
                try:
                    cached = self.engine.lots_cache.get_lot(text) or {}
                except Exception:  # noqa: BLE001
                    cached = {}
                if cached:
                    native.mass_add_rules([cached])
                    done()
                    self._note(chat_id, "⚡ Лот добавлен, всё заполнено "
                                        "автоматически.")
                    self._show_demp_rule(chat_id, text)
                    return True
                native.mass_add_rules([{"id": text}])
                pending["action"] = "demp_rule_field"
                pending["data"] = {"lot_id": text, "field": "triggers"}
                self._screen(
                    chat_id,
                    f"🔍 Лота #{_esc(text)} нет в кэше, название "
                    "неизвестно. Пришли ключевые слова через «|». "
                    "/cancel — настроить позже в правиле.")
                return True
            lot_id = str(data.get("lot_id") or "")
            field = str(data.get("field") or "")
            if field == "triggers":
                if not text:
                    self._screen(chat_id, "Пустые ключевые слова. Ещё раз "
                                          "или /cancel.")
                    return True
                native.update_price_rule(lot_id, triggers=message.text.strip())
            elif field == "offer_id":
                if not text.isdigit():
                    self._screen(chat_id, "Offer id — число. Ещё раз "
                                          "или /cancel.")
                    return True
                rules = native.price_rules()
                rule = rules.pop(lot_id, None)
                if rule is None:
                    done()
                    self._show_demping(chat_id)
                    return True
                cached = {}
                try:
                    cached = self.engine.lots_cache.get_lot(text) or {}
                except Exception:  # noqa: BLE001
                    cached = {}
                rule["subcategory_id"] = cached.get("subcategory_id")
                if cached.get("title"):
                    rule["title"] = cached["title"]
                rules[text] = rule
                native.save_price_rules(rules)
                lot_id = text
            else:
                try:
                    value = float(text.replace(",", ".").replace("₽", "")
                                  .strip())
                    if value < 0:
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Нужно число не меньше нуля. "
                                          "Ещё раз или /cancel.")
                    return True
                if field == "min_price":
                    # Maxim указывает просто цену, пол по СБП — на боте.
                    native.set_rule_min_base_price(lot_id, value)
                else:
                    if field == "purchase_price" and value > 0 \
                            and lot_id not in native.price_rules():
                        # Закуп с экрана лота без правила (1.9.39):
                        # правило не создаём молча — сначала экран
                        # подтверждения с ключевыми словами, иначе
                        # автоподсказка из названия вроде «любой
                        # донат за 1 руб» зацепит чужие лоты.
                        from .native_modules import suggest_triggers
                        cached = {}
                        try:
                            cached = self.engine.lots_cache.get_lot(
                                lot_id) or {}
                        except Exception:  # noqa: BLE001
                            cached = {}
                        triggers, _reliable = suggest_triggers(
                            str(cached.get("title") or ""),
                            str(cached.get("subcategory_name") or ""))
                        self._pending[user_id] = {
                            "action": "demp_create_confirm",
                            "data": {"lot_id": lot_id,
                                     "purchase_price": value,
                                     "triggers": triggers,
                                     "manual": False}}
                        self._show_demp_create_confirm(chat_id, user_id)
                        return True
                    if not (field == "purchase_price" and not value
                            and lot_id not in native.price_rules()):
                        native.update_price_rule(lot_id, **{field: value})
            done()
            self._note(chat_id, "✅ Сохранено.")
            if data.get("return") == "lot":
                self._show_lot(chat_id, lot_id)
            else:
                self._show_demp_rule(chat_id, lot_id)
            return True
        if action == "demp_create_keys":
            alternatives = [a.strip() for a in text.split("|")
                            if a.strip()]
            if not alternatives:
                self._screen(chat_id, "Пустые ключевые слова. Пришли "
                                      "слова через «|», например "
                                      "<code>300 gold | 300 золота"
                                      "</code>. Ещё раз или /cancel.")
                return True
            self._pending[user_id] = {
                "action": "demp_create_confirm",
                "data": dict(data, triggers=text, manual=True)}
            self._show_demp_create_confirm(chat_id, user_id)
            return True
        if action == "del_photo_number":
            match = re.fullmatch(r"(?:\$?photo=?)?(\d+)",
                                 text.casefold().replace(" ", ""))
            index = int(data.get("rule_index", -1))
            rules = self._delivery_rules()
            if not match or not (0 <= index < len(rules)):
                self._screen(chat_id, "Нужен номер фото: "
                                      "photo1234567890 или просто "
                                      "число. Ещё раз или /cancel.")
                return True
            rules[index].photo_id = int(match.group(1))
            self._save_delivery_rules(rules)
            done()
            self._note(chat_id, f"📷 К правилу привязано "
                                f"photo{match.group(1)}.")
            self._show_rule_photo(chat_id, index)
            return True
        if action == "schedule_input":
            key = str(data.get("key") or "")
            spec = parse_schedule_input(text)
            if spec is None or key not in SCHEDULE_ACTIONS:
                self._screen(chat_id, "Не понял расписание. Примеры: "
                                      "«каждые 12 часов», «каждые 5 "
                                      "минут», «23:59». Ещё раз или "
                                      "/cancel.")
                return True
            try:
                saved = self._scheduler().set_spec(key, spec)
            except ValueError as exc:
                self._screen(chat_id, f"❌ {_esc(exc)}. Ещё раз или "
                                      "/cancel.")
                return True
            done()
            self._note(chat_id, f"⏰ {SCHEDULE_ACTIONS[key]['title']}: "
                                f"{format_spec(saved)}.")
            self._show_time_action(chat_id, key)
            return True
        if action == "demp_sbp_interval":
            native = getattr(self, "native", None)
            spec = parse_schedule_input(text)
            seconds = None
            if spec and spec.get("mode") == "interval":
                seconds = float(spec["seconds"])
            elif text.replace(",", ".").replace(".", "", 1).isdigit():
                seconds = float(text.replace(",", ".")) * 60
            if native is None or not seconds or seconds < 300 \
                    or seconds > 7 * 86400:
                self._screen(chat_id, "Нужно время от 5 минут до "
                                      "7 дней: «15 минут», «1 час», "
                                      "«каждые 2 часа». Ещё раз или "
                                      "/cancel.")
                return True
            native.set_setting("price_optimizer", "sbp_interval_minutes",
                               seconds / 60)
            self._scheduler().set_interval_mode("sbp_rates")
            done()
            self._note(chat_id, "📊 Интервал проверки ставок СБП: "
                                f"{format_spec({'mode': 'interval', 'seconds': seconds})}.")
            self._show_demping(chat_id)
            return True
        if action in ("native_hours", "native_int", "order_delay"):
            native = getattr(self, "native", None)
            back = str(data.get("back") or "menu:orders")
            if action == "native_int":
                try:
                    value = int(text)
                    if not int(data.get("min") or 0) <= value \
                            <= int(data.get("max") or 999):
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Нужно целое число от "
                                          f"{data.get('min')} до "
                                          f"{data.get('max')}. Ещё раз "
                                          "или /cancel.")
                    return True
                if native is not None:
                    native.set_setting(str(data.get("module")),
                                       str(data.get("key")), value)
            else:
                spec = parse_schedule_input(text)
                seconds = None
                if spec and spec.get("mode") == "interval":
                    seconds = float(spec["seconds"])
                elif text.replace(",", ".").replace(".", "", 1).isdigit():
                    # Голое число: для задержек заказов — минуты,
                    # для напоминаний — часы.
                    factor = 60 if action == "order_delay" else 3600
                    seconds = float(text.replace(",", ".")) * factor
                if text.casefold() in ("0", "сразу", "нет") \
                        and action == "order_delay":
                    seconds = 0.0
                if seconds is None or seconds < 0 or seconds > 30 * 86400:
                    self._screen(chat_id, "Нужно время: «30 минут», "
                                          "«6 часов», «2 дня»"
                                          + (" или «сразу»."
                                             if action == "order_delay"
                                             else ".")
                                          + " Ещё раз или /cancel.")
                    return True
                if action == "order_delay":
                    self.config.section("order_messages")[
                        str(data.get("key"))] = seconds / 60
                    self.config.save()
                elif native is not None:
                    native.set_setting(str(data.get("module")),
                                       str(data.get("key")),
                                       seconds / 3600)
            done()
            self._note(chat_id, "✅ Сохранено, применяется без рестарта.")
            if back.startswith("ord:"):
                self._callback_orders(back, chat_id, None, user_id)
            else:
                self._callback_native(back, chat_id, None, user_id)
            return True
        if action in ("native_text", "native_number"):
            native = getattr(self, "native", None)
            if native is None:
                done()
                return True
            if action == "native_number":
                try:
                    value = float(text.replace(",", "."))
                    if value < 0:
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Нужно число не меньше нуля. "
                                          "Ещё раз или /cancel.")
                    return True
                native.set_setting(str(data.get("module")),
                                   str(data.get("key")), value)
            else:
                if not (message.text or "").strip():
                    self._screen(chat_id, "Пустой текст. Ещё раз или /cancel.")
                    return True
                native.set_setting(str(data.get("module")),
                                   str(data.get("key")), message.text)
            done()
            self._note(chat_id, "✅ Сохранено.")
            self._callback_native(str(data.get("back") or "nat:confirm"),
                                  chat_id, None, user_id)
            return True
        if action == "set_watermark":
            self.config.data["watermark"] = "" if text.casefold() in (
                "выкл", "нет", "-", "off") else (message.text or "").strip()
            self.config.save()
            done()
            self._note(chat_id, "✅ Подпись сохранена.")
            self._show_settings(chat_id)
            return True
        if action == "set_greet_cooldown":
            try:
                days = float(text.replace(",", "."))
                if days < 0:
                    raise ValueError
            except ValueError:
                self._screen(chat_id, "Нужно число дней, например 1. "
                                      "Ещё раз или /cancel.")
                return True
            self.config.section("greeting")["cooldown_days"] = days
            self.config.save()
            done()
            self._note(chat_id, "✅ Кулдаун приветствия сохранён.")
            self._show_greeting(chat_id)
            return True
        if action == "set_review_text":
            star = str(data.get("star") or "")
            entry = self.config.data.setdefault("review_reply", {}) \
                .setdefault(star, {"enabled": False, "text": ""})
            entry["text"] = message.text or ""
            self.config.save()
            done()
            self._note(chat_id, "✅ Текст ответа на отзыв сохранён.")
            self._callback_settings(f"set:review_star:{star}", chat_id,
                                    None, user_id)
            return True
        if action == "proxy_add":
            if not text.startswith(("http://", "https://", "socks5://",
                                    "socks5h://")):
                self._screen(chat_id, "Не похоже на прокси. Формат: "
                                      "http://хост:порт или "
                                      "socks5://хост:порт. /cancel — отмена.")
                return True
            proxies = [str(x) for x in self.config.data.get("proxies") or []]
            if text not in proxies:
                proxies.append(text)
                self.config.data["proxies"] = proxies
                self.config.save()
            done()
            self._note(chat_id, "✅ Прокси добавлен.")
            self._show_proxies(chat_id)
            return True
        if action == "set_template_event":
            name = str(data.get("name") or "")
            if name not in TEMPLATE_TITLES:
                done()
                return True
            new_text = "" if text == "-" else message.text
            self.config.set_template(name, new_text)
            done()
            preview = templates.render(new_text, {
                "username": "Покупатель", "order_id": "ABC123",
                "lot_name": "Пример лота", "goods": "TEST-KEY-0000",
                "price": "199", "amount": 1, "rating": 5,
                "review_text": "Всё супер!", "seller": self.engine.username,
            })
            self._note(
                chat_id,
                f"✅ Шаблон сохранён. Пример:\n\n{_esc(preview)}"
                if new_text.strip() else
                "✅ Шаблон пустой — сообщение не будет отправляться.")
            self._open_owner_screen(self._template_owner(name), chat_id,
                                    user_id)
            return True
        if action == "sync_add_bot":
            sync = getattr(self, "chat_sync", None)
            if sync is None:
                done()
                return True
            def _add() -> None:
                ok, text = sync.add_bot(message.text or "")
                self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(text))
                self._show_chat_sync(chat_id)
            done()
            threading.Thread(target=_add, daemon=True).start()
            self._note(chat_id, "🔎 Проверяю бота по токену…")
            self._show_chat_sync(chat_id)
            return True
        if action == "add_admin":
            if not text.isdigit():
                self._screen(chat_id, "ID должен быть числом. Попробуйте ещё раз или /cancel.")
                return True
            ok, message_text = self.config.add_admin(int(text))
            done()
            self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message_text))
            self._show_users(chat_id, user_id=user_id)
            return True
        if action == "blacklist_add":
            ok, message_text = self.config.blacklist_add(text)
            done()
            self._note(chat_id, ("✅ " if ok else "❌ ") + _esc(message_text))
            self._show_blacklist(chat_id)
            return True
        if action in ("set_req_delay", "set_delivery_delay", "set_low_stock",
                      "set_cooldown"):
            try:
                value = int(text)
                if value < 0 or (action == "set_req_delay" and value < 1):
                    raise ValueError
            except ValueError:
                self._screen(chat_id, "Нужно целое число секунд/единиц. Попробуйте ещё раз или /cancel.")
                return True
            if action == "set_req_delay":
                self.config.section("funpay")["requests_delay"] = value
                note = "Применится после переподключения к FunPay."
            elif action == "set_delivery_delay":
                self.config.section("delivery")["delay_seconds"] = value
                note = "Применяется сразу."
            elif action == "set_low_stock":
                self.config.section("delivery")["low_stock_threshold"] = value
                note = "Применяется сразу."
            else:
                self.config.section("auto_response")["cooldown_seconds"] = value
                note = "Применяется сразу."
            self.config.save()
            done()
            self._note(chat_id, f"✅ Сохранено. {note}")
            if action == "set_req_delay":
                self._show_funpay(chat_id)
            elif action == "set_cooldown":
                self._show_answer_rules(chat_id)
            else:
                self._show_delivery(chat_id)
            return True
        if action == "set_seller_commands":
            if not text:
                self._screen(chat_id, "Пустая команда. Попробуйте ещё раз или /cancel.")
                return True
            items = {i["command"]: i
                     for i in self.config.seller_command_items()}
            wanted = [self.config.normalize_seller_command(part)
                      for part in text.replace(";", ",").split(",")
                      if part.strip()]
            new_items = []
            for command in wanted:
                item = items.get(command) or {
                    "command": command,
                    "text": self.config.template("order_done"),
                    "enabled": True}
                item = dict(item, enabled=True)
                new_items.append(item)
            self.config.save_seller_command_items(new_items)
            done()
            self._note(
                chat_id,
                "✅ Команды сохранены: "
                + _esc(", ".join(self.config.seller_done_commands())))
            self._show_seller_commands(chat_id)
            return True
        if action == "set_tgproxy":
            if text.casefold() in ("выкл", "нет", "-", "off"):
                self.config.section("telegram")["proxy"] = None
            elif text.startswith(("http://", "https://", "socks5://", "socks5h://")):
                self.config.section("telegram")["proxy"] = text
            else:
                self._screen(
                    chat_id,
                    "Не похоже на прокси. Формат: http://хост:порт или "
                    "socks5://хост:порт, либо слово «выкл».")
                return True
            self.config.save()
            done()
            self._note(
                chat_id,
                "✅ Прокси Telegram сохранён. Применится после перезапуска бота: "
                "/menu → Настройки и система → Перезапустить.")
            self._show_settings(chat_id)
            return True
        if action in ("lot_price", "lot_amount", "lot_edit"):
            # Ввод нового значения поля лота -> экран подтверждения было→станет.
            field = {"lot_price": "price", "lot_amount": "amount"}.get(
                action, str(data.get("field") or ""))
            lot_id = str(data.get("lot_id") or "")
            label = LOT_FIELD_LABELS.get(field, field)
            raw = message.text or ""
            value: Any = raw.strip()
            if field == "price":
                try:
                    value = float(value.replace(",", ".").replace(" ", ""))
                    if value <= 0:
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Цена должна быть числом больше нуля, "
                                          "например 199 или 199.50. Ещё раз или /cancel.")
                    return True
            elif field == "amount":
                try:
                    value = int(value)
                    if value < 0:
                        raise ValueError
                except ValueError:
                    self._screen(chat_id, "Количество должно быть целым числом "
                                          "не меньше нуля. Ещё раз или /cancel.")
                    return True
            elif field in ("description_ru", "payment_msg_ru"):
                value = "" if value == "-" else raw.strip()
            elif not value:
                self._screen(chat_id, "Пустое значение. Пришлите текст или /cancel.")
                return True
            old = data.get("old")
            self._pending[user_id] = {
                "action": "lot_edit_confirm",
                "data": {"lot_id": lot_id, "field": field, "value": value}}
            self._panel_screen[chat_id] = f"lot:editask:{lot_id}:{field}"
            self._show(
                chat_id,
                f"✏️ <b>{_esc(label)}</b>\n\n"
                f"Было: <code>{_esc(_short_value(old))}</code>\n"
                f"Станет: <code>{_esc(_short_value(value))}</code>\n\n"
                "Сохранить на FunPay?",
                [[("✅ Сохранить", f"lot:editdo:{lot_id}:{field}")],
                 [("⬅️ Отмена", f"lot:info:{lot_id}")]])
            return True
        if action == "lot_search":
            done()
            self._show_lot_search(chat_id, text, page=0)
            return True
        if action == "lot_pct":
            try:
                percent = float(text.replace(",", ".").replace("%", "")
                                .replace(" ", ""))
                if percent == 0 or percent <= -100 or percent > 1000:
                    raise ValueError
            except ValueError:
                self._screen(chat_id, "Нужен процент от -99 до 1000, не ноль. "
                                      "Например: 10 или -15. Ещё раз или /cancel.")
                return True
            done()
            self._lot_pct[chat_id] = percent
            if data.get("scope") == "sel":
                self._show_selection_confirm(chat_id, "pct", percent)
            else:
                self._show_pct_confirm(chat_id, str(data.get("scope") or ""),
                                       str(data.get("id") or ""), percent)
            return True
        return False

    # --- мультивыбор игр и лотов (1.9.37) ---------------------------------------
    def _selection(self, chat_id: int) -> dict | None:
        state = getattr(self, "_lot_selection", {}).get(chat_id)
        return state if isinstance(state, dict) else None

    def _selection_counts(self, chat_id: int) -> tuple[int, int]:
        """(игр выбрано целиком, лотов выбрано) — честно по лотам."""
        state = self._selection(chat_id)
        if not state:
            return 0, 0
        chosen = state["lots"]
        by_game: dict[str, list[str]] = {}
        for lot in self.engine.cached_lots():
            by_game.setdefault(str(lot.get("category_id")), []).append(
                str(lot.get("id")))
        games = sum(1 for ids in by_game.values()
                    if ids and all(i in chosen for i in ids))
        return games, len(chosen)

    def _selection_rows(self, chat_id: int) -> list:
        games, lots = self._selection_counts(chat_id)
        return [
            [(f"☑️ Выбрано: игр {games}, лотов {lots}", "lot:noop")],
            [("✅ Готово — действия", "lot:sel:done"),
             ("🧹 Сбросить", "lot:sel:clear")],
            [("✖️ Отмена выбора", "lot:sel:cancel")],
        ]

    def _selection_lots(self, chat_id: int) -> list[dict]:
        state = self._selection(chat_id)
        if not state:
            return []
        chosen = state["lots"]
        return [lot for lot in self.engine.cached_lots()
                if str(lot.get("id")) in chosen]

    def _game_fully_selected(self, chat_id: int, category_id: object) -> bool:
        state = self._selection(chat_id)
        if not state:
            return False
        ids = [str(lot.get("id")) for lot in
               self.engine.lots_cache.lots_of_game(str(category_id))]
        return bool(ids) and all(i in state["lots"] for i in ids)

    def _toggle_selection_lots(self, chat_id: int, lot_ids) -> None:
        state = self._selection(chat_id)
        if not state:
            return
        ids = {str(i) for i in lot_ids}
        if ids and ids <= state["lots"]:
            state["lots"] -= ids
        else:
            state["lots"] |= ids

    # --- мои лоты: игры -> лоты (🟢 активен / 🔴 деактивирован) -------------------
    def _lots_speed_label(self) -> str:
        speed = self.engine.lots_scan_speed()
        return "🚀 Быстрый" if speed == "fast" else "🐢 Обычный"

    def _lots_scan_text(self) -> str:
        status = self.engine.lots_scan_status()
        state = status.get("state")
        speed_line = (f"Скорость скана: <b>{self._lots_speed_label()}</b> "
                      "(кнопка ниже переключает; применяется к следующему "
                      "скану).\n")
        if status.get("running") or state == "running":
            eta = format_eta(status.get("eta_seconds"))
            return (
                f"🔎 <b>Идёт скан всех игр:</b> проверено подкатегорий "
                f"{status.get('checked', 0)} из {status.get('total_subcategories', '?')}, "
                f"лотов найдено {status.get('cached_lots', 0)}"
                + (f", осталось примерно {eta}" if eta else "") + ".\n"
                + (f"Сейчас: {_esc(status.get('current'))}\n"
                   if status.get("current") else "")
                + (f"{_esc(status.get('message'))}\n"
                   if status.get("message") else "")
                + speed_line
                + "Темп адаптивный: пауза между запросами сама уменьшается "
                  "на успехах и растёт при 429 от FunPay (тогда скан сам "
                  "замедляется и продолжает с того же места). Игры из "
                  "продаж проверяются первыми и появляются в списке по "
                  "ходу; валютные разделы без обычных лотов пропускаются"
                + (f" (пропущено {status['skipped_subcategories']})"
                   if status.get("skipped_subcategories") else "")
                + ".")
        if state == "done":
            return (f"✅ Скан всех игр завершён: проверено подкатегорий "
                    f"{status.get('checked_total', 0)}, лотов {status.get('cached_lots', 0)}.\n"
                    + speed_line.rstrip())
        if state == "stopped":
            return (f"⏸ Скан остановлен: проверено подкатегорий "
                    f"{status.get('checked_total', 0)}, лотов найдено "
                    f"{status.get('cached_lots', 0)}. Кнопка ниже продолжит "
                    f"с непроверенных игр.\n" + speed_line.rstrip())
        return ("Лоты берутся из кэша скана: видны и активные 🟢, и "
                "деактивированные 🔴 (в профиле FunPay деактивированных нет).\n"
                + speed_line.rstrip())

    def _show_lots(self, chat_id: int, message_id: int | None = None,
                   page: int = 0) -> None:
        """🏷 Мои лоты и демпинг: объединённый раздел (1.9.36).

        Сверху общие настройки демпинга, ниже игры (дальше игра →
        раздел → лоты, на экране лота — блок демпинга целиком).
        Отдельного раздела «📉 Демпинг цен» больше нет.
        """
        self._panel_screen[chat_id] = "menu:lots"
        selecting = self._selection(chat_id) is not None
        demp_text, demp_rows = ("", [])
        native = getattr(self, "native", None)
        if native is not None and not selecting:
            try:
                demp_text, demp_rows = self._demping_home_block()
            except Exception:  # noqa: BLE001
                logger.exception("Блок демпинга не собрался")
        if not self.engine.running and not self.engine.cached_games():
            self._show(
                chat_id,
                "🏷 <b>Мои лоты и демпинг</b>\n\n"
                + (demp_text + "\n\n" if demp_text else "")
                + "FunPay не подключён: /menu → 🔑 FunPay.",
                demp_rows + [self._back_row()], message_id)
            return
        games = self.engine.cached_games()
        status = self.engine.lots_scan_status()
        # Первый вход без кэша: сразу запускаем фоновый скан сами.
        if not games and self.engine.running and not status.get("running") \
                and status.get("state") in (None, "idle"):
            self._start_lots_scan_ui(chat_id)
            games = self.engine.cached_games()
            status = self.engine.lots_scan_status()
        page_items, page, total = paginate(games, page)
        self._lots_page[chat_id] = page
        # Счётчик правил демпинга по играм из кэша лотов.
        rules_by_game: dict[str, int] = {}
        orphan_rules = 0
        if native is not None:
            try:
                rules = native.price_rules()
                cached_ids = {}
                for lot in self.engine.cached_lots():
                    cached_ids[str(lot.get("id"))] = lot
                for lot_id in rules:
                    lot = cached_ids.get(str(lot_id))
                    if lot is None:
                        orphan_rules += 1
                    else:
                        key = str(lot.get("category_id"))
                        rules_by_game[key] = rules_by_game.get(key, 0) + 1
            except Exception:  # noqa: BLE001
                rules_by_game, orphan_rules = {}, 0
        rows = list(demp_rows)
        if selecting:
            rows += self._selection_rows(chat_id)
            rows.append([("☑️ Выбрать все игры на странице",
                          f"lot:sel:allgames:{page}")])
        for game in page_items:
            cat = game["category_id"]
            demp_count = rules_by_game.get(str(cat), 0)
            mark = ""
            callback = f"lot:game:{cat if cat is not None else 'none'}:0"
            if selecting:
                mark = ("✅ " if self._game_fully_selected(chat_id, cat)
                        else "⬜ ")
                callback = (f"lot:sel:game:"
                            f"{cat if cat is not None else 'none'}:{page}")
            rows.append([(
                f"{mark}🎮 {clip_label(game['name'], 30)} ({game['total']}) "
                f"🟢{game['active']} 🔴{game['inactive']} · "
                f"разделов {game.get('sections', 1)}"
                + (f" · 📉{demp_count}" if demp_count else ""),
                callback)])
        if orphan_rules and not selecting:
            # Правила, чей лот не в кэше скана: не теряем их из виду.
            rows.append([(
                f"🎮 Без игры · правил демпинга: {orphan_rules}",
                "nat:demp_game:none:0")])
        nav = page_nav_row("lot:games", page, total)
        if nav:
            rows.append(nav)
        if selecting:
            rows.append(self._back_row())
            games_n, lots_n = self._selection_counts(chat_id)
            self._show(
                chat_id,
                "☑️ <b>Выбор игр и лотов</b>\n\n"
                f"Выбрано: игр {games_n}, лотов {lots_n}.\n"
                "Тап по игре выбирает все её лоты, повторный тап "
                "снимает. Отдельные лоты можно добрать внутри игры "
                "и раздела, выбор не потеряется.",
                rows, message_id)
            return
        if games:
            rows.append([("☑️ Выбрать игры и лоты",
                          f"lot:sel:on:home:{page}"),
                         ("🔍 Найти лот по названию", "lot:search")])
        if status.get("running"):
            rows.append([("⏹ Остановить скан", "lot:scan_stop"),
                         ("🔄 Обновить", "lot:refresh")])
        else:
            label = ("🔄 Продолжить скан всех игр"
                     if status.get("state") == "stopped"
                     else "🔄 Сканировать все игры")
            rows.append([(label, "lot:scan"),
                         ("🔄 Обновить", "lot:refresh")])
        other = ("🐢 Обычный скан" if self.engine.lots_scan_speed() == "fast"
                 else "🚀 Быстрый скан")
        rows.append([(f"Скорость: {self._lots_speed_label()} → {other}",
                      "lot:speed")])
        rows.append(self._back_row())
        text = ("🏷 <b>Мои лоты и демпинг</b>\n\n"
                + (demp_text + "\n\n" if demp_text else "")
                + self._lots_scan_text())
        if games:
            text += ("\n\nВыберите игру, внутри — разделы как на сайте "
                     "FunPay, на экране лота — его демпинг:")
        elif not status.get("running"):
            text += ("\n\nПока пусто. Нажмите «Сканировать все игры» — бот в "
                     "фоне обойдёт каталог и найдёт ваши лоты, включая "
                     "деактивированные.")
        self._show(chat_id, text, rows, message_id)

    # --- игра: разделы + действия игры -------------------------------------------
    def _game_stats(self, category_id: str) -> tuple[str, list, list]:
        lots = self.engine.lots_cache.lots_of_game(category_id)
        sections = self.engine.lots_cache.sections_of_game(category_id)
        name = (lots[0].get("category_name") if lots else "") or "Игра"
        return name, lots, sections

    def _show_game(self, chat_id: int, category_id: str, page: int = 0,
                   message_id: int | None = None) -> None:
        name, lots, sections = self._game_stats(category_id)
        if len(sections) == 1:
            # Один раздел — сразу в его лоты, без экрана выбора, как
            # в демпинге. «Назад» по стеку вернёт в список игр.
            sub = sections[0]["subcategory_id"]
            self._show_section(
                chat_id, "none" if sub is None else str(sub),
                page=0, message_id=message_id)
            return
        self._panel_screen[chat_id] = f"lot:game:{category_id}:{page}"
        page_items, page, total = paginate(sections, page)
        self._game_sections_page[(chat_id, category_id)] = page
        self._panel_screen[chat_id] = f"lot:game:{category_id}:{page}"
        selecting = self._selection(chat_id) is not None
        rows = []
        if selecting:
            rows += self._selection_rows(chat_id)
            full = self._game_fully_selected(chat_id, category_id)
            rows.append([(
                f"{'✅' if full else '⬜'} Вся игра целиком ({len(lots)} лотов)",
                f"lot:sel:gameall:{category_id}:{page}")])
        for section in page_items:
            sub = section["subcategory_id"]
            rows.append([(
                f"📂 {clip_label(section['name'], 36)} ({section['total']}) "
                f"🟢{section['active']} 🔴{section['inactive']}",
                f"lot:sec:{sub if sub is not None else 'none'}:0")])
        nav = page_nav_row(f"lot:gpage:{category_id}", page, total)
        if nav:
            rows.append(nav)
        active = sum(1 for lot in lots if lot.get("active"))
        if not selecting and lots:
            rows.append([("☑️ Выбрать игры и лоты",
                          f"lot:sel:on:game:{category_id}:{page}")])
        if category_id != "none":
            rows.append([("🔎 Пересканировать игру",
                          f"lot:scan_game:{category_id}"),
                         ("⬆️ Поднять лоты игры",
                          f"lot:raise_game:{category_id}")])
        if lots:
            rows.append([("🟢 Включить все лоты игры",
                          f"lot:bulk:g:{category_id}:on"),
                         ("🔴 Выключить все",
                          f"lot:bulk:g:{category_id}:off")])
            rows.append([("💰 Цены игры ±%", f"lot:pct:g:{category_id}"),
                         ("⚡ В демпинг всю игру",
                          f"nat:demp_mass:game:{category_id}")])
        rows.append([("🔄 Обновить", f"lot:grefresh:{category_id}:{page}"),
                     ("⬅️ К играм",
                      f"lot:games:{self._lots_page.get(chat_id, 0)}")])
        self._show(
            chat_id,
            f"🎮 <b>{_esc(name)}</b>\n"
            f"Лотов: {len(lots)} (🟢 {active} · 🔴 {len(lots) - active}), "
            f"разделов с лотами: {len(sections)}\n\n"
            "Выберите раздел (как на сайте FunPay: донат, аккаунты и т.д.):",
            rows, message_id)

    # --- раздел: лоты + действия раздела ------------------------------------------
    def _section_info(self, subcategory_id: str) -> tuple[str, str, str, list]:
        lots = self.engine.lots_cache.lots_of_section(subcategory_id)
        first = lots[0] if lots else {}
        section_name = first.get("subcategory_name") or "Раздел"
        game_name = first.get("category_name") or "Игра"
        category_id = first.get("category_id")
        return (game_name, section_name,
                "none" if category_id is None else str(category_id), lots)

    def _sorted_lots(self, chat_id: int, lots: list) -> list:
        sort = self._lots_sort.get(chat_id, "active")
        if sort == "price_asc":
            return sorted(lots, key=lambda e: (
                e.get("price") is None, e.get("price") or 0,
                str(e.get("title") or "")))
        if sort == "price_desc":
            return sorted(lots, key=lambda e: (
                e.get("price") is None, -(e.get("price") or 0),
                str(e.get("title") or "")))
        if sort == "title":
            return sorted(lots, key=lambda e: str(e.get("title") or "").casefold())
        return sorted(lots, key=lambda e: (
            not e.get("active"), str(e.get("title") or "")))

    def _lot_rule(self, lot_id: object) -> dict | None:
        native = getattr(self, "native", None)
        if native is None:
            return None
        try:
            rule = native.price_rules().get(str(lot_id))
        except Exception:  # noqa: BLE001
            return None
        return rule if isinstance(rule, dict) else None

    def _lot_button(self, lot: dict, chat_id: int | None = None,
                    toggle_callback: str | None = None) -> tuple[str, str]:
        mark = "🟢" if lot.get("active") else "🔴"
        state = self._selection(chat_id) if chat_id is not None else None
        if state is not None:
            mark = ("✅" if str(lot.get("id")) in state["lots"]
                    else "⬜") + mark
        title = clip_label(str(lot.get("title") or f"Лот {lot.get('id')}"), 34)
        price = lot.get("price")
        currency = lot.get("currency") or ""
        suffix = f" — {price:g} {currency}".rstrip() \
            if isinstance(price, (int, float)) else ""
        rule = self._lot_rule(lot.get("id"))
        if rule is None:
            suffix += " · без демпинга"
        else:
            purchase = float(rule.get("purchase_price") or 0)
            suffix += (f" · 📉 закуп {purchase:g} ₽" if purchase > 0
                       else " · 📉 без закупа")
        return (f"{mark} #{lot.get('id')} · {title}{suffix}",
                toggle_callback or f"lot:info:{lot.get('id')}")

    def _show_section(self, chat_id: int, subcategory_id: str, page: int = 0,
                      message_id: int | None = None) -> None:
        game_name, section_name, category_id, lots = self._section_info(
            subcategory_id)
        total_lots = len(lots)
        lot_filter = getattr(self, "_lots_filter", {}).get(chat_id, "all")
        if lot_filter == "demp":
            lots = [lot for lot in lots
                    if self._lot_rule(lot.get("id")) is not None]
        elif lot_filter == "nozakup":
            lots = [lot for lot in lots
                    if not float((self._lot_rule(lot.get("id")) or {})
                                 .get("purchase_price") or 0)]
        lots = self._sorted_lots(chat_id, lots)
        page_items, page, total = paginate(lots, page)
        self._section_lots_page[(chat_id, subcategory_id)] = page
        self._panel_screen[chat_id] = f"lot:sec:{subcategory_id}:{page}"
        self._lot_return[chat_id] = f"lot:sec:{subcategory_id}:{page}"
        filter_row = []
        for mode, label in (("all", "Все"), ("demp", "📉 С демпингом"),
                            ("nozakup", "🛒 Без закупа")):
            mark = "✅ " if lot_filter == mode else ""
            filter_row.append(
                (f"{mark}{label}", f"lot:filter:{subcategory_id}:{mode}"))
        selecting = self._selection(chat_id) is not None
        rows = []
        if selecting:
            rows += self._selection_rows(chat_id)
            rows.append([("☑️ Выбрать все лоты в разделе",
                          f"lot:sel:allsec:{subcategory_id}:{page}")])
        rows.append(filter_row)
        if selecting:
            rows += [[self._lot_button(
                lot, chat_id,
                f"lot:sel:lot:{lot.get('id')}:{subcategory_id}:{page}")]
                for lot in page_items]
        else:
            rows += [[self._lot_button(lot)] for lot in page_items]
        nav = page_nav_row(f"lot:spage:{subcategory_id}", page, total)
        if nav:
            rows.append(nav)
        active = sum(1 for lot in self._section_info(subcategory_id)[3]
                     if lot.get("active"))
        sort_label = dict(LOT_SORTS).get(
            self._lots_sort.get(chat_id, "active"), LOT_SORTS[0][1])
        if subcategory_id != "none":
            rows.append([("🔄 Обновить раздел",
                          f"lot:secrefresh:{subcategory_id}:{page}"),
                         (f"Сортировка: {sort_label}",
                          f"lot:sort:{subcategory_id}")])
        if not selecting and lots:
            rows.append([("☑️ Выбрать игры и лоты",
                          f"lot:sel:on:sec:{subcategory_id}:{page}")])
        if lots:
            rows.append([("🟢 Включить все в разделе",
                          f"lot:bulk:s:{subcategory_id}:on"),
                         ("🔴 Выключить все",
                          f"lot:bulk:s:{subcategory_id}:off")])
            rows.append([("💰 Цены раздела ±%", f"lot:pct:s:{subcategory_id}"),
                         ("⚡ В демпинг весь раздел",
                          f"nat:demp_mass:sec:{subcategory_id}")])
        game_page = self._game_sections_page.get((chat_id, category_id), 0)
        single_section = len(
            self.engine.lots_cache.sections_of_game(category_id)) == 1
        if single_section and category_id != "none":
            # Экран игры пропущен — его действия живут здесь.
            rows.append([("🔎 Пересканировать игру",
                          f"lot:scan_game:{category_id}"),
                         ("⬆️ Поднять лоты игры",
                          f"lot:raise_game:{category_id}")])
        rows.append([("⬅️ К играм" if single_section
                      else "⬅️ К разделам игры",
                      f"lot:game:{category_id}:{game_page}")])
        self._show(
            chat_id,
            f"🎮 <b>{_esc(game_name)}</b> → 📂 <b>{_esc(section_name)}</b>\n"
            f"Лотов: {total_lots} (🟢 {active} · 🔴 {total_lots - active})"
            + (f", по фильтру: {len(lots)}" if lot_filter != "all" else "")
            + (f"\n☑️ Выбрано: игр {self._selection_counts(chat_id)[0]}, "
               f"лотов {self._selection_counts(chat_id)[1]}"
               if selecting else "")
            + "\n\n"
            + ("Тап по лоту отмечает/снимает его."
               if selecting else
               "🟢 активен, 🔴 деактивирован, 📉 — демпинг и закуп лота. "
               "Нажмите лот для управления."),
            rows, message_id)

    def _show_lot_search(self, chat_id: int, query: str, page: int = 0,
                         message_id: int | None = None) -> None:
        self._lot_search[chat_id] = {"query": query}
        results = self.engine.lots_cache.search_lots(query)
        page_items, page, total = paginate(results, page)
        self._panel_screen[chat_id] = f"lot:searchres:{page}"
        self._lot_return[chat_id] = f"lot:searchres:{page}"
        rows = []
        if self._selection(chat_id) is not None:
            rows += self._selection_rows(chat_id)
        for lot in page_items:
            toggle = (f"lot:sel:lot:{lot.get('id')}:search:{page}"
                      if self._selection(chat_id) is not None else None)
            text, data = self._lot_button(lot, chat_id, toggle)
            where = " → ".join(x for x in (lot.get("category_name"),
                                           lot.get("subcategory_name")) if x)
            rows.append([(f"{clip_label(text, 34)} · {clip_label(where, 26)}" if where else text,
                          data)])
        nav = page_nav_row("lot:searchres", page, total)
        if nav:
            rows.append(nav)
        rows.append([("🔍 Искать ещё", "lot:search"),
                     ("⬅️ К играм",
                      f"lot:games:{self._lots_page.get(chat_id, 0)}")])
        self._show(
            chat_id,
            f"🔍 <b>Поиск лотов:</b> {_esc(query)}\n"
            f"Найдено: {len(results)}"
            + ("" if results else "\n\nНичего не нашлось в кэше скана. "
               "Если лот новый, пересканируйте игру или все игры."),
            rows, message_id)

    def _on_lots_games_screen(self, chat_id: int) -> bool:
        """Админ на главном экране «Мои лоты» (список игр), не ждёт ввода.

        Только там авто-прогресс скана вправе перерисовывать экран. На
        экране игры, раздела, лота, в другом разделе или при ожидании
        ввода прогресс ничего не трогает.
        """
        if chat_id in self._pending:
            return False
        screen = self._panel_screen.get(chat_id, "")
        return screen in ("menu:lots", "lot:refresh", "lot:scan",
                          "lot:scan_stop", "lot:speed") \
            or screen.startswith(("lot:games", "lot:page"))

    def _start_lots_scan_ui(self, chat_id: int,
                            only_category_id: int | None = None) -> bool:
        """Скан в фоне; прогресс — edit панельного сообщения (троттлинг 15 c).

        Прогресс перерисовывает ПОЛНЫЙ экран «Мои лоты»: строка прогресса
        сверху + кнопки игр на той же странице пагинации + управление
        сканом. Голым текстом прогресса экран не затирается никогда, а
        если админ ушёл с экрана игр (игра, раздел, лот, другой раздел,
        ввод), авто-edit вообще не делается.
        """
        progress_state: dict[str, Any] = {"at": 0.0, "shown": False}

        def progress(status: dict[str, Any]) -> None:
            if not self._on_lots_games_screen(chat_id):
                return
            now = time.time()
            finished = status.get("state") in ("done", "stopped")
            if not finished and progress_state["shown"] \
                    and now - progress_state["at"] < 15:
                return
            progress_state["at"] = now
            progress_state["shown"] = True
            try:
                self._show_lots(chat_id,
                                page=self._lots_page.get(chat_id, 0))
            except Exception:  # noqa: BLE001
                # Лучше пропустить тик, чем затереть экран чем попало.
                logger.exception("Не удалось обновить экран лотов прогрессом скана")

        ok, message = self.engine.start_lots_scan(
            progress=progress, only_category_id=only_category_id)
        if not ok:
            self._note(chat_id, f"ℹ️ {_esc(message)}")
        return ok

    def _find_lot(self, chat_id: int, lot_id: str):
        return self.engine.lots_cache.get_lot(lot_id)

    # --- лот: детальный экран и правки ---------------------------------------------
    def _lot_detail_cache(self) -> dict:
        cache = getattr(self, "_lot_details", None)
        if cache is None:
            cache = self._lot_details = {}
        return cache

    def _lot_demping_block(self, lot_id: str, cached: dict):
        """Блок демпинга на объединённом экране лота: (строки, кнопки).

        Правила нет — закуп «не задана», ввод закупа создаст правило
        (1.9.33). Правило есть — весь блок правила: тумблер, закуп,
        ключи, мин/макс, шаг, рейтинг, оффлайн.
        """
        native = getattr(self, "native", None)
        if native is None:
            return [], []
        block = self._demp_rule_block(lot_id, cached)
        if block is not None:
            return block
        return (["", "📉 <b>Демпинг:</b>",
                 "🛒 Цена закупа: не задана",
                 "Правила демпинга пока нет — задай закуп "
                 "кнопкой ниже, затем подтверди ключевые слова "
                 "правила."],
                [[("🛒 Цена закупа: не задана", f"lot:zakup:{lot_id}")]])

    # Совместимость со старым именем/тестами.
    def _lot_zakup(self, lot_id: str, cached: dict):
        lines, rows = self._lot_demping_block(lot_id, cached)
        button = rows[0][0] if rows and rows[0] else None
        return lines, button

    def _show_demp_create_confirm(self, chat_id: int, user_id: int,
                                  message_id: int | None = None) -> None:
        """Подтверждение создания правила с экрана лота (1.9.39).

        Закуп уже введён, правило ещё не создано: показываем закуп и
        предложенные ключевые слова. Пустые/ненадёжные ключи создать
        правило не дают — сначала ручной ввод.
        """
        pending = self._pending.get(user_id) or {}
        data = pending.get("data") or {}
        lot_id = str(data.get("lot_id") or "")
        purchase = float(data.get("purchase_price") or 0)
        triggers = str(data.get("triggers") or "").strip()
        cached = self._find_lot(chat_id, lot_id) or {}
        title = str(cached.get("title") or f"Лот {lot_id}")
        lines = [
            "📉 <b>Создать правило демпинга?</b>",
            "",
            f"🏷 {_esc(title)}",
            f"🛒 Цена закупа: {purchase:.2f} ₽",
        ]
        rows = []
        if triggers:
            source = ("заданы вручную" if data.get("manual")
                      else "предложены из названия лота")
            lines += [
                f"🔑 Ключевые слова ({source}):",
                f"<code>{_esc(triggers)}</code>",
                "",
                "По этим словам бот ищет конкурентов в разделе: "
                "«|» — альтернативы, запятая — обязательные части. "
                "Проверь, что слова цепляют именно этот товар, а не "
                "чужие лоты.",
            ]
            rows.append([("✅ Создать правило",
                          f"lot:rulecreate:{lot_id}")])
            rows.append([("🔑 Изменить ключевые слова",
                          f"lot:rulekeys:{lot_id}")])
        else:
            lines += [
                "⚠️ В названии лота нет номинала или товара, из "
                "которых можно собрать ключевые слова, — автоподсказка "
                "получилась бы мусором и демпинг цеплялся бы за чужие "
                "лоты.",
                "",
                "🔑 Задай ключевые слова вручную кнопкой ниже: по ним "
                "бот ищет конкурентов в разделе. «|» — альтернативы, "
                "запятая — обязательные части, например "
                "<code>300 gold | 300 золота</code>.",
            ]
            rows.append([("🔑 Задать ключевые слова",
                          f"lot:rulekeys:{lot_id}")])
        rows.append([("⬅️ Отмена", f"lot:info:{lot_id}")])
        self._panel_screen[chat_id] = f"lot:ruleconfirm:{lot_id}"
        self._show(chat_id, "\n".join(lines), rows, message_id,
                   screen_id=f"lot:ruleconfirm:{lot_id}")

    def _create_demp_rule_from_lot(self, chat_id: int, user_id: int,
                                   lot_id: str,
                                   message_id: int | None = None) -> None:
        pending = self._pending.get(user_id) or {}
        data = pending.get("data") or {}
        triggers = str(data.get("triggers") or "").strip()
        purchase = float(data.get("purchase_price") or 0)
        if pending.get("action") != "demp_create_confirm" \
                or str(data.get("lot_id")) != str(lot_id) \
                or not triggers or purchase <= 0:
            self._note(chat_id, "ℹ️ Подтверждение устарело или "
                                "ключевые слова пусты — начни с ввода "
                                "закупа заново.")
            self._pending.pop(user_id, None)
            self._show_lot(chat_id, lot_id, message_id)
            return
        self._pending.pop(user_id, None)
        native = self.native
        if str(lot_id) not in native.price_rules():
            cached = {}
            try:
                cached = self.engine.lots_cache.get_lot(lot_id) or {}
            except Exception:  # noqa: BLE001
                cached = {}
            native.mass_add_rules([dict(cached, id=lot_id)])
        native.update_price_rule(lot_id, triggers=triggers,
                                 purchase_price=purchase)
        self._note(chat_id, "✅ Правило демпинга создано.")
        self._show_lot(chat_id, lot_id, message_id)

    def _show_lot(self, chat_id: int, lot_id: str,
                  message_id: int | None = None,
                  show_description: bool = False) -> None:
        self._panel_screen[chat_id] = f"lot:info:{lot_id}"
        cached = self._find_lot(chat_id, lot_id) or {}
        title = str(cached.get("title") or f"Лот {lot_id}")
        back = self._lot_return.get(chat_id)
        if not back:
            sub = cached.get("subcategory_id")
            back = (f"lot:sec:{sub}:0" if sub is not None
                    else f"lot:games:{self._lots_page.get(chat_id, 0)}")
        self._show(chat_id, f"🏷 <b>{_esc(title)}</b>\n\n⏳ Читаю параметры лота…",
                   [[("⬅️ Назад к лотам", back)]], message_id,
                   screen_id=f"lot:info:{lot_id}")

        def _work() -> None:
            detail = None
            error = ""
            try:
                detail = self.engine.lot_detail(int(lot_id))
                self._lot_detail_cache()[str(lot_id)] = detail
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            if detail is not None:
                active = detail["active"]
                price = detail["price"]
                amount = detail["amount"]
                shown_title = detail["title_ru"] or title
            else:
                active = bool(cached.get("active"))
                price = cached.get("price")
                amount = cached.get("amount")
                shown_title = title
            mark = "🟢" if active else "🔴"
            lines = [f"{mark} <b>{_esc(shown_title)}</b>",
                     f"ID: <code>{_esc(lot_id)}</code>",
                     f"Состояние: {'🟢 активен' if active else '🔴 деактивирован'}"]
            if cached.get("category_name"):
                lines.append(
                    f"Игра: {_esc(cached['category_name'])}"
                    + (f" → {_esc(cached['subcategory_name'])}"
                       if cached.get("subcategory_name") else ""))
            if price not in (None, ""):
                currency = (detail or {}).get("currency") \
                    or cached.get("currency") or ""
                lines.append(f"Цена: {_esc(price)} {_esc(currency)}".rstrip())
            if amount not in (None, ""):
                lines.append(f"Количество: {_esc(amount)}")
            if cached.get("server"):
                lines.append(f"Сервер: {_esc(cached['server'])}")
            if cached.get("side"):
                lines.append(f"Сторона: {_esc(cached['side'])}")
            if detail is not None:
                lines.append("Автовыдача: "
                             + ("✅ включена" if detail["auto_delivery"]
                                else "⬜ выключена"))
                lines.append("Деактивировать после продажи: "
                             + ("✅ да" if detail["deactivate_after_sale"]
                                else "⬜ нет"))
                if detail["images"]:
                    lines.append(f"Картинок: {len(detail['images'])}")
                lines.append(
                    "\n💳 <b>Сообщение после оплаты:</b>\n"
                    + (_esc(detail["payment_msg_ru"])
                       if detail["payment_msg_ru"] else "<i>не задано</i>"))
                if show_description:
                    lines.append(
                        "\n📝 <b>Описание (RU):</b>\n"
                        + (_esc(_short_value(detail["description_ru"], 1500))
                           if detail["description_ru"] else "<i>не задано</i>"))
            demp_lines, demp_rows = self._lot_demping_block(lot_id, cached)
            lines += demp_lines
            if error:
                lines.append(f"\n⚠️ Живые параметры не прочитались ({_esc(error)}), "
                             "показываю данные из кэша скана.")
            rows = [
                [("🔴 Деактивировать" if active else "🟢 Активировать",
                  f"lot:toggle:{lot_id}"),
                 ("🔄 Обновить данные", f"lot:info:{lot_id}")],
                [("💰 Изменить цену", f"lot:price:{lot_id}"),
                 ("🔢 Изменить количество", f"lot:amount:{lot_id}")],
                [("✏️ Название (RU)", f"lot:edit:{lot_id}:title_ru"),
                 ("📝 Описание (RU)", f"lot:edit:{lot_id}:description_ru")],
                [("💳 Сообщение после оплаты",
                  f"lot:edit:{lot_id}:payment_msg_ru"),
                 ("📖 Показать описание" if not show_description
                  else "📖 Скрыть описание",
                  f"lot:desc:{lot_id}:{'0' if show_description else '1'}")],
                [("⏸ Деакт. после продажи: "
                  + ("✅" if (detail or {}).get("deactivate_after_sale")
                     else "⬜"),
                  f"lot:das:{lot_id}")],
            ]
            if demp_rows:
                # Правки демпинга с этого экрана возвращают сюда же.
                if hasattr(self, "_demp_from_lot"):
                    self._demp_from_lot[chat_id] = str(lot_id)
                rows[2:2] = demp_rows
            link = str(cached.get("public_link") or "")
            if link.startswith("http"):
                rows.append([("🌐 Открыть лот на FunPay", f"url:{link}")])
            rows.append([("🗑 Удалить лот", f"lot:del:{lot_id}")])
            rows.append([("⬅️ Назад к лотам", back)])
            # Пока читали параметры, админ мог уйти с экрана лота.
            if self._panel_screen.get(chat_id) in (
                    f"lot:info:{lot_id}", f"lot:toggle:{lot_id}",
                    f"lot:desc:{lot_id}:1", f"lot:desc:{lot_id}:0"):
                self._show(chat_id, "\n".join(lines), rows,
                           screen_id=f"lot:info:{lot_id}")

        threading.Thread(target=_work, daemon=True).start()

    def _ask_lot_edit(self, chat_id: int, user_id: int, lot_id: str,
                      field: str) -> None:
        detail = self._lot_detail_cache().get(str(lot_id)) or {}
        cached = self._find_lot(chat_id, lot_id) or {}
        old = detail.get(field)
        if old in (None, ""):
            old = {"title_ru": cached.get("title"),
                   "price": cached.get("price"),
                   "amount": cached.get("amount")}.get(field)
        self._pending[user_id] = {
            "action": "lot_edit",
            "data": {"lot_id": lot_id, "field": field, "old": old}}
        self._panel_screen[chat_id] = f"lot:edit:{lot_id}:{field}"
        label = LOT_FIELD_LABELS.get(field, field)
        hint = {
            "price": "Пришлите новую цену (число, например 199 или 199.50).",
            "amount": "Пришлите новое количество (целое число).",
            "description_ru": "Пришлите новое описание. «-» — очистить.",
            "payment_msg_ru": "Пришлите новое сообщение покупателю после "
                              "оплаты. «-» — очистить.",
        }.get(field, f"Пришлите новое значение: {label}.")
        self._screen(
            chat_id,
            f"✏️ <b>{_esc(label)}</b>\n"
            f"Сейчас: <code>{_esc(_short_value(old))}</code>\n\n"
            f"{hint} /cancel — отмена.\n"
            "Редактируется только RU-версия, EN на FunPay не трогаю.")

    # --- действия с выбранным ------------------------------------------------------
    _SEL_ACTIONS = {
        "on": "🟢 Включить лоты",
        "off": "🔴 Выключить лоты",
        "pct": "💰 Цены ±%",
        "adddemp": "⚡ Добавить в демпинг",
        "ruleson": "📉 Включить правила демпинга",
        "rulesoff": "📉 Выключить правила демпинга",
        "raise": "⬆️ Поднять лоты",
    }

    def _goto_lot_callback(self, data: str, chat_id: int,
                           message_id: int | None = None) -> None:
        parts = data.split(":")
        if len(parts) >= 4 and parts[1] == "game":
            self._show_game(chat_id, parts[2],
                            int(parts[3]) if parts[3].isdigit() else 0,
                            message_id)
        elif len(parts) >= 4 and parts[1] == "sec":
            self._show_section(chat_id, parts[2],
                               int(parts[3]) if parts[3].isdigit() else 0,
                               message_id)
        else:
            page = int(parts[2]) if len(parts) > 2 \
                and parts[2].isdigit() else 0
            self._show_lots(chat_id, message_id, page)

    def _selection_return(self, chat_id: int) -> str:
        state = self._selection(chat_id) or {}
        return str(state.get("return") or
                   f"lot:games:{self._lots_page.get(chat_id, 0)}")

    def _show_selection_actions(self, chat_id: int,
                                message_id: int | None = None) -> None:
        lots = self._selection_lots(chat_id)
        games, total = self._selection_counts(chat_id)
        self._panel_screen[chat_id] = "lot:sel:done"
        if not lots:
            self._show(
                chat_id,
                "☑️ <b>Выбор игр и лотов</b>\n\nПока ничего не выбрано. "
                "Отметьте игры или лоты галочками.",
                [[("⬅️ К выбору", self._selection_return(chat_id))],
                 [("✖️ Отмена выбора", "lot:sel:cancel")]],
                message_id)
            return
        active = sum(1 for lot in lots if lot.get("active"))
        rules = [lot for lot in lots if self._lot_rule(lot.get("id"))]
        rows = [[(label, f"lot:sel:act:{action}")]
                for action, label in self._SEL_ACTIONS.items()]
        rows.append([("⬅️ К выбору", self._selection_return(chat_id)),
                     ("🧹 Сбросить", "lot:sel:clear")])
        rows.append([("✖️ Отмена выбора", "lot:sel:cancel")])
        self._show(
            chat_id,
            "☑️ <b>Действия с выбранным</b>\n\n"
            f"Выбрано: игр {games}, лотов {total} "
            f"(🟢 {active} · 🔴 {total - active}, "
            f"правил демпинга {len(rules)}).\n\n"
            "Что сделать с выбранными лотами?",
            rows, message_id)

    def _selection_targets(self, chat_id: int, action: str) -> int:
        lots = self._selection_lots(chat_id)
        if action == "on":
            return sum(1 for lot in lots if not lot.get("active"))
        if action == "off":
            return sum(1 for lot in lots if lot.get("active"))
        if action == "pct":
            return sum(1 for lot in lots
                       if isinstance(lot.get("price"), (int, float))
                       and lot["price"] > 0)
        if action == "adddemp":
            return sum(1 for lot in lots
                       if self._lot_rule(lot.get("id")) is None)
        if action in ("ruleson", "rulesoff"):
            want = action == "ruleson"
            return sum(1 for lot in lots
                       if (rule := self._lot_rule(lot.get("id")))
                       and bool(rule.get("active")) != want)
        if action == "raise":
            return len({str(lot.get("category_id")) for lot in lots
                        if lot.get("category_id") is not None})
        return len(lots)

    def _show_selection_confirm(self, chat_id: int, action: str,
                                percent: float | None = None,
                                message_id: int | None = None) -> None:
        lots = self._selection_lots(chat_id)
        label = self._SEL_ACTIONS.get(action, action)
        if action == "pct" and percent is not None:
            sign = f"+{percent:g}" if percent > 0 else f"{percent:g}"
            label = f"💰 Цены {sign}%"
        targets = self._selection_targets(chat_id, action)
        self._panel_screen[chat_id] = f"lot:sel:act:{action}"
        unit = "игр" if action == "raise" else "лотов"
        self._show(
            chat_id,
            f"{label}\n\n"
            f"Выбрано лотов: <b>{len(lots)}</b>. "
            f"Будет изменено: <b>{targets}</b> {unit}"
            + (" (остальные уже в нужном состоянии, пропущу)"
               if targets < len(lots) and action != "raise" else "")
            + ".\nОперация идёт с паузами, при 429 от FunPay сама "
              "замедлится. Продолжить?",
            [[(f"✅ Да, выполнить ({targets})",
               f"lot:sel:do:{action}")],
             [("⬅️ Отмена", "lot:sel:done")]],
            message_id)

    def _run_selection(self, chat_id: int, action: str,
                       percent: float | None = None) -> None:
        lots = self._selection_lots(chat_id)
        ids = [int(lot["id"]) for lot in lots]
        label = self._SEL_ACTIONS.get(action, action)
        screen = f"lot:sel:do:{action}"
        self._panel_screen[chat_id] = screen
        self._show(chat_id,
                   f"{label}: выбрано лотов {len(ids)}\n⏳ Работаю…",
                   [[("⬅️ К действиям (операция продолжится)",
                      "lot:sel:done")]])
        progress_state = {"at": 0.0}

        def progress(status: dict) -> None:
            if self._panel_screen.get(chat_id) != screen:
                return
            now = time.time()
            if now - progress_state["at"] < 3:
                return
            progress_state["at"] = now
            try:
                self._show(
                    chat_id,
                    f"{label}: выбрано лотов {len(ids)}\n"
                    f"⏳ {status['done']} из {status['total']}: "
                    f"успешно {status['ok']}, пропущено "
                    f"{status['skipped']}, ошибок {status['errors']}.",
                    [[("⬅️ К действиям (операция продолжится)",
                       "lot:sel:done")]])
            except Exception:  # noqa: BLE001
                logger.debug("Прогресс выбора не показался", exc_info=True)

        def work() -> dict:
            if action in ("on", "off"):
                return self.engine.bulk_set_lots_active(
                    ids, action == "on", progress=progress)
            if action == "pct":
                return self.engine.bulk_adjust_lots_price(
                    ids, float(percent or 0), progress=progress)
            if action == "adddemp":
                def mass_progress(done, total, added):
                    progress({"done": done, "total": total, "ok": added,
                              "skipped": done - added, "errors": 0})
                stats = self.native.mass_add_rules(
                    lots, progress=mass_progress)
                return {"total": len(ids), "ok": stats["added"],
                        "skipped": stats["skipped"], "errors": 0,
                        "error_texts": []}
            if action in ("ruleson", "rulesoff"):
                want = action == "ruleson"
                rules = self.native.price_rules()
                ok = skipped = 0
                for lot_id in ids:
                    rule = rules.get(str(lot_id))
                    if not isinstance(rule, dict) \
                            or bool(rule.get("active")) == want:
                        skipped += 1
                        continue
                    rule = dict(rule)
                    rule["active"] = want
                    rules[str(lot_id)] = rule
                    ok += 1
                if ok:
                    self.native.save_price_rules(rules)
                progress({"done": len(ids), "total": len(ids), "ok": ok,
                          "skipped": skipped, "errors": 0})
                return {"total": len(ids), "ok": ok, "skipped": skipped,
                        "errors": 0, "error_texts": []}
            if action == "raise":
                cats = []
                for lot in lots:
                    cat = lot.get("category_id")
                    if cat is not None and int(cat) not in cats:
                        cats.append(int(cat))
                result = {"total": len(cats), "ok": 0,
                          "skipped": 0,
                          "errors": 0, "error_texts": []}
                for index, cat in enumerate(cats):
                    if index:
                        time.sleep(2)
                    backoff, retries = 60.0, 0
                    while True:
                        try:
                            self.engine.raise_game(cat)
                            result["ok"] += 1
                            break
                        except Exception as exc:  # noqa: BLE001
                            if self.engine._is_rate_limit(exc) \
                                    and retries < 10:
                                retries += 1
                                time.sleep(backoff)
                                backoff = min(600.0, backoff * 2)
                                continue
                            result["errors"] += 1
                            if len(result["error_texts"]) < 3:
                                result["error_texts"].append(
                                    f"игра {cat}: {exc}")
                            break
                    progress({**result, "done": index + 1})
                return result
            raise RuntimeError(f"Неизвестное действие {action}")

        def _work() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001
                self._note(chat_id, f"❌ {label} не получилось: {_esc(exc)}")
                if self._panel_screen.get(chat_id) == screen:
                    self._show_selection_actions(chat_id)
                return
            summary = (f"✅ {label}: успешно {result['ok']}, "
                       f"пропущено {result['skipped']}, "
                       f"ошибок {result['errors']} из {result['total']}.")
            if result.get("error_texts"):
                summary += "\n" + "\n".join(
                    f"⚠️ {_esc(text)}" for text in result["error_texts"])
            self._note(chat_id, summary)
            if self._panel_screen.get(chat_id) == screen:
                self._show_selection_actions(chat_id)

        threading.Thread(target=_work, daemon=True).start()

    # --- массовые операции ---------------------------------------------------------
    def _bulk_scope(self, scope: str, scope_id: str) -> tuple[str, list, str]:
        """(название, лоты, callback возврата) для игры g / раздела s."""
        if scope == "g":
            name, lots, _sections = self._game_stats(scope_id)
            page = self._game_sections_page.get(
                (0, scope_id), 0)  # страница уточняется вызывающим по чату
            return f"игра «{name}»", lots, f"lot:game:{scope_id}:{page}"
        game_name, section_name, _cat, lots = self._section_info(scope_id)
        return (f"раздел «{game_name} → {section_name}»", lots,
                f"lot:sec:{scope_id}:0")

    def _bulk_back(self, chat_id: int, scope: str, scope_id: str) -> str:
        if scope == "g":
            page = self._game_sections_page.get((chat_id, scope_id), 0)
            return f"lot:game:{scope_id}:{page}"
        page = self._section_lots_page.get((chat_id, scope_id), 0)
        return f"lot:sec:{scope_id}:{page}"

    def _show_bulk_confirm(self, chat_id: int, scope: str, scope_id: str,
                           mode: str, message_id: int | None = None) -> None:
        title, lots, _back = self._bulk_scope(scope, scope_id)
        want_active = mode == "on"
        targets = [lot for lot in lots
                   if bool(lot.get("active")) != want_active]
        self._panel_screen[chat_id] = f"lot:bulk:{scope}:{scope_id}:{mode}"
        verb = "Включить" if want_active else "Выключить"
        back = self._bulk_back(chat_id, scope, scope_id)
        if not targets:
            self._note(chat_id, f"ℹ️ Все лоты ({len(lots)}) уже "
                                f"{'включены' if want_active else 'выключены'}.")
            self._show_scope(chat_id, scope, scope_id, message_id)
            return
        self._show(
            chat_id,
            f"{'🟢' if want_active else '🔴'} <b>{verb} лоты: {_esc(title)}</b>\n\n"
            f"Будет изменено лотов: <b>{len(targets)}</b> из {len(lots)} "
            f"(уже {'включённые' if want_active else 'выключенные'} пропущу).\n"
            "Операция идёт по одному лоту с паузами, при 429 от FunPay "
            "сама замедлится. Продолжить?",
            [[(f"✅ Да, {verb.lower()} {len(targets)}",
               f"lot:bulkdo:{scope}:{scope_id}:{mode}")],
             [("⬅️ Отмена", back)]],
            message_id)

    def _show_scope(self, chat_id: int, scope: str, scope_id: str,
                    message_id: int | None = None) -> None:
        if scope == "g":
            page = self._game_sections_page.get((chat_id, scope_id), 0)
            self._show_game(chat_id, scope_id, page, message_id)
        else:
            page = self._section_lots_page.get((chat_id, scope_id), 0)
            self._show_section(chat_id, scope_id, page, message_id)

    def _show_pct_confirm(self, chat_id: int, scope: str, scope_id: str,
                          percent: float) -> None:
        title, lots, _back = self._bulk_scope(scope, scope_id)
        priced = [lot for lot in lots
                  if isinstance(lot.get("price"), (int, float))
                  and lot["price"] > 0]
        self._panel_screen[chat_id] = f"lot:pctask:{scope}:{scope_id}"
        back = self._bulk_back(chat_id, scope, scope_id)
        factor = 1.0 + percent / 100.0
        preview = "\n".join(
            f"• {_esc(str(lot.get('title') or lot.get('id')))}: "
            f"{lot['price']:g} → {max(0.01, round(lot['price'] * factor, 2)):g}"
            for lot in priced[:5])
        sign = f"+{percent:g}" if percent > 0 else f"{percent:g}"
        self._show(
            chat_id,
            f"💰 <b>Цены {sign}%: {_esc(title)}</b>\n\n"
            f"Лотов с ценой: <b>{len(priced)}</b> из {len(lots)}.\n"
            + (preview + "\n" if preview else "")
            + ("…и остальные так же.\n" if len(priced) > 5 else "")
            + "Операция идёт по одному лоту с паузами, при 429 сама "
              "замедлится. Продолжить?",
            [[(f"✅ Да, изменить цены {len(priced)} лотов",
               f"lot:pctdo:{scope}:{scope_id}")],
             [("⬅️ Отмена", back)]])

    def _run_bulk(self, chat_id: int, scope: str, scope_id: str,
                  kind: str, mode: str = "") -> None:
        """Массовая операция в фоне с прогрессом в том же сообщении."""
        title, lots, _back = self._bulk_scope(scope, scope_id)
        if kind == "active":
            want_active = mode == "on"
            targets = [int(lot["id"]) for lot in lots
                       if bool(lot.get("active")) != want_active]
            label = ("🟢 Включаю" if want_active else "🔴 Выключаю")
        else:
            percent = self._lot_pct.get(chat_id, 0)
            targets = [int(lot["id"]) for lot in lots
                       if isinstance(lot.get("price"), (int, float))
                       and lot["price"] > 0]
            sign = f"+{percent:g}" if percent > 0 else f"{percent:g}"
            label = f"💰 Меняю цены {sign}%"
        screen = f"lot:bulkdo:{scope}:{scope_id}:{mode or kind}"
        self._panel_screen[chat_id] = screen
        back = self._bulk_back(chat_id, scope, scope_id)
        self._show(chat_id,
                   f"{label} лоты: {_esc(title)}\n⏳ 0 из {len(targets)}…",
                   [[("⬅️ Назад (операция продолжится)", back)]])
        progress_state = {"at": 0.0}

        def progress(status: dict[str, Any]) -> None:
            if self._panel_screen.get(chat_id) != screen:
                return
            now = time.time()
            if now - progress_state["at"] < 3:
                return
            progress_state["at"] = now
            try:
                self._show(
                    chat_id,
                    f"{label} лоты: {_esc(title)}\n"
                    f"⏳ {status['done']} из {status['total']}: "
                    f"успешно {status['ok']}, пропущено {status['skipped']}, "
                    f"ошибок {status['errors']}.",
                    [[("⬅️ Назад (операция продолжится)", back)]])
            except Exception:  # noqa: BLE001
                logger.debug("Прогресс массовой операции не показался",
                             exc_info=True)

        def _work() -> None:
            try:
                if kind == "active":
                    result = self.engine.bulk_set_lots_active(
                        targets, want_active, progress=progress)
                else:
                    result = self.engine.bulk_adjust_lots_price(
                        targets, percent, progress=progress)
            except Exception as exc:  # noqa: BLE001
                self._note(chat_id, f"❌ Массовая операция упала: {_esc(exc)}")
                if self._panel_screen.get(chat_id) == screen:
                    self._show_scope(chat_id, scope, scope_id)
                return
            summary = (f"✅ Готово: {_esc(title)}. Успешно {result['ok']}, "
                       f"пропущено {result['skipped']}, "
                       f"ошибок {result['errors']} из {result['total']}.")
            if result["error_texts"]:
                summary += "\n" + "\n".join(
                    f"⚠️ {_esc(text)}" for text in result["error_texts"])
            self._note(chat_id, summary)
            if self._panel_screen.get(chat_id) == screen:
                self._show_scope(chat_id, scope, scope_id)

        threading.Thread(target=_work, daemon=True).start()

    # --- callback-роутер лотов -------------------------------------------------------
    def _callback_lots(self, data: str, chat_id: int, message_id: int,
                       user_id: int) -> None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""

        def _page(index: int) -> int:
            return int(parts[index]) if len(parts) > index \
                and parts[index].isdigit() else 0

        if action == "sel":
            sub = arg
            if sub == "on":
                # lot:sel:on:home:page | game:cat:page | sec:sub:page
                kind = parts[3] if len(parts) > 3 else "home"
                if kind == "game":
                    ret = f"lot:game:{parts[4]}:{_page(5)}"
                elif kind == "sec":
                    ret = f"lot:sec:{parts[4]}:{_page(5)}"
                else:
                    ret = f"lot:games:{_page(4)}"
                if not hasattr(self, "_lot_selection"):
                    self._lot_selection = {}
                self._lot_selection[chat_id] = {"lots": set(),
                                                "return": ret}
                self._goto_lot_callback(ret, chat_id, message_id)
            elif sub == "cancel":
                # Отмена выбора остаётся на текущем списке (игра/раздел),
                # а не прыгает на экран входа в выбор.
                cur = (getattr(self, "_nav_current", None) or {}).get(chat_id)
                ret = self._selection_return(chat_id)
                if cur and str(cur.get("callback", "")).startswith(
                        ("lot:game:", "lot:sec:", "lot:searchres")):
                    ret = str(cur["callback"])
                self._lot_selection.pop(chat_id, None)
                self._goto_lot_callback(ret, chat_id, message_id)
            elif sub == "clear":
                state = self._selection(chat_id)
                if state:
                    state["lots"] = set()
                self._show_selection_actions(chat_id, message_id) \
                    if self._panel_screen.get(chat_id) == "lot:sel:done" \
                    else self._goto_lot_callback(
                        self._selection_return(chat_id),
                        chat_id, message_id)
            elif sub == "done":
                self._show_selection_actions(chat_id, message_id)
            elif sub == "game":
                cat, page = parts[3], _page(4)
                ids = [lot.get("id") for lot in
                       self.engine.lots_cache.lots_of_game(cat)]
                self._toggle_selection_lots(chat_id, ids)
                self._show_lots(chat_id, message_id, page)
            elif sub == "gameall":
                cat, page = parts[3], _page(4)
                ids = [lot.get("id") for lot in
                       self.engine.lots_cache.lots_of_game(cat)]
                self._toggle_selection_lots(chat_id, ids)
                self._show_game(chat_id, cat, page, message_id)
            elif sub == "allgames":
                page = _page(3)
                games = self.engine.cached_games()
                page_items, _p, _t = paginate(games, page)
                ids = []
                for game in page_items:
                    ids += [lot.get("id") for lot in
                            self.engine.lots_cache.lots_of_game(
                                str(game["category_id"]))]
                state = self._selection(chat_id)
                if state:
                    state["lots"] |= {str(i) for i in ids}
                self._show_lots(chat_id, message_id, page)
            elif sub == "allsec":
                sub_id, page = parts[3], _page(4)
                lot_filter = getattr(self, "_lots_filter", {}).get(
                    chat_id, "all")
                lots = self._section_info(sub_id)[3]
                if lot_filter == "demp":
                    lots = [lot for lot in lots
                            if self._lot_rule(lot.get("id")) is not None]
                elif lot_filter == "nozakup":
                    lots = [lot for lot in lots
                            if not float((self._lot_rule(lot.get("id"))
                                          or {}).get("purchase_price") or 0)]
                state = self._selection(chat_id)
                if state:
                    state["lots"] |= {str(lot.get("id")) for lot in lots}
                self._show_section(chat_id, sub_id, page, message_id)
            elif sub == "lot":
                lot_id, where, page = parts[3], parts[4], _page(5)
                self._toggle_selection_lots(chat_id, [lot_id])
                if where == "search":
                    query = (self._lot_search.get(chat_id)
                             or {}).get("query", "")
                    self._show_lot_search(chat_id, query, page, message_id)
                else:
                    self._show_section(chat_id, where, page, message_id)
            elif sub == "act":
                act = parts[3] if len(parts) > 3 else ""
                if act == "pct":
                    self._pending[user_id] = {
                        "action": "lot_pct",
                        "data": {"scope": "sel", "id": "sel"}}
                    self._panel_screen[chat_id] = "lot:sel:pct"
                    self._screen(
                        chat_id,
                        "💰 <b>Цены выбранных лотов ±%</b>\n\n"
                        "Пришлите процент: например <code>10</code> — "
                        "поднять на 10%, <code>-15</code> — снизить на "
                        "15%. Потом покажу подтверждение. "
                        "/cancel — отмена.")
                elif act in self._SEL_ACTIONS:
                    self._show_selection_confirm(chat_id, act,
                                                 message_id=message_id)
                else:
                    self._show_selection_actions(chat_id, message_id)
            elif sub == "do":
                act = parts[3] if len(parts) > 3 else ""
                if act in self._SEL_ACTIONS and self._selection_lots(chat_id):
                    self._run_selection(
                        chat_id, act,
                        self._lot_pct.get(chat_id) if act == "pct" else None)
                else:
                    self._show_selection_actions(chat_id, message_id)
            else:
                self._show_lots(chat_id, message_id,
                                self._lots_page.get(chat_id, 0))
        elif action in ("games", "page"):
            self._show_lots(chat_id, message_id, _page(2))
        elif action == "refresh":
            self._show_lots(chat_id, message_id,
                            self._lots_page.get(chat_id, 0))
        elif action == "noop":
            pass
        elif action == "game":
            self._show_game(chat_id, arg, _page(3), message_id)
        elif action == "gpage":
            self._show_game(chat_id, arg, _page(3), message_id)
        elif action == "grefresh":
            self._show_game(chat_id, arg, _page(3), message_id)
        elif action == "sec":
            self._show_section(chat_id, arg, _page(3), message_id)
        elif action == "spage":
            self._show_section(chat_id, arg, _page(3), message_id)
        elif action == "filter":
            mode = parts[3] if len(parts) > 3 else "all"
            if not hasattr(self, "_lots_filter"):
                self._lots_filter = {}
            self._lots_filter[chat_id] = mode if mode in (
                "all", "demp", "nozakup") else "all"
            self._show_section(chat_id, arg, 0, message_id)
        elif action == "sort":
            current = self._lots_sort.get(chat_id, "active")
            names = [name for name, _label in LOT_SORTS]
            nxt = names[(names.index(current) + 1) % len(names)] \
                if current in names else names[0]
            self._lots_sort[chat_id] = nxt
            self._note(chat_id, f"Сортировка: {dict(LOT_SORTS)[nxt]}")
            self._show_section(
                chat_id, arg,
                self._section_lots_page.get((chat_id, arg), 0), message_id)
        elif action == "secrefresh":
            if not self.engine.running:
                self._screen(chat_id, "FunPay не подключён: /menu → 🔑 FunPay.")
                return
            page = _page(3)
            self._panel_screen[chat_id] = f"lot:sec:{arg}:{page}"
            self._show(chat_id, "⏳ Обновляю раздел с FunPay…",
                       [[("⬅️ К лотам раздела", f"lot:sec:{arg}:{page}")]],
                       message_id)

            def _refresh_section() -> None:
                try:
                    entries = self.engine.refresh_section(int(arg))
                except Exception as exc:  # noqa: BLE001
                    self._note(chat_id,
                               f"❌ Раздел не обновился: {_esc(exc)}")
                else:
                    self._note(chat_id,
                               f"✅ Раздел обновлён: лотов {len(entries)}.")
                if self._panel_screen.get(chat_id) == f"lot:sec:{arg}:{page}":
                    self._show_section(chat_id, arg, page)

            threading.Thread(target=_refresh_section, daemon=True).start()
        elif action == "search":
            self._pending[user_id] = {"action": "lot_search", "data": {}}
            self._panel_screen[chat_id] = "lot:search"
            self._screen(
                chat_id,
                "🔍 Пришлите часть названия лота, игры или раздела — "
                "например «алмазов» или «Mobile Legends». /cancel — отмена.")
        elif action == "searchres":
            query = (self._lot_search.get(chat_id) or {}).get("query", "")
            self._show_lot_search(chat_id, query, _page(2), message_id)
        elif action == "scan":
            if not self.engine.running:
                self._screen(chat_id, "FunPay не подключён: /menu → 🔑 FunPay.")
                return
            self._start_lots_scan_ui(chat_id)
            self._show_lots(chat_id, message_id,
                            self._lots_page.get(chat_id, 0))
        elif action == "scan_game":
            if not self.engine.running:
                self._screen(chat_id, "FunPay не подключён: /menu → 🔑 FunPay.")
                return
            if self._start_lots_scan_ui(chat_id, only_category_id=int(arg)):
                self._note(chat_id,
                           "🔎 Сканирую эту игру в фоне, список разделов "
                           "обновлю кнопкой «Обновить».")
            self._show_game(chat_id, arg,
                            self._game_sections_page.get((chat_id, arg), 0),
                            message_id)
        elif action == "raise_game":
            if not self.engine.running:
                self._screen(chat_id, "FunPay не подключён: /menu → 🔑 FunPay.")
                return
            name, _lots, _sections = self._game_stats(arg)
            screen = f"lot:game:{arg}:{self._game_sections_page.get((chat_id, arg), 0)}"
            self._show(chat_id, f"⬆️ Поднимаю лоты игры {_esc(name)}…",
                       [[("⬅️ К игре", screen)]], message_id)

            def _raise() -> None:
                try:
                    wait = self.engine.raise_game(int(arg))
                except Exception as exc:  # noqa: BLE001
                    self._note(chat_id, f"❌ Поднятие не удалось: {_esc(exc)}")
                else:
                    wait_text = ""
                    seconds = self.engine._extract_wait(wait, time.time())
                    if seconds:
                        wait_text = (f" Следующее поднятие FunPay разрешит "
                                     f"примерно через {format_eta(seconds)}.")
                    self._note(chat_id,
                               f"⬆️ Лоты игры «{_esc(name)}» подняты.{wait_text}")
                if self._panel_screen.get(chat_id) == screen:
                    self._show_game(
                        chat_id, arg,
                        self._game_sections_page.get((chat_id, arg), 0))

            threading.Thread(target=_raise, daemon=True).start()
        elif action == "speed":
            new_speed = ("normal" if self.engine.lots_scan_speed() == "fast"
                         else "fast")
            self.engine.set_lots_scan_speed(new_speed)
            self._note(
                chat_id,
                ("🚀 Быстрый скан включён: паузы 1.5→0.6 сек. FunPay может "
                 "отвечать 429 — тогда скан сам замедлится и продолжит."
                 if new_speed == "fast" else
                 "🐢 Обычный скан включён: паузы 2.5→1.2 сек, мягче к 429.")
                + " Применится к следующему запуску скана.")
            self._show_lots(chat_id, message_id,
                            self._lots_page.get(chat_id, 0))
        elif action == "scan_stop":
            stopped = self.engine.stop_lots_scan()
            self._note(
                chat_id,
                "⏹ Останавливаю скан… Найденные лоты уже в списке, "
                "продолжить можно кнопкой «Продолжить скан»."
                if stopped else "Скан сейчас не идёт.")
            self._show_lots(chat_id, message_id,
                            self._lots_page.get(chat_id, 0))
        elif action == "zakup":
            rule = self.native.price_rules().get(arg) or {}
            current = rule.get("purchase_price", "")
            self._pending[user_id] = {
                "action": "demp_rule_field",
                "data": {"lot_id": arg, "field": "purchase_price",
                         "return": "lot"}}
            self._screen(
                chat_id,
                f"🛒 Цена закупа без кэшбека\n"
                f"Сейчас: <code>{_esc(current)}</code>\n\n"
                "Пришли обычную цену в рублях, за которую покупаешь "
                "товар без кэшбека. Бот сам вычтет кэшбек (если режим "
                "и игра позволяют), добавит комиссию на вывод, мин. "
                "прибыль и ставку СБП — и поставит пол цены. "
                "0 — убрать. /cancel — отмена.")
        elif action == "rulecreate":
            self._create_demp_rule_from_lot(chat_id, user_id, arg,
                                            message_id)
        elif action == "rulekeys":
            pending = self._pending.get(user_id) or {}
            data = pending.get("data") or {}
            if pending.get("action") != "demp_create_confirm" \
                    or str(data.get("lot_id")) != arg:
                self._note(chat_id, "ℹ️ Подтверждение устарело, "
                                    "начни с ввода закупа заново.")
                self._show_lot(chat_id, arg, message_id)
                return
            self._pending[user_id] = {
                "action": "demp_create_keys", "data": data}
            current = str(data.get("triggers") or "")
            self._panel_screen[chat_id] = f"lot:rulekeys:{arg}"
            self._screen(
                chat_id,
                "🔑 <b>Ключевые слова правила</b>\n"
                + (f"Сейчас: <code>{_esc(current)}</code>\n\n"
                   if current else "\n")
                + "Пришли слова, по которым бот ищет конкурентов в "
                "разделе: «|» — альтернативы, запятая внутри — "
                "обязательные части. Например "
                "<code>300 gold | 300 золота</code> или "
                "<code>100 золота, пополнение по id</code>. "
                "/cancel — отмена.")
        elif action == "info":
            # Отмена создания правила с экрана подтверждения.
            pending = self._pending.get(user_id) or {}
            if pending.get("action") in ("demp_create_confirm",
                                         "demp_create_keys"):
                self._pending.pop(user_id, None)
            self._show_lot(chat_id, arg, message_id)
        elif action == "desc":
            self._show_lot(chat_id, arg, message_id,
                           show_description=_page(3) == 1)
        elif action == "toggle":
            self._panel_screen[chat_id] = f"lot:toggle:{arg}"
            self._show(chat_id, "⏳ Меняю состояние лота…",
                       [[("⬅️ К лоту", f"lot:info:{arg}")]], message_id)

            def _toggle() -> None:
                try:
                    fields = self.engine.lot_fields(int(arg))
                    new_active = not bool(getattr(fields, "active", False))
                    self.engine.set_lot_active(int(arg), new_active)
                except Exception as exc:  # noqa: BLE001
                    self._note(chat_id, f"❌ Не получилось: {_esc(exc)}")
                    if self._panel_screen.get(chat_id) == f"lot:toggle:{arg}":
                        self._show_lot(chat_id, arg)
                    return
                self._note(
                    chat_id,
                    f"{'🟢 Лот активирован' if new_active else '🔴 Лот деактивирован'}.")
                if self._panel_screen.get(chat_id) in (
                        f"lot:toggle:{arg}", f"lot:info:{arg}"):
                    self._show_lot(chat_id, arg)

            threading.Thread(target=_toggle, daemon=True).start()
        elif action == "das":
            self._panel_screen[chat_id] = f"lot:das:{arg}"
            self._show(chat_id, "⏳ Меняю «деактивировать после продажи»…",
                       [[("⬅️ К лоту", f"lot:info:{arg}")]], message_id)

            def _das() -> None:
                try:
                    detail = self.engine.lot_detail(int(arg))
                    new_value = not detail["deactivate_after_sale"]
                    self.engine.update_lot_field(
                        int(arg), "deactivate_after_sale", new_value)
                except Exception as exc:  # noqa: BLE001
                    self._note(chat_id, f"❌ Не получилось: {_esc(exc)}")
                else:
                    self._note(
                        chat_id,
                        "⏸ Деактивировать после продажи: "
                        + ("✅ включено." if new_value else "⬜ выключено."))
                if self._panel_screen.get(chat_id) in (
                        f"lot:das:{arg}", f"lot:info:{arg}"):
                    self._show_lot(chat_id, arg)

            threading.Thread(target=_das, daemon=True).start()
        elif action in ("price", "amount"):
            self._ask_lot_edit(chat_id, user_id, arg, action)
        elif action == "edit":
            field = parts[3] if len(parts) > 3 else ""
            if field in LOT_FIELD_LABELS:
                self._ask_lot_edit(chat_id, user_id, arg, field)
            else:
                self._show_lot(chat_id, arg, message_id)
        elif action == "editdo":
            field = parts[3] if len(parts) > 3 else ""
            pending = self._pending.get(user_id) or {}
            data_pending = pending.get("data") or {}
            if pending.get("action") != "lot_edit_confirm" \
                    or str(data_pending.get("lot_id")) != arg \
                    or data_pending.get("field") != field:
                self._note(chat_id, "ℹ️ Подтверждение устарело, откройте лот заново.")
                self._show_lot(chat_id, arg, message_id)
                return
            value = data_pending.get("value")
            self._pending.pop(user_id, None)
            self._panel_screen[chat_id] = f"lot:editdo:{arg}:{field}"
            self._show(chat_id, "⏳ Сохраняю на FunPay…",
                       [[("⬅️ К лоту", f"lot:info:{arg}")]], message_id)

            def _edit() -> None:
                try:
                    self.engine.update_lot_field(int(arg), field, value)
                except Exception as exc:  # noqa: BLE001
                    self._note(chat_id, f"❌ Не сохранилось: {_esc(exc)}")
                else:
                    self._note(
                        chat_id,
                        f"✅ {LOT_FIELD_LABELS.get(field, field)}: "
                        f"{_esc(_short_value(value))}")
                if self._panel_screen.get(chat_id) in (
                        f"lot:editdo:{arg}:{field}", f"lot:info:{arg}"):
                    self._show_lot(chat_id, arg)

            threading.Thread(target=_edit, daemon=True).start()
        elif action == "del":
            cached = self._find_lot(chat_id, arg) or {}
            title = str(cached.get("title") or f"Лот {arg}")
            self._panel_screen[chat_id] = f"lot:del:{arg}"
            self._show(
                chat_id,
                f"🗑 <b>Удалить лот?</b>\n\n«{_esc(title)}»\n"
                f"ID: <code>{_esc(arg)}</code>\n\n"
                "⚠️ Лот будет удалён на FunPay безвозвратно. "
                "Если нужно просто скрыть — деактивируйте его.",
                [[("🗑 Да, удалить навсегда", f"lot:deldo:{arg}")],
                 [("⬅️ Отмена", f"lot:info:{arg}")]],
                message_id)
        elif action == "deldo":
            cached = self._find_lot(chat_id, arg) or {}
            title = str(cached.get("title") or f"Лот {arg}")
            sub = cached.get("subcategory_id")
            back = (f"lot:sec:{sub}:0" if sub is not None
                    else f"lot:games:{self._lots_page.get(chat_id, 0)}")
            self._panel_screen[chat_id] = f"lot:deldo:{arg}"
            self._show(chat_id, "⏳ Удаляю лот на FunPay…",
                       [[("⬅️ К лотам", back)]], message_id)

            def _delete() -> None:
                try:
                    self.engine.delete_lot(int(arg))
                except Exception as exc:  # noqa: BLE001
                    self._note(chat_id, f"❌ Не удалился: {_esc(exc)}")
                    if self._panel_screen.get(chat_id) == f"lot:deldo:{arg}":
                        self._show_lot(chat_id, arg)
                    return
                self._note(chat_id, f"🗑 Лот «{_esc(title)}» удалён.")
                if self._panel_screen.get(chat_id) == f"lot:deldo:{arg}":
                    if sub is not None:
                        self._show_section(chat_id, str(sub), 0)
                    else:
                        self._show_lots(chat_id,
                                        page=self._lots_page.get(chat_id, 0))

            threading.Thread(target=_delete, daemon=True).start()
        elif action == "bulk":
            scope = arg
            scope_id = parts[3] if len(parts) > 3 else ""
            mode = parts[4] if len(parts) > 4 else "on"
            self._show_bulk_confirm(chat_id, scope, scope_id, mode,
                                    message_id)
        elif action == "bulkdo":
            scope = arg
            scope_id = parts[3] if len(parts) > 3 else ""
            mode = parts[4] if len(parts) > 4 else "on"
            self._run_bulk(chat_id, scope, scope_id, "active", mode)
        elif action == "pct":
            scope = arg
            scope_id = parts[3] if len(parts) > 3 else ""
            title, _lots, _back = self._bulk_scope(scope, scope_id)
            self._pending[user_id] = {
                "action": "lot_pct",
                "data": {"scope": scope, "id": scope_id}}
            self._panel_screen[chat_id] = f"lot:pct:{scope}:{scope_id}"
            self._screen(
                chat_id,
                f"💰 <b>Цены ±%: {_esc(title)}</b>\n\n"
                "Пришлите процент изменения цен всех лотов: например "
                "<code>10</code> — поднять на 10%, <code>-15</code> — "
                "снизить на 15%. Потом покажу примеры было→станет и "
                "спрошу подтверждение. /cancel — отмена.")
        elif action == "pctdo":
            scope = arg
            scope_id = parts[3] if len(parts) > 3 else ""
            if not self._lot_pct.get(chat_id):
                self._note(chat_id, "ℹ️ Процент не задан, начните заново.")
                self._show_scope(chat_id, scope, scope_id, message_id)
                return
            self._run_bulk(chat_id, scope, scope_id, "price")
