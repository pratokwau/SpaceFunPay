"""1.9.1: ставка СБП по категориям, ежечасная перепроверка, иерархия."""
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


def calc_with(coefs):
    """calc(): ставка зависит от категории (subcategory_id)."""
    def calc(_type, sub_id, price=1000):
        coef = coefs[int(sub_id)]
        return SimpleNamespace(methods=[
            SimpleNamespace(name="СБП (оплата по QR)",
                            price=price * coef, currency="₽")])
    return calc


class TestSbpRates(DempingBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.15")

    def test_rate_differs_by_category_and_plain_price_input(self):
        # Maxim указывает просто цену, пол по СБП ставит бот по ставке
        # именно категории лота.
        self.native.engine.account.calc = calc_with({1425: 1.08, 999: 1.20})
        self.native.save_price_rules({
            "111": self.rule(subcategory_id=1425),
            "112": self.rule(subcategory_id=999),
        })
        rule = self.native.set_rule_min_base_price("111", 200)
        self.assertEqual(rule["min_base_price"], 200)
        self.assertAlmostEqual(rule["min_price"], 216.0, places=2)
        rule = self.native.set_rule_min_base_price("112", 200)
        self.assertAlmostEqual(rule["min_price"], 240.0, places=2)

    def test_hourly_refresh_recalculates_floor_both_ways_and_dedup(self):
        coefs = {1425: 1.10}
        self.native.engine.account.calc = calc_with(coefs)
        self.native.save_price_rules({"111": self.rule(
            min_price=220.0, min_base_price=200.0)})
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.10, "at": time.time() - 3700}}
        # Ставка та же: пол не меняется, уведомления нет.
        stats = self.native.refresh_sbp_rates()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(self.notes, [])
        # Ставка выросла: пол по СБП вырос от просто цены.
        coefs[1425] = 1.15
        stats = self.native.refresh_sbp_rates()
        self.assertEqual(stats["changed"], 1)
        self.assertAlmostEqual(
            self.native.price_rules()["111"]["min_price"], 230.0, places=2)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("Ставка СБП изменилась", self.notes[0])
        # Та же ставка ещё раз: дедуп, второго уведомления нет.
        self.native.refresh_sbp_rates()
        self.assertEqual(len(self.notes), 1)
        # Ставка упала: пол уменьшился.
        coefs[1425] = 1.05
        self.native.refresh_sbp_rates()
        self.assertAlmostEqual(
            self.native.price_rules()["111"]["min_price"], 210.0, places=2)
        self.assertEqual(len(self.notes), 2)

    def test_migration_preserves_effective_floor(self):
        # Существующее правило: пол 116.41 в шкале цены покупателя,
        # базовой цены нет. Миграция не двигает эффективный пол.
        self.native.engine.account.calc = calc_with({1425: 1.08})
        self.native.save_price_rules({"111": self.rule(min_price=116.41)})
        stats = self.native.refresh_sbp_rates()
        self.assertEqual(stats["migrated"], 1)
        rule = self.native.price_rules()["111"]
        self.assertAlmostEqual(rule["min_price"], 116.41, places=2)
        self.assertAlmostEqual(rule["min_base_price"], 116.41 / 1.08,
                               places=3)
        self.assertAlmostEqual(
            self.native.effective_min_price(rule, 1.08), 116.41, places=2)
        # Дальше пол ведётся от базовой цены: ставка выросла — пол вырос.
        self.native.engine.account.calc = calc_with({1425: 1.10})
        self.native.refresh_sbp_rates()
        self.assertAlmostEqual(
            self.native.price_rules()["111"]["min_price"],
            round(116.41 / 1.08 * 1.10, 2), places=2)

    def test_tick_checks_rates_hourly(self):
        calls = []
        self.native.refresh_sbp_rates = lambda now=None: calls.append(now)
        self.native._last_price_cycle = time.time()
        now = time.time()
        self.native.tick(now=now)
        self.native.tick(now=now + 1800)
        self.assertEqual(len(calls), 1)  # второй раз — ещё не час
        self.native.tick(now=now + 3601)
        self.assertEqual(len(calls), 2)

    def test_429_backoff_stops_refresh(self):
        def calc(_t, _s, price=1000):
            raise RuntimeError("429 Too Many Requests")
        self.native.engine.account.calc = calc
        self.native.save_price_rules({"111": self.rule()})
        stats = self.native.refresh_sbp_rates()
        self.assertEqual(stats["errors"], 1)
        self.assertGreater(self.native.state["sbp_backoff_until"],
                           time.time())
        # В бэкоффе повторная проверка ничего не запрашивает.
        stats = self.native.refresh_sbp_rates()
        self.assertEqual(stats["categories"], 0)

    def test_price_cycle_floor_follows_current_rate(self):
        # Ставка сменилась между ежечасными проверками: цикл демпинга
        # считает пол от просто цены по свежей ставке категории.
        self.native.engine.account.calc = calc_with({1425: 1.20})
        self.native.save_price_rules({"111": self.rule(
            min_price=220.0, min_base_price=200.0)})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native._public_lots = lambda sub: [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(222, 100.0, "300 gold", seller(2, stars=5)),
        ]
        self.native.price_cycle()
        _lot_id, base_price = self.sent[0]
        # Пол по СБП = 200 * 1.20 = 240, базовая цена лота = 200.
        self.assertAlmostEqual(base_price, 200.0, places=2)


