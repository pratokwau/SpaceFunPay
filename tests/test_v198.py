"""1.9.8/1.9.12: выбор игр кэшбека — только игры из демпинга."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
PanelBase = _h.PanelBase

from spacefunpay import __version__  # noqa: E402


class TestCashbackGamesList(PanelBase):
    def setUp(self):
        super().setUp()
        # Импортированные правила: названия игры в правиле нет.
        self.native.save_price_rules({
            "111": {"active": True, "triggers": "300 gold",
                    "min_price": 100.0},
            "222": {"active": True, "triggers": "60 алмазов",
                    "min_price": 50.0},
            "333": {"active": True, "triggers": "100 BC",
                    "min_price": 10.0},
        })
        # Кэш лотов: 111 и 222 находятся, 333 — нет («Без игры»),
        # плюс игра из кэша без правил — в выборе её быть не должно.
        self.engine.lots_cache.upsert_lots([
            {"id": 111, "title": "300 gold", "price": 234.0,
             "active": True, "category_id": 129,
             "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы"},
            {"id": 222, "title": "60 алмазов", "price": 100.0,
             "active": True, "category_id": 129,
             "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы"},
            {"id": 444, "title": "Аккаунт", "price": 500.0,
             "active": False, "category_id": 351,
             "category_name": "Black Russia",
             "subcategory_id": 900, "subcategory_name": "Аккаунты"},
        ])

    def test_version(self):
        self.assertEqual(__version__, "1.9.42")

    def test_games_only_from_demping(self):
        games = self.panel._cashback_games_list()
        self.assertEqual(games["129"]["name"], "Mobile Legends")
        self.assertEqual(games["129"]["total"], 2)
        # Игра из кэша лотов без правил демпинга не показывается.
        self.assertNotIn("351", games)
        self.assertEqual(games["none"]["total"], 1)
        self.assertEqual(len(games), 2)

    def test_screen_labels_and_counters(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("nat:demp_cashback"))
        labels = [t for t, _d in self.last_buttons()]
        self.assertTrue(any(
            "Игры, где кэшбек применяется: выбрано 0 из 2" in t
            for t in labels), labels)
        self.assertTrue(any(
            "Игры, где кэшбек не применяется: выбрано 0 из 2" in t
            for t in labels), labels)
        self.assertFalse(any("без изменения цены" in t
                             for t in labels), labels)

    def test_select_and_unselect_updates_counter(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        self.panel._handle_callback(self.call("nat:demp_cashback"))
        self.panel._handle_callback(
            self.call("nat:demp_cb_games:cashback_games:0"))
        labels = [t for t, _d in self.last_buttons()]
        self.assertTrue(any("Mobile Legends" in t for t in labels),
                        labels)
        self.assertFalse(any("Black Russia" in t for t in labels),
                         labels)
        self.assertIn("Выбрано 0 из 2", self.last_text())
        # Выбор игры.
        self.panel._handle_callback(
            self.call("nat:demp_cb_toggle:cashback_games:129:0"))
        self.assertEqual(self.native.cashback_group_of(129),
                         "cashback_games")
        self.assertIn("Выбрано 1 из 2", self.last_text())
        # Назад — счётчик на экране кэшбека обновился.
        self.panel._handle_callback(self.call("panel:back"))
        labels = [t for t, _d in self.last_buttons()]
        self.assertTrue(any(
            "кэшбек применяется: выбрано 1 из 2" in t
            for t in labels), labels)
        # Снятие повторным тапом.
        self.panel._handle_callback(
            self.call("nat:demp_cb_games:cashback_games:0"))
        self.panel._handle_callback(
            self.call("nat:demp_cb_toggle:cashback_games:129:0"))
        self.assertIsNone(self.native.cashback_group_of(129))
        self.assertIn("Выбрано 0 из 2", self.last_text())


if __name__ == "__main__":
    unittest.main()
