"""1.9.32: одна тема на чат — числовой id и users-A-B не дублируются.

Баг: сообщения FunPay несут числовой chat_id, заказы — буквенный
node_name users-<продавец>-<покупатель>. Событие заказа создавало
вторую тему того же покупателя (wertex0001: 308572719 и
users-8632814-22442637).
"""
from __future__ import annotations

import importlib.util
import json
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

NODE = "users-777-999"


class DuplicateTopicTest(ChatSyncBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.45")

    def test_order_event_reuses_numeric_topic(self):
        thread = self.sync.ensure_thread(42, "Buyer")
        order = SimpleNamespace(id="ABC", chat_id=NODE,
                                buyer_username="Buyer")
        self.sync.handle_order_status(order)
        self.assertTrue(wait_for(
            lambda: self.sync.thread_for(NODE) == thread))
        self.assertEqual(list(self.sync.threads), ["42"])
        self.assertEqual(len(self.main_bot.topics), 1)

    def test_message_node_name_teaches_alias(self):
        msg = self.fp_message(msg_id=1)
        msg.node_name = NODE
        self.sync.handle_funpay_message(msg)
        self.assertTrue(wait_for(lambda: len(self.main_bot.sent) >= 2))
        self.assertEqual(self.sync._canonical_chat_key(NODE), "42")
        # Уведомление по буквенному id уходит в ту же тему.
        self.assertEqual(self.sync.thread_for(NODE),
                         self.sync.threads["42"])

    def test_load_collapses_existing_duplicate(self):
        data = self.sync.data_dir
        data.mkdir(parents=True, exist_ok=True)
        (data / "threads.json").write_text(json.dumps(
            {"42": 101, NODE: 102}), encoding="utf-8")
        (data / "chat_names.json").write_text(json.dumps(
            {"42": "Buyer", NODE: "Buyer"}), encoding="utf-8")
        self.sync.threads = {}
        self.sync._chat_names = {}
        self.sync.load()
        self.assertEqual(self.sync.threads, {"42": 101})
        saved = json.loads((data / "threads.json").read_text("utf-8"))
        self.assertEqual(saved, {"42": 101})

    def test_unknown_node_name_kept_until_resolved(self):
        # Числового двойника нет и аккаунт чат не знает — ключ как есть,
        # тема одна; позже алиас схлопнет её в числовую.
        thread = self.sync.ensure_thread(NODE, "Buyer")
        self.assertEqual(self.sync.threads, {NODE: thread})
        self.sync._learn_alias(NODE, "42", "Buyer")
        self.assertEqual(self.sync.threads, {"42": thread})


if __name__ == "__main__":
    unittest.main()
