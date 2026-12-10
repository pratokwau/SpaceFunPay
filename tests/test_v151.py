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
        self.assertEqual(__version__, "1.9.18")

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


class _RaiseAccount:
    id = 777
    username = "Scaryseller"
    categories = []

    def __init__(self, errors=None):
        self.raise_calls = []
        self.errors = errors or {}

    def raise_lots(self, category_id):
        self.raise_calls.append(category_id)
        error = self.errors.get(category_id)
        if error is not None:
            raise error
        return 14400


class TestRaiseFixes(Base):
    def engine(self, account, lots):
        engine = self.panel.engine
        engine.account = account
        engine.handler.account = account
        engine._sleep = lambda seconds: None
        engine.lots_cache.upsert_lots(lots)
        return engine

    @staticmethod
    def lot(lot_id, category_id, name, active):
        return {"id": lot_id, "title": "Лот", "active": active,
                "category_id": category_id, "category_name": name,
                "subcategory_id": category_id * 10,
                "subcategory_name": "Раздел"}

    def test_category_without_active_lots_skipped(self):
        account = _RaiseAccount()
        engine = self.engine(account, [
            self.lot(1, 129, "Mobile Legends", False),
            self.lot(2, 137, "Aion", False),
        ])
        self.assertEqual(engine.raise_due_categories(now=1000.0), [])
        self.assertEqual(account.raise_calls, [])  # ни одного запроса
        status = {item["id"]: item for item in engine.raise_status()}
        self.assertIs(status[129]["active_lots"], False)

    def test_wait_and_unlock_at_parsed_from_error_text(self):
        from spacefunpay.engine import FunPayEngine
        text = ('FunPayAPI error {"error":true,"msg":"Подождите 2 часа.",'
                '"wait":8494,"unlock_at":"2026-12-09T14:43:45Z"} '
                'headers: {...}')
        self.assertEqual(FunPayEngine._extract_wait(
            RuntimeError(text), now=1000.0), 8494)
        only_unlock = ('{"error":true,"unlock_at":'
                       '"2026-12-09T14:43:45Z"}')
        import datetime
        epoch = datetime.datetime(
            2026, 12, 9, 14, 43, 45,
            tzinfo=datetime.timezone.utc).timestamp()
        self.assertEqual(FunPayEngine._extract_wait(
            RuntimeError(only_unlock), now=epoch - 3600), 3600)
        self.assertEqual(FunPayEngine._extract_wait(
            RuntimeError("Подождите 15 минут"), now=0), 900)

    def test_wait_error_sets_next_raise_and_short_log(self):
        error = RuntimeError(
            '{"error":true,"msg":"Подождите 2 часа.","wait":8494,'
            '"unlock_at":"2026-12-09T14:43:45Z"} headers cookie=secret')
        account = _RaiseAccount(errors={129: error})
        engine = self.engine(account, [
            self.lot(1, 129, "Mobile Legends", True)])
        with self.assertLogs("spacefunpay.engine", level="INFO") as logs:
            self.assertEqual(engine.raise_due_categories(now=1000.0), [])
        self.assertEqual(engine._next_raise[129], 1000.0 + 8494)
        joined = "\n".join(logs.output)
        self.assertIn("Поднятие Mobile Legends: подождите до", joined)
        self.assertIn("wait 8494 сек", joined)
        self.assertNotIn("cookie", joined)
        self.assertNotIn("headers", joined)

    def test_429_stops_cycle_and_sets_backoff(self):
        account = _RaiseAccount(errors={
            129: RuntimeError("429 Too Many Requests lots/raise")})
        engine = self.engine(account, [
            self.lot(1, 129, "Mobile Legends", True),
            self.lot(2, 137, "Aion", True),
            self.lot(3, 138, "WoW", True),
        ])
        self.assertEqual(engine.raise_due_categories(now=1000.0), [])
        self.assertEqual(account.raise_calls, [129])  # цикл остановлен
        self.assertGreater(engine._raise_backoff_until, 1000.0)
        self.assertEqual(engine.raise_due_categories(now=1100.0), [])
        self.assertEqual(account.raise_calls, [129])

    def test_stagger_always_between_categories(self):
        account = _RaiseAccount()
        engine = self.engine(account, [
            self.lot(1, 129, "Mobile Legends", True),
            self.lot(2, 137, "Aion", True),
        ])
        sleeps = []
        engine._sleep = sleeps.append
        self.config.section("raise")["stagger_seconds"] = 0
        raised = engine.raise_due_categories(now=1000.0)
        self.assertEqual(len(raised), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 5.0)

    def test_short_external_log_filter(self):
        import logging

        from spacefunpay.cardinal_compat import ShortExternalLogFilter
        record = logging.LogRecord(
            "FunPayAPI.account", logging.WARNING, __file__, 1,
            "Ошибка lots/raise\nheaders: {cookie: x}\n" + "y" * 500, (), None)
        self.assertTrue(ShortExternalLogFilter().filter(record))
        self.assertNotIn("headers", record.getMessage())
        self.assertLessEqual(len(record.getMessage()), 245)


if __name__ == "__main__":
    unittest.main()
