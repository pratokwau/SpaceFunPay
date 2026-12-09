"""1.7.2: статус не падает на правилах без файла, edit + кнопка назад."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_v132 import Base  # noqa: E402
from spacefunpay.storage import GoodsStock  # noqa: E402


class TestStatusInfiniteRules(Base):
    def _add_rules(self):
        # Как импортированные в 1.7.0 фото-правила Maxim: без файла, ∞.
        self.config.section("delivery")["rules"] = [
            {"name": "Фото-лот", "goods_file": "", "infinite": True,
             "template": "$photo=187904134", "enabled": True},
            {"name": "Без файла", "goods_file": "", "infinite": False,
             "template": "x", "enabled": True},
            {"name": "Обычный", "goods_file": "goods/a.txt",
             "infinite": False, "template": "$goods", "enabled": True},
        ]
        (self.base / "goods" / "a.txt").write_text("k1\nk2\n", encoding="utf-8")

    def test_status_text_with_infinite_photo_rules(self):
        self._add_rules()
        text = self.panel.status_text()
        self.assertIn("товара на складах: 2", text)
        self.assertIn("бесконечных правил (∞): 1", text)

    def test_status_screen_edits_same_message_with_back(self):
        self._add_rules()
        panel = self.panel
        panel.show_main_menu(111)
        panel_id = panel.bot.sent[0][3]
        panel._handle_callback(self.call("menu:status"))
        self.assertEqual(len(panel.bot.sent), 1, "статус — edit, не новое сообщение")
        chat_id, message_id, text, markup = panel.bot.edited[-1]
        self.assertEqual(message_id, panel_id)
        self.assertIn("SpaceFunPay", text)
        callbacks = [b.callback_data for row in markup.keyboard for b in row]
        self.assertIn("menu:main", callbacks, "кнопка назад в главное меню")
        panel._handle_callback(self.call("menu:main"))
        self.assertEqual(len(panel.bot.sent), 1)

    def test_stock_directory_path_is_zero_not_crash(self):
        stock = GoodsStock(self.base)  # путь-папка, как base_dir у правила без файла
        self.assertEqual(stock.count(), 0)
        self.assertEqual(stock.peek(), [])
        with self.assertRaises(ValueError):
            stock.add(["x"])

    def test_stock_missing_file_is_zero(self):
        self.assertEqual(GoodsStock(self.base / "goods" / "nope.txt").count(), 0)


if __name__ == "__main__":
    unittest.main()
