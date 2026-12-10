"""Кэш своих лотов и фоновый скан всех игр FunPay.

Зачем: ``profile.get_lots()`` отдаёт только активные лоты. Если все лоты
продавца деактивированы, профиль пуст, хотя лоты существуют — их видно
только через ``get_my_subcategory_lots(sub_id)`` (страница lots/<id>/trade).
Каталог — 938 игр и тысячи подкатегорий, а быстрые trade-запросы FunPay
режет ответами 429 уже примерно после десятка подряд. Поэтому скан:

- идёт в фоне с адаптивным темпом: пауза между запросами стартует с
  1.5 сек (быстрый режим) / 2.5 сек (обычный) вместо прежних фиксированных
  6 сек, на серии успехов плавно уменьшается до минимума 0.6 / 1.2 сек,
  при 429 растёт и скан ждёт по бэкоффу 60→…→600 сек, затем темп
  восстанавливается постепенно (пауза и продолжение с той же
  подкатегории, а не смерть скана); запросы строго последовательные,
  без параллелизма с одного аккаунта;
- валютные подкатегории (тип CURRENCY, «чипы») пропускает: там нет
  обычных лотов-предложений, get_my_subcategory_lots к ним неприменим;
- сначала проверяет подкатегории из недавних продаж и уже известные из
  кэша — свои игры находятся в первые минуты, а не через часы;
- пишет результат и прогресс в ``storage/lots_cache.json``: панель
  показывает кэш мгновенно, скан возобновляется после рестарта/остановки
  с непроверенных подкатегорий.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

logger = logging.getLogger("spacefunpay.lots")


def _enum_name(value: Any) -> str:
    return str(getattr(value, "name", value) or "")


# Режимы скорости скана: стартовая пауза, минимальная пауза после серии
# успехов, множитель уменьшения паузы за каждый успешный запрос.
SCAN_SPEEDS: dict[str, dict[str, float]] = {
    "normal": {"start_delay": 2.5, "min_delay": 1.2, "speedup": 0.92},
    "fast": {"start_delay": 1.5, "min_delay": 0.6, "speedup": 0.90},
}
DEFAULT_SCAN_SPEED = "fast"
# Типы подкатегорий без обычных лотов-предложений: CURRENCY — валютные
# «чипы», у них своя механика (get_chip_fields/save_chip), trade-страницы
# с лотами продавца там нет. Обычные COMMON разделы сканируем все.
SKIPPED_SUBCATEGORY_TYPES = {"CURRENCY"}


def scan_speed_params(speed: str | None,
                      legacy_delay: float | None = None) -> dict[str, float]:
    """Параметры темпа по режиму; ручная старая delay_seconds — стартовая пауза."""
    params = dict(SCAN_SPEEDS.get(str(speed or "").lower(),
                                  SCAN_SPEEDS[DEFAULT_SCAN_SPEED]))
    if legacy_delay is not None:
        params["start_delay"] = max(0.0, float(legacy_delay))
        params["min_delay"] = min(params["min_delay"], params["start_delay"])
    return params


def scannable_entries(entries: list[dict[str, Any]]
                      ) -> tuple[list[dict[str, Any]], int]:
    """(подкатегории для скана, сколько пропущено как валютные/чипы)."""
    kept = [e for e in entries
            if str(e.get("subcategory_type") or "").upper()
            not in SKIPPED_SUBCATEGORY_TYPES]
    return kept, len(entries) - len(kept)


def format_eta(seconds: float | None) -> str:
    """Оценка оставшегося времени человеческим текстом."""
    if seconds is None or seconds < 0:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"~{max(seconds, 1)} сек"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"~{minutes} мин"
    hours, minutes = divmod(minutes, 60)
    return f"~{hours} ч {minutes} мин" if minutes else f"~{hours} ч"


def _num(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return value


def lot_to_dict(lot: Any, category_id: Any = None, category_name: str = "",
                subcategory_id: Any = None, subcategory_name: str = "",
                source: str = "scan", now: float | None = None) -> dict[str, Any]:
    """MyLotShortcut / лот профиля -> плоский dict для кэша.

    price здесь — цена покупателя (по СБП) из профиля/скана, НЕ базовая
    цена поля «Цена». Базовая хранится отдельно в base_price и пишется
    только из LotFields (engine.set_lot_price и т.п.); lot_to_dict её
    не трогает, поэтому upsert из профиля её не перезаписывает (1.9.17).
    """
    subcategory = getattr(lot, "subcategory", None)
    category = getattr(subcategory, "category", None) if subcategory else None
    if subcategory_id is None and subcategory is not None:
        subcategory_id = getattr(subcategory, "id", None)
    if not subcategory_name and subcategory is not None:
        subcategory_name = str(getattr(subcategory, "name", "") or "")
    if category_id is None and category is not None:
        category_id = getattr(category, "id", None)
    if not category_name and category is not None:
        category_name = str(getattr(category, "name", "") or "")
    title = (getattr(lot, "description", None) or getattr(lot, "title", None)
             or "")
    active = getattr(lot, "active", None)
    if active is None:
        active = source == "profile"  # в профиле видны только активные
    currency = getattr(lot, "currency", "")
    return {
        "id": int(getattr(lot, "id")),
        "title": str(title),
        "active": bool(active),
        "price": _num(getattr(lot, "price", None)),
        "currency": _enum_name(currency),
        "amount": _num(getattr(lot, "amount", None)),
        "category_id": int(category_id) if category_id is not None else None,
        "category_name": category_name,
        "subcategory_id": (int(subcategory_id)
                           if subcategory_id is not None else None),
        "subcategory_name": subcategory_name,
        "server": str(getattr(lot, "server", "") or ""),
        "side": str(getattr(lot, "side", "") or ""),
        "auto": bool(getattr(lot, "auto", False)),
        "public_link": str(getattr(lot, "public_link", "") or ""),
        "source": source,
        "scanned_at": float(now if now is not None else time.time()),
    }


def lot_namespace(entry: dict[str, Any]) -> SimpleNamespace:
    """Dict кэша -> объект с атрибутами, как лот FunPayAPI (для панели)."""
    return SimpleNamespace(
        id=entry.get("id"),
        description=entry.get("title") or "",
        title=entry.get("title") or "",
        active=bool(entry.get("active")),
        price=entry.get("price"),
        base_price=entry.get("base_price"),
        currency=entry.get("currency") or "",
        amount=entry.get("amount"),
        subcategory=SimpleNamespace(
            id=entry.get("subcategory_id"),
            name=entry.get("subcategory_name") or "",
            category=SimpleNamespace(
                id=entry.get("category_id"),
                name=entry.get("category_name") or "")),
        public_link=entry.get("public_link") or "",
    )


class LotsCache:
    """Персистентный кэш лотов + прогресс скана (storage/lots_cache.json)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "version": 1,
            "updated_at": 0,
            "lots": {},                 # "<lot_id>" -> dict лота
            "checked_subcategories": {},  # "<sub_id>" -> {checked_at, ...}
            "scan": {"state": "idle"},
        }
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data.update(loaded)
            except (ValueError, OSError):
                logger.warning("Кэш лотов %s битый, начинаю с пустого", self.path)

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self.path)

    # --- лоты ------------------------------------------------------------------
    def all_lots(self) -> list[dict[str, Any]]:
        with self._lock:
            lots = [dict(v) for v in (self._data.get("lots") or {}).values()
                    if isinstance(v, dict)]
        return sorted(lots, key=lambda e: (
            str(e.get("category_name") or ""), not e.get("active"),
            str(e.get("title") or "")))

    def get_lot(self, lot_id: Any) -> dict[str, Any] | None:
        with self._lock:
            entry = (self._data.get("lots") or {}).get(str(lot_id))
            return dict(entry) if isinstance(entry, dict) else None

    def games(self) -> list[dict[str, Any]]:
        """Игры с лотами: id, название, всего/активных/деактивированных,
        число разделов (подкатегорий) с лотами."""
        grouped: dict[Any, dict[str, Any]] = {}
        for lot in self.all_lots():
            key = lot.get("category_id")
            game = grouped.setdefault(key, {
                "category_id": key,
                "name": lot.get("category_name") or "Без игры",
                "total": 0, "active": 0, "inactive": 0,
                "_sections": set(),
            })
            if lot.get("category_name"):
                game["name"] = lot["category_name"]
            game["total"] += 1
            game["active" if lot.get("active") else "inactive"] += 1
            game["_sections"].add(lot.get("subcategory_id"))
        result = []
        for game in grouped.values():
            game = dict(game)
            game["sections"] = len(game.pop("_sections"))
            result.append(game)
        return sorted(result,
                      key=lambda g: (-g["total"], str(g["name"]).casefold()))

    def lots_of_game(self, category_id: Any) -> list[dict[str, Any]]:
        wanted = None if category_id in (None, "none") else int(category_id)
        lots = [e for e in self.all_lots() if e.get("category_id") == wanted]
        return sorted(lots, key=lambda e: (
            not e.get("active"), str(e.get("subcategory_name") or ""),
            str(e.get("title") or "")))

    def sections_of_game(self, category_id: Any) -> list[dict[str, Any]]:
        """Разделы (подкатегории) игры с лотами: как на сайте FunPay —
        у одной игры могут быть «Донат», «Аккаунты», «Алмазы» и т.д."""
        grouped: dict[Any, dict[str, Any]] = {}
        for lot in self.lots_of_game(category_id):
            key = lot.get("subcategory_id")
            section = grouped.setdefault(key, {
                "subcategory_id": key,
                "name": lot.get("subcategory_name") or "Без раздела",
                "category_id": lot.get("category_id"),
                "category_name": lot.get("category_name") or "",
                "total": 0, "active": 0, "inactive": 0,
            })
            if lot.get("subcategory_name"):
                section["name"] = lot["subcategory_name"]
            section["total"] += 1
            section["active" if lot.get("active") else "inactive"] += 1
        return sorted(grouped.values(), key=lambda s: (
            -s["total"], str(s["name"]).casefold()))

    def lots_of_section(self, subcategory_id: Any) -> list[dict[str, Any]]:
        wanted = (None if subcategory_id in (None, "none")
                  else int(subcategory_id))
        return [e for e in self.all_lots()
                if e.get("subcategory_id") == wanted]

    def search_lots(self, query: str) -> list[dict[str, Any]]:
        """Поиск лотов по названию/игре/разделу (подстрока, без регистра)."""
        needle = str(query or "").strip().casefold()
        if not needle:
            return []
        result = []
        for lot in self.all_lots():
            haystack = " ".join(str(lot.get(k) or "") for k in
                                ("title", "category_name",
                                 "subcategory_name")).casefold()
            if needle in haystack:
                result.append(lot)
        return result

    def remove_lot(self, lot_id: Any) -> None:
        with self._lock:
            lots = self._data.get("lots") or {}
            if lots.pop(str(lot_id), None) is not None:
                self._data["updated_at"] = time.time()
                self._save_locked()

    def categories_with_lots(self) -> dict[int, str]:
        """{category_id: название игры} по кэшу — для поднятия лотов."""
        result: dict[int, str] = {}
        for lot in self.all_lots():
            if lot.get("category_id") is not None:
                result[int(lot["category_id"])] = (
                    lot.get("category_name") or str(lot["category_id"]))
        return result

    def subcategories_with_lots(self) -> set[int]:
        return {int(e["subcategory_id"]) for e in self.all_lots()
                if e.get("subcategory_id") is not None}

    def upsert_lots(self, entries: list[dict[str, Any]]) -> None:
        with self._lock:
            lots = self._data.setdefault("lots", {})
            for entry in entries:
                old = lots.get(str(entry["id"])) or {}
                merged = {**old, **{k: v for k, v in entry.items()
                                     if v not in (None, "")}}
                merged["active"] = bool(entry.get("active"))
                lots[str(entry["id"])] = merged
            self._data["updated_at"] = time.time()
            self._save_locked()

    def replace_subcategory_lots(self, subcategory_id: int,
                                 entries: list[dict[str, Any]]) -> None:
        """Результат скана подкатегории: лоты, которых там больше нет, убрать."""
        with self._lock:
            lots = self._data.setdefault("lots", {})
            fresh_ids = {str(e["id"]) for e in entries}
            for lot_id, entry in list(lots.items()):
                if (entry.get("subcategory_id") == int(subcategory_id)
                        and lot_id not in fresh_ids):
                    del lots[lot_id]
            for entry in entries:
                old = lots.get(str(entry["id"])) or {}
                lots[str(entry["id"])] = {**old, **entry}
            self._data["updated_at"] = time.time()
            self._save_locked()

    def update_lot(self, lot_id: Any, **fields: Any) -> None:
        with self._lock:
            entry = (self._data.get("lots") or {}).get(str(lot_id))
            if entry is None:
                return
            entry.update(fields)
            self._data["updated_at"] = time.time()
            self._save_locked()

    # --- прогресс скана -----------------------------------------------------------
    def checked(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data.get("checked_subcategories") or {})

    def mark_checked(self, entry: dict[str, Any], lots_found: int,
                     now: float | None = None, error: str = "") -> None:
        with self._lock:
            checked = self._data.setdefault("checked_subcategories", {})
            checked[str(entry["subcategory_id"])] = {
                "checked_at": float(now if now is not None else time.time()),
                "category_id": entry.get("category_id"),
                "category_name": entry.get("category_name") or "",
                "subcategory_name": entry.get("subcategory_name") or "",
                "lots_found": int(lots_found),
                "error": error,
            }
            self._save_locked()

    @property
    def scan_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data.get("scan") or {"state": "idle"})

    def set_scan_state(self, **fields: Any) -> dict[str, Any]:
        with self._lock:
            scan = self._data.setdefault("scan", {})
            scan.update(fields)
            self._save_locked()
            return dict(scan)


