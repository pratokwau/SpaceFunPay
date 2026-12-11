"""1.9.9: третья группа кэшбека убрана."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
PanelBase = _h.PanelBase

from spacefunpay import __version__  # noqa: E402
from spacefunpay.config import Config  # noqa: E402


class TestCashbackTwoGroups(PanelBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.43")

    def test_old_config_with_frozen_group_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "panel_version": 190,
                "native": {"price_optimizer": {
                    "cashback_games": ["129"],
                    "cashback_frozen_games": ["200"],
                }},
            }), encoding="utf-8")
            config = Config.load(path)
            price = config.section("native")["price_optimizer"]
            self.assertEqual(price["cashback_games"], ["129"])
            self.assertNotIn("cashback_frozen_games", price)

    def test_cashback_screen_has_only_two_groups(self):
        self.native.set_setting(
            "price_optimizer", "cashback_frozen_games", ["129"])
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("nat:demp_cashback"))
        labels = [t for t, _d in self.last_buttons()]
        buttons = [d for _t, d in self.last_buttons()]
        self.assertTrue(any("кэшбек применяется" in t for t in labels))
        self.assertTrue(any("кэшбек не применяется" in t for t in labels))
        self.assertFalse(any("без изменения цены" in t for t in labels))
        self.assertNotIn("nat:demp_cb_games:cashback_frozen_games:0",
                         buttons)
        # Старая кнопка из прежнего сообщения не падает и ведёт
        # обратно на экран кэшбека.
        self.panel._handle_callback(
            self.call("nat:demp_cb_games:cashback_frozen_games:0"))
        self.assertIn("Кэшбек в демпинге", self.last_text())


if __name__ == "__main__":
    unittest.main()
