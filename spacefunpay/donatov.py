"""Donatov (donatov.net) — поставщик доната для перепродажи (1.9.34).

Maxim покупает часть товаров на donatov.net и перепродаёт на FunPay
(например Telegram Stars); MLBB и прочее от официальных поставщиков
сюда не относится — привязываются только выбранные им лоты.

Цены на donatov.net видны без авторизации: страница товара несёт
встроенный JSON со списком пакетов (``"packs":[{...,"name":"50 Звезд",
"price":"79.00",...}]``), поэтому цены достаются обычным HTTP-запросом
с браузерным UA, без входа и без рендера JS. Проверка редкая (по
расписанию, дефолт раз в час) и только страниц привязанных товаров.

Привязка: лот FunPay (offer id) -> slug страницы donatov + пакет
(номинал/подпись). Цена пакета изменилась больше порога — закуп
(purchase_price) правила демпинга обновляется, пол цены продажи
пересчитывается демпингом по формуле Maxim, админу уведомление.
Ошибка/страница недоступна — закуп не трогаем, уведомление только
при повторных сбоях подряд, без спама.
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("spacefunpay.donatov")

BASE_URL = "https://donatov.net"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
# После стольких сбоев подряд — одно уведомление админу; дальше молчим,
# пока проверка снова не пройдёт успешно.
FAIL_NOTIFY_AFTER = 3


def normalize_slug(value: str) -> str:
    """Slug страницы donatov из URL или голого слага.

    «https://donatov.net/telegram-stars» -> «telegram-stars».
    Пустая строка, если распознать не удалось.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"^https?://", "", text, flags=re.I)
    text = re.sub(r"^(www\.)?donatov\.net/", "", text, flags=re.I)
    text = text.split("?")[0].split("#")[0].strip("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9\-/]*", text, flags=re.I):
        return ""
    return text.casefold()


