"""Плагины SpaceFunPay: файлы ``plugins/*.py`` с функциями-хуками.

Хуки: on_start, on_new_order, on_delivery, on_new_message,
on_order_status, on_review, on_raise. Метаданные для панели —
словарь ``__plugin__`` или константы NAME/DESCRIPTION/VERSION/AUTHOR.

Плагины ставятся файлом .py прямо из Telegram-панели, там же включаются,
выключаются (конфиг ``plugins.disabled``), удаляются и перезагружаются
без рестарта сервиса. Упавший плагин не роняет бота.

Внимание: плагин — код с полным доступом к аккаунту и серверу.
Ставьте только плагины, которым доверяете.
"""
from __future__ import annotations

import importlib.util
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("spacefunpay.plugins")

HOOKS = (
    "on_start", "on_new_order", "on_delivery", "on_new_message",
    "on_order_status", "on_review", "on_raise",
)
_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")


@dataclass
class PluginContext:
    config: Any
    account: Any = None
    send_funpay_message: Callable[[Any, str], Any] | None = None
    notify_telegram: Callable[[str], Any] | None = None
    logger: logging.Logger = logger


@dataclass
class PluginInfo:
    stem: str
    name: str = ""
    description: str = ""
    version: str = ""
    author: str = ""
    hooks: list[str] = field(default_factory=list)
    enabled: bool = True
    loaded: bool = False
    error: str = ""

    @property
    def title(self) -> str:
        return self.name or self.stem


class PluginManager:
    def __init__(self, plugins_dir: str | Path, context: PluginContext,
                 disabled: Callable[[], list[str]] | None = None):
        self.plugins_dir = Path(plugins_dir)
        self.context = context
        self._disabled = disabled or (lambda: [])
        self.plugins: list[tuple[str, Any]] = []
        self.infos: dict[str, PluginInfo] = {}

    def load(self) -> list[str]:
        """Загрузить включённые plugins/*.py. Возвращает имена загруженных."""
        self.plugins = []
        self.infos = {}
        if not self.plugins_dir.is_dir():
            return []
        disabled = {str(name) for name in self._disabled()}
        for path in sorted(self.plugins_dir.glob("*.py")):
            if path.name.startswith("_"):
                continue
            # Файл с "# noplug" в первой строке не загружается (как у Cardinal).
            try:
                first_line = path.read_text(
                    encoding="utf-8", errors="replace").splitlines()[:1]
            except OSError:
                first_line = []
            if first_line and first_line[0].strip() == "# noplug":
                continue
            info = PluginInfo(stem=path.stem, enabled=path.stem not in disabled)
            self.infos[path.stem] = info
            if not info.enabled:
                self._fill_metadata_from_source(path, info)
                continue
            try:
                module = self._import(path)
            except Exception as exc:  # noqa: BLE001
                info.error = str(exc)
                logger.exception("Плагин %s не загрузился", path.name)
                continue
            self._fill_metadata(module, info)
            if not info.hooks:
                info.error = "нет ни одного хука"
                logger.warning("Плагин %s: нет ни одного хука", path.name)
                continue
            info.loaded = True
            self.plugins.append((path.stem, module))
            logger.info("Плагин загружен: %s (хуки: %s)", path.stem, ", ".join(info.hooks))
        return [name for name, _ in self.plugins]

    def reload(self) -> list[str]:
        return self.load()

    def _import(self, path: Path) -> Any:
        spec = importlib.util.spec_from_file_location(
            f"spacefunpay_plugin_{path.stem}", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"не удалось прочитать {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _fill_metadata(self, module: Any, info: PluginInfo) -> None:
        meta = getattr(module, "__plugin__", None)
        if isinstance(meta, dict):
            info.name = str(meta.get("name") or "")
            info.description = str(meta.get("description") or "")
            info.version = str(meta.get("version") or "")
            info.author = str(meta.get("author") or "")
        info.name = info.name or str(getattr(module, "NAME", "") or "")
        info.description = info.description or str(getattr(module, "DESCRIPTION", "") or "")
        info.version = info.version or str(getattr(module, "VERSION", "") or "")
        info.author = info.author or str(getattr(module, "AUTHOR", "") or "")
        if not info.description:
            doc = (getattr(module, "__doc__", "") or "").strip()
            if doc:
                info.description = doc.splitlines()[0].strip()
        info.hooks = [n for n in HOOKS if callable(getattr(module, n, None))]

    def _fill_metadata_from_source(self, path: Path, info: PluginInfo) -> None:
        """Метаданные выключенного плагина без выполнения его кода."""
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        for attr, field_name in (("NAME", "name"), ("DESCRIPTION", "description"),
                                 ("VERSION", "version"), ("AUTHOR", "author")):
            match = re.search(rf"^{attr}\s*=\s*[\"']([^\"']*)[\"']", source, re.M)
            if match:
                setattr(info, field_name, match.group(1))
        info.hooks = [n for n in HOOKS if re.search(rf"^def {n}\s*\(", source, re.M)]

    def list_plugins(self) -> list[PluginInfo]:
        if not self.infos and self.plugins_dir.is_dir():
            self.load()
        return [self.infos[name] for name in sorted(self.infos)]

    def install(self, filename: str, data: bytes) -> tuple[bool, str]:
        """Установить/обновить плагин из присланного файла .py."""
        name = Path(str(filename or "")).name
        if not name.endswith(".py"):
            return False, "Плагин должен быть файлом .py."
        stem = name[:-3]
        if not _PLUGIN_NAME_RE.match(stem) or stem.startswith("_"):
            return False, ("Имя файла плагина: только латинские буквы, цифры, "
                           "«_» и «-», не начинается с «_».")
        if len(data) > 1_000_000:
            return False, "Файл плагина больше 1 МБ — не похоже на плагин."
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError:
            return False, "Файл плагина должен быть текстом в UTF-8."
        try:
            compile(source, name, "exec")
        except SyntaxError as exc:
            return False, f"Синтаксическая ошибка в плагине: {exc}"
        if not any(re.search(rf"^def {hook}\s*\(", source, re.M) for hook in HOOKS):
            return False, ("В файле нет ни одного хука SpaceFunPay "
                           f"({', '.join(HOOKS)}).")
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        path = self.plugins_dir / name
        existed = path.exists()
        path.write_text(source, encoding="utf-8")
        loaded = self.reload()
        info = self.infos.get(stem)
        if info is not None and info.error:
            return False, (f"Плагин записан, но не загрузился: {info.error}. "
                           "Проверьте код и перезагрузите плагины.")
        if stem not in loaded:
            return True, (f"Плагин «{stem}» установлен, но сейчас выключен — "
                          "включите его в списке плагинов.")
        return True, (f"Плагин «{stem}» {'обновлён' if existed else 'установлен'} "
                      "и загружен.")

    def delete(self, stem: str) -> tuple[bool, str]:
        if not _PLUGIN_NAME_RE.match(str(stem)):
            return False, "Некорректное имя плагина."
        path = self.plugins_dir / f"{stem}.py"
        if not path.is_file():
            return False, f"Плагина «{stem}» нет на диске."
        path.unlink()
        self.reload()
        return True, f"Плагин «{stem}» удалён."

    def emit(self, hook: str, *args: Any) -> None:
        for name, module in self.plugins:
            func = getattr(module, hook, None)
            if not callable(func):
                continue
            try:
                func(self.context, *args)
            except Exception:
                logger.exception("Плагин %s упал в хуке %s", name, hook)
