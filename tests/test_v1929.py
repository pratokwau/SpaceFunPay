"""1.9.32: тема синка обновляется сразу после подтверждения заказа.

Баг: счётчики/иконка темы обновлялись только по обычным сообщениям
с троттлингом 6 часов. Заказ оплачен в 13:46 — тема стала «1|0|0»,
покупатель подтвердил в 13:53 — тема так и осталась «1|0|0» с
иконкой оплаченного заказа. Теперь системные сообщения о заказе/
отзыве и события статуса заказа обновляют тему сразу.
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

PAID_ICON = "5431492767249342908"
CLOSED_ICON = "5350452584119279096"


class TopicEmojiOnOrderTest(ChatSyncBase):
    def setUp(self):
        super().setUp()
        self.statuses = ["PAID"]
        self.engine.account.get_sales = (
            lambda buyer=None, start_from=None: (
                None, [SimpleNamespace(status=SimpleNamespace(name=s))
                       for s in self.statuses]))
        self.edits = []
        self.sync._topic_force_retry_delay = 0.1
        self.main_bot.edit_forum_topic = (
            lambda chat_id, thread_id, name=None,
            icon_custom_emoji_id=None: self.edits.append(
                (thread_id, name, icon_custom_emoji_id)))

    def system(self, msg_type, msg_id):
        msg = self.fp_message(text="системное", author="FunPay",
                              author_id=0, msg_id=msg_id)
        msg.type = SimpleNamespace(name=msg_type)
        return msg

    def test_confirm_updates_topic_despite_throttle(self):
        # Покупка: тема «1|0|0» + иконка оплаченного заказа.
        self.sync.handle_funpay_message(self.system("ORDER_PURCHASED", 1))
        self.assertTrue(wait_for(lambda: len(self.edits) >= 1))
        self.assertEqual(self.edits[-1][1], "1|0|0👤Buyer (42)")
        self.assertEqual(self.edits[-1][2], PAID_ICON)
        # Подтверждение через минуту: раньше резал 6-часовой троттлинг.
        self.statuses = ["CLOSED"]
        self.sync.handle_funpay_message(self.system("ORDER_CONFIRMED", 2))
        self.assertTrue(wait_for(lambda: len(self.edits) >= 2))
        self.assertEqual(self.edits[-1][1], "0|1|0👤Buyer (42)")
        self.assertEqual(self.edits[-1][2], CLOSED_ICON)

    def test_order_status_event_updates_topic(self):
        self.sync.ensure_thread(42, "Buyer")
        self.statuses = ["CLOSED", "CLOSED"]
        order = SimpleNamespace(id="ABC", chat_id=42,
                                buyer_username="Buyer")
        self.sync.handle_order_status(order)
        self.assertTrue(wait_for(lambda: len(self.edits) >= 1))
        self.assertEqual(self.edits[-1][1], "0|2|0👤Buyer (42)")
        self.assertEqual(self.edits[-1][2], CLOSED_ICON)

    def test_regular_message_still_throttled(self):
        self.sync.handle_funpay_message(self.fp_message(msg_id=1))
        self.assertTrue(wait_for(lambda: len(self.edits) >= 1))
        self.statuses = ["CLOSED"]
        self.sync.handle_funpay_message(self.fp_message(msg_id=2))
        time.sleep(0.3)
        self.assertEqual(len(self.edits), 1)  # обычное сообщение — троттлинг

    def test_version(self):
        self.assertEqual(__version__, "1.9.38")


if __name__ == "__main__":
    unittest.main()
