"""1.9.24: ИИ-анализатор чатов автотикетов через g4f (мок, без сети)."""
import unittest

from spacefunpay import __version__
from spacefunpay.support_tickets import (
    ai_classify_chat, chat_transcript, classify_chat_with_ai,
    has_explicit_problem)

DONE = ("seller", "✅ Заказ успешно выполнен! Нажмите «Подтвердить "
                  "выполнение заказа»")
CLEAN = [("buyer", "Пришлите ID: 123"), DONE, ("buyer", "Спасибо!")]
PROBLEM = [DONE, ("buyer", "товар не пришёл, верните деньги")]


def fake_ai(answer):
    calls = []

    def create(prompt):
        calls.append(prompt)
        return answer
    create.calls = calls
    return create


class TestAiClassify(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.45")

    def test_ai_confirms_list1(self):
        create = fake_ai('{"list": 1, "reason": "молчит после выполнения"}')
        bucket, reason = classify_chat_with_ai(CLEAN, ai_create=create)
        self.assertEqual(bucket, 1)
        self.assertIn("ИИ подтвердил", reason)
        self.assertEqual(len(create.calls), 1)

    def test_ai_downgrades_to_list2(self):
        create = fake_ai('{"list": 2, "reason": "неясно, оказана ли услуга"}')
        bucket, reason = classify_chat_with_ai(CLEAN, ai_create=create)
        self.assertEqual(bucket, 2)
        self.assertIn("ИИ понизил", reason)

    def test_explicit_problem_never_ai_list1(self):
        create = fake_ai('{"list": 1, "reason": "всё хорошо"}')
        bucket, reason = classify_chat_with_ai(PROBLEM, ai_create=create)
        self.assertEqual(bucket, 2)
        self.assertIn("эвристика", reason)
        self.assertEqual(create.calls, [])  # ИИ даже не вызывался

    def test_g4f_failure_falls_back_to_heuristic(self):
        def boom(prompt):
            raise RuntimeError("g4f недоступен")
        bucket, reason = classify_chat_with_ai(CLEAN, ai_create=boom)
        self.assertEqual(bucket, 1)
        self.assertIn("ИИ недоступен", reason)

    def test_garbage_ai_answer_falls_back(self):
        create = fake_ai("не знаю, наверное всё нормально")
        bucket, _ = classify_chat_with_ai(CLEAN, ai_create=create)
        self.assertEqual(bucket, 1)

    def test_ai_disabled_heuristic_only(self):
        create = fake_ai('{"list": 2, "reason": "x"}')
        bucket, reason = classify_chat_with_ai(
            CLEAN, ai_enabled=False, ai_create=create)
        self.assertEqual(bucket, 1)
        self.assertIn("эвристика", reason)
        self.assertEqual(create.calls, [])

    def test_heuristic_list2_not_upgraded_by_ai(self):
        # Нет сообщения о выполнении: эвристика — список 2, ИИ не зовём.
        create = fake_ai('{"list": 1, "reason": "x"}')
        bucket, _ = classify_chat_with_ai(
            [("buyer", "123456"), ("seller", "Сейчас сделаю")],
            ai_create=create)
        self.assertEqual(bucket, 2)
        self.assertEqual(create.calls, [])

    def test_transcript_and_problem_helpers(self):
        text = chat_transcript(CLEAN)
        self.assertIn("Продавец:", text)
        self.assertIn("Покупатель:", text)
        self.assertTrue(has_explicit_problem(PROBLEM))
        self.assertFalse(has_explicit_problem(CLEAN))

    def test_ai_timeout_returns_none(self):
        import time

        def slow(prompt):
            time.sleep(2)
            return '{"list": 1, "reason": "x"}'
        self.assertIsNone(ai_classify_chat(CLEAN, create=slow,
                                           timeout=0.1, attempts=1))


if __name__ == "__main__":
    unittest.main()
