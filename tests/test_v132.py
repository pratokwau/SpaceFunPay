"""Тесты 1.3.2: вся Telegram-панель в одном сообщении (edit, не send).

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Заглушка telebot: панель тестируем без установленной библиотеки.
_telebot = pytypes.ModuleType("telebot")
_telebot_types = pytypes.ModuleType("telebot.types")


class _Button:
    def __init__(self, text, callback_data=None):
        self.text = text
        self.callback_data = callback_data


class _Markup:
    def __init__(self):
        self.keyboard = []

    def row(self, *buttons):
        self.keyboard.append(list(buttons))

    def add(self, *buttons):
        self.keyboard.append(list(buttons))


_telebot_types.InlineKeyboardButton = _Button
_telebot_types.InlineKeyboardMarkup = _Markup
_telebot.types = _telebot_types
sys.modules.setdefault("telebot", _telebot)
sys.modules.setdefault("telebot.types", _telebot_types)

from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import FunPayEngine  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402
from spacefunpay.telegram_bot import TelegramPanel  # noqa: E402


class FakeBot:
    """Пишет send/edit/toast раздельно, как настоящий Telegram."""

    def __init__(self):
        self.sent = []      # (chat_id, text, markup, message_id)
        self.edited = []    # (chat_id, message_id, text, markup)
        self.toasts = []    # (call_id, text)
        self.documents = []
        self.edit_error = None
        self._next_id = 100

    def send_message(self, chat_id, text, reply_markup=None):
        self._next_id += 1
        self.sent.append((chat_id, text, reply_markup, self._next_id))
        return SimpleNamespace(message_id=self._next_id)

    def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        if self.edit_error is not None:
            raise self.edit_error
        self.edited.append((chat_id, message_id, text, reply_markup))
        return SimpleNamespace(message_id=message_id)

    def answer_callback_query(self, call_id, text=None):
        self.toasts.append((call_id, text))

    def send_document(self, chat_id, document, caption=None,
                      visible_file_name=None):
        self.documents.append((chat_id, visible_file_name, caption))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "configs").mkdir()
        (self.base / "goods").mkdir()
        (self.base / "storage").mkdir()
        self.config = Config.load(self.base / "configs" / "config.json")
        self.config.section("telegram")["admin_ids"] = [111]
        self.state = StateStore(self.base / "storage" / "state.json")
        engine = FunPayEngine(self.config, self.base, self.state,
                              lambda *a, **k: None)
        self.panel = TelegramPanel(self.config, self.base, self.state, engine)
        self.panel.bot = FakeBot()

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, data, message_id=None, call_id="cb1"):
        if message_id is None:
            message_id = self.panel._panel_message.get(111, 101)
        return SimpleNamespace(
            data=data, id=call_id,
            message=SimpleNamespace(chat=SimpleNamespace(id=111),
                                    message_id=message_id),
            from_user=SimpleNamespace(id=111))

    def message(self, text):
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111), reply_to_message=None)


class TestOneMessagePanel(Base):
    def test_navigation_is_one_send_then_edits(self):
        panel = self.panel
        panel.show_main_menu(111)
        self.assertEqual(len(panel.bot.sent), 1)
        panel_id = panel.bot.sent[0][3]
        for data in ("menu:delivery", "menu:main", "menu:greeting",
                     "menu:orders", "menu:settings", "menu:main",
                     "menu:status", "menu:system", "menu:blacklist",
                     "menu:users", "menu:notify", "menu:raise",
                     "menu:funpay", "menu:answers", "menu:main"):
            panel._handle_callback(self.call(data))
        self.assertEqual(len(panel.bot.sent), 1,
                         "навигация не должна плодить сообщения")
        self.assertTrue(panel.bot.edited)
        self.assertTrue(all(mid == panel_id
                            for _c, mid, _t, _m in panel.bot.edited))

    def test_menu_again_edits_existing(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel.show_main_menu(111)
        panel._show(111, panel.status_text(), panel.main_menu_rows())
        self.assertEqual(len(panel.bot.sent), 1)
        self.assertEqual(len(panel.bot.edited), 2)

    def test_toggle_toast_and_edit(self):
        panel = self.panel
        panel.show_main_menu(111)
        before = self.config.module_enabled("greeting")
        panel._handle_callback(self.call("mod:greeting"))
        self.assertNotEqual(self.config.module_enabled("greeting"), before)
        self.assertEqual(len(panel.bot.sent), 1)
        self.assertTrue(panel.bot.toasts)
        self.assertIn("Приветствие покупателя", panel.bot.edited[-1][2])

    def test_pagination_and_back_same_message(self):
        panel = self.panel
        for i in range(12):
            self.config.blacklist_add(f"buyer{i}")
        panel.show_main_menu(111)
        panel._handle_callback(self.call("menu:blacklist"))
        panel._handle_callback(self.call("blk:page:1"))
        panel._handle_callback(self.call("menu:main"))
        self.assertEqual(len(panel.bot.sent), 1)

    def test_prompt_input_and_cancel_same_message(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel._handle_callback(self.call("blk:add"))
        self.assertIn("ник покупателя", panel.bot.edited[-1][2])
        panel._handle_pending(self.message("BadBuyer"), panel._pending[111])
        self.assertEqual(len(panel.bot.sent), 1)
        # Подтверждение — строкой сверху экрана чёрного списка.
        self.assertIn("BadBuyer", panel.bot.edited[-1][2])
        self.assertIn("Чёрный список", panel.bot.edited[-1][2])
        # /cancel-кнопка возвращает в меню тем же сообщением.
        panel._handle_callback(self.call("blk:add"))
        panel._handle_callback(self.call("panel:cancel"))
        self.assertEqual(len(panel.bot.sent), 1)
        self.assertNotIn(111, panel._pending)

    def test_confirmation_screen_and_error_same_message(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel._handle_callback(self.call("sys:stop_confirm"))
        self.assertIn("Остановить бота", panel.bot.edited[-1][2])
        panel._handle_callback(self.call("menu:system"))
        panel._screen(111, "❌ Ошибка действия")
        self.assertEqual(len(panel.bot.sent), 1)
        self.assertIn("Ошибка действия", panel.bot.edited[-1][2])

    def test_edit_deleted_message_sends_one_new_then_edits_it(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel.bot.edit_error = RuntimeError("message to edit not found")
        panel._handle_callback(self.call("menu:delivery"))
        self.assertEqual(len(panel.bot.sent), 2)
        new_id = panel.bot.sent[-1][3]
        self.assertEqual(panel._panel_message[111], new_id)
        panel.bot.edit_error = None
        panel._handle_callback(self.call("menu:main"))
        self.assertEqual(len(panel.bot.sent), 2)
        self.assertEqual(panel.bot.edited[-1][1], new_id)

    def test_not_modified_is_swallowed(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel.bot.edit_error = RuntimeError(
            "Bad Request: message is not modified")
        panel.show_main_menu(111)  # не падает и не шлёт новое
        self.assertEqual(len(panel.bot.sent), 1)

    def test_scan_progress_edits_panel_and_respects_screen(self):
        panel = self.panel
        panel.engine.running = True
        panel.show_main_menu(111)
        panel._panel_screen[111] = "menu:lots"
        captured = {}

        def fake_start(progress=None, only_category_id=None):
            captured["progress"] = progress
            return True, "ok"

        panel.engine.start_lots_scan = fake_start
        panel._start_lots_scan_ui(111)
        captured["progress"]({"state": "running", "checked": 5})
        self.assertEqual(len(panel.bot.sent), 1)
        self.assertIn("Мои лоты", panel.bot.edited[-1][2])
        # Ушёл в другой раздел — прогресс панель не перехватывает.
        panel._panel_screen[111] = "menu:settings"
        edits_before = len(panel.bot.edited)
        captured["progress"]({"state": "running", "checked": 9})
        self.assertEqual(len(panel.bot.edited), edits_before)

    def test_notifications_stay_separate_messages(self):
        panel = self.panel
        self.config.section("telegram")["notification_chat_ids"] = [111]
        panel.show_main_menu(111)
        panel.notify("🛒 Новый заказ", funpay_chat_id="users-1-2",
                     kind="new_order", order_id="ABC")
        panel.notify("⭐ Новый отзыв", kind="review")
        self.assertEqual(len(panel.bot.sent), 3)
        # Панель после уведомлений по-прежнему редактирует своё сообщение.
        panel._handle_callback(self.call("menu:delivery"))
        self.assertEqual(len(panel.bot.sent), 3)
        self.assertEqual(panel.bot.edited[-1][1], panel.bot.sent[0][3])

    def test_reply_prompt_does_not_touch_notification(self):
        panel = self.panel
        self.config.section("telegram")["notification_chat_ids"] = [111]
        panel.show_main_menu(111)
        panel_id = panel.bot.sent[0][3]
        panel.notify("💬 сообщение покупателя", funpay_chat_id="users-1-2",
                     kind="new_message")
        token = next(iter(panel._reply_tokens))
        # Нажатие «Ответить» под уведомлением (его id — не панельный).
        panel._handle_callback(self.call(f"reply:{token}", message_id=999))
        self.assertEqual(panel._panel_message[111], panel_id)
        self.assertEqual(panel.bot.edited[-1][1], panel_id)
        self.assertIn("Напишите текст", panel.bot.edited[-1][2])
        # Устаревшее уведомление — всплывашка, не сообщение.
        panel._handle_callback(self.call("reply:nope", message_id=999))
        self.assertTrue(panel.bot.toasts)

    def test_document_separate_panel_edits(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel._handle_callback(self.call("set:export"))
        self.assertEqual(len(panel.bot.documents), 1)
        self.assertEqual(len(panel.bot.sent), 1)
        self.assertIn("файлом ниже", panel.bot.edited[-1][2])
        self.assertIn("Настройки", panel.bot.edited[-1][2])


if __name__ == "__main__":
    unittest.main()
