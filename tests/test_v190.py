"""1.9.0: демпинг по логике Maxim, навигация, скрытые предложения."""
from __future__ import annotations

import importlib.util
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_spec = importlib.util.spec_from_file_location(
    "test_v180_harness", Path(__file__).with_name("test_v180.py"))
_harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_harness)
Base = _harness.Base
FakeBot = _harness.FakeBot
buttons_of = _harness.buttons_of

from spacefunpay import __version__  # noqa: E402
from spacefunpay.engine import FunPayEngine, parse_offers_hidden  # noqa: E402
from spacefunpay.native_modules import (  # noqa: E402
    NativeModules, auto_triggers, build_rule_from_lot,
    buyer_to_base_price, normalize_demping_rule,
    sbp_coefficient_from_methods, trigger_matches)
from spacefunpay.telegram_bot import TelegramPanel  # noqa: E402


def seller(id_, stars=5, online=True, username="comp"):
    return SimpleNamespace(id=id_, stars=stars, online=online,
                           username=username)


def lot(id_, price, description, seller_obj):
    return SimpleNamespace(id=id_, price=price, description=description,
                           seller=seller_obj)


class DempingBase(Base):
    def setUp(self):
        super().setUp()
        self.notes = []
        self.native = NativeModules(
            self.base, self.config,
            lambda text, *a, **k: self.notes.append(text))
        self.sent = []
        account = SimpleNamespace(
            id=777, username="Scaryseller",
            calc=lambda *a, **kw: SimpleNamespace(methods=[
                SimpleNamespace(name="Банковская карта RU", price=1212.77,
                                currency="₽"),
                SimpleNamespace(name="СБП (оплата по QR)", price=1160.9,
                                currency="₽")]))
        self.native.engine = SimpleNamespace(
            account=account,
            handler=SimpleNamespace(
                send_chat_message=lambda chat_id, text: None),
            lots_cache=SimpleNamespace(lots={}, get_lot=lambda i: None),
            set_lot_price=lambda lot_id, price: self.sent.append(
                (lot_id, price)) or True)
        self.native._sleep = lambda _s: None
        self.native.set_setting("price_optimizer", "enabled", True)

    def rule(self, **over):
        rule = {"active": True, "triggers": "300 gold | 300 золота",
                "min_price": 257.17, "max_price": 99999,
                "price_step": 0.01, "rounding": 0.01, "min_rating": 4,
                "skip_no_rating": True, "outbid_offline": False,
                "subcategory_id": 1425, "title": "300 gold"}
        rule.update(over)
        return rule


