"""1.8.0: процесс Maxim и панель без дублей."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import types as pytypes
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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

from spacefunpay import __version__  # noqa: E402
from spacefunpay.chat_sync import ChatSyncService  # noqa: E402
from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import EventHandler, FunPayEngine  # noqa: E402
from spacefunpay.native_modules import NativeModules  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402
from spacefunpay.telegram_bot import TelegramPanel  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class FakeAccount:
    id = 777
    username = "Scaryseller"

    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))
        return SimpleNamespace(id=len(self.sent))


class FakeBot:
    def __init__(self, username="main_bot"):
        self.token = "111:token"
        self.username = username
        self.sent = []
        self.edited = []
        self.documents = []
        self._next = 100

    def get_me(self):
        return SimpleNamespace(username=self.username, id=1)

    def get_my_short_description(self):
        return SimpleNamespace(short_description="")

    def get_my_description(self):
        return SimpleNamespace(description="")

    def set_my_short_description(self, text):
        pass

    def set_my_description(self, text):
        pass

    def send_message(self, chat_id, text, reply_markup=None,
                     message_thread_id=None, disable_notification=False):
        self._next += 1
        self.sent.append(SimpleNamespace(
            chat_id=chat_id, text=text, markup=reply_markup,
            message_id=self._next, thread_id=message_thread_id))
        return SimpleNamespace(message_id=self._next)

    def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.edited.append(SimpleNamespace(
            chat_id=chat_id, message_id=message_id, text=text,
            markup=reply_markup))
        return SimpleNamespace(message_id=message_id)

    def answer_callback_query(self, call_id, text=None):
        pass

    def send_document(self, chat_id, document, caption=None,
                      visible_file_name=None):
        self.documents.append(visible_file_name)

    def create_forum_topic(self, chat_id, name, icon_custom_emoji_id=None):
        return SimpleNamespace(message_thread_id=555)

    def edit_forum_topic(self, chat_id, thread_id, name=None,
                         icon_custom_emoji_id=None):
        pass

    def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator", can_manage_topics=True)


def buttons_of(markup):
    if markup is None:
        return []
    return [(b.text, b.callback_data) for row in markup.keyboard for b in row]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        for name in ("configs", "goods", "storage"):
            (self.base / name).mkdir()
        self.config = Config.load(self.base / "configs" / "config.json")
        self.config.section("telegram")["admin_ids"] = [111]
        self.state = StateStore(self.base / "storage" / "state.json")
        self.notes = []
        self.handler = EventHandler(
            self.config, self.base, self.state,
            lambda *a, **k: self.notes.append((a, k)))
        self.account = FakeAccount()
        self.handler.account = self.account

    def tearDown(self):
        self.tmp.cleanup()

    def buyer_msg(self, text="привет", msg_id=1, chat_id="chat1",
                  type_name="NON_SYSTEM", author_id=555):
        return SimpleNamespace(
            id=msg_id, text=text, author_id=author_id, author="buyer_max",
            chat_id=chat_id, chat_name="buyer_max", by_bot=False,
            type=SimpleNamespace(name=type_name))


class TestProcess(Base):
    def test_version(self):
        self.assertEqual(__version__, "1.9.45")

    def test_greeting_any_chat_cooldown_one_day_system_ignored(self):
        # Системное сообщение приветствие не триггерит.
        self.handler.on_new_message(self.buyer_msg(
            "Покупатель оплатил заказ", type_name="ORDER_PURCHASED",
            author_id=0))
        self.assertEqual(self.account.sent, [])
        # После оплаты заказа приветствие не шлём (1.9.37): покупатель
        # уже прислал данные, «продавец скоро подключится» не к месту.
        self.state.mark_greeted("chat1")
        self.handler.on_new_message(self.buyer_msg(msg_id=2))
        self.assertEqual(len(self.account.sent), 0)
        # Заказ подтверждён — приветствие снова разрешено.
        self.handler.on_new_message(self.buyer_msg(
            "Покупатель подтвердил выполнение заказа",
            type_name="ORDER_CONFIRMED", author_id=0, msg_id=20))
        self.handler.on_new_message(self.buyer_msg(msg_id=21))
        self.assertEqual(len(self.account.sent), 1)
        self.assertIn("Чем могу помочь", self.account.sent[0][1])
        # В тот же день повторно — нет.
        self.handler.on_new_message(self.buyer_msg("ещё вопрос", msg_id=3))
        self.assertEqual(len(self.account.sent), 1)
        # Через сутки — снова можно.
        self.state.mark_greeting_sent("chat1", ts=time.time() - 90000)
        self.handler.on_new_message(self.buyer_msg("снова привет", msg_id=4))
        self.assertEqual(len(self.account.sent), 2)

    def test_all_seller_commands_in_funpay_chat(self):
        self.config.set_module("greeting", False)
        self.config.save_seller_command_items([
            {"command": "/готово", "text": "✅ Готово, $username",
             "enabled": True},
            {"command": "/готовомлбб", "text": "💎 Алмазы отправлены",
             "enabled": True},
            {"command": "/выкл", "text": "не уйдёт", "enabled": False},
        ])

        def seller(text, msg_id):
            return SimpleNamespace(
                id=msg_id, text=text, author_id=777, author="Scaryseller",
                chat_id="chat1", chat_name="buyer_max", by_bot=False,
                type=SimpleNamespace(name="NON_SYSTEM"))

        self.handler.on_new_message(seller("/готовомлбб", 10))
        self.assertEqual(self.account.sent[-1][1], "💎 Алмазы отправлены")
        self.handler.on_new_message(seller("/готово", 11))
        self.assertEqual(self.account.sent[-1][1], "✅ Готово, buyer_max")
        self.handler.on_new_message(seller("/выкл", 12))
        self.assertEqual(len(self.account.sent), 2)
        for _chat, text in self.account.sent:
            self.assertNotIn("/готово", text)

    def test_support_confirmation_sends_thanks_once(self):
        self.assertTrue(self.config.module_enabled("order_confirm_reply"))
        order = SimpleNamespace(
            id="MMKYKAJW", status="CLOSED", chat_id="chat1",
            buyer_username="buyer_max", buyer_id=555, price=100.0,
            title="Донат", order_secrets=None)
        self.handler.on_order_status(order)
        self.handler.on_order_status(order)
        thanks = [t for _c, t in self.account.sent if "отзыв" in t]
        self.assertEqual(len(thanks), 1)

    def test_confirm_reminder_link_and_cancel(self):
        native = NativeModules(self.base, self.config, lambda *a, **k: None)
        sent = []
        native.engine = SimpleNamespace(
            account=SimpleNamespace(
                id=777, username="Scaryseller",
                get_order=lambda oid: SimpleNamespace(status="PAID")),
            handler=SimpleNamespace(
                send_to_buyer=lambda c, t: sent.append((c, t))))
        order = SimpleNamespace(
            id="UHC6YQFQ", status="PAID", chat_id=999,
            buyer_username="buyer", buyer_id=7, price=500.0,
            title="Донат", order_secrets=None)
        # ИИ-проверка чата (1.9.44) — сценарии в test_v1944.
        native.set_setting("confirm_reminder", "ai_check", False)
        before = time.time()
        native.on_new_order(order)
        entry = native.state["confirm_queue"]["UHC6YQFQ"]
        self.assertAlmostEqual(entry["due"] - before, 12 * 3600, delta=5)
        native._due_confirm_reminders(time.time() + 13 * 3600)
        self.assertEqual(len(sent), 1)
        self.assertIn("https://funpay.com/orders/UHC6YQFQ", sent[0][1])
        self.assertNotIn("UHC6YQFQ/", sent[0][1])
        # Подтверждён поддержкой — напоминание снимается и не шлётся.
        native.on_new_order(SimpleNamespace(**{**order.__dict__,
                                               "id": "ORD2"}))
        native.on_order_status(SimpleNamespace(**{
            **order.__dict__, "id": "ORD2", "status": "CLOSED"}))
        self.assertNotIn("ORD2", native.state["confirm_queue"])
        native._due_confirm_reminders(time.time() + 30 * 3600)
        self.assertEqual(len(sent), 1)

    def test_confirm_reminder_unknown_status_does_not_spam(self):
        native = NativeModules(self.base, self.config, lambda *a, **k: None)
        sent = []

        def boom(oid):
            raise RuntimeError("network")

        native.engine = SimpleNamespace(
            account=SimpleNamespace(id=777, username="s", get_order=boom),
            handler=SimpleNamespace(
                send_to_buyer=lambda c, t: sent.append((c, t))))
        native.on_new_order(SimpleNamespace(
            id="ORD3", status="PAID", chat_id=999, buyer_username="b",
            buyer_id=7, price=1.0, title="x", order_secrets=None))
        native._due_confirm_reminders(time.time() + 13 * 3600)
        self.assertEqual(sent, [])
        self.assertIn("ORD3", native.state["confirm_queue"])


class TestTopicCommands(Base):
    def test_any_seller_command_in_topic(self):
        self.config.save_seller_command_items([
            {"command": "/готово", "text": "✅ Готово", "enabled": True},
            {"command": "/готовосо2", "text": "🔫 SO2 готово",
             "enabled": True},
        ])
        bot = FakeBot()
        sent = []
        engine = SimpleNamespace(
            account=FakeAccount(),
            handler=SimpleNamespace(
                send_to_buyer=lambda c, t: (sent.append((c, t)), True)[1]),
            upload_image=lambda payload, image_type="chat": 1,
            send_image_to_buyer=lambda c, i: True)
        sync = ChatSyncService(self.base, self.config, engine=engine,
                               main_bot_getter=lambda: bot,
                               bot_factory=lambda token: FakeBot("sync"))
        try:
            sync.batch_delay = 0.05
            sync.load()
            sync.set_group(-100123)
            thread_id = sync.ensure_thread(42, "Buyer")
            for command in ("/готовосо2", "/готово"):
                sync.handle_telegram_message(SimpleNamespace(
                    text=command,
                    chat=SimpleNamespace(id=-100123, is_forum=True),
                    from_user=SimpleNamespace(id=111, is_bot=False),
                    message_thread_id=thread_id, photo=None, document=None,
                    sticker=None, caption=None, reply_to_message=None))
                deadline = time.monotonic() + 3
                while len(sent) < (1 if command == "/готовосо2" else 2) \
                        and time.monotonic() < deadline:
                    time.sleep(0.01)
            self.assertEqual([t for _c, t in sent],
                             ["🔫 SO2 готово", "✅ Готово"])
        finally:
            sync._pool.shutdown(wait=False)


class TestPanel(Base):
    def setUp(self):
        super().setUp()
        engine = FunPayEngine(self.config, self.base, self.state,
                              lambda *a, **k: None)
        self.panel = TelegramPanel(self.config, self.base, self.state, engine)
        self.panel.bot = FakeBot()

    def call(self, data):
        return SimpleNamespace(
            data=data, id="cb",
            message=SimpleNamespace(
                chat=SimpleNamespace(id=111),
                message_id=self.panel._panel_message.get(111, 101)),
            from_user=SimpleNamespace(id=111))

    def last_buttons(self):
        screen = (self.panel.bot.edited or self.panel.bot.sent)[-1]
        return buttons_of(screen.markup)

    def test_main_menu_no_duplicates(self):
        rows = self.panel.main_menu_rows()
        callbacks = [data for row in rows for _t, data in row]
        self.assertEqual(len(callbacks), len(set(callbacks)))
        for gone in ("menu:modules", "menu:templates", "menu:native",
                     "menu:stats"):
            self.assertNotIn(gone, callbacks)
        self.assertIn("menu:status", callbacks)
        labels = [text for row in rows for text, _d in row]
        self.assertTrue(any("Статус и статистика" in t for t in labels))
        self.assertFalse(any(t.strip().endswith("Статистика")
                             and "Статус" not in t for t in labels))

    def test_status_and_stats_one_screen(self):
        self.panel.show_main_menu(111)
        self.panel._handle_callback(self.call("menu:status"))
        screen = self.panel.bot.edited[-1]
        self.assertIn("Статус", screen.text)
        self.assertIn("Статистика", screen.text)
        callbacks = [d for _t, d in buttons_of(screen.markup)]
        self.assertIn("nat:stats", callbacks)
        self.assertIn("nat:old", callbacks)

    def test_answers_hub_commands_and_refund_rule(self):
        self.config.save_seller_command_items([
            {"command": "/готово", "text": "✅", "enabled": True},
            {"command": "/баланс", "text": "💰", "enabled": True}])
        self.panel.show_main_menu(111)
        self.panel._handle_callback(self.call("menu:answers"))
        callbacks = [d for _t, d in self.last_buttons()]
        self.assertIn("ans:commands", callbacks)
        self.assertIn("ans:rules", callbacks)
        self.assertNotIn("ans:tpl_list", callbacks)
        self.panel._handle_callback(self.call("ans:commands"))
        callbacks = [d for _t, d in self.last_buttons()]
        self.assertIn("ans:cmd:0", callbacks)
        self.assertIn("ans:cmd_add", callbacks)
        self.assertIn("mod:seller_done_command", callbacks)
        # Правило «продавец вернул деньги» живёт в автоответах покупателям.
        self.panel._handle_callback(self.call("ans:rules"))
        self.assertIn("Автоответы покупателям",
                      self.panel.bot.edited[-1].text)

    def test_greeting_screen_has_everything(self):
        self.panel.show_main_menu(111)
        self.panel._handle_callback(self.call("menu:greeting"))
        callbacks = [d for _t, d in self.last_buttons()]
        self.assertIn("mod:greeting", callbacks)
        self.assertIn("tpl:edit:greeting", callbacks)
        self.assertIn("set:greet_cooldown", callbacks)

    def test_example_plugin_absent(self):
        self.assertFalse((ROOT / "plugins" / "example_plugin.py").exists())
        self.panel.show_main_menu(111)
        self.panel._handle_callback(self.call("menu:plugins"))
        self.assertNotIn("example", self.panel.bot.edited[-1].text)


class TestMigration(Base):
    def test_old_config_migrates_once_and_keeps_commands(self):
        path = self.base / "configs" / "old.json"
        path.write_text(json.dumps({
            "modules": {"greeting": False, "review_reply": True,
                        "after_payment_message": True},
            "seller_commands": {"commands": "/готово, /готовомлбб",
                                "exact": True},
            "seller_command_templates": {"/готовомлбб": "💎 текст"},
            "templates": {"order_done": "✅ мой текст"},
            "native": {"confirm_reminder": {
                "enabled": False, "delay_hours": 24,
                "template": "мой шаблон"}},
        }, ensure_ascii=False), encoding="utf-8")
        config = Config.load(path)
        items = {i["command"]: i for i in config.seller_command_items()}
        self.assertEqual(items["/готово"]["text"], "✅ мой текст")
        self.assertEqual(items["/готовомлбб"]["text"], "💎 текст")
        self.assertTrue(config.module_enabled("greeting"))
        self.assertTrue(config.module_enabled("order_confirm_reply"))
        self.assertFalse(config.module_enabled("after_payment_message"))
        self.assertFalse(config.module_enabled("review_reply"))
        self.assertEqual(config.section("greeting")["cooldown_days"], 1)
        native = config.data["native"]["confirm_reminder"]
        self.assertTrue(native["enabled"])
        self.assertEqual(native["delay_hours"], 12)
        self.assertEqual(native["template"], "мой шаблон")
        # Повторная загрузка ручные тумблеры не перезатирает.
        config.set_module("greeting", False)
        config.save()
        again = Config.load(path)
        self.assertFalse(again.module_enabled("greeting"))


if __name__ == "__main__":
    unittest.main()