def _balanced_json(text: str, start: int) -> Any:
    """JSON-массив/объект, начинающийся с позиции start, или None."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:index + 1])
                except ValueError:
                    return None
    return None


def pack_nominal(name: str) -> float | None:
    """Номинал пакета из подписи: «50 Звезд ⭐» -> 50."""
    match = re.search(r"\d+(?:[.,]\d+)?", str(name or ""))
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", "."))
    except ValueError:
        return None


def parse_packs(page_html: str) -> list[dict[str, Any]]:
    """Пакеты товара из встроенного JSON страницы donatov.

    Возвращает [{id, name, price, in_stock, nominal}]; пустой список,
    если пакетов на странице нет или разметка поменялась.
    """
    text = html.unescape(page_html or "")
    packs: list[dict[str, Any]] = []
    for match in re.finditer(r'"packs"\s*:\s*\[', text):
        data = _balanced_json(text, match.end() - 1)
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            try:
                price = float(item.get("price"))
            except (TypeError, ValueError):
                continue
            if not name or price <= 0:
                continue
            packs.append({
                "id": item.get("id"),
                "name": name,
                "price": price,
                "in_stock": bool(item.get("in_stock", True)),
                "nominal": pack_nominal(name),
            })
        if packs:
            break
    return packs


def find_pack(packs: list[dict[str, Any]], nominal: Any = None,
              label: str = "") -> dict[str, Any] | None:
    """Пакет по подписи (точно) или по номиналу."""
    label = str(label or "").strip().casefold()
    if label:
        for pack in packs:
            if str(pack.get("name") or "").strip().casefold() == label:
                return pack
    try:
        want = float(nominal)
    except (TypeError, ValueError):
        return None
    for pack in packs:
        if pack.get("nominal") is not None \
                and abs(float(pack["nominal"]) - want) < 1e-9:
            return pack
    return None


def fetch_page(slug: str, session: Any = None,
               timeout: float = 20) -> str:
    """HTML страницы товара обычным запросом, без авторизации."""
    url = f"{BASE_URL}/{slug}"
    headers = {"User-Agent": USER_AGENT,
               "Accept-Language": "ru-RU,ru;q=0.9"}
    if session is not None:
        response = session.get(url, headers=headers, timeout=timeout)
    else:
        import requests
        response = requests.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.text


class Donatov:
    """Привязки лотов к товарам donatov и проверка цен поставщика.

    Хранение — storage/donatov.json:
    {"bindings": {lot_id: {slug, nominal, label, title, last_price,
    last_check, fails, fail_notified}}}.
    """

    def __init__(self, base_dir: str | Path,
                 get_purchase: Callable[[str], float] | None = None,
                 set_purchase: Callable[[str, float], Any] | None = None,
                 sale_price_label: Callable[[str, float], str] | None = None,
                 notify: Callable[..., Any] | None = None,
                 fetcher: Callable[[str], str] | None = None):
        self.path = Path(base_dir) / "storage" / "donatov.json"
        self._get_purchase = get_purchase or (lambda lot_id: 0.0)
        self._set_purchase = set_purchase or (lambda lot_id, price: None)
        self._sale_price_label = sale_price_label
        self._notify = notify or (lambda *a, **k: None)
        self._fetcher = fetcher or fetch_page
        self._lock = threading.RLock()
        self._sleep = time.sleep

    # --- хранение ---------------------------------------------------------
    def load(self) -> dict[str, dict[str, Any]]:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                bindings = data.get("bindings") if isinstance(data, dict) \
                    else None
                if isinstance(bindings, dict):
                    return {str(k): dict(v) for k, v in bindings.items()
                            if isinstance(v, dict)}
        except Exception:  # noqa: BLE001
            logger.warning("Привязки Donatov не прочитались", exc_info=True)
        return {}

    def save(self, bindings: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"bindings": bindings},
                                  ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.path)

    def bind(self, lot_id: Any, slug: str, nominal: Any = None,
             label: str = "", title: str = "") -> dict[str, Any]:
        slug = normalize_slug(slug)
        if not slug:
            raise ValueError("Не распознал страницу donatov")
        with self._lock:
            bindings = self.load()
            old = bindings.get(str(lot_id)) or {}
            binding = {
                "slug": slug,
                "nominal": (float(nominal) if nominal not in (None, "")
                            else old.get("nominal")),
                "label": str(label or old.get("label") or ""),
                "title": str(title or old.get("title") or ""),
                "last_price": old.get("last_price"),
                "last_check": old.get("last_check"),
                "fails": int(old.get("fails") or 0),
                "fail_notified": bool(old.get("fail_notified")),
            }
            bindings[str(lot_id)] = binding
            self.save(bindings)
            return binding

    def unbind(self, lot_id: Any) -> bool:
        with self._lock:
            bindings = self.load()
            if str(lot_id) not in bindings:
                return False
            bindings.pop(str(lot_id), None)
            self.save(bindings)
            return True

    # --- проверка цен -------------------------------------------------------
    def check(self, threshold: float = 1.0,
              now: float | None = None) -> dict[str, int]:
        """Сверить цены привязанных пакетов, обновить закупи.

        Одна страница на slug (несколько лотов одного товара — один
        запрос), паузы между страницами. Возвращает счётчики.
        """
        now = time.time() if now is None else now
        stats = {"checked": 0, "changed": 0, "errors": 0}
        with self._lock:
            bindings = self.load()
            if not bindings:
                return stats
            by_slug: dict[str, list[str]] = {}
            for lot_id, binding in bindings.items():
                by_slug.setdefault(str(binding.get("slug") or ""),
                                   []).append(lot_id)
            dirty = False
            for index, (slug, lot_ids) in enumerate(sorted(by_slug.items())):
                if index:
                    self._sleep(2)  # вежливо: не долбим сайт подряд
                try:
                    packs = parse_packs(self._fetcher(slug))
                    if not packs:
                        raise ValueError("пакеты на странице не нашлись")
                except Exception as exc:  # noqa: BLE001
                    stats["errors"] += len(lot_ids)
                    logger.warning("Donatov: страница %s не прочиталась: %s",
                                   slug, exc)
                    for lot_id in lot_ids:
                        binding = bindings[lot_id]
                        binding["fails"] = int(binding.get("fails") or 0) + 1
                        binding["last_check"] = now
                        dirty = True
                        if binding["fails"] >= FAIL_NOTIFY_AFTER \
                                and not binding.get("fail_notified"):
                            binding["fail_notified"] = True
                            self._notify(
                                "🏪 <b>Donatov</b>: не могу проверить цену "
                                f"страницы {html.escape(slug)} уже "
                                f"{binding['fails']} раза подряд. Закуп "
                                "лотов не трогаю, проверю ещё по "
                                "расписанию.",
                                kind="system")
                    continue
                for lot_id in lot_ids:
                    binding = bindings[lot_id]
                    pack = find_pack(packs, binding.get("nominal"),
                                     str(binding.get("label") or ""))
                    binding["last_check"] = now
                    dirty = True
                    if pack is None:
                        stats["errors"] += 1
                        binding["fails"] = int(binding.get("fails") or 0) + 1
                        logger.warning(
                            "Donatov: пакет %s/%s на странице %s не нашёлся",
                            binding.get("nominal"), binding.get("label"),
                            slug)
                        continue
                    binding["fails"] = 0
                    binding["fail_notified"] = False
                    binding["label"] = pack["name"]
                    stats["checked"] += 1
                    new_price = float(pack["price"])
                    old_purchase = float(self._get_purchase(lot_id) or 0)
                    binding["last_price"] = new_price
                    if abs(new_price - old_purchase) <= float(threshold or 0):
                        continue
                    self._set_purchase(lot_id, new_price)
                    stats["changed"] += 1
                    title = html.escape(str(binding.get("title")
                                            or f"Лот {lot_id}"))
                    sale = ""
                    if self._sale_price_label is not None:
                        try:
                            label = self._sale_price_label(lot_id, new_price)
                        except Exception:  # noqa: BLE001
                            label = ""
                        if label:
                            sale = f"\n🏷 Цена продажи пересчитана: {label}"
                    self._notify(
                        f"🏪 <b>Donatov</b>: закуп лота «{title}» "
                        f"({html.escape(pack['name'])}) изменился: "
                        f"{old_purchase:g} ₽ → {new_price:g} ₽.{sale}",
                        kind="system")
            if dirty:
                self.save(bindings)
        return stats
