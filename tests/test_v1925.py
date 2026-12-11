"""1.9.25: цепочка моделей g4f и кулдаун #ai только на ИИ-ответ."""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay import __version__  # noqa: E402
from spacefunpay.ai_chat import AI_SIGNATURE, NO_LOT_TEXT  # noqa: E402
from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import EventHandler  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402
from spacefunpay.support_tickets import AI_MODELS, _g4f_create  # noqa: E402


class TestVersionAndChain(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.26")

    def test_gpt4o_not_first(self):
        # gpt-4o через g4f требует Chrome — на сервере его нет.
        self.assertNotEqual(AI_MODELS[0], "gpt-4o")
        self.assertIn("gpt-4", AI_MODELS)

    def test_fallback_to_next_model(self):
        calls = []

        def create(model, messages):
            calls.append(model)
            if model == AI_MODELS[0]:
                raise RuntimeError(
                    "Google Chrome / Chromium / Edge executable not found.")
            return "ответ"

        fake = types.SimpleNamespace(
            ChatCompletion=types.SimpleNamespace(create=create))
        with mock.patch.dict(sys.modules, {"g4f": fake}):
            self.assertEqual(_g4f_create("промпт"), "ответ")
        self.assertEqual(calls, [AI_MODELS[0], AI_MODELS[1]])

    def test_all_models_down_raises(self):
        def create(model, messages):
            raise RuntimeError("down")

        fake = types.SimpleNamespace(
            ChatCompletion=types.SimpleNamespace(create=create))
        with mock.patch.dict(sys.modules, {"g4f": fake}):
            with self.assertRaises(RuntimeError):
                _g4f_create("промпт")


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
            title_ru="86 алмазов", title_en="86 diamonds",
            description_ru="Пополнение по ID.", description_en="",
            price=99.0)


class TestCooldown(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.config = Config(base / "config.json")
        self.config.set_module("greeting", False)
        self.state = StateStore(base / "state.json")
        self.account = FakeAccount("")
        self.handler = EventHandler(
            self.config, self.tmp.name, self.state, lambda text, **kw: None)
        self.handler.account = self.account
        self.handler.ai_async = False
        self.handler.ai_create = lambda prompt: "Выдача по ID."

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def buyer(text, msg_id):
        return SimpleNamespace(
            id=msg_id, text=text, author_id=555, author="buyer_max",
            chat_id="chat1", chat_name="buyer_max", by_bot=False,
            type=SimpleNamespace(name="NON_SYSTEM"))

    def test_no_lot_answer_does_not_eat_cooldown(self):
        # Как живой тест Maxim: #ai без лота, затем открыл лот и сразу
        # спросил ещё раз — полноценный ответ не должен резаться кулдауном.
        self.handler.on_new_message(self.buyer("#ai ку", 1))
        self.assertEqual(self.account.sent[-1][1],
                         f"{NO_LOT_TEXT}\n\n{AI_SIGNATURE}")
        self.account.looking_link = "https://funpay.com/lots/offer?id=101"
        self.handler.on_new_message(self.buyer("#ai как купить", 2))
        self.assertEqual(self.account.sent[-1][1],
                         f"Выдача по ID.\n\n{AI_SIGNATURE}")
        # А вот второй полноценный ИИ-вопрос подряд кулдаун уже режет.
        self.handler.on_new_message(self.buyer("#ai ещё вопрос", 3))
        self.assertEqual(len(self.account.sent), 2)


if __name__ == "__main__":
    unittest.main()
