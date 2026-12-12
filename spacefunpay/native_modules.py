"""Встроенные модули SpaceFunPay (бывшие плагины Cardinal, написаны с нуля).

Сюда переехали по функционалу, но собственным кодом:
- напоминание подтвердить заказ (confirm reminder);
- повторные напоминания об отзыве (review reminder; разовая просьба после
  подтверждения уже есть как order_confirm_reply, здесь только повторы);
- авто-возврат заказа покупателя из чёрного списка + ЧС за низкую оценку
  (autoback; возврат за отзыв сознательно НЕ автоматизируется);
- ограничения рейтинга SRAS (sras info);
- старые неподтверждённые заказы (list old orders);
- расширенная статистика профиля (adv profile stat);
- демпинг/оптимизатор цен (price optimizer): мониторинг конкурентов,
  правила мин/макс/шаг по лотам; по умолчанию только уведомления,
  цены меняет только после явного включения автоцен в панели.

Безопасность: всё, что трогает деньги/цены/сообщения покупателям,
по умолчанию выключено. Состояние переживает рестарт (storage/native_modules.json),
долгая работа — в фоновом потоке, ошибки логируются и бота не роняют.
"""
from __future__ import annotations

import html
import json
import logging
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import templates
from .donatov import Donatov
from .schedules import Scheduler
from .support_tickets import build_ticket_texts, classify_chat_with_ai

logger = logging.getLogger("spacefunpay.native")

DEFAULT_NATIVE: dict[str, Any] = {
    "confirm_reminder": {
        "enabled": True,
        "delay_hours": 12,
        "template": (
            "⚠️ Напоминание: заказ всё ещё не подтверждён!\n\n"
            "Прошло более $delay часов с момента выполнения вашего заказа.\n"
            "Пожалуйста, подтвердите получение, чтобы сделка успешно завершилась.\n\n"
            "🔗 Подтвердить заказ: https://funpay.com/orders/$order_id\n\n"
            "Если всё в порядке — просто нажмите «Подтвердить выполнение "
            "заказа», это займёт пару секунд 🙌🏻"
        ),
        "notify_admin": True,
        # 1.9.44: перед напоминанием эвристика+ИИ проверяют чат —
        # напоминаем только если чётко видно, что заказ выполнен.
        "ai_check": True,
    },
    "review_reminder": {
        "enabled": False,          # повторы; первая просьба — order_confirm_reply
        "attempts": 1,             # сколько повторных напоминаний максимум
        "interval_hours": 24,
        "template": (
            "💫 ▸ Буду очень благодарен, если оставите отзыв к нашему заказу. "
            "Это поможет мне в работе и будет полезно будущим покупателям"
        ),
        "min_amount": 1,
        "max_amount": 100000,
        "ignore_list": [],
    },
    "auto_refund": {
        "enabled": False,
        "blacklist_refund": False,     # возврат заказа покупателя из ЧС
        "blacklist_max_amount": 0,     # потолок суммы возврата, 0 = не задан
        "blacklist_message": (
            "❌ Так как Вы в чёрном списке у продавца, ваша покупка была "
            "автоматически возвращена на ваш баланс\n"
            "————————————"
        ),
        "add_blacklist_max_stars": 0,  # ЧС за отзыв <= N звёзд, 0 = выключено
    },
    "sras": {"notify": False},
    "old_orders": {"threshold_hours": 24},
    # Тексты тикетов в поддержку по неподтверждённым заказам старше
    # 24 ч: бот выдаёт готовые тексты, Maxim отправляет вручную
    # (1.9.20, с 1.9.23 без автоотправки — support режет IP сервера).
    "support_tickets": {"enabled": True, "threshold_hours": 24,
                        "ai_enabled": True},  # ИИ-анализ чатов g4f (1.9.21)
    # Donatov (1.9.35): поставщик части товаров (Telegram Stars и т.п.),
    # цены сверяются по расписанию, закуп правила обновляется сам.
    "donatov": {"interval_minutes": 60, "threshold": 1,
                        "cart_enabled": True},  # корзина по заказу (1.9.43)
    "price_optimizer": {
        "enabled": False,
        "mode": "notify",          # notify | auto (auto — менять цены)
        "interval_minutes": 1,     # Maxim задаёт сам в панели, дефолт 1 мин
        "sbp_interval_minutes": 60,  # проверка ставок СБП; та же настройка
        # редактируется в демпинге и в «⏰ Время», дублей нет
        "currency": "₽",
        "min_profit": 0,           # мин. прибыль ₽ к цене лота в поле;
        # 0 = выключено, задаётся на главном экране демпинга
        # Кэшбек банка (1.9.7): режим и группы игр. Дефолты текущее
        # поведение не меняют: режим без кэшбека, группы пусты.
        "cashback_mode": "without",  # with | without
        "cashback_games": [],        # игры с изменением кэшбека
        "cashback_no_games": [],     # игры без кэшбека
        "withdraw_fee_percent": 3,   # комиссия на вывод, %
        "competitors_limit": 10,
        "notify_admin": True,
        # Шаблон по умолчанию для автозаполнения новых правил (Maxim
        # задаёт один раз, вручную по каждому лоту вбивать не надо).
        "tpl_price_step": 0.01,
        "tpl_rounding": 0.01,
        "tpl_min_rating": 3,
        "tpl_skip_no_rating": True,
        "tpl_outbid_offline": False,
        "tpl_min_percent": 10,     # мин. цена = текущая СБП-цена минус %
        "tpl_max_price": 99999,
    },
}


def _enum_name(value: Any) -> str:
    name = getattr(value, "name", None)
    return str(name if name is not None else (value or "")).upper()


def _price(order: Any) -> float:
    try:
        return float(getattr(order, "price", getattr(order, "sum", 0)) or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_sras_html(text: str) -> dict[str, int]:
    """Ограничения SRAS из HTML: {ссылка раздела: допустимые звёзды}.

    Защитный парсинг без bs4: строки таблицы со ссылкой на раздел
    (lots/<id>/ или chips/<id>/) и числом звёзд рядом.
    """
    result: dict[str, int] = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", text or "", re.S | re.I):
        link = re.search(r'href="[^"]*/(lots|chips)/(\d+)/?"', row)
        if not link:
            continue
        stars = re.findall(r"(\d)\s*(?:⭐|зв)", row)
        if not stars:
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
            nums = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
            nums = [n for n in nums if re.fullmatch(r"[1-5]", n)]
            stars = nums[-1:] if nums else []
        if stars:
            result[f"{link.group(1)}/{link.group(2)}"] = int(stars[-1])
    return result


def _phrase_in(phrase: str, title_low: str) -> bool:
    """Фраза в названии; числа — только отдельным токеном (60 не в 600)."""
    phrase = phrase.strip().casefold()
    if not phrase:
        return False
    pattern = re.escape(phrase)
    if phrase[0].isalnum():
        pattern = r"(?<![\w])" + pattern
    if phrase[-1].isalnum():
        pattern += r"(?![\w])"
    return re.search(pattern, title_low) is not None


def trigger_matches(triggers: str, title: str) -> bool:
    """Совпадение названия лота конкурента с ключевыми словами правила.

    Логика Maxim (как в AutoDemping): ключевые слова через «|» —
    альтернативы, лот подходит, если в описании есть любое из них
    («300 gold | 300 золота»). Запятая внутри альтернативы — обязательные
    части («100 золота, пополнение по id» = нужны обе фразы), так записаны
    импортированные правила. Без учёта регистра.
    """
    title_low = (title or "").casefold()
    alternatives = [a.strip() for a in (triggers or "").split("|")
                    if a.strip()]
    if not alternatives:
        return False
    for alternative in alternatives:
        parts = [p.strip() for p in alternative.split(",") if p.strip()]
        if parts and all(_phrase_in(part, title_low) for part in parts):
            return True
    return False


# Поля правила демпинга 1.9.0. «Друзья», «Мин. 1₽» и «Автоключи» из
# старого плагина Maxim убрал — при сохранении правила они вычищаются.
DEMPING_RULE_FIELDS = (
    "active", "triggers", "min_price", "min_base_price", "max_price",
    "purchase_price",  # обычная цена покупки без кэшбека (1.9.7)
    "price_step",
    "rounding", "min_rating", "skip_no_rating", "outbid_offline",
    "subcategory_id", "title",
)


def normalize_demping_rule(rule: dict[str, Any]) -> dict[str, Any]:
    """Правило демпинга к модели 1.9.0 без лишних полей старого плагина."""
    out: dict[str, Any] = {}
    for field in DEMPING_RULE_FIELDS:
        if field in rule:
            out[field] = rule[field]
    out.setdefault("active", True)
    out.setdefault("triggers", "")
    out.setdefault("min_price", 0)
    # 1.9.1: просто цена, которую Maxim хочет получать; min_price —
    # производный пол в СБП-цене покупателя (min_base_price * ставка
    # категории), пересчитывается при смене ставки.
    out.setdefault("min_base_price", 0)
    # 1.9.7: цена покупки без кэшбека; 0 = не задана, пол как раньше.
    out.setdefault("purchase_price", 0)
    out.setdefault("max_price", 99999)
    out.setdefault("price_step", 0.01)
    out.setdefault("rounding", 0.01)
    out.setdefault("min_rating", 0)
    out.setdefault("skip_no_rating", True)
    out.setdefault("outbid_offline", False)
    return out


# Синонимы валют/товаров для автогенерации ключевых слов из названия лота.
_CURRENCY_SYNONYMS = {
    "gold": ("gold", "золота"), "золота": ("золота", "gold"),
    "золото": ("золото", "gold"), "алмазов": ("алмазов", "diamonds"),
    "алмазы": ("алмазы", "diamonds"), "diamonds": ("diamonds", "алмазов"),
    "diamond": ("diamond", "алмазов"), "bc": ("BC", "Black Coin"),
    "кристаллов": ("кристаллов", "crystals"),
    "кристаллы": ("кристаллы", "crystals"),
    "монет": ("монет", "coins"), "coins": ("coins", "монет"),
    "гемов": ("гемов", "gems"), "gems": ("gems", "гемов"),
    "рубинов": ("рубинов", "rubies"), "серебра": ("серебра", "silver"),
    "m-cash": ("M-Cash",), "mcash": ("M-Cash",),
}
_STOPWORDS = {"быстро", "продам", "дёшево", "дешево", "выгодно", "онлайн",
              "сразу", "мгновенно", "пополнение", "по", "id", "айди",
              "без", "входа", "аккаунт", "скидка", "акция", "топ"}


def auto_triggers(title: str, description: str = "") -> str:
    """Ключевые слова правила из названия лота, без ручного ввода.

    Номинал + валюта/товар и варианты через «|»: «300 gold» ->
    «300 gold | 300 золота», «60 алмазов» -> «60 алмазов | 60 diamonds».
    Без номинала — ядро названия без служебных слов.
    """
    text = f"{title or ''} {description or ''}".strip()
    variants: list[str] = []

    def add(value: str) -> None:
        value = re.sub(r"\s+", " ", value).strip(" |,-")
        if value and value.casefold() not in {v.casefold() for v in variants}:
            variants.append(value)

    for amount, word in re.findall(
            r"(\d[\d\s]{0,9}?)\s*([A-Za-zА-Яа-яЁё][\w\-]*)", text):
        amount = re.sub(r"\s+", "", amount)
        synonyms = _CURRENCY_SYNONYMS.get(word.casefold())
        if synonyms:
            for synonym in synonyms:
                add(f"{amount} {synonym}")
            break
    if not variants:
        # Номинал без известной валюты: «86 примогемов» и т.п.
        match = re.search(r"(\d[\d\s]{0,9}?)\s*([A-Za-zА-Яа-яЁё][\w\-]*)",
                          text)
        if match:
            add(f"{re.sub(r'\s+', '', match.group(1))} {match.group(2)}")
    if not variants:
        words = [w for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9\-]+", text)
                 if w.casefold() not in _STOPWORDS]
        if words:
            add(" ".join(words[:4]))
    return " | ".join(variants[:4])



