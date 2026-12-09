"""Обновление SpaceFunPay с GitHub и перезапуск процесса.

Логика отделена от Telegram-панели: панель только показывает экраны и
дёргает методы отсюда. Все внешние команды идут через инъектируемый
``runner`` (по умолчанию ``subprocess.run``), поэтому тесты гоняют
проверку/обновление на фейковом git, не трогая сеть и не перезапуская
процесс.

Безопасность обновления:

- только ``git pull --ff-only`` — никакого ``reset --hard``;
- грязное дерево (изменённые трекаемые файлы) останавливает обновление
  до pull;
- конфиги/товары/данные/плагины лежат в .gitignore, pull их не трогает;
- при любой ошибке (сеть, расхождение веток, pip, FunPayAPI) бот НЕ
  перезапускается и продолжает работать на текущем коде.

Перезапуск — ``os.execv`` того же интерпретатора с теми же аргументами:
PID сохраняется, поэтому systemd продолжает супервизить тот же процесс,
Docker-контейнер не завершается, а прав root/sudo не нужно — работает
одинаково от root, от обычного пользователя и при ручном запуске.
Код при этом перечитывается с диска, то есть подхватывается именно
новая версия после pull.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from . import __version__

logger = logging.getLogger("spacefunpay.updater")

# runner(argv, cwd, timeout) -> объект с returncode/stdout/stderr
Runner = Callable[[list[str], Path, float], Any]
Progress = Callable[[str], None]


def _default_runner(argv: list[str], cwd: Path, timeout: float) -> Any:
    return subprocess.run(
        argv, cwd=str(cwd), timeout=timeout,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


@dataclass
class CommitInfo:
    sha: str
    date: str = ""
    subject: str = ""

    @property
    def short(self) -> str:
        return self.sha[:7] if self.sha else "—"

    def describe(self) -> str:
        text = self.short
        if self.date:
            text += f" · {self.date[:10]}"
        if self.subject:
            text += f" · {self.subject}"
        return text


@dataclass
class UpdateCheck:
    is_git: bool
    current: CommitInfo | None = None
    behind: int = 0
    commits: list[CommitInfo] = field(default_factory=list)
    error: str | None = None

    @property
    def has_updates(self) -> bool:
        return self.error is None and self.behind > 0


@dataclass
class UpdateResult:
    success: bool
    from_commit: str = ""
    to_commit: str = ""
    error: str | None = None
    steps: list[str] = field(default_factory=list)
    version: str = ""  # версия нового кода на диске после pull


class BotUpdater:
    """Проверка и установка обновлений из git-репозитория установки."""

    def __init__(
        self,
        base_dir: str | Path,
        runner: Runner | None = None,
        version: str = __version__,
        branch: str = "main",
        remote: str = "origin",
    ):
        self.base_dir = Path(base_dir)
        self.runner = runner or _default_runner
        self.version = version
        self.branch = branch
        self.remote = remote

    # ------------------------------------------------------------ команды
    def _run(self, argv: list[str], timeout: float = 60.0) -> Any:
        logger.info("updater: %s", " ".join(argv))
        return self.runner(argv, self.base_dir, timeout)

    def _git(self, *args: str, timeout: float = 60.0) -> Any:
        return self._run(["git", "-C", str(self.base_dir), *args], timeout)

    @staticmethod
    def _out(result: Any) -> str:
        return (getattr(result, "stdout", "") or "").strip()

    @staticmethod
    def _err(result: Any) -> str:
        text = (getattr(result, "stderr", "") or "").strip()
        return text.splitlines()[-1] if text else f"код {getattr(result, 'returncode', '?')}"

    # ------------------------------------------------------------ состояние
    def is_git_repo(self) -> bool:
        if not (self.base_dir / ".git").exists():
            return False
        try:
            result = self._git("rev-parse", "--is-inside-work-tree", timeout=15)
        except Exception:
            return False
        return result.returncode == 0 and self._out(result) == "true"

    def current_commit(self) -> CommitInfo | None:
        try:
            result = self._git(
                "log", "-1", "--format=%H%x09%cI%x09%s", timeout=15)
        except Exception:
            return None
        if result.returncode != 0 or not self._out(result):
            return None
        return self._parse_commit(self._out(result).splitlines()[0])

    @staticmethod
    def _parse_commit(line: str) -> CommitInfo:
        parts = line.split("\t", 2)
        sha = parts[0].strip()
        date = parts[1].strip() if len(parts) > 1 else ""
        subject = parts[2].strip() if len(parts) > 2 else ""
        return CommitInfo(sha=sha, date=date, subject=subject)

    # ------------------------------------------------------------ проверка
    def check_updates(self) -> UpdateCheck:
        """git fetch + сколько коммитов позади origin/main. Read-only."""
        if not self.is_git_repo():
            return UpdateCheck(
                is_git=False,
                error=("Папка установки — не git-репозиторий, поэтому "
                        "обновление из бота недоступно. Обновитесь одной "
                        "командой установщика на сервере."),
            )
        current = self.current_commit()
        try:
            fetch = self._git("fetch", self.remote, self.branch, timeout=90)
        except Exception as exc:  # сеть, таймаут, нет git в PATH
            return UpdateCheck(is_git=True, current=current,
                               error=f"Не удалось связаться с GitHub: {exc}")
        if fetch.returncode != 0:
            return UpdateCheck(
                is_git=True, current=current,
                error=f"Не удалось проверить обновления на GitHub: {self._err(fetch)}")

        count = self._git(
            "rev-list", "--count", f"HEAD..{self.remote}/{self.branch}", timeout=30)
        if count.returncode != 0:
            return UpdateCheck(is_git=True, current=current,
                               error=f"Не удалось сравнить версии: {self._err(count)}")
        try:
            behind = int(self._out(count) or "0")
        except ValueError:
            behind = 0

        commits: list[CommitInfo] = []
        if behind > 0:
            log = self._git(
                "log", "--format=%H%x09%cI%x09%s", "-5",
                f"HEAD..{self.remote}/{self.branch}", timeout=30)
            if log.returncode == 0:
                commits = [self._parse_commit(line)
                           for line in self._out(log).splitlines() if line.strip()]
        return UpdateCheck(is_git=True, current=current, behind=behind, commits=commits)

    # ------------------------------------------------------------ обновление
    def perform_update(self, progress: Progress | None = None) -> UpdateResult:
        """pull --ff-only → зависимости → FunPayAPI.

        Перезапуск сюда НЕ входит: панель после успеха пишет
        update_pending и зовёт schedule_restart. При ошибке на любом
        шаге возвращаем success=False — перезапускаться нельзя.
        """
        steps: list[str] = []

        def say(text: str) -> None:
            steps.append(text)
            if progress is not None:
                try:
                    progress(text)
                except Exception:
                    logger.exception("Не удалось отправить прогресс обновления")

        if not self.is_git_repo():
            return UpdateResult(
                success=False, steps=steps,
                error=("Папка установки — не git-репозиторий. Обновитесь "
                       "одной командой установщика на сервере."))

        current = self.current_commit()
        from_commit = current.sha if current else ""

        # Грязное дерево: изменённые трекаемые файлы. Неотслеживаемые
        # (конфиги, товары, данные — они в .gitignore) не считаем.
        try:
            status = self._git("status", "--porcelain", "--untracked-files=no",
                               timeout=30)
        except Exception as exc:
            return UpdateResult(False, from_commit, "", f"git status: {exc}", steps)
        if status.returncode != 0:
            return UpdateResult(False, from_commit, "",
                                f"Не удалось проверить состояние файлов: {self._err(status)}",
                                steps)
        if self._out(status):
            dirty = ", ".join(
                line[3:] for line in self._out(status).splitlines()[:5])
            return UpdateResult(
                False, from_commit, "",
                ("На сервере есть изменённые вручную файлы кода "
                 f"({dirty}), обновление остановлено, чтобы ничего не "
                 "затереть. Верните файлы к исходным на сервере и "
                 "попробуйте ещё раз. Бот продолжает работать."),
                steps)

        say("⬇️ Скачиваю обновление с GitHub…")
        try:
            pull = self._git("pull", "--ff-only", self.remote, self.branch,
                             timeout=180)
        except Exception as exc:
            return UpdateResult(False, from_commit, "",
                                f"Не удалось скачать обновление: {exc}", steps)
        if pull.returncode != 0:
            return UpdateResult(
                False, from_commit, "",
                ("Обновление не применилось (сеть или ветки разошлись): "
                 f"{self._err(pull)}. Бот продолжает работать на старой версии."),
                steps)

        new_current = self.current_commit()
        to_commit = new_current.sha if new_current else ""

        pip = self._venv_pip()
        if pip is not None and (self.base_dir / "requirements.txt").exists():
            say("📦 Обновляю Python-зависимости…")
            try:
                result = self._run(
                    [str(pip), "install", "-r", "requirements.txt"], timeout=600)
            except Exception as exc:
                return UpdateResult(False, from_commit, to_commit,
                                    f"Зависимости не обновились: {exc}", steps)
            if result.returncode != 0:
                return UpdateResult(
                    False, from_commit, to_commit,
                    ("Код скачан, но зависимости не установились: "
                     f"{self._err(result)}. Бот НЕ перезапущен и работает "
                     "на старом коде; после починки нажмите "
                     "«Просто перезапустить»."), steps)

        fetch_script = self.base_dir / "scripts" / "fetch_funpayapi.sh"
        if fetch_script.exists():
            say("🔌 Обновляю библиотеку FunPayAPI…")
            try:
                result = self._run(["bash", str(fetch_script)], timeout=300)
            except Exception as exc:
                return UpdateResult(False, from_commit, to_commit,
                                    f"FunPayAPI не обновилась: {exc}", steps)
            if result.returncode != 0:
                return UpdateResult(
                    False, from_commit, to_commit,
                    ("Код скачан, но FunPayAPI не обновилась: "
                     f"{self._err(result)}. Бот НЕ перезапущен и работает "
                     "на старом коде; после починки нажмите "
                     "«Просто перезапустить»."), steps)

        say("✅ Обновление скачано, перезапускаю бота…")
        return UpdateResult(True, from_commit, to_commit, None, steps,
                            version=self.version_on_disk())

    def version_on_disk(self) -> str:
        """__version__ из кода на диске (после pull это уже новая версия)."""
        init_file = self.base_dir / "spacefunpay" / "__init__.py"
        try:
            match = re.search(r'__version__\s*=\s*"([^"]+)"',
                              init_file.read_text(encoding="utf-8"))
        except OSError:
            return self.version
        return match.group(1) if match else self.version

    def _venv_pip(self) -> Path | None:
        for candidate in (self.base_dir / "venv" / "bin" / "pip",
                          self.base_dir / "venv" / "Scripts" / "pip.exe"):
            if candidate.exists():
                return candidate
        return None

    # ------------------------------------------------- pending после рестарта
    @property
    def pending_path(self) -> Path:
        return self.base_dir / "storage" / "update_pending.json"

    def write_pending(self, chat_id: int, from_commit: str, to_commit: str,
                      version: str | None = None) -> Path:
        self.pending_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "chat_id": int(chat_id),
            "from_commit": from_commit,
            "to_commit": to_commit,
            "version": version or self.version,
        }
        tmp = self.pending_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.pending_path)
        return self.pending_path

    def read_and_clear_pending(self) -> dict[str, Any] | None:
        if not self.pending_path.exists():
            return None
        try:
            payload = json.loads(self.pending_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("Битый update_pending.json, удаляю")
            payload = None
        try:
            self.pending_path.unlink()
        except OSError:
            pass
        return payload if isinstance(payload, dict) else None

    # ------------------------------------------------------------ перезапуск
    def restart_argv(self, launch_argv: Sequence[str] | None = None) -> list[str]:
        """Аргументы повторного запуска: тот же интерпретатор, тот же main.py."""
        if launch_argv:
            return [str(a) for a in launch_argv]
        return [sys.executable, str(self.base_dir / "main.py"),
                "--base-dir", str(self.base_dir)]

    def restart_process(
        self,
        launch_argv: Sequence[str] | None = None,
        execv: Callable[[str, list[str]], Any] | None = None,
    ) -> None:
        """Заменить текущий процесс новым с тем же PID (os.execv)."""
        argv = self.restart_argv(launch_argv)
        logger.info("Перезапуск через execv: %s", " ".join(argv))
        # Сбрасываем буферы логов/консоли, чтобы ничего не потерялось.
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        (execv or os.execv)(argv[0], argv)

    def schedule_restart(
        self,
        launch_argv: Sequence[str] | None = None,
        delay: float = 1.5,
        execv: Callable[[str, list[str]], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> threading.Thread:
        """Перезапуск через короткую задержку — успеть отправить сообщение."""
        def _work() -> None:
            sleep(delay)
            try:
                self.restart_process(launch_argv, execv=execv)
            except Exception:
                logger.exception(
                    "execv не сработал; процесс продолжит работу на старом "
                    "коде, перезапустите сервис вручную")

        thread = threading.Thread(target=_work, name="spacefunpay-restart",
                                  daemon=True)
        thread.start()
        return thread
