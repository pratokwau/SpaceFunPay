"""Тесты 1.3.1: быстрый адаптивный скан игр, режимы скорости, ETA.

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import FunPayEngine  # noqa: E402
from spacefunpay.lots import (LotsCache, LotsScanner, catalog_entries,  # noqa: E402
                              format_eta, scan_speed_params,
                              scannable_entries)
from spacefunpay.storage import StateStore  # noqa: E402
from tests.test_v130 import FakeAccount, make_category  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "configs").mkdir()
        (self.base / "storage").mkdir()
        self.config = Config.load(self.base / "configs" / "config.json")
        self.state = StateStore(self.base / "storage" / "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, account):
        engine = FunPayEngine(self.config, self.base, self.state,
                              lambda *a, **k: None)
        engine.account = account
        engine.handler.account = account
        engine.running = True
        engine._sleep = lambda seconds: None
        return engine

    def cache(self):
        return LotsCache(self.base / "storage" / "lots_cache.json")


class TestAdaptivePace(Base):
    def test_speed_params_faster_than_old_fixed_6(self):
        fast = scan_speed_params("fast")
        normal = scan_speed_params("normal")
        self.assertEqual((fast["start_delay"], fast["min_delay"]), (1.5, 0.6))
        self.assertEqual((normal["start_delay"], normal["min_delay"]),
                         (2.5, 1.2))
        self.assertLess(fast["start_delay"], 6)
        # Неизвестный режим — быстрый по умолчанию.
        self.assertEqual(scan_speed_params("turbo"), fast)
        # Ручная legacy-пауза уважается как стартовая.
        self.assertEqual(scan_speed_params("normal", 10)["start_delay"], 10)

    def test_delay_shrinks_on_successes_to_minimum(self):
        account = FakeAccount()
        sleeps = []
        scanner = LotsScanner(account, self.cache(), speed="fast",
                              sleep=lambda s: sleeps.append(s) or False)
        entries = catalog_entries(account) * 8  # много успешных запросов
        status = scanner.run(entries)
        self.assertEqual(status["state"], "done")
        self.assertAlmostEqual(sleeps[0], 1.35)  # старт 1.5, после 1-го успеха уже меньше
        self.assertTrue(all(b <= a for a, b in zip(sleeps, sleeps[1:])))
        self.assertAlmostEqual(sleeps[-1], 0.6, places=6)
        self.assertAlmostEqual(scanner.delay, 0.6, places=6)

    def test_429_raises_delay_then_gradual_recovery(self):
        account = FakeAccount()
        account.failures = {948: [RuntimeError("429 Too Many Requests")]}
        sleeps = []
        scanner = LotsScanner(
            account, self.cache(), speed="fast",
            is_rate_limit=FunPayEngine._is_rate_limit,
            sleep=lambda s: sleeps.append(s) or False)
        entries = [e for e in catalog_entries(account)
                   if e["subcategory_id"] == 948] * 6
        status = scanner.run(entries)
        self.assertEqual(status["state"], "done")
        self.assertEqual(scanner.rate_limits, 1)
        self.assertEqual(sleeps[0], 60.0)  # бэкофф при 429
        # После 429 пауза поднята (>= 2x стартовой), дальше плавно снижается.
        self.assertGreaterEqual(sleeps[1], 2.7)  # поднята до 3.0, успех срезал 10%
        self.assertTrue(all(b < a for a, b in zip(sleeps[1:], sleeps[2:])))
        self.assertGreater(scanner.delay, scanner.min_delay)

    def test_eta_by_actual_pace(self):
        account = FakeAccount()
        now = [1000.0]
        scanner = LotsScanner(account, self.cache(), speed="fast",
                              sleep=lambda s: False,
                              clock=lambda: now[0])
        entries = catalog_entries(account)
        scanner._total = 101
        scanner._started_monotonic = now[0]
        scanner.checked_count = 1
        now[0] += 2.0  # 1 подкатегория за 2 сек -> 100 оставшихся ~200 сек
        self.assertAlmostEqual(scanner.eta_seconds(), 200.0)
        self.assertEqual(format_eta(200), "~3 мин")
        self.assertEqual(format_eta(30), "~30 сек")
        self.assertEqual(format_eta(3720), "~1 ч 2 мин")
        self.assertEqual(format_eta(None), "")
        # ETA попадает в статус скана.
        status = scanner.run(entries)
        self.assertIn("eta_seconds", status)
        self.assertEqual(status["speed"], "fast")


class TestSkipAndPriority(Base):
    def test_currency_subcategories_skipped_common_kept(self):
        account = FakeAccount()
        account.categories.append(SimpleNamespace(
            id=999, name="Chips Game",
            get_subcategories=lambda: [
                SimpleNamespace(id=9001, name="Валюта",
                                type=SimpleNamespace(name="CURRENCY")),
                SimpleNamespace(id=9002, name="Услуги",
                                type=SimpleNamespace(name="COMMON")),
            ]))
        entries = catalog_entries(account)
        kept, skipped = scannable_entries(entries)
        self.assertEqual(skipped, 1)
        kept_ids = {e["subcategory_id"] for e in kept}
        self.assertNotIn(9001, kept_ids)
        self.assertIn(9002, kept_ids)
        self.assertIn(948, kept_ids)  # Алмазы Maxim — обычный раздел

    def test_engine_scan_skips_currency_and_reports(self):
        account = FakeAccount()
        account.categories.append(make_category(999, "Chips", []))
        account.categories[-1].get_subcategories = lambda: [
            SimpleNamespace(id=9001, name="Валюта",
                            type=SimpleNamespace(name="CURRENCY"))]
        self.config.section("lots_scan")["delay_seconds"] = 0
        engine = self.engine(account)
        ok, _ = engine.start_lots_scan()
        self.assertTrue(ok)
        engine._scan_thread.join(timeout=10)
        self.assertNotIn(9001, account.trade_calls)
        status = engine.lots_scan_status()
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["skipped_subcategories"], 1)

    def test_sales_pagination_deeper_than_first_page(self):
        account = FakeAccount()
        pages = {
            None: [(1, 948, 129), (2, 1232, 129)],
            "2": [(3, 1661, 388)],
            "3": [(3, 1661, 388)],  # дубль — листание останавливается
        }
        calls = []

        def get_sales(start_from=None):
            calls.append(start_from)
            orders = [SimpleNamespace(
                id=oid, subcategory=SimpleNamespace(
                    id=sub, category=SimpleNamespace(id=cat)))
                for oid, sub, cat in pages[start_from]]
            return (None, orders, "ru", {})

        account.get_sales = get_sales
        engine = self.engine(account)
        sub_ids, cat_ids = engine._sales_priority()
        self.assertEqual(sub_ids, {948, 1232, 1661})
        self.assertEqual(cat_ids, {129, 388})
        self.assertEqual(calls, [None, "2", "3"])

    def test_sales_pagination_error_keeps_first_page(self):
        account = FakeAccount()

        def get_sales(start_from=None):
            if start_from:
                raise RuntimeError("cursor not supported")
            return (None, [SimpleNamespace(
                id=1, subcategory=SimpleNamespace(
                    id=948, category=SimpleNamespace(id=129)))], "ru", {})

        account.get_sales = get_sales
        engine = self.engine(account)
        sub_ids, _ = engine._sales_priority()
        self.assertEqual(sub_ids, {948})


class TestSpeedConfig(Base):
    def load_raw(self, raw):
        path = self.base / "configs" / "config.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return Config.load(path)

    def test_old_default_delay_6_migrates_to_fast(self):
        config = self.load_raw({"lots_scan": {"delay_seconds": 6}})
        engine = FunPayEngine(config, self.base, self.state,
                              lambda *a, **k: None)
        self.assertEqual(engine.lots_scan_speed(), "fast")
        self.assertNotIn("delay_seconds", config.section("lots_scan"))

    def test_manual_delay_preserved_as_normal(self):
        config = self.load_raw({"lots_scan": {"delay_seconds": 10}})
        engine = FunPayEngine(config, self.base, self.state,
                              lambda *a, **k: None)
        self.assertEqual(engine.lots_scan_speed(), "normal")
        self.assertEqual(config.section("lots_scan")["delay_seconds"], 10)

    def test_speed_toggle_persists_and_clears_legacy(self):
        config = self.load_raw({"lots_scan": {"delay_seconds": 10}})
        engine = FunPayEngine(config, self.base, self.state,
                              lambda *a, **k: None)
        self.assertEqual(engine.set_lots_scan_speed("fast"), "fast")
        reloaded = Config.load(self.base / "configs" / "config.json")
        self.assertEqual(reloaded.section("lots_scan")["speed"], "fast")
        self.assertNotIn("delay_seconds", reloaded.section("lots_scan"))
        self.assertEqual(engine.set_lots_scan_speed("normal"), "normal")
        self.assertEqual(engine.lots_scan_speed(), "normal")


if __name__ == "__main__":
    unittest.main()
