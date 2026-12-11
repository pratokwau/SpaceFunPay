"""1.9.20: кэш лотов не смешивает базовую цену и цену покупателя.

price в кэше — цена покупателя по СБП из профиля/скана, base_price —
базовая из LotFields. Раньше одно поле price писалось и туда, и туда:
фолбэк демпинга умножал цену покупателя на ставку ещё раз
(119.69 × 1.1609 = 138.95), перезаписывал ту же базовую цену и слал
ложное уведомление «Было: 138.95».
"""
from __future__ import annotations

import importlib.util
import tempfile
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
from spacefunpay.lots import LotsCache, lot_to_dict  # noqa: E402


class TestVersion(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.44")


class TestCachePriceSemantics(unittest.TestCase):
    def test_profile_upsert_keeps_base_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = LotsCache(Path(tmp) / "lots_cache.json")
            cache.upsert_lots([{
                "id": 111, "title": "Другое количество", "active": True,
                "price": 118.49, "base_price": 102.07,
                "subcategory_id": 1425}])
            # Обновление из профиля: price — цена покупателя, base_price
            # в записи нет и затираться она не должна.
            profile_lot = SimpleNamespace(
                id=111, description="Другое количество", price=119.69,
                active=True, currency="RUB", amount=1,
                subcategory=SimpleNamespace(
                    id=1425, name="Золото",
                    category=SimpleNamespace(id=1, name="Русская Рыбалка")))
            cache.upsert_lots([lot_to_dict(profile_lot, source="profile")])
            entry = cache.get_lot(111)
            self.assertEqual(entry["price"], 119.69)
            self.assertEqual(entry["base_price"], 102.07)


class TestCycleFallbackPrice(DempingBase):
    """Лот не виден в публичном списке (торговля скрыта), демпинг
    берёт текущую цену из кэша."""

    def setUp(self):
        super().setUp()
        self.group = []
        self.native.group_notify = \
            lambda text: self.group.append(text) or True
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native.save_price_rules(
            {"111": self.rule(min_price=118.49,
                              triggers="другое количество")})
        # Кэш после обновления из профиля: цена покупателя 119.69,
        # базовая 103.10 (103.10 × 1.1609 ≈ 119.69).
        cached = {"id": 111, "title": "Другое количество",
                  "active": True, "price": 119.69, "base_price": 103.10,
                  "subcategory_id": 1425,
                  "category_name": "Русская Рыбалка",
                  "subcategory_name": "Золото"}
        self.native.engine.cached_lots = lambda: [cached]

    def test_no_fictitious_rewrite_after_profile_refresh(self):
        # Конкурент 119.70, цель 119.69 — цена уже там. Раньше фолбэк
        # считал текущую как 119.69 × 1.1609 = 138.95 и «менял» цену
        # с ложным уведомлением.
        self.native._public_lots = lambda sub: [
            lot(222, 119.70, "Другое количество",
                seller(2, stars=5, username="MenzuShop"))]
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.group, [])

    def test_old_cache_without_base_price_no_multiply(self):
        # Старый кэш без base_price: price — цена покупателя как есть.
        cached = {"id": 111, "title": "Другое количество",
                  "active": True, "price": 119.69,
                  "subcategory_id": 1425}
        self.native.engine.cached_lots = lambda: [cached]
        self.native._public_lots = lambda sub: [
            lot(222, 119.70, "Другое количество",
                seller(2, stars=5, username="MenzuShop"))]
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.group, [])

    def test_old_cache_base_in_price_no_fictitious_rewrite(self):
        # До 1.9.17 set_lot_price писал базовую цену в price: в старом
        # кэше price=103.10 (базовая), base_price нет. Цель та же, что
        # прошлый цикл (price_last=119.69) — перезаписи быть не должно.
        cached = {"id": 111, "title": "Другое количество",
                  "active": True, "price": 103.10,
                  "subcategory_id": 1425}
        self.native.engine.cached_lots = lambda: [cached]
        self.native.state["price_last"] = {"111": {"price": 119.69}}
        self.native._public_lots = lambda sub: [
            lot(222, 119.70, "Другое количество",
                seller(2, stars=5, username="MenzuShop"))]
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.group, [])

    def test_normal_price_change_still_works(self):
        # Конкурент опустился до 119.00 — цель 118.99, цена меняется
        # по-настоящему, уведомление с честным «Было: 119.69».
        self.native._public_lots = lambda sub: [
            lot(222, 119.00, "Другое количество",
                seller(2, stars=5, username="MenzuShop"))]
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        _lot_id, base = self.sent[0]
        self.assertAlmostEqual(base * 1.1609, 118.99, delta=0.02)
        self.assertEqual(len(self.group), 1)
        self.assertIn("Было: 119.69 ₽ → Стало: <b>118.99 ₽</b>",
                      self.group[0])


if __name__ == "__main__":
    unittest.main()
