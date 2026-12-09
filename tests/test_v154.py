"""Тесты 1.5.4: лаг панели после настройки Chat Sync.

Долгие обработчики плагина (sync_chats/history) занимали потоки
Telegram-поллинга (у telebot по умолчанию 2 воркера), а загрузка
плагина с сетевой инициализацией доп-ботов задерживала старт панели.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_v132 import Base  # noqa: E402


def _runtime():
    from spacefunpay.cardinal_compat import CardinalCompatRuntime
    context = SimpleNamespace(config=SimpleNamespace(data={}),
                              base_dir=".", engine=None, panel=None)
    return CardinalCompatRuntime(context)


def _message(text, chat_id=111):
    return SimpleNamespace(
        text=text, chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=111, is_bot=False),
        content_type="text")


class PluginHandlerAsyncTest(Base):
    def test_slow_plugin_message_does_not_block_dispatch(self):
        runtime = _runtime()
        started = threading.Event()
        release = threading.Event()

        def slow(message):
            started.set()
            release.wait(5)

        runtime.register_msg(slow, commands=["sync_chats"])
        t0 = time.monotonic()
        self.assertTrue(runtime.dispatch_message(_message("/sync_chats")))
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(started.wait(2))
        # Панельный путь в это время свободен: другой чат обрабатывается.
        seen = []
        runtime.register_msg(lambda m: seen.append(m.text),
                             commands=["mini"])
        runtime.dispatch_message(_message("/mini", chat_id=222))
        deadline = time.monotonic() + 2
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(seen, ["/mini"])
        release.set()
        self.assertTrue(runtime.wait_idle(5))

    def test_order_preserved_per_chat(self):
        runtime = _runtime()
        seen = []

        def handler(message):
            time.sleep(0.02)
            seen.append(message.text)

        runtime.register_msg(handler, filter_func=lambda m: True)
        for i in range(5):
            runtime.dispatch_message(_message(f"m{i}"))
        self.assertTrue(runtime.wait_idle(5))
        self.assertEqual(seen, [f"m{i}" for i in range(5)])

    def test_slow_callback_does_not_block(self):
        runtime = _runtime()
        release = threading.Event()
        runtime.register_cbq(lambda c: release.wait(5),
                             lambda c: c.data == "slow")
        call = SimpleNamespace(
            data="slow", id="1",
            message=SimpleNamespace(chat=SimpleNamespace(id=111)),
            from_user=SimpleNamespace(id=111))
        t0 = time.monotonic()
        self.assertTrue(runtime.dispatch_callback(call))
        self.assertLess(time.monotonic() - t0, 0.5)
        release.set()
        self.assertTrue(runtime.wait_idle(5))

    def test_setup_event_attributes_still_sync(self):
        runtime = _runtime()

        def setup_event_attributes(c, e):
            e.sync_ignore = True

        runtime.new_message_handlers.insert(0, setup_event_attributes)
        cls = type("NewMessageEvent", (), {})
        event = cls()
        event.message = SimpleNamespace(chat_id=42, id=7, text="hi")
        runtime.dispatch_event(event)
        # sync_ignore виден движку сразу после dispatch, без ожидания.
        self.assertTrue(event.sync_ignore)
        self.assertTrue(runtime.wait_idle(5))


class PluginLoadAsyncTest(Base):
    def test_load_async_does_not_block(self):
        from spacefunpay.plugins import PluginManager
        context = SimpleNamespace(config=SimpleNamespace(data={}),
                                  base_dir=".", engine=None, panel=None)
        manager = PluginManager("plugins", context)
        release = threading.Event()
        original = manager._load_locked

        def slow_load():
            release.wait(5)
            return []

        manager._load_locked = slow_load
        t0 = time.monotonic()
        thread = manager.load_async()
        self.assertLess(time.monotonic() - t0, 0.5)
        deadline = time.monotonic() + 2
        while not manager.loading and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(manager.loading)
        release.set()
        thread.join(5)
        self.assertFalse(manager.loading)
        manager._load_locked = original


if __name__ == "__main__":
    unittest.main()
