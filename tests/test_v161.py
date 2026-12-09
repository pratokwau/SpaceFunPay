"""Тесты 1.6.1: старые темы Cardinal, блокировка старого плагина, стоп."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay.chat_sync import (  # noqa: E402
    OLD_PLUGIN_UUID, ChatSyncService, parse_topic_title)
from spacefunpay.config import Config  # noqa: E402
from spacefunpay.plugins import PluginContext, PluginManager  # noqa: E402
from tests.test_v160 import FakeBot, FakeEngine, wait_for  # noqa: E402


class OldTopicsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config = Config.load(self.base / "configs" / "config.json")
        self.config.section("telegram")["admin_ids"] = [111]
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
        self.sync.shutdown()
        self.tmp.cleanup()

    def tg_message(self, text, thread_id, title=None, **kw):
        reply = None
        if title is not None:
            reply = SimpleNamespace(
                forum_topic_created=SimpleNamespace(name=title),
                forum_topic_edited=None)
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=-100123, is_forum=True),
            from_user=SimpleNamespace(id=111, is_bot=False),
            message_thread_id=thread_id, is_topic_message=True,
            photo=None, document=None, sticker=None, caption=None,
            reply_to_message=reply, forum_topic_created=None,
            forum_topic_edited=None, **kw)


class ParseTitleTest(unittest.TestCase):
    def test_both_formats_from_screenshots(self):
        self.assertEqual(parse_topic_title("v1nbrownn (113813858)"),
                         ("113813858", "v1nbrownn"))
        self.assertEqual(
            parse_topic_title("0|30|1 👤 denchuk47 (198056094)"),
            ("198056094", "denchuk47"))
        self.assertEqual(parse_topic_title("0|4|1 👤 MaiklSk (276579213)"),
                         ("276579213", "MaiklSk"))
        self.assertEqual(parse_topic_title("fififi1 (246923538)"),
                         ("246923538", "fififi1"))
        self.assertIsNone(parse_topic_title("General"))
        self.assertIsNone(parse_topic_title("просто тема без id"))


class AdoptOldTopicTest(OldTopicsBase):
    def test_message_in_old_topic_adopted_and_sent_to_buyer(self):
        message = self.tg_message("г", 555, title="v1nbrownn (113813858)")
        self.assertTrue(self.sync.is_sync_message(message))
        self.assertTrue(self.sync.handle_telegram_message(message))
        self.assertTrue(wait_for(
            lambda: self.engine.handler.sent
            and self.engine.handler.sent[-1] == (113813858, "г")))
        self.assertEqual(self.sync.threads, {"113813858": 555})
        self.assertEqual(self.sync._chat_names["113813858"], "v1nbrownn")
        saved = json.loads((self.base / "storage" / "chat_sync"
                            / "threads.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, {"113813858": 555})

    def test_stats_title_adopted(self):
        message = self.tg_message(
            "привет", 777, title="0|30|1 👤 denchuk47 (198056094)")
        self.assertTrue(self.sync.handle_telegram_message(message))
        self.assertTrue(wait_for(
            lambda: self.engine.handler.sent
            and self.engine.handler.sent[-1][0] == 198056094))
        self.assertEqual(self.sync.threads["198056094"], 777)

    def test_incoming_lands_in_old_topic_without_new_one(self):
        self.sync.handle_telegram_message(
            self.tg_message("г", 555, title="Buyer (42)"))
        self.assertTrue(wait_for(lambda: bool(self.engine.handler.sent)))
        self.main_bot.sent.clear()
        incoming = SimpleNamespace(
            id=10, chat_id=42, chat_name="Buyer", author="Buyer",
            author_id=42, text="я тут", by_bot=False, badge=None,
            is_employee=False, is_autoreply=False, interlocutor_id=42,
            type=SimpleNamespace(name="NON_SYSTEM"))
        self.sync.handle_funpay_message(incoming)
        self.assertTrue(wait_for(lambda: any(
            "я тут" in m.text for m in self.main_bot.sent)))
        delivered = [m for m in self.main_bot.sent if "я тут" in m.text]
        self.assertEqual(delivered[-1].thread_id, 555)
        self.assertEqual(self.main_bot.topics, [])  # новая тема не создана

    def test_sync_all_does_not_duplicate_adopted(self):
        self.sync.handle_telegram_message(
            self.tg_message("г", 555, title="Buyer (42)"))
        self.assertTrue(wait_for(lambda: bool(self.engine.handler.sent)))
        self.assertTrue(self.sync.sync_all())
        self.assertTrue(wait_for(
            lambda: self.sync.sync_status.get("state") == "done"))
        # Создана тема только для второго чата (43), для 42 дубля нет.
        self.assertEqual(self.sync.sync_status["created"], 1)
        self.assertEqual(self.sync.threads["42"], 555)
        self.assertEqual(len(self.main_bot.topics), 1)

    def test_unknown_topic_link_command(self):
        message = self.tg_message("привет", 888, title="какая-то тема")
        self.assertTrue(self.sync.handle_telegram_message(message))
        self.assertTrue(wait_for(lambda: any(
            "/link" in m.text for m in self.main_bot.sent)))
        self.assertEqual(self.engine.handler.sent, [])
        link = self.tg_message("/link 424242 Buyer", 888,
                               title="какая-то тема")
        self.assertTrue(self.sync.handle_telegram_message(link))
        self.assertTrue(wait_for(
            lambda: self.sync.threads.get("424242") == 888))
        self.sync.handle_telegram_message(
            self.tg_message("теперь уйдёт", 888, title="какая-то тема"))
        self.assertTrue(wait_for(
            lambda: self.engine.handler.sent
            and self.engine.handler.sent[-1] == (424242, "теперь уйдёт")))


OLD_PLUGIN_SOURCE = f'''
NAME = "Chat Sync Plugin"
VERSION = "0.1.25"
UUID = "{OLD_PLUGIN_UUID}"
SETTINGS_PAGE = True

def main(c):
    raise AssertionError("старый плагин не должен загружаться")

BIND_TO_PRE_INIT = [main]
'''


class OldPluginBlockedTest(unittest.TestCase):
    def _manager(self, base, native_enabled):
        config = Config.load(base / "configs" / "config.json")
        sync = ChatSyncService(base, config, engine=FakeEngine(),
                               main_bot_getter=lambda: FakeBot())
        sync.load()
        sync.set_enabled(native_enabled)
        context = PluginContext(config=config, base_dir=base,
                                chat_sync=sync)
        return PluginManager(base / "plugins", context,
                             disabled=lambda: []), sync

    def test_blocked_while_native_sync_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "plugins").mkdir(parents=True)
            (base / "plugins" / "chat_sync_plugin.py").write_text(
                OLD_PLUGIN_SOURCE, encoding="utf-8")
            manager, sync = self._manager(base, native_enabled=True)
            loaded = manager.load()
            self.assertNotIn("chat_sync_plugin", loaded)
            info = manager.infos["chat_sync_plugin"]
            self.assertFalse(info.enabled)
            self.assertFalse(info.loaded)
            self.assertIn("заменён встроенной", info.error)
            self.assertTrue(manager.old_chat_sync_blocked(info))
            sync.shutdown()
            manager.shutdown()

    def test_allowed_when_native_sync_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "plugins").mkdir(parents=True)
            source = OLD_PLUGIN_SOURCE.replace(
                'raise AssertionError("старый плагин не должен загружаться")',
                "pass")
            (base / "plugins" / "chat_sync_plugin.py").write_text(
                source, encoding="utf-8")
            manager, sync = self._manager(base, native_enabled=False)
            loaded = manager.load()
            self.assertIn("chat_sync_plugin", loaded)
            self.assertTrue(manager.infos["chat_sync_plugin"].loaded)
            sync.shutdown()
            manager.shutdown()


class FastShutdownTest(OldTopicsBase):
    def test_shutdown_does_not_wait_for_pool(self):
        started = time.monotonic()
        self.sync.shutdown()
        self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
