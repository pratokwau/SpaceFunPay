"""1.9.44: ИИ-проверка чата перед напоминанием подтвердить заказ.

Кейс Maxim (Clowqs): заказ оплачен, покупатель прислал ID, продавец
ответил «Лицевой счёт не найден… можете скрин прислать» — заказ не
выполнен, напоминание подтвердить отправлять нельзя.
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from spacefunpay import __version__
from spacefunpay.config import Config
from spacefunpay import native_modules
from spacefunpay.native_modules import NativeModules
from spacefunpay.support_tickets import classify_chat_with_ai


def msg(author_id, text):
    return SimpleNamespace(author_id=author_id, author="", text=text)


SELLER, BUYER = 1, 7


class ConfirmAiCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        config = Config.load(Path(self.tmp) / "config.json")
        self.notes = []
        self.native = NativeModules(
            self.tmp, config,
            lambda text, **kw: self.notes.append((text, kw)))
        self.native._sleep = lambda _s: None
        self.sent = []
        self.history = []
        self.native.engine = SimpleNamespace(
            account=SimpleNamespace(
                id=SELLER, username="Scaryseller",
                get_order=lambda oid: SimpleNamespace(
                    status="PAID", chat_id=999, buyer_username="buyer"),
                get_chat_history=lambda chat_id, interlocutor_username="":
                    list(self.history)),
            handler=SimpleNamespace(
                send_to_buyer=lambda c, t: self.sent.append((c, t))))
        # g4f в тестах недоступен: фолбэк на эвристику.
        def ai_down(*args, **kwargs):
            def boom(_prompt):
                raise RuntimeError("g4f down")
            return classify_chat_with_ai(*args, ai_create=boom, **kwargs)
        patcher = mock.patch.object(
            native_modules, "classify_chat_with_ai", ai_down)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.native.on_new_order(SimpleNamespace(
            id="ASQ3ZW9B", status="PAID", chat_id=999,
            buyer_username="buyer", buyer_id=BUYER, price=100.0,
            title="1 ОК", order_secrets=None))
        self.now = time.time() + 13 * 3600

    def test_version(self):
        self.assertEqual(__version__, "1.9.45")
        self.assertTrue(
            self.native.settings("confirm_reminder")["ai_check"])

    def test_done_and_silent_sends(self):
        self.history = [
            msg(BUYER, "538650759927 ид"),
            msg(SELLER, "✅ Заказ успешно выполнен! Нажмите "
                        "«Подтвердить выполнение заказа»"),
        ]
        self.native._due_confirm_reminders(self.now)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("не подтверждён", self.sent[0][1])
        self.assertNotIn("ASQ3ZW9B", self.native.state["confirm_queue"])

    def test_done_and_thanks_sends(self):
        self.history = [
            msg(SELLER, "Готово, зачислено"),
            msg(BUYER, "спасибо"),
        ]
        self.native._due_confirm_reminders(self.now)
        self.assertEqual(len(self.sent), 1)

    def test_open_problem_clowqs_not_sent_admin_notified_once(self):
        self.history = [
            msg(BUYER, "538650759927 ид"),
            msg(SELLER, "Лицевой счёт не найден. Проверьте его "
                        "правильность, можете скрин прислать с айди "
                        "или другие данные для пополнения?"),
        ]
        self.native._due_confirm_reminders(self.now)
        self.assertEqual(self.sent, [])
        entry = self.native.state["confirm_queue"]["ASQ3ZW9B"]
        self.assertAlmostEqual(entry["due"] - self.now, 6 * 3600, delta=5)
        paused = [t for t, _kw in self.notes if "⏸" in t]
        self.assertEqual(len(paused), 1)
        self.assertIn("#ASQ3ZW9B", paused[0])
        self.assertIn("не отправил", paused[0])
        # Повторная проверка через 6 ч, проблема всё ещё открыта:
        # напоминания нет, админа второй раз не дёргаем.
        self.native._due_confirm_reminders(self.now + 6 * 3600 + 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(len([t for t, _kw in self.notes if "⏸" in t]), 1)

    def test_problem_after_completion_then_done_sends_on_recheck(self):
        self.history = [
            msg(SELLER, "✅ Заказ выполнен"),
            msg(SELLER, "Лицевой счёт не найден, пришлите скрин"),
        ]
        self.native._due_confirm_reminders(self.now)
        self.assertEqual(self.sent, [])
        # Maxim разобрался и выполнил — на повторной проверке уходит.
        self.history.append(msg(BUYER, "вот скрин"))
        self.history.append(msg(SELLER, "✅ Заказ успешно выполнен!"))
        self.native._due_confirm_reminders(self.now + 6 * 3600 + 1)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("ASQ3ZW9B", self.native.state["confirm_queue"])

    def test_no_completion_not_sent(self):
        self.history = [msg(BUYER, "привет"), msg(SELLER, "есть")]
        self.native._due_confirm_reminders(self.now)
        self.assertEqual(self.sent, [])
        self.assertIn("ASQ3ZW9B", self.native.state["confirm_queue"])

    def test_buyer_question_after_completion_not_sent(self):
        self.history = [
            msg(SELLER, "✅ Заказ выполнен"),
            msg(BUYER, "а где товар?"),
        ]
        self.native._due_confirm_reminders(self.now)
        self.assertEqual(self.sent, [])

    def test_ai_downgrade_not_sent(self):
        self.history = [msg(SELLER, "✅ Заказ выполнен")]
        with mock.patch.object(
                native_modules, "classify_chat_with_ai",
                return_value=(2, "ИИ понизил в список 2 — неясно")):
            self.native._due_confirm_reminders(self.now)
        self.assertEqual(self.sent, [])
        paused = [t for t, _kw in self.notes if "⏸" in t]
        self.assertEqual(len(paused), 1)
        self.assertIn("ИИ понизил", paused[0])

    def test_ai_check_disabled_sends_without_chat(self):
        self.native.set_setting("confirm_reminder", "ai_check", False)
        self.history = [msg(SELLER, "Лицевой счёт не найден")]
        self.native._due_confirm_reminders(self.now)
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
