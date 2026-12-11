"""1.9.27: кулдаун #ai убран полностью по приказу Maxim.

Живой тест 03:06 МСК 11.12: ответ по 18+ пришёл за 4 секунды, а
следующий вопрос через 16 секунд бот молча пропустил из-за кулдауна
30 секунд. Теперь каждый вопрос покупателя получает ответ.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay import __version__  # noqa: E402
from spacefunpay.config import DEFAULT_CONFIG  # noqa: E402
from tests.test_v1924 import Base, FakeAccount  # noqa: E402


class TestNoCooldown(Base):
    def test_version(self):
        self.assertEqual(__version__, "1.9.31")

    def test_default_config_has_no_cooldown(self):
        self.assertNotIn("cooldown_seconds", DEFAULT_CONFIG["ai_chat"])

    def test_three_questions_in_a_row_all_answered(self):
        account = FakeAccount("https://funpay.com/lots/offer?id=101")
        handler = self.handler(account)
        for i, q in enumerate(("#ai ты общаешься на 18+?",
                               "#ai скок стоит",
                               "#ai а как купить"), start=1):
            handler.on_new_message(self.buyer(q, msg_id=i))
        self.assertEqual(len(account.sent), 3)
        self.assertEqual(len(self.ai_calls), 3)


if __name__ == "__main__":
    unittest.main()
