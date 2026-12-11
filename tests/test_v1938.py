"""1.9.38: отзыв до подтверждения — без просьбы оставить отзыв."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v120_harness", Path(__file__).with_name("test_v120.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
Base, FakeAccount = _h.Base, _h.FakeAccount

from spacefunpay import __version__  # noqa: E402
from spacefunpay.engine import EventHandler  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402


def closed_order(order_id="HM1NRVAT", **kw):
    return SimpleNamespace(
        id=order_id, chat_id="chat1", buyer_username="ParkerHoffman",
        buyer_id=555, price=100, currency="₽", title="Radmir Донат",
        status=SimpleNamespace(name="CLOSED"), **kw)


class TestConfirmAfterReview(Base):
    def setUp(self):
        super().setUp()
        self.account = FakeAccount()
        self.handler = EventHandler(self.config, self.base, self.state,
                                    self.notifier)
        self.handler.account = self.account
        self.config.section("modules")["order_confirm_reply"] = True

    def test_version(self):
        self.assertEqual(__version__, "1.9.44")

    def test_review_before_confirm_thanks_without_asking(self):
        # Сценарий со скриншота: отзыв 22:34, подтверждение 22:41.
        self.handler.on_review(SimpleNamespace(
            id=1, order_id="HM1NRVAT", buyer_username="ParkerHoffman",
            rating=5, text="всё ок"))
        self.handler.on_order_status(closed_order())
        self.assertEqual(len(self.account.sent), 1)
        text = self.account.sent[0][1]
        self.assertIn("Спасибо за заказ и отзыв, ParkerHoffman!", text)
        self.assertNotIn("оставите отзыв", text)
        # Повторное подтверждение не дублирует.
        self.handler.on_order_status(closed_order())
        self.assertEqual(len(self.account.sent), 1)

    def test_feedback_system_message_marks_order_reviewed(self):
        message = SimpleNamespace(
            author_id=0, author="", chat_id="chat1",
            text="ParkerHoffman написал отзыв к заказу #HM1NRVAT.",
            type=SimpleNamespace(name="NEW_FEEDBACK"), by_bot=False,
            initiator_username="ParkerHoffman", initiator_id=555, id=99)
        self.handler.on_new_message(message)
        self.assertTrue(self.state.has_order_review("HM1NRVAT"))
        self.handler.on_order_status(closed_order())
        self.assertEqual(len(self.account.sent), 1)
        self.assertNotIn("оставите отзыв", self.account.sent[0][1])

    def test_review_from_get_order(self):
        # Отзыв оставили, пока бот был выключен: события не было,
        # но get_order().review его отдаёт.
        self.account.get_order = lambda order_id: SimpleNamespace(
            review=SimpleNamespace(stars=5, text="супер"))
        self.handler.on_order_status(closed_order())
        self.assertEqual(len(self.account.sent), 1)
        self.assertIn("Спасибо за заказ и отзыв", self.account.sent[0][1])
        self.assertTrue(self.state.has_order_review("HM1NRVAT"))

    def test_no_review_asks_as_before(self):
        self.account.get_order = lambda order_id: SimpleNamespace(review=None)
        self.handler.on_order_status(closed_order())
        self.assertEqual(len(self.account.sent), 1)
        self.assertIn("оставите отзыв", self.account.sent[0][1])

    def test_empty_reviewed_template_is_silence(self):
        self.config.set_template("order_confirm_reviewed", "")
        self.state.mark_order_reviewed("HM1NRVAT")
        self.handler.on_order_status(closed_order())
        self.assertEqual(self.account.sent, [])
        # И повторно не всплывает.
        self.handler.on_order_status(closed_order())
        self.assertEqual(self.account.sent, [])

    def test_changed_review_after_confirm_no_duplicate(self):
        self.account.get_order = lambda order_id: SimpleNamespace(review=None)
        self.handler.on_order_status(closed_order())
        self.assertEqual(len(self.account.sent), 1)
        # Отзыв после подтверждения и его изменение: ни второго
        # «спасибо», ни повторной просьбы.
        review = SimpleNamespace(id=7, order_id="HM1NRVAT",
                                 buyer_username="ParkerHoffman",
                                 rating=5, text="ок")
        self.handler.on_review(review)
        self.handler.on_review(review)  # FEEDBACK_CHANGED, тот же id
        self.handler.on_order_status(closed_order())
        self.assertEqual(len(self.account.sent), 1)
        notes = [n for n in self.notifications if n[2] == "review"]
        self.assertEqual(len(notes), 1)

    def test_reviewed_orders_survive_restart(self):
        self.state.mark_order_reviewed("HM1NRVAT")
        reopened = StateStore(self.base / "storage" / "state.json")
        self.assertTrue(reopened.has_order_review("HM1NRVAT"))
        self.assertFalse(reopened.has_order_review("OTHER"))

    def test_default_template_and_panel_titles(self):
        self.assertEqual(
            self.config.template("order_confirm_reviewed"),
            "🙏 ▸ Спасибо за заказ и отзыв, $username!")
        from spacefunpay.panel_extra import TEMPLATE_TITLES, PanelExtraMixin
        self.assertIn("order_confirm_reviewed", TEMPLATE_TITLES)
        self.assertEqual(
            PanelExtraMixin.TEMPLATE_OWNERS["order_confirm_reviewed"],
            "ord:confirm_reply")


if __name__ == "__main__":
    unittest.main()
