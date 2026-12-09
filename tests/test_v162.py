"""Тесты 1.6.2: runner.loop() и отправка из темы покупателю.

Живой баг 1.6.1: FunPayAPI кладёт все запросы через runner/ (события
listen() и account.send_message) в очередь Runner.payload_queue, а
выполняет их только поток runner.loop(), который SpaceFunPay не
запускал. get_result() ждал вечно: сообщение из темы усыновлялось, но
покупателю не уходило и в логах было тихо (стэки живого процесса —
Runner.get_result в spacefunpay-runner и spacefunpay-chatsync_0).
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spacefunpay import engine as engine_module  # noqa: E402
from spacefunpay.config import Config  # noqa: E402
from spacefunpay.engine import FunPayEngine  # noqa: E402
from spacefunpay.storage import StateStore  # noqa: E402
from tests.test_v160 import wait_for  # noqa: E402
from tests.test_v161 import OldTopicsBase  # noqa: E402


class RunnerLoopStartedTest(unittest.TestCase):
    def test_event_loop_starts_runner_loop_before_listen(self):
        order: list[str] = []

        class FakeRunner:
            def __init__(self, account):
                self.account = account

            def loop(self):
                order.append("loop")

            def listen(self, requests_delay=6.0):
                order.append("listen")
                yield SimpleNamespace(kind="event")

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = Config.load(base / "configs" / "config.json")
            engine = FunPayEngine(
                config, base, StateStore(base / "storage" / "state.json"),
                lambda *a, **kw: None)
            engine.account = SimpleNamespace(username="Scaryseller", id=777)

            def handle(event):
                order.append("handle")
                engine._stop.set()

            engine.handler = SimpleNamespace(handle=handle)
            fake_api = SimpleNamespace(Runner=FakeRunner)
            with mock.patch.object(engine_module, "load_funpay_api",
                                   return_value=fake_api):
                engine._event_loop()
            # loop() запущен отдельным потоком до listen(): очередь
            # Runner обрабатывается, send_message/get_updates не висят.
            self.assertTrue(wait_for(lambda: order[:1] == ["loop"]))
            self.assertEqual(order, ["loop", "listen", "handle"])


class OutgoingFromTopicTest(OldTopicsBase):
    def test_old_topic_message_sent_and_logged(self):
        message = self.tg_message("г", 398209,
                                  title="v1nbrownn (113813858)")
        with self.assertLogs("spacefunpay.chat_sync", level="INFO") as logs:
            self.assertTrue(self.sync.handle_telegram_message(message))
            self.assertTrue(wait_for(
                lambda: self.engine.handler.sent
                and self.engine.handler.sent[-1] == (113813858, "г")))
            # Лог успеха пишется после отправки — дожидаемся его.
            self.assertTrue(wait_for(lambda: any(
                "отправлено покупателю в FunPay-чат 113813858" in line
                for line in logs.output)))
        self.assertEqual(self.sync.threads, {"113813858": 398209})

    def test_known_topic_message_sent(self):
        self.sync.threads["42"] = 555
        self.sync._chat_names["42"] = "Buyer"
        self.assertTrue(self.sync.handle_telegram_message(
            self.tg_message("привет", 555, title="Buyer (42)")))
        self.assertTrue(wait_for(
            lambda: self.engine.handler.sent
            and self.engine.handler.sent[-1] == (42, "привет")))

    def test_outgoing_not_blocked_by_incoming_pool_or_chat_lock(self):
        # Все воркеры входящего пула заняты, замок чата входящей стороны
        # удержан другим потоком — ответ из темы всё равно уходит сразу.
        release = threading.Event()
        for _ in range(8):
            self.sync._pool.submit(release.wait)
        lock = self.sync._chat_lock("42")
        held = threading.Event()

        def hold_lock():
            with lock:
                held.set()
                release.wait(5)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(2))
        try:
            self.sync.threads["42"] = 555
            started = time.monotonic()
            self.assertTrue(self.sync.handle_telegram_message(
                self.tg_message("срочно", 555, title="Buyer (42)")))
            self.assertTrue(wait_for(
                lambda: self.engine.handler.sent
                and self.engine.handler.sent[-1] == (42, "срочно"),
                timeout=2.0))
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            release.set()
            holder.join(2)

    def test_send_failure_replies_in_topic_with_reason(self):
        def boom(chat_id, text, watermark=True):
            raise RuntimeError("Нельзя отправлять сообщения слишком часто.")

        self.engine.handler.send_to_buyer = boom
        self.sync.threads["42"] = 555
        with self.assertLogs("spacefunpay.chat_sync", level="WARNING"):
            self.assertTrue(self.sync.handle_telegram_message(
                self.tg_message("привет", 555, title="Buyer (42)")))
            self.assertTrue(wait_for(lambda: any(
                "не отправилось" in m.text and "слишком часто" in m.text
                for m in self.main_bot.sent)))

    def test_handler_missing_replies_in_topic(self):
        self.engine.handler = None
        self.sync.threads["42"] = 555
        with self.assertLogs("spacefunpay.chat_sync", level="WARNING"):
            self.assertTrue(self.sync.handle_telegram_message(
                self.tg_message("привет", 555, title="Buyer (42)")))
            self.assertTrue(wait_for(lambda: any(
                "FunPay не подключён" in m.text
                for m in self.main_bot.sent)))


if __name__ == "__main__":
    unittest.main()
