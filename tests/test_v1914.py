"""1.9.14: «Назад» не переключает страницы, а возвращает в прошлое меню.

Причина бага: подпись экрана навигации зависела от числа кнопок,
неполная последняя страница списка считалась новым уровнем стека,
и «Назад» листал страницы. Страницы одного списка — один экран.
"""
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
buttons_of = _h.buttons_of

from spacefunpay import __version__  # noqa: E402
from spacefunpay.delivery import DeliveryRule  # noqa: E402

N = 12  # больше страницы (8/10): вторая страница неполная


class PaginationBackBase(PanelBase):
    def setUp(self):
        super().setUp()
        lots = []
        rules = {}
        for i in range(N):
            lot_id = 1000 + i
            lots.append({
                "id": lot_id, "title": f"Лот {i:02d}", "price": 100.0 + i,
                "active": True, "category_id": 129,
                "category_name": "Mobile Legends",
                "subcategory_id": 1425, "subcategory_name": "Алмазы",
                "amount": 10})
            rules[str(lot_id)] = {
                "active": True, "triggers": f"Лот {i:02d}",
                "min_price": 0, "min_base_price": 0,
                "purchase_price": 100.0, "max_price": 99999,
                "price_step": 0.01, "rounding": 0.01, "min_rating": 0,
                "skip_no_rating": True, "outbid_offline": False,
                "subcategory_id": 1425, "title": f"Лот {i:02d}"}
        # Второй раздел той же игры, чтобы экран разделов не пропускался.
        lots.append({"id": 2000, "title": "Донат лот", "price": 50.0,
                     "active": True, "category_id": 129,
                     "category_name": "Mobile Legends",
                     "subcategory_id": 948, "subcategory_name": "Донат",
                     "amount": 5})
        rules["2000"] = dict(rules["1000"], subcategory_id=948,
                             title="Донат лот")
        self.engine.lots_cache.upsert_lots(lots)
        self.native.save_price_rules(rules)
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.16, "at": time.time()}}
        self.config.section("delivery")["rules"] = [
            DeliveryRule(name=f"Правило {i:02d}", goods_file="",
                         infinite=True, template=f"$photo={5000 + i}",
                         photo_id=5000 + i).to_dict()
            for i in range(N)]
        self.config.section("blacklist")["usernames"] = [
            f"bad{i:02d}" for i in range(N)]
        self.config.section("telegram")["admin_ids"] = [
            111] + [200 + i for i in range(N)]
        for i in range(N):
            self.config.set_seller_command(f"/команда{i:02d}",
                                           f"текст {i}", True)
        self.config.section("auto_response")["rules"] = [
            {"trigger": f"триггер{i:02d}", "mode": "contains",
             "response": "ответ", "enabled": True} for i in range(N)]
        self.panel.chat_sync = SimpleNamespace(
            enabled=True, group_id=-1001, bots=[], settings={},
            status=lambda: {"enabled": True, "group_id": -1001,
                            "ready": True, "threads": 3, "bots": 0,
                            "bots_ready": 0, "sync": {}},
            toggle_setting=lambda name: True)

    def press(self, data):
        self.panel._handle_callback(self.call(data))

    def page_label(self):
        screen = (self.bot.edited or self.bot.sent)[-1]
        for text, _data in buttons_of(screen.markup):
            if "/" in text and text.replace("/", "").isdigit():
                return text
        return None

    def scenario(self, steps, page_callback, item_callback,
                 list_fragment, parent_fragment):
        """Меню → ... → список стр.1 → стр.2 → элемент → назад =
        список стр.2 → назад = прошлое меню (не стр.1)."""
        self.panel.show_main_menu(111, fresh=True)
        for data in steps:
            self.press(data)
        self.assertIn(list_fragment, self.last_text())
        self.assertEqual(self.page_label(), "1/2")
        self.press(page_callback)
        self.assertIn(list_fragment, self.last_text())
        self.assertEqual(self.page_label(), "2/2")
        if item_callback:
            self.press(item_callback)
            self.press("panel:back")
            self.assertIn(list_fragment, self.last_text(),
                          "назад из элемента — список")
            self.assertEqual(self.page_label(), "2/2",
                             "назад из элемента — та же страница")
        self.press("panel:back")
        self.assertIn(parent_fragment, self.last_text(),
                      "назад со стр.2 — прошлое меню, не стр.1")

    def back_to_menu(self, steps):
        """Назад по всем шагам до главного меню."""
        for fragment in steps:
            self.press("panel:back")
            self.assertIn(fragment, self.last_text())
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())


