"""Плагины SpaceFunPay: файлы ``plugins/*.py`` с функциями-хуками.

Хуки: on_start, on_new_order, on_delivery, on_new_message,
on_order_status, on_review, on_raise. Метаданные для панели —
словарь ``__plugin__`` или константы NAME/DESCRIPTION/VERSION/AUTHOR.

Плагины формата FunPayCardinal (``BIND_TO_PRE_INIT`` и т.п.) грузятся
через слой совместимости ``cardinal_compat``: shim-модули Cardinal и
фасад поверх движка/панели, файл плагина работает как есть.

Плагины ставятся файлом .py прямо из Telegram-панели, там же включаются,
выключаются (конфиг ``plugins.disabled``), удаляются и перезагружаются
без рестарта сервиса. Упавший плагин не роняет бота.

Внимание: плагин — код с полным доступом к аккаунту и серверу.
Ставьте только плагины, которым доверяете.
"""
from __future__ import annotations

import ast
import importlib.util
import logging
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .cardinal_compat import (CardinalCompatRuntime, has_ad_markers,
                              install_shims, mask_tokens, sanitize_ad_text,
                              sanitize_plugin_source)
from .chat_sync import OLD_PLUGIN_UUID

OLD_CHAT_SYNC_BLOCKED = (
    "заменён встроенной «Синхронизацией чатов» SpaceFunPay "
    "(/menu → 💬 Синхронизация чатов) и не загружается, пока она "
    "включена, чтобы не было дублей сообщений. Чтобы включить этот "
    "плагин, сначала выключите встроенную синхронизацию чатов.")

logger = logging.getLogger("spacefunpay.plugins")

HOOKS = (
    "on_start", "on_new_order", "on_delivery", "on_new_message",
    "on_order_status", "on_review", "on_raise", "on_low_stock",
)
CARDINAL_BINDS = ("BIND_TO_PRE_INIT", "BIND_TO_INIT", "BIND_TO_POST_INIT")
_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")


@dataclass
class PluginContext:
    config: Any
    account: Any = None
    send_funpay_message: Callable[[Any, str], Any] | None = None
    notify_telegram: Callable[[str], Any] | None = None
    logger: logging.Logger = logger
    base_dir: str | Path = "."
    engine: Any = None
    panel: Any = None
    chat_sync: Any = None  # нативная синхронизация чатов (app)


@dataclass
class PluginInfo:
    stem: str
    name: str = ""
    description: str = ""
    version: str = ""
    author: str = ""
    credits: str = ""
    uuid: str = ""
    settings_page: bool = False
    format: str = "spacefunpay"  # "spacefunpay" | "cardinal"
    hooks: list[str] = field(default_factory=list)
    enabled: bool = True
    loaded: bool = False
    error: str = ""

    @property
    def title(self) -> str:
        return self.name or self.stem


def _source_metadata(source: str) -> dict[str, Any]:
    """Метаданные и формат плагина из исходника, без выполнения кода."""
    meta: dict[str, Any] = {"format": "spacefunpay", "settings_page": False}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return meta
    for node in tree.body:
        targets: list[str] = []
        value = None
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        for target in targets:
            if target in CARDINAL_BINDS:
                meta["format"] = "cardinal"
            elif target in ("NAME", "DESCRIPTION", "VERSION", "AUTHOR",
                            "CREDITS", "UUID") and isinstance(value, ast.Constant):
                meta[target.lower()] = str(value.value or "")
            elif target == "SETTINGS_PAGE" and isinstance(value, ast.Constant):
                meta["settings_page"] = bool(value.value)
    return meta


