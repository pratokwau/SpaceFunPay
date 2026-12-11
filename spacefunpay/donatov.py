"""Donatov (donatov.net) — поставщик доната для перепродажи (1.9.35).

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
import os
import logging
import re
import threading
import time
from pathlib import Path
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import unquote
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
CHECKOUT_URL = f"{BASE_URL}/order/checkout"
# Сессионная кука аккаунта donatov (Laravel): вход без пароля, поэтому
# Maxim подключает живую сессию кукой из своего браузера.
SESSION_COOKIE = "donat"


class DonatovCartError(Exception):
    """Корзину donatov создать не удалось (текст безопасен для админа)."""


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


def parse_good(page_html: str) -> dict[str, Any]:
    """Товар страницы: {id, type, credential} из встроенного JSON.

    credential — имя поля получателя в credentials запроса корзины
    (у Telegram Stars это "uid"). Пустой dict, если не распозналось.
    """
    text = html.unescape(page_html or "")
    match = re.search(r'"good"\s*:\s*\{\s*"id"\s*:\s*(\d+)\s*,'
                      r'\s*"type"\s*:\s*"([a-z]+)"', text)
    if not match:
        return {}
    credential = "uid"
    cred = re.search(r'"credentials"\s*:\s*\{', text)
    if cred:
        data = _balanced_json(text, cred.end() - 1)
        if isinstance(data, dict) and data:
            credential = str(next(iter(data)))
    return {"id": int(match.group(1)), "type": match.group(2),
            "credential": credential}


def parse_cookie_input(text: str) -> str:
    """Кука сессии из ввода Maxim: «donat=...», вся строка Cookie
    или голое значение. Возвращает значение куки donat или ""."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    for part in raw.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip() == SESSION_COOKIE and value.strip():
            return value.strip().strip('"')
    if len(raw) >= 20 and re.fullmatch(r"[A-Za-z0-9+/=_%.\-]+", raw):
        return raw.strip('"')
    return ""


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

    # --- аккаунт и предварительный заказ (корзина, 1.9.43) -----------------
    # Maxim входит в donatov без пароля (magic-link/Google/TG/VK), поэтому
    # бот работает под его живой сессией: кука donat хранится отдельно
    # (storage/donatov_session.json, права 600), в логи/панель не попадает.
    # Флоу сайта: «Купить» на странице товара = POST /order/create-cart
    # {type, good_id, packs:[pack_id], credentials:{uid:"@username"}},
    # товар ложится в корзину аккаунта, checkout переживает перезагрузку.
    # Заказ/номер до оплаты не создаётся; «Создать покупку» и оплату
    # нажимает сам Maxim — деньги бот не трогает.
    @property
    def session_path(self) -> Path:
        return self.path.with_name("donatov_session.json")

    def has_session(self) -> bool:
        return bool(self._session_cookie())

    def _session_cookie(self) -> str:
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
            return str(data.get("cookie") or "") if isinstance(data, dict) \
                else ""
        except Exception:  # noqa: BLE001
            return ""

    def set_session(self, text: str) -> bool:
        """Сохранить куку из ввода Maxim. False — не распознал."""
        cookie = parse_cookie_input(text)
        if not cookie:
            return False
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.session_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"cookie": cookie}), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.session_path)
        os.chmod(self.session_path, 0o600)
        return True

    def clear_session(self) -> None:
        try:
            self.session_path.unlink()
        except FileNotFoundError:
            pass

    def _http(self, http: Any = None) -> Any:
        if http is not None:
            return http
        import requests
        return requests.Session()

    def _headers(self, cookie: str, extra: dict | None = None) -> dict:
        headers = {"User-Agent": USER_AGENT,
                   "Accept-Language": "ru-RU,ru;q=0.9",
                   "Cookie": f"{SESSION_COOKIE}={cookie}"}
        headers.update(extra or {})
        return headers

    def check_session(self, http: Any = None) -> bool:
        """Сессия жива? Профиль гостю редиректит на /login."""
        cookie = self._session_cookie()
        if not cookie:
            return False
        try:
            response = self._http(http).get(
                f"{BASE_URL}/profile/orders",
                headers=self._headers(cookie), timeout=20,
                allow_redirects=False)
        except Exception:  # noqa: BLE001
            logger.warning("Donatov: проверка сессии не удалась")
            return False
        if response.status_code != 200:
            return False
        return "/login" not in str(getattr(response, "url", "") or "")

    def choose_paymethod(self, good_id: Any, amount_rub: float,
                         cookie: str, http: Any) -> dict[str, Any] | None:
        """Самый дешёвый способ оплаты среди СБП и картой.

        Способы и комиссии отдаёт GET /paymethods/json?good_id=...
        (id, name, fee %, meta.amount_min/max). Крипто/CryptoBot/
        DCoin/SberPay/ЕРИП не выбираем — только СБП и «Картой», как
        просил Maxim. Выбор на сайте клиентский (localStorage его
        браузера), серверно отметить плитку нельзя — бот называет
        способ в уведомлении, Maxim жмёт его сам. None — прочитать
        способы не удалось.
        """
        try:
            response = http.get(
                f"{BASE_URL}/paymethods/json",
                params={"good_id": good_id},
                headers=self._headers(cookie, {
                    "X-Requested-With": "XMLHttpRequest"}),
                timeout=20)
            methods = response.json().get("data") or []
        except Exception:  # noqa: BLE001
            logger.warning("Donatov: способы оплаты не прочитались")
            return None
        best = None
        for method in methods:
            if not isinstance(method, dict):
                continue
            name = str(method.get("name") or "")
            lowered = name.casefold()
            is_sbp = "сбп" in lowered
            if not is_sbp and "карт" not in lowered:
                continue
            try:
                fee = float(method.get("fee"))
            except (TypeError, ValueError):
                continue
            meta = method.get("meta") or {}
            try:
                if meta.get("amount_min") is not None and \
                        amount_rub < float(meta["amount_min"]):
                    continue
                if meta.get("amount_max") is not None and \
                        amount_rub > float(meta["amount_max"]):
                    continue
            except (TypeError, ValueError):
                pass
            key = (fee, 0 if is_sbp else 1)
            if best is None or key < best[0]:
                best = (key, {"id": method.get("id"), "name": name,
                              "fee": fee,
                              "total": float(
                                  (Decimal(str(amount_rub))
                                   * (1 + Decimal(str(fee)) / 100))
                                  .quantize(Decimal("0.01"),
                                            rounding=ROUND_HALF_UP))})
        return best[1] if best else None

    def add_to_cart(self, binding: dict[str, Any], username: str,
                    amount: int = 1, http: Any = None) -> dict[str, Any]:
        """Положить пакет привязанного лота в корзину аккаунта Maxim.

        Возвращает {pack_name, price, checkout_url}. Ошибка —
        DonatovCartError с безопасным текстом (без куки).
        """
        cookie = self._session_cookie()
        if not cookie:
            raise DonatovCartError("аккаунт donatov не подключён")
        slug = normalize_slug(str(binding.get("slug") or ""))
        if not slug:
            raise DonatovCartError("у лота нет страницы donatov")
        session = self._http(http)
        try:
            page = session.get(f"{BASE_URL}/{slug}",
                               headers=self._headers(cookie), timeout=20)
            page.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            raise DonatovCartError(
                f"страница donatov не открылась ({type(exc).__name__})"
            ) from exc
        good = parse_good(page.text)
        pack = find_pack(parse_packs(page.text), binding.get("nominal"),
                         str(binding.get("label") or ""))
        if not good or pack is None or not pack.get("id"):
            raise DonatovCartError("пакет на странице donatov не нашёлся")
        # Laravel CSRF: свежий XSRF-TOKEN ставит ответ страницы товара,
        # axios сайта шлёт его заголовком X-XSRF-TOKEN.
        xsrf = ""
        cookies = getattr(page, "cookies", None)
        try:
            xsrf = str(cookies.get("XSRF-TOKEN") or "") if cookies else ""
        except Exception:  # noqa: BLE001
            xsrf = ""
        if not xsrf:
            match = re.search(r"XSRF-TOKEN=([^;]+)",
                              str(page.headers.get("Set-Cookie") or ""))
            xsrf = match.group(1) if match else ""
        count = max(1, int(amount or 1))
        body = {"type": good["type"], "good_id": good["id"],
                "packs": [pack["id"]] * count,
                "credentials": {good["credential"]: f"@{username}"}}
        cookie_header = f"{SESSION_COOKIE}={cookie}"
        if xsrf:
            cookie_header += f"; XSRF-TOKEN={xsrf}"
        try:
            response = session.post(
                f"{BASE_URL}/order/create-cart", json=body,
                headers=self._headers(cookie, {
                    "Cookie": cookie_header,
                    "X-XSRF-TOKEN": unquote(xsrf),
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{BASE_URL}/{slug}",
                }), timeout=20)
        except Exception as exc:  # noqa: BLE001
            raise DonatovCartError(
                f"запрос корзины не ушёл ({type(exc).__name__})") from exc
        if response.status_code in (401, 403, 419):
            raise DonatovCartError(
                "сессия donatov протухла — подключи куку заново "
                "в разделе «🏪 Donatov»")
        if response.status_code >= 400:
            raise DonatovCartError(
                f"donatov ответил {response.status_code} на корзину")
        price = round(float(pack["price"]) * count, 2)
        return {"pack_name": pack["name"], "price": price,
                "checkout_url": CHECKOUT_URL,
                "paymethod": self.choose_paymethod(
                    good["id"], price, cookie, session)}
