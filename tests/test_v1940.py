"""1.9.41: кнопка «Назад» — явный стек кадров со снапшотами.

Maxim: «пофикси кнопку назад она дико тупит и работает неправильно и
перекидывает не в те разделы… вот прям везде ее открывай и чини».
Полный обход панели на харнессе нашёл: зацикливание в режиме выбора,
«В меню» не сбрасывало стек, подтверждения с >2 строк считались
разделами, вход в список с пагинацией считался листанием, тогглы
команд/фото/пресеты времени плодили дубли экранов, а переигрывание
callback по «Назад» дёргало FunPay API. Теперь стек — явные кадры:
навигация пушит кадр, действие остаётся на владельце, ввод/
подтверждение/прогресс — transient поверх владельца, «Назад»
мгновенно рендерит снапшот предыдущего кадра.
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


class NavBase(PaginationBackBase):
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

    def route(self):
        cur = self.panel._nav_current.get(111)
        return cur["route"] if cur else None

    def stack(self):
        return [f["route"] for f in self.panel._nav_stack.get(111, [])]

    def open_lot(self, lot_id=1000):
        self.engine.lot_detail = lambda lid: {
            "active": True, "price": 485.687, "amount": 10,
            "title_ru": "Лот 00", "currency": "RUB",
            "auto_delivery": False, "deactivate_after_sale": False,
            "images": [], "payment_msg_ru": "Пришлите ID",
            "description_ru": "Описание"}
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0",
                     f"lot:info:{lot_id}"):
            self.press(data)
        self.wait_text("Сообщение после оплаты")


class TestExplicitStack(NavBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.41")

    def test_selection_back_does_not_loop(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        self.press("lot:sel:on:home:0")
        self.assertIn("Выбор игр и лотов", self.last_text())
        self.press("panel:back")
        self.assertIn("Мои лоты и демпинг", self.last_text())
        self.assertNotIn("Выбор игр и лотов", self.last_text())
        self.assertIsNone(self.panel._selection(111))
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())

    def test_selection_deep_back_and_cancel(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:sel:on:home:0",
                     "lot:game:129:0", "lot:sec:1425:0"):
            self.press(data)
        self.press("panel:back")
        self.assertIn("Mobile Legends", self.last_text())
        self.press("lot:sel:cancel")
        self.assertIn("Mobile Legends", self.last_text())
        self.assertIsNone(self.panel._selection(111))
        self.press("panel:back")
        self.assertIn("Мои лоты и демпинг", self.last_text())
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())

    def test_to_menu_resets_stack(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0"):
            self.press(data)
        self.press("menu:main")
        self.assertIn("панель управления", self.last_text())
        self.assertEqual(self.stack(), [])
        self.press("menu:delivery")
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())

    def test_filter_and_pagination_back_to_game(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0",
                     "lot:filter:1425:demp", "lot:spage:1425:1",
                     "lot:sort:1425"):
            self.press(data)
        self.press("panel:back")
        self.assertIn("Mobile Legends", self.last_text())
        self.assertNotIn("Алмазы", self.last_text().split("\n")[0])
        self.press("panel:back")
        self.assertIn("Мои лоты и демпинг", self.last_text())

    def test_search_input_cancel_and_results_back(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        self.press("lot:search")
        self.press("panel:cancel")
        self.assertIn("Мои лоты и демпинг", self.last_text())
        self.press("lot:search")
        self.panel._handle_pending(self.message("Лот 01"),
                                   self.panel._pending[111])
        self.assertIn("Лот 01", self.last_text())
        self.press("panel:back")
        self.assertIn("Мои лоты и демпинг", self.last_text())
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())

    def test_bulk_confirm_cancel_back_to_game(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0",
                     "lot:bulk:g:129:off"):
            self.press(data)
        self.assertIn("Выключить лоты", self.last_text())
        self.press("panel:back")
        self.assertIn("Mobile Legends", self.last_text())
        self.press("panel:back")
        self.assertIn("Мои лоты и демпинг", self.last_text())

    def test_zakup_create_confirm_keys_back_to_lot(self):
        rules = dict(self.native.price_rules())
        del rules["1000"]
        self.native.save_price_rules(rules)
        self.open_lot()
        self.press("lot:zakup:1000")
        self.panel._handle_pending(self.message("90"),
                                   self.panel._pending[111])
        self.assertIn("Создать правило демпинга", self.last_text())
        self.assertIn("ключевые слова", self.last_text())
        self.press("panel:back")
        self.assertIn("Сообщение после оплаты", self.last_text())
        self.press("panel:back")
        self.assertIn("Алмазы", self.last_text())

    def test_keywords_shown_in_full_on_lot(self):
        long_keys = ("1000 алмазов, пополнение по id | "
                     "1000 diamonds, top up by id | "
                     "тысяча алмазов, только ру регион")
        rules = dict(self.native.price_rules())
        rules["1000"] = dict(rules["1000"], triggers=long_keys)
        self.native.save_price_rules(rules)
        self.open_lot()
        self.assertIn(f"🔑 Ключевые слова: {long_keys}", self.last_text())

    def test_command_toggle_no_duplicate_screen(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:answers", "ans:commands", "ans:cmd:0",
                     "ans:cmd_toggle:0", "ans:cmd_toggle:0"):
            self.press(data)
        self.press("panel:back")
        self.assertIn("Команды продавца", self.last_text())
        self.press("panel:back")
        self.assertIn("Автоответы", self.last_text())

    def test_time_preset_no_duplicate_screen(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:settings", "set:time", "set:time:backup",
                     "set:time_preset:backup:86400",
                     "set:time_daily_preset:backup",
                     "set:time_off:backup"):
            self.press(data)
        # Пресеты остаются на экране расписания (с заметкой сверху),
        # «Назад» — в список расписаний, без дублей экрана.
        self.assertIn("Отправка бэкапа", self.last_text())
        self.press("panel:back")
        self.assertIn("Время", self.last_text())
        self.press("panel:back")
        self.assertIn("Настройки и система", self.last_text())

    def test_cashback_groups_back(self):
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "nat:demp_cashback",
                     "nat:demp_cb_games:cashback_games:0"):
            self.press(data)
        self.press("panel:back")
        self.assertIn("Кэшбек в демпинге", self.last_text())
        self.press("panel:back")
        self.assertIn("Мои лоты и демпинг", self.last_text())

    def test_donatov_back(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:donatov")
        self.assertIn("Donatov", self.last_text())
        self.press("don:interval")
        self.press("panel:cancel")
        self.assertIn("Donatov", self.last_text())
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())

    def test_every_main_section_back_to_menu(self):
        for data in ("menu:status", "menu:greeting", "menu:answers",
                     "menu:delivery", "menu:lots", "menu:raise",
                     "menu:orders", "menu:blacklist", "menu:donatov",
                     "menu:chatsync", "menu:notify", "menu:funpay",
                     "menu:users", "menu:settings", "menu:update"):
            self.panel.show_main_menu(111, fresh=True)
            self.press(data)
            self.press("panel:back")
            self.assertIn("панель управления", self.last_text(),
                          f"назад из {data}")
            self.assertEqual(self.stack(), [], data)

    def test_back_never_replays_lot_api(self):
        calls = []
        self.engine.lot_detail = lambda lid: calls.append(lid) or {
            "active": True, "price": 1.0, "amount": 1,
            "title_ru": "Лот 00", "currency": "RUB",
            "auto_delivery": False, "deactivate_after_sale": False,
            "images": [], "payment_msg_ru": "", "description_ru": ""}
        self.open_lot()
        calls.clear()
        self.press("panel:back")   # раздел
        self.press("panel:back")   # игра
        self.press("panel:back")   # лоты и демпинг
        self.press("panel:back")   # меню
        self.assertEqual(calls, [])
        self.assertIn("панель управления", self.last_text())


class TestEmptyLists(NavBase):
    def setUp(self):
        super().setUp()
        self.engine.lots_cache.upsert_lots([])
        self.native.save_price_rules({})
        self.config.section("delivery")["rules"] = []
        self.config.section("blacklist")["usernames"] = []
        self.config.section("telegram")["admin_ids"] = [111]

    def test_empty_sections_back(self):
        for data in ("menu:lots", "menu:delivery", "menu:blacklist",
                     "menu:users", "menu:donatov"):
            self.panel.show_main_menu(111, fresh=True)
            self.press(data)
            self.press("panel:back")
            self.assertIn("панель управления", self.last_text(), data)


if __name__ == "__main__":
    unittest.main()
