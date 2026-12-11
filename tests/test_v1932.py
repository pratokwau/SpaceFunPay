"""1.9.32: закуп на экране лота в «Мои лоты».

Показ закупа и кнопка «🛒 Цена закупа» были только в демпинге; на
экране лота в «Мои лоты» их не было, Maxim спросил, куда пропали.
Теперь при правиле демпинга лот показывает закуп, расчётную цену
продажи текстом и мин по СБП, кнопка правит то же правило и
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


class TestLotZakup(PaginationBackBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.39")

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

    def open_lot(self):
        self.engine.lot_detail = lambda lot_id: {
            "active": True, "price": 485.687, "amount": 10,
            "title_ru": "Лот 00", "currency": "RUB",
            "auto_delivery": False, "deactivate_after_sale": False,
            "images": [], "payment_msg_ru": "Пришлите ID",
            "description_ru": "Описание"}
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0",
                     "lot:info:1000"):
            self.press(data)
        self.wait_text("Сообщение после оплаты")

    def test_zakup_shown_with_button(self):
        self.open_lot()
        text = self.last_text()
        self.assertIn("🛒 Цена закупа без кэшбека: 100.00 ₽", text)
        self.assertIn("🏷 Цена продажи (базовая):", text)
        self.assertIn("🛡 Итоговый мин по СБП:", text)
        screen = (self.bot.edited or self.bot.sent)[-1]
        callbacks = [data for _t, data in buttons_of(screen.markup)]
        self.assertIn("nat:demp_r_edit:1000:purchase_price", callbacks)

    def test_zakup_edit_returns_to_lot(self):
        self.open_lot()
        self.press("nat:demp_r_edit:1000:purchase_price")
        self.assertIn("Цена закупа без кэшбека", self.last_text())
        self.panel._handle_pending(self.message("90"),
                                   self.panel._pending[111])
        self.wait_text("🛒 Цена закупа без кэшбека: 90.00 ₽")
        self.assertEqual(
            self.native.price_rules()["1000"]["purchase_price"], 90.0)

    def test_no_rule_zakup_block_still_shown(self):
        # 1.9.33: блок демпинга есть у любого лота, без правила закуп
        # «не задана» и кнопка на месте.
        rules = dict(self.native.price_rules())
        del rules["1000"]
        self.native.save_price_rules(rules)
        self.open_lot()
        self.assertIn("🛒 Цена закупа: не задана", self.last_text())
        screen = (self.bot.edited or self.bot.sent)[-1]
        callbacks = [data for _t, data in buttons_of(screen.markup)]
        self.assertIn("lot:zakup:1000", callbacks)


if __name__ == "__main__":
    unittest.main()
