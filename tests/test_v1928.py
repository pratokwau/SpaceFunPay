"""1.9.28: тумблер «🔔 Уведомления демпинга» на главном экране демпинга.

Выключено — цены меняются как раньше, но уведомлений об изменении
цены и о смене ставки СБП нет ни в General, ни в личку.
"""
from __future__ import annotations

import importlib.util
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
DempingBase = _h.DempingBase
PanelBase = _h.PanelBase
lot = _h.lot
seller = _h.seller

from spacefunpay import __version__  # noqa: E402


class TestDempingNotifyToggle(DempingBase):
    def setUp(self):
        super().setUp()
        self.group = []
        self.native.group_notify = \
            lambda text: self.group.append(text) or True
        self.native.engine.cached_lots = lambda: [{
            "id": 111, "title": "300 gold", "price": 258.44,
            "active": True, "category_name": "Mobile Legends",
            "subcategory_name": "Алмазы", "subcategory_id": 1425}]
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native._public_lots = lambda sub: [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(222, 250.0, "300 gold",
                seller(2, stars=5, username="rival")),
        ]

    def test_version(self):
        self.assertEqual(__version__, "1.9.38")

    def test_default_on_notification_sent(self):
        # По умолчанию уведомления включены.
        self.assertTrue(self.native.settings(
            "price_optimizer").get("notify_admin", True))
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.group), 1)
        self.assertIn("Обновил лот:", self.group[0])

    def test_off_price_changes_silently(self):
        self.native.set_setting("price_optimizer", "notify_admin", False)
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)   # цена реально изменена
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.group, [])        # в General тишина
        self.assertEqual(self.notes, [])        # в личку тишина

    def test_off_sbp_rate_change_silent(self):
        self.native.set_setting("price_optimizer", "notify_admin", False)
        self.native.engine.account.calc = lambda _t, sub_id, price=1000: \
            SimpleNamespace(methods=[SimpleNamespace(
                name="СБП (оплата по QR)", price=price * 1.15,
                currency="₽")])
        self.native.save_price_rules({"111": self.rule(
            min_price=220.0, min_base_price=200.0)})
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.10, "at": time.time() - 3700}}
        stats = self.native.refresh_sbp_rates()
        self.assertEqual(stats["changed"], 1)   # ставка пересчитана
        self.assertEqual(self.group, [])
        self.assertEqual(self.notes, [])


class TestDempingNotifyPanel(PanelBase):
    def test_toggle_on_main_demping_screen(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        labels = [text for text, _data in self.last_buttons()]
        self.assertTrue(any("🔔 Уведомления демпинга: вкл" in text
                            for text in labels), labels)
        # Выключаем кнопкой — состояние в конфиге, экран обновился.
        self.panel._handle_callback(self.call("nat:price_notify"))
        self.assertFalse(self.native.settings(
            "price_optimizer").get("notify_admin"))
        labels = [text for text, _data in self.last_buttons()]
        self.assertTrue(any("🔔 Уведомления демпинга: выкл" in text
                            for text in labels), labels)
        # Включаем обратно.
        self.panel._handle_callback(self.call("nat:price_notify"))
        self.assertTrue(self.native.settings(
            "price_optimizer").get("notify_admin"))


if __name__ == "__main__":
    unittest.main()
