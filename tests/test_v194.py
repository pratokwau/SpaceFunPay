"""1.9.4: «-» очищает шаблон автовыдачи — уходит только картинка."""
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
from spacefunpay.delivery import DeliveryRule, DeliveryService  # noqa: E402


def order(order_id="E1"):
    return SimpleNamespace(
        id=order_id, chat_id=42, buyer_username="B", amount=1,
        description="🧈 200 золота", title="🧈 200 золота",
        subcategory=SimpleNamespace(id=1, name="Золото"), price=100)


class TestEmptyTemplate(PanelBase):
    def feed(self, text):
        message = SimpleNamespace(
            text=text, chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending(message, self.panel._pending[111])

    def test_version(self):
        self.assertEqual(__version__, "1.9.34")

    def test_dash_clears_template_and_binds_photo_from_old(self):
        self.config.section("delivery")["rules"] = [{
            "name": "🧈 200 золота", "template": "$photo=187904134",
            "infinite": True, "enabled": True, "goods_file": "",
        }]
        self.config.save()
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("del:template:0"))
        self.assertIn("«-» — пусто, только картинка", self.last_text())
        self.feed("-")
        rule = self.config.section("delivery")["rules"][0]
        self.assertEqual(rule["template"], "")
        self.assertEqual(rule["photo_id"], 187904134)
        self.assertIn("только картинка", self.last_text())

    def test_empty_template_survives_reload(self):
        rule = DeliveryRule.from_dict({
            "name": "x", "goods_file": "", "template": "",
            "infinite": True, "photo_id": 187904134})
        self.assertEqual(rule.template, "")
        self.assertEqual(DeliveryRule.from_dict(rule.to_dict()).template, "")

    def test_delivery_sends_only_photo(self):
        rule = DeliveryRule(name="🧈 200 золота", goods_file="",
                            template="", infinite=True,
                            photo_id=187904134)
        sent = []
        result = DeliveryService([rule], self.base, self.state).deliver(
            order(), lambda chat, text: sent.append(text))
        self.assertEqual(result.status, "delivered")
        self.assertEqual(sent, ["$photo=187904134"])

    def test_empty_template_no_photo_no_send(self):
        rule = DeliveryRule(name="🧈 200 золота", goods_file="",
                            template="", infinite=True)
        sent = []
        result = DeliveryService([rule], self.base, self.state).deliver(
            order("E2"), lambda chat, text: sent.append(text))
        self.assertEqual(result.status, "empty_template")
        self.assertEqual(sent, [])

    def test_send_to_buyer_photo_only_no_watermark_no_empty(self):
        images, texts = [], []
        self.handler.account = SimpleNamespace(
            id=777, username="Scaryseller",
            send_image=lambda chat, img: images.append(img),
            send_message=lambda chat, text: texts.append(text))
        self.config.data["watermark"] = "🪐"
        self.handler.send_to_buyer(42, "$photo=187904134")
        self.assertEqual(images, [187904134])
        self.assertEqual(texts, [])
        # Пустой текст — тихий no-op, без пустого сообщения FunPay.
        self.handler.send_to_buyer(42, "")
        self.assertEqual(texts, [])

    def test_dash_clears_event_template(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("tpl:edit:greeting"))
        self.assertIn("«-» — пусто", self.last_text())
        message = SimpleNamespace(
            text="-", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(message, self.panel._pending[111])
        self.assertEqual(self.config.template("greeting"), "")


if __name__ == "__main__":
    unittest.main()
