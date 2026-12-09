"""Тесты 1.4.0: детальное управление лотами игра → раздел → лоты.

Иерархия как на сайте FunPay (у игры разделы: Донат, Аккаунты, Алмазы),
действия на каждом уровне, массовое вкл/выкл и цены ±% с подтверждением,
правки полей лота было→станет, удаление, поиск, сортировка.

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_v132 import Base  # noqa: E402


def _buttons(markup):
    if markup is None:
        return []
    return [(b.text, b.callback_data)
            for row in markup.keyboard for b in row]


class FakeFields(SimpleNamespace):
    def renew_fields(self):
        return self


def make_fields(lot_id, title="Алмазы 100", price=99.0, active=False,
                amount=5):
    return FakeFields(
        lot_id=lot_id, title_ru=title, title_en="Diamonds 100",
        description_ru="Описание лота", description_en="Lot description",
        payment_msg_ru="Пришлите ID (пример: 174273 (6392))",
        payment_msg_en="Send your ID", images=[1, 2],
        auto_delivery=False, secrets=["SECRET-DO-NOT-SHOW"],
        csrf_token="CSRF-DO-NOT-SHOW", price=price, amount=amount,
        active=active, deactivate_after_sale=False,
        subcategory=SimpleNamespace(id=948, name="Алмазы"),
        currency=SimpleNamespace(name="₽"))


class FakeAccount:
    def __init__(self):
        self.fields = {}
        self.saved = []
        self.deleted = []
        self.raised = []
        self.fail_save_ids = set()
        self.rate_limit_once_ids = set()
        self.section_lots = {}

    def get_lot_fields(self, lot_id):
        return self.fields[int(lot_id)]

    def save_lot(self, fields):
        if fields.lot_id in self.rate_limit_once_ids:
            self.rate_limit_once_ids.discard(fields.lot_id)
            raise RuntimeError("429 Too Many Requests")
        if fields.lot_id in self.fail_save_ids:
            raise RuntimeError("FunPay отклонил сохранение")
        self.saved.append((fields.lot_id, fields.active, fields.price,
                           fields.title_ru))
        return fields

    def delete_lot(self, lot_id):
        self.deleted.append(int(lot_id))

    def raise_lots(self, category_id):
        self.raised.append(int(category_id))
        return 14400

    def get_my_subcategory_lots(self, subcategory_id):
        return self.section_lots.get(int(subcategory_id), [])


def cache_entry(lot_id, title, active=False, price=99.0, cat=129,
                game="Mobile Legends", sub=948, section="Алмазы"):
    return {"id": lot_id, "title": title, "active": active, "price": price,
            "currency": "₽", "amount": 5, "category_id": cat,
            "category_name": game, "subcategory_id": sub,
            "subcategory_name": section,
            "public_link": f"https://funpay.com/lots/offer?id={lot_id}"}


class LotsBase(Base):
    def setUp(self):
        super().setUp()
        self.account = FakeAccount()
        panel = self.panel
        panel.engine.account = self.account
        panel.engine.running = True
        entries = [
            cache_entry(101, "Алмазы 100", price=99),
            cache_entry(102, "Алмазы 172", active=True, price=149),
            cache_entry(103, "Алмазы 500", price=449),
            cache_entry(201, "Недельный набор", sub=1232, section="Донат",
                        price=199),
            cache_entry(202, "Месячный набор", sub=1232, section="Донат",
                        price=799),
            cache_entry(301, "Аккаунт 30 уровень", sub=366,
                        section="Аккаунты", price=999),
        ]
        panel.engine.lots_cache.upsert_lots(entries)
        for entry in entries:
            self.account.fields[entry["id"]] = make_fields(
                entry["id"], entry["title"], entry["price"],
                entry["active"])
        panel.show_main_menu(111)

    def buttons(self):
        return _buttons(self.panel.bot.edited[-1][3])

    def datas(self):
        return [d for _t, d in self.buttons()]

    def text(self):
        return self.panel.bot.edited[-1][2]

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def open_lot(self, lot_id=101):
        self.panel._handle_callback(self.call("lot:sec:948:0"))
        self.panel._handle_callback(self.call(f"lot:info:{lot_id}"))
        self.assertTrue(self.wait_for(
            lambda: "Сообщение после оплаты" in self.text()
            or "Пришлите ID" in self.text()), self.text())


class TestHierarchy(LotsBase):
    def test_game_sections_lots_and_counters(self):
        panel = self.panel
        panel._handle_callback(self.call("menu:lots"))
        game_buttons = [(t, d) for t, d in self.buttons()
                        if d.startswith("lot:game:")]
        self.assertTrue(any("Mobile Legends (6)" in t and "🟢1" in t
                            and "🔴5" in t and "разделов 3" in t
                            for t, _d in game_buttons), game_buttons)
        self.assertIn("lot:search", self.datas())

        panel._handle_callback(self.call("lot:game:129:0"))
        self.assertIn("Лотов: 6", self.text())
        self.assertIn("разделов с лотами: 3", self.text())
        for sub, name in ((948, "Алмазы"), (1232, "Донат"),
                          (366, "Аккаунты")):
            self.assertTrue(any(d == f"lot:sec:{sub}:0" and name in t
                                for t, d in self.buttons()), self.buttons())
        for data in ("lot:scan_game:129", "lot:raise_game:129",
                     "lot:bulk:g:129:on", "lot:bulk:g:129:off",
                     "lot:pct:g:129", "lot:games:0"):
            self.assertIn(data, self.datas())

        panel._handle_callback(self.call("lot:sec:948:0"))
        self.assertIn("Mobile Legends", self.text())
        self.assertIn("Алмазы", self.text())
        self.assertIn("Лотов: 3 (🟢 1 · 🔴 2)", self.text())
        lot_buttons = [(t, d) for t, d in self.buttons()
                       if d.startswith("lot:info:")]
        self.assertTrue(any(t.startswith("🟢") for t, _d in lot_buttons))
        self.assertTrue(any(t.startswith("🔴") for t, _d in lot_buttons))
        for data in ("lot:secrefresh:948:0", "lot:sort:948",
                     "lot:bulk:s:948:on", "lot:pct:s:948",
                     "lot:game:129:0"):
            self.assertIn(data, self.datas())
        for _t, data in self.buttons():
            self.assertLessEqual(len(data.encode("utf-8")), 64, data)

    def test_back_keeps_pages(self):
        panel = self.panel
        # 10 разделов одной игры: пагинация разделов.
        entries = [cache_entry(1000 + i, f"Лот {i}", sub=5000 + i,
                               section=f"Раздел {i}")
                   for i in range(10)]
        panel.engine.lots_cache.upsert_lots(entries)
        panel._handle_callback(self.call("lot:game:129:1"))
        self.assertIn("lot:gpage:129:0", self.datas())
        panel._handle_callback(self.call("lot:sec:5009:0"))
        self.assertIn("lot:game:129:1", self.datas())  # назад на ту же стр.
        self.open_lot(101)
        self.assertIn("lot:sec:948:0", self.datas())

    def test_sort_cycle(self):
        panel = self.panel
        panel._handle_callback(self.call("lot:sec:948:0"))

        def lot_order():
            return [d for _t, d in self.buttons()
                    if d.startswith("lot:info:")]

        self.assertEqual(lot_order()[0], "lot:info:102")  # активные первыми
        panel._handle_callback(self.call("lot:sort:948"))  # цена ↑
        self.assertEqual(lot_order(),
                         ["lot:info:101", "lot:info:102", "lot:info:103"])
        panel._handle_callback(self.call("lot:sort:948"))  # цена ↓
        self.assertEqual(lot_order(),
                         ["lot:info:103", "lot:info:102", "lot:info:101"])
        panel._handle_callback(self.call("lot:sort:948"))  # название
        self.assertEqual(lot_order(),
                         ["lot:info:101", "lot:info:102", "lot:info:103"])

    def test_search_lots(self):
        panel = self.panel
        panel._handle_callback(self.call("menu:lots"))
        panel._handle_callback(self.call("lot:search"))
        panel._handle_pending(self.message("набор"), panel._pending[111])
        self.assertIn("Найдено: 2", self.text())
        self.assertIn("lot:info:201", self.datas())
        self.assertTrue(any("Донат" in t for t, _d in self.buttons()))
        panel._handle_callback(self.call("lot:info:201"))
        self.assertTrue(self.wait_for(
            lambda: "Пришлите ID" in self.text()), self.text())
        self.assertIn("lot:searchres:0", self.datas())

    def test_scan_progress_does_not_hijack_new_screens(self):
        panel = self.panel
        for screen in ("lot:game:129:0", "lot:sec:948:0", "lot:info:101",
                       "lot:bulk:s:948:on", "lot:searchres:0"):
            panel._panel_screen[111] = screen
            self.assertFalse(panel._on_lots_games_screen(111), screen)


class TestLotDetailAndEdits(LotsBase):
    def test_detail_screen_no_secrets(self):
        self.open_lot(101)
        text = self.text()
        self.assertIn("🔴 деактивирован", text)
        self.assertIn("Mobile Legends → Алмазы", text)
        self.assertIn("Пришлите ID", text)
        self.assertIn("Автовыдача", text)
        self.assertNotIn("SECRET-DO-NOT-SHOW", text)
        self.assertNotIn("CSRF-DO-NOT-SHOW", text)
        for data in ("lot:toggle:101", "lot:price:101", "lot:amount:101",
                     "lot:edit:101:title_ru", "lot:edit:101:description_ru",
                     "lot:edit:101:payment_msg_ru", "lot:desc:101:1",
                     "lot:das:101", "lot:del:101", "lot:sec:948:0"):
            self.assertIn(data, self.datas())
        # Описание по кнопке.
        self.panel._handle_callback(self.call("lot:desc:101:1"))
        self.assertTrue(self.wait_for(
            lambda: "Описание лота" in self.text()), self.text())

    def test_edit_price_with_confirmation_and_cache(self):
        panel = self.panel
        self.open_lot(101)
        panel._handle_callback(self.call("lot:price:101"))
        self.assertIn("Сейчас", self.text())
        panel._handle_pending(self.message("129,50"), panel._pending[111])
        self.assertIn("Было", self.text())
        self.assertIn("129.5", self.text())
        self.assertIn("lot:editdo:101:price", self.datas())
        panel._handle_callback(self.call("lot:editdo:101:price"))
        self.assertTrue(self.wait_for(
            lambda: self.account.fields[101].price == 129.5))
        self.assertTrue(self.wait_for(
            lambda: "129.5" in self.text() and "Сообщение" in self.text()))
        self.assertEqual(
            panel.engine.lots_cache.get_lot(101)["price"], 129.5)

    def test_edit_text_fields_en_untouched(self):
        panel = self.panel
        self.open_lot(101)
        for callback, new_text, field in (
                ("lot:edit:101:title_ru", "Алмазы 100 ⚡", "title_ru"),
                ("lot:edit:101:description_ru", "Новое описание",
                 "description_ru"),
                ("lot:edit:101:payment_msg_ru", "Пришлите ID и сервер",
                 "payment_msg_ru")):
            panel._handle_callback(self.call(callback))
            panel._handle_pending(self.message(new_text),
                                  panel._pending[111])
            self.assertIn("Было", self.text())
            panel._handle_callback(
                self.call(f"lot:editdo:101:{field}"))
            self.assertTrue(self.wait_for(
                lambda f=field, v=new_text:
                getattr(self.account.fields[101], f) == v), field)
            self.assertTrue(self.wait_for(
                lambda: "Сообщение после оплаты" in self.text()))
        self.assertEqual(self.account.fields[101].title_en, "Diamonds 100")
        self.assertEqual(self.account.fields[101].description_en,
                         "Lot description")
        self.assertEqual(panel.engine.lots_cache.get_lot(101)["title"],
                         "Алмазы 100 ⚡")

    def test_deactivate_after_sale_toggle_and_delete(self):
        panel = self.panel
        self.open_lot(101)
        panel._handle_callback(self.call("lot:das:101"))
        self.assertTrue(self.wait_for(
            lambda: self.account.fields[101].deactivate_after_sale))
        self.assertTrue(self.wait_for(
            lambda: "Деактивировать после продажи: ✅ да" in self.text()))

        panel._handle_callback(self.call("lot:del:101"))
        self.assertIn("Алмазы 100", self.text())
        self.assertIn("безвозвратно", self.text())
        panel._handle_callback(self.call("lot:deldo:101"))
        self.assertTrue(self.wait_for(lambda: self.account.deleted == [101]))
        self.assertTrue(self.wait_for(
            lambda: "Лотов: 2" in self.text()), self.text())
        self.assertIsNone(panel.engine.lots_cache.get_lot(101))

    def test_refresh_section_and_raise_game(self):
        panel = self.panel
        self.account.section_lots[948] = [
            SimpleNamespace(id=101, description="Алмазы 100", active=True,
                            price=111, currency="₽", amount=3,
                            subcategory=None, server="", side="",
                            auto=False, public_link="")]
        panel._handle_callback(self.call("lot:sec:948:0"))
        panel._handle_callback(self.call("lot:secrefresh:948:0"))
        self.assertTrue(self.wait_for(
            lambda: "Лотов: 1" in self.text()), self.text())
        self.assertEqual(panel.engine.lots_cache.get_lot(101)["price"], 111)
        self.assertIsNone(panel.engine.lots_cache.get_lot(102))

        panel._handle_callback(self.call("lot:game:129:0"))
        panel._handle_callback(self.call("lot:raise_game:129"))
        self.assertTrue(self.wait_for(
            lambda: self.account.raised == [129]))
        self.assertTrue(self.wait_for(
            lambda: any("подняты" in note
                        for note in panel._panel_notes.get(111, []))
            or "подняты" in self.text()))


class TestBulk(LotsBase):
    def test_bulk_on_confirm_partial_errors(self):
        panel = self.panel
        self.account.fail_save_ids = {103}
        panel._handle_callback(self.call("lot:sec:948:0"))
        panel._handle_callback(self.call("lot:bulk:s:948:on"))
        # Подтверждение с точным числом: включить надо 2 из 3.
        self.assertIn("Будет изменено лотов: <b>2</b> из 3", self.text())
        self.assertIn("lot:bulkdo:s:948:on", self.datas())
        # Паузы массовой операции в тесте не ждём.
        original = panel.engine.bulk_set_lots_active
        panel.engine.bulk_set_lots_active = (
            lambda ids, active, progress=None:
            original(ids, active, progress=progress, pause_seconds=0))
        panel._handle_callback(self.call("lot:bulkdo:s:948:on"))
        self.assertTrue(self.wait_for(
            lambda: self.account.fields[101].active), "лот 101 включён")
        self.assertTrue(self.wait_for(
            lambda: "Лотов: 3" in self.text()
            and "Успешно 1" in self.text()), self.text())
        self.assertIn("ошибок 1", self.text())
        self.assertTrue(panel.engine.lots_cache.get_lot(101)["active"])
        self.assertFalse(panel.engine.lots_cache.get_lot(103)["active"])

    def test_bulk_game_off_counts_all(self):
        panel = self.panel
        panel._handle_callback(self.call("lot:game:129:0"))
        panel._handle_callback(self.call("lot:bulk:g:129:on"))
        self.assertIn("Будет изменено лотов: <b>5</b> из 6", self.text())
        self.assertIn("Mobile Legends", self.text())

    def test_price_percent_preview_and_apply(self):
        panel = self.panel
        panel._handle_callback(self.call("lot:sec:948:0"))
        panel._handle_callback(self.call("lot:pct:s:948"))
        panel._handle_pending(self.message("10"), panel._pending[111])
        self.assertIn("Цены +10%", self.text())
        self.assertIn("99 → 108.9", self.text())
        self.assertIn("lot:pctdo:s:948", self.datas())
        original = panel.engine.bulk_adjust_lots_price
        panel.engine.bulk_adjust_lots_price = (
            lambda ids, percent, progress=None:
            original(ids, percent, progress=progress, pause_seconds=0))
        panel._handle_callback(self.call("lot:pctdo:s:948"))
        self.assertTrue(self.wait_for(
            lambda: self.account.fields[101].price == 108.9))
        self.assertTrue(self.wait_for(
            lambda: "Успешно 3" in self.text()), self.text())
        self.assertEqual(panel.engine.lots_cache.get_lot(103)["price"],
                         493.9)

    def test_engine_bulk_rate_limit_retry(self):
        engine = self.panel.engine
        self.account.rate_limit_once_ids = {101}
        sleeps = []
        result = engine.bulk_set_lots_active(
            [101, 102], True, pause_seconds=0, sleep=sleeps.append)
        self.assertEqual(result["ok"], 1)
        self.assertEqual(result["skipped"], 1)  # 102 уже активен
        self.assertEqual(result["errors"], 0)
        self.assertIn(60.0, sleeps)  # бэкофф при 429


if __name__ == "__main__":
    unittest.main()
