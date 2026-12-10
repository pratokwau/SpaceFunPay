"""1.9.12: кнопка торговли в боте (скрыть/показывать предложения)."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_spec = importlib.util.spec_from_file_location(
    "test_v180_harness", Path(__file__).with_name("test_v180.py"))
_harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_harness)
Base = _harness.Base
FakeBot = _harness.FakeBot
buttons_of = _harness.buttons_of

from spacefunpay import __version__  # noqa: E402
from spacefunpay.engine import (  # noqa: E402
    FunPayEngine, parse_csrf_token, parse_trade_lock_user)
from spacefunpay.telegram_bot import TelegramPanel  # noqa: E402


def settings_page(hidden: bool) -> str:
    shown_active = "" if hidden else " active"
    hidden_active = " active" if hidden else ""
    return f"""
<body data-app-data="{{&quot;csrf-token&quot;:&quot;tok123&quot;}}">
<div class="trade-lock-setting-box" data-user="8632814">
<ul class="megaswitch">
<li class="megaswitch-radio{shown_active}" data-value="0">
<div class="megaswitch-title">Показывать мои предложения</div></li>
<li class="megaswitch-radio{hidden_active}" data-value="1">
<div class="megaswitch-title">Скрывать мои предложения</div></li>
</ul></div>"""


class FakeTradeAccount:
    """Фейковая страница настроек: POST меняет режим, GET его показывает."""

    def __init__(self, hidden=False, fail_post=False):
        self.id = 8632814
        self.username = "Scaryseller"
        self.hidden = hidden
        self.fail_post = fail_post
        self.posts = []

    def method(self, method, api_method, headers, payload, **kwargs):
        if method == "get":
            assert api_method == "account/settings"
            return SimpleNamespace(
                content=settings_page(self.hidden).encode())
        assert method == "post"
        assert api_method == "trade/tradeLockSettings"
        if self.fail_post:
            raise RuntimeError("500")
        self.posts.append(payload)
        assert payload["csrf_token"] == "tok123"
        assert payload["userId"] == "8632814"
        self.hidden = payload["mode"] == "1"
        return SimpleNamespace(content=b"{}")


class TestTradeToggle(Base):
    def _engine(self, account):
        notes = []
        engine = FunPayEngine(self.config, self.base, self.state,
                              lambda text, *a, **k: notes.append(text))
        engine.account = account
        engine.offers_hidden = account.hidden
        engine.handler.offers_hidden = account.hidden
        return engine, notes

    def test_version(self):
        self.assertEqual(__version__, "1.9.21")

    def test_parse_csrf_and_user(self):
        page = settings_page(False)
        self.assertEqual(parse_csrf_token(page), "tok123")
        self.assertEqual(parse_trade_lock_user(page), "8632814")
        self.assertIsNone(parse_csrf_token("<p>нет</p>"))

    def test_hide_and_show_round_trip_with_notification(self):
        account = FakeTradeAccount(hidden=False)
        engine, notes = self._engine(account)
        ok, message = engine.set_offers_hidden(True)
        self.assertTrue(ok, message)
        self.assertTrue(account.hidden)
        self.assertTrue(engine.offers_hidden)
        self.assertEqual(account.posts[0]["mode"], "1")
        self.assertEqual(len(notes), 1)
        self.assertIn("скрыты", notes[0])
        ok, message = engine.set_offers_hidden(False)
        self.assertTrue(ok, message)
        self.assertFalse(account.hidden)
        self.assertFalse(engine.offers_hidden)
        self.assertEqual(account.posts[1]["mode"], "0")
        self.assertEqual(len(notes), 2)
        self.assertIn("показываются", notes[1])

    def test_already_in_desired_mode_no_post(self):
        account = FakeTradeAccount(hidden=True)
        engine, notes = self._engine(account)
        ok, _ = engine.set_offers_hidden(True)
        self.assertTrue(ok)
        self.assertEqual(account.posts, [])
        self.assertEqual(notes, [])

    def test_post_error_honest_mode_unchanged(self):
        account = FakeTradeAccount(hidden=False, fail_post=True)
        engine, notes = self._engine(account)
        ok, message = engine.set_offers_hidden(True)
        self.assertFalse(ok)
        self.assertIn("не принял", message)
        self.assertFalse(engine.offers_hidden)
        self.assertEqual(notes, [])

    def test_not_connected(self):
        engine, _ = self._engine(FakeTradeAccount())
        engine.account = None
        ok, message = engine.set_offers_hidden(True)
        self.assertFalse(ok)
        self.assertIn("не подключён", message)

    def test_panel_button_and_confirmation(self):
        panel = TelegramPanel(self.config, self.base, self.state,
                              self.handler)
        panel.bot = FakeBot()
        panel.engine = SimpleNamespace(
            running=True, username="Scaryseller", offers_hidden=False,
            last_error=None)
        def callbacks():
            msgs = panel.bot.edited or panel.bot.sent
            return [cb for _t, cb in buttons_of(msgs[-1].markup)]

        panel._show_funpay(111)
        callbacks_list = callbacks()
        self.assertIn("funpay:trade:hide", callbacks_list)
        panel._callback_funpay("funpay:trade:hide", 111, 1, 111)
        callbacks_list = callbacks()
        self.assertIn("funpay:trade_go:hide", callbacks_list)
        self.assertIn("panel:back", callbacks_list)
        # Статус тоже с кнопкой торговли.
        panel.show_status(111)
        self.assertIn("funpay:trade:hide", callbacks())


if __name__ == "__main__":
    unittest.main()
