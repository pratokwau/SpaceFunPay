"""1.9.4: приветствие в одно нажатие, тумблер системных, полные названия."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
PanelBase = _h.PanelBase

from spacefunpay import __version__  # noqa: E402
from spacefunpay.panel_extra import clip_label  # noqa: E402

LONG_TITLE = ("🧈 200 золота [⚡️ Пополнение по названию игрового "
              "аккаунта или QR-коду СБП] [Любой сервер]")


class TestGreetingPanel(PanelBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.21")

    def test_text_button_opens_input_in_one_press(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:greeting"))
        self.assertIn("Отвечать на системные сообщения", self.last_text()
                      + str(self.last_buttons()))
        # Одно нажатие «Текст приветствия» — сразу ввод, без «Изменить».
        self.panel._handle_callback(self.call("tpl:edit:greeting"))
        self.assertEqual(
            self.panel._pending[111]["action"], "set_template_event")
        self.assertIn("Пришлите новый текст", self.last_text())
        self.assertNotIn("tpl:set:greeting",
                         [d for _t, d in self.last_buttons()])

    def test_other_template_buttons_open_input_in_one_press(self):
        self.panel.show_main_menu(111, fresh=True)
        for name in ("after_payment", "order_confirm", "review_reply",
                     "thank_you"):
            self.panel._pending.pop(111, None)
            self.panel._handle_callback(self.call(f"tpl:edit:{name}"))
            self.assertEqual(
                self.panel._pending[111]["action"], "set_template_event",
                name)
            self.assertIn("Пришлите новый текст", self.last_text())

    def test_system_toggle_flips_and_caption_updates(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:greeting"))
        self.assertIn("игнорируются", self.last_text())
        self.assertTrue(
            self.config.section("greeting").get("ignore_system", True))
        self.panel._handle_callback(self.call("set:greet_ignore_system"))
        self.assertFalse(self.config.section("greeting")["ignore_system"])
        self.assertIn("тоже отвечает", self.last_text())
        self.panel._handle_callback(self.call("set:greet_ignore_system"))
        self.assertTrue(self.config.section("greeting")["ignore_system"])
        self.assertIn("игнорируются", self.last_text())


class TestGreetingSystemMessages(PanelBase):
    def system_message(self):
        return SimpleNamespace(
            id=1, chat_id=555, chat_name="buyer1", author="FunPay",
            author_id=0, text="Покупатель оплатил заказ",
            type=SimpleNamespace(name="ORDER_PAID"), by_bot=False)

    def test_system_ignored_by_default(self):
        self.handler.account = self.account
        self.handler.on_new_message(self.system_message())
        self.assertEqual(self.account.sent, [])

    def test_system_greeting_when_toggle_on(self):
        self.handler.account = self.account
        self.config.section("greeting")["ignore_system"] = False
        self.handler.on_new_message(self.system_message())
        self.assertEqual(len(self.account.sent), 1)
        self.assertEqual(self.account.sent[0][0], 555)
        # Кулдаун: второе системное сообщение приветствие не повторяет.
        self.handler.on_new_message(self.system_message())
        self.assertEqual(len(self.account.sent), 1)


class TestFullLotTitles(PanelBase):
    def test_delivery_rule_screen_shows_full_title(self):
        self.config.section("delivery")["rules"] = [{
            "name": LONG_TITLE[:80],  # обрезан при импорте
            "description_exact": LONG_TITLE,
            "template": "$photo=123", "infinite": True,
            "enabled": True, "goods_file": "",
        }]
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("del:rule:0"))
        self.assertIn(LONG_TITLE, self.last_text())
        self.assertIn("[Любой сервер]", self.last_text())

    def test_clip_label_only_for_buttons_with_ellipsis(self):
        self.assertEqual(clip_label("короткое", 44), "короткое")
        clipped = clip_label(LONG_TITLE, 44)
        self.assertTrue(clipped.endswith("…"))
        self.assertLessEqual(len(clipped), 44)


if __name__ == "__main__":
    unittest.main()


class TestBotDescriptions(unittest.TestCase):
    def test_description_spacefunpay_no_foreign_ads(self):
        from spacefunpay import MAIN_BOT_DESCRIPTION
        self.assertIn("SpaceFunPay 1.9.21", MAIN_BOT_DESCRIPTION)
        self.assertIn("github.com/pratokwau/SpaceFunPay",
                      MAIN_BOT_DESCRIPTION)
        for foreign in ("Cardinal", "sidor", "fpc_", "funpay_cardinal"):
            self.assertNotIn(foreign, MAIN_BOT_DESCRIPTION)
        self.assertLessEqual(len(MAIN_BOT_DESCRIPTION), 512)

    def test_apply_descriptions_all_languages(self):
        from spacefunpay import (MAIN_BOT_DESCRIPTION,
                                 MAIN_BOT_SHORT_DESCRIPTION,
                                 apply_bot_descriptions)
        calls = []

        class Bot:
            def get_my_short_description(self, language_code=None):
                return SimpleNamespace(short_description="старое")

            def get_my_description(self, language_code=None):
                return SimpleNamespace(
                    description="FunPay Cardinal v0.1.17.8 @sidor_donate")

            def set_my_short_description(self, text, language_code=None):
                calls.append(("short", text, language_code))

            def set_my_description(self, text, language_code=None):
                calls.append(("desc", text, language_code))

        apply_bot_descriptions(Bot())
        langs = {lang for _kind, _text, lang in calls}
        self.assertEqual(langs, {None, "ru", "uk", "en"})
        self.assertTrue(all(
            text == (MAIN_BOT_SHORT_DESCRIPTION if kind == "short"
                     else MAIN_BOT_DESCRIPTION)
            for kind, text, _lang in calls))