class TestDempingHierarchy(PanelBase):
    def test_game_section_lot_navigation_and_back_stack(self):
        self.engine.lots_cache.upsert_lots([
            {"id": 111, "title": "300 gold", "price": 234.0, "active": True,
             "category_id": 129, "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы"},
            {"id": 112, "title": "60 алмазов", "price": 100.0,
             "active": True, "category_id": 129,
             "category_name": "Mobile Legends",
             "subcategory_id": 948, "subcategory_name": "Донат"},
        ])
        rule = {"active": True, "triggers": "300 gold",
                "min_price": 216.0, "min_base_price": 200.0,
                "max_price": 99999, "price_step": 0.01, "rounding": 0.01,
                "min_rating": 4, "skip_no_rating": True,
                "outbid_offline": False, "subcategory_id": 1425,
                "title": "300 gold"}
        self.native.save_price_rules({
            "111": rule,
            "112": dict(rule, subcategory_id=948, title="60 алмазов"),
        })
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.08, "at": time.time()}}
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        buttons = self.last_buttons()
        self.assertTrue(any("Mobile Legends" in t and "🟢2" in t
                            for t, _d in buttons))
        self.assertTrue(any("Добавить все мои лоты" in t
                            for t, _d in buttons))
        self.assertTrue(any("Шаблон" in t for t, _d in buttons))
        # Игра → разделы.
        self.panel._handle_callback(self.call("nat:demp_game:129:0"))
        self.assertIn("Mobile Legends", self.last_text())
        buttons = [t for t, _d in self.last_buttons()]
        self.assertTrue(any("Алмазы" in t for t in buttons))
        self.assertTrue(any("Донат" in t for t in buttons))
        # Раздел → лоты, ставка категории видна.
        self.panel._handle_callback(
            self.call("nat:demp_section:129:1425:0"))
        self.assertIn("Алмазы", self.last_text())
        self.assertIn("+8.00%", self.last_text())
        self.assertTrue(any("#111" in t for t, _d in self.last_buttons()))
        # Лот: просто цена, ставка, мин по СБП.
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        text = self.last_text()
        self.assertIn("Цена продажи (базовая): 200.00 ₽", text)
        self.assertIn("+8.00%", text)
        self.assertIn("Мин. цена по СБП: 216.00 ₽", text)
        # Назад по стеку: раздел → игра → демпинг.
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Алмазы", self.last_text())
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Mobile Legends", self.last_text())
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Демпинг цен", self.last_text())


if __name__ == "__main__":
    unittest.main()
