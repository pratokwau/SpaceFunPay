"""Системная информация и логи для панели: версия, аптайм, диск, RAM, хвост лога.

Секреты из логов вырезаются перед отправкой в Telegram: golden_key,
токен бота и пароли прокси не должны светиться даже в чате админа.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import time
from pathlib import Path
from typing import Any, Iterable

_PROCESS_STARTED = time.time()

_SECRET_PATTERNS = [
    re.compile(r"(golden_key[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9_\-]{8,}", re.I),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{20,}\b"),  # токен Telegram-бота
    re.compile(r"((?:https?|socks5h?)://[^:/@\s]+:)[^@\s]+(@)"),
]


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Вырезать секреты из текста лога."""
    result = str(text or "")
    for secret in secrets:
        if secret and len(str(secret)) >= 6:
            result = result.replace(str(secret), "***")
    result = _SECRET_PATTERNS[0].sub(r"\1***", result)
    result = _SECRET_PATTERNS[1].sub("***", result)
    result = _SECRET_PATTERNS[2].sub(r"\1***\2", result)
    return result


def tail_log(base_dir: str | Path, lines: int = 40,
             secrets: Iterable[str] = ()) -> str:
    """Последние строки logs/spacefunpay.log с вырезанными секретами."""
    path = Path(base_dir) / "logs" / "spacefunpay.log"
    if not path.is_file():
        return "Лог-файл пока не создан."
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"Не удалось прочитать лог: {exc}"
    tail = content[-max(1, lines):]
    return redact("\n".join(tail), secrets) or "Лог пуст."


def _human_bytes(value: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            return f"{value:.1f} {unit}" if unit != "Б" else f"{int(value)} Б"
        value /= 1024
    return f"{value:.1f} ТБ"


def _process_rss_bytes() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _system_memory() -> tuple[int, int] | None:
    """(всего, доступно) в байтах из /proc/meminfo."""
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                values[parts[0]] = int(parts[1]) * 1024
        if "MemTotal:" in values and "MemAvailable:" in values:
            return values["MemTotal:"], values["MemAvailable:"]
    except (OSError, ValueError):
        pass
    return None


def format_uptime(seconds: float) -> str:
    seconds = int(max(0, seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} дн")
    if hours or days:
        parts.append(f"{hours} ч")
    parts.append(f"{minutes} мин")
    if not days and not hours:
        parts.append(f"{secs} сек")
    return " ".join(parts)


def system_info(base_dir: str | Path, version: str, commit: str = "") -> dict[str, Any]:
    base = Path(base_dir)
    info: dict[str, Any] = {
        "version": version,
        "commit": commit,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "process_uptime_seconds": time.time() - _PROCESS_STARTED,
        "pid": os.getpid(),
    }
    rss = _process_rss_bytes()
    if rss:
        info["process_rss"] = _human_bytes(rss)
    memory = _system_memory()
    if memory:
        total, available = memory
        info["memory"] = f"свободно {_human_bytes(available)} из {_human_bytes(total)}"
    try:
        usage = shutil.disk_usage(base)
        info["disk"] = (f"свободно {_human_bytes(usage.free)} "
                        f"из {_human_bytes(usage.total)}")
    except OSError:
        pass
    try:
        info["load_average"] = ", ".join(f"{v:.2f}" for v in os.getloadavg())
    except (OSError, AttributeError):
        pass
    return info