def catalog_entries(account: Any) -> list[dict[str, Any]]:
    """Все подкатегории каталога: игра + подкатегория (без trade-запросов)."""
    entries: list[dict[str, Any]] = []
    seen: set[int] = set()
    for category in list(getattr(account, "categories", []) or []):
        try:
            subcategories = category.get_subcategories()
        except Exception:
            subcategories = getattr(category, "subcategories", []) or []
        for sub in subcategories or []:
            sub_id = getattr(sub, "id", None)
            if sub_id is None or int(sub_id) in seen:
                continue
            seen.add(int(sub_id))
            entries.append({
                "category_id": int(category.id),
                "category_name": str(getattr(category, "name", category.id)),
                "subcategory_id": int(sub_id),
                "subcategory_name": str(getattr(sub, "name", sub_id)),
                "subcategory_type": _enum_name(getattr(sub, "type", None)),
            })
    return entries


def order_entries(entries: list[dict[str, Any]], cache: LotsCache,
                  sales_subcategory_ids: set[int] | None = None,
                  sales_category_ids: set[int] | None = None,
                  resume_since: float | None = None) -> list[dict[str, Any]]:
    """Порядок скана: продажи и известные игры первыми, проверенные — в конец.

    ``resume_since``: подкатегории, проверенные после этого момента
    (прерванный скан), пропускаются — возобновление, а не сначала.
    """
    sales_subs = sales_subcategory_ids or set()
    sales_cats = sales_category_ids or set()
    known_subs = cache.subcategories_with_lots()
    known_cats = set(cache.categories_with_lots())
    checked = cache.checked()

    def tier(entry: dict[str, Any]) -> tuple[int, float, int]:
        sub_id = entry["subcategory_id"]
        cat_id = entry["category_id"]
        info = checked.get(str(sub_id)) or {}
        checked_at = float(info.get("checked_at") or 0)
        if sub_id in sales_subs:
            return (0, 0.0, sub_id)
        if sub_id in known_subs:
            return (1, 0.0, sub_id)
        if cat_id in sales_cats or cat_id in known_cats:
            return (2, checked_at, sub_id)
        if not checked_at:
            return (3, 0.0, sub_id)
        return (4, checked_at, sub_id)  # давно проверенные — освежить в конце

    result = []
    for entry in entries:
        if resume_since:
            info = checked.get(str(entry["subcategory_id"])) or {}
            if float(info.get("checked_at") or 0) >= resume_since:
                continue
        result.append(entry)
    return sorted(result, key=tier)


