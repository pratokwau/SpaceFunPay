"""1.9.35: модуль Donatov — сверка цен поставщика и закуп сам.

Цены donatov.net видны без авторизации во встроенном JSON страницы
товара («packs»). Привязка лот -> slug + пакет; цена изменилась
больше порога — purchase_price правила обновляется и админу
уведомление; ошибка страницы закуп не трогает.
"""
from __future__ import annotations

import html
import tempfile
import unittest
from pathlib import Path

from spacefunpay import __version__
from spacefunpay.donatov import (Donatov, find_pack, normalize_slug,
                                 parse_packs)
from spacefunpay.schedules import ACTIONS, Scheduler

# Фикстура по реальной странице donatov.net/telegram-stars (11.12.2026):
# пакеты во встроенном JSON, в HTML кавычки экранированы &quot;.
PACKS_JSON = (
    '{"packs":[{"id":5387,"name":"50 Звезд ⭐","group":0,'
    '"price":"79.00","price_old":"104.00","in_stock":true},'
    '{"id":5389,"name":"100 Звезд ⭐","group":0,'
    '"price":"156.00","price_old":"209.00","in_stock":true},'
    '{"id":5391,"name":"250 Звезд ⭐","group":0,'
    '"price":"389.00","price_old":"529.00","in_stock":true}]}'
)
PAGE = ('<html><body><div data-page="'
        + html.escape(PACKS_JSON, quote=True)
        + '"></div></body></html>')


def page_with_price(price: str) -> str:
    return PAGE.replace('"79.00"', f'"{price}"').replace(
        "&quot;79.00&quot;", f"&quot;{price}&quot;")


class TestParse(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.37")

    def test_parse_packs_from_embedded_json(self):
        packs = parse_packs(PAGE)
        self.assertEqual([p["price"] for p in packs], [79.0, 156.0, 389.0])
        self.assertEqual([p["nominal"] for p in packs], [50.0, 100.0, 250.0])
        self.assertEqual(find_pack(packs, 100)["price"], 156.0)
        self.assertEqual(find_pack(packs, label="250 Звезд ⭐")["price"],
                         389.0)
        self.assertIsNone(find_pack(packs, 999))

    def test_parse_garbage(self):
        self.assertEqual(parse_packs("<html>нет пакетов</html>"), [])
        self.assertEqual(parse_packs(""), [])

    def test_normalize_slug(self):
        self.assertEqual(normalize_slug("https://donatov.net/telegram-stars"),
                         "telegram-stars")
        self.assertEqual(normalize_slug("telegram-stars"), "telegram-stars")
        self.assertEqual(normalize_slug("https://evil.example/x"), "")
        self.assertEqual(normalize_slug(""), "")


class DonatovBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.purchases = {"54826563": 0.0}
        self.notes = []
        self.page = PAGE
        self.donatov = Donatov(
            Path(self.tmp.name),
            get_purchase=lambda lot_id: self.purchases.get(lot_id, 0.0),
            set_purchase=lambda lot_id, price: self.purchases.__setitem__(
                lot_id, price),
            sale_price_label=lambda lot_id, price: f"{price / 0.97:.2f} ₽",
            notify=lambda text, **kw: self.notes.append(text),
            fetcher=lambda slug: self.page)
        self.donatov._sleep = lambda seconds: None
        self.donatov.bind("54826563", "telegram-stars", nominal=50,
                          title="50 звёзд")

    def tearDown(self):
        self.tmp.cleanup()


class TestCheck(DonatovBase):
    def test_first_check_sets_purchase_and_notifies(self):
        stats = self.donatov.check(threshold=1)
        self.assertEqual(stats, {"checked": 1, "changed": 1, "errors": 0})
        self.assertEqual(self.purchases["54826563"], 79.0)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("0 ₽ → 79 ₽", self.notes[0])
        self.assertIn("Цена продажи пересчитана", self.notes[0])
        binding = self.donatov.load()["54826563"]
        self.assertEqual(binding["last_price"], 79.0)
        self.assertEqual(binding["label"], "50 Звезд ⭐")

    def test_small_change_under_threshold_ignored(self):
        self.purchases["54826563"] = 79.0
        self.page = page_with_price("79.50")
        stats = self.donatov.check(threshold=1)
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(self.purchases["54826563"], 79.0)
        self.assertEqual(self.notes, [])

    def test_price_up_and_down(self):
        self.purchases["54826563"] = 79.0
        self.page = page_with_price("85.00")
        self.donatov.check(threshold=1)
        self.assertEqual(self.purchases["54826563"], 85.0)
        self.page = page_with_price("70.00")
        self.donatov.check(threshold=1)
        self.assertEqual(self.purchases["54826563"], 70.0)
        self.assertEqual(len(self.notes), 2)

    def test_fetch_error_keeps_purchase_no_spam(self):
        self.purchases["54826563"] = 79.0

        def boom(slug):
            raise OSError("сеть легла")
        self.donatov._fetcher = boom
        for _ in range(2):
            stats = self.donatov.check(threshold=1)
            self.assertEqual(stats["errors"], 1)
        self.assertEqual(self.purchases["54826563"], 79.0)
        self.assertEqual(self.notes, [])  # первые сбои молча
        self.donatov.check(threshold=1)   # третий подряд — уведомление
        self.assertEqual(len(self.notes), 1)
        self.donatov.check(threshold=1)   # дальше без спама
        self.assertEqual(len(self.notes), 1)

    def test_unparseable_page_keeps_purchase(self):
        self.purchases["54826563"] = 79.0
        self.page = "<html>капча</html>"
        stats = self.donatov.check(threshold=1)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(self.purchases["54826563"], 79.0)


class TestSchedule(unittest.TestCase):
    def test_donatov_action_default_hour(self):
        self.assertIn("donatov", ACTIONS)
        self.assertEqual(ACTIONS["donatov"]["default"]["seconds"], 3600)

    def test_interval_source_is_native_setting(self):
        class Config:
            data = {"native": {"donatov": {"interval_minutes": 120}},
                    "schedules": {}, "schedules_state": {}}

            def section(self, name):
                return self.data.setdefault(name, {})
        scheduler = Scheduler(Config())
        self.assertEqual(scheduler.get_spec("donatov")["seconds"], 7200)


if __name__ == "__main__":
    unittest.main()
