"""1.9.24: ИИ-помощник в чатах FunPay (#ai, #aioff/#aion, g4f замокан)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay import __version__  # noqa: E402
from spacefunpay.ai_chat import (AI_OFF_TEXT, AI_ON_TEXT, AI_SIGNATURE,
                                  NO_LOT_TEXT, lot_id_from_link,  # noqa: E402
                                 parse_ai_command, parse_ai_toggle)
from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import EventHandler  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402


class FakeAccount:
    id = 777
    username = "Scaryseller"

    def __init__(self, looking_link=""):
        self.sent = []
        self.looking_link = looking_link

    def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))
        return SimpleNamespace(id=len(self.sent))

    def get_chat(self, chat_id, with_history=True):
        return SimpleNamespace(looking_link=self.looking_link,
                               looking_text="")

    def get_lot_fields(self, lot_id):
        return SimpleNamespace(
            title_ru="💎 86 алмазов [Пополнение по ID]",
            title_en="86 diamonds",
            description_ru="Пополнение по ID, выдача в течение 15 минут.",
            description_en="Top up by ID.",
            price=99.0)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config = Config(base / "config.json")
        self.config.set_module("greeting", False)
        self.state = StateStore(base / "state.json")
        self.notes = []
        self.ai_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def handler(self, account, ai_answer="Выдача по ID, до 15 минут."):
        handler = EventHandler(
            self.config, self.tmp.name, self.state,
            lambda text, **kw: self.notes.append(text))
        handler.account = account
        handler.ai_async = False

        def create(prompt):
            self.ai_calls.append(prompt)
            if isinstance(ai_answer, Exception):
                raise ai_answer
            return ai_answer
        handler.ai_create = create
        return handler

    @staticmethod
    def buyer(text, msg_id=1, author="buyer_max", author_id=555):
        return SimpleNamespace(
            id=msg_id, text=text, author_id=author_id, author=author,
            chat_id="chat1", chat_name="buyer_max", by_bot=False,
            type=SimpleNamespace(name="NON_SYSTEM"))

    @staticmethod
    def seller(text, msg_id=1):
        return SimpleNamespace(
            id=msg_id, text=text, author_id=777, author="Scaryseller",
            chat_id="chat1", chat_name="buyer_max", by_bot=False,
            type=SimpleNamespace(name="NON_SYSTEM"))


class TestParse(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.34")

    def test_parse_ai_command(self):
        self.assertEqual(parse_ai_command("#ai как выдача?"),
                         "как выдача?")
        self.assertEqual(parse_ai_command("  #AI  вопрос "), "вопрос")
        self.assertEqual(parse_ai_command("#ai"), "")
        self.assertIsNone(parse_ai_command("#aioff"))
        self.assertIsNone(parse_ai_command("#aion"))
        self.assertIsNone(parse_ai_command("привет #ai вопрос"))
        self.assertIsNone(parse_ai_command(""))

    def test_parse_toggle_and_link(self):
        self.assertIs(parse_ai_toggle("#aioff"), False)
        self.assertIs(parse_ai_toggle(" #AION "), True)
        self.assertIsNone(parse_ai_toggle("#ai вопрос"))
        self.assertEqual(
            lot_id_from_link("https://funpay.com/lots/offer?id=12345"),
            12345)
        self.assertEqual(lot_id_from_link("https://funpay.com/lots/777/"),
                         777)
        self.assertIsNone(lot_id_from_link(""))
        self.assertIsNone(lot_id_from_link("https://funpay.com/users/1/"))


class TestAiChat(Base):
    def test_ai_with_lot_answers_from_description(self):
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account)
        handler.on_new_message(self.buyer("#ai как проходит выдача?"))
        self.assertEqual(len(account.sent), 1)
        self.assertIn("Выдача по ID", account.sent[0][1])
        self.assertEqual(len(self.ai_calls), 1)
        self.assertIn("86 алмазов", self.ai_calls[0])
        self.assertIn("выдача в течение 15 минут", self.ai_calls[0])
        self.assertIn("без смайлов", self.ai_calls[0])

    def test_ai_without_lot_asks_to_open_lot_no_ai_call(self):
        account = FakeAccount("")
        handler = self.handler(account)
        handler.on_new_message(self.buyer("#ai а это по ID?"))
        self.assertEqual(len(account.sent), 1)
        self.assertEqual(account.sent[0][1],
                         f"{NO_LOT_TEXT}\n\n{AI_SIGNATURE}")
        self.assertEqual(self.ai_calls, [])

    def test_aioff_silence_aion_answers_again(self):
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account)
        handler.on_new_message(self.seller("#aioff", msg_id=1))
        # Покупателю уходит только уведомление, не текст команды.
        self.assertEqual(len(account.sent), 1)
        self.assertIn(AI_OFF_TEXT, account.sent[0][1])
        self.assertIn(AI_SIGNATURE, account.sent[0][1])
        self.assertFalse(self.state.ai_chat_enabled("chat1"))
        handler.on_new_message(self.buyer("#ai вопрос", msg_id=2))
        self.assertEqual(len(account.sent), 1)
        self.assertEqual(self.ai_calls, [])
        handler.on_new_message(self.seller("#aion", msg_id=3))
        self.assertTrue(self.state.ai_chat_enabled("chat1"))
        self.assertIn(AI_ON_TEXT, account.sent[-1][1])
        handler.on_new_message(self.buyer("#ai вопрос", msg_id=4))
        self.assertEqual(len(account.sent), 3)
        self.assertTrue(account.sent[-1][1].endswith(AI_SIGNATURE))
        self.assertEqual(len(self.ai_calls), 1)

    def test_buyer_cannot_toggle(self):
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account)
        handler.on_new_message(self.buyer("#aioff", msg_id=1))
        self.assertTrue(self.state.ai_chat_enabled("chat1"))

    def test_no_cooldown_every_question_answered(self):
        # 1.9.27: кулдауна нет, каждый вопрос получает ответ.
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account)
        handler.on_new_message(self.buyer("#ai первый", msg_id=1))
        handler.on_new_message(self.buyer("#ai второй", msg_id=2))
        self.assertEqual(len(account.sent), 2)
        self.assertEqual(len(self.ai_calls), 2)

    def test_global_toggle_and_blacklist(self):
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account)
        self.config.set_module("ai_chat_assistant", False)
        handler.on_new_message(self.buyer("#ai вопрос", msg_id=1))
        self.assertEqual(account.sent, [])
        self.config.set_module("ai_chat_assistant", True)
        self.config.section("blacklist")["usernames"] = ["buyer_max"]
        handler.on_new_message(self.buyer("#ai вопрос", msg_id=2))
        self.assertEqual(account.sent, [])
        self.assertEqual(self.ai_calls, [])

    def test_g4f_failure_short_answer_and_admin_note(self):
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account, ai_answer=RuntimeError("g4f down"))
        handler.on_new_message(self.buyer("#ai вопрос"))
        self.assertEqual(len(account.sent), 1)
        self.assertIn("Не удалось получить ответ", account.sent[0][1])
        self.assertTrue(any("ИИ-помощник не смог" in n
                            for n in self.notes))

    def test_question_length_limited(self):
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account)
        handler.on_new_message(self.buyer("#ai " + "а" * 2000))
        self.assertEqual(len(self.ai_calls), 1)
        self.assertNotIn("а" * 501, self.ai_calls[0])


class TestTopicToggle(Base):
    def test_aioff_in_topic_not_sent_to_buyer(self):
        from spacefunpay.chat_sync import ChatSyncService as ChatSync
        sync = object.__new__(ChatSync)
        replies = []
        buyer_sent = []
        sync.engine = SimpleNamespace(
            handler=SimpleNamespace(
                state=self.state,
                send_to_buyer=lambda cid, text: buyer_sent.append(
                    (cid, text))))
        sync._reply = lambda message, text, markup=None: replies.append(text)
        sync._topic_message(SimpleNamespace(text="#aioff"), "chat1")
        self.assertFalse(self.state.ai_chat_enabled("chat1"))
        self.assertTrue(any("выключен" in r for r in replies))
        # В FunPay уходит только уведомление, сама команда — нет.
        self.assertEqual(len(buyer_sent), 1)
        self.assertIn(AI_OFF_TEXT, buyer_sent[0][1])
        self.assertNotIn("#aioff", buyer_sent[0][1])
        sync._topic_message(SimpleNamespace(text="#aion"), "chat1")
        self.assertTrue(self.state.ai_chat_enabled("chat1"))


if __name__ == "__main__":
    unittest.main()