class LotsScanner:
    """Синхронный скан подкатегорий; движок запускает его в потоке."""

    def __init__(self, account: Any, cache: LotsCache,
                 delay_seconds: float | None = None,
                 speed: str | None = None,
                 skipped: int = 0,
                 is_rate_limit: Callable[[BaseException], bool] | None = None,
                 sleep: Callable[[float], bool] | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None,
                 stop_event: threading.Event | None = None,
                 max_rate_limit_retries: int = 20,
                 clock: Callable[[], float] | None = None):
        self.account = account
        self.cache = cache
        self.speed = (str(speed).lower() if str(speed or "").lower()
                      in SCAN_SPEEDS else DEFAULT_SCAN_SPEED)
        params = scan_speed_params(self.speed, delay_seconds)
        self.start_delay = params["start_delay"]
        self.min_delay = params["min_delay"]
        self.speedup = params["speedup"]
        self.delay = self.start_delay  # текущая адаптивная пауза
        self.skipped = int(skipped)
        self._is_rate_limit = is_rate_limit or (lambda exc: "429" in str(exc))
        self._stop = stop_event or threading.Event()
        self._sleep = sleep or (lambda seconds: self._stop.wait(seconds))
        self._progress = progress
        self.max_rate_limit_retries = max_rate_limit_retries
        self._clock = clock or time.monotonic
        self.checked_count = 0
        self.found_count = 0
        self.rate_limits = 0
        self._total = 0
        self._started_monotonic: float | None = None

    def eta_seconds(self) -> float | None:
        """Оценка оставшегося времени по фактическому темпу этого скана."""
        remaining = self._total - self.checked_count
        if remaining <= 0:
            return 0.0
        if self._started_monotonic is not None and self.checked_count:
            elapsed = self._clock() - self._started_monotonic
            if elapsed > 0:
                return remaining * elapsed / self.checked_count
        # Ещё ничего не проверено: оценка по стартовой паузе (+запрос ~0.5 сек).
        return remaining * (self.delay + 0.5)

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def _report(self, state: str, total: int, current: str = "",
                message: str = "") -> dict[str, Any]:
        status = self.cache.set_scan_state(
            state=state, total_subcategories=total,
            checked=self.checked_count, found_lots=len(self.cache.all_lots()),
            current=current, message=message,
            rate_limits=self.rate_limits, updated_at=time.time(),
            speed=self.speed, delay_seconds=round(self.delay, 2),
            skipped_subcategories=self.skipped,
            eta_seconds=(round(self.eta_seconds(), 1)
                         if state == "running" else None))
        if self._progress:
            try:
                self._progress(status)
            except Exception:
                logger.debug("Прогресс скана не отправился", exc_info=True)
        return status

    def run(self, entries: list[dict[str, Any]],
            started_at: float | None = None) -> dict[str, Any]:
        total = len(entries)
        self._total = total
        self.delay = self.start_delay
        self._started_monotonic = self._clock()
        self.cache.set_scan_state(
            state="running", started_at=started_at or time.time(),
            finished_at=None, total_subcategories=total, checked=0,
            found_lots=len(self.cache.all_lots()), current="", message="",
            rate_limits=0, speed=self.speed,
            delay_seconds=round(self.delay, 2),
            skipped_subcategories=self.skipped,
            eta_seconds=round(self.eta_seconds() or 0, 1))
        self._report("running", total)
        for index, entry in enumerate(entries):
            if self.stopped:
                return self._report("stopped", total,
                                    message="Скан остановлен вручную.")
            if index and self.delay > 0 and self._sleep(self.delay):
                return self._report("stopped", total,
                                    message="Скан остановлен вручную.")
            lots = self._scan_one(entry)
            if lots is None:  # остановка во время бэкоффа
                return self._report("stopped", total,
                                    message="Скан остановлен вручную.")
            self.checked_count += 1
            self.found_count += len(lots)
            current = (f"{entry['category_name']} → "
                       f"{entry['subcategory_name']}")
            self._report("running", total, current=current,
                         message=(f"Найдено лотов: {len(lots)}"
                                  if lots else ""))
            # Успех: пауза плавно уменьшается к минимуму режима. После 429
            # пауза была поднята — тем же плавным шагом восстанавливается,
            # а не прыгает сразу в максимум скорости.
            if self.delay > self.min_delay:
                self.delay = max(self.min_delay, self.delay * self.speedup)
        return self._report("done", total,
                            message="Скан всех игр завершён.")

    def _scan_one(self, entry: dict[str, Any]
                  ) -> list[dict[str, Any]] | None:
        """Одна подкатегория с ретраями при 429. None — остановка."""
        backoff = 60.0
        retries = 0
        while True:
            try:
                raw_lots = self.account.get_my_subcategory_lots(
                    entry["subcategory_id"]) or []
                break
            except Exception as exc:  # noqa: BLE001
                if self._is_rate_limit(exc) and retries < self.max_rate_limit_retries:
                    retries += 1
                    self.rate_limits += 1
                    # Темп после 429 заметно сбрасываем: пауза минимум вдвое
                    # выше текущей и не ниже стартовой, дальше восстанавливается
                    # плавно на успехах (см. run()).
                    self.delay = min(30.0, max(self.delay * 2,
                                               self.start_delay * 2,
                                               self.min_delay + 1))
                    logger.warning(
                        "Скан лотов: 429 на %s, пауза %.0f сек (попытка %s)",
                        entry["subcategory_id"], backoff, retries)
                    self._report(
                        "running", self._total,
                        current=(f"{entry['category_name']} → "
                                 f"{entry['subcategory_name']}"),
                        message=(f"FunPay ответил 429, пауза {int(backoff)} сек "
                                 "и продолжаю с того же места."))
                    if self._sleep(backoff):
                        return None
                    backoff = min(600.0, backoff * 2)
                    continue
                logger.warning("Скан лотов: подкатегория %s не прочиталась: %s",
                               entry["subcategory_id"], exc)
                self.cache.mark_checked(entry, 0, error=str(exc)[:200])
                return []
        entries = [lot_to_dict(
            lot, category_id=entry["category_id"],
            category_name=entry["category_name"],
            subcategory_id=entry["subcategory_id"],
            subcategory_name=entry["subcategory_name"], source="scan")
            for lot in raw_lots]
        self.cache.replace_subcategory_lots(entry["subcategory_id"], entries)
        self.cache.mark_checked(entry, len(entries))
        return entries
