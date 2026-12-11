"""1.9.14: демпинг только включённых лотов."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
DempingBase = _h.DempingBase
PanelBase = _h.PanelBase
lot = _h.lot
seller = _h.seller

from spacefunpay import __version__  # noqa: E402


class TestOnlyEnabledLots(DempingBase):
    def setUp(self):
        super().setUp()
        self.group = []
        self.native.group_notify = \
            lambda text: self.group.append(text) or True
        self.public_calls = []

    def public(self, sub):
        self.public_calls.append(sub)
        return [
            lot(222, 250.0, "300 gold", seller(2, stars=5,
                                               username="rival")),
        ]

    def cache(self, lots):
        self.native.engine.cached_lots = lambda: lots

    def test_version(self):
        self.assertEqual(__version__, "1.9.27")

    def test_deactivated_skipped_in_both_modes(self):
        self.cache([{"id": 111, "title": "300 gold", "price": 258.44,
                     "active": False, "subcategory_id": 1425}])
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native._public_lots = self.public
        # Режим уведомлений: ни «изменил бы», ни запроса раздела.
        stats = self.native.price_cycle()
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["checked"], 0)
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(self.group, [])
        self.assertEqual(self.notes, [])
        self.assertEqual(self.public_calls, [])
        # Автоцены: цена не меняется.
        self.native.set_setting("price_optimizer", "mode", "auto")
        stats = self.native.price_cycle()
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.group, [])

    def test_enabled_lot_is_demped(self):
        self.cache([{"id": 111, "title": "300 gold", "price": 258.44,
                     "active": True, "category_name": "Mobile Legends",
                     "subcategory_name": "Алмазы",
                     "subcategory_id": 1425}])
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native._public_lots = lambda sub: [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(222, 250.0, "300 gold", seller(2, stars=5,
                                               username="rival")),
        ]
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.group), 1)

    def test_unknown_activity_not_demped(self):
        # Лота нет в кэше и нет в публичном списке — вслепую не демпим.
        self.cache([])
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native._public_lots = self.public
        stats = self.native.price_cycle()
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.group, [])

    def test_unknown_but_visible_in_public_is_demped(self):
        # Нет в кэше, но виден в публичном списке раздела — включён.
        self.cache([])
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native._public_lots = lambda sub: [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(222, 250.0, "300 gold", seller(2, stars=5,
                                               username="rival")),
        ]
        stats = self.native.price_cycle()
        self.assertEqual(stats["notified"], 1)
        self.assertEqual(len(self.group), 1)


class TestPanelMarks(PanelBase):
    def setUp(self):
        super().setUp()
        self.engine.lots_cache.upsert_lots([
            {"id": 111, "title": "300 gold on", "price": 234.0,
             "active": True, "category_id": 129,
             "category_name": "Mobile Legends", "subcategory_id": 1425,
             "subcategory_name": "Алмазы"},
            {"id": 112, "title": "300 gold off", "price": 234.0,
             "active": False, "category_id": 129,
             "category_name": "Mobile Legends", "subcategory_id": 1425,
             "subcategory_name": "Алмазы"},
        ])
        rule = {"active": True, "triggers": "300 gold", "min_price": 0,
                "subcategory_id": 1425, "title": "300 gold"}
        self.native.save_price_rules({"111": dict(rule),
                                      "112": dict(rule),
                                      "113": dict(rule)})

    def test_section_list_marks(self):
        self.panel._handle_callback(self.call("nat:demp_section:129:1425:0"))
        text = self.last_text()
        labels = [t for t, _d in self.last_buttons()]
        self.assertTrue(any(l.startswith("🟢 #111") for l in labels),
                        labels)
        self.assertTrue(any(l.startswith("🔴 #112")
                            and "демпинг пропускает" in l
                            for l in labels), labels)
        self.assertIn("деактивировано: 🔴1", text)
        # Лот без кэша — в «Без игры», там ❔ и пометка пропуска.
        self.panel._handle_callback(self.call("nat:demp_section:none:1425:0"))
        labels = [t for t, _d in self.last_buttons()]
        self.assertTrue(any(l.startswith("❔ #113")
                            and "демпинг пропускает" in l
                            for l in labels), labels)
        self.assertIn("активность неизвестна: ❔1", self.last_text())

    def test_rule_screen_activity_lines(self):
        self.panel._handle_callback(self.call("nat:demp_rule:112"))
        text = self.last_text()
        self.assertIn("🔴 Лот деактивирован на FunPay — демпинг его "
                      "пропускает.", text)
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        text = self.last_text()
        self.assertIn("🟢 Лот включён на FunPay", text)
        self.panel._handle_callback(self.call("nat:demp_rule:113"))
        text = self.last_text()
        self.assertIn("❔ Активность лота неизвестна", text)


if __name__ == "__main__":
    unittest.main()
