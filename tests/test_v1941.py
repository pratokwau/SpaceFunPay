"""1.9.42: в теме синка одно сообщение «смотрит + сообщение + приветствие».

Жалоба Maxim (скриншот 23:17): тема ruletka323 — «Смотрит: Drag
Racing…» с сообщением покупателя одним сообщением, а приветствие
SpaceFunPay отдельным следом. Теперь блоки одного события уходят в
тему одним сообщением с разделителями «————————————», эхо самого
приветствия подавляется, покупателю приветствие уходит как раньше.
"""
from __future__ import annotations

import importlib.util
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v160_harness", Path(__file__).with_name("test_v160.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
ChatSyncBase = _h.ChatSyncBase
wait_for = _h.wait_for

from spacefunpay import __version__  # noqa: E402
from spacefunpay.engine import EventHandler  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402

GREETING = "🙋‍♂️ ▸ Продавец скоро подключится к чату"
SEPARATOR = "————————————"


class CombinedTopicMessageTest(ChatSyncBase):
    def set_viewing(self):
        self.engine.account.get_buyer_viewing = lambda _id: SimpleNamespace(
            text="Drag Racing, 1500 баксов",
            link="https://funpay.com/lots/offer?id=1")

    def combined(self):
        return [m.text for m in self.main_bot.sent
                if "Здравствуйте" in m.text]

    def test_viewing_message_greeting_one_message(self):
        self.set_viewing()
        self.sync.handle_funpay_message(
            self.fp_message(text="Здравствуйте"),
            greeting_text=GREETING)
        self.assertTrue(wait_for(lambda: bool(self.combined())))
        combined = self.combined()
        self.assertEqual(len(combined), 1)
        text = combined[0]
        self.assertIn("Смотрит:", text)
        self.assertIn("Drag Racing, 1500 баксов", text)
        self.assertIn("Buyer", text)
        self.assertIn(GREETING, text)
        self.assertEqual(text.count(SEPARATOR), 2)
        # Порядок блоков: смотрит → сообщение → приветствие.
        self.assertLess(text.index("Смотрит:"), text.index("Здравствуйте"))
        self.assertLess(text.index("Здравствуйте"), text.index(GREETING))
        # Приветствие не ушло отдельным сообщением темы.
        self.assertEqual(
            sum(1 for m in self.main_bot.sent if GREETING in m.text), 1)

    def test_no_viewing_message_and_greeting_one_message(self):
        self.sync.handle_funpay_message(
            self.fp_message(text="Здравствуйте"),
            greeting_text=GREETING)
        self.assertTrue(wait_for(lambda: bool(self.combined())))
        text = self.combined()[0]
        self.assertNotIn("Смотрит:", text)
        self.assertEqual(text.count(SEPARATOR), 1)
        self.assertIn(GREETING, text)

    def test_no_greeting_unchanged(self):
        self.set_viewing()
        self.sync.handle_funpay_message(self.fp_message(text="Здравствуйте"))
        self.assertTrue(wait_for(lambda: bool(self.combined())))
        text = self.combined()[0]
        self.assertIn("Смотрит:", text)
        self.assertNotIn(SEPARATOR, text)
        self.assertNotIn(GREETING, text)

    def test_greeting_echo_suppressed(self):
        self.sync.handle_funpay_message(
            self.fp_message(text="Здравствуйте"),
            greeting_text=GREETING)
        self.assertTrue(wait_for(lambda: bool(self.combined())))
        before = len(self.main_bot.sent)
        echo = self.fp_message(text=GREETING, author="Scaryseller",
                               author_id=777, msg_id=99)
        self.assertTrue(self.sync.is_echo(echo))
        self.assertTrue(self.sync.handle_funpay_message(echo))
        time.sleep(0.2)
        self.assertEqual(len(self.main_bot.sent), before)


class EngineGreetingSinkTest(ChatSyncBase):
    def test_handle_passes_greeting_to_sync(self):
        handler = EventHandler(self.config, self.base,
                               StateStore(self.base / "storage" / "state.json"), lambda *a, **k: None)
        sent = []
        handler.account = SimpleNamespace(
            id=777, username="Scaryseller",
            send_message=lambda chat_id, text: sent.append((chat_id, text)))
        captured = {}

        class StubSync:
            def is_echo(self, message):
                return False

            def handle_funpay_message(self, message, greeting_text=None):
                captured["greeting_text"] = greeting_text
                return False

        handler.chat_sync = StubSync()
        self.config.set_module("greeting", True)
        self.config.set_template("greeting", GREETING)
        class NewMessageEvent:
            pass
        event = NewMessageEvent()
        event.message = self.fp_message(text="Здравствуйте")
        handler.handle(event)
        # Покупателю приветствие ушло одним сообщением, как раньше.
        self.assertEqual(sent, [(42, GREETING)])
        # И тот же текст передан синку для объединения в теме.
        self.assertEqual(captured["greeting_text"], GREETING)

    def test_version(self):
        self.assertEqual(__version__, "1.9.42")


if __name__ == "__main__":
    unittest.main()
