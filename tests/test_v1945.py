"""1.9.45: chat_id заказа — node_name users-A-B, а не число.

Баг 12.12: напоминания по #PLX3DQNS и #NGBXYHC7 отложены с причиной
«чат недоступен или пуст», хотя чаты явно выполнены. Причина:
int(chat_id) падал на node_name, ошибка глоталась в debug.
FunPayAPI get_chat_history/send_message принимают int|str.
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from spacefunpay import __version__
from spacefunpay.config import Config
from spacefunpay import native_modules
from spacefunpay.native_modules import NativeModules
from spacefunpay.support_tickets import classify_chat_with_ai


def msg(author_id, text):
    return SimpleNamespace(author_id=author_id, author="", text=text)


SELLER, BUYER = 8632814, 4482104
NODE = "users-4482104-8632814"


class NodeNameChatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        config = Config.load(Path(self.tmp) / "config.json")
        self.notes = []
        self.native = NativeModules(
            self.tmp, config,
            lambda text, **kw: self.notes.append((text, kw)))
        self.native._sleep = lambda _s: None
        self.sent = []
        self.history_calls = []
        self.history = [
            msg(BUYER, "3540806"),
            msg(SELLER, "✅ ▸ Заказ успешно выполнен! Пожалуйста, "
                        "проверьте наличие товара в игре, затем "
                        "нажмите «Подтвердить выполнение заказа»"),
        ]

        def get_chat_history(chat_id, interlocutor_username=""):
            self.history_calls.append((chat_id, interlocutor_username))
            return list(self.history)

        self.native.engine = SimpleNamespace(
            account=SimpleNamespace(
                id=SELLER, username="Scaryseller",
                get_order=lambda oid: SimpleNamespace(
                    status="PAID", chat_id=NODE,
                    buyer_username="Almazik152"),
                get_chat_history=get_chat_history),
            handler=SimpleNamespace(
                send_to_buyer=lambda c, t: self.sent.append((c, t))))

        def ai_down(*args, **kwargs):
            def boom(_prompt):
                raise RuntimeError("g4f down")
            return classify_chat_with_ai(*args, ai_create=boom, **kwargs)

        patcher = mock.patch.object(
            native_modules, "classify_chat_with_ai", ai_down)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.native.on_new_order(SimpleNamespace(
            id="NGBXYHC7", status="PAID", chat_id=NODE,
            buyer_username="Almazik152", buyer_id=BUYER, price=100.0,
            title="1500 баксов", order_secrets=None))
        self.now = time.time() + 13 * 3600

    def test_version(self):
        self.assertEqual(__version__, "1.9.45")

    def test_node_name_history_read_and_reminder_sent(self):
        self.native._due_confirm_reminders(self.now)
        # История запрошена по node_name как есть, без int().
        self.assertEqual(self.history_calls, [(NODE, "Almazik152")])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], NODE)
        self.assertNotIn("NGBXYHC7", self.native.state["confirm_queue"])
        self.assertEqual(
            [t for t, _kw in self.notes if "⏸" in t], [])

    def test_history_error_logged_with_reason(self):
        def boom(chat_id, interlocutor_username=""):
            raise RuntimeError("429 too many")
        self.native.engine.account.get_chat_history = boom
        with self.assertLogs("spacefunpay.native", level="WARNING") as logs:
            self.native._due_confirm_reminders(self.now)
        self.assertEqual(self.sent, [])
        self.assertTrue(any("429" in line for line in logs.output))

    def test_postponed_rechecked_after_upgrade(self):
        # Состояние 1.9.44: отложено на 6 ч, админ уведомлён.
        state_path = Path(self.tmp) / "storage" / "native_modules.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps({"confirm_queue": {
            "NGBXYHC7": {"chat_id": NODE, "buyer": "Almazik152",
                         "due": time.time() + 6 * 3600,
                         "ai_notified": True}}}), encoding="utf-8")
        config = Config.load(Path(self.tmp) / "config.json")
        native = NativeModules(self.tmp, config, lambda *a, **kw: None)
        entry = native.state["confirm_queue"]["NGBXYHC7"]
        self.assertEqual(entry["due"], 0)
        self.assertNotIn("ai_notified", entry)
        self.assertTrue(native.state["confirm_recheck_1945"])


if __name__ == "__main__":
    unittest.main()
