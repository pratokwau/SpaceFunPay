"""Расписания фоновых действий бота (раздел «⏰ Время» в панели).

Каждое периодическое действие настраивается одной из двух форм:
- интервал: «каждые 12 часов», «каждые 5 минут»;
- время суток: «23:59» (ежедневно, можно несколько через запятую,
  время московское — сервер может жить в другом часовом поясе).

Расписания хранятся в конфиге (``schedules``), последние запуски — там
же (``schedules_state``), поэтому переживают рестарт и применяются без
него. Для демпинга, ставок СБП и поднятия интервал — та же самая
настройка, что редактируется в их собственных разделах панели
(``price_optimizer.interval_minutes``,
``price_optimizer.sbp_interval_minutes``,
``raise.check_interval_seconds``): в ``schedules`` для них хранится
только режим (интервал/время суток) и ежедневные времена, дублей
данных нет.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")

# key -> (название, расписание по умолчанию, мин. интервал сек, можно выкл)
ACTIONS: dict[str, dict[str, Any]] = {
    "lots_scan": {
        "title": "🔎 Сверка лотов (скан своих лотов)",
        "default": {"mode": "off"},
        "min_seconds": 3600,
        "optional": True,
    },
    "backup": {
        "title": "🗄 Отправка бэкапа админу",
        "default": {"mode": "off"},
        "min_seconds": 3600,
        "optional": True,
    },
    "sbp_rates": {
        "title": "📊 Проверка ставок СБП",
        "default": {"mode": "interval", "seconds": 3600},
        "min_seconds": 300,
        "optional": False,
    },
    "demping": {
        "title": "📉 Демпинг: проверка цен",
        "default": {"mode": "interval", "seconds": 60},
        "min_seconds": 30,
        "optional": False,
    },
    "raise": {
        "title": "⬆️ Поднятие лотов",
        "default": {"mode": "interval", "seconds": 300},
        "min_seconds": 30,
        "optional": False,
    },
    "trade_mode": {
        "title": "👀 Режим торговли (скрыты/показываются)",
        "default": {"mode": "interval", "seconds": 300},
        "min_seconds": 60,
        "optional": False,
    },
    "donatov": {
        "title": "🏪 Donatov: сверка цен поставщика",
        "default": {"mode": "interval", "seconds": 3600},
        "min_seconds": 900,
        "optional": False,
    },
    "sras": {
        "title": "⭐ Проверка SRAS",
        "default": {"mode": "interval", "seconds": 900},
        "min_seconds": 300,
        "optional": False,
    },
}

# Действия, чей интервал живёт в собственной настройке раздела:
# key -> (секция конфига, ключ, множитель в секунды).
_INTERVAL_SOURCES = {
    "demping": ("native.price_optimizer", "interval_minutes", 60),
    "sbp_rates": ("native.price_optimizer", "sbp_interval_minutes", 60),
    "raise": ("raise", "check_interval_seconds", 1),
    "donatov": ("native.donatov", "interval_minutes", 60),
}

_UNIT_SECONDS = {
    "сек": 1, "секунд": 1, "секунда": 1, "секунды": 1, "с": 1,
    "мин": 60, "минут": 60, "минута": 60, "минуты": 60, "м": 60,
    "час": 3600, "часа": 3600, "часов": 3600, "ч": 3600,
    "день": 86400, "дня": 86400, "дней": 86400, "сутки": 86400,
    "суток": 86400, "д": 86400,
    "неделю": 604800, "неделя": 604800, "недели": 604800,
}


def _plural(value: int, forms: tuple[str, str, str]) -> str:
    if value % 10 == 1 and value % 100 != 11:
        return forms[0]
    if 2 <= value % 10 <= 4 and not 12 <= value % 100 <= 14:
        return forms[1]
    return forms[2]


def humanize_seconds(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds % 86400 == 0 and seconds >= 86400:
        value = seconds // 86400
        return f"{value} {_plural(value, ('день', 'дня', 'дней'))}"
    if seconds % 3600 == 0 and seconds >= 3600:
        value = seconds // 3600
        return f"{value} {_plural(value, ('час', 'часа', 'часов'))}"
    if seconds % 60 == 0 and seconds >= 60:
        value = seconds // 60
        return f"{value} {_plural(value, ('минуту', 'минуты', 'минут'))}"
    return f"{seconds} {_plural(seconds, ('секунду', 'секунды', 'секунд'))}"


def parse_schedule_input(text: str) -> dict[str, Any] | None:
    """«каждые 12 часов» / «каждые 5 минут» / «23:59» / «23:59, 12:00».

    Возвращает spec или None, если не распозналось.
    """
    raw = str(text or "").strip().casefold()
    if not raw:
        return None
    if raw in ("выкл", "выключить", "отключить", "никогда", "off", "нет"):
        return {"mode": "off"}
    # Время суток: одно или несколько ЧЧ:ММ через запятую/пробел.
    cleaned = re.sub(r"^(ежедневно|каждый день|в)\s+", "", raw)
    times = re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", cleaned)
    rest = re.sub(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", "", cleaned)
    rest = re.sub(r"[\s,;и]+", "", rest)
    rest = re.sub(r"^(ежедневно|каждыйдень|в)+", "", rest)
    if times and not rest:
        unique = sorted({f"{int(h):02d}:{m}" for h, m in times})
        return {"mode": "daily", "times": unique}
    # Интервал: «каждые 12 часов», «5 минут», «1.5 часа», «90 мин».
    match = re.fullmatch(
        r"(?:каждые|каждый|каждую)?\s*(\d+(?:[.,]\d+)?)\s*([а-яa-z]+)?",
        raw)
    if match:
        value = float(match.group(1).replace(",", "."))
        unit = match.group(2) or "мин"
        factor = _UNIT_SECONDS.get(unit)
        if factor and value > 0:
            return {"mode": "interval", "seconds": int(value * factor)}
    return None


def format_spec(spec: dict[str, Any]) -> str:
    mode = spec.get("mode")
    if mode == "off":
        return "выключено"
    if mode == "daily":
        times = ", ".join(spec.get("times") or [])
        return f"ежедневно в {times} (МСК)"
    return f"каждые {humanize_seconds(spec.get('seconds') or 0)}"


class Scheduler:
    """Расписания поверх конфига; due_and_mark — пора ли запускать."""

    def __init__(self, config: Any):
        self.config = config

    # --- хранение ---------------------------------------------------------
    def _specs(self) -> dict[str, Any]:
        section = self.config.section("schedules")
        return section if isinstance(section, dict) else {}

    def _state(self) -> dict[str, Any]:
        section = self.config.section("schedules_state")
        return section if isinstance(section, dict) else {}

    def _interval_from_source(self, key: str) -> float | None:
        source = _INTERVAL_SOURCES.get(key)
        if source is None:
            return None
        section_name, field, factor = source
        section: Any = self.config.data
        for part in section_name.split("."):
            if not isinstance(section, dict):
                return None
            section = section.get(part)
        if not isinstance(section, dict):
            return None
        try:
            value = float(section.get(field))
        except (TypeError, ValueError):
            return None
        return value * factor if value > 0 else None

    def get_spec(self, key: str) -> dict[str, Any]:
        action = ACTIONS[key]
        raw = self._specs().get(key)
        spec = dict(raw) if isinstance(raw, dict) else dict(action["default"])
        if spec.get("mode") not in ("interval", "daily", "off"):
            spec = dict(action["default"])
        if spec.get("mode") == "interval":
            # Интервал демпинга/СБП/поднятия — настройка их раздела,
            # здесь только читаем её: рассинхрона быть не может.
            sourced = self._interval_from_source(key)
            if sourced is not None:
                spec["seconds"] = sourced
            spec["seconds"] = max(
                float(action["min_seconds"]),
                float(spec.get("seconds") or action["default"].get(
                    "seconds") or action["min_seconds"]))
        return spec

    def set_spec(self, key: str, spec: dict[str, Any],
                 now: float | None = None) -> dict[str, Any]:
        """Сохранить расписание; интервал пишется в настройку раздела."""
        action = ACTIONS[key]
        mode = spec.get("mode")
        if mode == "off" and not action["optional"]:
            raise ValueError("Это действие нельзя выключить расписанием")
        stored: dict[str, Any] = {"mode": mode}
        if mode == "interval":
            seconds = max(float(action["min_seconds"]),
                          float(spec.get("seconds") or 0))
            source = _INTERVAL_SOURCES.get(key)
            if source is not None:
                section_name, field, factor = source
                section: Any = self.config.data
                for part in section_name.split("."):
                    section = section.setdefault(part, {})
                section[field] = seconds / factor
            else:
                stored["seconds"] = seconds
        elif mode == "daily":
            stored["times"] = list(spec.get("times") or [])
            if not stored["times"]:
                raise ValueError("Не указано время суток")
        with self.config._lock:
            self.config.section("schedules")[key] = stored
            # Отсчёт от момента настройки: действие не сработает сразу
            # же после ввода, а по новому расписанию.
            self.config.section("schedules_state")[key] = \
                time.time() if now is None else now
            self.config.save()
        return self.get_spec(key)

    def set_interval_mode(self, key: str) -> None:
        """Интервал изменили в родном разделе — режим снова интервальный."""
        raw = self._specs().get(key)
        if isinstance(raw, dict) and raw.get("mode") == "interval":
            return
        with self.config._lock:
            self.config.section("schedules")[key] = {"mode": "interval"}
            self.config.save()

    # --- запуски ------------------------------------------------------------
    def last_run(self, key: str) -> float:
        try:
            return float(self._state().get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    def set_last_run(self, key: str, value: float) -> None:
        with self.config._lock:
            self.config.section("schedules_state")[key] = float(value)

    def due(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        spec = self.get_spec(key)
        mode = spec.get("mode")
        if mode == "off":
            return False
        last = self.last_run(key)
        if mode == "interval":
            return now - last >= float(spec["seconds"])
        # daily: время суток по Москве, один раз на каждое время в день;
        # пропуск из-за рестарта догоняется в тот же день.
        moment = datetime.fromtimestamp(now, MOSCOW)
        for entry in spec.get("times") or []:
            hour, minute = (int(part) for part in entry.split(":"))
            target = moment.replace(hour=hour, minute=minute, second=0,
                                    microsecond=0)
            if target.timestamp() <= now and last < target.timestamp():
                return True
        return False

    def due_and_mark(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if not self.due(key, now):
            return False
        with self.config._lock:
            self.config.section("schedules_state")[key] = now
            try:
                self.config.save()
            except OSError:
                pass
        return True

    def next_run_label(self, key: str, now: float | None = None) -> str:
        now = time.time() if now is None else now
        spec = self.get_spec(key)
        if spec.get("mode") == "off":
            return "—"
        if spec.get("mode") == "interval":
            left = float(spec["seconds"]) - (now - self.last_run(key))
            if left <= 0:
                return "вот-вот"
            return f"через {humanize_seconds(left)}"
        moment = datetime.fromtimestamp(now, MOSCOW)
        candidates = []
        for entry in spec.get("times") or []:
            hour, minute = (int(part) for part in entry.split(":"))
            target = moment.replace(hour=hour, minute=minute, second=0,
                                    microsecond=0)
            if target.timestamp() <= now:
                target += timedelta(days=1)
            candidates.append(target)
        if not candidates:
            return "—"
        nxt = min(candidates)
        return nxt.strftime("%d.%m в %H:%M МСК")
