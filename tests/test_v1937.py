"""1.9.37: мультивыбор игр и лотов в «Мои лоты и демпинг»."""
from __future__ import annotations

import importlib.util
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v1936_harness", Path(__file__).with_name("test_v1936.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
MergedBase = _h.MergedBase

from spacefunpay import __version__  # noqa: E402


class TestSelection(MergedBase):
    def setUp(self):
        super().setUp()
        # Вторая игра для выбора из разных игр.
        self.engine.lots_cache.upsert_lots([
            {"id": 3000, "title": "Чужой лот", "price": 10.0,
             "active": False, "category_id": 777,
             "category_name": "Другая игра", "subcategory_id": 888,
             "subcategory_name": "Раздел", "amount": 1}])
        self.bulk_calls = []
        self.engine.bulk_set_lots_active = (
            lambda ids, active, progress=None: (
                self.bulk_calls.append(("active", list(ids), active)),
                {"total": len(ids), "ok": len(ids), "skipped": 0,
                 "errors": 0, "error_texts": []})[1])
        self.engine.bulk_adjust_lots_price = (
            lambda ids, pct, progress=None: (
                self.bulk_calls.append(("pct", list(ids), pct)),
                {"total": len(ids), "ok": len(ids), "skipped": 0,
                 "errors": 0, "error_texts": []})[1])
        self.raised = []
        self.engine.raise_game = lambda cat: self.raised.append(cat)

    def wait_note(self, fragment):
        for _ in range(300):
            notes = self.panel._panel_notes.get(111) or []
            if any(fragment in n for n in notes):
                return
            if fragment in self.last_text():
                return
            time.sleep(0.02)
        self.fail(f"нет {fragment!r}")

    def test_version(self):
        self.assertEqual(__version__, "1.9.45")

    def test_select_game_then_uncheck_lot_honest_counts(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        self.assertIn("lot:sel:on:home:0", self.callbacks())
        self.press("lot:sel:on:home:0")
        self.assertIn("Выбор игр и лотов", self.last_text())
        self.assertIn("lot:sel:game:129:0", self.callbacks())
        self.press("lot:sel:game:129:0")  # вся ML: 13 лотов
        games, lots = self.panel._selection_counts(111)
        self.assertEqual((games, lots), (1, 13))
        self.assertTrue(any(t.startswith("✅ 🎮 Mobile Legends")
                            for t in self.button_texts()))
        # Внутрь игры/раздела: снять один лот — игра уже не целиком.
        self.press("lot:game:129:0")
        self.press("lot:sec:1425:0")
        self.press("lot:sel:lot:1000:1425:0")
        games, lots = self.panel._selection_counts(111)
        self.assertEqual((games, lots), (0, 12))
        # Пагинация раздела выбор не теряет.
        self.press("lot:spage:1425:1")
        self.assertIn("Выбрано: игр 0, лотов 12", self.last_text())
        self.press("lot:sel:lot:1011:1425:1")
        self.assertEqual(self.panel._selection_counts(111), (0, 11))
        # Другая игра добирается тем же выбором.
        self.press("lot:games:0")
        self.press("lot:sel:game:777:0")
        self.assertEqual(self.panel._selection_counts(111), (1, 12))

    def test_select_all_page_section_clear_cancel(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        self.press("lot:sel:on:home:0")
        self.press("lot:sel:allgames:0")
        self.assertEqual(self.panel._selection_counts(111)[1], 14)
        self.press("lot:sel:clear")
        self.assertEqual(self.panel._selection_counts(111), (0, 0))
        # Отмена возвращает туда, откуда вошли (главный экран раздела).
        self.press("lot:sel:cancel")
        self.assertIsNone(self.panel._selection(111))
        self.assertIn("Мои лоты и демпинг", self.last_text())
        self.assertIn("lot:sel:on:home:0", self.callbacks())
        # Выбор всего раздела из экрана раздела.
        self.press("lot:game:129:0")
        self.press("lot:sec:1425:0")
        self.assertIn("lot:sel:on:sec:1425:0", self.callbacks())
        self.press("lot:sel:on:sec:1425:0")
        self.press("lot:sel:allsec:1425:0")
        self.assertEqual(self.panel._selection_counts(111), (0, 12))
        self.press("lot:sel:cancel")
        self.assertIn("Алмазы", self.last_text())

    def _select_two(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        self.press("lot:sel:on:home:0")
        self.press("lot:sel:game:777:0")       # лот 3000, выключен, без правила
        self.press("lot:game:129:0")
        self.press("lot:sec:1425:0")
        self.press("lot:sel:lot:1000:1425:0")  # лот с правилом
        self.press("lot:sel:done")
        self.assertIn("Действия с выбранным", self.last_text())
        self.assertIn("лотов 2", self.last_text())

    def test_actions_on_off_pct_raise(self):
        self._select_two()
        for data in ("lot:sel:act:on", "lot:sel:act:off",
                     "lot:sel:act:pct", "lot:sel:act:adddemp",
                     "lot:sel:act:ruleson", "lot:sel:act:rulesoff",
                     "lot:sel:act:raise"):
            self.assertIn(data, self.callbacks(), data)
        # Включить: подтверждение считает только выключенные.
        self.press("lot:sel:act:on")
        self.assertIn("Будет изменено: <b>1</b>", self.last_text())
        self.press("lot:sel:do:on")
        self.wait_note("Включить лоты: успешно 2")
        self.assertEqual(self.bulk_calls[-1][0], "active")
        self.assertEqual(sorted(self.bulk_calls[-1][1]), [1000, 3000])
        self.assertTrue(self.bulk_calls[-1][2])
        # Цены ±% через ввод.
        self.press("lot:sel:done")
        self.press("lot:sel:act:pct")
        message = SimpleNamespace(
            text="10", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending(message, self.panel._pending[111])
        self.assertIn("Цены +10%", self.last_text())
        self.press("lot:sel:do:pct")
        self.wait_note("Цены ±%: успешно 2")
        self.assertEqual(self.bulk_calls[-1], ("pct", [3000, 1000], 10.0)
                         if self.bulk_calls[-1][1] == [3000, 1000]
                         else ("pct", [1000, 3000], 10.0))
        # Поднять: по играм выбранных лотов.
        self.press("lot:sel:done")
        self.press("lot:sel:act:raise")
        self.assertIn("Будет изменено: <b>2</b> игр", self.last_text())
        self.press("lot:sel:do:raise")
        self.wait_note("Поднять лоты: успешно 2")
        self.assertEqual(sorted(self.raised), [129, 777])

    def test_actions_adddemp_and_rules_toggle(self):
        self._select_two()
        self.press("lot:sel:act:adddemp")
        self.assertIn("Будет изменено: <b>1</b>", self.last_text())
        self.press("lot:sel:do:adddemp")
        self.wait_note("Добавить в демпинг: успешно 1")
        self.assertIn("3000", self.native.price_rules())
        # Выключить правила выбранных.
        self.press("lot:sel:done")
        self.press("lot:sel:act:rulesoff")
        self.press("lot:sel:do:rulesoff")
        self.wait_note("Выключить правила демпинга: успешно 2")
        rules = self.native.price_rules()
        self.assertFalse(rules["1000"]["active"])
        self.assertFalse(rules["3000"]["active"])
        # Включить обратно.
        self.press("lot:sel:done")
        self.press("lot:sel:act:ruleson")
        self.press("lot:sel:do:ruleson")
        self.wait_note("Включить правила демпинга: успешно 2")
        self.assertTrue(self.native.price_rules()["1000"]["active"])

    def test_selection_callbacks_audit(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        self.press("lot:sel:on:home:0")
        self.press("lot:sel:game:129:0")
        screens = [list(self.callbacks())]
        self.press("lot:game:129:0")
        screens.append(list(self.callbacks()))
        self.press("lot:sec:1425:0")
        screens.append(list(self.callbacks()))
        self.press("lot:sel:done")
        screens.append(list(self.callbacks()))
        skip = ("lot:sel:do:", "lot:sel:cancel", "lot:scan",
                "lot:toggle", "lot:deldo", "url:")
        checked = 0
        for callbacks in screens:
            for data in callbacks:
                if not data or data.startswith(skip):
                    continue
                self.press(data)
                checked += 1
                if 111 in self.panel._pending:
                    self.panel._pending.pop(111, None)
                self.press("panel:back")
        self.assertGreater(checked, 20)


if __name__ == "__main__":
    unittest.main()
