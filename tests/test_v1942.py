"""1.9.42-1.9.43: предварительный заказ donatov — корзина по заказу FunPay.

Проверено живьём в аккаунте Maxim: «Купить» на странице Stars кладёт
товар в корзину, checkout переживает перезагрузку, заказа до оплаты
нет. По публичному JS сайта: POST /order/create-cart
{type, good_id, packs:[pack_id], credentials:{uid:"@username"}},
CSRF — XSRF-TOKEN кука -> заголовок X-XSRF-TOKEN. Сессия аккаунта —
кука donat (вход без пароля), Maxim подключает её через панель.
Деньги бот не трогает: «Создать покупку» нажимает сам Maxim.
"""
from __future__ import annotations

import html
import importlib.util
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
PanelBase = _h.PanelBase

from spacefunpay import __version__  # noqa: E402
from spacefunpay.donatov import (Donatov, DonatovCartError, parse_cookie_input,  # noqa: E402
                                 parse_good)

RESOURCE = (
    '{"good":{"id":333,"type":"pack","name":"Telegram Stars",'
    '"slug":"telegram-stars"},"packs":[{"id":5387,"name":"50 Звезд ⭐",'
    '"price":"79.00","in_stock":true},{"id":5389,"name":"100 Звезд ⭐",'
    '"price":"156.00","in_stock":true}],'
    '"credentials":{"uid":{"name":"uid","label":"Имя пользователя",'
    '"required":true}}}'
)
PAGE = ('<html><body><div :resource="'
        + html.escape(RESOURCE, quote=True) + '"></div></body></html>')
COOKIE = "eyJpdiI6InRlc3QtdmFsdWUtZm9yLXVuaXQtdGVzdHMifQ=="


class Resp:
    def __init__(self, status_code=200, text="", cookies=None, url=""):
        self.status_code = status_code
        self.text = text
        self.cookies = cookies or {}
        self.headers = {}
        self.url = url

    def json(self):
        return {"data": [
            {"id": 9, "name": "СБП", "fee": "0.50",
             "meta": {"amount_min": "10", "amount_max": "100000"}},
            {"id": 32, "name": "Картой", "fee": "1.00",
             "meta": {"amount_min": "10", "amount_max": "100000"}},
            {"id": 45, "name": "Крипто", "fee": "0.00", "meta": {}},
            {"id": 0, "name": "DCoin", "fee": "0.00", "meta": {}},
        ]}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeHttp:
    def __init__(self, post_status=200, profile_status=200):
        self.gets = []
        self.posts = []
        self.post_status = post_status
        self.profile_status = profile_status

    def get(self, url, headers=None, timeout=None, allow_redirects=True,
            params=None):
        self.gets.append((url, headers or {}))
        if url.endswith("/paymethods/json"):
            return Resp(200, "{}")
        if url.endswith("/profile/orders"):
            return Resp(self.profile_status, url=url)
        return Resp(200, PAGE, cookies={"XSRF-TOKEN": "xsrf%3Dvalue"})

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json, headers or {}))
        return Resp(self.post_status, "{}")


class DonatovCartBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.donatov = Donatov(Path(self.tmp.name))
        self.binding = {"slug": "telegram-stars", "nominal": 50,
                        "label": "50 Звезд ⭐", "title": "50 звёзд"}


