"""1.9.6: мин. прибыль демпинга на главном экране раздела."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
PanelBase = _h.PanelBase

from spacefunpay import __version__  # noqa: E402
from spacefunpay.native_modules import NativeModules  # noqa: E402


class TestMinProfit(PanelBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.41")

    def test_floor_with_min_profit(self):
        rule = {"min_base_price": 200.0, "min_price": 232.0}
        coef = 1.16
        # Дефолт 0 — поведение как раньше.
        self.assertEqual(
            NativeModules.effective_min_price(rule, coef), 232.0)
        # (200 + 50) * 1.16 = 290 по СБП.
        self.assertEqual(
            NativeModules.effective_min_price(rule, coef, 50), 290.0)
        # Собственный пол правила выше — действует больший.
        high = {"min_base_price": 200.0, "min_price": 500.0}
        self.assertEqual(
            NativeModules.effective_min_price(high, coef, 50), 500.0)
        # Без min_base_price цена выводится из пола по СБП.
        legacy = {"min_price": 232.0}
        self.assertEqual(
            NativeModules.effective_min_price(legacy, coef, 50), 290.0)

    def test_input_from_demping_main_screen(self):
        self.assertEqual(self.native.min_profit(), 0)
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("nat:demp_min_profit", buttons)
        self.assertIn("💵 Мин. прибыль: 0 ₽", self.last_text())
        self.panel._handle_callback(self.call("nat:demp_min_profit"))
        self.assertIn("Мин. прибыль демпинга", self.last_text())
        message = SimpleNamespace(
            text="50", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(
            message, self.panel._pending[111])
        self.assertEqual(self.native.min_profit(), 50.0)
        self.assertIn("💵 Мин. прибыль: 50 ₽", self.last_text())
        # Экран лота показывает, как пол считается с прибылью.
        self.native.save_price_rules({"111": {
            "active": True, "triggers": "300 gold",
            "min_base_price": 200.0, "min_price": 232.0,
            "max_price": 99999, "price_step": 0.01, "rounding": 0.01,
            "min_rating": 0, "skip_no_rating": True,
            "outbid_offline": False, "subcategory_id": 1425,
            "title": "300 gold"}})
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.16, "at": 9999999999}}
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        text = self.last_text()
        self.assertIn("🛡 Мин. цена по СБП: 290.00 ₽", text)
        self.assertIn("цена 200.00 + мин. прибыль 50 ₽", text)


if __name__ == "__main__":
    unittest.main()
