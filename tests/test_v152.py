"""Тесты 1.5.2: crash-loop после загрузки Chat Sync.

dispatch_initial мутировал __class__ у SimpleNamespace — TypeError на
старте движка, systemd перезапускал бота по кругу. Плюс защита:
падение плагина/compat при старте и на событиях не роняет бота.

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_v132 import Base  # noqa: E402  (ставит заглушку telebot)


def _runtime():
    from spacefunpay.cardinal_compat import CardinalCompatRuntime
    context = SimpleNamespace(config=SimpleNamespace(data={}),
                              base_dir=".", engine=None, panel=None)
    return CardinalCompatRuntime(context)


class DispatchInitialTest(Base):
    def test_initial_event_reaches_handler(self):
        runtime = _runtime()
        seen = []
        runtime.init_message_handlers.append(
            lambda c, e: seen.append(type(e).__name__))
        runtime.dispatch_initial()  # раньше: TypeError __class__
        self.assertEqual(seen, ["InitialChatEvent"])

    def test_crashing_init_handler_does_not_raise(self):
        runtime = _runtime()

        def boom(c, e):
            raise RuntimeError("плагин упал")

        runtime.init_message_handlers.append(boom)
        runtime.dispatch_initial()  # не должно бросать

    def test_immutable_new_message_event_gets_stack(self):
        runtime = _runtime()

        class NewMessageEvent:
            __slots__ = ("message",)

            def __init__(self, message):
                object.__setattr__(self, "message", message)

            def __setattr__(self, name, value):
                raise AttributeError("frozen")

        message = SimpleNamespace(chat_id=42, id=7, text="hi")
        seen = []
        runtime.new_message_handlers.append(
            lambda c, e: seen.append(e))
        runtime.dispatch_event(NewMessageEvent(message))
        self.assertEqual(len(seen), 1)
        event = seen[0]
        self.assertEqual(type(event).__name__, "NewMessageEvent")
        self.assertIs(event.message, message)
        self.assertEqual(event.stack.get_stack(), [event])
        self.assertEqual(event.stack.id(), "42:7")

    def test_crashing_message_handler_does_not_raise(self):
        runtime = _runtime()

        def boom(c, e):
            raise RuntimeError("плагин упал")

        runtime.new_message_handlers.append(boom)
        event = SimpleNamespace(
            message=SimpleNamespace(chat_id=1, id=2))
        type(event).__name__  # noqa: B018
        # имя класса должно быть NewMessageEvent для маршрутизации
        cls = type("NewMessageEvent", (), {})
        ev = cls()
        ev.message = event.message
        runtime.dispatch_event(ev)  # не должно бросать


class PluginManagerGuardTest(Base):
    def test_dispatch_initial_survives_compat_crash(self):
        from spacefunpay.plugins import PluginInfo, PluginManager
        context = SimpleNamespace(config=SimpleNamespace(data={}),
                                  base_dir=".", engine=None, panel=None)
        manager = PluginManager("plugins", context)
        info = PluginInfo(stem="x", name="x")
        info.format = "cardinal"
        manager.infos["x"] = info
        manager.plugins.append(("x", SimpleNamespace()))

        def boom():
            raise RuntimeError("compat упал")

        manager.compat.dispatch_initial = boom
        manager.dispatch_initial()  # не должно бросать


if __name__ == "__main__":
    unittest.main()
