"""1.9.32: после правки лота «Назад» не возвращает в тот же лот.

Причина: приглашение ввода клало экран-владелец в стек, а возврат на
него после сохранения запись не снимал (плюс экран «⏳ читаю параметры»
добавлял дубль раздела). Назад к лотам выглядел верно, а следующий
назад к разделам игры перекидывал обратно в отредактированный лот.
Тот же паттерн был у демпинга (правка закупа) и автовыдачи (шаблон).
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

from spacefunpay import __version__  # noqa: E402


class TestBackAfterEdit(PaginationBackBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.35")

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

    def test_lot_edit_then_back_to_sections(self):
        self.engine.lot_detail = lambda lot_id: {
            "active": True, "price": 100.0, "amount": 10,
            "title_ru": "Лот 00", "currency": "RUB",
            "auto_delivery": False, "deactivate_after_sale": False,
            "images": [], "payment_msg_ru": "Пришлите ID",
            "description_ru": "Описание"}
        self.engine.update_lot_field = lambda *a, **k: None
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0",
                     "lot:info:1000"):
            self.press(data)
        self.wait_text("Сообщение после оплаты")
        self.press("lot:price:1000")
        self.panel._handle_pending(self.message("129,50"),
                                   self.panel._pending[111])
        self.assertIn("Было", self.last_text())
        self.press("lot:editdo:1000:price")
        self.wait_text("Сообщение после оплаты")
        self.press("panel:back")
        self.assertIn("Алмазы", self.last_text(), "назад к лотам раздела")
        self.press("panel:back")
        self.assertIn("Выберите раздел", self.last_text(),
                      "назад к разделам игры, а не снова в лот")
        self.press("panel:back")
        self.assertIn("Мои лоты", self.last_text())

    def test_demping_purchase_edit_then_back(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:demping", "nat:demp_game:129:0",
                     "nat:demp_section:129:1425:0", "nat:demp_rule:1000"):
            self.press(data)
        self.press("nat:demp_r_edit:1000:purchase_price")
        self.panel._handle_pending(self.message("90"),
                                   self.panel._pending[111])
        self.assertIn("Цена закупа", self.last_text())
        self.press("panel:back")
        self.assertIn("Алмазы", self.last_text(),
                      "назад к лотам демпинга, а не снова в правило")
        self.press("panel:back")
        self.assertIn("Mobile Legends", self.last_text())

    def test_delivery_template_edit_then_back(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:delivery")
        self.press("del:rule:0")
        self.assertIn("Правило автовыдачи", self.last_text())
        self.press("del:template:0")
        self.panel._handle_pending(self.message("Новый шаблон $goods"),
                                   self.panel._pending[111])
        self.assertIn("Правило автовыдачи", self.last_text())
        self.press("panel:back")
        self.assertIn("Автовыдача", self.last_text(),
                      "назад к списку правил, а не снова в правило")
        self.assertNotIn("Правило автовыдачи", self.last_text())


if __name__ == "__main__":
    unittest.main()
