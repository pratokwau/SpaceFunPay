"""1.9.7: кэшбек банка в демпинге."""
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
PanelBase = _h.PanelBase
DempingBase = _h.DempingBase
lot = _h.lot
seller = _h.seller

from spacefunpay import __version__  # noqa: E402
from spacefunpay.native_modules import (  # noqa: E402
    NativeModules, cashback_amount, normalize_demping_rule,
    purchase_floor_breakdown)


class TestCashbackMath(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.27")

    def test_cashback_whole_hundreds(self):
        self.assertEqual(cashback_amount(100), 1)
        self.assertEqual(cashback_amount(200), 2)
        self.assertEqual(cashback_amount(1000), 10)
        self.assertEqual(cashback_amount(99), 0)
        self.assertEqual(cashback_amount(150), 1)
        self.assertEqual(cashback_amount(0), 0)

    def test_floor_formula_with_cashback(self):
        # Покупка 100, кэшбек 1 → 99, прибыль 10, комиссия 3% от
        # цены продажи: (99 + 10) / 0.97 = 112.37 базовая,
        # ставка СБП 1.16 от неё → 130.36.
        b = purchase_floor_breakdown(100, 1.16, min_profit=10,
                                     fee_percent=3, cashback_applies=True)
        self.assertEqual(b["cashback"], 1)
        self.assertEqual(b["cost"], 99)
        self.assertEqual(b["fee"], 3.37)
        self.assertEqual(b["base_needed"], 112.372)
        self.assertEqual(b["floor"], 130.36)
        # Без кэшбека: (100 + 10) / 0.97 = 113.40, по СБП 131.55.
        b2 = purchase_floor_breakdown(100, 1.16, min_profit=10,
                                      fee_percent=3, cashback_applies=False)
        self.assertEqual(b2["cashback"], 0)
        self.assertEqual(b2["floor"], 131.55)

    def test_effective_min_price_purchase(self):
        rule = {"purchase_price": 100.0}
        self.assertEqual(NativeModules.effective_min_price(
            rule, 1.16, 10, cashback_applies=True), 130.36)
        self.assertEqual(NativeModules.effective_min_price(
            rule, 1.16, 10, cashback_applies=False), 131.55)
        # Собственный пол выше — действует больший.
        high = {"purchase_price": 100.0, "min_price": 500.0}
        self.assertEqual(NativeModules.effective_min_price(
            high, 1.16, 10, cashback_applies=True), 500.0)
        # Цена покупки не задана — как раньше.
        legacy = {"min_base_price": 200.0, "min_price": 232.0}
        self.assertEqual(
            NativeModules.effective_min_price(legacy, 1.16), 232.0)
        self.assertEqual(normalize_demping_rule({})["purchase_price"], 0)


class TestCashbackGroups(DempingBase):
    def test_groups_mutually_exclusive_and_mode(self):
        self.assertEqual(self.native.cashback_mode(), "without")
        self.assertEqual(self.native.withdraw_fee_percent(), 3)
        self.assertTrue(
            self.native.toggle_cashback_game("cashback_games", 129))
        self.assertEqual(self.native.cashback_group_of(129),
                         "cashback_games")
        # Режим без кэшбека — кэшбек не применяется.
        self.assertFalse(self.native.cashback_applies(129))
        self.native.set_setting("price_optimizer", "cashback_mode", "with")
        self.assertTrue(self.native.cashback_applies(129))
        # 1.9.15: игра из одной группы в другой не выбирается.
        self.assertFalse(
            self.native.toggle_cashback_game("cashback_no_games", 129))
        self.assertEqual(self.native.cashback_group_of(129),
                         "cashback_games")
        cfg = self.native.settings("price_optimizer")
        self.assertNotIn("129", cfg["cashback_no_games"])
        # Повторный тап убирает из группы.
        self.assertFalse(
            self.native.toggle_cashback_game("cashback_games", 129))
        self.assertIsNone(self.native.cashback_group_of(129))
        # После снятия можно выбрать в другую группу.
        self.assertTrue(
            self.native.toggle_cashback_game("cashback_no_games", 129))
        self.assertEqual(self.native.cashback_group_of(129),
                         "cashback_no_games")

    def test_legacy_frozen_group_ignored(self):
        # 1.9.9: третьей группы нет; старый ключ в конфиге не
        # замораживает игру и не ломает цикл демпинга.
        self.native.save_price_rules({"111": self.rule(min_price=10)})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native.engine.cached_lots = lambda: [
            {"id": 111, "category_id": 129, "subcategory_id": 1425}]
        self.native.set_setting(
            "price_optimizer", "cashback_frozen_games", ["129"])
        self.assertNotIn("cashback_frozen_games",
                         self.native.settings("price_optimizer"))
        self.assertIsNone(self.native.cashback_group_of(129))
        self.assertFalse(
            self.native.toggle_cashback_game("cashback_frozen_games", 129))
        called = []
        self.native._public_lots = lambda sub: called.append(sub) or [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(222, 100.0, "300 gold", seller(2, stars=5)),
        ]
        stats = self.native.price_cycle()
        self.assertEqual(called, [1425])
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["changed"], 1)


