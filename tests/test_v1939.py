"""1.9.43: создание правила с экрана лота — с подтверждением ключей.

Maxim: лот «Любой донат с магазина - цена за 1 руб» — бот писал
«задай закуп, правило создастся само», но правилу нужны ключевые
слова, а автоподсказка из такого названия даст мусор («1 руб») и
демпинг зацепится за чужие лоты. Теперь после ввода закупа экран
подтверждения: закуп, предложенные ключи, создать/изменить/отмена;
ненадёжная подсказка правило создать не даёт, ключи задаются вручную.
"""
from __future__ import annotations

import importlib.util
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v1914_harness", Path(__file__).with_name("test_v1914.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
PaginationBackBase = _h.PaginationBackBase
buttons_of = _h.buttons_of

from spacefunpay import __version__  # noqa: E402
from spacefunpay.native_modules import suggest_triggers  # noqa: E402


class TestSuggestTriggers(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.43")

    def test_generic_title_unreliable(self):
        triggers, reliable = suggest_triggers(
            "Любой донат с магазина - цена за 1 руб "
            "[⚡ Пополнение по ID]", "Донат")
        self.assertEqual(triggers, "")
        self.assertFalse(reliable)

    def test_nominal_currency_reliable(self):
        triggers, reliable = suggest_triggers("500 + 65 алмазов", "Донат")
        self.assertTrue(reliable)
        self.assertIn("алмазов", triggers)

    def test_known_product_reliable(self):
        for title in ("Сумеречный пропуск", "Gold Pass + 10 уровней",
                      "50 звёзд"):
            triggers, reliable = suggest_triggers(title, "Донат")
            self.assertTrue(reliable, title)
            self.assertTrue(triggers, title)

    def test_no_product_unreliable(self):
        self.assertEqual(suggest_triggers("Лот 00", "Алмазы"), ("", False))


class TestCreateRuleFlow(PaginationBackBase):
    def message(self, text):
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))

    def wait_text(self, fragment):
        for _ in range(100):
            if fragment in self.last_text():
                return
            time.sleep(0.02)
        self.fail(f"нет {fragment!r} в {self.last_text()!r}")

    def callbacks(self):
        screen = (self.bot.edited or self.bot.sent)[-1]
        return [data for _t, data in buttons_of(screen.markup)]

    def open_lot_without_rule(self, title):
        rules = dict(self.native.price_rules())
        del rules["1000"]
        self.native.save_price_rules(rules)
        self.engine.lots_cache.upsert_lots([{
            "id": 1000, "title": title, "price": 100.0, "active": True,
            "category_id": 129, "category_name": "Mobile Legends",
            "subcategory_id": 1425, "subcategory_name": "Алмазы",
            "amount": 10}])
        self.engine.lot_detail = lambda lot_id: {
            "active": True, "price": 100.0, "amount": 10,
            "title_ru": title, "currency": "RUB",
            "auto_delivery": False, "deactivate_after_sale": False,
            "images": [], "payment_msg_ru": "Пришлите ID",
            "description_ru": "Описание"}
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0",
                     "lot:info:1000"):
            self.press(data)
        self.wait_text("Сообщение после оплаты")

    def enter_zakup(self, value="100"):
        self.press("lot:zakup:1000")
        self.panel._handle_pending(self.message(value),
                                   self.panel._pending[111])

    def test_reliable_suggestion_confirm_creates(self):
        self.open_lot_without_rule("500 + 65 алмазов")
        self.enter_zakup("764.75")
        # Правила ещё нет: сначала подтверждение с ключами.
        self.assertNotIn("1000", self.native.price_rules())
        text = self.last_text()
        self.assertIn("Создать правило демпинга?", text)
        self.assertIn("764.75", text)
        self.assertIn("алмазов", text)
        self.assertIn("lot:rulecreate:1000", self.callbacks())
        self.assertIn("lot:rulekeys:1000", self.callbacks())
        self.press("lot:rulecreate:1000")
        self.wait_text("🔑 Ключевые слова:")
        rule = self.native.price_rules()["1000"]
        self.assertEqual(rule["purchase_price"], 764.75)
        self.assertIn("алмазов", rule["triggers"])
        # Ключи видны на экране лота и редактируются там же.
        self.assertIn(rule["triggers"], self.last_text())
        self.assertIn("nat:demp_r_edit:1000:triggers", self.callbacks())

    def test_unreliable_title_requires_manual_keys(self):
        self.open_lot_without_rule(
            "Любой донат с магазина - цена за 1 руб")
        self.enter_zakup("1")
        text = self.last_text()
        self.assertIn("нет номинала или товара", text)
        self.assertIn("вручную", text)
        # Создать с пустыми ключами нельзя.
        self.assertNotIn("lot:rulecreate:1000", self.callbacks())
        self.assertNotIn("1000", self.native.price_rules())
        # Ручной ввод ключей -> подтверждение -> создание.
        self.press("lot:rulekeys:1000")
        self.assertIn("Ключевые слова правила", self.last_text())
        self.panel._handle_pending(
            self.message("любой донат, carx | донат с магазина"),
            self.panel._pending[111])
        self.assertIn("lot:rulecreate:1000", self.callbacks())
        self.assertIn("любой донат, carx", self.last_text())
        self.press("lot:rulecreate:1000")
        self.wait_text("🔑 Ключевые слова:")
        rule = self.native.price_rules()["1000"]
        self.assertEqual(rule["triggers"],
                         "любой донат, carx | донат с магазина")
        self.assertEqual(rule["purchase_price"], 1.0)

    def test_edit_suggested_keys_and_cancel(self):
        self.open_lot_without_rule("500 + 65 алмазов")
        self.enter_zakup("100")
        self.press("lot:rulekeys:1000")
        self.panel._handle_pending(self.message("565 алмазов"),
                                   self.panel._pending[111])
        self.assertIn("565 алмазов", self.last_text())
        self.assertIn("заданы вручную", self.last_text())
        # Отмена: правило не создано, вернулись на лот.
        self.press("lot:info:1000")
        self.wait_text("Сообщение после оплаты")
        self.assertNotIn("1000", self.native.price_rules())
        self.assertNotIn(111, self.panel._pending)

    def test_empty_manual_keys_rejected(self):
        self.open_lot_without_rule("Любой донат с магазина - цена за 1 руб")
        self.enter_zakup("1")
        self.press("lot:rulekeys:1000")
        self.panel._handle_pending(self.message(" | "),
                                   self.panel._pending[111])
        self.assertIn("Пустые ключевые слова", self.last_text())
        self.assertNotIn("1000", self.native.price_rules())


if __name__ == "__main__":
    unittest.main()
