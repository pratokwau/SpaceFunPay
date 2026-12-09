"""Тесты 1.3.0: скан лотов всех игр (🟢/🔴), команда /готово, подтверждение.

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import EventHandler, FunPayEngine  # noqa: E402
from spacefunpay.lots import (LotsCache, LotsScanner, catalog_entries,  # noqa: E402
                              lot_to_dict, order_entries)
from spacefunpay.storage import StateStore  # noqa: E402
from spacefunpay.telegram_bot import TelegramPanel  # noqa: E402


def make_category(cat_id, name, subs):
    sub_objs = [SimpleNamespace(id=sub_id, name=sub_name,
                                type=SimpleNamespace(name="COMMON"))
                for sub_id, sub_name in subs]
    return SimpleNamespace(id=cat_id, name=name,
                           get_subcategories=lambda: list(sub_objs))


def make_lot(lot_id, title="Алмазы 86", active=False, price=99.0):
    return SimpleNamespace(id=lot_id, description=title, active=active,
                           price=price, currency="RUB", amount=5,
                           server="", side="", auto=False, public_link="")


class FakeAccount:
    id = 777
    username = "Scaryseller"

    def __init__(self):
        self.sent = []
        self.categories = [
            make_category(1, "AAA Game", [(11, "Ключи"), (12, "Аккаунты")]),
            make_category(129, "Mobile Legends", [(948, "Алмазы"), (1232, "Донат")]),
            make_category(388, "Mobile Legends: Adventure", [(1661, "M-Cash")]),
        ]
        self.lots_by_sub = {
            948: [make_lot(101), make_lot(102, "Алмазы 172", active=True)],
            1232: [make_lot(103, "Донат по ID")],
            1661: [make_lot(104, "M-Cash 100")],
        }
        self.trade_calls = []
        self.failures = {}  # sub_id -> список исключений перед успехом
        self.sales_subs = [948]
        self.profile_lots = []

    def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))
        return SimpleNamespace(id=len(self.sent))

    def get_my_subcategory_lots(self, sub_id):
        self.trade_calls.append(sub_id)
        pending = self.failures.get(sub_id)
        if pending:
            raise pending.pop(0)
        return list(self.lots_by_sub.get(sub_id, []))

    def get_user(self, user_id):
        lots = self.profile_lots
        return SimpleNamespace(get_lots=lambda: list(lots))

    def get_sales(self):
        orders = []
        for sub_id in self.sales_subs:
            for category in self.categories:
                for sub in category.get_subcategories():
                    if sub.id == sub_id:
                        orders.append(SimpleNamespace(subcategory=SimpleNamespace(
                            id=sub_id, category=SimpleNamespace(id=category.id))))
        return (None, orders, "ru", {})

    def get_lot_fields(self, lot_id):
        fields = SimpleNamespace(id=lot_id, active=False, price=99.0, amount=5)
        fields.renew_fields = lambda: fields
        return fields

    def save_lot(self, fields):
        return True


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "configs").mkdir()
        (self.base / "storage").mkdir()
        self.config = Config.load(self.base / "configs" / "config.json")
        self.state = StateStore(self.base / "storage" / "state.json")
        self.notifications = []

    def tearDown(self):
        self.tmp.cleanup()

    def notifier(self, text, funpay_chat_id=None, kind=None, order_id=None):
        self.notifications.append((text, kind))

    def engine(self, account):
        engine = FunPayEngine(self.config, self.base, self.state, self.notifier)
        engine.account = account
        engine.handler.account = account
        engine.running = True
        engine._sleep = lambda seconds: None
        self.config.section("lots_scan")["delay_seconds"] = 0
        return engine

    def handler(self, account):
        handler = EventHandler(self.config, self.base, self.state, self.notifier)
        handler.account = account
        return handler


class TestLotsCache(Base):
    def test_games_grouping_and_persistence(self):
        cache = LotsCache(self.base / "storage" / "lots_cache.json")
        cache.upsert_lots([
            lot_to_dict(make_lot(1), category_id=129,
                        category_name="Mobile Legends", subcategory_id=948,
                        subcategory_name="Алмазы"),
            lot_to_dict(make_lot(2, active=True), category_id=129,
                        category_name="Mobile Legends", subcategory_id=948,
                        subcategory_name="Алмазы"),
            lot_to_dict(make_lot(3), category_id=388,
                        category_name="Mobile Legends: Adventure",
                        subcategory_id=1661, subcategory_name="M-Cash"),
        ])
        games = cache.games()
        self.assertEqual(games[0]["name"], "Mobile Legends")
        self.assertEqual((games[0]["total"], games[0]["active"],
                          games[0]["inactive"]), (2, 1, 1))
        # Перечитывание с диска: кэш переживает рестарт.
        again = LotsCache(self.base / "storage" / "lots_cache.json")
        self.assertEqual(len(again.all_lots()), 3)
        self.assertEqual(again.categories_with_lots()[129], "Mobile Legends")
        # Скан подкатегории убирает исчезнувшие лоты.
        again.replace_subcategory_lots(948, [lot_to_dict(
            make_lot(2, active=True), category_id=129,
            category_name="Mobile Legends", subcategory_id=948,
            subcategory_name="Алмазы")])
        self.assertEqual([e["id"] for e in again.lots_of_game(129)], [2])


class TestScan(Base):
    def test_priority_sales_and_known_first(self):
        account = FakeAccount()
        cache = LotsCache(self.base / "storage" / "lots_cache.json")
        entries = catalog_entries(account)
        ordered = order_entries(entries, cache, sales_subcategory_ids={948},
                                sales_category_ids={129})
        # Сначала подкатегория из продаж, затем остальные той же игры.
        self.assertEqual([e["subcategory_id"] for e in ordered[:2]], [948, 1232])

    def test_full_scan_finds_deactivated_and_progress(self):
        account = FakeAccount()
        engine = self.engine(account)
        progress = []
        ok, _ = engine.start_lots_scan(progress=progress.append)
        self.assertTrue(ok)
        engine._scan_thread.join(timeout=10)
        status = engine.lots_scan_status()
        self.assertEqual(status["state"], "done")
        games = {g["name"]: g for g in engine.cached_games()}
        self.assertEqual(games["Mobile Legends"]["total"], 3)
        self.assertEqual(games["Mobile Legends"]["inactive"], 2)
        self.assertEqual(games["Mobile Legends: Adventure"]["total"], 1)
        self.assertTrue(progress)
        # Приоритет: первая trade-страница — Алмазы из продаж.
        self.assertEqual(account.trade_calls[0], 948)

    def test_429_backoff_and_continue(self):
        account = FakeAccount()
        account.failures = {948: [RuntimeError("429 Too Many Requests"),
                                  RuntimeError("429 Too Many Requests")]}
        cache = LotsCache(self.base / "storage" / "lots_cache.json")
        sleeps = []
        scanner = LotsScanner(
            account, cache, delay_seconds=0,
            is_rate_limit=FunPayEngine._is_rate_limit,
            sleep=lambda seconds: sleeps.append(seconds) or False)
        entries = [e for e in catalog_entries(account)
                   if e["subcategory_id"] == 948]
        status = scanner.run(entries)
        self.assertEqual(status["state"], "done")
        self.assertEqual(scanner.rate_limits, 2)
        self.assertEqual(sleeps[:2], [60.0, 120.0])  # экспоненциальный бэкофф
        self.assertEqual(len(cache.all_lots()), 2)  # скан не умер, лоты нашлись

    def test_stop_and_resume_skips_checked(self):
        account = FakeAccount()
        engine = self.engine(account)
        # Прерванный скан: часть подкатегорий уже проверена в его рамках.
        started = time.time() - 100
        entries = catalog_entries(account)
        for entry in entries:
            if entry["subcategory_id"] in (11, 12):
                engine.lots_cache.mark_checked(entry, 0, now=started + 10)
        engine.lots_cache.set_scan_state(state="stopped", started_at=started)
        ok, _ = engine.start_lots_scan()
        self.assertTrue(ok)
        engine._scan_thread.join(timeout=10)
        self.assertNotIn(11, account.trade_calls)
        self.assertNotIn(12, account.trade_calls)
        self.assertIn(948, account.trade_calls)

    def test_stop_button(self):
        account = FakeAccount()
        cache = LotsCache(self.base / "storage" / "lots_cache.json")
        stop = threading.Event()
        stop.set()
        scanner = LotsScanner(account, cache, delay_seconds=0,
                              stop_event=stop, sleep=lambda s: True)
        status = scanner.run(catalog_entries(account))
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(account.trade_calls, [])

    def test_raise_uses_cache_no_trade_scan(self):
        account = FakeAccount()
        engine = self.engine(account)
        engine.lots_cache.upsert_lots([lot_to_dict(
            make_lot(101, active=True), category_id=129,
            category_name="Mobile Legends",
            subcategory_id=948, subcategory_name="Алмазы")])
        profile_lot = make_lot(101, active=True)
        profile_lot.subcategory = SimpleNamespace(
            id=948, name="Алмазы",
            category=SimpleNamespace(id=129, name="Mobile Legends"))
        account.profile_lots = [profile_lot]
        account.raise_calls = []
        account.raise_lots = lambda cat: account.raise_calls.append(cat) or 14400
        self.assertEqual(engine.raise_due_categories(now=1000.0),
                         ["Mobile Legends"])
        self.assertEqual(account.trade_calls, [])  # поднятие не сканирует

    def test_picker_includes_deactivated_from_cache(self):
        account = FakeAccount()
        engine = self.engine(account)
        engine.lots_cache.upsert_lots([lot_to_dict(
            make_lot(101), category_id=129, category_name="Mobile Legends",
            subcategory_id=948, subcategory_name="Алмазы")])
        lots = engine.my_lots_for_picker()
        self.assertEqual([lot.id for lot in lots], [101])
        self.assertFalse(lots[0].active)
        self.assertEqual(lots[0].subcategory.id, 948)


class TestSellerDone(Base):
    def message(self, text="/готово", author_id=777, msg_id=1, by_bot=False,
                chat_name="buyer_max"):
        return SimpleNamespace(
            id=msg_id, text=text, author_id=author_id,
            author="Scaryseller" if author_id == 777 else "buyer_max",
            chat_id="chat1", chat_name=chat_name, by_bot=by_bot,
            type=SimpleNamespace(name="NON_SYSTEM"))

    def test_done_command_sends_template(self):
        account = FakeAccount()
        handler = self.handler(account)
        handler.on_new_message(self.message())
        self.assertEqual(len(account.sent), 1)
        self.assertIn("Заказ успешно выполнен", account.sent[0][1])
        self.assertIn("Подтвердить выполнение заказа", account.sent[0][1])

    def test_only_seller_exact_and_antiloop_antidupe(self):
        self.config.set_module("greeting", False)
        account = FakeAccount()
        handler = self.handler(account)
        handler.on_new_message(self.message(author_id=555))  # покупатель
        self.assertEqual(account.sent, [])
        # Покупательское сообщение уйдёт в уведомления, но не в чат шаблоном.
        handler.on_new_message(self.message(text="/готово плиз", msg_id=2))
        self.assertEqual(account.sent, [])  # точное совпадение
        handler.on_new_message(self.message(by_bot=True, msg_id=3))
        self.assertEqual(account.sent, [])  # антипетля
        handler.on_new_message(self.message(msg_id=4))
        handler.on_new_message(self.message(msg_id=4))  # дубль события
        self.assertEqual(len(account.sent), 1)
        # Регистр и пробелы не мешают, вторая команда — новый id.
        handler.on_new_message(self.message(text="  /Готово ", msg_id=5))
        self.assertEqual(len(account.sent), 2)

    def test_custom_commands_and_module_off(self):
        account = FakeAccount()
        handler = self.handler(account)
        self.config.section("seller_commands")["commands"] = "/готово, /done"
        handler.on_new_message(self.message(text="/done", msg_id=10))
        self.assertEqual(len(account.sent), 1)
        self.config.section("modules")["seller_done_command"] = False
        handler.on_new_message(self.message(msg_id=11))
        self.assertEqual(len(account.sent), 1)

    def test_confirm_message_once_separate_template(self):
        account = FakeAccount()
        handler = self.handler(account)
        self.config.section("modules")["order_confirm_reply"] = True
        self.config.set_template("thank_you", "БЛАГОДАРНОСТЬ АВТOВЫДАЧИ")
        order = SimpleNamespace(
            id="ORD9", chat_id="chat1", buyer_username="buyer_max",
            buyer_id=555, price=99, currency="₽", title="Алмазы",
            status=SimpleNamespace(name="CLOSED"))
        handler.on_order_status(order)
        handler.on_order_status(order)  # один раз на заказ
        self.assertEqual(len(account.sent), 1)
        self.assertIn("Спасибо за заказ, buyer_max", account.sent[0][1])
        self.assertIn("отзыв", account.sent[0][1])
        self.assertNotIn("БЛАГОДАРНОСТЬ", account.sent[0][1])

    def test_after_payment_default_off(self):
        account = FakeAccount()
        handler = self.handler(account)
        self.config.section("modules")["auto_delivery"] = False
        order = SimpleNamespace(
            id="ORD10", chat_id="chat1", buyer_username="buyer_max",
            buyer_id=555, price=99, currency="₽", title="Алмазы",
            status=SimpleNamespace(name="PAID"))
        handler.on_new_order(order)
        self.assertEqual(account.sent, [])  # сообщение лота не дублируем
        self.config.section("modules")["after_payment_message"] = True
        handler.on_new_order(order)
        handler.on_new_order(order)
        self.assertEqual(len(account.sent), 1)
        self.assertIn("ID и сервер", account.sent[0][1])


class TestConfigMigration(Base):
    def test_old_config_keeps_templates_gets_new_defaults(self):
        path = self.base / "configs" / "old.json"
        path.write_text(json.dumps({
            "funpay": {"golden_key": "k", "user_agent": "ua"},
            "telegram": {"token": "t", "admin_ids": [111]},
            "modules": {"greeting": True},
            "templates": {"greeting": "Мой привет $username",
                          "thank_you": "Мой текст"},
        }, ensure_ascii=False), encoding="utf-8")
        config = Config.load(path)
        self.assertEqual(config.template("greeting"), "Мой привет $username")
        self.assertEqual(config.template("thank_you"), "Мой текст")
        self.assertIn("Заказ успешно выполнен", config.template("order_done"))
        self.assertIn("Спасибо за заказ", config.template("order_confirm"))
        self.assertTrue(config.module_enabled("seller_done_command"))
        self.assertFalse(config.module_enabled("after_payment_message"))
        self.assertEqual(config.seller_done_commands(), ["/готово"])


class FakeBot:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=len(self.sent))

    def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))


class TestPanelLots(Base):
    def panel(self, account):
        engine = self.engine(account)
        engine.lots_cache.upsert_lots([
            lot_to_dict(make_lot(101), category_id=129,
                        category_name="Mobile Legends", subcategory_id=948,
                        subcategory_name="Алмазы"),
            lot_to_dict(make_lot(102, "Алмазы 172", active=True),
                        category_id=129, category_name="Mobile Legends",
                        subcategory_id=948, subcategory_name="Алмазы"),
            lot_to_dict(make_lot(104, "M-Cash 100"), category_id=388,
                        category_name="Mobile Legends: Adventure",
                        subcategory_id=1661, subcategory_name="M-Cash"),
        ])
        panel = TelegramPanel(self.config, self.base, self.state, engine)
        panel.bot = FakeBot()
        return panel

    def buttons(self, panel):
        result = []
        for _chat, _text, markup in panel.bot.sent:
            if markup is None:
                continue
            for row in markup.keyboard or []:
                for button in row:
                    result.append((button.text, button.callback_data))
        return result

    def test_games_then_lots_with_marks(self):
        panel = self.panel(FakeAccount())
        panel._show_lots(111)
        buttons = self.buttons(panel)
        game_buttons = [b for b in buttons if b[1].startswith("lot:game:")]
        self.assertTrue(any("Mobile Legends (2)" in text and "🟢1" in text
                            and "🔴1" in text for text, _ in game_buttons))
        self.assertTrue(any(data == "lot:scan" for _t, data in buttons))

        # 1.4.0: игра -> разделы -> лоты.
        panel.bot.sent.clear()
        panel._callback_lots("lot:game:129:0", 111, 1, 111)
        buttons = self.buttons(panel)
        self.assertTrue(any(data == "lot:sec:948:0" and "Алмазы" in text
                            for text, data in buttons))
        panel.bot.sent.clear()
        panel._callback_lots("lot:sec:948:0", 111, 1, 111)
        buttons = self.buttons(panel)
        lot_buttons = [text for text, data in buttons
                       if data.startswith("lot:info:")]
        self.assertTrue(any(text.startswith("🟢") for text in lot_buttons))
        self.assertTrue(any(text.startswith("🔴") for text in lot_buttons))
        self.assertTrue(any("99" in text for text in lot_buttons))
        for _text, data in buttons:
            self.assertLessEqual(len(data.encode("utf-8")), 64, data)

    def test_lot_screen_for_deactivated_and_pagination(self):
        account = FakeAccount()
        panel = self.panel(account)
        # Ещё 10 лотов той же игры -> пагинация списка лотов.
        panel.engine.lots_cache.upsert_lots([
            lot_to_dict(make_lot(200 + i, f"Алмазы {i}"), category_id=129,
                        category_name="Mobile Legends", subcategory_id=948,
                        subcategory_name="Алмазы") for i in range(10)])
        panel._show_section(111, "948", page=1)
        buttons = self.buttons(panel)
        self.assertTrue(any(data.startswith("lot:spage:948:")
                            for _t, data in buttons))
        # Экран деактивированного лота: активация доступна.
        panel.bot.sent.clear()
        panel._show_lot(111, "101")
        deadline = time.time() + 5
        while time.time() < deadline and not any(
                "Активировать" in text for text, _d in self.buttons(panel)):
            time.sleep(0.05)
        buttons = self.buttons(panel)
        self.assertTrue(any("🟢 Активировать" in text for text, _d in buttons))
        self.assertTrue(any("🔴 деактивирован" in text
                            for _c, text, _m in panel.bot.sent))

    def test_templates_and_seller_settings_screens(self):
        panel = self.panel(FakeAccount())
        # 1.8.0: шаблонов отдельным разделом нет, тексты у своих функций.
        panel._show_orders(111)
        buttons = self.buttons(panel)
        self.assertTrue(any(data == "ord:confirm_reply"
                            for _t, data in buttons))
        panel._show_seller_commands(111)
        buttons = self.buttons(panel)
        self.assertTrue(any(data == "ans:cmd:0" for _t, data in buttons))
        self.assertTrue(any(data == "ans:cmd_add" for _t, data in buttons))
        for _text, data in buttons:
            self.assertLessEqual(len(data.encode("utf-8")), 64, data)


if __name__ == "__main__":
    unittest.main()