class TestPaginationBack(PaginationBackBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.29")

    def test_my_lots_section_pages(self):
        self.scenario(
            ["menu:lots", "lot:game:129:0", "lot:sec:1425:0"],
            "lot:spage:1425:1", "lot:info:1011",
            "Алмазы", "Mobile Legends")
        self.back_to_menu(["Мои лоты"])

    def test_my_lots_games_pages(self):
        # 12 игр по одному лоту: список игр листается.
        self.engine.lots_cache.upsert_lots([
            {"id": 3000 + i, "title": f"Игра лот {i}", "price": 10.0,
             "active": True, "category_id": 400 + i,
             "category_name": f"Игра {i:02d}",
             "subcategory_id": 900 + i, "subcategory_name": "Раздел",
             "amount": 1} for i in range(N)])
        self.scenario(["menu:lots"], "lot:games:1", None,
                      "Мои лоты", "панель управления")

    def test_demping_section_pages(self):
        self.scenario(
            ["menu:demping", "nat:demp_game:129:0",
             "nat:demp_section:129:1425:0"],
            "nat:demp_section:129:1425:1", "nat:demp_rule:1011",
            "Алмазы", "Mobile Legends")
        self.back_to_menu(["Демпинг цен"])

    def test_demping_cashback_games_pages(self):
        # 12 игр с правилами демпинга для списка кэшбека.
        lots = []
        rules = dict(self.native.price_rules())
        for i in range(N):
            lots.append({"id": 3000 + i, "title": f"Игра лот {i}",
                         "price": 10.0, "active": True,
                         "category_id": 400 + i,
                         "category_name": f"Игра {i:02d}",
                         "subcategory_id": 900 + i,
                         "subcategory_name": "Раздел", "amount": 1})
            rules[str(3000 + i)] = {
                "active": True, "triggers": "x", "min_price": 0,
                "subcategory_id": 900 + i, "title": f"Игра лот {i}"}
        self.engine.lots_cache.upsert_lots(lots)
        self.native.save_price_rules(rules)
        self.scenario(
            ["menu:demping", "nat:demp_cashback",
             "nat:demp_cb_games:cashback_games:0"],
            "nat:demp_cb_games:cashback_games:1", None,
            "Игры, где кэшбек применяется", "Кэшбек в демпинге")
        self.back_to_menu(["Демпинг цен"])

    def test_delivery_rules_and_photos_pages(self):
        self.scenario(["menu:delivery"], "del:page:1", "del:rule:11",
                      "Автовыдача", "панель управления")
        self.scenario(["menu:delivery", "del:photos"], "del:photos:1",
                      None, "Фото автовыдачи", "Автовыдача")
        self.back_to_menu([])

    def test_blacklist_pages(self):
        # Элемент чёрного списка — удаление, поэтому без элемента:
        # назад со стр.2 сразу в меню.
        self.scenario(["menu:blacklist"], "blk:page:1", None,
                      "Чёрный список", "панель управления")

    def test_users_pages(self):
        self.scenario(["menu:users"], "usr:page:1", "usr:info:211",
                      "Пользователи панели", "панель управления")

    def test_seller_commands_pages(self):
        self.scenario(["menu:answers", "ans:commands"],
                      "ans:cmd_page:1", "ans:cmd:11",
                      "Команды продавца", "Автоответы")
        self.back_to_menu([])

    def test_answer_rules_pages(self):
        self.scenario(["menu:answers", "ans:rules"], "ans:page:1",
                      "ans:rule:11", "Автоответы покупателям",
                      "Автоответы")
        self.back_to_menu([])

    def test_back_from_first_page_is_parent_menu(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:delivery")
        self.assertEqual(self.page_label(), "1/2")
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())


class TestFullBackWalk(PaginationBackBase):
    """Обход всех экранов: назад из каждого — в прошлое меню."""

    def walk(self, steps):
        self.panel.show_main_menu(111, fresh=True)
        self.assertIn("панель управления", self.last_text())
        for data, fragment in steps:
            self.press(data)
            self.assertIn(fragment, self.last_text(),
                          f"после {data}")
        for _data, fragment in reversed(steps[:-1]):
            self.press("panel:back")
            self.assertIn(fragment, self.last_text(),
                          f"назад к {fragment}")
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())

    def test_all_sections(self):
        self.walk([("menu:status", "Статус и статистика")])
        self.walk([("menu:greeting", "Приветствие покупателя"),
                   ("tpl:edit:greeting", "Приветствие")])
        self.walk([("menu:answers", "Автоответы"),
                   ("ans:commands", "Команды продавца"),
                   ("ans:cmd:0", "/готово")])
        self.walk([("menu:answers", "Автоответы"),
                   ("ans:rules", "Автоответы покупателям"),
                   ("ans:rule:0", "триггер00")])
        self.walk([("menu:delivery", "Автовыдача"),
                   ("del:rule:0", "Правило 00"),
                   ("del:photo:0", "Фото")])
        self.walk([("menu:delivery", "Автовыдача"),
                   ("del:photos", "Фото автовыдачи")])
        self.walk([("menu:delivery", "Автовыдача"),
                   ("del:thankyou", "Благодарность")])
        self.walk([("menu:lots", "Мои лоты"),
                   ("lot:game:129:0", "Mobile Legends"),
                   ("lot:sec:1425:0", "Алмазы"),
                   ("lot:info:1000", "Лот 00")])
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
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_game:129:0", "Mobile Legends"),
                   ("nat:demp_section:129:1425:0", "Алмазы"),
                   ("nat:demp_rule:1000", "Настройки лота"),
                   ("nat:demp_r_edit:1000:purchase_price",
                    "Цена закупа")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_cashback", "Кэшбек в демпинге"),
                   ("nat:demp_cb_games:cashback_games:0",
                    "Игры, где кэшбек применяется")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_tpl", "Шаблон демпинга")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_mass_pick:0", "Массово")])
        self.walk([("menu:demping", "Демпинг цен"),
                   ("nat:demp_help", "Как работает демпинг")])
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
        self.walk([("menu:settings", "Настройки и система"),
                   ("set:time", "Время"),
                   ("set:time:demping", "Демпинг")])
        self.walk([("menu:settings", "Настройки и система"),
                   ("sys:logs", "логи")])
        self.walk([("menu:settings", "Настройки и система"),
                   ("set:about", "SpaceFunPay")])
        self.walk([("menu:update", "Обновление бота")])

    def test_cancel_input_returns_to_owner(self):
        # Отмена ввода — назад на экран-владелец, не в меню.
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:greeting")
        self.press("tpl:edit:greeting")
        self.press("panel:cancel")
        self.assertIn("Приветствие покупателя", self.last_text())
        self.press("panel:back")
        self.assertIn("панель управления", self.last_text())


if __name__ == "__main__":
    unittest.main()
