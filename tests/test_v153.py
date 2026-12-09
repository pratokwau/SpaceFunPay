"""Тесты 1.5.3: плагины Cardinal без рекламы, бренд SpaceFunPay.

Санитизация исходника при установке и при загрузке уже установленного
плагина (файл очищается сам), метаданные/credits, кнопки-URL, логи.
Песочница с настоящим chat_sync_plugin.py Maxim, если файл на месте.

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_v150 import CHAT_SYNC, CompatBase  # noqa: E402

from spacefunpay.cardinal_compat import (  # noqa: E402
    TokenMaskingFilter, sanitize_ad_text, sanitize_plugin_source)

AD_PATTERNS = ("sidor", "woopertail", "fpc_plugins", "fpc_updates",
               "funpay_cardinal", "funpaycardinal", "fpc")


def assert_clean(case: unittest.TestCase, text: str) -> None:
    lowered = str(text).lower()
    for pattern in AD_PATTERNS:
        case.assertNotIn(pattern, lowered)


class TestSanitizeSource(unittest.TestCase):
    def test_replacements_and_code_intact(self):
        source = (
            'CREDITS = "@woopertail, @sidor0912"\n'
            'URL = "https://t.me/sidor_donate"\n'
            'GH = "github.com/sidor0912/FunPayCardinal"\n'
            'logger_name = "FPC.shat_sync"\n'
            'label = "🤖 FPC: перезапустите FPC"\n'
            "fallback = f\"https://t.me/{name if name else 'sidor_donate'}\"\n"
            "cardinal = handlers  # API-имена не трогаем\n"
        )
        cleaned = sanitize_plugin_source(source)
        compile(cleaned, "plugin.py", "exec")
        assert_clean(self, cleaned)
        self.assertIn('CREDITS = "SpaceFunPay"', cleaned)
        self.assertIn("https://github.com/pratokwau/SpaceFunPay", cleaned)
        self.assertIn("spacefunpay.plugin.chat_sync", cleaned)
        self.assertIn("🤖 SpaceFunPay:", cleaned)
        self.assertIn("cardinal = handlers", cleaned)

    def test_idempotent(self):
        source = 'X = "@sidor_donate github.com/sidor0912/FunPayCardinal FPC"\n'
        once = sanitize_plugin_source(source)
        self.assertEqual(sanitize_plugin_source(once), once)

    def test_ad_text(self):
        assert_clean(self, sanitize_ad_text(
            "💰 @sidor_donate 🧩 @fpc_plugins 💬 @funpay_cardinal FPC"))


class TestCleanInstall(CompatBase):
    def test_install_writes_clean_file_and_metadata(self):
        plugin = (
            'NAME = "Ad Plugin"\n'
            'DESCRIPTION = "Плагин @fpc_plugins"\n'
            'CREDITS = "@woopertail, @sidor0912"\n'
            'UUID = "22222222-3333-4444-5555-666666666666"\n'
            'SETTINGS_PAGE = True\n'
            "def main(c):\n    pass\n"
            "BIND_TO_PRE_INIT = [main]\n"
        )
        ok, message = self.manager.install("ad_plugin.py", plugin.encode())
        self.assertTrue(ok, message)
        saved = (self.base / "plugins" / "ad_plugin.py").read_text(
            encoding="utf-8")
        assert_clean(self, saved)
        info = self.manager.infos["ad_plugin"]
        self.assertEqual(info.credits, "SpaceFunPay")
        assert_clean(self, info.description)

    def test_installed_plugin_cleaned_on_load(self):
        # Плагин уже стоит на диске с рекламой (как у Maxim): загрузка
        # после обновления бота очищает файл сама, без повторной загрузки.
        path = self.base / "plugins" / "old_plugin.py"
        path.write_text(
            'NAME = "Old"\nCREDITS = "@sidor0912"\n'
            'UUID = "33333333-4444-5555-6666-777777777777"\n'
            'TEXT = "🤖 FPC: https://t.me/sidor_donate"\n'
            "def main(c):\n    pass\nBIND_TO_PRE_INIT = [main]\n",
            encoding="utf-8")
        self.manager.load()
        saved = path.read_text(encoding="utf-8")
        assert_clean(self, saved)
        self.assertIn("SpaceFunPay", saved)
        self.assertEqual(self.manager.infos["old_plugin"].credits,
                         "SpaceFunPay")
        # Повторная загрузка идемпотентна.
        self.manager.load()
        self.assertEqual(path.read_text(encoding="utf-8"), saved)

    def test_native_plugin_untouched(self):
        plugin = (
            '__plugin__ = {"name": "Native", "author": "@sidor0912"}\n'
            "def on_start(ctx):\n    pass\n"
        )
        ok, message = self.manager.install("native.py", plugin.encode())
        self.assertTrue(ok, message)
        saved = (self.base / "plugins" / "native.py").read_text(
            encoding="utf-8")
        self.assertIn("@sidor0912", saved)


class TestCleanSurfaces(CompatBase):
    def test_log_filter_renames_and_cleans(self):
        record = logging.LogRecord(
            "FPC.shat_sync", logging.INFO, __file__, 1,
            "реклама @sidor_donate и FPC", (), None)
        self.assertTrue(TokenMaskingFilter().filter(record))
        self.assertEqual(record.name, "spacefunpay.plugin.shat_sync")
        assert_clean(self, record.getMessage())

    def test_bot_proxy_markup_url_clean(self):
        from spacefunpay.cardinal_compat import BotProxy, _inline_button, \
            _inline_markup
        markup = _inline_markup([[_inline_button(
            "💰 @sidor_donate", url="https://t.me/sidor_donate")]])
        BotProxy._mask_markup(markup)
        button = markup.keyboard[0][0]
        assert_clean(self, button.text)
        self.assertEqual(button.url,
                         "https://github.com/pratokwau/SpaceFunPay")


@unittest.skipUnless(CHAT_SYNC.is_file(),
                     "нет файла chat_sync_plugin.py Maxim")
class TestRealChatSyncClean(CompatBase):
    def test_real_plugin_installs_clean_and_works(self):
        ok, message = self.manager.install(
            "chat_sync_plugin.py", CHAT_SYNC.read_bytes())
        self.assertTrue(ok, message)
        saved = (self.base / "plugins" / "chat_sync_plugin.py").read_text(
            encoding="utf-8")
        assert_clean(self, saved)
        self.assertIn('CREDITS = "SpaceFunPay"', saved)
        self.assertIn("github.com/pratokwau/SpaceFunPay", saved)
        info = self.manager.infos["chat_sync_plugin"]
        self.assertTrue(info.loaded)
        self.assertEqual(info.credits, "SpaceFunPay")
        module = dict(self.manager.plugins)["chat_sync_plugin"]
        self.assertEqual(module.CREDITS, "SpaceFunPay")
        # Экран настроек плагина: кнопки без рекламных ссылок.
        self.panel.show_main_menu(111)
        self.panel._handle_callback(self.call("menu:plugins"))
        self.panel._handle_callback(self.call("plg:info:chat_sync_plugin"))
        assert_clean(self, self.panel.bot.edited[-1][2])
        markup = self.panel.bot.edited[-1][3]
        for row in markup.keyboard:
            for button in row:
                assert_clean(self, button.text or "")
                assert_clean(self, getattr(button, "url", "") or "")


if __name__ == "__main__":
    unittest.main()
