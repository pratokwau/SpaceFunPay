"""Тесты 1.3.3: прогресс скана лотов не затирает экран игр.

Баг: периодический edit прогресса заменял экран «Мои лоты» с кнопками
игр голым текстом прогресса. Теперь тик прогресса перерисовывает полный
экран игр на той же странице пагинации и только пока админ на нём.

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_v132 import Base  # noqa: E402


def _buttons(markup):
    if markup is None:
        return []
    return [(b.text, b.callback_data)
            for row in markup.keyboard for b in row]


class TestScanProgressKeepsGames(Base):
    def setUp(self):
        super().setUp()
        panel = self.panel
        panel.engine.running = True
        # 10 игр по одному лоту: пагинация игр — 2 страницы (по 8).
        entries = []
        for i in range(10):
            entries.append({
                "id": 1000 + i, "category_id": 100 + i,
                "category_name": f"Game{i:02d}",
                "subcategory_id": 200 + i, "subcategory_name": "Донат",
                "title": f"Лот игры {i}", "active": i % 2 == 0,
                "price": 100 + i, "currency": "₽",
            })
        panel.engine.lots_cache.upsert_lots(entries)
        panel.engine.lots_cache.set_scan_state(
            state="running", checked=19, total_subcategories=3863,
            current="Aion (Free) → Предметы", eta_seconds=3180,
            skipped_subcategories=119)
        panel.engine._scan_thread = SimpleNamespace(is_alive=lambda: True)
        self.captured = {}

        def fake_start(progress=None, only_category_id=None):
            self.captured["progress"] = progress
            return True, "ok"

        panel.engine.start_lots_scan = fake_start
        panel.show_main_menu(111)
        panel._start_lots_scan_ui(111)

    def tick(self, state="running"):
        self.captured["progress"]({"state": state, "checked": 25})

    def test_tick_on_games_screen_keeps_game_buttons_and_page(self):
        panel = self.panel
        # Админ на второй странице игр.
        panel._handle_callback(self.call("lot:games:1"))
        self.assertEqual(panel._lots_page[111], 1)
        self.tick()
        _chat, _mid, text, markup = panel.bot.edited[-1]
        self.assertIn("Идёт скан всех игр", text)
        self.assertIn("Aion (Free)", text)
        buttons = _buttons(markup)
        game_buttons = [b for b in buttons
                        if b[1].startswith("lot:game:")]
        self.assertTrue(game_buttons, buttons)
        # Та же страница пагинации: на второй странице игры Game08/Game09
        # (сортировка по названию при равном числе лотов).
        texts = " ".join(t for t, _ in game_buttons)
        self.assertIn("Game08", texts)
        self.assertIn("Game09", texts)
        self.assertNotIn("Game00", texts)
        datas = [d for _t, d in buttons]
        self.assertIn("lot:scan_stop", datas)
        self.assertIn("lot:refresh", datas)
        self.assertIn("lot:speed", datas)
        self.assertIn("panel:back", datas)
        # Новых сообщений тик не плодит.
        self.assertEqual(len(panel.bot.sent), 1)

    def test_tick_does_not_hijack_other_screens(self):
        panel = self.panel
        for screen in ("lot:game:100:0", "lot:info:1000",
                       "menu:settings", "menu:main", "lot:price:1000"):
            panel._panel_screen[111] = screen
            edits_before = len(panel.bot.edited)
            self.tick()
            self.assertEqual(len(panel.bot.edited), edits_before, screen)
        # Ожидание ввода на экране игр — тоже не трогаем.
        panel._panel_screen[111] = "menu:lots"
        panel._pending[111] = {"action": "lot_price", "data": {}}
        edits_before = len(panel.bot.edited)
        self.tick()
        self.assertEqual(len(panel.bot.edited), edits_before)

    def test_manual_refresh_redraws_with_progress(self):
        panel = self.panel
        panel._handle_callback(self.call("lot:games:1"))
        panel._handle_callback(self.call("lot:refresh"))
        _chat, _mid, text, markup = panel.bot.edited[-1]
        self.assertIn("Идёт скан всех игр", text)
        self.assertIn("Game08", " ".join(t for t, _ in _buttons(markup)))
        self.assertEqual(panel._lots_page[111], 1)

    def test_finished_scan_shows_final_games_screen(self):
        panel = self.panel
        panel._handle_callback(self.call("lot:games:0"))
        panel.engine._scan_thread = SimpleNamespace(is_alive=lambda: False)
        panel.engine.lots_cache.set_scan_state(state="done", checked=3863)
        self.tick(state="done")
        _chat, _mid, text, markup = panel.bot.edited[-1]
        self.assertIn("Скан всех игр завершён", text)
        self.assertTrue([b for b in _buttons(markup)
                         if b[1].startswith("lot:game:")])

    def test_finished_scan_does_not_hijack_other_screen(self):
        panel = self.panel
        panel._panel_screen[111] = "menu:settings"
        edits_before = len(panel.bot.edited)
        self.tick(state="done")
        self.assertEqual(len(panel.bot.edited), edits_before)

    def test_game_lots_screen_has_refresh_and_keeps_games_page(self):
        panel = self.panel
        panel._handle_callback(self.call("lot:games:1"))
        panel._handle_callback(self.call("lot:game:108:0"))
        _chat, _mid, _text, markup = panel.bot.edited[-1]
        datas = [d for _t, d in _buttons(markup)]
        self.assertIn("lot:secrefresh:208:0", datas)
        self.assertIn("panel:back", datas)  # назад по стеку на страницу игр
        panel._handle_callback(self.call("lot:secrefresh:208:0"))
        self.assertIn("Game08", panel.bot.edited[-1][2])


class TestUpdateProgressGuard(Base):
    def test_update_progress_only_on_update_screen(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel._panel_screen[111] = "menu:settings"

        class FakeUpdater:
            def perform_update(self, progress=None):
                progress("⏳ Скачиваю обновление…")
                return SimpleNamespace(
                    success=False, error="сеть", from_commit="a",
                    to_commit="b", version=None)

        panel.updater = FakeUpdater()
        edits_before = len(panel.bot.edited)
        panel._perform_update_work(111)
        # Чужой экран не затирается ни прогрессом, ни результатом.
        self.assertEqual(len(panel.bot.edited), edits_before)
        self.assertTrue(any("Обновление не удалось" in note
                            for note in panel._panel_notes.get(111, [])))

    def test_update_progress_on_update_screen_has_buttons(self):
        panel = self.panel
        panel.show_main_menu(111)
        panel._panel_screen[111] = "upd:do"

        class FakeUpdater:
            def perform_update(self, progress=None):
                progress("⏳ Скачиваю обновление…")
                return SimpleNamespace(
                    success=False, error="сеть", from_commit="a",
                    to_commit="b", version=None)

        panel.updater = FakeUpdater()
        panel._perform_update_work(111)
        _chat, _mid, text, markup = panel.bot.edited[-1]
        self.assertIn("Обновление не удалось", text)
        self.assertTrue(_buttons(markup))


if __name__ == "__main__":
    unittest.main()