class TestCashbackPanel(PanelBase):
    def setUp(self):
        super().setUp()
        self.engine.lots_cache.upsert_lots([
            {"id": 111, "title": "300 gold", "price": 234.0, "active": True,
             "category_id": 129, "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы"},
        ])
        self.native.save_price_rules({"111": {
            "active": True, "triggers": "300 gold",
            "min_price": 0, "min_base_price": 0, "purchase_price": 100.0,
            "max_price": 99999, "price_step": 0.01, "rounding": 0.01,
            "min_rating": 0, "skip_no_rating": True,
            "outbid_offline": False, "subcategory_id": 1425,
            "title": "300 gold"}})
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.16, "at": time.time()}}

    def test_cashback_screen_buttons_and_back(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("nat:demp_cashback", buttons)
        self.panel._handle_callback(self.call("nat:demp_cashback"))
        text = self.last_text()
        self.assertIn("Кэшбек в демпинге", text)
        self.assertIn("1 ₽ за каждые целые 100 ₽", text)
        buttons = [d for _t, d in self.last_buttons()]
        for expected in ("nat:demp_cb_games:cashback_games:0",
                         "nat:demp_cb_games:cashback_no_games:0",
                         "nat:demp_cb_mode:with",
                         "nat:demp_cb_mode:without",
                         "nat:demp_cb_fee"):
            self.assertIn(expected, buttons)
        self.assertNotIn("nat:demp_cb_games:cashback_frozen_games:0",
                         buttons)
        self.assertNotIn("без изменения цены", text)
        # Список игр: тап ставит галочку, назад — на экран кэшбека.
        self.panel._handle_callback(
            self.call("nat:demp_cb_games:cashback_games:0"))
        self.assertTrue(any("Mobile Legends" in t for t, _d in self.last_buttons()))
        self.panel._handle_callback(
            self.call("nat:demp_cb_toggle:cashback_games:129:0"))
        self.assertEqual(self.native.cashback_group_of(129),
                         "cashback_games")
        self.assertIn("✅", self.last_text() + str(self.last_buttons()))
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Кэшбек в демпинге", self.last_text())
        # Режим и комиссия.
        self.panel._handle_callback(self.call("nat:demp_cb_mode:with"))
        self.assertEqual(self.native.cashback_mode(), "with")
        self.panel._handle_callback(self.call("nat:demp_cb_fee"))
        message = SimpleNamespace(
            text="3", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(
            message, self.panel._pending[111])
        self.assertEqual(self.native.withdraw_fee_percent(), 3.0)
        self.assertIn("Кэшбек в демпинге", self.last_text())

    def test_rule_screen_formula_lines(self):
        self.native.toggle_cashback_game("cashback_games", 129)
        self.native.set_setting("price_optimizer", "cashback_mode", "with")
        self.native.set_setting("price_optimizer", "min_profit", 10)
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        text = self.last_text()
        self.assertIn("🛒 Цена закупа без кэшбека: 100.00 ₽", text)
        self.assertIn("💳 Кэшбек: −1.00 ₽", text)
        self.assertIn("🧾 Себестоимость: 99.00 ₽", text)
        self.assertIn("🏦 Комиссия на вывод 3% от цены продажи: +3.37 ₽", text)
        self.assertIn("💵 Мин. прибыль: +10 ₽", text)
        self.assertIn("🛡 Итоговый мин по СБП: 130.36 ₽", text)
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("nat:demp_r_edit:111:purchase_price", buttons)


if __name__ == "__main__":
    unittest.main()


class TestBackNavigation(PanelBase):
    """Аудит кнопок Назад: каждый вложенный экран возвращается
    именно на экран, откуда пришли, верхний уровень — в меню."""

    def setUp(self):
        super().setUp()
        self.engine.lots_cache.upsert_lots([
            {"id": 111, "title": "300 gold", "price": 234.0, "active": True,
             "category_id": 129, "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы",
             "amount": 10},
            {"id": 112, "title": "60 алмазов", "price": 100.0,
             "active": False, "category_id": 129,
             "category_name": "Mobile Legends",
             "subcategory_id": 948, "subcategory_name": "Донат",
             "amount": 5},
            {"id": 113, "title": "100 BC", "price": 50.0, "active": True,
             "category_id": 200, "category_name": "Black Russia",
             "subcategory_id": 300, "subcategory_name": "Валюта",
             "amount": 1},
        ])
        rule = {"active": True, "triggers": "300 gold", "min_price": 216.0,
                "min_base_price": 200.0, "purchase_price": 100.0,
                "max_price": 99999, "price_step": 0.01, "rounding": 0.01,
                "min_rating": 4, "skip_no_rating": True,
                "outbid_offline": False, "subcategory_id": 1425,
                "title": "300 gold"}
        self.native.save_price_rules({
            "111": rule,
            "112": dict(rule, subcategory_id=948, title="60 алмазов"),
            "113": dict(rule, subcategory_id=300, title="100 BC")})
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.16, "at": time.time()}}
        from spacefunpay.delivery import DeliveryRule
        delivery = DeliveryRule(name="300 gold", goods_file="",
                                infinite=True,
                                template="$photo=187904134",
                                photo_id=187904134)
        self.config.section("delivery")["rules"] = [delivery.to_dict()]
        self.config.section("auto_response")["rules"] = [
            {"trigger": "привет", "mode": "contains",
             "response": "здравствуйте", "enabled": True}]
        self.config.set_seller_command("/готово", "готово текст", True)
        self.config.section("blacklist")["usernames"] = ["badguy"]
        # Фейковая синхронизация чатов для её экранов.
        self.panel.chat_sync = SimpleNamespace(
            enabled=True, group_id=-1001, bots=[], settings={},
            status=lambda: {"enabled": True, "group_id": -1001,
                            "ready": True, "threads": 3, "bots": 0,
                            "bots_ready": 0, "sync": {}},
            toggle_setting=lambda name: True)

    def title(self):
        import re as _re
        text = _re.sub(r"<[^>]+>", "", self.last_text() or "").strip()
        return text.split("\n")[0] if text else ""

    def walk(self, steps):
        """steps: [(callback, фрагмент заголовка), ...] от главного меню;
        затем Назад по всем шагам обратно до главного меню."""
        self.panel.show_main_menu(111, fresh=True)
        self.assertIn("панель управления", self.title())
        for data, fragment in steps:
            self.panel._handle_callback(self.call(data))
            self.assertIn(fragment, self.last_text(),
                          f"после {data}: {self.title()}")
        for _data, fragment in reversed(steps[:-1]):
            self.panel._handle_callback(self.call("panel:back"))
            self.assertIn(fragment, self.last_text(),
                          f"назад к {fragment}: {self.title()}")
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("панель управления", self.title())

    def test_status_and_greeting(self):
        self.walk([("menu:status", "Статус и статистика")])
        # Старые заказы грузятся в фоне: экран загрузки, затем результат,
        # назад с результата — в статус, не в меню.
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:status"))
        self.panel._handle_callback(self.call("nat:old"))
        import time as _time
        _time.sleep(0.3)
        self.assertIn("заказов старше", self.last_text())
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Статус и статистика", self.last_text())
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("панель управления", self.title())
        self.walk([("menu:greeting", "Приветствие покупателя"),
                   ("tpl:edit:greeting", "Приветствие")])

    def test_answers(self):
        self.walk([("menu:answers", "Автоответы"),
                   ("ans:commands", "Команды продавца"),
                   ("ans:cmd:0", "/готово")])
        self.walk([("menu:answers", "Автоответы"),
                   ("ans:rules", "Автоответы покупателям"),
                   ("ans:rule:0", "привет")])

    def test_delivery(self):
        self.walk([("menu:delivery", "Автовыдача"),
                   ("del:rule:0", "300 gold"),
                   ("del:photo:0", "Фото")])
        self.walk([("menu:delivery", "Автовыдача"),
                   ("del:photos", "Фото автовыдачи")])
        self.walk([("menu:delivery", "Автовыдача"),
                   ("del:thankyou", "Благодарность")])

    def test_lots(self):
        self.walk([("menu:lots", "Мои лоты"),
                   ("lot:game:129:0", "Mobile Legends"),
                   ("lot:sec:1425:0", "Алмазы"),
                   ("lot:info:111", "300 gold")])
        # Игра с одним разделом: сразу лоты, назад — к играм.
        self.walk([("menu:lots", "Мои лоты"),
                   ("lot:game:200:0", "Валюта"),
                   ("lot:info:113", "100 BC")])

    def test_raise_orders_blacklist(self):
        self.walk([("menu:raise", "Автоподнятие")])
        for sub, fragment in (
                ("ord:after_payment", "после оплаты"),
                ("ord:confirm_reply", "После подтверждения"),
                ("nat:confirm", "Напоминание подтвердить"),
                ("ord:review_reply", "Ответ на отзыв"),
                ("nat:review", "Повторные напоминания")):
            self.walk([("menu:orders", "Заказы и отзывы"),
                       (sub, fragment)])
        self.walk([("menu:orders", "Заказы и отзывы"),
                   ("nat:confirm", "Напоминание подтвердить"),
                   ("nat:confirm_text", "Текст напоминания")])
        self.walk([("menu:blacklist", "Чёрный список"),
                   ("nat:refund", "Авто-возврат")])

    def test_demping(self):
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_game:129:0", "Mobile Legends"),
                   ("nat:demp_section:129:1425:0", "Алмазы"),
                   ("nat:demp_rule:111", "Настройки лота"),
                   ("nat:demp_r_edit:111:purchase_price",
                    "Цена закупа")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_cashback", "Кэшбек в демпинге"),
                   ("nat:demp_cb_games:cashback_games:0",
                    "Игры, где кэшбек применяется")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_tpl", "Шаблон демпинга")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_mass_pick:0", "Массово"),
                   ("nat:demp_mass_game:129:0", "Лотов без правила")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_help", "Как работает демпинг")])

    def test_chatsync_notify_funpay_users(self):
        self.walk([("menu:chatsync", "Синхронизация чатов"),
                   ("csync:settings", "настройки")])
        self.walk([("menu:chatsync", "Синхронизация чатов"),
                   ("csync:bot_add", "токен")])
        self.walk([("menu:notify", "Уведомления"),
                   ("ntf:add_chat", "чат")])
        self.walk([("menu:funpay", "FunPay"),
                   ("set:proxies", "Прокси")])
        self.walk([("menu:funpay", "FunPay"),
                   ("nat:sras", "SRAS")])
        self.walk([("menu:users", "Пользователи панели"),
                   ("usr:info:111", "111")])

    def test_settings_time(self):
        self.walk([("menu:settings", "Настройки и система"),
                   ("set:time", "Время"),
                   ("set:time:demping", "Демпинг")])
        self.walk([("menu:settings", "Настройки и система"),
                   ("sys:logs", "логи")])
        self.walk([("menu:settings", "Настройки и система"),
                   ("set:about", "SpaceFunPay")])
        self.walk([("menu:update", "Обновление бота")])

    def test_toggle_does_not_replay_on_back(self):
        # Тоггл на экране, затем глубже и назад: тоггл не должен
        # выполниться второй раз.
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:notify"))
        before = self.config.section("notifications").get("new_order")
        self.panel._handle_callback(self.call("ntf:toggle:new_order"))
        toggled = self.config.section("notifications").get("new_order")
        self.assertNotEqual(before, toggled)
        self.panel._handle_callback(self.call("ntf:add_chat"))
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Уведомления", self.last_text())
        self.assertEqual(
            self.config.section("notifications").get("new_order"), toggled)
