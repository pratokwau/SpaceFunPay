"""1.9.5: просмотр фото автовыдачи по номеру + навигация автовыдачи."""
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

PNG = b"\x89PNG\r\n\x1a\nfake-png-bytes"


class PhotoBase(PanelBase):
    def setUp(self):
        super().setUp()
        self.photos_sent = []
        self.bot.send_photo = lambda chat_id, photo, caption=None: \
            self.photos_sent.append((chat_id, photo.read(), caption))
        self.config.section("delivery")["rules"] = [{
            "name": "🧈 200 золота", "template": "", "infinite": True,
            "enabled": True, "goods_file": "", "photo_id": 187904134,
        }]
        self.config.save()


class TestPhotoPreview(PhotoBase):
    def test_version(self):
        self.assertEqual(__version__, "1.9.28")

    def test_upload_stores_copy_and_view_sends_photo(self):
        self.engine.upload_image = lambda data, image_type="chat": 1234567890
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:delivery"))
        self.panel._handle_callback(self.call("del:photos"))
        # Старое фото правила в списке, превью честно нет.
        self.assertIn("photo187904134", self.last_text())
        self.assertIn("превью нет", self.last_text())
        self.panel._handle_callback(self.call("del:photo_upload"))
        message = SimpleNamespace(
            document=SimpleNamespace(file_name="gold.png", file_id="f1"),
            chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.bot.get_file = lambda fid: SimpleNamespace(file_path="x.png")
        self.bot.download_file = lambda path: PNG
        self.assertTrue(self.panel._handle_document(message))
        # Локальная копия сохранена, в реестре имя файла.
        entry = self.config.data["uploaded_photos"][0]
        self.assertEqual(entry["file"], "1234567890.png")
        copy = self.base / "storage" / "delivery_photos" / entry["file"]
        self.assertEqual(copy.read_bytes(), PNG)
        # Список: тап по номеру присылает само фото с подписью номера,
        # панельное сообщение не редактируется просмотром.
        self.panel._handle_callback(self.call("del:photos"))
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("del:photo_view:1234567890", buttons)
        edited_before = len(self.bot.edited)
        self.panel._handle_callback(self.call("del:photo_view:1234567890"))
        self.assertEqual(len(self.photos_sent), 1)
        chat_id, payload, caption = self.photos_sent[0]
        self.assertEqual((chat_id, payload), (111, PNG))
        self.assertIn("photo1234567890", caption)
        self.assertEqual(len(self.bot.edited), edited_before)

    def test_old_photo_without_copy_honest_text(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:delivery"))
        self.panel._handle_callback(self.call("del:photos"))
        sent_before = len(self.bot.sent)
        self.panel._handle_callback(self.call("del:photo_view:187904134"))
        self.assertEqual(self.photos_sent, [])
        self.assertEqual(len(self.bot.sent), sent_before + 1)
        text = self.bot.sent[-1].text
        self.assertIn("photo187904134", text)
        self.assertIn("Превью нет", text)
        self.assertIn("Загрузи фото заново", text)

    def test_rule_screen_view_button(self):
        self.panel._register_photo(555, PNG)
        rules = self.panel._delivery_rules()
        rules[0].photo_id = 555
        self.panel._save_delivery_rules(rules)
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:delivery"))
        self.panel._handle_callback(self.call("del:rule:0"))
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("del:photo_view:555", buttons)
        self.panel._handle_callback(self.call("del:photo:0"))
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("del:photo_view:555", buttons)
        self.panel._handle_callback(self.call("del:photo_view:555"))
        self.assertEqual(len(self.photos_sent), 1)
        self.assertIn("photo555", self.photos_sent[0][2])


class TestDeliveryNavigation(PhotoBase):
    def go(self, data):
        self.panel._handle_callback(self.call(data))

    def test_back_walks_delivery_stack(self):
        self.panel.show_main_menu(111, fresh=True)
        self.go("menu:delivery")
        # Верхний уровень автовыдачи: честная кнопка «В меню».
        labels = [t for t, _d in self.last_buttons()]
        self.assertIn("⬅️ В меню", labels)
        # Правило -> назад в список правил (автовыдачу), не в меню.
        self.go("del:rule:0")
        self.assertIn("Правило автовыдачи", self.last_text())
        self.go("panel:back")
        self.assertIn("🚀 <b>Автовыдача</b>", self.last_text())
        # Фото правила -> назад в правило -> назад в автовыдачу.
        self.go("del:rule:0")
        self.go("del:photo:0")
        self.assertIn("Фото правила", self.last_text())
        self.go("panel:back")
        self.assertIn("Правило автовыдачи", self.last_text())
        self.go("panel:back")
        self.assertIn("🚀 <b>Автовыдача</b>", self.last_text())
        # Список фото -> назад в автовыдачу.
        self.go("del:photos")
        self.go("panel:back")
        self.assertIn("🚀 <b>Автовыдача</b>", self.last_text())
        # Тест автовыдачи -> назад в автовыдачу, не в главное меню.
        self.go("del:test_info")
        self.assertIn("Тест автовыдачи", self.last_text())
        self.go("panel:back")
        self.assertIn("🚀 <b>Автовыдача</b>", self.last_text())
        # Благодарность -> назад в автовыдачу; дальше — главное меню.
        self.go("del:thankyou")
        self.go("panel:back")
        self.assertIn("🚀 <b>Автовыдача</b>", self.last_text())
        self.go("menu:main")
        self.assertIn("панель", self.last_text())


if __name__ == "__main__":
    unittest.main()