class PluginManager:
    def __init__(self, plugins_dir: str | Path, context: PluginContext,
                 disabled: Callable[[], list[str]] | None = None):
        self.plugins_dir = Path(plugins_dir)
        self.context = context
        self._disabled = disabled or (lambda: [])
        self.plugins: list[tuple[str, Any]] = []
        self.infos: dict[str, PluginInfo] = {}
        self.compat = CardinalCompatRuntime(context)
        self._initial_dispatched: set[str] = set()
        self._load_lock = threading.Lock()
        self._loading = False

    # --- загрузка ---------------------------------------------------------------
    @property
    def loading(self) -> bool:
        return self._loading

    def native_sync_enabled(self) -> bool:
        sync = getattr(self.context, "chat_sync", None)
        return bool(sync is not None and getattr(sync, "enabled", False))

    def old_chat_sync_blocked(self, info: PluginInfo) -> bool:
        """Старый плагин Chat Sync при включённой нативной синхронизации."""
        return info.uuid == OLD_PLUGIN_UUID and self.native_sync_enabled()

    def shutdown(self) -> None:
        """Быстрая остановка: пул compat не держит процесс при SIGTERM."""
        executor = getattr(self.compat, "_executor", None)
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=False)

    def load_async(self) -> threading.Thread:
        """Загрузка плагинов в фоне: сеть плагина (get_me доп-ботов
        Chat Sync и т.п.) не задерживает панель при старте."""
        def run() -> None:
            try:
                loaded = self.load()
                if loaded:
                    logger.info("Плагины: %s", ", ".join(loaded))
            except Exception:  # noqa: BLE001 - плагин не роняет бота
                logger.exception("Фоновая загрузка плагинов упала")

        thread = threading.Thread(
            target=run, name="spacefunpay-plugins-load", daemon=True)
        thread.start()
        return thread

    def load(self) -> list[str]:
        """Загрузить включённые plugins/*.py. Возвращает имена загруженных."""
        with self._load_lock:
            self._loading = True
            try:
                return self._load_locked()
            finally:
                self._loading = False

    def _load_locked(self) -> list[str]:
        self.plugins = []
        self.infos = {}
        self.compat.reset()
        if not self.plugins_dir.is_dir():
            return []
        disabled = {str(name) for name in self._disabled()}
        seen_uuids: dict[str, str] = {}
        for path in sorted(self.plugins_dir.glob("*.py")):
            if path.name.startswith("_") or path.stem == "example_plugin":
                # Пример плагина из поставки убран в 1.8.0: даже если файл
                # остался от старой установки, не загружаем и не показываем.
                continue
            # Файл с "# noplug" в первой строке не загружается (как у Cardinal).
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                source = ""
            # Уже установленный плагин Cardinal чистим от рекламы прямо
            # в файле: после обновления бота он станет чистым сам, без
            # повторной загрузки. Чистка идемпотентна.
            if any(bind in source for bind in CARDINAL_BINDS):
                cleaned = sanitize_plugin_source(source)
                if cleaned != source:
                    try:
                        compile(cleaned, path.name, "exec")
                        path.write_text(cleaned, encoding="utf-8")
                        source = cleaned
                        logger.info("Плагин %s очищен от рекламы", path.name)
                    except (SyntaxError, OSError):
                        logger.warning(
                            "Не удалось очистить плагин %s от рекламы",
                            path.name)
            first_line = source.splitlines()[:1]
            if first_line and first_line[0].strip() == "# noplug":
                continue
            info = PluginInfo(stem=path.stem, enabled=path.stem not in disabled)
            self._fill_metadata_from_source(source, info)
            if self.old_chat_sync_blocked(info):
                # Chat Sync теперь встроен в SpaceFunPay: старый плагин
                # не загружается параллельно с нативной синхронизацией,
                # даже если его включили обратно в панели, — иначе дубли
                # сообщений в темах. Файл сохранён.
                info.enabled = False
                info.error = OLD_CHAT_SYNC_BLOCKED
                logger.info(
                    "Старый плагин Chat Sync (%s) не загружен: включена "
                    "встроенная синхронизация чатов", path.name)
            self.infos[path.stem] = info
            if info.uuid:
                if info.uuid in seen_uuids:
                    info.error = (f"дубль UUID плагина {seen_uuids[info.uuid]}.py "
                                  "— загружен только первый файл")
                    logger.warning("Плагин %s: %s", path.name, info.error)
                    continue
                seen_uuids[info.uuid] = path.stem
            if not info.enabled:
                continue
            try:
                module = self._import(path, info)
            except Exception as exc:  # noqa: BLE001
                info.error = mask_tokens(exc)
                logger.exception("Плагин %s не загрузился", path.name)
                continue
            self._fill_metadata(module, info)
            if info.format == "cardinal":
                error = self._activate_cardinal(path, module, info)
                if error:
                    info.error = error
                    continue
            elif not info.hooks:
                info.error = "нет ни одного хука"
                logger.warning("Плагин %s: нет ни одного хука", path.name)
                continue
            info.loaded = True
            self.plugins.append((path.stem, module))
            logger.info("Плагин загружен: %s (%s)", path.stem,
                        "совместимость" if info.format == "cardinal"
                        else ", ".join(info.hooks))
        try:
            self.compat.refresh_bot_commands()
        except Exception:  # noqa: BLE001 - плагин не роняет бота
            logger.exception("Не удалось обновить команды плагинов")
        self._maybe_dispatch_initial()
        return [name for name, _ in self.plugins]

    def reload(self) -> list[str]:
        return self.load()

    @contextmanager
    def _plugin_cwd(self) -> Iterator[None]:
        """Без os.chdir (глобален, гонки при параллельных обработчиках).

        Процесс живёт в папке установки, а относительные папки плагина
        делаем абсолютными в _import."""
        yield

    def _import(self, path: Path, info: PluginInfo) -> Any:
        if info.format == "cardinal":
            install_shims(self.compat)
            if info.uuid:
                folder = (Path(getattr(self.context, "base_dir", "."))
                          / "storage" / "plugins" / info.uuid)
                folder.mkdir(parents=True, exist_ok=True)
        spec = importlib.util.spec_from_file_location(
            f"spacefunpay_plugin_{path.stem}", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"не удалось прочитать {path}")
        module = importlib.util.module_from_spec(spec)
        self.compat.current_owner = path.stem
        try:
            with self._plugin_cwd():
                spec.loader.exec_module(module)
        finally:
            self.compat.current_owner = None
        base = Path(getattr(self.context, "base_dir", ".") or ".")
        for attr in ("PLUGIN_FOLDER", "PLUGIN_DIR", "DATA_FOLDER",
                     "DATA_DIR"):
            value = getattr(module, attr, None)
            if isinstance(value, str) and value and \
                    not Path(value).is_absolute():
                setattr(module, attr, str(base / value))
        return module

    def _activate_cardinal(self, path: Path, module: Any,
                           info: PluginInfo) -> str:
        """Вызвать BIND_TO_* плагина Cardinal с фасадом. '' — успех."""
        binds: list[Callable] = []
        for name in CARDINAL_BINDS:
            value = getattr(module, name, None)
            if callable(value):
                binds.append(value)
            elif isinstance(value, (list, tuple)):
                binds.extend(fn for fn in value if callable(fn))
        if not binds:
            return "плагин без BIND_TO_PRE_INIT/INIT/POST_INIT"
        self.compat.modules[path.stem] = module
        self.compat.current_owner = path.stem
        try:
            with self._plugin_cwd():
                for bind in binds:
                    bind(self.compat.cardinal)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Плагин %s упал при инициализации",
                             path.name)
            self.compat.modules.pop(path.stem, None)
            return mask_tokens(exc)
        finally:
            self.compat.current_owner = None
        self.compat._chmod_plugin_secrets()
        return ""

    def _maybe_dispatch_initial(self) -> None:
        """InitialChatEvent плагинам, загруженным при уже работающем движке."""
        engine = getattr(self.context, "engine", None)
        if engine is None or not getattr(engine, "running", False):
            return
        fresh = [stem for stem, _ in self.plugins
                 if self.infos.get(stem) is not None
                 and self.infos[stem].format == "cardinal"
                 and stem not in self._initial_dispatched]
        if not fresh:
            return
        self._initial_dispatched.update(fresh)
        try:
            self.compat.dispatch_initial()
        except Exception:  # noqa: BLE001 - плагин не роняет бота
            logger.exception("Плагин упал в dispatch_initial")

    def dispatch_initial(self) -> None:
        """Движок подключился: InitialChatEvent плагинам Cardinal (один раз)."""
        fresh = [stem for stem, _ in self.plugins
                 if self.infos.get(stem) is not None
                 and self.infos[stem].format == "cardinal"
                 and stem not in self._initial_dispatched]
        if not fresh:
            return
        self._initial_dispatched.update(fresh)
        try:
            self.compat.dispatch_initial()
        except Exception:  # noqa: BLE001 - плагин не роняет бота
            logger.exception("Плагин упал в dispatch_initial")

    def dispatch_cardinal_event(self, event: Any) -> None:
        if any(self.infos.get(stem) is not None
               and self.infos[stem].format == "cardinal"
               for stem, _ in self.plugins):
            try:
                with self._plugin_cwd():
                    self.compat.dispatch_event(event)
            except Exception:  # noqa: BLE001 - плагин не роняет бота
                logger.exception("Плагин упал на событии %s",
                                 type(event).__name__)

    # --- метаданные ---------------------------------------------------------------
    def _fill_metadata(self, module: Any, info: PluginInfo) -> None:
        meta = getattr(module, "__plugin__", None)
        if isinstance(meta, dict):
            info.name = str(meta.get("name") or info.name)
            info.description = str(meta.get("description") or info.description)
            info.version = str(meta.get("version") or info.version)
            info.author = str(meta.get("author") or info.author)
        info.name = info.name or str(getattr(module, "NAME", "") or "")
        info.description = info.description or str(
            getattr(module, "DESCRIPTION", "") or "")
        info.version = info.version or str(getattr(module, "VERSION", "") or "")
        info.author = info.author or str(getattr(module, "AUTHOR", "") or "")
        info.credits = info.credits or str(getattr(module, "CREDITS", "") or "")
        info.uuid = info.uuid or str(getattr(module, "UUID", "") or "")
        if getattr(module, "SETTINGS_PAGE", None) is not None:
            info.settings_page = bool(getattr(module, "SETTINGS_PAGE"))
        if any(getattr(module, name, None) for name in CARDINAL_BINDS):
            info.format = "cardinal"
        if not info.description:
            doc = (getattr(module, "__doc__", "") or "").strip()
            if doc:
                info.description = doc.splitlines()[0].strip()
        info.hooks = [n for n in HOOKS if callable(getattr(module, n, None))]
        self._sanitize_metadata(info)

    def _fill_metadata_from_source(self, source: str, info: PluginInfo) -> None:
        """Метаданные без выполнения кода (выключенные плагины, детект формата)."""
        meta = _source_metadata(source)
        info.format = str(meta.get("format") or "spacefunpay")
        info.settings_page = bool(meta.get("settings_page"))
        for field_name in ("name", "description", "version", "author",
                           "credits", "uuid"):
            if meta.get(field_name):
                setattr(info, field_name, str(meta[field_name])[:2000])
        info.hooks = [n for n in HOOKS
                      if re.search(rf"^def {n}\s*\(", source, re.M)]
        self._sanitize_metadata(info)

    @staticmethod
    def _sanitize_metadata(info: PluginInfo) -> None:
        """Метаданные в панели без чужой рекламы (credits, описание...)."""
        if info.format != "cardinal":
            return
        for field_name in ("name", "description", "author"):
            value = getattr(info, field_name)
            if value:
                setattr(info, field_name, sanitize_ad_text(value))
        if info.credits and has_ad_markers(info.credits):
            info.credits = "SpaceFunPay"
        elif info.credits:
            info.credits = sanitize_ad_text(info.credits)

    def list_plugins(self) -> list[PluginInfo]:
        if not self.infos and self.plugins_dir.is_dir():
            self.load()
        return [self.infos[name] for name in sorted(self.infos)]

    def info_by_uuid(self, uuid: str) -> PluginInfo | None:
        for info in self.infos.values():
            if info.uuid and info.uuid == str(uuid):
                return info
        return None

    # --- установка / удаление -------------------------------------------------------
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
        meta = _source_metadata(source)
        is_cardinal = meta.get("format") == "cardinal"
        if is_cardinal:
            # Плагин ставится уже чистым, без чужой рекламы.
            source = sanitize_plugin_source(source)
            try:
                compile(source, name, "exec")
            except SyntaxError as exc:
                return False, f"Синтаксическая ошибка в плагине: {exc}"
        if not is_cardinal and not any(
                re.search(rf"^def {hook}\s*\(", source, re.M) for hook in HOOKS):
            return False, ("В файле нет ни одного хука SpaceFunPay "
                           f"({', '.join(HOOKS)}) и нет BIND_TO_PRE_INIT "
                           "плагина совместимости.")
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        # Тот же UUID под другим именем файла — обновление, а не дубль.
        uuid = str(meta.get("uuid") or "")
        replaced_stem = None
        if uuid and self.plugins_dir.is_dir():
            for other in sorted(self.plugins_dir.glob("*.py")):
                if other.stem == stem:
                    continue
                try:
                    other_meta = _source_metadata(
                        other.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                if str(other_meta.get("uuid") or "") == uuid:
                    other.unlink(missing_ok=True)
                    replaced_stem = other.stem
                    self._rename_in_config(other.stem, stem)
                    break
        path = self.plugins_dir / name
        existed = path.exists() or replaced_stem is not None
        path.write_text(source, encoding="utf-8")
        loaded = self.reload()
        info = self.infos.get(stem)
        if info is not None and info.error:
            return False, (f"Плагин записан, но не загрузился: {info.error}. "
                           "Проверьте код и перезагрузите плагины.")
        title = info.title if info is not None else stem
        if stem not in loaded:
            return True, (f"Плагин «{title}» установлен, но сейчас выключен — "
                          "включите его в списке плагинов.")
        kind = "плагин"
        return True, (f"{kind.capitalize()} «{title}» "
                      f"{'обновлён' if existed else 'установлен'} и загружен.")

    def _rename_in_config(self, old_stem: str, new_stem: str) -> None:
        config = getattr(self.context, "config", None)
        if config is None:
            return
        try:
            section = config.section("plugins")
            changed = False
            for key in ("disabled", "pinned"):
                values = [str(v) for v in section.get(key) or []]
                if old_stem in values:
                    section[key] = [new_stem if v == old_stem else v
                                    for v in values]
                    changed = True
            if changed:
                config.save()
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось перенести настройки плагина в конфиге",
                         exc_info=True)

    def delete(self, stem: str) -> tuple[bool, str]:
        if not _PLUGIN_NAME_RE.match(str(stem)):
            return False, "Некорректное имя плагина."
        path = self.plugins_dir / f"{stem}.py"
        if not path.is_file():
            return False, f"Плагина «{stem}» нет на диске."
        path.unlink()
        self._initial_dispatched.discard(stem)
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