class TestParse(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.43")

    def test_parse_good(self):
        self.assertEqual(parse_good(PAGE),
                         {"id": 333, "type": "pack", "credential": "uid"})
        self.assertEqual(parse_good("<html></html>"), {})

    def test_parse_cookie_input(self):
        self.assertEqual(parse_cookie_input(f"donat={COOKIE}"), COOKIE)
        self.assertEqual(
            parse_cookie_input(f"XSRF-TOKEN=x; donat={COOKIE}; a=b"),
            COOKIE)
        self.assertEqual(parse_cookie_input(COOKIE), COOKIE)
        self.assertEqual(parse_cookie_input("привет"), "")
        self.assertEqual(parse_cookie_input(""), "")


class TestSession(DonatovCartBase):
    def test_session_stored_600_and_cleared(self):
        self.assertFalse(self.donatov.has_session())
        self.assertTrue(self.donatov.set_session(f"donat={COOKIE}"))
        self.assertTrue(self.donatov.has_session())
        mode = stat.S_IMODE(os.stat(self.donatov.session_path).st_mode)
        self.assertEqual(mode, 0o600)
        self.donatov.clear_session()
        self.assertFalse(self.donatov.has_session())

    def test_check_session(self):
        self.donatov.set_session(COOKIE)
        self.assertTrue(self.donatov.check_session(FakeHttp()))
        self.assertFalse(self.donatov.check_session(
            FakeHttp(profile_status=302)))


class TestAddToCart(DonatovCartBase):
    def setUp(self):
        super().setUp()
        self.donatov.set_session(COOKIE)

    def test_cart_request_shape(self):
        http = FakeHttp()
        result = self.donatov.add_to_cart(self.binding, "some_user",
                                          http=http)
        self.assertEqual(result["price"], 79.0)
        self.assertEqual(result["checkout_url"],
                         "https://donatov.net/order/checkout")
        # Самый дешёвый среди СБП/картой; крипто и DCoin 0% не берём.
        self.assertEqual(result["paymethod"]["name"], "СБП")
        self.assertEqual(result["paymethod"]["fee"], 0.5)
        self.assertEqual(result["paymethod"]["total"], 79.4)
        self.assertEqual(len(http.posts), 1)
        url, body, headers = http.posts[0]
        self.assertEqual(url, "https://donatov.net/order/create-cart")
        self.assertEqual(body, {"type": "pack", "good_id": 333,
                                "packs": [5387],
                                "credentials": {"uid": "@some_user"}})
        self.assertEqual(headers["X-XSRF-TOKEN"], "xsrf=value")
        self.assertIn(f"donat={COOKIE}", headers["Cookie"])
        # Деньги не трогаем: никаких create/order/init запросов.
        self.assertNotIn("init", url)

    def test_amount_repeats_pack(self):
        http = FakeHttp()
        result = self.donatov.add_to_cart(self.binding, "u", amount=2,
                                          http=http)
        self.assertEqual(http.posts[0][1]["packs"], [5387, 5387])
        self.assertEqual(result["price"], 158.0)

    def test_expired_session_honest_error(self):
        with self.assertRaises(DonatovCartError) as ctx:
            self.donatov.add_to_cart(self.binding, "u",
                                     http=FakeHttp(post_status=419))
        self.assertIn("протухла", str(ctx.exception))
        self.assertNotIn(COOKIE, str(ctx.exception))

    def test_no_session_no_request(self):
        self.donatov.clear_session()
        http = FakeHttp()
        with self.assertRaises(DonatovCartError):
            self.donatov.add_to_cart(self.binding, "u", http=http)
        self.assertEqual(http.posts, [])


class TestChoosePaymethod(DonatovCartBase):
    def test_sbp_zero_wins_and_limits(self):
        http = FakeHttp()
        pay = self.donatov.choose_paymethod(333, 79.0, COOKIE, http)
        self.assertEqual(pay["name"], "СБП")
        # Сумма ниже amount_min всех СБП/карты — честно None.
        self.assertIsNone(
            self.donatov.choose_paymethod(333, 5.0, COOKIE, http))

    def test_unreadable_methods_none(self):
        class Boom:
            def get(self, *a, **kw):
                raise RuntimeError("net")
        self.assertIsNone(
            self.donatov.choose_paymethod(333, 79.0, COOKIE, Boom()))


class TestOrderFlow(PanelBase):
    def setUp(self):
        super().setUp()
        self.notes = []
        self.native._notify = lambda text, **kw: self.notes.append(
            (text, kw))
        self.native.donatov.bind("54826563", "telegram-stars",
                                 nominal=50, title="50 звёзд, По username")
        self.native.donatov.set_session(COOKIE)
        self.order = SimpleNamespace(
            id="STARS9", chat_id=555, amount=1,
            title="50 звёзд, По username")

    def test_cart_once_and_notify(self):
        calls = []
        self.native.donatov.add_to_cart = (
            lambda binding, username, amount=1: calls.append(
                (username, amount)) or {
                    "pack_name": "50 Звезд ⭐", "price": 79.0,
                    "checkout_url": "https://donatov.net/order/checkout",
                    "paymethod": {"name": "СБП", "fee": 0.5,
                                  "total": 79.4}})
        # Синхронно вместо потока — детерминированный тест.
        self.native._donatov_cart_work(
            "STARS9", self.native._donatov_binding_for_order(self.order),
            "some_user", 1, 555)
        self.assertEqual(calls, [("some_user", 1)])
        text, kw = self.notes[-1]
        self.assertIn("корзина готова", text)
        self.assertIn("@some_user", text)
        self.assertIn("79 ₽", text)
        self.assertIn("СБП (0.5% комиссия), итого 79.4 ₽", text)
        self.assertEqual(kw.get("kind"), "donatov_cart")
        self.assertEqual(kw.get("funpay_chat_id"), 555)
        # Повторное событие того же заказа — без второй корзины.
        self.native.maybe_donatov_cart(self.order, "some_user")
        self.assertEqual(len(calls), 1)

    def test_failure_notifies_manual(self):
        def boom(binding, username, amount=1):
            raise DonatovCartError("сессия donatov протухла")
        self.native.donatov.add_to_cart = boom
        self.native._donatov_cart_work(
            "STARS9", self.native._donatov_binding_for_order(self.order),
            "some_user", 1, 555)
        text, _kw = self.notes[-1]
        self.assertIn("не смог положить в корзину", text)
        self.assertIn("Оформи вручную", text)
        self.assertIn("@some_user", text)

    def test_no_session_or_toggle_off_silent(self):
        self.native.donatov.clear_session()
        self.native.maybe_donatov_cart(self.order, "some_user")
        self.assertEqual(self.notes, [])
        self.native.donatov.set_session(COOKIE)
        self.native.set_setting("donatov", "cart_enabled", False)
        self.native.maybe_donatov_cart(self.order, "some_user")
        self.assertEqual(self.notes, [])


class TestPanel(PanelBase):
    def test_donatov_screen_account_and_toggle(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:donatov"))
        self.assertIn("не подключён", self.last_text())
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("don:session_on", buttons)
        self.assertIn("don:cart", buttons)
        self.panel._handle_callback(self.call("don:cart"))
        self.assertFalse(
            self.native.settings("donatov").get("cart_enabled"))

    def test_cookie_input_deletes_message(self):
        deleted = []
        self.bot.delete_message = lambda chat_id, mid: deleted.append(
            (chat_id, mid))
        self.native.donatov.check_session = lambda: True
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:donatov"))
        self.panel._handle_callback(self.call("don:session_on"))
        self.assertIn("F12", self.last_text())
        message = SimpleNamespace(
            text=f"donat={COOKIE}", message_id=777,
            chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        pending = self.panel._pending[111]
        self.assertTrue(self.panel._handle_pending_extra(message, pending))
        self.assertEqual(deleted, [(111, 777)])
        self.assertTrue(self.native.donatov.has_session())
        # Кука нигде не светится в текстах панели.
        for sent in self.bot.sent + self.bot.edited:
            self.assertNotIn(COOKIE, sent.text)


if __name__ == "__main__":
    unittest.main()
