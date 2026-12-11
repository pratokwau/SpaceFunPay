"""1.9.20: демпинг игнорирует конкурентов ниже пола, цель — первый
выше пола; уведомление коротко блоками."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
DempingBase = _h.DempingBase
lot = _h.lot
seller = _h.seller

from spacefunpay import __version__  # noqa: E402
from spacefunpay.native_modules import (  # noqa: E402
    choose_competitor, target_price)


def priced(price):
    return SimpleNamespace(price=price)


class TestVersion(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.28")


class TestChooseCompetitor(unittest.TestCase):
    def test_below_floor_ignored_first_above_is_target(self):
        # Пример Maxim: пол 118.49, конкуренты ниже игнорируются.
        lots = [priced(118.00), priced(118.01), priced(118.06),
                priced(119.69)]
        best, ignored = choose_competitor(lots, 118.49)
        self.assertEqual(best.price, 119.69)
        self.assertEqual(ignored, 3)

    def test_all_below_floor_no_target(self):
        best, ignored = choose_competitor(
            [priced(100.0), priced(118.49)], 118.49)
        self.assertIsNone(best)
        self.assertEqual(ignored, 2)

    def test_no_floor_cheapest_as_before(self):
        best, ignored = choose_competitor(
            [priced(90.0), priced(100.0)], 0)
        self.assertEqual(best.price, 90.0)
        self.assertEqual(ignored, 0)

    def test_target_price_cases(self):
        rule = {"min_price": 118.49, "max_price": 99999,
                "price_step": 0.01, "rounding": 0.01}
        # Цель выше пола: подрезаем её, цена поднимается с пола.
        self.assertEqual(target_price(119.69, rule, 118.49), 119.68)
        # Все ниже пола: стоим на поле.
        self.assertEqual(
            target_price(None, rule, 130.0, all_below_floor=True),
            118.49)
        self.assertIsNone(
            target_price(None, rule, 118.49, all_below_floor=True))
        # Обычный случай без изменений.
        self.assertEqual(target_price(200.0, rule, 300.0), 199.99)
        # Без конкурентов поведение прежнее: к макс. цене.
        self.assertEqual(
            target_price(None, dict(rule, max_price=280.0), 250.0),
            280.0)


class TestCycleIgnoresBelowFloor(DempingBase):
    def setUp(self):
        super().setUp()
        self.group = []
        self.native.group_notify = \
            lambda text: self.group.append(text) or True
        self.native.set_setting("price_optimizer", "mode", "auto")

    def public(self, prices):
        lots = [lot(111, 118.49, "300 gold", seller(777))]
        for i, (price, name) in enumerate(prices):
            lots.append(lot(200 + i, price, "300 gold",
                            seller(10 + i, stars=5, username=name)))
        return lambda sub: lots

    def test_targets_first_above_floor_and_raises_price(self):
        self.native.save_price_rules(
            {"111": self.rule(min_price=118.49)})
        self.native._public_lots = self.public([
            (118.00, "swoln9"), (118.01, "Kaomi"),
            (118.06, "pisunTapaca"), (119.69, "zxcWENDY")])
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        # Цель 119.68 по СБП; базовая пересчитана коэффициентом.
        _lot_id, base = self.sent[0]
        self.assertAlmostEqual(base * 1.1609, 119.68, delta=0.02)
        text = self.group[0]
        self.assertIn("Обновил лот:", text)
        self.assertIn("Было: 118.49 ₽ → Стало: <b>119.68 ₽</b>", text)
        self.assertIn("Из-за конкурента:", text)
        self.assertIn("zxcWENDY", text)
        self.assertIn("119.69 ₽", text)
        self.assertIn("Ниже мин. цены конкурентов: 3", text)

    def test_all_below_floor_stands_at_floor(self):
        self.native.save_price_rules(
            {"111": self.rule(min_price=118.49)})
        self.native._public_lots = self.public([
            (118.00, "swoln9"), (118.06, "pisunTapaca")])
        # Текущая цена уже на поле — менять нечего.
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(self.sent, [])

    def test_offline_filter_still_applies(self):
        # Оффлайн-конкурент выше пола не цель, пока правило запрещает.
        self.native.save_price_rules(
            {"111": self.rule(min_price=118.49, outbid_offline=False)})
        lots = [lot(111, 130.0, "300 gold", seller(777)),
                lot(201, 118.00, "300 gold",
                    seller(2, stars=5, username="swoln9")),
                lot(202, 119.69, "300 gold",
                    seller(3, stars=5, online=False,
                           username="zxcWENDY"))]
        self.native._public_lots = lambda sub: lots
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        _lot_id, base = self.sent[0]
        # Все подходящие ниже пола — стоим на поле 118.49.
        self.assertAlmostEqual(base * 1.1609, 118.49, delta=0.02)


if __name__ == "__main__":
    unittest.main()
