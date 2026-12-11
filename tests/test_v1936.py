"""1.9.36: «Мои лоты» и демпинг объединены + приветствие после оплаты.

Maxim одобрил объединение: один раздел «🏷 Мои лоты и демпинг»,
настройки демпинга сверху главного экрана, игры ниже, блок демпинга
целиком на экране лота, фильтры списка. Отдельной кнопки демпинга
в главном меню нет, старые callback демпинга продолжают работать.

Плюс жалоба того же вечера: покупатель оплатил заказ Radmir, прислал
ник и сервер — бот отправил приветствие. Теперь в чате с оплаченным
заказом приветствие не отправляется.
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


class MergedBase(PaginationBackBase):
    def callbacks(self):
        screen = (self.bot.edited or self.bot.sent)[-1]
        return [data for _t, data in buttons_of(screen.markup)]

    def button_texts(self):
        screen = (self.bot.edited or self.bot.sent)[-1]
        return [text for text, _d in buttons_of(screen.markup)]

    def wait_text(self, fragment):
        for _ in range(100):
            if fragment in self.last_text():
                return
            time.sleep(0.02)
        self.fail(f"нет {fragment!r} в {self.last_text()!r}")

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


class TestMergedSection(MergedBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.41")

    def test_main_menu_has_no_separate_demping(self):
        self.panel.show_main_menu(111, fresh=True)
        callbacks = self.callbacks()
        self.assertIn("menu:lots", callbacks)
        self.assertNotIn("menu:demping", callbacks)
        self.assertTrue(any("Мои лоты и демпинг" in t
                            for t in self.button_texts()))

    def test_home_has_demping_settings_and_games(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        text = self.last_text()
        self.assertIn("🏷 <b>Мои лоты и демпинг</b>", text)
        self.assertIn("📉 <b>Демпинг цен</b>", text)
        self.assertIn("Правил демпинга:", text)
        callbacks = self.callbacks()
        # Все общие настройки демпинга на месте.
        for data in ("nat:price_toggle", "nat:demp_interval",
                     "nat:price_notify", "nat:demp_sbp_interval",
                     "nat:demp_min_profit", "nat:price_mode:notify",
                     "nat:price_mode:auto", "nat:price_run",
                     "nat:demp_help", "nat:demp_cashback",
                     "nat:demp_add:0", "nat:demp_mass:all:0",
                     "nat:demp_mass_pick:0", "nat:demp_tpl",
                     "lot:game:129:0", "lot:search", "lot:scan"):
            self.assertIn(data, callbacks, data)
        # У игры виден счётчик правил демпинга.
        self.assertTrue(any("📉" in t and "Mobile Legends" in t
                            for t in self.button_texts()))

    def test_old_demping_button_opens_merged(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:demping")
        self.assertIn("Мои лоты и демпинг", self.last_text())
        self.press("nat:price")
        self.assertIn("Мои лоты и демпинг", self.last_text())

    def test_lot_screen_full_demping_block(self):
        self.open_lot()
        text = self.last_text()
        self.assertIn("📉 <b>Демпинг лота #1000</b>", text)
        self.assertIn("🛒 Цена закупа без кэшбека: 100.00 ₽", text)
        callbacks = self.callbacks()
        for data in ("nat:demp_r_edit:1000:triggers",
                     "nat:demp_r_edit:1000:purchase_price",
                     "nat:demp_r_edit:1000:max_price",
                     "nat:demp_r_edit:1000:price_step",
                     "nat:demp_r_edit:1000:rounding",
                     "nat:demp_r_toggle:1000",
                     "nat:demp_r_norating:1000",
                     "nat:demp_r_rating:1000",
                     "nat:demp_r_offline:1000",
                     "nat:demp_r_del:1000",
                     "lot:toggle:1000", "lot:price:1000",
                     "lot:del:1000"):
            self.assertIn(data, callbacks, data)

    def test_demping_toggle_returns_to_lot(self):
        self.open_lot()
        self.press("nat:demp_r_toggle:1000")
        self.assertFalse(self.native.price_rules()["1000"]["active"])
        self.wait_text("Демпинг лота #1000")
        self.assertIn("Сообщение после оплаты", self.last_text())

    def test_section_filters_and_zakup_in_button(self):
        # Один лот без правила, один с правилом без закупа.
        rules = dict(self.native.price_rules())
        del rules["1001"]
        rules["1002"] = dict(rules["1002"], purchase_price=0)
        self.native.save_price_rules(rules)
        self.panel.show_main_menu(111, fresh=True)
        for data in ("menu:lots", "lot:game:129:0", "lot:sec:1425:0"):
            self.press(data)
        texts = self.button_texts()
        self.assertTrue(any("закуп 100 ₽" in t for t in texts), texts)
        self.assertTrue(any("без демпинга" in t for t in texts), texts)
        self.assertTrue(any("без закупа" in t for t in texts), texts)
        # Фильтр «с демпингом»: лот без правила исчезает.
        self.press("lot:filter:1425:demp")
        self.assertNotIn("lot:info:1001", self.callbacks())
        self.assertIn("lot:info:1000", self.callbacks())
        # Фильтр «без закупа»: остаются без правила и с нулём.
        self.press("lot:filter:1425:nozakup")
        callbacks = self.callbacks()
        self.assertIn("lot:info:1001", callbacks)
        self.assertIn("lot:info:1002", callbacks)
        self.assertNotIn("lot:info:1000", callbacks)
        self.press("lot:filter:1425:all")
        self.assertIn("lot:info:1000", self.callbacks())

    def test_mass_add_buttons_on_game_and_section(self):
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        self.press("lot:game:129:0")
        self.assertIn("nat:demp_mass:game:129", self.callbacks())
        self.press("lot:sec:1425:0")
        self.assertIn("nat:demp_mass:sec:1425", self.callbacks())

    def test_back_after_zakup_edit_and_lot(self):
        self.open_lot()
        self.press("nat:demp_r_edit:1000:purchase_price")
        message = SimpleNamespace(
            text="90", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending(message, self.panel._pending[111])
        self.wait_text("🛒 Цена закупа без кэшбека: 90.00 ₽")
        # Назад с лота — список раздела, ещё назад — разделы игры.
        self.press("panel:back")
        self.assertIn("Алмазы", self.last_text())
        self.press("panel:back")
        self.assertIn("Mobile Legends", self.last_text())

    def test_combined_screens_callbacks_not_broken(self):
        """Аудит: каждая кнопка объединённых экранов нажимается."""
        self.engine.lot_detail = lambda lid: {
            "active": True, "price": 100.0, "amount": 10,
            "title_ru": "Лот 00", "currency": "RUB",
            "auto_delivery": False, "deactivate_after_sale": False,
            "images": [], "payment_msg_ru": "Пришлите ID",
            "description_ru": "Описание"}
        screens = []
        self.panel.show_main_menu(111, fresh=True)
        self.press("menu:lots")
        screens.append(list(self.callbacks()))
        self.press("lot:game:129:0")
        screens.append(list(self.callbacks()))
        self.press("lot:sec:1425:0")
        screens.append(list(self.callbacks()))
        self.press("lot:info:1000")
        self.wait_text("Демпинг лота #1000")
        screens.append(list(self.callbacks()))
        skip = ("lot:deldo", "lot:bulkdo", "lot:pctdo", "url:",
                "nat:demp_mass_yes", "lot:scan", "lot:toggle",
                "lot:das", "lot:raise_game", "lot:scan_game",
                "lot:secrefresh", "nat:price_run")
        checked = 0
        for callbacks in screens:
            for data in callbacks:
                if not data or data.startswith(skip):
                    continue
                # Вводные экраны закрываем отменой через стек.
                self.press(data)
                checked += 1
                if 111 in self.panel._pending:
                    self.panel._pending.pop(111, None)
                self.press("panel:back")
        self.assertGreater(checked, 30)


class TestGreetingAfterPayment(MergedBase):
    def buyer(self, text, msg_id, chat_id="chat-radmir",
              type_name="NON_SYSTEM", author_id=555):
        return SimpleNamespace(
            id=msg_id, text=text, author_id=author_id, author="buyer1",
            chat_id=chat_id, chat_name="buyer1", by_bot=False,
            type=SimpleNamespace(name=type_name))

    def test_radmir_scenario_no_greeting_after_payment(self):
        # Скриншот Maxim: заказ оплачен, покупатель прислал ник и
        # сервер — приветствия быть не должно.
        self.handler.account = self.account
        self.handler.on_new_message(self.buyer(
            "Покупатель оплатил заказ #ABC123", 1,
            type_name="ORDER_PURCHASED", author_id=0))
        self.handler.on_new_message(self.buyer("ник Ivan, сервер 5", 2))
        self.assertEqual(self.account.sent, [])
        # Обычное обращение до покупки в другом чате — приветствие есть.
        self.handler.on_new_message(self.buyer(
            "привет, а донат есть?", 3, chat_id="chat-new"))
        self.assertEqual(len(self.account.sent), 1)

    def test_paid_order_event_blocks_greeting_until_closed(self):
        self.handler.account = self.account
        order = SimpleNamespace(
            id="ORD9", status=SimpleNamespace(name="PAID"),
            chat_id="chat-radmir", buyer_username="buyer1",
            buyer_id=555, price=100.0, title="Radmir донат",
            order_secrets=None, subcategory=None)
        self.handler._note_order_chat_state(order, "PAID")
        self.handler.on_new_message(self.buyer("мой ник Ivan", 1))
        self.assertEqual(self.account.sent, [])
        self.handler._note_order_chat_state(order, "CLOSED")
        self.handler.on_new_message(self.buyer("спасибо!", 2))
        self.assertEqual(len(self.account.sent), 1)


if __name__ == "__main__":
    unittest.main()
