"""Тесты 1.6.0: нативная синхронизация чатов вместо чужого плагина."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay.chat_sync import (  # noqa: E402
    OLD_PLUGIN_UUID, ChatSyncService)
from spacefunpay.config import Config  # noqa: E402


class FakeBot:
    def __init__(self, username="main_bot", bot_id=1, flood_once=False):
        self.token = "111:main-token"
        self.username = username
        self.bot_id = bot_id
        self.sent = []
        self.topics = []
        self.edited = []
        self.flood_once = flood_once
        self._topic_seq = 100

    def get_me(self):
        return SimpleNamespace(username=self.username, id=self.bot_id)

    def get_my_short_description(self):
        return SimpleNamespace(short_description="")

    def get_my_description(self):
        return SimpleNamespace(description="")

    def set_my_short_description(self, text):
        self.short_description = text

    def set_my_description(self, text):
        self.description = text

    def create_forum_topic(self, chat_id, name, icon_custom_emoji_id=None):
        self._topic_seq += 1
        self.topics.append((chat_id, name))
        return SimpleNamespace(message_thread_id=self._topic_seq)

    def send_message(self, chat_id, text, message_thread_id=None,
                     reply_markup=None, disable_notification=False):
        if self.flood_once:
            self.flood_once = False
            raise RuntimeError("Too Many Requests: retry after 1")
        self.sent.append(SimpleNamespace(
            chat_id=chat_id, text=text, thread_id=message_thread_id,
            disable_notification=disable_notification))
        return SimpleNamespace(message_id=len(self.sent))

    def edit_forum_topic(self, chat_id, thread_id, name=None,
                         icon_custom_emoji_id=None):
        self.edited.append((chat_id, thread_id, name))

    def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator",
                               can_manage_topics=True)


class FakeHandler:
    def __init__(self):
        self.sent = []

    def send_to_buyer(self, chat_id, text, watermark=True):
        self.sent.append((chat_id, text))
        return True


class FakeAccount:
    id = 777
    username = "Scaryseller"

    def get_chats(self, update=False):
        return {42: SimpleNamespace(id=42, name="Buyer"),
                43: SimpleNamespace(id=43, name="Second")}

    def get_chat(self, chat_id, with_history=False):
        return SimpleNamespace(looking_text="", looking_link="")

    def get_chat_history(self, chat_id, *args, **kwargs):
        return [SimpleNamespace(
            id=1, chat_id=chat_id, chat_name="Buyer", author="Buyer",
            author_id=42, text="привет из истории", by_bot=False,
            badge=None, is_employee=False, is_autoreply=False)]

    def get_sales(self, buyer=None, start_from=None):
        return None, [SimpleNamespace(status=SimpleNamespace(name="CLOSED")),
                      SimpleNamespace(status=SimpleNamespace(name="PAID"))]


class FakeEngine:
    def __init__(self):
        self.account = FakeAccount()
        self.handler = FakeHandler()
        self.username = "Scaryseller"
        self.uploaded = []

    def upload_image(self, payload, image_type="chat"):
        self.uploaded.append(payload)
        return 555

    def send_image_to_buyer(self, chat_id, image_id):
        self.handler.sent.append((chat_id, f"$photo={image_id}"))
        return True


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class ChatSyncBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config = Config.load(self.base / "configs" / "config.json")
        self.config.section("telegram")["admin_ids"] = [111]
        self.config.data["reply_templates"] = ["Здравствуйте!"]
        self.main_bot = FakeBot()
        self.engine = FakeEngine()
        self.sync = ChatSyncService(
            self.base, self.config, engine=self.engine,
            main_bot_getter=lambda: self.main_bot,
            bot_factory=lambda token: FakeBot("sync_bot", 2))
        self.sync.batch_delay = 0.05
        self.sync.load()
        self.sync.set_group(-100123)

    def tearDown(self):
        self.sync._pool.shutdown(wait=False)
        self.tmp.cleanup()

    def fp_message(self, text="привет", author="Buyer", author_id=42,
                   msg_id=1, by_bot=False, **kw):
        return SimpleNamespace(
            id=msg_id, chat_id=42, chat_name="Buyer", author=author,
            author_id=author_id, text=text, by_bot=by_bot, badge=None,
            is_employee=False, is_autoreply=False, interlocutor_id=42,
            type=SimpleNamespace(name="NON_SYSTEM"), **kw)

    def tg_message(self, text, thread_id=None, **kw):
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=-100123, is_forum=True),
            from_user=SimpleNamespace(id=111, is_bot=False),
            message_thread_id=thread_id, photo=None, document=None,
            sticker=None, caption=None, reply_to_message=None, **kw)


class IncomingTest(ChatSyncBase):
    def test_topic_created_and_message_delivered_once(self):
        self.assertFalse(self.sync.handle_funpay_message(self.fp_message()))
        self.assertTrue(wait_for(lambda: len(self.main_bot.sent) >= 2))
        self.assertEqual(len(self.main_bot.topics), 1)
        texts = [m.text for m in self.main_bot.sent]
        self.assertTrue(any("привет" in t and "Buyer" in t for t in texts))
        # Дубль того же сообщения не уходит второй раз.
        self.sync.handle_funpay_message(self.fp_message())
        time.sleep(0.2)
        self.assertEqual(
            sum(1 for m in self.main_bot.sent if "привет" in m.text), 1)

    def test_echo_from_telegram_is_ignored(self):
        thread_id = self.sync.ensure_thread(42, "Buyer")
        self.assertIsNotNone(thread_id)
        self.assertTrue(self.sync.handle_telegram_message(
            self.tg_message("ответ покупателю", thread_id)))
        self.assertTrue(wait_for(
            lambda: self.engine.handler.sent
            and self.engine.handler.sent[-1][1] == "ответ покупателю"))
        # То же сообщение пришло событием FunPay от продавца — эхо.
        echo = self.fp_message(text="ответ покупателю", author="Scaryseller",
                               author_id=777, msg_id=99)
        self.assertTrue(self.sync.handle_funpay_message(echo))

    def test_system_and_seller_messages(self):
        self.sync.handle_funpay_message(self.fp_message(
            text="Заказ оплачен", author="FunPay", author_id=0, msg_id=5))
        self.sync.handle_funpay_message(self.fp_message(
            text="сделаю за час", author="Scaryseller", author_id=777,
            msg_id=6))
        self.assertTrue(wait_for(lambda: len(self.main_bot.sent) >= 3))
        texts = "\n".join(m.text for m in self.main_bot.sent)
        self.assertIn("Заказ оплачен", texts)
        self.assertIn("Вы", texts)


class OutgoingTest(ChatSyncBase):
    def setUp(self):
        super().setUp()
        self.thread_id = self.sync.ensure_thread(42, "Buyer")
        self.main_bot.sent.clear()

    def test_done_command_in_topic(self):
        self.assertTrue(self.sync.handle_telegram_message(
            self.tg_message("/готово", self.thread_id)))
        self.assertTrue(wait_for(lambda: bool(self.engine.handler.sent)))
        chat_id, text = self.engine.handler.sent[-1]
        self.assertEqual(chat_id, 42)
        self.assertIn("Заказ успешно выполнен", text)
        self.assertNotIn("/готово", text)

    def test_unknown_command_not_sent_to_buyer(self):
        self.sync.handle_telegram_message(
            self.tg_message("/foobar", self.thread_id))
        time.sleep(0.3)
        self.assertEqual(self.engine.handler.sent, [])
        self.assertTrue(any("Неизвестная команда" in m.text
                            for m in self.main_bot.sent))

    def test_history_command_and_templates_removed(self):
        self.sync.handle_telegram_message(
            self.tg_message("/history", self.thread_id))
        self.assertTrue(wait_for(lambda: any(
            "привет из истории" in m.text for m in self.main_bot.sent)))
        # «Заготовки ответов» убраны: /templates — неизвестная команда,
        # покупателю ничего не уходит, старая кнопка sync:tpl молчит.
        self.sync.handle_telegram_message(
            self.tg_message("/templates", self.thread_id))
        self.assertTrue(wait_for(lambda: any(
            "Неизвестная команда" in m.text for m in self.main_bot.sent)))
        call = SimpleNamespace(
            data="sync:tpl:42:0", id="1",
            message=SimpleNamespace(
                chat=SimpleNamespace(id=-100123), message_id=1),
            from_user=SimpleNamespace(id=111))
        self.assertTrue(self.sync.handle_callback(call))
        time.sleep(0.3)
        self.assertEqual(self.engine.handler.sent, [])

    def test_setup_and_unbind_group(self):
        message = self.tg_message("/setup_sync_chat")
        message.chat = SimpleNamespace(id=-100999, is_forum=True)
        self.assertTrue(self.sync.handle_telegram_message(message))
        # Группа уже привязана другая — сначала подтверждение кнопкой.
        self.assertTrue(wait_for(lambda: any(
            "Сменить группу" in m.text for m in self.main_bot.sent)))
        call = SimpleNamespace(
            data="sync:setup_yes", id="1",
            message=SimpleNamespace(
                chat=SimpleNamespace(id=-100999), message_id=1),
            from_user=SimpleNamespace(id=111))
        self.assertTrue(self.sync.handle_callback(call))
        self.assertEqual(self.sync.group_id, -100999)
        self.assertEqual(self.sync.threads, {})


class MigrationTest(unittest.TestCase):
    def test_old_plugin_data_migrated_and_tokens_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            old = base / "storage" / "plugins" / OLD_PLUGIN_UUID
            old.mkdir(parents=True)
            (old / "settings.json").write_text(json.dumps(
                {"chat_id": -100777, "mono": True}), encoding="utf-8")
            (old / "threads.json").write_text(
                json.dumps({"42": 123}), encoding="utf-8")
            (old / "bots.json").write_text(
                json.dumps(["123456:AAEtoken-token-token-token"]),
                encoding="utf-8")
            config = Config.load(base / "configs" / "config.json")
            sync = ChatSyncService(
                base, config, engine=FakeEngine(),
                main_bot_getter=lambda: FakeBot(),
                bot_factory=lambda token: FakeBot("sync_bot", 2))
            sync.load()
            self.assertTrue(sync.migrated)
            self.assertEqual(sync.group_id, -100777)
            self.assertEqual(sync.threads, {"42": 123})
            self.assertTrue(sync.settings["mono"])
            self.assertEqual(len(sync.bots), 1)
            mode = stat.S_IMODE(os.stat(
                base / "storage" / "chat_sync" / "bots.json").st_mode)
            self.assertEqual(mode, 0o600)
            sync._pool.shutdown(wait=False)


class BotsAndFloodTest(ChatSyncBase):
    def test_add_bot_sets_branded_descriptions(self):
        ok, text = self.sync.add_bot("123456:AAEtoken-token-token-token")
        self.assertTrue(ok, text)
        bot = self.sync.bots[-1].bot
        self.assertIn("SpaceFunPay", bot.short_description)
        self.assertIn("github.com/pratokwau/SpaceFunPay",
                      bot.short_description)
        self.assertIn("https://github.com/pratokwau/SpaceFunPay",
                      bot.description)

    def test_flood_pause_and_rotation(self):
        flood_bot = FakeBot("flood_bot", 3, flood_once=True)
        from spacefunpay.chat_sync import SyncBot
        sync_bot = SyncBot(token="123456:AAEtoken-token-token-token",
                           bot=flood_bot, username="flood_bot", bot_id=3)
        self.sync.bots.append(sync_bot)
        sleeps = []
        self.sync._sleep = sleeps.append
        self.sync._rotation = 1  # следующий отправитель — flood_bot
        result = self.sync._call_group(
            "send_message", -100123, "тест", message_thread_id=1)
        self.assertIsNotNone(result)
        self.assertTrue(sleeps and sleeps[0] >= 1)
        self.assertTrue(any(m.text == "тест" for m in self.main_bot.sent)
                        or any(m.text == "тест" for m in flood_bot.sent))

    def test_sync_all_in_background(self):
        self.assertTrue(self.sync.sync_all())
        self.assertTrue(wait_for(
            lambda: self.sync.sync_status.get("state") == "done"))
        self.assertEqual(self.sync.sync_status["created"], 2)
        self.assertEqual(len(self.sync.threads), 2)


if __name__ == "__main__":
    unittest.main()
