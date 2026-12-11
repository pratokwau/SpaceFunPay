"""1.9.35: сообщение покупателю с username из поля заказа (Stars).

FunPayAPI: поля лота — Order.fields (type_data.fields), поле
получателя TELEGRAM USERNAME — Order.player (type_data.player).
Бот после оплаты один раз пишет «N звёзд будет отправлено на юз
@username…», только если поле реально заполнено.
"""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
Base = _h.Base
PanelBase = _h.PanelBase

from spacefunpay import __version__  # noqa: E402
from spacefunpay.engine import order_stars_amount, order_tg_username  # noqa: E402


def field(name, value):
    return SimpleNamespace(name=name, value=value)


def stars_order(**over):
    order = SimpleNamespace(
        id="STARS1", chat_id=555, buyer_username="buyer1", buyer_id=42,
        status=SimpleNamespace(name="PAID"), price=92.91, sum=92.91,
        currency="₽", amount=1, player="@some_user",
        title="50 звёзд, По username",
        subcategory=SimpleNamespace(
            id=2418, name="Звёзды", fullname="Звёзды Telegram"),
        fields={
            "quantity": field("Количество звёзд", "50 звёзд"),
            "summary": field("Краткое описание", "50 звёзд, По username"),
            "desc": field("Подробное описание", "Описание лота"),
        })
    for key, value in over.items():
        setattr(order, key, value)
    return order


class TestExtract(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.41")

    def test_player_for_telegram_lot(self):
        self.assertEqual(order_tg_username(stars_order()), "some_user")
        self.assertEqual(order_stars_amount(stars_order()), "50")

    def test_username_field_in_fields(self):
        order = stars_order(player=None)
        order.fields["tg_username"] = field("TELEGRAM USERNAME", "t.me/abc_def")
        self.assertEqual(order_tg_username(order), "abc_def")

    def test_no_username_no_message_source(self):
        self.assertEqual(order_tg_username(stars_order(player=None)), "")
        self.assertEqual(order_tg_username(stars_order(player="  ")), "")

    def test_player_ignored_for_game_lot(self):
        # У игр player — ID/ник персонажа, сообщение про юзернейм нельзя.
        order = stars_order(
            title="5000 + 1000 алмазов [Пополнение по ID]",
            subcategory=SimpleNamespace(
                id=948, name="Алмазы", fullname="Алмазы Mobile Legends"))
        self.assertEqual(order_tg_username(order), "")

    def test_stars_amount_multiplies_quantity(self):
        self.assertEqual(order_stars_amount(stars_order(amount=2)), "100")


class TestSendOnce(Base):
    def setUp(self):
        super().setUp()
        self.handler.account = self.account

    def test_sends_template_once(self):
        self.handler._maybe_tg_username_message(stars_order())
        self.assertEqual(len(self.account.sent), 1)
        chat_id, text = self.account.sent[0]
        self.assertEqual(chat_id, 555)
        self.assertIn("50 звёзд будет отправлено на юз @some_user", text)
        self.assertIn("Ожидайте их в течение 5 минут", text)
        self.assertIn("не меняйте свой юзернейм", text)
        # Повторное событие того же заказа — без дубля.
        self.handler._maybe_tg_username_message(stars_order())
        self.assertEqual(len(self.account.sent), 1)

    def test_no_username_sends_nothing(self):
        self.handler._maybe_tg_username_message(stars_order(player=None))
        self.assertEqual(self.account.sent, [])

    def test_module_off_sends_nothing(self):
        self.config.set_module("tg_username_message", False)
        self.handler._maybe_tg_username_message(stars_order())
        self.assertEqual(self.account.sent, [])

    def test_blacklist_blocks(self):
        self.config.data["blacklist"]["usernames"] = ["buyer1"]
        self.handler._maybe_tg_username_message(stars_order())
        self.assertEqual(self.account.sent, [])


class TestPanel(PanelBase):
    def test_orders_screen_and_toggle(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:orders"))
        self.assertIn("ord:tg_username",
                      [d for _t, d in self.last_buttons()])
        self.panel._handle_callback(self.call("ord:tg_username"))
        self.assertIn("Username из поля заказа", self.last_text())
        self.assertIn("$tg_username", self.last_text())
        self.assertTrue(self.config.module_enabled("tg_username_message"))
        self.panel._handle_callback(self.call("mod:tg_username_message"))
        self.assertFalse(self.config.module_enabled("tg_username_message"))
        self.assertIn("ord:tg_username",
                      [d for _t, d in self.last_buttons()] + ["ord:tg_username"])

    def test_template_edit_one_press(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("tpl:edit:tg_username"))
        self.assertEqual(
            self.panel._pending[111]["action"], "set_template_event")
        self.assertIn("@username", self.last_text())


if __name__ == "__main__":
    unittest.main()
