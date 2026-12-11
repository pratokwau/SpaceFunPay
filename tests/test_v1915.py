"""1.9.15: счётчики кэшбека и блокировка игры во второй группе."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
PanelBase = _h.PanelBase
DempingBase = _h.DempingBase

from spacefunpay import __version__  # noqa: E402


class TestVersion(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.28")


class TestCashbackLock(DempingBase):
    def test_game_locked_in_other_group(self):
        self.assertTrue(
            self.native.toggle_cashback_game("cashback_games", 129))
        # В другой группе выбрать нельзя, группа не меняется.
        self.assertFalse(
            self.native.toggle_cashback_game("cashback_no_games", 129))
        self.assertEqual(self.native.cashback_group_of(129),
                         "cashback_games")
        cfg = self.native.settings("price_optimizer")
        self.assertEqual(cfg["cashback_games"], ["129"])
        self.assertEqual(cfg["cashback_no_games"], [])


class TestCashbackCounters(PanelBase):
    def test_stale_none_not_counted_and_lock_mark(self):
        # Правила одной игры 129; в конфиге устаревшее «none»
        # в группе «не применяется» (как после удаления GXP).
        self.native.save_price_rules({"111": {"subcategory_id": 1425}})
        self.engine.cached_lots = lambda: [
            {"id": 111, "category_id": 129,
             "category_name": "Mobile Legends",
             "subcategory_id": 1425, "active": True}]
        self.native.set_setting("price_optimizer", "cashback_games",
                                ["129"])
        self.native.set_setting("price_optimizer", "cashback_no_games",
                                ["none"])
        self.panel._show_demp_cashback(1)
        buttons = [t for t, _ in self.last_buttons()]
        self.assertTrue(any("применяется: выбрано 1 из 1" in b
                            for b in buttons), buttons)
        self.assertTrue(any("не применяется: выбрано 0 из 1" in b
                            for b in buttons), buttons)
        # В списке «не применяется» игра 129 заблокирована 🔒.
        self.panel._show_demp_cashback_games(1, "cashback_no_games")
        buttons = [t for t, _ in self.last_buttons()]
        self.assertTrue(any(b.startswith("🔒") for b in buttons),
                        buttons)
        self.assertIn("Выбрано 0 из 1", self.last_text())


if __name__ == "__main__":
    unittest.main()