# Слова, которые не называют товар: автоподсказка из них цепляется
# за чужие лоты («любой донат, цена за 1 руб» -> «1 руб»).
_GENERIC_TRIGGER_WORDS = {
    "руб", "рублей", "рубля", "р", "донат", "доната", "любой",
    "любая", "цена", "цены", "шт", "штук", "магазин", "магазина",
    "товар", "товара", "услуга", "услуги", "прочее", "другое",
    "дней", "дня", "день", "уровней", "уровня", "уровень",
}
_KNOWN_PRODUCT_WORDS = {
    "pass", "premium", "премиум", "пропуск", "подписка", "скин",
    "аккаунт", "ключ", "код", "сертификат", "звёзд", "звезд",
    "stars", "nitro", "boost", "буст",
}


def suggest_triggers(title: str,
                     subcategory: str = "") -> tuple[str, bool]:
    """Предложение ключевых слов и можно ли ему доверять.

    Надёжно: номинал с известной валютой («300 gold»), номинал с
    конкретным товаром («86 примогемов») или известное название
    товара без номинала («Сумеречный пропуск», «Gold Pass»).
    Название без номинала и товара («Любой донат с магазина — цена
    за 1 руб») даёт пустую подсказку и False: ключи задаёт человек,
    иначе демпинг будет цепляться за чужие лоты.
    """
    # Только название: раздел нельзя склеивать с числом из названия
    # («Лот 00» + раздел «Алмазы» — не «00 алмазов»).
    text = str(title or "").strip()
    low = text.casefold()
    for amount, word in re.findall(
            r"(\d[\d\s]{0,9}?)\s*([A-Za-zА-Яа-яЁё][\w\-]*)", text):
        if word.casefold() in _CURRENCY_SYNONYMS:
            return auto_triggers(title), True
    words = {w.casefold() for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9\-]+", low)}
    if words & _KNOWN_PRODUCT_WORDS:
        core = [w for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9\-]+", title or "")
                if w.casefold() not in _STOPWORDS
                and w.casefold() not in _GENERIC_TRIGGER_WORDS]
        if core:
            return " ".join(core[:4]), True
    match = re.search(r"(\d[\d\s]{0,9}?)\s*([A-Za-zА-Яа-яЁё][\w\-]*)",
                      text)
    if match:
        word = match.group(2).casefold()
        if word not in _GENERIC_TRIGGER_WORDS and word not in _STOPWORDS:
            return auto_triggers(title), True
        # Номинал есть, но товар не назван («1 руб»): дальше по
        # названию товара тоже нет, если нет известного слова ниже.
    return "", False


def build_rule_from_lot(lot: dict[str, Any], template: dict[str, Any],
                        sbp_coef: float | None = None) -> dict[str, Any]:
    """Правило демпинга из лота и общего шаблона, без ручного ввода.

    Ключи генерируются из названия, мин. цена — текущая СБП-цена лота
    минус заданный в шаблоне процент, остальное — из шаблона.
    """
    title = str(lot.get("title") or "")
    # price в кэше — цена покупателя; базовая отдельно в base_price,
    # без неё выводится обратным делением на ставку (1.9.17).
    buyer_price = float(lot.get("price") or 0)
    base_price = float(lot.get("base_price") or 0)
    if not base_price and buyer_price > 0 and sbp_coef:
        base_price = buyer_price / sbp_coef
    if not buyer_price and base_price > 0 and sbp_coef:
        buyer_price = base_price * sbp_coef
    percent = float(template.get("tpl_min_percent") or 0)
    min_price = 0.0
    min_base_price = 0.0
    if buyer_price > 0:
        min_base_price = math.ceil(base_price * (1 - percent / 100) * 1000 - 1e-9) / 1000
        min_price = ceil_money(buyer_price * (1 - percent / 100))
    return normalize_demping_rule({
        "active": True,
        "triggers": auto_triggers(title, str(lot.get("subcategory_name")
                                             or "")),
        "min_price": min_price,
        "min_base_price": min_base_price,
        "max_price": template.get("tpl_max_price", 99999),
        "price_step": template.get("tpl_price_step", 0.01),
        "rounding": template.get("tpl_rounding", 0.01),
        "min_rating": template.get("tpl_min_rating", 3),
        "skip_no_rating": template.get("tpl_skip_no_rating", True),
        "outbid_offline": template.get("tpl_outbid_offline", False),
        "subcategory_id": lot.get("subcategory_id"),
        "title": title,
    })


