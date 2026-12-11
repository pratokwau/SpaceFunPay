"""1.9.27: жёсткие рамки промпта ИИ-помощника #ai по правилам FunPay."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay import __version__  # noqa: E402
from spacefunpay.ai_chat import (  # noqa: E402
    AI_OFF_TEXT, AI_ON_TEXT, AI_SIGNATURE, OFF_TOPIC_TEXT, UNSURE_TEXT,
    _ai_prompt, ask_ai_about_lot, with_signature,
)


class TestPromptRules(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.28")

    def test_prompt_has_frames(self):
        prompt = _ai_prompt("100 алмазов", "Пополнение по ID", 100,
                            "а что по политике?")
        for needle in (
            "только по этому товару",
            "политику",
            "18+",
            "эротику",
            "религию",
            "личные темы",
            "новости",
            OFF_TOPIC_TEXT,
            "контактные данные",
            "Telegram",
            "Discord",
            "вне FunPay",
            "не оскорбляй",
            "не спамь",
            "мошенничеством",
            "взломом",
            "кардингом",
            "накрутками",
            "ничего не выдумывай",
            "не уверен в ответе",
            "Я не уверен, что смогу ответить на данный вопрос, "
            "ожидайте ответа продавца",
            "без смайлов",
        ):
            self.assertIn(needle, prompt)

    def test_signature_appended_once(self):
        self.assertEqual(
            with_signature("Ответ."),
            f"Ответ.\n\n{AI_SIGNATURE}")
        self.assertEqual(
            with_signature(f"Ответ.\n\n{AI_SIGNATURE}"),
            f"Ответ.\n\n{AI_SIGNATURE}")
        self.assertIn(UNSURE_TEXT, _ai_prompt("Лот", "Описание", 1, "?"))

    def test_mock_answer_still_works(self):
        seen = []

        def create(prompt):
            seen.append(prompt)
            return "Выдача по ID после оплаты."

        answer = ask_ai_about_lot(
            "100 алмазов", "Пополнение по ID", 100, "как выдача?",
            create=create, timeout=0)
        self.assertEqual(answer, "Выдача по ID после оплаты.")
        self.assertIn("как выдача?", seen[0])


if __name__ == "__main__":
    unittest.main()
