"""Тесты 1.5.1: в описаниях ботов — название проекта и ссылка на GitHub.

Дополнительные боты Chat Sync (перехват в cardinal_compat) и основной
бот SpaceFunPay (ensure_bot_profile при старте).

Запуск: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_v132 import Base  # noqa: E402  (ставит заглушку telebot)

from spacefunpay import (  # noqa: E402
    GITHUB_SHORT,
    GITHUB_URL,
    MAIN_BOT_DESCRIPTION,
    MAIN_BOT_SHORT_DESCRIPTION,
    __version__,
)
from spacefunpay.cardinal_compat import (  # noqa: E402
    NEUTRAL_BOT_DESCRIPTIONS,
    NEUTRAL_BOT_SHORT,
    Localizer,
    sanitize_bot_description,
    sanitize_bot_short_description,
)

AD_SHORT = ("🛠️ github.com/sidor0912/FunPayCardinal 💰 @sidor_donate "
            "👨‍💻 @sidor0912 🧩 @fpc_plugins 🔄 @fpc_updates")


class TestSyncBotDescriptions(unittest.TestCase):
    def test_version(self):
        self.assertEqual(__version__, "1.5.1")

    def test_short_has_project_and_github_within_limit(self):
        result = sanitize_bot_short_description(AD_SHORT)
        self.assertEqual(result, NEUTRAL_BOT_SHORT)
        self.assertIn("SpaceFunPay", result)
        self.assertIn(GITHUB_SHORT, result)
        self.assertNotIn("sidor", result)
        self.assertLessEqual(len(result), 120)

    def test_description_all_languages(self):
        for language in ("ru", "uk", "en"):
            result = sanitize_bot_description(
                AD_SHORT + "\n\nБот плагина #chat_sync №2",
                language=language)
            self.assertIn("SpaceFunPay", result)
            self.assertIn(GITHUB_URL, result)
            self.assertIn("№2", result)  # номер бота плагина сохранён
            self.assertNotIn("sidor", result)
            self.assertLessEqual(len(result), 512)
            self.assertTrue(result.startswith(
                NEUTRAL_BOT_DESCRIPTIONS[language]))

    def test_plugin_built_description_gets_link(self):
        # Плагин собирает описание из adv_description локализатора.
        localizer = Localizer()
        for language in ("ru", "uk", "en"):
            text = localizer.translate(
                "adv_description", "1.5.1", language=language)
            result = sanitize_bot_description(text, language=language)
            self.assertIn("SpaceFunPay", result)
            self.assertIn(GITHUB_URL, result)
            self.assertLessEqual(len(result), 512)

    def test_main_and_neutral_texts_untouched(self):
        self.assertEqual(
            sanitize_bot_description(MAIN_BOT_DESCRIPTION),
            MAIN_BOT_DESCRIPTION)
        self.assertEqual(
            sanitize_bot_short_description(MAIN_BOT_SHORT_DESCRIPTION),
            MAIN_BOT_SHORT_DESCRIPTION)
        self.assertEqual(sanitize_bot_description("Обычное описание"),
                         "Обычное описание")

    def test_main_texts_within_limits(self):
        self.assertLessEqual(len(MAIN_BOT_SHORT_DESCRIPTION), 120)
        self.assertLessEqual(len(MAIN_BOT_DESCRIPTION), 512)
        self.assertIn("SpaceFunPay", MAIN_BOT_SHORT_DESCRIPTION)
        self.assertIn(GITHUB_SHORT, MAIN_BOT_SHORT_DESCRIPTION)
        self.assertIn(GITHUB_URL, MAIN_BOT_DESCRIPTION)


class _ProfileBot:
    def __init__(self, short="", description="", fail=False):
        self.short = short
        self.description = description
        self.fail = fail
        self.set_short = []
        self.set_description = []

    def get_my_short_description(self):
        if self.fail:
            raise RuntimeError("telegram down")
        return SimpleNamespace(short_description=self.short)

    def set_my_short_description(self, text):
        if self.fail:
            raise RuntimeError("telegram down")
        self.set_short.append(text)
        self.short = text

    def get_my_description(self):
        if self.fail:
            raise RuntimeError("telegram down")
        return SimpleNamespace(description=self.description)

    def set_my_description(self, text, language_code=None):
        if self.fail:
            raise RuntimeError("telegram down")
        self.set_description.append(text)
        self.description = text


class TestMainBotProfile(Base):
    def test_sets_descriptions_when_different(self):
        self.panel.bot = _ProfileBot(short="старое", description="")
        self.panel.ensure_bot_profile()
        self.assertEqual(self.panel.bot.set_short,
                         [MAIN_BOT_SHORT_DESCRIPTION])
        self.assertEqual(self.panel.bot.set_description,
                         [MAIN_BOT_DESCRIPTION])
        # Второй старт: уже совпадает — API не дёргаем.
        self.panel.ensure_bot_profile()
        self.assertEqual(len(self.panel.bot.set_short), 1)
        self.assertEqual(len(self.panel.bot.set_description), 1)

    def test_api_error_does_not_raise(self):
        self.panel.bot = _ProfileBot(fail=True)
        self.panel.ensure_bot_profile()  # не должно падать


if __name__ == "__main__":
    unittest.main()
