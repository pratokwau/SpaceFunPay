"""Тесты обновления SpaceFunPay с GitHub (кнопка в Telegram-панели).

Git и сеть не трогаем: BotUpdater получает фейковый runner, который
отвечает как git/pip/bash и записывает порядок вызовов. Перезапуск
проверяется моком execv — реальный процесс в тестах не перезапускается.

Запуск: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Заглушка telebot: панель тестируем без установленной библиотеки.
_telebot = pytypes.ModuleType("telebot")
_telebot_types = pytypes.ModuleType("telebot.types")


class _Button:
    def __init__(self, text, callback_data=None):
        self.text = text
        self.callback_data = callback_data


class _Markup:
    def __init__(self):
        self.keyboard = []

    def row(self, *buttons):
        self.keyboard.append(list(buttons))

    def add(self, *buttons):
        self.keyboard.append(list(buttons))


_telebot_types.InlineKeyboardButton = _Button
_telebot_types.InlineKeyboardMarkup = _Markup
_telebot.types = _telebot_types
sys.modules.setdefault("telebot", _telebot)
sys.modules.setdefault("telebot.types", _telebot_types)

from spacefunpay import __version__  # noqa: E402
from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import FunPayEngine  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402
from spacefunpay.telegram_bot import TelegramPanel  # noqa: E402
from spacefunpay.updater import BotUpdater, CommitInfo, UpdateCheck  # noqa: E402

OLD_SHA = "a" * 40
NEW_SHA = "b" * 40


def result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeRunner:
    """Фейковые git/pip/bash с настраиваемыми ответами и журналом вызовов."""

    def __init__(self, behind=2, fetch_ok=True, pull_ok=True, dirty="",
                 pip_ok=True, fetch_script_ok=True):
        self.behind = behind
        self.fetch_ok = fetch_ok
        self.pull_ok = pull_ok
        self.dirty = dirty
        self.pip_ok = pip_ok
        self.fetch_script_ok = fetch_script_ok
        self.calls: list[list[str]] = []
        self.pulled = False

    def __call__(self, argv, cwd, timeout):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if "rev-parse" in argv:
            return result(stdout="true\n")
        if argv[0] == "git" and "log" in argv and "-1" in argv:
            sha = NEW_SHA if self.pulled else OLD_SHA
            return result(stdout=f"{sha}\t2026-12-09T10:00:00+03:00\tТекущий коммит\n")
        if "fetch" in argv:
            return result() if self.fetch_ok else result(1, stderr="fatal: unable to access")
        if "rev-list" in argv:
            return result(stdout=f"{self.behind}\n")
        if argv[0] == "git" and "log" in argv:
            return result(stdout=(
                f"{NEW_SHA}\t2026-12-09T11:00:00+03:00\tКнопка обновления\n"
                f"{'c' * 40}\t2026-12-09T10:30:00+03:00\tФикс выдачи\n"))
        if "status" in argv:
            return result(stdout=self.dirty)
        if "pull" in argv:
            if not self.pull_ok:
                return result(1, stderr="fatal: Not possible to fast-forward")
            self.pulled = True
            return result(stdout="Fast-forward\n")
        if "pip" in joined:
            return result() if self.pip_ok else result(1, stderr="ERROR: no matching distribution")
        if argv[0] == "bash":
            return result() if self.fetch_script_ok else result(1, stderr="curl: (6) Could not resolve")
        return result(1, stderr=f"unexpected: {joined}")

    def called(self, needle: str) -> bool:
        return any(needle in " ".join(call) for call in self.calls)


class UpdaterCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / ".git").mkdir()
        (self.base / "storage").mkdir()
        (self.base / "scripts").mkdir()
        (self.base / "scripts" / "fetch_funpayapi.sh").write_text("#!/bin/sh\n")
        (self.base / "requirements.txt").write_text("requests\n")
        (self.base / "venv" / "bin").mkdir(parents=True)
        (self.base / "venv" / "bin" / "pip").write_text("#!/bin/sh\n")
        (self.base / "spacefunpay").mkdir()
        (self.base / "spacefunpay" / "__init__.py").write_text(
            '__version__ = "9.9.9"\n', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def updater(self, runner):
        return BotUpdater(self.base, runner=runner, version="1.1.0")


class TestCheckUpdates(UpdaterCase):
    def test_has_updates_parses_commits(self):
        runner = FakeRunner(behind=2)
        check = self.updater(runner).check_updates()
        self.assertTrue(check.is_git)
        self.assertIsNone(check.error)
        self.assertTrue(check.has_updates)
        self.assertEqual(check.behind, 2)
        self.assertEqual(check.current.sha, OLD_SHA)
        self.assertEqual(check.current.short, "aaaaaaa")
        self.assertEqual([c.subject for c in check.commits],
                         ["Кнопка обновления", "Фикс выдачи"])
        self.assertTrue(runner.called("fetch origin main"))

    def test_no_updates(self):
        runner = FakeRunner(behind=0)
        check = self.updater(runner).check_updates()
        self.assertFalse(check.has_updates)
        self.assertEqual(check.commits, [])

    def test_fetch_network_error(self):
        check = self.updater(FakeRunner(fetch_ok=False)).check_updates()
        self.assertFalse(check.has_updates)
        self.assertIn("GitHub", check.error)
        self.assertEqual(check.current.sha, OLD_SHA)

    def test_not_git_repo(self):
        (self.base / ".git").rmdir()
        runner = FakeRunner()
        check = self.updater(runner).check_updates()
        self.assertFalse(check.is_git)
        self.assertIn("не git-репозиторий", check.error)
        self.assertEqual(runner.calls, [])


class TestPerformUpdate(UpdaterCase):
    def test_full_order_and_progress(self):
        runner = FakeRunner()
        progress = []
        outcome = self.updater(runner).perform_update(progress=progress.append)
        self.assertTrue(outcome.success, outcome.error)
        self.assertEqual(outcome.from_commit, OLD_SHA)
        self.assertEqual(outcome.to_commit, NEW_SHA)
        self.assertEqual(outcome.version, "9.9.9")
        order = [" ".join(call) for call in runner.calls]
        pull_at = next(i for i, c in enumerate(order) if "pull --ff-only" in c)
        pip_at = next(i for i, c in enumerate(order) if "pip" in c)
        fetch_at = next(i for i, c in enumerate(order) if c.startswith("bash"))
        self.assertLess(pull_at, pip_at)
        self.assertLess(pip_at, fetch_at)
        self.assertTrue(any("Скачиваю" in text for text in progress))
        self.assertTrue(any("перезапускаю" in text for text in progress))

    def test_pull_failure_stops_everything(self):
        runner = FakeRunner(pull_ok=False)
        outcome = self.updater(runner).perform_update()
        self.assertFalse(outcome.success)
        self.assertIn("старой версии", outcome.error)
        self.assertFalse(runner.called("pip"))
        self.assertFalse(any(call[0] == "bash" for call in runner.calls))

    def test_dirty_tree_blocks_update_before_pull(self):
        runner = FakeRunner(dirty=" M spacefunpay/telegram_bot.py\n")
        outcome = self.updater(runner).perform_update()
        self.assertFalse(outcome.success)
        self.assertIn("telegram_bot.py", outcome.error)
        self.assertFalse(runner.called("pull"))

    def test_pip_failure_skips_funpayapi_and_restart(self):
        runner = FakeRunner(pip_ok=False)
        outcome = self.updater(runner).perform_update()
        self.assertFalse(outcome.success)
        self.assertIn("НЕ перезапущен", outcome.error)
        self.assertFalse(any(call[0] == "bash" for call in runner.calls))

    def test_no_venv_skips_pip(self):
        (self.base / "venv" / "bin" / "pip").unlink()
        runner = FakeRunner()
        outcome = self.updater(runner).perform_update()
        self.assertTrue(outcome.success, outcome.error)
        self.assertFalse(runner.called("pip"))


class TestPendingAndRestart(UpdaterCase):
    def test_pending_write_read_clear(self):
        updater = self.updater(FakeRunner())
        updater.write_pending(111, OLD_SHA, NEW_SHA, version="9.9.9")
        payload = updater.read_and_clear_pending()
        self.assertEqual(payload, {"chat_id": 111, "from_commit": OLD_SHA,
                                   "to_commit": NEW_SHA, "version": "9.9.9"})
        self.assertIsNone(updater.read_and_clear_pending())
        self.assertFalse(updater.pending_path.exists())

    def test_restart_argv_default_and_custom(self):
        updater = self.updater(FakeRunner())
        argv = updater.restart_argv()
        self.assertEqual(argv[0], sys.executable)
        self.assertTrue(argv[1].endswith("main.py"))
        self.assertEqual(argv[2:], ["--base-dir", str(self.base)])
        custom = ["/opt/spacefunpay/venv/bin/python", "/opt/spacefunpay/main.py",
                  "--base-dir", "/opt/spacefunpay", "--config", "/x/config.json"]
        self.assertEqual(updater.restart_argv(custom), custom)

    def test_restart_process_uses_execv_with_same_argv(self):
        updater = self.updater(FakeRunner())
        seen = {}
        updater.restart_process(
            ["/venv/bin/python", "/opt/spacefunpay/main.py", "--base-dir", "/opt/spacefunpay"],
            execv=lambda path, argv: seen.update(path=path, argv=argv))
        self.assertEqual(seen["path"], "/venv/bin/python")
        self.assertEqual(seen["argv"][0], "/venv/bin/python")

    def test_schedule_restart_waits_then_execs(self):
        updater = self.updater(FakeRunner())
        events = []
        thread = updater.schedule_restart(
            ["/venv/bin/python", "main.py"], delay=1.5,
            execv=lambda path, argv: events.append("execv"),
            sleep=lambda seconds: events.append(f"sleep:{seconds}"))
        thread.join(timeout=5)
        self.assertEqual(events, ["sleep:1.5", "execv"])


class FakeBot:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=len(self.sent))

    def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))


class TestUpdatePanel(UpdaterCase):
    def setUp(self):
        super().setUp()
        (self.base / "configs").mkdir(exist_ok=True)
        self.config = Config.load(self.base / "configs" / "config.json")
        self.config.section("telegram")["admin_ids"] = [111]
        self.state = StateStore(self.base / "storage" / "state.json")
        self.runner = FakeRunner()
        self.updater_obj = self.updater(self.runner)
        self.restarts = []
        self.updater_obj.schedule_restart = (
            lambda argv=None, **kw: self.restarts.append(argv))
        engine = FunPayEngine(self.config, self.base, self.state,
                              lambda *a, **kw: None)
        self.panel = TelegramPanel(
            self.config, self.base, self.state, engine,
            updater=self.updater_obj,
            restart_argv=["/venv/bin/python", "main.py", "--base-dir", str(self.base)])
        self.panel.bot = FakeBot()

    def callback(self, data):
        call = SimpleNamespace(
            data=data, id="1",
            message=SimpleNamespace(chat=SimpleNamespace(id=111), message_id=1),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_callback(call)

    def last_buttons(self):
        _chat, _text, markup = self.panel.bot.sent[-1]
        return [button.callback_data for row in markup.keyboard for button in row]

    def test_main_menu_has_update_button(self):
        callbacks = [data for row in self.panel.main_menu_rows() for _t, data in row]
        self.assertIn("menu:update", callbacks)

    def test_render_update_available(self):
        check = UpdateCheck(
            is_git=True, behind=2,
            current=CommitInfo(OLD_SHA, "2026-12-09T10:00:00+03:00", "Старый"),
            commits=[CommitInfo(NEW_SHA, "", "Кнопка обновления")])
        self.panel._render_update(111, check)
        text = self.panel.bot.sent[-1][1]
        self.assertIn(__version__, text)
        self.assertIn("aaaaaaa", text)
        self.assertIn("Кнопка обновления", text)
        self.assertIn("upd:confirm", self.last_buttons())

    def test_render_no_updates_offers_restart(self):
        check = UpdateCheck(is_git=True, behind=0,
                            current=CommitInfo(OLD_SHA, "2026-12-09", "Текущий"))
        self.panel._render_update(111, check)
        self.assertIn("последняя версия", self.panel.bot.sent[-1][1])
        self.assertIn("upd:restart_confirm", self.last_buttons())

    def test_render_error_offers_recheck_and_restart(self):
        check = UpdateCheck(is_git=True, error="Не удалось связаться с GitHub: timeout")
        self.panel._render_update(111, check)
        self.assertIn("upd:check", self.last_buttons())
        self.assertIn("upd:restart_confirm", self.last_buttons())

    def test_confirm_screen_before_update(self):
        self.callback("upd:confirm")
        self.assertIn("Точно обновить", self.panel.bot.sent[-1][1])
        self.assertIn("upd:do", self.last_buttons())
        # Случайный тап по «Обновить» ещё ничего не скачал и не перезапустил.
        self.assertFalse(self.runner.called("pull"))
        self.assertEqual(self.restarts, [])

    def test_perform_work_success_writes_pending_and_restarts(self):
        # Админ на экране обновления: прогресс и результат — в панель.
        self.panel._panel_screen[111] = "upd:do"
        self.panel._perform_update_work(111)
        texts = [text for _chat, text, _m in self.panel.bot.sent]
        self.assertTrue(any("Скачиваю" in text for text in texts))
        self.assertTrue(any("Перезапускаюсь" in text for text in texts))
        payload = self.updater_obj.read_and_clear_pending()
        self.assertEqual(payload["from_commit"], OLD_SHA)
        self.assertEqual(payload["to_commit"], NEW_SHA)
        self.assertEqual(payload["chat_id"], 111)
        self.assertEqual(len(self.restarts), 1)
        self.assertFalse(self.panel._update_in_progress)

    def test_perform_work_failure_no_pending_no_restart(self):
        self.panel.updater = self.updater(FakeRunner(pull_ok=False))
        self.panel.updater.schedule_restart = (
            lambda argv=None, **kw: self.restarts.append(argv))
        self.panel._panel_screen[111] = "upd:do"
        self.panel._perform_update_work(111)
        self.assertIn("не удалось", self.panel.bot.sent[-1][1])
        self.assertIsNone(self.panel.updater.read_and_clear_pending())
        self.assertEqual(self.restarts, [])

    def test_restart_button_writes_pending_and_restarts(self):
        self.callback("upd:restart")
        payload = self.updater_obj.read_and_clear_pending()
        self.assertEqual(payload["from_commit"], OLD_SHA)
        self.assertEqual(payload["to_commit"], OLD_SHA)
        self.assertEqual(len(self.restarts), 1)

    def test_greet_reports_pending_update_and_clears_it(self):
        self.updater_obj.write_pending(111, OLD_SHA, NEW_SHA, version="1.1.0")
        self.panel.greet_admins()
        texts = [text for _chat, text, _m in self.panel.bot.sent]
        self.assertTrue(any("Обновлён" in text and "aaaaaaa" in text
                            and "bbbbbbb" in text for text in texts))
        self.assertIsNone(self.updater_obj.read_and_clear_pending())

    def _connected(self):
        self.config.section("funpay")["golden_key"] = "test-key"
        self.panel.engine.running = True
        self.panel.engine.account = SimpleNamespace(username="Scaryseller")

    def test_greet_is_single_message_with_version_account_menu(self):
        self._connected()
        self.panel.greet_admins()
        self.assertEqual(len(self.panel.bot.sent), 1)
        text = self.panel.bot.sent[0][1]
        self.assertIn(__version__, text)
        self.assertIn("Scaryseller", text)
        self.assertIn("/menu", text)

    def test_greet_after_update_is_single_message(self):
        self._connected()
        self.updater_obj.write_pending(111, OLD_SHA, NEW_SHA, version="1.7.1")
        self.panel.greet_admins()
        self.assertEqual(len(self.panel.bot.sent), 1)
        text = self.panel.bot.sent[0][1]
        self.assertIn(__version__, text)
        self.assertIn("Scaryseller", text)
        self.assertIn("/menu", text)
        self.assertIn("aaaaaaa", text)
        self.assertIn("bbbbbbb", text)

    def test_greet_respects_bot_start_toggle(self):
        self._connected()
        self.config.section("notifications")["bot_start"] = False
        self.panel.greet_admins()
        self.assertEqual(self.panel.bot.sent, [])
        # Но отчёт об обновлении кнопкой приходит и при выключенном тумблере.
        self.updater_obj.write_pending(111, OLD_SHA, NEW_SHA, version="1.7.1")
        self.panel.greet_admins()
        self.assertEqual(len(self.panel.bot.sent), 1)


if __name__ == "__main__":
    unittest.main()
