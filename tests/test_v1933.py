"""1.9.33: закуп на экране любого лота, правило создаётся вводом.

У лота «Сумеречный пропуск» (39702620) правила демпинга не было, и
блок «📉 Демпинг» с кнопкой закупа на экране лота не показывался.
Теперь блок есть всегда; ввод закупа без правила создаёт правило как
при массовом добавлении (ключи из названия, шаблон по умолчанию) и
возвращает на экран лота.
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


class TestLotZakupNoRule(PaginationBackBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.42")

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

    def open_lot_without_rule(self):
        rules = dict(self.native.price_rules())
        del rules["1000"]
        self.native.save_price_rules(rules)
        self.engine.lot_detail = lambda lot_id: {
            "active": True, "price": 949.784, "amount": 10,
            "title_ru": "Лот 00", "currency": "RUB",
            "auto_delivery": False, "deactivate_after_sale": False,
            "images": [], "payment_msg_ru": "Пришлите ID",
            "description_ru": "Описание"}
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0",
                     "lot:info:1000"):
            self.press(data)
        self.wait_text("Сообщение после оплаты")

    def test_block_and_button_without_rule(self):
        self.open_lot_without_rule()
        text = self.last_text()
        self.assertIn("📉", text)
        self.assertIn("🛒 Цена закупа: не задана", text)
        screen = (self.bot.edited or self.bot.sent)[-1]
        callbacks = [data for _t, data in buttons_of(screen.markup)]
        self.assertIn("lot:zakup:1000", callbacks)

    def test_zakup_input_creates_rule_and_returns_to_lot(self):
        self.open_lot_without_rule()
        self.press("lot:zakup:1000")
        self.assertIn("Цена закупа без кэшбека", self.last_text())
        self.panel._handle_pending(self.message("764.75"),
                                   self.panel._pending[111])
        # 1.9.42: сначала подтверждение ключевых слов, не создание.
        self.assertIn("Создать правило демпинга?", self.last_text())
        self.assertNotIn("1000", self.native.price_rules())
        self.press("lot:rulekeys:1000")
        self.panel._handle_pending(self.message("565 алмазов"),
                                   self.panel._pending[111])
        self.press("lot:rulecreate:1000")
        self.wait_text("🛒 Цена закупа без кэшбека: 764.75 ₽")
        rule = self.native.price_rules()["1000"]
        self.assertEqual(rule["purchase_price"], 764.75)
        self.assertEqual(rule["subcategory_id"], 1425)
        self.assertTrue(rule["triggers"])
        self.assertIn("🏷 Цена продажи (базовая):", self.last_text())
        self.assertIn("🛡 Итоговый мин по СБП:", self.last_text())

    def test_zero_without_rule_creates_nothing(self):
        self.open_lot_without_rule()
        self.press("lot:zakup:1000")
        self.panel._handle_pending(self.message("0"),
                                   self.panel._pending[111])
        self.wait_text("🛒 Цена закупа: не задана")
        self.assertNotIn("1000", self.native.price_rules())


if __name__ == "__main__":
    unittest.main()
