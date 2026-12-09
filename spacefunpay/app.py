"""Точка сборки SpaceFunPay: конфиг + движок FunPay + Telegram-панель.

Порядок запуска важен для установки «одной командой»: сначала поднимается
Telegram-бот (ему нужны только токен и ID админа из установщика), движок
FunPay стартует только если golden_key уже задан. Если не задан — админ
проходит мастер настройки в Telegram, и движок запускается оттуда.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import signal
import sys
import threading
from pathlib import Path

from . import __version__
from .cardinal_compat import ShortExternalLogFilter, TokenMaskingFilter
from .chat_sync import OLD_PLUGIN_UUID, ChatSyncService
from .config import Config
from .engine import FunPayEngine
from .native_modules import NativeModules
from .plugins import PluginContext, PluginManager
from .schedules import Scheduler
from .storage import StateStore
from .telegram_bot import TelegramPanel
from .updater import BotUpdater

logger = logging.getLogger("spacefunpay")


def setup_logging(base_dir: Path) -> None:
    log_dir = base_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "spacefunpay.log", maxBytes=5 * 1024 * 1024, backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    # Токены Telegram-ботов (в т.ч. ботов плагинов) в логи не попадают.
    for handler in (console, file_handler):
        handler.addFilter(TokenMaskingFilter())
        handler.addFilter(ShortExternalLogFilter())
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers = [console, file_handler]


class SpaceFunPayApp:
    def __init__(self, base_dir: str | Path, config_path: str | Path | None = None):
        self.base_dir = Path(base_dir).resolve()
        self.config = Config.load(config_path or self.base_dir / "configs" / "config.json")
        self.state = StateStore(self.base_dir / "storage" / "state.json")

        self.panel: TelegramPanel | None = None

        def notifier(text: str, funpay_chat_id=None, kind=None,
                     order_id=None) -> None:
            if self.panel is not None:
                self.panel.notify(text, funpay_chat_id=funpay_chat_id,
                                  kind=kind, order_id=order_id)
            else:
                logger.info("Уведомление: %s", text)

        self._notifier = notifier
        plugin_context = PluginContext(
            config=self.config, notify_telegram=notifier,
            base_dir=self.base_dir)
        # Нативная синхронизация чатов: данные старого плагина Chat Sync
        # подхватываются при загрузке, сам плагин отключается ниже, чтобы
        # не было дублей сообщений.
        self.chat_sync = ChatSyncService(self.base_dir, self.config)
        self.chat_sync.load()
        plugin_context.chat_sync = self.chat_sync
        self._disable_old_chat_sync_plugin()
        self.plugins = PluginManager(
            self.base_dir / "plugins", plugin_context,
            disabled=lambda: [str(x) for x in
                              self.config.section("plugins").get("disabled") or []])
        self.engine = FunPayEngine(
            self.config, self.base_dir, self.state, notifier, self.plugins,
            chat_sync=self.chat_sync,
        )
        self.chat_sync.engine = self.engine
        # Встроенные модули (бывшие плагины): напоминания, авто-возврат,
        # SRAS, демпинг. События им отдаёт движок, настройки — панель.
        self.native = NativeModules(self.base_dir, self.config, notifier)
        self.native.engine = self.engine
        # Уведомления демпинга (какой лот изменил и почему, ставки СБП)
        # — в General синк-группы; без группы фолбэк в личку админу.
        self.native.group_notify = self.chat_sync.send_to_general
        self.engine.handler.native = self.native
        plugin_context.engine = self.engine
        self.updater = BotUpdater(self.base_dir)
        # Аргументы повторного запуска после обновления из Telegram:
        # тот же интерпретатор (venv), тот же main.py, та же папка.
        # main() дописывает сюда --config, если он был задан.
        self.restart_argv = [
            sys.executable, str(self.base_dir / "main.py"),
            "--base-dir", str(self.base_dir),
        ]
        self._stop_requested = threading.Event()
        self.panel = TelegramPanel(
            self.config, self.base_dir, self.state, self.engine, self.plugins,
            updater=self.updater, restart_argv=self.restart_argv,
            on_stop=self.request_stop, chat_sync=self.chat_sync,
            native=self.native,
        )
        self.chat_sync._main_bot_getter = lambda: self.panel.bot
        self.scheduler = Scheduler(self.config)
        plugin_context.panel = self.panel

    def _disable_old_chat_sync_plugin(self) -> None:
        """Старый compat-плагин Chat Sync больше не загружается.

        Его функционал теперь встроен (раздел «Синхронизация чатов»),
        данные уже перенесены в storage/chat_sync. Файл плагина не
        удаляем — только помечаем отключённым в конфиге, чтобы не было
        дублей сообщений в темах. Если встроенная синхронизация
        выключена, плагин не трогаем: его можно включить как раньше
        (PluginManager всё равно блокирует его при включённой нативной).
        """
        if not self.chat_sync.enabled:
            return
        plugins_dir = self.base_dir / "plugins"
        if not plugins_dir.is_dir():
            return
        disabled = [str(x) for x in
                    self.config.section("plugins").get("disabled") or []]
        changed = False
        for path in sorted(plugins_dir.glob("*.py")):
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if OLD_PLUGIN_UUID in source and path.stem not in disabled:
                disabled.append(path.stem)
                changed = True
                logger.info(
                    "Старый плагин Chat Sync (%s) отключён: синхронизация "
                    "чатов теперь встроена в SpaceFunPay", path.name)
        if changed:
            self.config.section("plugins")["disabled"] = disabled
            try:
                self.config.save()
            except OSError:
                logger.warning("Не удалось сохранить отключение старого "
                               "плагина Chat Sync в конфиг")

    def request_stop(self) -> None:
        """Остановка из Telegram-панели: корректное завершение процесса.

        systemd-юнит с Restart=on-failure не перезапустит бота после
        чистого выхода с кодом 0 — это и нужно кнопке «Остановить».
        """
        self._stop_requested.set()

    def run(self) -> int:
        setup_logging(self.base_dir)
        logger.info("🪐 SpaceFunPay %s запускается", __version__)
        # Сигналы — сразу: SIGTERM во время запуска тоже должен
        # останавливать процесс, а не убиваться systemd через 90 сек.
        stop_event = self._stop_requested

        def _signal_handler(signum, frame):  # noqa: ANN001
            logger.info("Получен сигнал %s, останавливаюсь", signum)
            stop_event.set()

        signal.signal(signal.SIGTERM, _signal_handler)
        signal.signal(signal.SIGINT, _signal_handler)
        for name in ("configs", "storage", "goods", "logs", "plugins"):
            (self.base_dir / name).mkdir(parents=True, exist_ok=True)

        if not self.config.telegram_token or not self.config.admin_ids:
            print(
                "SpaceFunPay: не заданы токен Telegram-бота и/или ID админа.\n"
                "Запустите установщик (install.sh) — он спросит только эти две вещи, "
                "дальше всё настраивается в Telegram-боте.",
                file=sys.stderr,
            )
            return 2

        self.state.mark_started()
        # Плагины Cardinal пишут storage/plugins/<UUID>/ относительным
        # путём — процесс живёт в папке установки.
        try:
            os.chdir(self.base_dir)
        except OSError:
            pass
        assert self.panel is not None
        # Сначала создаём Telegram-бота (плагинам Cardinal он нужен при
        # инициализации) и сразу запускаем панель: загрузка плагинов с
        # их сетевой инициализацией (доп-боты Chat Sync) идёт в фоне и
        # не задерживает /menu на секунды.
        self.panel.prepare()
        self.panel.start_polling()
        # Доп-боты синхронизации инициализируются по сети в фоне.
        self.chat_sync.start_background()
        self.native.start()
        threading.Thread(target=self._schedule_loop,
                         name="spacefunpay-schedules", daemon=True).start()
        self.plugins.load_async()

        if self.config.golden_key:
            ok, message = self.engine.start()
            if not ok:
                # Ошибка попадёт в единственное стартовое сообщение
                # (greet_admins читает engine.last_error), отдельным
                # уведомлением админа не дёргаем.
                logger.error("FunPay не подключился: %s", message)
        else:
            logger.info("golden_key не задан — жду мастера настройки в Telegram")

        # Одно стартовое сообщение: версия, аккаунт, /menu и отчёт
        # об обновлении, если запуск после обновления кнопкой.
        self.panel.greet_admins()
        stop_event.wait()

        self.shutdown()
        logger.info("SpaceFunPay остановлен")
        # Не-демонные потоки пулов (telebot worker pool, executor-ы
        # плагинов/синка) иначе держат процесс до SIGKILL от systemd
        # через 90 сек. Вся очистка выше уже сделана — выходим сразу.
        logging.shutdown()
        os._exit(0)

    def _schedule_loop(self) -> None:
        """Расписания приложения: сверка лотов и отправка бэкапа.

        Остальные циклы (демпинг, ставки СБП, поднятие, режим торговли)
        смотрят свои расписания сами; здесь только те, у кого нет
        собственного цикла. Дефолт обоих — выключено, время задаёт
        Maxim в «⏰ Время».
        """
        while not self._stop_requested.wait(20):
            try:
                if self.scheduler.due("lots_scan") \
                        and self.engine.account is not None:
                    self.scheduler.due_and_mark("lots_scan")
                    if not self.engine.lots_scan_running:
                        ok, message = self.engine.start_lots_scan()
                        logger.info("Сверка лотов по расписанию: %s",
                                    message if ok else
                                    f"не запустилась ({message})")
                if self.scheduler.due_and_mark("backup"):
                    self._send_scheduled_backup()
            except Exception:  # noqa: BLE001 - расписание не роняет бота
                logger.exception("Ошибка цикла расписаний")

    def _send_scheduled_backup(self) -> None:
        from .backup import create_backup

        try:
            data = create_backup(self.base_dir)
        except Exception:
            logger.exception("Бэкап по расписанию не создался")
            return
        sent = 0
        for admin_id in self.config.admin_ids:
            try:
                self.panel._send_document(
                    admin_id, "spacefunpay-backup.zip", data,
                    caption="🗄 Бэкап SpaceFunPay по расписанию")
                sent += 1
            except Exception:
                logger.exception("Бэкап по расписанию не ушёл админу %s",
                                 admin_id)
        logger.info("Бэкап по расписанию отправлен админам: %s", sent)

    def shutdown(self) -> None:
        """Остановка всех подсистем без ожидания долгих потоков."""
        for stop in (self.engine.stop, self.native.shutdown,
                     self.chat_sync.shutdown,
                     self.plugins.shutdown, self.panel.stop):
            try:
                stop()
            except Exception:  # noqa: BLE001 - остановка не должна висеть
                logger.debug("Ошибка при остановке %s", stop,
                             exc_info=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spacefunpay", description="SpaceFunPay — бот автоматизации FunPay")
    parser.add_argument("--base-dir", default=".",
                        help="папка установки (configs/, goods/, storage/ внутри неё)")
    parser.add_argument("--config", default=None,
                        help="путь к config.json (по умолчанию <base-dir>/configs/config.json)")
    args = parser.parse_args(argv)
    app = SpaceFunPayApp(args.base_dir, args.config)
    if args.config:
        # Сохраняем --config, чтобы перезапуск после обновления
        # поднялся ровно с тем же конфигом.
        app.restart_argv += ["--config", str(Path(args.config).resolve())]
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