def sbp_coefficient_from_methods(methods: Any, base_price: float) -> float | None:
    """Коэффициент СБП-цены покупателя к базовой цене из calc/методов.

    methods — PaymentMethod из FunPayAPI calc() или calc_result лота:
    ищем «СБП (оплата по QR)» в рублях. None, если метода нет.
    """
    if not base_price:
        return None
    best = None
    for method in methods or []:
        name = str(getattr(method, "name", "") or "")
        currency = str(getattr(getattr(method, "currency", ""), "name",
                               getattr(method, "currency", "") or ""))
        if currency not in ("RUB", "₽", ""):
            continue
        try:
            price = float(getattr(method, "price", 0) or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        if "СБП" in name.upper() or "QR" in name.upper():
            return price / float(base_price)
        if best is None or price < best:
            best = price
    # СБП не нашёлся: самая дешёвая рублёвая цена покупателя — честный
    # фолбэк, именно её покупатель видит в списке лотов.
    return best / float(base_price) if best else None


def buyer_to_base_price(buyer_price: float, coefficient: float) -> float:
    """Базовая цена лота для заданной СБП-цены покупателя.

    Округляем вверх до 0.001, чтобы цена покупателя не ушла ниже цели
    (и ниже мин. цены правила) из-за округления.
    """
    return math.ceil(buyer_price / coefficient * 1000 - 1e-9) / 1000


def ceil_money(value: float) -> float:
    """Вверх до копеек: пол цены покупателя не округляем вниз."""
    return math.ceil(float(value) * 100 - 1e-9) / 100


# Группы игр кэшбека: игра только в одной группе (1.9.7).
CASHBACK_GROUPS = ("cashback_games", "cashback_no_games")


def cashback_amount(price: float) -> float:
    """Кэшбек банка: 1 ₽ за каждые целые 100 ₽ покупки.

    100 → 1, 200 → 2, 1000 → 10, 99 → 0, 150 → 1.
    """
    try:
        value = float(price or 0)
    except (TypeError, ValueError):
        return 0.0
    return float(int(value // 100)) if value > 0 else 0.0


def purchase_floor_breakdown(purchase_price: float,
                             coef: float | None,
                             min_profit: float = 0,
                             fee_percent: float = 3,
                             cashback_applies: bool = False) -> dict:
    """Разбор пола цены продажи от обычной цены покупки без кэшбека.

    Комиссия на вывод берётся от цены продажи самой (поле «Цена»
    лота), ставка СБП — тоже от неё. Пол базовой цены продажи
    покрывает себестоимость (покупка минус кэшбек по режиму) +
    мин. прибыль + комиссию от самой цены продажи:
    цена_продажи = (себестоимость + прибыль) / (1 − комиссия).
    Мин по СБП = цена_продажи × ставка СБП категории.
    Пример: покупка 100, кэшбек 1 → 99, прибыль 10 →
    (99 + 10) / 0.97 = 112.37 базовая, ×1.16 = 130.35 по СБП.
    """
    purchase = float(purchase_price or 0)
    cashback = cashback_amount(purchase) if cashback_applies else 0.0
    cost = purchase - cashback
    profit = float(min_profit or 0)
    fee_rate = min(0.99, max(0.0, float(fee_percent or 0) / 100))
    # Вверх до тысячных (точность поля «Цена» FunPay): округление
    # вниз/к ближайшей копейке съедало мин. прибыль (1.9.20).
    base_needed = math.ceil(
        (cost + profit) / (1 - fee_rate) * 1000 - 1e-9) / 1000
    fee = round(base_needed * fee_rate, 2)
    floor = ceil_money(base_needed * (coef or 1))
    return {"purchase_price": purchase, "cashback": cashback,
            "cost": round(cost, 2), "fee_percent": float(fee_percent or 0),
            "fee": fee, "min_profit": profit,
            "base_needed": base_needed, "coef": coef, "floor": floor}


def _esc_title(title: str) -> str:
    return html.escape(str(title))


def choose_competitor(competitors: list[Any],
                      floor: float) -> tuple[Any | None, int]:
    """Цель демпинга: первый конкурент ВЫШЕ пола (1.9.16).

    Конкуренты с ценой не выше пола (мин. цены по СБП от закупа)
    игнорируются полностью — они продают в минус, гнаться за ними
    незачем. competitors уже отсортированы по цене и прошли фильтры
    правила (рейтинг, без рейтинга, оффлайн). Возвращает
    (лот-цель или None, сколько конкурентов проигнорировано ниже пола).
    """
    if not floor:
        return (competitors[0] if competitors else None), 0
    ignored = 0
    for lot in competitors:
        if float(getattr(lot, "price", 0) or 0) > floor:
            return lot, ignored
        ignored += 1
    return None, ignored


def target_price(competitor_price: float | None, rule: dict[str, Any],
                 current_price: float | None,
                 all_below_floor: bool = False) -> float | None:
    """Целевая цена по правилу демпинга или None, если менять не надо.

    Подрезаем конкурента-цель (первого выше пола, см. choose_competitor)
    на шаг, но не ниже min_price и не выше max_price; цена может и
    подниматься к цели, и опускаться. Все конкуренты ниже пола —
    стоим на поле. Без конкурентов — поднимаемся к max, если он задан
    осмысленно (< 99999). Округление к rounding.
    """
    step = float(rule.get("price_step") or 0.01)
    floor = float(rule.get("min_price") or 0)
    cap = float(rule.get("max_price") or 0)
    rounding = float(rule.get("rounding") or 0.01) or 0.01
    if competitor_price is not None:
        target = competitor_price - step
    elif all_below_floor and floor:
        target = floor
    elif cap and cap < 99999:
        target = cap
    else:
        return None
    if floor:
        target = max(target, floor)
    if cap:
        target = min(target, cap)
    target = round(math.floor(target / rounding + 1e-9) * rounding, 2)
    if floor and target < floor:
        target = round(floor, 2)
    if current_price is not None and abs(target - float(current_price)) < 0.005:
        return None
    return target


class NativeModules:
    """Фоновые встроенные модули; движок отдаёт события, панель — настройки."""

    def __init__(self, base_dir: str | Path, config: Any,
                 notify: Callable[..., Any] | None = None):
        self.base_dir = Path(base_dir)
        self.config = config
        self._notify = notify or (lambda *a, **k: None)
        # Уведомления демпинга — в General синк-группы (app подставляет
        # chat_sync.send_to_general); None/False — фолбэк в личку админу.
        self.group_notify: Callable[[str], bool] | None = None
        self.engine: Any = None          # FunPayEngine (app)
        self.state_path = self.base_dir / "storage" / "native_modules.json"
        self.rules_path = self.base_dir / "storage" / "price_optimizer.json"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.scheduler = Scheduler(config)
        self._old_orders_cache: tuple[float, str] | None = None
        self._stats_cache: tuple[float, str] | None = None
        self.state: dict[str, Any] = {
            "confirm_queue": {},     # order_id -> {chat_id, buyer, due, title}
            "review_queue": {},      # order_id -> {chat_id, buyer, due, sent}
            "refund_attempted": [],
            "sras_snapshot": None,
            "price_last": {},        # lot_id -> {price, competitor, at}
            "sbp_coef": {},          # subcategory_id -> {coef, at}
            "sbp_notified": {},      # subcategory_id -> coef из уведомления
            "sbp_backoff_until": 0,
            "sbp_backoff_step": 0,
            "price_backoff_until": 0,
            "price_backoff_step": 0,
            "support_issued": {},    # order_id -> ts выдачи текста
            "support_last_issued": 0,
            "support_next_check": 0,
            "support_preview": None,  # {at, list1, list2, reasons}
            "donatov_cart_orders": {},  # order_id -> {status, at}
            "confirm_recheck_1945": False,
        }
        self._sleep = time.sleep
        self.donatov = Donatov(
            self.base_dir,
            get_purchase=lambda lot_id: float(
                (self.price_rules().get(str(lot_id)) or {})
                .get("purchase_price") or 0),
            set_purchase=lambda lot_id, price: self.update_price_rule(
                lot_id, purchase_price=round(float(price), 2)),
            sale_price_label=self._donatov_sale_label,
            notify=lambda text, **kw: self._notify_admin(text, **kw))
        self.load_state()

    # Последние запуски циклов живут в расписаниях (переживают рестарт).
    @property
    def _last_price_cycle(self) -> float:
        return self.scheduler.last_run("demping")

    @_last_price_cycle.setter
    def _last_price_cycle(self, value: float) -> None:
        self.scheduler.set_last_run("demping", value)

    @property
    def _last_sbp_check(self) -> float:
        return self.scheduler.last_run("sbp_rates")

    @_last_sbp_check.setter
    def _last_sbp_check(self, value: float) -> None:
        self.scheduler.set_last_run("sbp_rates", value)

    @property
    def _last_sras_check(self) -> float:
        return self.scheduler.last_run("sras")

    @_last_sras_check.setter
    def _last_sras_check(self, value: float) -> None:
        self.scheduler.set_last_run("sras", value)

    # --- настройки -------------------------------------------------------------
    def settings(self, name: str) -> dict[str, Any]:
        raw = self.config.section("native").get(name)
        merged = dict(DEFAULT_NATIVE.get(name) or {})
        if isinstance(raw, dict):
            merged.update(raw)
        if name == "price_optimizer":
            # 1.9.9: третьей группы кэшбека больше нет; старый ключ
            # в конфиге игнорируем, игры из неё не заморожены.
            merged.pop("cashback_frozen_games", None)
        return merged

    def set_setting(self, name: str, key: str, value: Any) -> None:
        with self.config._lock:
            section = self.config.section("native").setdefault(name, {})
            if not isinstance(section, dict):
                section = {}
                self.config.section("native")[name] = section
            section[key] = value
            self.config.save()
        if name == "confirm_reminder" and key == "delay_hours":
            # Новая задержка действует и на уже оплаченные заказы:
            # срок напоминания пересчитывается от оплаты.
            try:
                delay = max(0.01, float(value or 12)) * 3600
            except (TypeError, ValueError):
                return
            with self._lock:
                changed = False
                for item in self.state["confirm_queue"].values():
                    paid_at = float(item.get("paid_at") or 0)
                    if paid_at:
                        item["due"] = paid_at + delay
                        changed = True
                if changed:
                    self.save_state()

    def toggle(self, name: str, key: str = "enabled") -> bool:
        value = not bool(self.settings(name).get(key))
        self.set_setting(name, key, value)
        return value

    # --- состояние ---------------------------------------------------------------
    def load_state(self) -> None:
        try:
            if self.state_path.exists():
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in self.state:
                        if key in data:
                            self.state[key] = data[key]
                    # 1.9.23: отправленные тикеты -> выданные тексты,
                    # чтобы автоуведомление не повторило те же заказы.
                    if not self.state.get("support_issued") \
                            and isinstance(data.get("support_sent"), dict):
                        self.state["support_issued"] = data["support_sent"]
                    # 1.9.45: напоминания, отложенные из-за бага чтения
                    # чата (node_name), перепроверить сразу, а не через
                    # 6 часов; ai_notified сбрасываем, чтобы честный
                    # отказ снова уведомил админа.
                    if not data.get("confirm_recheck_1945"):
                        self.state["confirm_recheck_1945"] = True
                        for item in self.state["confirm_queue"].values():
                            if isinstance(item, dict) \
                                    and item.get("ai_notified"):
                                item["due"] = 0
                                item.pop("ai_notified", None)
                    if not self.state.get("support_last_issued"):
                        self.state["support_last_issued"] = float(
                            data.get("support_last_ticket") or 0)
        except Exception:  # noqa: BLE001
            logger.warning("Состояние встроенных модулей не прочиталось",
                           exc_info=True)

    def save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception:  # noqa: BLE001
            logger.warning("Состояние встроенных модулей не сохранилось",
                           exc_info=True)

    def price_rules(self) -> dict[str, Any]:
        try:
            if self.rules_path.exists():
                data = json.loads(self.rules_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            logger.warning("Правила демпинга не прочитались", exc_info=True)
        return {}

    def save_price_rules(self, rules: dict[str, Any]) -> None:
        clean = {str(lot_id): normalize_demping_rule(rule)
                 for lot_id, rule in (rules or {}).items()
                 if isinstance(rule, dict)}
        self.rules_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.rules_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.rules_path)

    def update_price_rule(self, lot_id: Any, **fields: Any) -> dict[str, Any]:
        """Изменить поля правила одного лота (offer id) и сохранить."""
        rules = self.price_rules()
        rule = normalize_demping_rule(rules.get(str(lot_id)) or {})
        rule.update(fields)
        rules[str(lot_id)] = rule
        self.save_price_rules(rules)
        return rule

    def delete_price_rule(self, lot_id: Any) -> bool:
        rules = self.price_rules()
        if str(lot_id) not in rules:
            return False
        rules.pop(str(lot_id), None)
        self.save_price_rules(rules)
        return True

    def mass_add_rules(self, lots: list[dict[str, Any]],
                       progress: Any = None) -> dict[str, int]:
        """Массово добавить правила для лотов без правила, в один тап.

        Существующие (в т.ч. импортированные) правила не трогаем.
        Ключи и мин. цена заполняются автоматически из лота и шаблона;
        коэффициент СБП берётся один раз на раздел (кэш на сутки).
        """
        rules = self.price_rules()
        template = self.settings("price_optimizer")
        stats = {"added": 0, "skipped": 0}
        coefs: dict[Any, float | None] = {}
        total = len(lots)
        for index, lot in enumerate(lots, 1):
            lot_id = str(lot.get("id") or "")
            if not lot_id or lot_id in rules:
                stats["skipped"] += 1
                continue
            sub_id = lot.get("subcategory_id")
            if sub_id not in coefs:
                coefs[sub_id] = (self.sbp_coefficient(int(sub_id))
                                 if sub_id else None)
            rules[lot_id] = build_rule_from_lot(lot, template, coefs[sub_id])
            stats["added"] += 1
            if progress and (index % 50 == 0 or index == total):
                progress(index, total, stats["added"])
        if stats["added"]:
            self.save_price_rules(rules)
        return stats

    def apply_template_to_rules(self) -> int:
        """Применить общий шаблон ко всем существующим правилам.

        Шаг, округление, рейтинг, без рейтинга, оффлайн. Ключи и мин.
        цена каждого лота не трогаются — они точечные.
        """
        template = self.settings("price_optimizer")
        rules = self.price_rules()
        for lot_id, rule in rules.items():
            if not isinstance(rule, dict):
                continue
            rule = normalize_demping_rule(rule)
            rule.update({
                "price_step": template.get("tpl_price_step", 0.01),
                "rounding": template.get("tpl_rounding", 0.01),
                "min_rating": template.get("tpl_min_rating", 3),
                "skip_no_rating": template.get("tpl_skip_no_rating", True),
                "outbid_offline": template.get("tpl_outbid_offline", False),
            })
            rules[lot_id] = rule
        if rules:
            self.save_price_rules(rules)
        return len(rules)

    # --- доступ к движку ---------------------------------------------------------
    @property
    def account(self) -> Any:
        return getattr(self.engine, "account", None)

    def _send(self, chat_id: Any, text: str) -> bool:
        handler = getattr(self.engine, "handler", None)
        if handler is None or chat_id is None:
            return False
        try:
            # 1.9.45: chat_id заказа — node_name users-A-B, FunPayAPI
            # send_message принимает int|str; int() его ломал.
            handler.send_to_buyer(chat_id, text)
            return True
        except Exception:  # noqa: BLE001
            logger.warning("Встроенный модуль: сообщение в чат %s не ушло",
                           chat_id, exc_info=True)
            return False

    def _notify_admin(self, text: str, **kwargs: Any) -> None:
        try:
            self._notify(text, **kwargs)
        except Exception:  # noqa: BLE001
            logger.debug("Уведомление встроенного модуля не ушло",
                         exc_info=True)

    def _notify_demping(self, events: list[tuple[str, str]],
                        auto: bool) -> None:
        """Уведомления демпинга — в General синк-группы, иначе в личку.

        events: [(полный текст, короткая строка)]. До пяти изменений —
        по одному сообщению на лот с причиной; больше — одно сводное
        сообщение с короткими строками (антиспам: цикл на 400 правил
        не заваливает General), хвост сворачивается в «и ещё N».
        """
        if not events:
            return
        # Тумблер «🔔 Уведомления демпинга» (1.9.28): выключено —
        # ни в General, ни в личку; сам демпинг цен не останавливается.
        if not self.settings("price_optimizer").get("notify_admin", True):
            return
        if len(events) <= 5:
            messages = [full for full, _short in events]
        else:
            header = (
                f"📉 <b>Обновил лотов: {len(events)}</b>"
                if auto else
                f"📉 <b>Обновил бы лотов: {len(events)}</b> "
                "(режим уведомлений, цены на FunPay не тронуты)")
            lines = [header]
            shown = 0
            for _full, short in events:
                if len("\n".join(lines)) + len(short) + 1 > 3800:
                    break
                lines.append(short)
                shown += 1
            if shown < len(events):
                lines.append(f"…и ещё {len(events) - shown} лотов")
            messages = ["\n".join(lines)]
        for text in messages:
            sent = False
            if self.group_notify is not None:
                try:
                    sent = bool(self.group_notify(text))
                except Exception:  # noqa: BLE001
                    logger.warning("Демпинг: уведомление в General "
                                   "не ушло", exc_info=True)
            if not sent:
                self._notify_admin(text, kind="system")

    # --- события движка ------------------------------------------------------------
    def on_new_order(self, order: Any) -> None:
        status = _enum_name(getattr(order, "status", None))
        order_id = str(getattr(order, "id", "") or "")
        if not order_id:
            return
        # Авто-возврат заказа покупателя из чёрного списка.
        self._maybe_blacklist_refund(order)
        # Напоминание подтвердить: таймер от оплаты (как в плагине).
        cfg = self.settings("confirm_reminder")
        if cfg.get("enabled") and status in ("PAID", ""):
            delay = max(0.01, float(cfg.get("delay_hours") or 12)) * 3600
            with self._lock:
                self.state["confirm_queue"][order_id] = {
                    "chat_id": getattr(order, "chat_id", None),
                    "buyer": str(getattr(order, "buyer_username", "") or ""),
                    "paid_at": time.time(),
                    "due": time.time() + delay,
                    "title": str(getattr(order, "title", "") or ""),
                }
                self.save_state()

    def maybe_donatov_cart(self, order: Any, username: str) -> None:
        """Предварительный заказ donatov по оплаченному заказу FunPay.

        Лот привязан к donatov и покупатель заполнил username — бот
        кладёт пакет в корзину аккаунта Maxim и зовёт его оплатить
        самому. Один раз на заказ; деньги бот не трогает.
        """
        cfg = self.settings("donatov")
        if not cfg.get("cart_enabled", True) or not username:
            return
        if not self.donatov.has_session():
            return
        order_id = str(getattr(order, "id", "") or "")
        if not order_id:
            return
        binding = self._donatov_binding_for_order(order)
        if binding is None:
            return
        with self._lock:
            done = self.state.setdefault("donatov_cart_orders", {})
            if order_id in done:
                return
            done[order_id] = {"status": "pending", "at": time.time()}
            self.save_state()
        try:
            amount = max(1, int(getattr(order, "amount", 1) or 1))
        except (TypeError, ValueError):
            amount = 1
        chat_id = getattr(order, "chat_id", None)
        threading.Thread(
            target=self._donatov_cart_work,
            args=(order_id, binding, username, amount, chat_id),
            daemon=True).start()

    def _donatov_binding_for_order(self, order: Any) -> dict | None:
        bindings = self.donatov.load()
        if not bindings:
            return None
        title = str(getattr(order, "title", "")
                    or getattr(order, "description", "") or "").casefold()
        for binding in bindings.values():
            bound_title = str(binding.get("title") or "").casefold()
            if bound_title and (bound_title in title
                                or title in bound_title):
                return binding
        # Фолбэк: номинал из названия заказа, если привязка одна такая.
        match = re.search(r"(\d+)\s*(?:звёзд|звезд|stars?)", title)
        if match:
            nominal = float(match.group(1))
            found = [b for b in bindings.values()
                     if b.get("nominal") is not None
                     and abs(float(b["nominal"]) - nominal) < 1e-9]
            if len(found) == 1:
                return found[0]
        return None

    def _donatov_cart_work(self, order_id: str, binding: dict,
                           username: str, amount: int,
                           chat_id: Any) -> None:
        from .donatov import CHECKOUT_URL, DonatovCartError
        label = str(binding.get("label") or binding.get("nominal") or "")
        try:
            result = self.donatov.add_to_cart(binding, username, amount)
        except DonatovCartError as exc:
            status, text = "failed", (
                f"🛒 <b>Donatov</b>: не смог положить в корзину заказ "
                f"#{html.escape(order_id)} — {html.escape(str(exc))}.\n"
                f"Оформи вручную: {html.escape(label)} на "
                f"@{html.escape(username)} — {CHECKOUT_URL}")
        except Exception:  # noqa: BLE001
            logger.exception("Donatov: корзина по заказу %s упала", order_id)
            status, text = "failed", (
                f"🛒 <b>Donatov</b>: не смог положить в корзину заказ "
                f"#{html.escape(order_id)}. Оформи вручную: "
                f"{html.escape(label)} на @{html.escape(username)} — "
                f"{CHECKOUT_URL}")
        else:
            pay = result.get("paymethod")
            if pay:
                pay_line = (
                    f"💳 Самый дешёвый способ: {html.escape(pay['name'])} "
                    f"({pay['fee']:g}% комиссия), итого "
                    f"{pay['total']:g} ₽ — выбери эту плитку на checkout.\n")
            else:
                pay_line = ("💳 Способы оплаты прочитать не удалось — "
                            "выбери самый дешёвый СБП/картой сам.\n")
            status, text = "done", (
                f"🛒 <b>Donatov</b>: корзина готова — "
                f"{html.escape(result['pack_name'])} на "
                f"@{html.escape(username)}, {result['price']:g} ₽.\n"
                f"{pay_line}"
                f"Оплати сам: {result['checkout_url']}")
        with self._lock:
            self.state.setdefault("donatov_cart_orders", {})[order_id] = {
                "status": status, "at": time.time()}
            self.save_state()
        self._notify_admin(text, funpay_chat_id=chat_id,
                           kind="donatov_cart", order_id=order_id)


    def on_order_status(self, order: Any) -> None:
        status = _enum_name(getattr(order, "status", None))
        order_id = str(getattr(order, "id", "") or "")
        if not order_id:
            return
        if status in ("CLOSED", "REFUNDED", "PARTIALLY_REFUNDED"):
            with self._lock:
                self.state["confirm_queue"].pop(order_id, None)
                if status != "CLOSED":
                    self.state["review_queue"].pop(order_id, None)
                self.save_state()
        if status == "CLOSED":
            cfg = self.settings("review_reminder")
            price = _price(order)
            buyer = str(getattr(order, "buyer_username", "") or "")
            if (cfg.get("enabled") and int(cfg.get("attempts") or 0) > 0
                    and float(cfg.get("min_amount") or 0) <= price
                    <= float(cfg.get("max_amount") or 10 ** 9)
                    and buyer.casefold() not in
                    [str(x).casefold() for x in cfg.get("ignore_list") or []]):
                interval = max(0.01, float(
                    cfg.get("interval_hours") or 24)) * 3600
                with self._lock:
                    self.state["review_queue"][order_id] = {
                        "chat_id": getattr(order, "chat_id", None),
                        "buyer": buyer,
                        "due": time.time() + interval,
                        "sent": 0,
                        "price": price,
                    }
                    self.save_state()

    def on_review(self, review: Any) -> None:
        order_id = str(getattr(review, "order_id", "") or "")
        if order_id:
            with self._lock:
                if self.state["review_queue"].pop(order_id, None) is not None:
                    self.save_state()
        # ЧС за низкую оценку (если включено явно).
        cfg = self.settings("auto_refund")
        max_stars = int(cfg.get("add_blacklist_max_stars") or 0)
        if not cfg.get("enabled") or max_stars <= 0:
            return
        try:
            stars = int(float(getattr(review, "stars",
                                      getattr(review, "rating", 0)) or 0))
        except (TypeError, ValueError):
            stars = 0
        username = str(getattr(review, "buyer_username", None)
                       or getattr(review, "author", "") or "")
        if not username or stars <= 0 or stars > max_stars:
            return
        if self.config.is_blacklisted(username,
                                      getattr(review, "buyer_id", None)):
            return
        with self.config._lock:
            names = self.config.section("blacklist").setdefault(
                "usernames", [])
            if username not in names:
                names.append(username)
            self.config.save()
        logger.info("Авто-возврат: %s добавлен в ЧС за отзыв %s★",
                    username, stars)
        self._notify_admin(
            f"🚫 <b>{html.escape(username)}</b> добавлен в чёрный список "
            f"за отзыв {stars}★ (встроенный модуль). Убрать: /unban "
            f"{html.escape(username)}", kind="review")

    def _maybe_blacklist_refund(self, order: Any) -> None:
        cfg = self.settings("auto_refund")
        if not cfg.get("enabled") or not cfg.get("blacklist_refund"):
            return
        order_id = str(getattr(order, "id", "") or "")
        buyer = str(getattr(order, "buyer_username", "") or "")
        if not order_id or not self.config.is_blacklisted(
                buyer, getattr(order, "buyer_id", None)):
            return
        if _enum_name(getattr(order, "status", None)) not in ("PAID", ""):
            return
        price = _price(order)
        cap = float(cfg.get("blacklist_max_amount") or 0)
        if cap <= 0 or price > cap:
            self._notify_admin(
                f"🚫 Заказ #{html.escape(order_id)} от покупателя из ЧС "
                f"({html.escape(buyer)}, {price:g}) — авто-возврат не "
                "сделан: сумма выше заданного потолка. Вернуть вручную "
                "кнопкой в уведомлении о заказе.",
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="new_order", order_id=order_id)
            return
        if getattr(order, "order_secrets", None):
            return  # автовыдача уже могла уйти — деньги не трогаем
        with self._lock:
            if order_id in self.state["refund_attempted"]:
                return
            self.state["refund_attempted"].append(order_id)
            self.state["refund_attempted"] = \
                self.state["refund_attempted"][-500:]
            self.save_state()
        engine = self.engine
        if engine is None or self.account is None:
            return
        try:
            engine.refund(order_id)
        except Exception:  # noqa: BLE001
            logger.warning("Авто-возврат заказа %s не удался", order_id,
                           exc_info=True)
            self._notify_admin(
                f"❌ Авто-возврат заказа #{html.escape(order_id)} "
                f"({html.escape(buyer)}) не удался — верните вручную.",
                funpay_chat_id=getattr(order, "chat_id", None),
                kind="new_order", order_id=order_id)
            return
        message = str(cfg.get("blacklist_message") or "")
        if message:
            self._send(getattr(order, "chat_id", None), message)
        logger.info("Авто-возврат заказа %s (покупатель из ЧС %s)",
                    order_id, buyer)
        self._notify_admin(
            f"♻️ Заказ #{html.escape(order_id)} покупателя из ЧС "
            f"({html.escape(buyer)}, {price:g}) автоматически возвращён.",
            funpay_chat_id=getattr(order, "chat_id", None),
            kind="new_order", order_id=order_id)

    # --- фоновый цикл ---------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="spacefunpay-native", daemon=True)
        self._thread.start()
        logger.info("Встроенные модули запущены (напоминания, SRAS, демпинг)")

    def shutdown(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(5):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("Встроенные модули: ошибка цикла")

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._due_confirm_reminders(now)
        self._due_review_reminders(now)
        if self.settings("sras").get("notify") \
                and self.scheduler.due_and_mark("sras", now):
            self.check_sras(notify=True)
        # Ставки СБП по категориям перепроверяем по расписанию (дефолт
        # раз в час, Maxim меняет в демпинге или в «⏰ Время» — одна
        # настройка): они разные у игр и меняются в течение дня.
        # Работает и при выключенном демпинге (режим уведомлений),
        # цены при этом не трогаются.
        if self.account is not None \
                and self.scheduler.due_and_mark("sbp_rates", now):
            self.refresh_sbp_rates(now=now)
        self._due_support_texts(now)
        # Donatov: сверка цен поставщика по расписанию (дефолт раз в
        # час, та же настройка в «⏰ Время»); закуп обновляется сам,
        # цены на FunPay двигает демпинг по новому полу.
        if self.donatov.load() \
                and self.scheduler.due_and_mark("donatov", now):
            self.check_donatov(now=now)
        cfg = self.settings("price_optimizer")
        # Расписание проверки цен задаёт Maxim (интервал в демпинге или
        # «⏰ Время», либо время суток); применяется без рестарта.
        if cfg.get("enabled") and now >= float(
                self.state.get("price_backoff_until") or 0) \
                and self.scheduler.due_and_mark("demping", now):
            self.price_cycle()

    def _donatov_sale_label(self, lot_id: str, purchase: float) -> str:
        """Расчётная цена продажи от нового закупа для уведомления."""
        rule = dict(self.price_rules().get(str(lot_id)) or {})
        rule["purchase_price"] = purchase
        cache = {}
        if self.engine is not None:
            try:
                cache = {str(lot.get("id")): lot
                         for lot in self.engine.cached_lots()}
            except Exception:  # noqa: BLE001
                cache = {}
        sub_id = self._rule_subcategory(str(lot_id), rule, cache)
        coef = self.sbp_coefficient(sub_id) if sub_id else None
        breakdown = self.floor_breakdown(
            rule, coef, self.rule_game_key(lot_id, cache))
        if not breakdown:
            return ""
        label = f"{breakdown['base_needed']:g} ₽"
        if coef:
            label += f" (по СБП {breakdown['floor']:g} ₽)"
        return label

    def check_donatov(self, now: float | None = None) -> dict[str, int]:
        cfg = self.settings("donatov")
        try:
            threshold = max(0.0, float(cfg.get("threshold", 1)))
        except (TypeError, ValueError):
            threshold = 1.0
        stats = self.donatov.check(threshold=threshold, now=now)
        if stats["checked"] or stats["errors"]:
            logger.info("Donatov: цены проверены %s", stats)
        return stats

    def _order_status(self, order_id: str) -> str | None:
        if self.account is None:
            return None
        try:
            order = self.account.get_order(order_id)
            return _enum_name(getattr(order, "status", None)) or None
        except Exception:  # noqa: BLE001
            logger.debug("Проверка статуса заказа %s не удалась", order_id,
                         exc_info=True)
            return None

    @staticmethod
    def _chat_messages(account: Any, chat_id: Any, buyer: str,
                       order_id: str, context: str) -> list:
        """История чата заказа для анализатора.

        1.9.45: chat_id заказа — буквенный node_name users-A-B, а не
        числовой ID узла. FunPayAPI get_chat_history принимает int|str
        и сам резолвит node_name; прежний int(chat_id) падал с
        ValueError, ошибка глоталась в debug, и эвристика видела
        «чат недоступен или пуст» на явно выполненных заказах.
        """
        if chat_id is None or account is None:
            logger.warning(
                "%s: чат заказа %s не прочитать — нет chat_id/аккаунта",
                context, order_id)
            return []
        try:
            return list(account.get_chat_history(
                chat_id, interlocutor_username=buyer) or [])
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "%s: чат заказа %s (%s) не прочитался: %s: %s",
                context, order_id, chat_id, type(exc).__name__,
                str(exc)[:200])
            return []

    def _confirm_chat_verdict(self, order_id: str,
                              item: dict) -> tuple[int, str, Any]:
        """(1|2, причина, chat_id): чётко ли по чату выполнен заказ.

        Тот же анализатор, что у тикетов: эвристика + ИИ g4f, ИИ
        только подтверждает список 1 или понижает в список 2, при
        недоступности g4f — чистая эвристика. Сомнение — список 2.
        """
        account = self.account
        chat_id = item.get("chat_id")
        buyer = str(item.get("buyer") or "")
        if chat_id is None and account is not None:
            try:
                order = account.get_order(order_id)
                chat_id = getattr(order, "chat_id", None)
                buyer = buyer or str(
                    getattr(order, "buyer_username", "") or "")
            except Exception:  # noqa: BLE001
                logger.debug("Напоминание: заказ %s не прочитался",
                             order_id, exc_info=True)
        messages = self._chat_messages(account, chat_id, buyer,
                                       order_id, "Напоминание")
        bucket, reason = classify_chat_with_ai(
            messages,
            seller_id=getattr(account, "id", None),
            seller_name=str(getattr(account, "username", "") or ""),
            buyer_name=buyer, ai_enabled=True, sleep=self._sleep)
        return bucket, reason, chat_id

    def _due_confirm_reminders(self, now: float) -> None:
        cfg = self.settings("confirm_reminder")
        if not cfg.get("enabled"):
            return
        with self._lock:
            due = [(oid, dict(item)) for oid, item
                   in self.state["confirm_queue"].items()
                   if float(item.get("due") or 0) <= now]
        for order_id, item in due:
            status = self._order_status(order_id)
            if status is None:
                # Статус проверить не удалось: не спамим вслепую,
                # попробуем ещё раз через 15 минут.
                with self._lock:
                    entry = self.state["confirm_queue"].get(order_id)
                    if entry is not None:
                        entry["due"] = now + 900
                        self.save_state()
                continue
            if status != "PAID":
                with self._lock:
                    self.state["confirm_queue"].pop(order_id, None)
                    self.save_state()
                continue  # уже подтверждён (в т.ч. поддержкой)/возвращён
            if cfg.get("ai_check", True):
                bucket, reason, chat_id = self._confirm_chat_verdict(
                    order_id, item)
                if chat_id is not None:
                    item["chat_id"] = chat_id
                if bucket != 1:
                    # По чату не видно чёткого выполнения (открытая
                    # проблема, продавец ждёт данные, ИИ не уверен):
                    # напоминание не шлём, админу — один раз, повторная
                    # проверка через 6 часов.
                    notify = not item.get("ai_notified")
                    with self._lock:
                        entry = self.state["confirm_queue"].get(order_id)
                        if entry is not None:
                            entry["due"] = now + 6 * 3600
                            entry["ai_notified"] = True
                            if chat_id is not None:
                                entry["chat_id"] = chat_id
                            self.save_state()
                    logger.info(
                        "Напоминание по заказу %s отложено: %s",
                        order_id, reason)
                    if notify:
                        self._notify_admin(
                            f"⏸ Напоминание по заказу "
                            f"#{html.escape(order_id)} не отправил: "
                            f"по чату не видно, что выполнен "
                            f"({html.escape(reason)}). Проверю ещё раз "
                            f"через 6 часов.",
                            funpay_chat_id=item.get("chat_id"),
                            kind="order_status", order_id=order_id)
                    continue
            with self._lock:
                self.state["confirm_queue"].pop(order_id, None)
                self.save_state()
            text = templates.render(str(cfg.get("template") or ""), {
                "username": item.get("buyer", ""),
                "order_id": order_id,
                "delay": int(cfg.get("delay_hours") or 12),
                "lot_name": item.get("title", ""),
            })
            if text and self._send(item.get("chat_id"), text):
                logger.info("Напоминание подтвердить заказ %s отправлено",
                            order_id)
                if cfg.get("notify_admin"):
                    self._notify_admin(
                        f"⏰ Напоминание подтвердить заказ "
                        f"#{html.escape(order_id)} отправлено покупателю "
                        f"{html.escape(str(item.get('buyer') or ''))}.",
                        funpay_chat_id=item.get("chat_id"),
                        kind="order_status", order_id=order_id)

    def _due_review_reminders(self, now: float) -> None:
        cfg = self.settings("review_reminder")
        if not cfg.get("enabled"):
            return
        attempts = int(cfg.get("attempts") or 0)
        interval = max(0.01, float(cfg.get("interval_hours") or 24)) * 3600
        with self._lock:
            due = [(oid, dict(item)) for oid, item
                   in self.state["review_queue"].items()
                   if float(item.get("due") or 0) <= now]
        for order_id, item in due:
            # Отзыв уже есть — напоминать не надо.
            has_review = False
            if self.account is not None:
                try:
                    order = self.account.get_order(order_id)
                    has_review = getattr(order, "review", None) is not None
                except Exception:  # noqa: BLE001
                    pass
            sent = int(item.get("sent") or 0)
            if has_review or sent >= attempts:
                with self._lock:
                    self.state["review_queue"].pop(order_id, None)
                    self.save_state()
                continue
            text = templates.render(str(cfg.get("template") or ""), {
                "username": item.get("buyer", ""), "order_id": order_id})
            ok = bool(text) and self._send(item.get("chat_id"), text)
            with self._lock:
                entry = self.state["review_queue"].get(order_id)
                if entry is not None:
                    entry["sent"] = sent + (1 if ok else 0)
                    entry["due"] = now + interval
                    if entry["sent"] >= attempts:
                        self.state["review_queue"].pop(order_id, None)
                    self.save_state()
            if ok:
                logger.info("Напоминание об отзыве по заказу %s отправлено",
                            order_id)

    # --- SRAS -----------------------------------------------------------------------
    def fetch_sras(self) -> dict[str, int] | None:
        account = self.account
        if account is None:
            return None
        method = getattr(account, "method", None)
        if not callable(method):
            return None
        try:
            response = method("get", "sras/info", {"accept": "*/*"}, {},
                              raise_not_200=True)
            text = response.content.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            logger.warning("SRAS: страница ограничений не прочиталась",
                           exc_info=True)
            return None
        return parse_sras_html(text)

    def sras_text(self) -> str:
        data = self.fetch_sras()
        if data is None:
            return ("❌ Не удалось прочитать ограничения рейтинга "
                    "(FunPay не подключён или страница недоступна).")
        with self._lock:
            self.state["sras_snapshot"] = data
            self.save_state()
        if not data:
            return "✅ Ограничений рейтинга нет — все разделы доступны."
        lines = ["⭐ <b>Ограничения рейтинга (SRAS)</b>"]
        for section, stars in sorted(data.items()):
            lines.append(
                f"• <a href=\"https://funpay.com/{section}/\">"
                f"{html.escape(section)}</a> — от {stars}⭐")
        return "\n".join(lines)

    def check_sras(self, notify: bool = False) -> dict[str, int] | None:
        data = self.fetch_sras()
        if data is None:
            return None
        with self._lock:
            old = self.state.get("sras_snapshot")
            self.state["sras_snapshot"] = data
            self.save_state()
        if notify and isinstance(old, dict) and old != data:
            lines = ["⭐ <b>Ограничения рейтинга изменились</b>"]
            for section in sorted(set(old) | set(data)):
                before, after = old.get(section, 5), data.get(section, 5)
                if before != after:
                    mark = "🟢" if after < before else "🔴"
                    lines.append(f"{mark} {html.escape(section)}: "
                                 f"{before}⭐ → {after}⭐")
            self._notify_admin("\n".join(lines), kind="system")
        return data

    # --- старые заказы и статистика ---------------------------------------------------
    def _sales_pages(self, state: str | None = None,
                     max_pages: int = 40) -> list[Any]:
        account = self.account
        if account is None:
            return []
        sales: list[Any] = []
        cursor = None
        seen: set[str] = set()
        for _ in range(max_pages):
            try:
                kwargs: dict[str, Any] = {}
                if cursor:
                    kwargs["start_from"] = cursor
                if state:
                    kwargs["state"] = state
                result = account.get_sales(**kwargs)
            except Exception as exc:  # noqa: BLE001
                if "429" in str(exc):
                    logger.warning("get_sales: 429, пауза и стоп скана")
                else:
                    logger.warning("get_sales не удался", exc_info=True)
                break
            batch = result[1] if isinstance(result, tuple) else result
            if not batch:
                break
            fresh = [s for s in batch if str(getattr(s, "id", "")) not in seen]
            for sale in fresh:
                seen.add(str(getattr(sale, "id", "")))
            sales.extend(fresh)
            cursor = result[0] if isinstance(result, tuple) else None
            if not cursor or not fresh:
                break
            time.sleep(1)
        return sales

    def old_orders_text(self, force: bool = False) -> str:
        now = time.time()
        if not force and self._old_orders_cache \
                and now - self._old_orders_cache[0] < 900:
            return self._old_orders_cache[1]
        threshold = max(1, int(self.settings("old_orders")
                               .get("threshold_hours") or 24)) * 3600
        sales = self._sales_pages(state="paid")
        old = []
        for sale in sales:
            date = getattr(sale, "date", None)
            ts = date.timestamp() if hasattr(date, "timestamp") else None
            if ts is not None and now - ts >= threshold:
                old.append((ts, sale))
        old.sort(key=lambda x: x[0])
        if not old:
            text = (f"✅ Оплаченных заказов старше "
                    f"{threshold // 3600} ч нет.")
        else:
            lines = [f"🕰 <b>Неподтверждённые заказы старше "
                     f"{threshold // 3600} ч: {len(old)}</b>"]
            for ts, sale in old[:50]:
                age_h = int((now - ts) // 3600)
                lines.append(
                    f"• <a href=\"https://funpay.com/orders/"
                    f"{html.escape(str(sale.id))}/\">#{html.escape(str(sale.id))}</a> "
                    f"— {html.escape(str(getattr(sale, 'buyer_username', '') or '?'))}, "
                    f"{_price(sale):g} {html.escape(str(getattr(sale, 'currency', '') or ''))}, "
                    f"{age_h} ч назад")
            if len(old) > 50:
                lines.append(f"…и ещё {len(old) - 50}.")
            ids = ", ".join(f"#{sale.id}" for _, sale in old)
            lines.append("\nДля поддержки:\n<code>Здравствуйте. Список, где "
                         f"покупатели забыли подтвердить заказы: {ids}</code>")
            text = "\n".join(lines)
        self._old_orders_cache = (now, text)
        return text

    # --- тексты тикетов в поддержку по старым заказам (1.9.20/1.9.23) -----
    # 1.9.23: бот сам в поддержку ничего не отправляет (support режет IP
    # сервера 429) — выдаёт Maxim готовые тексты для ручной вставки.
    def _support_old_sales(self, now: float) -> list[Any]:
        threshold = max(1, int(self.settings("support_tickets")
                               .get("threshold_hours") or 24)) * 3600
        old = []
        for sale in self._sales_pages(state="paid"):
            date = getattr(sale, "date", None)
            ts = date.timestamp() if hasattr(date, "timestamp") else None
            if ts is not None and now - ts >= threshold:
                old.append((ts, sale))
        old.sort(key=lambda x: x[0])
        return [sale for _ts, sale in old]

    def collect_support_lists(self, now: float | None = None,
                              include_issued: bool = False
                              ) -> tuple[list[str], list[str]]:
        """Заказы старше порога по спискам анализа чата.

        Список 1 — чат безусловно показывает забытое подтверждение,
        список 2 — всё неоднозначное (см. support_tickets.classify_chat).
        По умолчанию заказы, по которым текст уже выдан, пропускаются
        (автоуведомление не спамит); include_issued=True — актуальный
        список целиком для ручной кнопки. Выданные заказы, которых
        больше нет среди оплаченных (закрыты), чистятся из состояния.
        """
        now = time.time() if now is None else now
        if self.account is None:
            raise RuntimeError("FunPay не подключён")
        sales = self._support_old_sales(now)
        paid_ids = {str(sale.id) for sale in sales}
        with self._lock:
            issued = dict(self.state.get("support_issued") or {})
            cleaned = {oid: ts for oid, ts in issued.items()
                       if oid in paid_ids}
            if cleaned != issued:
                self.state["support_issued"] = cleaned
                self.save_state()
            issued = cleaned
        account = self.account
        seller_id = getattr(account, "id", None)
        seller_name = str(getattr(account, "username", "") or "")
        list1: list[str] = []
        list2: list[str] = []
        reasons: dict[str, str] = {}
        ai_enabled = bool(self.settings("support_tickets")
                          .get("ai_enabled", True))
        for sale in sales:
            order_id = str(sale.id)
            if order_id in issued and not include_issued:
                continue
            buyer = str(getattr(sale, "buyer_username", "") or "")
            chat_id = getattr(sale, "chat_id", None)
            if chat_id is None and account is not None:
                try:
                    order = account.get_order(order_id)
                    chat_id = getattr(order, "chat_id", None)
                    buyer = buyer or str(
                        getattr(order, "buyer_username", "") or "")
                except Exception:  # noqa: BLE001
                    logger.debug("Тикеты: заказ %s не прочитался",
                                 order_id, exc_info=True)
            messages = self._chat_messages(account, chat_id, buyer,
                                           order_id, "Тикеты")
            bucket, reason = classify_chat_with_ai(
                messages, seller_id=seller_id, seller_name=seller_name,
                buyer_name=buyer, ai_enabled=ai_enabled,
                sleep=self._sleep)
            (list1 if bucket == 1 else list2).append(order_id)
            reasons[order_id] = reason
            self._sleep(0.5)
        with self._lock:
            self.state["support_preview"] = {
                "at": now, "list1": list1, "list2": list2,
                "reasons": reasons}
            self.save_state()
        return list1, list2

    def support_status(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        cfg = self.settings("support_tickets")
        preview = self.state.get("support_preview") or {}
        return {
            "enabled": bool(cfg.get("enabled")),
            "threshold_hours": int(cfg.get("threshold_hours") or 24),
            "last_issued": float(
                self.state.get("support_last_issued") or 0),
            "preview_at": float(preview.get("at") or 0),
            "list1": list(preview.get("list1") or []),
            "list2": list(preview.get("list2") or []),
            "reasons": dict(preview.get("reasons") or {}),
            "ai_enabled": bool(cfg.get("ai_enabled", True)),
            "issued_waiting": len(self.state.get("support_issued") or {}),
        }

    def issue_support_texts(self, manual: bool = False,
                            now: float | None = None
                            ) -> tuple[bool, str]:
        """Выдать админу готовые тексты тикета отдельными сообщениями.

        Сообщение 1 — номера заказов для поля «Номер заказа»,
        сообщение 2 — текст заявки с двумя списками. Оба в <code>,
        удобно копировать. Ручная кнопка показывает актуальный список
        целиком; автоуведомление — только новые заказы. Выданные
        заказы помечаются, чтобы автоуведомление не повторялось.
        """
        now = time.time() if now is None else now
        if self.account is None:
            return False, "FunPay не подключён."
        list1, list2 = self.collect_support_lists(
            now, include_issued=manual)
        if not list1 and not list2:
            return False, ("Неподтверждённых заказов старше порога нет."
                           if manual else
                           "Новых заказов старше порога нет.")
        numbers, text = build_ticket_texts(list1, list2)
        with self._lock:
            issued = dict(self.state.get("support_issued") or {})
            for order_id in list1 + list2:
                issued[order_id] = now
            self.state["support_issued"] = issued
            self.state["support_last_issued"] = now
            self.save_state()
        header = (
            "🎫 <b>Пора отправить тикет в поддержку вручную</b>\n"
            if not manual else
            "🎫 <b>Текст для тикета в поддержку</b> "
            "(отправить вручную)\n")
        header += (
            f"Заказов: список 1 (забыли подтвердить) — {len(list1)}, "
            f"список 2 (неоднозначные) — {len(list2)}.\n"
            "Следующими двумя сообщениями: номера для поля «Номер "
            "заказа» и текст заявки. Вставить на "
            "support.funpay.com/tickets/new: «Проблема с заказом» → "
            "«Продавец» → «Покупатель забыл подтвердить заказ».")
        self._notify_admin(header, kind="system")
        self._notify_admin(f"<code>{html.escape(numbers)}</code>",
                           kind="system")
        self._notify_admin(f"<code>{html.escape(text)}</code>",
                           kind="system")
        logger.info("Текст тикета выдан: список1=%s список2=%s manual=%s",
                    len(list1), len(list2), manual)
        return True, (f"Тексты прислал отдельными сообщениями: список 1 "
                      f"— {len(list1)}, список 2 — {len(list2)}.")

    def _due_support_texts(self, now: float) -> None:
        """Автоуведомление с текстами: проверка раз в сутки.

        Один раз на набор заказов: выданные помечены в support_issued,
        повтор — только когда появятся новые заказы старше порога.
        """
        cfg = self.settings("support_tickets")
        if not cfg.get("enabled") or self.account is None:
            return
        if now < float(self.state.get("support_next_check") or 0):
            return
        with self._lock:
            self.state["support_next_check"] = now + 86400
            self.save_state()
        try:
            self.issue_support_texts(manual=False, now=now)
        except Exception:  # noqa: BLE001
            logger.warning("Автотекст тикета не собрался", exc_info=True)
            with self._lock:
                # Не сутки молчать из-за сбоя сбора: повтор через час.
                self.state["support_next_check"] = now + 3600
                self.save_state()

    def full_stats_text(self, force: bool = False) -> str:
        now = time.time()
        if not force and self._stats_cache \
                and now - self._stats_cache[0] < 3600:
            return self._stats_cache[1]
        sales = self._sales_pages()
        periods = [(86400, "день"), (7 * 86400, "неделю"),
                   (30 * 86400, "месяц"), (None, "всё время")]
        lines = ["📊 <b>Полная статистика FunPay</b> "
                 f"(заказов в истории: {len(sales)})"]
        for span, name in periods:
            sold = [s for s in sales
                    if _enum_name(getattr(s, "status", None)) != "REFUNDED"
                    and (span is None or _sale_ts(s) >= now - span)]
            refunded = [s for s in sales
                        if _enum_name(getattr(s, "status", None)) == "REFUNDED"
                        and (span is None or _sale_ts(s) >= now - span)]
            lines.append(
                f"За {name}: продано {len(sold)} на "
                f"{sum(_price(s) for s in sold):,.0f}, возвращено "
                f"{len(refunded)} на {sum(_price(s) for s in refunded):,.0f}"
                .replace(",", " "))
        text = "\n".join(lines)
        self._stats_cache = (now, text)
        return text

    # --- демпинг / оптимизатор цен ------------------------------------------------------
    # Ставка СБП кэшируется на интервал её проверки из расписания
    # (дефолт час): у игр она разная и меняется в течение дня.
    @property
    def SBP_TTL(self) -> float:
        spec = self.scheduler.get_spec("sbp_rates")
        if spec.get("mode") == "interval":
            return float(spec["seconds"])
        return 3600.0

    def _cached_sbp_coef(self, subcategory_id: int) -> float:
        cached = (self.state.get("sbp_coef") or {}).get(
            str(int(subcategory_id))) or {}
        try:
            return float(cached.get("coef") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _fetch_sbp_coef(self, subcategory_id: int) -> float | None:
        """Свежая ставка СБП категории из calc(); 429 пробрасываем."""
        account = self.account
        calc = getattr(account, "calc", None)
        if not callable(calc):
            return None
        try:
            from FunPayAPI.common.enums import SubCategoryTypes
            common = SubCategoryTypes.COMMON
        except ImportError:
            common = "COMMON"  # тесты без FunPayAPI
        result = calc(common, int(subcategory_id), price=1000)
        coef = sbp_coefficient_from_methods(
            getattr(result, "methods", None), 1000.0)
        if coef and coef > 0:
            with self._lock:
                self.state.setdefault("sbp_coef", {})[
                    str(int(subcategory_id))] = {
                        "coef": coef, "at": time.time()}
                self.save_state()
            return coef
        return None

    def sbp_coefficient(self, subcategory_id: int,
                        force: bool = False) -> float | None:
        """Коэффициент СБП-цены покупателя к базовой цене категории.

        Берётся из FunPayAPI calc() по категории и кэшируется на час:
        один запрос на категорию, а не на каждый лот. None — ставку
        узнать не удалось, автоцены по такой категории не трогаем.
        """
        key = str(int(subcategory_id))
        cached = (self.state.get("sbp_coef") or {}).get(key) or {}
        coef = self._cached_sbp_coef(subcategory_id)
        if not force and coef > 0 and time.time() - float(
                cached.get("at") or 0) < self.SBP_TTL:
            return coef
        if time.time() < float(self.state.get("sbp_backoff_until") or 0):
            return coef or None
        try:
            fresh = self._fetch_sbp_coef(subcategory_id)
        except Exception as exc:  # noqa: BLE001
            if "429" in str(exc):
                self._sbp_backoff(subcategory_id)
            else:
                logger.warning("Демпинг: calc категории %s не удался",
                               subcategory_id, exc_info=True)
            return coef or None
        return fresh or (coef or None)

    def _sbp_backoff(self, subcategory_id: Any) -> float:
        step = int(self.state.get("sbp_backoff_step") or 0) + 1
        pause = min(3600, 300 * (2 ** (step - 1)))
        with self._lock:
            self.state["sbp_backoff_step"] = step
            self.state["sbp_backoff_until"] = time.time() + pause
            self.save_state()
        logger.warning("Демпинг: 429 на calc категории %s, ставки СБП "
                       "на паузе %s сек", subcategory_id, pause)
        return pause

    # --- кэшбек банка (1.9.7) --------------------------------------------------
    def cashback_mode(self) -> str:
        mode = str(self.settings("price_optimizer")
                   .get("cashback_mode") or "without")
        return "with" if mode == "with" else "without"

    def withdraw_fee_percent(self) -> float:
        try:
            return max(0.0, float(self.settings("price_optimizer")
                                  .get("withdraw_fee_percent", 3)))
        except (TypeError, ValueError):
            return 3.0

    def cashback_group_of(self, game_key: Any) -> str | None:
        """Группа игры: cashback_games / cashback_no_games или None."""
        cfg = self.settings("price_optimizer")
        key = str(game_key)
        for group in CASHBACK_GROUPS:
            if key in {str(x) for x in (cfg.get(group) or [])}:
                return group
        return None

    def toggle_cashback_game(self, group: str, game_key: Any) -> bool:
        """Вкл/выкл игру в группе; группы взаимоисключающие.

        Игра, выбранная в одной группе, в другой не выбирается
        (требование Maxim, 1.9.15): тап в другой группе ничего не
        меняет, сначала игру надо убрать из первой. Возвращает
        True, если игра теперь в этой группе.
        """
        if group not in CASHBACK_GROUPS:
            return False
        cfg = self.settings("price_optimizer")
        key = str(game_key)
        current = self.cashback_group_of(key)
        if current and current != group:
            return False
        was = current == group
        games = [str(x) for x in (cfg.get(group) or [])
                 if str(x) != key]
        if not was:
            games.append(key)
        self.set_setting("price_optimizer", group, games)
        return not was

    def cashback_applies(self, game_key: Any) -> bool:
        """Кэшбек учитывается: режим «с кэшбеком» + игра в группе."""
        return (self.cashback_mode() == "with"
                and self.cashback_group_of(game_key) == "cashback_games")

    @staticmethod
    def rule_game_key(lot_id: Any, cache: dict[str, Any]) -> str:
        cached = cache.get(str(lot_id)) or {}
        cat_id = cached.get("category_id")
        return str(cat_id) if cat_id else "none"

    def floor_breakdown(self, rule: dict[str, Any],
                        coef: float | None,
                        game_key: Any = None) -> dict | None:
        """Разбор пола от цены покупки или None, если она не задана."""
        purchase = float(rule.get("purchase_price") or 0)
        if purchase <= 0:
            return None
        return purchase_floor_breakdown(
            purchase, coef, self.min_profit(),
            self.withdraw_fee_percent(),
            self.cashback_applies(game_key))

    @staticmethod
    def effective_min_price(rule: dict[str, Any],
                            coef: float | None,
                            min_profit: float = 0,
                            cashback_applies: bool = False,
                            fee_percent: float = 3) -> float:
        """Пол правила в СБП-цене покупателя.

        Maxim указывает просто цену (min_base_price), бот сам ставит
        мин. цену по СБП = цена * ставка категории. Общая мин. прибыль
        прибавляется к цене: пол не ниже (цена + мин. прибыль) по СБП;
        если собственный пол правила выше — действует больший.

        Если задана цена покупки без кэшбека (purchase_price), пол
        считается от неё: минус кэшбек (когда применяется), плюс
        комиссия на вывод и мин. прибыль, всё по ставке СБП; ниже
        собственного пола правила не опускаемся.
        """
        base = float(rule.get("min_base_price") or 0)
        own = ceil_money(base * coef) if base > 0 and coef \
            else float(rule.get("min_price") or 0)
        purchase = float(rule.get("purchase_price") or 0)
        if purchase > 0:
            breakdown = purchase_floor_breakdown(
                purchase, coef, min_profit, fee_percent, cashback_applies)
            stored = float(rule.get("min_price") or 0)
            return max(own, stored, breakdown["floor"])
        profit = float(min_profit or 0)
        if profit > 0:
            price = base or (own / coef if coef else own)
            if price > 0:
                candidate = ceil_money((price + profit) * (coef or 1))
                stored = float(rule.get("min_price") or 0)
                return max(own, stored, candidate)
        return own

    def min_profit(self) -> float:
        try:
            return max(0.0, float(
                self.settings("price_optimizer").get("min_profit") or 0))
        except (TypeError, ValueError):
            return 0.0

    def set_rule_min_base_price(self, lot_id: Any,
                                base_price: float) -> dict[str, Any]:
        """Maxim ввёл просто цену: пол по СБП ставит бот по ставке."""
        rules = self.price_rules()
        rule = normalize_demping_rule(rules.get(str(lot_id)) or {})
        rule["min_base_price"] = round(float(base_price), 2)
        sub_id = rule.get("subcategory_id")
        coef = self.sbp_coefficient(int(sub_id)) if sub_id else None
        if coef:
            rule["min_price"] = ceil_money(rule["min_base_price"] * coef)
        elif rule["min_base_price"] > 0 and not rule.get("min_price"):
            # Ставка пока неизвестна: пол временно равен введённой цене,
            # ежечасная проверка пересчитает по настоящей ставке.
            rule["min_price"] = rule["min_base_price"]
        rules[str(lot_id)] = rule
        self.save_price_rules(rules)
        return rule

    def _rule_subcategory(self, lot_id: str, rule: dict[str, Any],
                          cache: dict[str, Any]) -> int | None:
        sub_id = rule.get("subcategory_id") or \
            (cache.get(str(lot_id)) or {}).get("subcategory_id")
        return int(sub_id) if sub_id else None

    def refresh_sbp_rates(self, now: float | None = None) -> dict[str, int]:
        """Ежечасная перепроверка ставок СБП по категориям правил.

        Один calc на категорию с активными правилами, паузы между
        категориями, при 429 — бэкофф и стоп. Существующие правила без
        min_base_price мигрируют: базовая цена выводится обратным
        пересчётом из текущего пола по СБП, эффективный пол при
        миграции не меняется и цены лотов не двигаются. Если ставка
        поменялась, полы по СБП пересчитываются от базовой цены;
        в режиме уведомлений админу уходит одно уведомление на
        категорию на новое значение ставки (дедуп), в автоценах
        целевые цены скорректирует следующий цикл демпинга.
        """
        stats = {"categories": 0, "changed": 0, "migrated": 0,
                 "notified": 0, "errors": 0}
        now = time.time() if now is None else now
        if self.account is None:
            return stats
        if now < float(self.state.get("sbp_backoff_until") or 0):
            return stats
        rules = self.price_rules()
        if not rules:
            return stats
        cache: dict[str, Any] = {}
        if self.engine is not None:
            try:
                cache = {str(lot.get("id")): lot
                         for lot in self.engine.cached_lots()}
            except Exception:  # noqa: BLE001
                cache = {}
        by_sub: dict[int, list[str]] = {}
        for lot_id, rule in rules.items():
            if not isinstance(rule, dict) or not rule.get("active", True):
                continue
            sub_id = self._rule_subcategory(str(lot_id), rule, cache)
            if sub_id:
                by_sub.setdefault(sub_id, []).append(str(lot_id))
        cfg = self.settings("price_optimizer")
        rules_dirty = False
        for sub_id, lot_ids in sorted(by_sub.items()):
            old_coef = self._cached_sbp_coef(sub_id) or None
            try:
                new_coef = self._fetch_sbp_coef(sub_id)
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                if "429" in str(exc):
                    self._sbp_backoff(sub_id)
                    break
                logger.warning("Демпинг: calc категории %s не удался",
                               sub_id, exc_info=True)
                continue
            if not new_coef:
                stats["errors"] += 1
                continue
            stats["categories"] += 1
            # Миграция: базовая цена из текущего пола по СБП. Если старая
            # ставка известна, делим на неё — пол после пересчёта по
            # новой ставке честно следует за ставкой; если нет, делим
            # на новую, и эффективный пол не меняется вовсе.
            migrate_coef = old_coef or new_coef
            for lot_id in lot_ids:
                rule = normalize_demping_rule(rules[lot_id])
                if not float(rule.get("min_base_price") or 0) \
                        and float(rule.get("min_price") or 0) > 0:
                    rule["min_base_price"] = round(
                        float(rule["min_price"]) / migrate_coef, 4)
                    rules[lot_id] = rule
                    rules_dirty = True
                    stats["migrated"] += 1
            changed = old_coef is not None and \
                abs(new_coef - old_coef) > 1e-6
            if changed:
                stats["changed"] += 1
                for lot_id in lot_ids:
                    rule = normalize_demping_rule(rules[lot_id])
                    base = float(rule.get("min_base_price") or 0)
                    if base > 0:
                        new_floor = ceil_money(base * new_coef)
                        if abs(new_floor - float(
                                rule.get("min_price") or 0)) >= 0.005:
                            rule["min_price"] = new_floor
                            rules[lot_id] = rule
                            rules_dirty = True
                logger.info(
                    "Демпинг: ставка СБП категории %s %.4f → %.4f, "
                    "мин. цены по СБП пересчитаны для %s правил",
                    sub_id, old_coef, new_coef, len(lot_ids))
                notified = (self.state.get("sbp_notified") or {}).get(
                    str(sub_id))
                if (cfg.get("notify_admin", True)
                        and (notified is None or abs(
                            float(notified) - new_coef) > 1e-6)):
                    with self._lock:
                        self.state.setdefault("sbp_notified", {})[
                            str(sub_id)] = new_coef
                        self.save_state()
                    stats["notified"] += 1
                    auto = str(cfg.get("mode") or "notify") == "auto"
                    text = (
                        f"📉 <b>Ставка СБП изменилась</b>: категория "
                        f"{sub_id}: +{(old_coef - 1) * 100:.2f}% → "
                        f"<b>+{(new_coef - 1) * 100:.2f}%</b>\n"
                        f"Мин. цены по СБП пересчитаны автоматически "
                        f"для {len(lot_ids)} правил от введённой цены. "
                        + ("Целевые цены скорректирует следующий цикл "
                           "демпинга." if auto else
                           "Цены лотов в режиме уведомлений не изменены."))
                    # Одна строка на категорию — в General группы,
                    # без группы фолбэк в личку админу.
                    self._notify_demping([(text, text)], auto)
            self._sleep(0.5)  # пауза между категориями, бережём 429
        else:
            with self._lock:
                if self.state.get("sbp_backoff_step"):
                    self.state["sbp_backoff_step"] = 0
                    self.save_state()
        if rules_dirty:
            self.save_price_rules(rules)
        if stats["categories"]:
            logger.info("Демпинг: ставки СБП проверены %s", stats)
        return stats

    @staticmethod
    def lot_activity(cached: dict[str, Any] | None) -> bool | None:
        """Активность лота на FunPay по кэшу своих лотов.

        True — лот включён, False — деактивирован, None — лота нет
        в кэше или активность неизвестна (нужна сверка лотов).
        """
        if not cached or "active" not in cached:
            return None
        return bool(cached.get("active"))

    def price_cycle(self) -> dict[str, int]:
        """Один цикл демпинга по логике Maxim.

        Демпятся только включённые лоты (1.9.13): правило, чей лот
        деактивирован на FunPay по кэшу своих лотов, пропускается
        полностью — ни автоцен, ни уведомлений «изменил бы», и раздел
        ради него не запрашивается. Лота нет в кэше и его нет в
        публичном списке раздела — активность неизвестна, вслепую
        не демпим; лот виден в публичном списке — он включён.

        Цены конкурентов из списка раздела — цены покупателя; макс/шаг
        правила в цене покупателя по СБП, мин. цена выводится из просто
        цены Maxim (min_base_price) по текущей ставке СБП категории.
        Базовая цена лота для
        установки = целевая цена покупателя / коэффициент СБП раздела.
        В режиме notify цены не трогаем, только уведомления о новой цели.
        Один запрос списка на раздел на цикл, паузы между разделами,
        при 429 цикл останавливается с нарастающим бэкоффом.
        """
        cfg = self.settings("price_optimizer")
        rules = self.price_rules()
        stats = {"checked": 0, "changed": 0, "notified": 0, "errors": 0,
                 "skipped": 0}
        if not cfg.get("enabled") or self.account is None or not rules:
            return stats
        if time.time() < float(self.state.get("price_backoff_until") or 0):
            return stats
        auto = str(cfg.get("mode") or "notify") == "auto"
        demping_events: list[tuple[str, str]] = []
        my_id = getattr(self.account, "id", None)
        by_subcategory: dict[int, list[tuple[str, dict[str, Any]]]] = {}
        cache = {}
        engine = self.engine
        if engine is not None:
            try:
                cache = {str(lot.get("id")): lot
                         for lot in engine.cached_lots()}
            except Exception:  # noqa: BLE001
                cache = {}
        for lot_id, rule in rules.items():
            if not isinstance(rule, dict) or not rule.get("active", True):
                continue
            if self.lot_activity(cache.get(str(lot_id))) is False:
                # Лот деактивирован на FunPay — демпинг его пропускает
                # в обоих режимах, раздел ради него не дёргаем.
                stats["skipped"] += 1
                continue
            sub_id = rule.get("subcategory_id") or \
                (cache.get(str(lot_id)) or {}).get("subcategory_id")
            if not sub_id:
                stats["skipped"] += 1
                continue
            by_subcategory.setdefault(int(sub_id), []).append(
                (str(lot_id), normalize_demping_rule(rule)))
        for sub_id, lots in by_subcategory.items():
            try:
                public = self._public_lots(sub_id)
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                if "429" in str(exc):
                    step = int(self.state.get("price_backoff_step") or 0) + 1
                    pause = min(3600, 300 * (2 ** (step - 1)))
                    with self._lock:
                        self.state["price_backoff_step"] = step
                        self.state["price_backoff_until"] = \
                            time.time() + pause
                        self.save_state()
                    logger.warning(
                        "Демпинг: 429 на разделе %s, цикл остановлен, "
                        "пауза %s сек", sub_id, pause)
                    break
                logger.warning("Демпинг: лоты раздела %s не прочитались",
                               sub_id, exc_info=True)
                continue
            coef = self.sbp_coefficient(sub_id)
            for lot_id, rule in lots:
                mine = next((lot for lot in public
                             if str(getattr(lot, "id", "")) == lot_id), None)
                cached = cache.get(lot_id) or {}
                if mine is None and self.lot_activity(cached) is not True:
                    # Нет в кэше (или активность неизвестна) и нет в
                    # публичном списке раздела — не демпим вслепую.
                    stats["skipped"] += 1
                    continue
                stats["checked"] += 1
                if mine is not None:
                    current = float(getattr(mine, "price", 0) or 0) or None
                elif coef and cached.get("base_price"):
                    # Фолбэк (лот не виден в публичном списке, напр.
                    # торговля скрыта): текущая цена покупателя =
                    # базовая из LotFields × ставка. cached["price"]
                    # сюда подставлять нельзя — это уже цена покупателя
                    # из профиля, умножение давало цель×ставку и
                    # фиктивную перезапись с ложным «Было» (1.9.17).
                    current = float(cached["base_price"]) * coef
                elif cached.get("price"):
                    # Старый кэш без base_price: price из профиля/скана —
                    # цена покупателя как есть, без умножения на ставку.
                    current = float(cached["price"])
                else:
                    current = None
                competitors = []
                for lot in public:
                    if str(getattr(lot, "id", "")) == lot_id:
                        continue
                    seller = getattr(lot, "seller", None)
                    if my_id is not None and \
                            getattr(seller, "id", None) == my_id:
                        continue
                    if not trigger_matches(str(rule.get("triggers") or ""),
                                           str(getattr(lot, "description",
                                                       "") or "")):
                        continue
                    stars = getattr(seller, "stars", None)
                    if stars is None:
                        # «Без рейтинга: нет» — таких не демпим.
                        if rule.get("skip_no_rating", True):
                            continue
                    elif stars < int(rule.get("min_rating") or 0):
                        continue
                    if not rule.get("outbid_offline", False) and \
                            seller is not None and \
                            not getattr(seller, "online", True):
                        continue  # оффлайн не обгоняем
                    competitors.append(lot)
                competitors.sort(key=lambda lot: float(
                    getattr(lot, "price", 0) or 0))
                # Пол ведётся от просто цены Maxim и текущей ставки
                # категории: ставка поменялась — пол пересчитан здесь
                # и ежечасной проверкой, даже между её запусками.
                effective = dict(rule)
                effective["min_price"] = self.effective_min_price(
                    rule, coef, self.min_profit(),
                    cashback_applies=self.cashback_applies(
                        self.rule_game_key(lot_id, cache)),
                    fee_percent=self.withdraw_fee_percent())
                # 1.9.16: конкуренты не выше пола игнорируются (в минус),
                # цель — первый конкурент выше пола; все ниже — стоим
                # на поле, а не упираемся в самого дешёвого.
                floor = float(effective.get("min_price") or 0)
                best_lot, ignored_below = choose_competitor(
                    competitors, floor)
                best = float(getattr(best_lot, "price", 0)) \
                    if best_lot is not None else None
                all_below = bool(competitors) and best_lot is None \
                    and ignored_below == len(competitors)
                target = target_price(best, effective, current,
                                      all_below_floor=all_below)
                if target is None:
                    continue
                last = (self.state.get("price_last") or {}).get(lot_id) or {}
                already = abs(float(last.get("price") or -1) - target) < 0.005
                if mine is None and already and not cached.get("base_price"):
                    # Старый кэш без base_price: price там может быть и
                    # базовой (писал set_lot_price до 1.9.17), и ценой
                    # покупателя из профиля — не различить. Цель та же,
                    # что в прошлый цикл, — не перезаписываем вслепую
                    # и не шлём фиктивное уведомление.
                    continue
                with self._lock:
                    self.state["price_last"][lot_id] = {
                        "price": target, "competitor": best,
                        "current": current, "coef": coef,
                        "at": time.time()}
                    self.save_state()
                changed = False
                if auto:
                    if not coef:
                        stats["errors"] += 1
                        logger.warning(
                            "Демпинг: нет коэффициента СБП раздела %s, "
                            "цена лота %s не изменена", sub_id, lot_id)
                        continue
                    base = buyer_to_base_price(target, coef)
                    try:
                        self.engine.set_lot_price(int(lot_id), base)
                        stats["changed"] += 1
                        changed = True
                        logger.info(
                            "Демпинг: лот %s цена покупателя %s → %s ₽ "
                            "(базовая %s, конкурент %s)", lot_id,
                            None if current is None else round(current, 2),
                            target, base, best)
                    except Exception:  # noqa: BLE001
                        stats["errors"] += 1
                        logger.warning("Демпинг: цена лота %s не изменилась",
                                       lot_id, exc_info=True)
                        continue
                if cfg.get("notify_admin") and (changed or not already):
                    stats["notified"] += 1
                    demping_events.append(self._demping_event(
                        lot_id, rule, effective, cached, current, target,
                        best, best_lot, coef, auto,
                        ignored_below=ignored_below))
            self._sleep(0.5)  # пауза между разделами, бережём 429
        else:
            with self._lock:
                if self.state.get("price_backoff_step"):
                    self.state["price_backoff_step"] = 0
                    self.save_state()
        # Что изменил (или изменил бы) и почему — в General группы,
        # с группировкой, если изменений за цикл много.
        self._notify_demping(demping_events, auto)
        logger.info("Демпинг: цикл завершён %s", stats)
        return stats

    @staticmethod
    def _demping_event(lot_id: str, rule: dict[str, Any],
                       effective: dict[str, Any], cached: dict[str, Any],
                       current: float | None, target: float,
                       best: float | None, best_lot: Any,
                       coef: float | None,
                       auto: bool,
                       ignored_below: int = 0) -> tuple[str, str]:
        """(полный текст, короткая строка) уведомления о смене цены.

        Формат Maxim (1.9.16): коротко блоками — обновил лот со ссылкой,
        было → стало, из-за какого конкурента (ник ссылкой на его лот).
        """
        title = str(cached.get("title") or rule.get("title") or lot_id)
        seller_name = ""
        competitor_id = ""
        if best_lot is not None:
            competitor_id = str(getattr(best_lot, "id", "") or "")
            if getattr(best_lot, "seller", None) is not None:
                seller_name = str(getattr(best_lot.seller, "username", "")
                                  or "")
        floor = float(effective.get("min_price") or 0)
        place = " → ".join(x for x in (
            str(cached.get("category_name") or ""),
            str(cached.get("subcategory_name") or "")) if x)
        current_s = "—" if current is None else f"{current:.2f}"
        base_line = ""
        if coef:
            current_base = ("—" if current is None
                            else f"{current / coef:.2f}")
            base_line = (f"\nБазовая: {current_base} → "
                         f"{buyer_to_base_price(target, coef):.2f} ₽")
        if best is not None:
            who = html.escape(seller_name) if seller_name else "конкурент"
            if competitor_id:
                who = (f'<a href="https://funpay.com/lots/offer'
                       f'?id={competitor_id}">{who}</a>')
            reason = f"👤 Из-за конкурента: {who} — {best:.2f} ₽"
            if ignored_below:
                reason += (f"\n🚫 Ниже мин. цены конкурентов: "
                           f"{ignored_below} — игнорирую")
        elif ignored_below:
            reason = (f"👤 Конкуренты ниже мин. цены {floor:.2f} ₽ — "
                      f"стою на ней")
        else:
            reason = "👤 Конкурентов нет — поднял к макс. цене"
        full = (
            f"📉 <b>{'Обновил лот' if auto else 'Обновил бы лот'}:</b> "
            f'<a href="https://funpay.com/lots/offer?id={lot_id}">'
            f"{_esc_title(title)}</a>"
            + (f"\n🎮 {html.escape(place)}" if place else "")
            + f"\n💰 Было: {current_s} ₽ → Стало: <b>{target:.2f} ₽</b>"
              f" (по СБП){base_line}"
            + f"\n{reason}"
            + ("" if auto else
               "\n👀 Режим уведомлений: цена на FunPay не тронута."))
        short = (
            f'• <a href="https://funpay.com/lots/offer?id={lot_id}">'
            f"{_esc_title(title)}</a>: было {current_s} ₽ → "
            f"стало {target:.2f} ₽ ("
            + (f"конкурент {html.escape(seller_name)} {best:.2f} ₽"
               if best is not None else "конкурентов выше мин. цены нет")
            + ")")
        return full, short

    def _public_lots(self, subcategory_id: int) -> list[Any]:
        account = self.account
        method = getattr(account, "get_subcategory_public_lots", None)
        if not callable(method):
            return []
        # Тип подкатегории: COMMON для обычных лотов; enum берём у аккаунта
        # через FunPayAPI, если доступен, иначе пробуем строкой/числом.
        sub_type: Any = None
        try:
            from FunPayAPI.common.enums import SubCategoryTypes
            sub_type = SubCategoryTypes.COMMON
        except Exception:  # noqa: BLE001
            sub_type = getattr(account, "subcategory_type_common", None)
        if sub_type is None:
            # Фолбэк: метод сам сравнит тип; передаём объект с именем COMMON.
            from types import SimpleNamespace
            sub_type = SimpleNamespace(name="COMMON")
            # FunPayAPI сравнивает `is`, поэтому такой фолбэк может уйти
            # в chips-ветку; честнее упасть, чем читать не то.
            raise RuntimeError("FunPayAPI недоступен для демпинга")
        return list(method(sub_type, int(subcategory_id)) or [])


def _sale_ts(sale: Any) -> float:
    date = getattr(sale, "date", None)
    return date.timestamp() if hasattr(date, "timestamp") else 0.0
