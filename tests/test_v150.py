"""Тесты 1.5.0: плагины FunPayCardinal через Telegram-бота.

Compat-слой: shim-модули Cardinal, фасад, обработчики, состояния,
страница настроек, события со stack, sync_ignore, мост уведомлений,
маскировка токенов, замена рекламных описаний ботов плагина.
Отдельно — песочница с настоящим chat_sync_plugin.py Maxim
(~/workspace/user/files/chat_sync_plugin.py), если файл на месте:
импорт + main(c) + load() с пустыми настройками без сети и токенов.

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import logging
import os
import stat
import sys
import types as pytypes
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_v132 import Base  # noqa: E402  (ставит заглушку telebot)

# --- расширяем заглушку telebot до того, что дёргают плагины Cardinal -------
_telebot = sys.modules["telebot"]
_telebot_types = sys.modules["telebot.types"]


class _Button:
    def __init__(self, text, callback_data=None, url=None):
        self.text = text
        self.callback_data = callback_data
        self.url = url


class _Markup:
    def __init__(self, resize_keyboard=False, row_width=3):
        self.keyboard = []
        self.resize_keyboard = resize_keyboard
        self.row_width = row_width

    def row(self, *buttons):
        self.keyboard.append(list(buttons))
        return self

    def add(self, *buttons):
        for button in buttons:
            self.keyboard.append([button])
        return self

    def to_dict(self):
        return {"inline_keyboard": [
            [{"text": b.text, "callback_data": b.callback_data}
             for b in row] for row in self.keyboard]}


class _ReplyMarkup(_Markup):
    pass


class _KeyboardButton:
    def __init__(self, text):
        self.text = text


class _ReplyKeyboardRemove:
    pass


class _BotCommand:
    def __init__(self, command, description):
        self.command = command
        self.description = description


_telebot_types.InlineKeyboardButton = _Button
_telebot_types.InlineKeyboardMarkup = _Markup
_telebot_types.ReplyKeyboardMarkup = _ReplyMarkup
_telebot_types.KeyboardButton = _KeyboardButton
_telebot_types.ReplyKeyboardRemove = _ReplyKeyboardRemove
_telebot_types.BotCommand = _BotCommand
_telebot_types.CallbackQuery = object
_telebot_types.User = object
_telebot.types = _telebot_types

_apihelper = pytypes.ModuleType("telebot.apihelper")


class _ApiTelegramException(Exception):
    def __init__(self, *args, **kwargs):
        super().__init__(*args)
        self.result = SimpleNamespace(status_code=400)
        self.result_json = {}


_apihelper.ApiTelegramException = _ApiTelegramException
_telebot.apihelper = _apihelper
sys.modules.setdefault("telebot.apihelper", _apihelper)


class FakeTeleBot:
    """telebot.TeleBot без сети: get_me/описания/сообщения записываются."""

    instances: list["FakeTeleBot"] = []

    def __init__(self, token, parse_mode=None,
                 allow_sending_without_reply=False):
        self.token = token
        self.parse_mode = parse_mode
        self.sent = []
        self.edited = []
        self.replies = []
        self.toasts = []
        self.deleted = []
        self.names = []
        self.short_descriptions = []
        self.descriptions = []
        self.commands = None
        self._next_id = 500
        FakeTeleBot.instances.append(self)

    def get_me(self):
        bot_id = int(str(self.token).split(":")[0]) \
            if str(self.token).split(":")[0].isdigit() else 777
        return SimpleNamespace(
            id=bot_id, username=f"funpay_sync_{bot_id}",
            full_name="FunPay Sync", first_name="FunPay")

    def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self._next_id += 1
        message = SimpleNamespace(
            message_id=self._next_id, id=self._next_id,
            chat=SimpleNamespace(id=chat_id), text=text)
        self.sent.append((chat_id, text, reply_markup, kwargs))
        return message

    def edit_message_text(self, text, chat_id, message_id,
                          reply_markup=None, **kwargs):
        self.edited.append((chat_id, message_id, text, reply_markup))
        return SimpleNamespace(message_id=message_id)

    def reply_to(self, message, text, reply_markup=None, **kwargs):
        self.replies.append((message, text, reply_markup, kwargs))
        return SimpleNamespace(message_id=999)

    def answer_callback_query(self, call_id, text=None, show_alert=False):
        self.toasts.append((call_id, text, show_alert))

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    def get_chat(self, chat_id):
        if not chat_id:
            raise RuntimeError("chat not found")
        return SimpleNamespace(username=None, invite_link=None)

    def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator", can_manage_topics=True)

    def set_my_name(self, name):
        self.names.append(name)

    def get_my_short_description(self):
        return SimpleNamespace(short_description="")

    def set_my_short_description(self, text):
        self.short_descriptions.append(text)

    def get_my_description(self, language_code=None):
        return SimpleNamespace(description="")

    def set_my_description(self, text, language_code=None):
        self.descriptions.append((text, language_code))

    def set_my_commands(self, commands):
        self.commands = commands

    def create_forum_topic(self, chat_id, name, icon_custom_emoji_id=None):
        return SimpleNamespace(message_thread_id=42)

    def pin_chat_message(self, chat_id, message_id):
        pass


_telebot.TeleBot = FakeTeleBot

try:
    import PIL  # noqa: F401
except ImportError:  # плагин импортирует PIL; в песочнице хватит заглушки
    _pil = pytypes.ModuleType("PIL")
    _image = pytypes.ModuleType("PIL.Image")
    _image.open = lambda *a, **k: None
    _image.new = lambda *a, **k: None
    _pil.Image = _image
    sys.modules["PIL"] = _pil
    sys.modules["PIL.Image"] = _image

from spacefunpay.cardinal_compat import (  # noqa: E402
    TGBot, TokenMaskingFilter, mask_tokens, sanitize_bot_description,
    sanitize_bot_short_description)
from spacefunpay.plugins import PluginContext, PluginManager  # noqa: E402

CHAT_SYNC = Path.home() / "workspace/user/files/chat_sync_plugin.py"
CHAT_SYNC_UUID = "745ed27e-3196-47c3-9483-e382c09fd2d8"

MINI_PLUGIN = '''
import handlers
import tg_bot.bot
from tg_bot import CBT, static_keyboards as skb, utils, keyboards
from locales.localizer import Localizer
from Utils import cardinal_tools

NAME = "Mini Cardinal Plugin"
VERSION = "1.0"
DESCRIPTION = "Тестовый плагин Cardinal"
CREDITS = "@tester"
UUID = "11111111-2222-3333-4444-555555555555"
SETTINGS_PAGE = True

_ = Localizer().translate
events_seen = []
messages_seen = []


def on_message(c, e):
    events_seen.append([x.message.text for x in e.stack.get_stack()])
    if e.message.text and e.message.text.startswith("!sync"):
        e.message.text = e.message.text.replace("!sync", "")
        setattr(e, "sync_ignore", True)


def settings(c):
    c.message  # noqa
    raise AssertionError("не должно вызываться")


def open_settings(call):
    bot.edit_message_text("⚙️ Настройки мини-плагина", call.message.chat.id,
                          call.message.message_id)


def on_text(message):
    messages_seen.append(message.text)


bot = None


def main(c):
    global bot
    bot = c.telegram.bot
    c.new_message_handlers.insert(0, on_message)
    c.telegram.cbq_handler(
        open_settings,
        lambda call: call.data.startswith(f"{CBT.PLUGIN_SETTINGS}:{UUID}:"))
    c.telegram.msg_handler(on_text, commands=["mini_cmd"])
    c.add_telegram_commands(UUID, [("mini_cmd", "Мини-команда", True)])


BIND_TO_PRE_INIT = [main]
'''


class CompatBase(Base):
    def setUp(self):
        super().setUp()
        FakeTeleBot.instances = []
        self.notifications = []
        panel = self.panel
        panel.engine.notify = lambda text, **kw: self.notifications.append(
            (text, kw))
        panel.engine.handler._notify_raw = panel.engine.notify
        self.account = SimpleNamespace(
            id=999, username="Scaryseller", last_429_err_time=0)
        panel.engine.account = self.account
        panel.engine.handler.account = self.account
        panel.bot = FakeTeleBot("111111:MAINBOTTOKEN")
        ctx = PluginContext(
            config=self.config, base_dir=self.base,
            engine=panel.engine, panel=panel,
            notify_telegram=lambda text: None)
        self.manager = PluginManager(
            self.base / "plugins", ctx,
            disabled=lambda: [str(x) for x in
                              self.config.section("plugins").get("disabled")
                              or []])
        panel.plugins = self.manager
        panel.engine.plugins = self.manager
        panel.engine.handler.plugins = self.manager
        (self.base / "plugins").mkdir(exist_ok=True)

    def call(self, data, chat_id=111, message_id=101, user_id=111):
        return SimpleNamespace(
            data=data, id="cb1",
            message=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, is_forum=False),
                message_id=message_id, id=message_id,
                reply_to_message=None, message_thread_id=None),
            from_user=SimpleNamespace(id=user_id, is_bot=False))

    def message(self, text, chat_id=111, user_id=111, **kwargs):
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=chat_id, is_forum=False),
            from_user=SimpleNamespace(id=user_id, is_bot=False),
            reply_to_message=kwargs.get("reply_to_message"),
            message_thread_id=kwargs.get("message_thread_id"),
            content_type=kwargs.get("content_type", "text"),
            entities=kwargs.get("entities"),
            photo=kwargs.get("photo"), document=kwargs.get("document"),
            sticker=kwargs.get("sticker"), caption=kwargs.get("caption"),
            id=kwargs.get("id", 1), message_id=kwargs.get("id", 1))


class TestCardinalCompat(CompatBase):
    def install_mini(self):
        ok, message = self.manager.install(
            "mini_cardinal.py", MINI_PLUGIN.encode())
        self.assertTrue(ok, message)
        return self.manager.infos["mini_cardinal"]

    def test_install_detects_cardinal_and_metadata(self):
        info = self.install_mini()
        self.assertEqual(info.format, "cardinal")
        self.assertEqual(info.name, "Mini Cardinal Plugin")
        self.assertEqual(info.credits, "@tester")
        self.assertEqual(info.uuid, "11111111-2222-3333-4444-555555555555")
        self.assertTrue(info.settings_page)
        self.assertTrue(info.loaded)
        # Команды плагина попали в список команд бота.
        self.panel.refresh_bot_commands()
        names = [c.command for c in self.panel.bot.commands]
        self.assertIn("mini_cmd", names)
        self.assertIn("menu", names)

    def test_settings_page_and_back(self):
        self.install_mini()
        self.panel.show_main_menu(111)
        self.panel._handle_callback(self.call("menu:plugins"))
        self.panel._handle_callback(self.call("plg:info:mini_cardinal"))
        edited_text = self.panel.bot.edited[-1][2]
        self.assertIn("SpaceFunPay (совместимость)", edited_text)
        markup = self.panel.bot.edited[-1][3]
        datas = [b.callback_data for row in markup.keyboard for b in row]
        settings_data = [d for d in datas
                         if d and d.startswith("plugin_settings:")]
        self.assertEqual(len(settings_data), 1)
        self.panel._handle_callback(self.call(settings_data[0]))
        self.assertIn("Настройки мини-плагина",
                      self.panel.bot.edited[-1][2])
        # Назад из настроек плагина — в наш экран плагина.
        self.panel._handle_callback(self.call(
            "edit_plugin:11111111-2222-3333-4444-555555555555:0"))
        self.assertIn("Mini Cardinal Plugin",
                      self.panel.bot.edited[-1][2])

    def test_plugin_command_message(self):
        self.install_mini()
        module = dict(self.manager.plugins)["mini_cardinal"]
        self.assertTrue(self.panel._dispatch_plugin_message(
            self.message("/mini_cmd")))
        self.assertEqual(module.messages_seen, ["/mini_cmd"])
        # Чужим пользователям обработчики плагина не отдаём.
        self.assertFalse(self.panel._dispatch_plugin_message(
            self.message("/mini_cmd", user_id=222)))
        self.assertEqual(module.messages_seen, ["/mini_cmd"])

    def test_event_stack_and_sync_ignore(self):
        self.install_mini()
        module = dict(self.manager.plugins)["mini_cardinal"]
        self.config.section("notifications")["new_message"] = True

        def event(text):
            message = SimpleNamespace(
                id=5, chat_id=42, chat_name="Buyer", author="Buyer",
                author_id=777, text=text, type=SimpleNamespace(
                    name="NON_SYSTEM"),
                by_bot=False)
            cls = type("NewMessageEvent", (SimpleNamespace,), {})
            return cls(message=message)

        self.panel.engine.handler.handle(event("привет"))
        self.assertTrue(self.manager.compat.wait_idle(5))
        self.assertEqual(module.events_seen[-1], ["привет"])
        self.assertTrue(any("привет" in text
                            for text, _kw in self.notifications))
        self.notifications.clear()
        # Своё сообщение из Telegram-темы: плагин помечает sync_ignore,
        # уведомление и автоответ не срабатывают.
        self.panel.engine.handler.handle(event("!syncответ из темы"))
        self.assertEqual(self.notifications, [])

    def test_disable_removes_handlers_and_patches(self):
        self.install_mini()
        original = TGBot.send_notification
        self.config.section("plugins")["disabled"] = ["mini_cardinal"]
        self.assertEqual(self.manager.reload(), [])
        self.assertEqual(self.manager.compat.cbq_handlers, [])
        self.assertEqual(self.manager.compat.msg_handlers, [])
        self.assertIs(TGBot.send_notification, original)
        self.assertFalse(self.panel._dispatch_plugin_message(
            self.message("/mini_cmd")))

    def test_duplicate_uuid_is_update_not_duplicate(self):
        self.install_mini()
        ok, message = self.manager.install(
            "mini_v2.py", MINI_PLUGIN.replace(
                'VERSION = "1.0"', 'VERSION = "2.0"').encode())
        self.assertTrue(ok, message)
        self.assertFalse((self.base / "plugins/mini_cardinal.py").exists())
        infos = self.manager.list_plugins()
        self.assertEqual(len(infos), 1)
        self.assertEqual(infos[0].stem, "mini_v2")
        self.assertEqual(infos[0].version, "2.0")

    def test_broken_cardinal_plugin_does_not_crash(self):
        ok, message = self.manager.install("broken_cardinal.py", (
            'NAME = "Broken"\nUUID = "aaaaaaaa-0000-0000-0000-000000000000"\n'
            "def main(c):\n    raise RuntimeError('boom 123456:SECRETTOKEN')\n"
            "BIND_TO_PRE_INIT = [main]\n").encode())
        self.assertFalse(ok)
        self.assertIn("не загрузился", message)
        self.assertNotIn("123456:SECRETTOKEN", message)
        # Панель жива.
        self.panel.show_main_menu(111)
        self.assertTrue(self.panel.bot.sent or self.panel.bot.edited)

    def test_native_plugin_still_works(self):
        ok, message = self.manager.install("native.py", (
            'NAME = "Native"\ndef on_new_order(ctx, order):\n    pass\n'
        ).encode())
        self.assertTrue(ok, message)
        self.assertEqual(self.manager.infos["native"].format, "spacefunpay")


class TestMaskingAndAds(unittest.TestCase):
    def test_mask_tokens_and_log_filter(self):
        token = "123456789:AAEabcdefghijklmnopqrstuvwxyz0123"
        self.assertNotIn(token, mask_tokens(f"токен {token} в логе"))
        record = logging.LogRecord(
            "x", logging.INFO, __file__, 1, "бот %s упал", (token,), None)
        self.assertTrue(TokenMaskingFilter().filter(record))
        self.assertNotIn(token, record.getMessage())

    def test_ad_descriptions_replaced(self):
        ad = ("🛠️ github.com/sidor0912/FunPayCardinal 💰 @sidor_donate "
              "👨‍💻 @sidor0912 🧩 @fpc_plugins")
        self.assertNotIn("sidor", sanitize_bot_short_description(ad))
        self.assertIn("SpaceFunPay", sanitize_bot_short_description(ad))
        desc = sanitize_bot_description(
            ad + "\n\nБот плагина #chat_sync №2")
        self.assertNotIn("sidor", desc)
        self.assertIn("SpaceFunPay", desc)
        self.assertIn("№2", desc)
        # Нейтральный текст не трогаем.
        self.assertEqual(sanitize_bot_description("Обычное описание"),
                         "Обычное описание")


@unittest.skipUnless(CHAT_SYNC.is_file(),
                     "нет файла chat_sync_plugin.py Maxim")
class TestChatSyncSandbox(CompatBase):
    def install_chat_sync(self):
        ok, message = self.manager.install(
            "chat_sync_plugin.py", CHAT_SYNC.read_bytes())
        self.assertTrue(ok, message)
        return dict(self.manager.plugins)["chat_sync_plugin"]

    def test_loads_with_empty_settings(self):
        module = self.install_chat_sync()
        info = self.manager.infos["chat_sync_plugin"]
        self.assertEqual(info.format, "cardinal")
        self.assertEqual(info.name, "Chat Sync Plugin")
        self.assertEqual(info.version, "0.1.25")
        self.assertEqual(info.uuid, CHAT_SYNC_UUID)
        self.assertTrue(info.settings_page)
        cs = module.cs_obj
        self.assertTrue(cs.initialized)
        self.assertFalse(cs.ready)  # нет группы и 4 ботов — честно не готов
        # Обработчики зарегистрированы, команды плагина известны.
        self.assertTrue(self.manager.compat.cbq_handlers)
        self.assertTrue(self.manager.compat.msg_handlers)
        commands = [c[0] for c in
                    self.manager.compat.plugin_commands[CHAT_SYNC_UUID]]
        self.assertIn("setup_sync_chat", commands)
        self.assertIn("sync_chats", commands)
        # Папка данных плагина создана.
        self.assertTrue(
            (self.base / "storage/plugins" / CHAT_SYNC_UUID).is_dir())

    def test_dispatch_initial_does_not_crash(self):
        # Регрессия 1.5.2: dispatch_initial ронял старт движка
        # (TypeError на мутации __class__), бот уходил в crash-loop.
        self.install_chat_sync()
        self.manager.dispatch_initial()
        self.manager.compat.dispatch_initial()

    def test_settings_screen_and_add_bot_flow(self):
        module = self.install_chat_sync()
        self.panel.show_main_menu(111)
        self.panel._handle_callback(self.call(
            f"plugin_settings:{CHAT_SYNC_UUID}:0"))
        self.assertTrue(self.manager.compat.wait_idle(5))
        text = self.panel.bot.edited[-1][2]
        self.assertIn("Группа для FunPay чатов", text)
        self.assertIn("создать", text)  # инструкция про 4 ботов
        markup = self.panel.bot.edited[-1][3]
        datas = [b.callback_data for row in markup.keyboard for b in row]
        self.assertTrue(any(d and d.startswith("sync_plugin.add_bot")
                            for d in datas), datas)
        self.assertTrue(any(d and d.startswith("edit_plugin:")
                            for d in datas), datas)
        # Добавление бота: кнопка -> приглашение -> токен сообщением.
        self.panel._handle_callback(self.call("sync_plugin.add_bot:0"))
        self.assertTrue(self.manager.compat.wait_idle(5))
        self.assertTrue(self.manager.compat.states)
        token = "123456789:AAEabcdefghijklmnopqrstuvwxyz0123"
        self.panel._dispatch_plugin_message(self.message(token))
        self.assertTrue(self.manager.compat.wait_idle(5))
        for _msg, reply_text, _markup, _kw in self.panel.bot.replies:
            self.assertNotIn(token, reply_text)
        cs = module.cs_obj
        self.assertEqual(len(cs.bots), 1)
        bots_file = (self.base / "storage/plugins" / CHAT_SYNC_UUID
                     / "bots.json")
        self.assertTrue(bots_file.is_file())
        if os.name == "posix":
            self.assertEqual(
                stat.S_IMODE(bots_file.stat().st_mode), 0o600)
        # Рекламы Cardinal в описаниях бота плагина нет.
        plugin_bot = cs.bots[0]
        for text_value in plugin_bot.short_descriptions:
            self.assertNotIn("sidor", text_value)
        for text_value, _lang in plugin_bot.descriptions:
            self.assertNotIn("sidor", text_value)

    def test_notification_bridge_when_ready(self):
        module = self.install_chat_sync()
        cs = module.cs_obj
        cs.settings["chat_id"] = -100123
        cs.threads = {"42": 7}
        cs.ready = True
        # Сообщение покупателя: дубля в личке нет, оно падает в тему.
        self.panel.notify("💬 Buyer: привет", funpay_chat_id=42,
                          kind="new_message")
        self.assertEqual(self.panel.bot.sent, [])
        # Заказ: уведомление уходит в тему чата с кнопкой «Ответить».
        self.panel.notify("🛒 Новый заказ", funpay_chat_id=42,
                          kind="new_order", order_id="ABC")
        self.assertEqual(len(self.panel.bot.sent), 1)
        chat_id, _text, markup, kwargs = self.panel.bot.sent[0]
        self.assertEqual(chat_id, -100123)
        self.assertEqual(kwargs.get("message_thread_id"), 7)
        buttons = [b for row in markup.keyboard for b in row]
        self.assertTrue(any(
            b.callback_data == "send_fp_message:42" for b in buttons),
            [(b.text, b.callback_data) for b in buttons])
        # /готово в теме: шаблон покупателю, команда покупателю не уходит.
        sent = []
        self.account.send_message = lambda chat_id, text: sent.append(
            (chat_id, text))
        self.assertTrue(self.panel._dispatch_plugin_message(self.message(
            "/готово", chat_id=-100123, message_thread_id=7)))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], 42)
        self.assertIn("Заказ успешно выполнен", sent[0][1])


if __name__ == "__main__":
    unittest.main()
