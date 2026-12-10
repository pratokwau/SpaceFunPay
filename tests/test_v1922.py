"""1.9.22: тестовый тикет в поддержку кнопкой из панели."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from spacefunpay import __version__
from spacefunpay.native_modules import NativeModules
from spacefunpay.support_tickets import build_test_ticket, submit_support_ticket
from tests.test_v1920 import FORM_HTML


class _Cookies:
    def set(self, *args, **kwargs):
        pass


class _Response:
    def __init__(self, status_code, text="", url=""):
        self.status_code = status_code
        self.text = text
        self.url = url


class _Session:
    def __init__(self):
        self.headers = {}
        self.cookies = _Cookies()
        self.posted = None

    def get(self, url, **kwargs):
        return _Response(200, FORM_HTML, url)

    def post(self, url, files=None, data=None, **kwargs):
        self.posted = dict(files or data or [])
        # multipart: значения — кортежи (None, value)
        self.posted = {k: (v[1] if isinstance(v, tuple) else v)
                       for k, v in self.posted.items()}
        return _Response(200, "Заявка создана",
                         "https://support.funpay.com/tickets/123")


class TestTestTicket(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.22")

    def test_build_test_ticket(self):
        numbers, text = build_test_ticket()
        self.assertEqual(numbers, "тест")
        self.assertIn(
            "1. Список, где покупатели забыли подтвердить заказы: тест",
            text)
        self.assertIn("2. Список, где ситуации неоднозначные: тест", text)

    def test_submit_test_ticket_fields(self):
        session = _Session()
        numbers, text = build_test_ticket()
        result = submit_support_ticket(
            "key", "ua", None, "Scaryseller", [], [],
            session=session, numbers=numbers, text=text)
        self.assertIn("/tickets/123", result)
        self.assertEqual(session.posted["order_id"], "тест")
        self.assertEqual(session.posted["username"], "Scaryseller")
        self.assertEqual(session.posted["reason"], "order_problem")
        self.assertEqual(session.posted["role"], "seller")
        self.assertEqual(session.posted["subject"], "2")
        self.assertIn("забыли подтвердить заказы: тест",
                      session.posted["comment"])

    def test_native_test_ticket_keeps_state(self):
        native = NativeModules.__new__(NativeModules)
        native.engine = SimpleNamespace(account=SimpleNamespace(username="Scaryseller"))
        native.config = SimpleNamespace(
            golden_key="key", user_agent="ua", proxy=None)
        native.state = {"support_sent": {"AAA": 1},
                        "support_last_ticket": 100,
                        "support_next_attempt": 200,
                        "support_last_result": "было"}
        notified = []
        native._notify_admin = lambda text, kind="": notified.append(text)
        with patch("spacefunpay.native_modules.submit_support_ticket",
                   return_value="https://support.funpay.com/tickets/1") as sub:
            ok, message = native.send_test_support_ticket()
        self.assertTrue(ok)
        self.assertIn("Тестовый тикет отправлен", message)
        self.assertEqual(sub.call_args.kwargs["numbers"], "тест")
        self.assertIn("тест", sub.call_args.kwargs["text"])
        # Заказы не помечены, таймер боевого тикета не сдвинут.
        self.assertEqual(native.state["support_sent"], {"AAA": 1})
        self.assertEqual(native.state["support_last_ticket"], 100)
        self.assertEqual(native.state["support_next_attempt"], 200)
        self.assertEqual(native.state["support_last_result"], "было")
        self.assertTrue(notified)

    def test_native_test_ticket_error_keeps_state(self):
        native = NativeModules.__new__(NativeModules)
        native.engine = SimpleNamespace(account=SimpleNamespace(username="Scaryseller"))
        native.config = SimpleNamespace(
            golden_key="key", user_agent="ua", proxy=None)
        native.state = {"support_last_ticket": 100}
        native._notify_admin = lambda text, kind="": None
        with patch("spacefunpay.native_modules.submit_support_ticket",
                   side_effect=RuntimeError(
                       "support.funpay.com ответил 429 при отправке")):
            ok, message = native.send_test_support_ticket()
        self.assertFalse(ok)
        self.assertIn("429", message)
        self.assertEqual(native.state, {"support_last_ticket": 100})


if __name__ == "__main__":
    unittest.main()
