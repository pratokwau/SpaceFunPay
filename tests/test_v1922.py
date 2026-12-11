"""1.9.24: тексты тикетов для ручной вставки, без автоотправки.

Раньше здесь был тестовый тикет (1.9.22); support режет IP сервера
429, Maxim решил: бот выдаёт готовые тексты, отправляет он сам.
"""
import unittest
from types import SimpleNamespace

from spacefunpay import __version__
from spacefunpay import support_tickets
from spacefunpay.native_modules import NativeModules

DONE = ("seller", "✅ Заказ успешно выполнен! Нажмите «Подтвердить "
                  "выполнение заказа»")


def _native(sales, chats):
    native = NativeModules.__new__(NativeModules)
    import threading
    native._lock = threading.RLock()
    native._sleep = lambda _s: None
    native.state = {"support_issued": {}, "support_last_issued": 0,
                    "support_next_check": 0, "support_preview": None}
    native.save_state = lambda: None
    native.settings = lambda name: {"enabled": True, "threshold_hours": 24,
                                    "ai_enabled": False}
    native.engine = SimpleNamespace(account=SimpleNamespace(
        id=1, username="Scaryseller",
        get_chat_history=lambda chat_id, interlocutor_username="":
            chats[chat_id]))
    native._support_old_sales = lambda now: sales
    native.notified = []
    native._notify_admin = lambda text, kind="": native.notified.append(text)
    return native


def _sale(order_id, chat_id, buyer="buyer"):
    return SimpleNamespace(id=order_id, chat_id=chat_id,
                           buyer_username=buyer)


class TestManualTicketTexts(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.36")

    def test_no_submission_code_left(self):
        self.assertFalse(hasattr(support_tickets, "submit_support_ticket"))
        self.assertFalse(hasattr(support_tickets, "build_test_ticket"))
        self.assertFalse(hasattr(NativeModules, "send_support_ticket"))
        self.assertFalse(hasattr(NativeModules, "send_test_support_ticket"))

    def test_issue_texts_two_copy_messages(self):
        native = _native(
            [_sale("AAA", 10), _sale("BBB", 11)],
            {10: [DONE, ("buyer", "Спасибо!")],
             11: [DONE, ("buyer", "товар не пришёл")]})
        ok, message = native.issue_support_texts(manual=True, now=1000)
        self.assertTrue(ok)
        self.assertIn("список 1 — 1", message)
        # Заголовок + два отдельных сообщения для копирования.
        self.assertEqual(len(native.notified), 3)
        self.assertIn("вручную", native.notified[0])
        self.assertEqual(native.notified[1], "<code>#AAA, #BBB</code>")
        self.assertIn("1. Список, где покупатели забыли подтвердить "
                      "заказы: #AAA", native.notified[2])
        self.assertIn("2. Список, где ситуации неоднозначные: #BBB",
                      native.notified[2])
        # Выданные заказы помечены.
        self.assertEqual(set(native.state["support_issued"]),
                         {"AAA", "BBB"})
        self.assertEqual(native.state["support_last_issued"], 1000)

    def test_auto_once_per_set_then_new_only(self):
        sales = [_sale("AAA", 10)]
        chats = {10: [DONE], 11: [DONE]}
        native = _native(sales, chats)
        native._due_support_texts(now=1000)
        self.assertEqual(len(native.notified), 3)
        # Следующая суточная проверка: новых нет — молчим.
        native.notified.clear()
        native._due_support_texts(now=1000 + 86400)
        self.assertEqual(native.notified, [])
        # Появился новый заказ — выдаём только его.
        sales.append(_sale("BBB", 11))
        native._due_support_texts(now=1000 + 2 * 86400)
        self.assertEqual(len(native.notified), 3)
        self.assertEqual(native.notified[1], "<code>#BBB</code>")

    def test_manual_shows_full_list_again(self):
        native = _native([_sale("AAA", 10)], {10: [DONE]})
        native.issue_support_texts(manual=False, now=1000)
        native.notified.clear()
        ok, _ = native.issue_support_texts(manual=True, now=2000)
        self.assertTrue(ok)
        self.assertEqual(native.notified[1], "<code>#AAA</code>")

    def test_no_old_orders_honest(self):
        native = _native([], {})
        ok, message = native.issue_support_texts(manual=True, now=1000)
        self.assertFalse(ok)
        self.assertIn("нет", message)
        self.assertEqual(native.notified, [])

    def test_closed_orders_cleaned(self):
        native = _native([_sale("AAA", 10)], {10: [DONE]})
        native.state["support_issued"] = {"OLD": 1, "AAA": 2}
        native.collect_support_lists(now=1000)
        self.assertEqual(native.state["support_issued"], {"AAA": 2})


if __name__ == "__main__":
    unittest.main()
