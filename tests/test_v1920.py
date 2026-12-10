"""1.9.20: автотикеты в поддержку по неподтверждённым заказам 24 ч+."""
import unittest

from spacefunpay import __version__
from spacefunpay.support_tickets import (
    build_ticket_text, classify_chat, fill_support_form,
    order_numbers_field, parse_support_forms, pick_ticket_form)

DONE = ("seller", "✅ Заказ успешно выполнен! Нажмите «Подтвердить "
                  "выполнение заказа»")


class TestClassifyChat(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.22")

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


FORM_HTML = """
<form method="post" action="/tickets" enctype="multipart/form-data">
<input type="hidden" name="_token" value="csrf123">
<label>Что привело вас сюда? *</label>
<select name="reason"><option value="">Выберите вариант...</option>
<option value="order_problem">Проблема с заказом</option></select>
<label for="nick">Ваш ник (логин) на FunPay *</label>
<input id="nick" name="username" value="Scaryseller">
<label>Номер заказа *</label><input name="order_id">
<label>Вы покупатель или продавец? *</label>
<input type="radio" name="role" value="buyer"> Покупатель
<input type="radio" name="role" value="seller"> Продавец
<label>Тема заявки *</label>
<select name="subject"><option value="1">Другое</option>
<option value="2">Покупатель забыл подтвердить заказ</option></select>
<textarea name="comment"></textarea>
<input type="file" name="attachments[]">
<button type="submit">Отправить</button></form>
"""


class TestSupportForm(unittest.TestCase):
    def test_fill_form(self):
        form = pick_ticket_form(parse_support_forms(FORM_HTML))
        self.assertIsNotNone(form)
        data = dict(fill_support_form(
            form, "Scaryseller", "#AAA, #BBB", "Текст заявки"))
        self.assertEqual(data["_token"], "csrf123")
        self.assertEqual(data["reason"], "order_problem")
        self.assertEqual(data["username"], "Scaryseller")
        self.assertEqual(data["order_id"], "#AAA, #BBB")
        self.assertEqual(data["role"], "seller")
        self.assertEqual(data["subject"], "2")
        self.assertEqual(data["comment"], "Текст заявки")

    def test_missing_fields_raise(self):
        form = pick_ticket_form(parse_support_forms(
            '<form><textarea name="comment"></textarea></form>'))
        with self.assertRaises(ValueError):
            fill_support_form(form, "Scaryseller", "#AAA", "текст")


if __name__ == "__main__":
    unittest.main()