class TestDempingLogic(DempingBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.37")

    def test_keys_or_comma_and_number_boundary(self):
        self.assertTrue(trigger_matches("300 gold | 300 золота",
                                        "Продам 300 золота быстро"))
        self.assertTrue(trigger_matches("300 gold | 300 золота",
                                        "300 gold ML"))
        self.assertFalse(trigger_matches("300 gold | 300 золота",
                                         "1300 gold"))
        # Запятая в импортированных правилах — обязательные части.
        self.assertTrue(trigger_matches("100 золота, пополнение по id",
                                        "100 золота, пополнение по id"))
        self.assertFalse(trigger_matches("100 золота, пополнение по id",
                                         "100 золота"))

    def test_sbp_coefficient_and_base_price(self):
        methods = [SimpleNamespace(name="Банковская карта RU",
                                   price=263.87, currency="₽"),
                   SimpleNamespace(name="СБП (оплата по QR)",
                                   price=252.59, currency="₽")]
        coef = sbp_coefficient_from_methods(methods, 234.0)
        self.assertAlmostEqual(coef, 252.59 / 234.0, places=6)
        base = buyer_to_base_price(257.17, coef)
        self.assertGreaterEqual(base * coef, 257.17)
        self.assertLess(base * coef, 257.17 + 0.01)

    def test_min_price_is_sbp_floor(self):
        # Конкурент 250 по СБП ниже мин 257.17: цель — пол 257.17,
        # базовая цена пересчитана коэффициентом 1.1609.
        self.native.save_price_rules({"111": self.rule()})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native._public_lots = lambda sub: [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(222, 250.0, "300 gold", seller(2, stars=5)),
        ]
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        lot_id, base_price = self.sent[0]
        self.assertEqual(lot_id, 111)
        self.assertGreaterEqual(base_price * 1.1609, 257.17)
        self.assertLess(base_price * 1.1609, 257.18)

    def test_rating_no_rating_offline_filters(self):
        self.native.save_price_rules({"111": self.rule(min_price=10)})
        public = [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(201, 100.0, "300 gold", seller(2, stars=3)),     # рейтинг <4
            lot(202, 90.0, "300 gold", seller(3, stars=None)),   # без рейтинга
            lot(203, 80.0, "300 gold", seller(4, stars=5,
                                              online=False)),    # оффлайн
            lot(204, 200.0, "300 gold", seller(5, stars=4)),     # подходит
        ]
        self.native._public_lots = lambda sub: public
        self.native.price_cycle()
        self.assertTrue(any("199.99" in n for n in self.notes), self.notes)
        # Без рейтинга разрешено + обгонять оффлайн: цель от оффлайн 80.
        self.native.save_price_rules({"111": self.rule(
            min_price=10, skip_no_rating=False, outbid_offline=True)})
        self.native.state["price_notified"] = {}
        self.notes.clear()
        self.native.price_cycle()
        self.assertTrue(any("79.99" in n for n in self.notes), self.notes)

    def test_max_cap_without_competitors(self):
        self.native.save_price_rules({"111": self.rule(
            min_price=10, max_price=280.0)})
        self.native._public_lots = lambda sub: [
            lot(111, 250.0, "300 gold", seller(777))]
        self.native.price_cycle()
        self.assertTrue(any("280" in n for n in self.notes), self.notes)

    def test_one_request_per_section_and_dedup(self):
        self.native.save_price_rules({
            "111": self.rule(min_price=10),
            "112": self.rule(min_price=10, triggers="300 gold"),
        })
        calls = []
        self.native._public_lots = lambda sub: calls.append(sub) or [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(112, 300.0, "300 gold", seller(777)),
            lot(222, 200.0, "300 gold", seller(2, stars=5)),
        ]
        self.native.price_cycle()
        self.assertEqual(calls, [1425])  # один запрос на раздел
        first = len(self.notes)
        self.native.price_cycle()
        self.assertEqual(len(self.notes), first)  # та же цель не спамит

    def test_429_backoff(self):
        self.native.save_price_rules({"111": self.rule()})

        def boom(sub):
            raise RuntimeError("429 Too Many Requests")
        self.native._public_lots = boom
        stats = self.native.price_cycle()
        self.assertEqual(stats["errors"], 1)
        self.assertGreater(self.native.state["price_backoff_until"],
                           time.time())

    def test_manual_interval_applies_without_restart(self):
        self.native.set_setting("price_optimizer", "interval_minutes", 2)
        self.native._last_price_cycle = time.time() - 61
        calls = []
        self.native.price_cycle = lambda: calls.append(1) or {}
        self.native.tick()
        self.assertEqual(calls, [])  # минута прошла, интервал 2 — рано
        self.native.set_setting("price_optimizer", "interval_minutes", 1)
        self.native.tick()
        self.assertEqual(calls, [1])

    def test_rule_fields_cleaned(self):
        rule = normalize_demping_rule({
            "active": True, "triggers": "x", "friends": [1],
            "min_one_unit": True, "min_price": 5})
        self.assertNotIn("friends", rule)
        self.assertNotIn("min_one_unit", rule)


class TestDempingAutomation(DempingBase):
    def test_auto_triggers(self):
        self.assertEqual(auto_triggers("300 gold"),
                         "300 gold | 300 золота")
        self.assertEqual(auto_triggers("💎 60 алмазов пополнение по ID"),
                         "60 алмазов | 60 diamonds")
        self.assertEqual(auto_triggers("100 BC Black Coin"),
                         "100 BC | 100 Black Coin")
        self.assertEqual(auto_triggers("86 примогемов быстро"),
                         "86 примогемов")
        self.assertEqual(auto_triggers("Другое количество"),
                         "Другое количество")

    def test_build_rule_from_lot_template(self):
        rule = build_rule_from_lot(
            {"id": 1, "title": "300 gold", "price": 252.59,
             "base_price": 234.0,
             "subcategory_id": 5},
            {"tpl_min_percent": 10, "tpl_price_step": 0.05,
             "tpl_min_rating": 4, "tpl_skip_no_rating": False,
             "tpl_outbid_offline": True, "tpl_max_price": 500},
            sbp_coef=252.59 / 234)
        self.assertEqual(rule["triggers"], "300 gold | 300 золота")
        self.assertAlmostEqual(rule["min_price"], 227.34, places=2)
        self.assertEqual(rule["price_step"], 0.05)
        self.assertEqual(rule["min_rating"], 4)
        self.assertFalse(rule["skip_no_rating"])
        self.assertTrue(rule["outbid_offline"])
        self.assertEqual(rule["max_price"], 500)

    def test_mass_add_skips_existing_and_apply_template(self):
        self.native.save_price_rules({"111": self.rule(min_price=257.17)})
        lots = [
            {"id": 111, "title": "300 gold", "price": 234.0,
             "subcategory_id": 1425},
            {"id": 112, "title": "60 алмазов", "price": 116.09,
             "base_price": 100.0,
             "subcategory_id": 1425},
            {"id": 113, "title": "100 BC", "price": 50.0,
             "subcategory_id": 1425},
        ]
        progress = []
        stats = self.native.mass_add_rules(
            lots, progress=lambda d, t, a: progress.append((d, t, a)))
        self.assertEqual(stats, {"added": 2, "skipped": 1})
        rules = self.native.price_rules()
        # Импортированное правило не затёрто.
        self.assertEqual(rules["111"]["min_price"], 257.17)
        self.assertEqual(rules["112"]["triggers"],
                         "60 алмазов | 60 diamonds")
        # Мин. цена: цена покупателя 116.09 * 0.9 = 104.49.
        self.assertAlmostEqual(rules["112"]["min_price"], 104.49, places=2)
        # Шаблон применяется ко всем, ключи/мин не трогаются.
        self.native.set_setting("price_optimizer", "tpl_min_rating", 5)
        self.native.set_setting("price_optimizer", "tpl_price_step", 0.1)
        self.assertEqual(self.native.apply_template_to_rules(), 3)
        rules = self.native.price_rules()
        self.assertTrue(all(r["min_rating"] == 5 for r in rules.values()))
        self.assertEqual(rules["111"]["min_price"], 257.17)
        self.assertEqual(rules["112"]["triggers"],
                         "60 алмазов | 60 diamonds")


class PanelBase(Base):
    def setUp(self):
        super().setUp()
        self.config.section("funpay")["golden_key"] = "key"
        engine = FunPayEngine(self.config, self.base, self.state,
                              lambda *a, **k: None)
        engine.handler = self.handler
        engine.account = self.account
        engine.running = True
        self.engine = engine
        self.native = NativeModules(self.base, self.config,
                                    lambda *a, **k: None)
        self.native.engine = engine
        self.panel = TelegramPanel(self.config, self.base, self.state,
                                   engine, native=self.native)
        self.bot = FakeBot()
        self.panel.bot = self.bot

    def call(self, data):
        return SimpleNamespace(
            data=data, id="cb1",
            from_user=SimpleNamespace(id=111),
            message=SimpleNamespace(
                message_id=self.panel._panel_message.get(111, 50),
                chat=SimpleNamespace(id=111)))

    def last_text(self):
        if self.bot.edited:
            return self.bot.edited[-1].text
        return self.bot.sent[-1].text

    def last_buttons(self):
        markup = (self.bot.edited[-1].markup if self.bot.edited
                  else self.bot.sent[-1].markup)
        return buttons_of(markup)


class TestNavigation(PanelBase):
    def test_menu_and_start_send_fresh_message(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:status"))
        sent_before = len(self.bot.sent)
        # /menu: новое сообщение, не edit старого.
        self.panel.show_main_menu(111, fresh=True)
        self.assertEqual(len(self.bot.sent), sent_before + 1)
        self.assertIn("панель", self.bot.sent[-1].text)
        self.assertNotIn("Модули:", self.bot.sent[-1].text)
        # Стек сброшен: назад из статуса ведёт в главное меню.
        self.panel._handle_callback(self.call("menu:status"))
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("панель", self.last_text())

    def test_back_returns_to_source_menu(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:answers"))
        self.panel._handle_callback(self.call("ans:commands"))
        self.assertIn("Команды продавца", self.last_text())
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Автоответы", self.last_text())
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("панель", self.last_text())

    def test_demping_screen_and_manual_interval(self):
        self.native.save_price_rules({"111": {
            "active": True, "triggers": "300 gold", "min_price": 257.17,
            "max_price": 99999, "price_step": 0.01, "rounding": 0.01,
            "min_rating": 4, "skip_no_rating": True,
            "outbid_offline": False, "subcategory_id": 1425,
            "title": "300 gold", "friends": [], "min_one_unit": False}})
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        self.assertIn("Демпинг", self.last_text())
        # Иерархия: игра → раздел → лот; один раздел — сразу лоты.
        self.panel._handle_callback(self.call("nat:demp_game:none:0"))
        self.assertTrue(any("#111" in t for t, _d in self.last_buttons()))
        self.panel._handle_callback(self.call("nat:demp_rule:111"))
        text = self.last_text()
        self.assertIn("257.17", text)  # цена продажи текстом, не кнопкой
        self.assertNotIn("Друзья", text)
        self.assertNotIn("Автоключи", text)
        self.assertNotIn("Мин. 1₽", text)
        # Назад по стеку: раздел → демпинг (выбор раздела пропущен).
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Раздел 1425", self.last_text())
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Демпинг", self.last_text())
        # Ручной интервал.
        self.panel._handle_callback(self.call("nat:demp_interval"))
        message = SimpleNamespace(
            text="2", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(message, self.panel._pending[111])
        self.assertEqual(
            self.native.settings("price_optimizer")["interval_minutes"], 2.0)


    def test_mass_add_and_template_screens(self):
        self.engine.lots_cache.upsert_lots([
            {"id": 201, "title": "300 gold", "price": 234.0, "active": True,
             "category_id": 129, "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы"},
            {"id": 202, "title": "60 алмазов", "price": 100.0,
             "active": True, "category_id": 129,
             "category_name": "Mobile Legends",
             "subcategory_id": 1425, "subcategory_name": "Алмазы"},
        ])
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        buttons = [t for t, _d in self.last_buttons()]
        self.assertTrue(any("Добавить все мои лоты" in t for t in buttons))
        self.assertTrue(any("Шаблон" in t for t in buttons))
        # Подтверждение массового добавления.
        self.panel._handle_callback(self.call("nat:demp_mass:all:0"))
        self.assertIn("Лотов без правила: <b>2</b>", self.last_text())
        self.panel._handle_callback(self.call("nat:demp_mass_yes:all:0"))
        for _ in range(50):
            if len(self.native.price_rules()) == 2:
                break
            time.sleep(0.02)
        self.assertEqual(len(self.native.price_rules()), 2)
        self.assertEqual(self.native.price_rules()["201"]["triggers"],
                         "300 gold | 300 золота")
        # Шаблон: экран и ручной процент.
        self.panel._handle_callback(self.call("nat:demp_tpl"))
        self.assertIn("Шаблон демпинга", self.last_text())
        self.panel._handle_callback(
            self.call("nat:demp_tpl_edit:tpl_min_percent"))
        message = SimpleNamespace(
            text="15", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(message, self.panel._pending[111])
        self.assertEqual(self.native.settings("price_optimizer")
                         ["tpl_min_percent"], 15.0)


SETTINGS_SHOWN = """
<div class="trade-lock-setting-box"><ul class="megaswitch">
<li class="megaswitch-radio active" data-value="0">
<div class="megaswitch-icon"></div><div class="megaswitch-title">
Показывать мои предложения</div></li>
<li class="megaswitch-radio" data-value="1">
<div class="megaswitch-icon"></div><div class="megaswitch-title">
Скрывать мои предложения</div></li></ul></div>"""
SETTINGS_HIDDEN = SETTINGS_SHOWN.replace(
    'megaswitch-radio active" data-value="0"', 'megaswitch-radio" data-value="0"'
).replace('megaswitch-radio" data-value="1"',
          'megaswitch-radio active" data-value="1"')


class TestHiddenOffers(Base):
    def test_parse_both_states(self):
        self.assertFalse(parse_offers_hidden(SETTINGS_SHOWN))
        self.assertTrue(parse_offers_hidden(SETTINGS_HIDDEN))
        self.assertIsNone(parse_offers_hidden("<p>нет</p>"))

    def test_hidden_gates_greeting_and_delivery_not_seller_commands(self):
        self.handler.offers_hidden = True
        self.handler.on_new_message(self.buyer_msg())
        self.assertEqual(self.account.sent, [])  # приветствие выкл
        # Команда продавца работает.
        self.handler.on_new_message(SimpleNamespace(
            id=2, text="/готово", author_id=777, author="Scaryseller",
            chat_id="chat1", chat_name="buyer_max", by_bot=False,
            type=SimpleNamespace(name="NON_SYSTEM")))
        self.assertEqual(len(self.account.sent), 1)
        # Автовыдача по новому заказу не срабатывает.
        delivered = []
        self.handler.delivery = SimpleNamespace(
            deliver=lambda order: delivered.append(order))
        order = SimpleNamespace(
            id="ORD1", status="PAID", chat_id="chat1",
            buyer_username="buyer_max", buyer_id=555, price=100.0,
            title="Донат", order_secrets=None, subcategory=None)
        self.handler.on_new_order(order)
        self.assertEqual(delivered, [])
        # Показываются — приветствие снова работает (в чате без
        # оплаченного заказа; в chat1 заказ оплачен — там тишина).
        self.handler.offers_hidden = False
        self.handler.on_new_message(self.buyer_msg(msg_id=3, chat_id="chat2"))
        self.assertTrue(any("Чем могу помочь" in t
                            for _c, t in self.account.sent))

    def test_engine_check_notifies_once_on_change(self):
        notes = []
        engine = FunPayEngine(self.config, self.base, self.state,
                              lambda text, *a, **k: notes.append(text))
        pages = [SETTINGS_SHOWN, SETTINGS_HIDDEN, SETTINGS_HIDDEN,
                 SETTINGS_SHOWN]
        engine.account = SimpleNamespace(method=lambda *a, **k:
            SimpleNamespace(content=pages.pop(0).encode()))
        self.assertFalse(engine.check_offers_hidden(force=True))
        self.assertEqual(notes, [])  # первый показ — без уведомления
        self.assertTrue(engine.check_offers_hidden(force=True))
        self.assertEqual(len(notes), 1)
        self.assertIn("скрыты", notes[0])
        self.assertTrue(engine.check_offers_hidden(force=True))
        self.assertEqual(len(notes), 1)  # повторно не спамит
        self.assertFalse(engine.check_offers_hidden(force=True))
        self.assertEqual(len(notes), 2)


if __name__ == "__main__":
    unittest.main()
