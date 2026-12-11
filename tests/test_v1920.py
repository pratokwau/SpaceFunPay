"""1.9.20: анализ чатов для тикетов по неподтверждённым заказам 24 ч+."""
import unittest

from spacefunpay import __version__
from spacefunpay.support_tickets import (
    build_ticket_text, build_ticket_texts, classify_chat,
    order_numbers_field)

DONE = ("seller", "✅ Заказ успешно выполнен! Нажмите «Подтвердить "
                  "выполнение заказа»")


class TestClassifyChat(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.43")

    def test_silence_after_completion_list1(self):
        bucket, _ = classify_chat(
            [("buyer", "Пришлите ID: 123"), DONE])
        self.assertEqual(bucket, 1)

    def test_thanks_after_completion_list1(self):
        bucket, _ = classify_chat([DONE, ("buyer", "Спасибо большое!")])
        self.assertEqual(bucket, 1)

    def test_problem_list2(self):
        bucket, _ = classify_chat(
            [DONE, ("buyer", "товар не пришёл")])
        self.assertEqual(bucket, 2)

    def test_question_after_completion_list2(self):
        bucket, _ = classify_chat(
            [DONE, ("buyer", "а где смотреть алмазы?")])
        self.assertEqual(bucket, 2)

    def test_no_completion_list2(self):
        bucket, _ = classify_chat(
            [("buyer", "123456 (789)"), ("seller", "Сейчас сделаю")])
        self.assertEqual(bucket, 2)

    def test_empty_chat_list2(self):
        self.assertEqual(classify_chat([])[0], 2)
        self.assertEqual(classify_chat(None)[0], 2)

    def test_problem_before_completion_still_list2(self):
        bucket, _ = classify_chat(
            [("buyer", "верните деньги"), DONE, ("buyer", "спасибо")])
        self.assertEqual(bucket, 2)


class TestTicketText(unittest.TestCase):
    def test_numbers_field(self):
        self.assertEqual(order_numbers_field(["WND1MJM7", "S6TWR9MK"]),
                         "#WND1MJM7, #S6TWR9MK")

    def test_two_lists(self):
        text = build_ticket_text(["AAA", "BBB"], ["CCC"])
        self.assertIn("1. Список, где покупатели забыли подтвердить "
                      "заказы: #AAA, #BBB", text)
        self.assertIn("2. Список, где ситуации неоднозначные: #CCC", text)
        self.assertLessEqual(len(text), 10000)

    def test_empty_list_dash(self):
        self.assertIn("неоднозначные: —", build_ticket_text(["AAA"], []))


    def test_two_texts_for_manual_paste(self):
        numbers, text = build_ticket_texts(["AAA", "BBB"], ["CCC"])
        self.assertEqual(numbers, "#AAA, #BBB, #CCC")
        self.assertIn("забыли подтвердить заказы: #AAA, #BBB", text)
        self.assertIn("ситуации неоднозначные: #CCC", text)


if __name__ == "__main__":
    unittest.main()
