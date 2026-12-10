"""1.9.11: в лоте демпинга только ввод закупа, цена продажи текстом."""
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
PanelBase = _h.PanelBase

from spacefunpay import __version__  # noqa: E402


class TestPurchaseOnlyInput(PanelBase):
    def setUp(self):
        super().setUp()
        self.engine.lots_cache.upsert_lots([
            {"id": 111, "title": "300 gold", "price": 234.0,
             "active": True, "category_id": 129,
             "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы"},
        ])
        self.native.save_price_rules({"111": {
            "active": True, "triggers": "300 gold",
            "min_price": 0, "min_base_price": 0,
            "purchase_price": 100.0,
            "max_price": 99999, "price_step": 0.01, "rounding": 0.01,
            "min_rating": 0, "skip_no_rating": True,
            "outbid_offline": False, "subcategory_id": 1425,
            "title": "300 gold"}})
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.16, "at": time.time()}}
        self.native.toggle_cashback_game("cashback_games", 129)
        self.native.set_setting("price_optimizer", "cashback_mode", "with")
        self.native.set_setting("price_optimizer", "min_profit", 10)

    def test_version(self):
        self.assertEqual(__version__, "1.9.16")

    def test_no_sale_price_button_sale_price_is_text(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        text = self.last_text()
        buttons = self.last_buttons()
        callbacks = [d for _t, d in buttons]
        # Кнопки ввода цены продажи/минимальной цены нет.
        self.assertNotIn("nat:demp_r_edit:111:min_price", callbacks)
        self.assertFalse(any("💵 Цена:" in t for t, _d in buttons))
        # Единственная кнопка ввода цены — закуп.
        self.assertIn("nat:demp_r_edit:111:purchase_price", callbacks)
        self.assertTrue(any("🛒 Цена закупа: 100.00 ₽" in t
                            for t, _d in buttons))
        # Цена продажи и мин по СБП — только текстом в разборе.
        self.assertIn("🛒 Цена закупа без кэшбека: 100.00 ₽", text)
        self.assertIn("🏷 Цена продажи (базовая): 112.37 ₽", text)
        self.assertIn("🛡 Итоговый мин по СБП: 130.35 ₽", text)

    def test_purchase_input_updates_sale_price_text(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        self.panel._handle_callback(
            self.call("nat:demp_r_edit:111:purchase_price"))
        self.assertIn("Цена закупа", self.last_text())
        message = SimpleNamespace(
            text="200", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(
            message, self.panel._pending[111])
        rule = self.native.price_rules()["111"]
        self.assertEqual(rule["purchase_price"], 200.0)
        text = self.last_text()
        # (200 − 2 + 10) / 0.97 = 214.43; ×1.16 = 248.74.
        self.assertIn("🏷 Цена продажи (базовая): 214.43 ₽", text)
        self.assertIn("🛡 Итоговый мин по СБП: 248.74 ₽", text)

    def test_no_purchase_hint_and_legacy_floor(self):
        rule = self.native.price_rules()["111"]
        rule["purchase_price"] = 0
        rule["min_base_price"] = 200.0
        rule["min_price"] = 232.0
        self.native.save_price_rules({"111": rule})
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        text = self.last_text()
        self.assertIn("Цена закупа: не задана", text)
        self.assertIn("🏷 Цена продажи (базовая): 200.00 ₽", text)
        self.assertIn("🛡 Мин. цена по СБП: 243.60 ₽", text)
        callbacks = [d for _t, d in self.last_buttons()]
        self.assertNotIn("nat:demp_r_edit:111:min_price", callbacks)
        self.assertIn("nat:demp_r_edit:111:purchase_price", callbacks)


if __name__ == "__main__":
    unittest.main()
