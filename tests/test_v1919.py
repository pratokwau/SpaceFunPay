"""1.9.20: базовая цена округляется вверх, мин. прибыль не проседает."""
import unittest

from spacefunpay import __version__
from spacefunpay.native_modules import (
    buyer_to_base_price, purchase_floor_breakdown)


class TestCeilBasePrice(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.43")

    def test_maxim_example_profit_not_below_min(self):
        # Закуп 100, прибыль 0.01, комиссия 3%, ставка 1.1609,
        # без кэшбека. Было: базовая 103.102 → прибыль 0.00894.
        b = purchase_floor_breakdown(100, 1.1609, min_profit=0.01,
                                     fee_percent=3,
                                     cashback_applies=False)
        self.assertEqual(b["base_needed"], 103.104)
        profit = b["base_needed"] * 0.97 - 100
        self.assertGreaterEqual(profit, 0.01)
        # Пол по СБП не ниже базовой × ставка, округлён вверх.
        self.assertGreaterEqual(b["floor"], b["base_needed"] * 1.1609)
        # Конвертация пола обратно в базовую прибыль не съедает.
        base = buyer_to_base_price(b["floor"], 1.1609)
        self.assertGreaterEqual(base * 0.97 - 100, 0.01)

    def test_buyer_to_base_ceils_thousandths(self):
        self.assertEqual(buyer_to_base_price(119.69, 1.1609), 103.102)
        # Точное деление не уезжает на тысячную вверх из-за float.
        self.assertEqual(buyer_to_base_price(103.104 * 1.1609, 1.1609),
                         103.104)


if __name__ == "__main__":
    unittest.main()
