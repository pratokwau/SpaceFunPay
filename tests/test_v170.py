"""1.7.0: встроенные модули (бывшие плагины Cardinal) на фейках."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from spacefunpay.autoresponse import AutoResponseRule
from spacefunpay.config import Config
from spacefunpay.native_modules import (NativeModules, parse_sras_html,
                                        target_price, trigger_matches)


def make_native(tmp: str) -> tuple[NativeModules, Config, list]:
    config = Config.load(Path(tmp) / "config.json")
    notes: list = []
    native = NativeModules(tmp, config,
                           lambda text, **kw: notes.append((text, kw)))
    sent: list = []
    native.engine = SimpleNamespace(
        account=SimpleNamespace(id=1, username="Scaryseller"),
        handler=SimpleNamespace(
            send_to_buyer=lambda chat_id, text: sent.append((chat_id, text))),
        refund=lambda order_id: sent.append(("refund", order_id)),
        cached_lots=lambda: [{"id": 111, "subcategory_id": 55}],
        set_lot_price=lambda lot_id, price: sent.append(
            ("price", lot_id, price)),
    )
    native.sent = sent  # type: ignore[attr-defined]
    return native, config, notes


def order(**kw):
    base = dict(id="ORD1", status="PAID", chat_id=999,
                buyer_username="buyer", buyer_id=7, price=500.0,
                title="Алмазы", order_secrets=None)
    base.update(kw)
    return SimpleNamespace(**base)


class NativeModulesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.native, self.config, self.notes = make_native(self.tmp)

    def test_confirm_reminder_queue_and_send(self):
        self.native.set_setting("confirm_reminder", "enabled", True)
        # ИИ-проверка чата (1.9.44) — сценарии в test_v1944.
        self.native.set_setting("confirm_reminder", "ai_check", False)
        self.native.on_new_order(order())
        self.assertIn("ORD1", self.native.state["confirm_queue"])
        # Срок наступил, заказ всё ещё PAID.
        self.native.engine.account.get_order = lambda oid: order()
        self.native._due_confirm_reminders(time.time() + 13 * 3600)
        self.assertEqual(len(self.native.sent), 1)
        self.assertIn("не подтверждён", self.native.sent[0][1])
        self.assertNotIn("ORD1", self.native.state["confirm_queue"])

    def test_confirm_reminder_cancelled_on_close(self):
        self.native.set_setting("confirm_reminder", "enabled", True)
        self.native.on_new_order(order())
        self.native.on_order_status(order(status="CLOSED"))
        self.assertNotIn("ORD1", self.native.state["confirm_queue"])

    def test_confirm_reminder_skips_closed_order(self):
        self.native.set_setting("confirm_reminder", "enabled", True)
        self.native.on_new_order(order())
        self.native.engine.account.get_order = \
            lambda oid: order(status="CLOSED")
        self.native._due_confirm_reminders(time.time() + 13 * 3600)
        self.assertEqual(self.native.sent, [])

    def test_review_reminder_repeat_and_stop_on_review(self):
        self.native.set_setting("review_reminder", "enabled", True)
        self.native.set_setting("review_reminder", "attempts", 2)
        self.native.on_order_status(order(status="CLOSED"))
        self.assertIn("ORD1", self.native.state["review_queue"])
        self.native.engine.account.get_order = \
            lambda oid: SimpleNamespace(review=None)
        self.native._due_review_reminders(time.time() + 25 * 3600)
        self.assertEqual(len(self.native.sent), 1)
        # Отзыв появился — очередь снимается событием отзыва.
        self.native.on_review(SimpleNamespace(order_id="ORD1", stars=5,
                                              author="buyer"))
        self.assertNotIn("ORD1", self.native.state["review_queue"])

    def test_blacklist_refund_safe_defaults(self):
        # По умолчанию выключено: заказ из ЧС не возвращается сам.
        self.config.section("blacklist")["usernames"] = ["buyer"]
        self.native.on_new_order(order())
        self.assertEqual(self.native.sent, [])
        # Включено, но потолок не задан — тоже не трогаем деньги.
        self.native.set_setting("auto_refund", "enabled", True)
        self.native.set_setting("auto_refund", "blacklist_refund", True)
        self.native.on_new_order(order(id="ORD2"))
        self.assertEqual(self.native.sent, [])
        # Потолок задан — возврат + сообщение, идемпотентно.
        self.native.set_setting("auto_refund", "blacklist_max_amount", 1000)
        self.native.on_new_order(order(id="ORD3"))
        self.native.on_new_order(order(id="ORD3"))
        refunds = [s for s in self.native.sent if s[0] == "refund"]
        self.assertEqual(refunds, [("refund", "ORD3")])

    def test_add_blacklist_for_low_review(self):
        self.native.set_setting("auto_refund", "enabled", True)
        self.native.set_setting("auto_refund", "add_blacklist_max_stars", 4)
        self.native.on_review(SimpleNamespace(order_id="X", stars=2,
                                              author="badbuyer"))
        self.assertIn("badbuyer",
                      self.config.section("blacklist")["usernames"])
        self.native.on_review(SimpleNamespace(order_id="Y", stars=5,
                                              author="goodbuyer"))
        self.assertNotIn("goodbuyer",
                         self.config.section("blacklist")["usernames"])

    def test_sras_parse_and_diff(self):
        html_doc = """
        <table><tr><td><a href="https://funpay.com/lots/948/">Алмазы</a></td>
        <td>3 ⭐</td></tr>
        <tr><td><a href="/chips/12/">Чипы</a></td><td>4</td></tr></table>"""
        self.assertEqual(parse_sras_html(html_doc),
                         {"lots/948": 3, "chips/12": 4})
        self.assertEqual(parse_sras_html("<p>нет ограничений</p>"), {})

    def test_old_orders_and_stats(self):
        now = time.time()
        from datetime import datetime, timezone
        def sale(id_, hours, status="PAID", price=100):
            return SimpleNamespace(
                id=id_, status=status, price=price, currency="₽",
                buyer_username="buyer",
                date=datetime.fromtimestamp(now - hours * 3600,
                                            tz=timezone.utc))
        self.native.engine.account.get_sales = lambda **kw: (
            None, [sale("A", 30), sale("B", 2), sale("C", 50, "REFUNDED")],
            "ru", {})
        text = self.native.old_orders_text()
        self.assertIn("#A", text)
        self.assertNotIn("#B", text)
        stats = self.native.full_stats_text()
        self.assertIn("Полная статистика", stats)

    def test_price_optimizer_notify_mode_does_not_change_price(self):
        self.native.save_price_rules({"111": {
            "active": True, "triggers": "60 алмазов", "min_price": 90,
            "subcategory_id": 948,
            "max_price": 99999, "min_rating": 3, "skip_no_rating": True,
            "price_step": 0.01, "rounding": 0.01}})
        self.native.set_setting("price_optimizer", "enabled", True)
        seller = lambda id_, stars=5, online=True: SimpleNamespace(  # noqa: E731
            id=id_, stars=stars, online=online)
        public = [
            SimpleNamespace(id=111, price=120.0, description="60 алмазов",
                            seller=seller(1)),
            SimpleNamespace(id=222, price=100.0, description="60 алмазов",
                            seller=seller(2)),
            SimpleNamespace(id=333, price=80.0, description="60 алмазов",
                            seller=seller(3, stars=1)),  # рейтинг ниже 3
            SimpleNamespace(id=444, price=70.0, description="другой товар",
                            seller=seller(4)),
        ]
        self.native._public_lots = lambda sub_id: public
        # Коэффициент СБП раздела = 1.0 (цена покупателя = базовая).
        self.native.engine.account.calc = lambda *a, **kw: SimpleNamespace(
            methods=[SimpleNamespace(name="СБП (оплата по QR)",
                                     price=1000.0, currency="₽")])
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 0)   # режим уведомлений
        self.assertEqual(stats["notified"], 1)
        self.assertTrue(any("99.99" in text for text, _ in self.notes))
        # Автоцены: цена меняется, но не ниже пола.
        self.native.set_setting("price_optimizer", "mode", "auto")
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        self.assertIn(("price", 111, 99.99), self.native.sent)

    def test_target_price_floor_and_cap(self):
        rule = {"min_price": 95, "max_price": 99999, "price_step": 0.01,
                "rounding": 0.01}
        self.assertEqual(target_price(90.0, rule, 120.0), 95.0)
        self.assertIsNone(target_price(100.0, rule, 99.99))
        self.assertIsNone(target_price(None, rule, 120.0))
        # 1.9.0: «|» — альтернативы OR по логике Maxim.
        self.assertTrue(trigger_matches("60 алмазов | 60 diamonds",
                                        "60 алмазов ML"))
        self.assertTrue(trigger_matches("60 алмазов | 60 diamonds",
                                        "60 diamonds"))
        self.assertFalse(trigger_matches("60 алмазов | 60 diamonds",
                                         "50 алмазов"))

    def test_allow_system_rule_roundtrip(self):
        rule = AutoResponseRule.from_dict({
            "trigger": "вернул деньги", "mode": "contains",
            "response": "ok", "allow_system": True})
        self.assertTrue(rule.allow_system)
        self.assertTrue(rule.to_dict()["allow_system"])
        self.assertTrue(rule.matches(
            "Продавец Scaryseller вернул деньги покупателю"))

    def test_state_persists(self):
        self.native.set_setting("confirm_reminder", "enabled", True)
        self.native.on_new_order(order())
        again, _, _ = make_native(self.tmp)
        self.assertIn("ORD1", again.state["confirm_queue"])


if __name__ == "__main__":
    unittest.main()
