"""Тексты тикетов в поддержку FunPay по неподтверждённым заказам.

1.9.23: бот ничего сам в поддержку не отправляет (support режет IP
сервера 429) — собирает заказы, анализирует чаты и выдаёт Maxim
готовые тексты для ручной вставки на support.funpay.com/tickets/new.

Поддержка (support.funpay.com/tickets/new) требует два списка заказов:
1) покупатели безусловно забыли подтвердить — услуга оказана, чат прямо
   это показывает; ошибка в этом списке = заявка полностью отклонена;
2) неоднозначные ситуации — претензии или из чата не видно, что услуга
   оказана. Поэтому анализатор консервативный: сомнение — список 2.

"""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("spacefunpay.support")

# Признаки проблемы в сообщениях покупателя → список 2.
PROBLEM_MARKERS = (
    "не пришёл", "не пришел", "не пришло", "не пришли", "не получил",
    "не получила", "нет товара", "товара нет", "ничего нет", "пусто",
    "верните", "вернуть", "возврат", "обман", "мошенник", "скам",
    "не работает", "не зачисл", "не начисл", "не пополн", "ошибка",
    "проблема", "спор", "жалоб", "поддержк", "администрац",
    "где мой", "где товар", "когда будет", "сколько ждать", "долго",
    "не тот", "не та", "не те", "чужой", "не мой аккаунт",
    "заблокиров", "бан", "не могу", "не получается", "помогите",
)
# Сообщение продавца о выполнении услуги.
COMPLETION_MARKERS = (
    "заказ выполнен", "заказ успешно выполнен", "выполнено", "готово",
    "товар выдан", "товар доставлен", "выдано", "доставлено",
    "начислено", "зачислено", "пополнено", "пополнение выполнено",
    "проверьте товар", "проверьте в игре", "проверьте аккаунт",
    "подтвердите выполнение", "подтвердить выполнение",
    "подтвердите заказ", "подтвердить заказ",
)
# Продавец после сообщения о выполнении снова ждёт данные или решает
# проблему — выполнение нельзя считать чётко завершённым (кейс Clowqs:
# «Лицевой счёт не найден… можете скрин прислать»).
SELLER_UNRESOLVED_MARKERS = (
    "не найден", "не нашёл", "не нашел", "не находится",
    "проверьте его правильность", "проверьте правильность",
    "пришлите скрин", "можете скрин", "скиньте скрин",
    "пришлите данные", "нужны данные", "жду данные", "ожидаю данные",
    "не могу выполнить", "не получается выполнить",
    "неверный id", "неправильный id", "не тот id",
    "ошибка при", "возникла ошибка", "есть проблема",
)
# Покупатель после выполнения: благодарность/подтверждение получения.
THANKS_MARKERS = (
    "спасибо", "благодар", "всё пришло", "все пришло", "всё получил",
    "все получил", "получил", "получила", "пришло", "работает",
    "всё работает", "все работает", "отлично", "супер", "класс",
    "хорошо", "ок", "окей", "понял", "поняла", "принято", "+",
)


def _msg_role_text(message: Any, seller_id: Any, seller_name: str,
                   buyer_name: str) -> tuple[str, str]:
    """(роль, текст): seller | buyer | system."""
    if isinstance(message, dict):
        text = str(message.get("text") or "")
        role = str(message.get("role") or "")
        if role in ("seller", "buyer", "system"):
            return role, text
        author_id = message.get("author_id")
        author = str(message.get("author") or "")
    elif isinstance(message, (tuple, list)) and len(message) == 2:
        return str(message[0]), str(message[1])
    else:
        text = str(getattr(message, "text", "") or "")
        author_id = getattr(message, "author_id", None)
        author = str(getattr(message, "author", "") or "")
    if author_id is not None and str(author_id) in ("0", "500"):
        return "system", text
    if seller_id is not None and author_id is not None \
            and str(author_id) == str(seller_id):
        return "seller", text
    if author and seller_name and author.casefold() == seller_name.casefold():
        return "seller", text
    if author and buyer_name and author.casefold() == buyer_name.casefold():
        return "buyer", text
    if author_id is not None and seller_id is not None:
        return "buyer", text
    return "system", text


def classify_chat(messages: Any, seller_id: Any = None,
                  seller_name: str = "", buyer_name: str = ""
                  ) -> tuple[int, str]:
    """Список 1 (забыли подтвердить) или 2 (неоднозначно) + причина.

    Список 1 только если: продавец отправил сообщение о выполнении,
    покупатель после него молчит или поблагодарил, признаков проблемы
    в чате нет вообще. Всё остальное — список 2.
    """
    if not messages:
        return 2, "чат недоступен или пуст"
    parsed = [_msg_role_text(m, seller_id, seller_name, buyer_name)
              for m in messages]
    parsed = [(role, text) for role, text in parsed if text.strip()]
    if not parsed:
        return 2, "чат пуст"
    for role, text in parsed:
        low = text.casefold()
        if role == "buyer" and any(m in low for m in PROBLEM_MARKERS):
            return 2, "в чате есть признаки проблемы у покупателя"
        if role == "system" and any(m in low for m in
                                    ("спор", "жалоб", "арбитраж")):
            return 2, "в чате есть спор/жалоба"
    completion_at = None
    for index, (role, text) in enumerate(parsed):
        if role == "seller" and any(m in text.casefold()
                                    for m in COMPLETION_MARKERS):
            completion_at = index
    if completion_at is None:
        return 2, "продавец не отправлял сообщение о выполнении"
    for role, text in parsed[completion_at + 1:]:
        if role == "seller" and any(
                m in text.casefold() for m in SELLER_UNRESOLVED_MARKERS):
            return 2, ("продавец после выполнения ждёт данные "
                       "или решает проблему")
        if role != "buyer":
            continue
        low = text.strip().casefold()
        if "?" in low:
            return 2, "покупатель задаёт вопросы после выполнения"
        if any(m in low for m in THANKS_MARKERS):
            continue
        return 2, "покупатель писал после выполнения, ситуация неясна"
    return 1, "выполнение отправлено, покупатель молчит или поблагодарил"


def order_numbers_field(order_ids: list[str]) -> str:
    """Номера заказов для поля формы: #AAA, #BBB, ..."""
    return ", ".join(f"#{oid}" for oid in order_ids)



def build_ticket_text(list1: list[str], list2: list[str]) -> str:
    """Текст заявки с двумя списками, как требует поддержка (≤10000)."""
    text = (
        "Здравствуйте.\n\n"
        "1. Список, где покупатели забыли подтвердить заказы: "
        + (order_numbers_field(list1) or "—")
        + "\n\n"
        "2. Список, где ситуации неоднозначные: "
        + (order_numbers_field(list2) or "—")
        + "\n\n"
        "Прошу подтвердить выполнение заказов из первого списка, "
        "по второму — рассмотреть ситуации. Спасибо."
    )
    return text[:10000]


def build_ticket_texts(list1: list[str], list2: list[str]) -> tuple[str, str]:
    """Два текста для ручной вставки: (номера заказов, текст заявки)."""
    return order_numbers_field(list1 + list2), build_ticket_text(list1, list2)


# --- ИИ-анализатор чата через g4f (1.9.21) -----------------------------------
# Идея плагина-консультанта Maxim (g4f + gpt-4o), реализовано нативно.
# ИИ только подтверждает список 1 или понижает в список 2: явная проблема
# по эвристике в список 1 не переводится никогда, при недоступности g4f
# работает чистая эвристика.

# 1.9.25: gpt-4o через g4f на сервере требует Chrome/Chromium, которого
# нет (RuntimeError при живом тесте #ai) — цепочка моделей, проверенных
# с body-brown: gpt-4 и gemini-2.0-flash отвечают, gpt-4o последним на
# случай, если Chrome когда-нибудь появится.
AI_MODELS = ("gpt-4", "gemini-2.0-flash", "gpt-4o")
AI_MODEL = AI_MODELS[0]
AI_TIMEOUT_SECONDS = 30
AI_ATTEMPTS = 2


def has_explicit_problem(messages: Any, seller_id: Any = None,
                         seller_name: str = "", buyer_name: str = "") -> bool:
    """Явные признаки проблемы/спора в чате → сразу список 2, без ИИ."""
    if not messages:
        return False
    for message in messages:
        role, text = _msg_role_text(message, seller_id, seller_name,
                                    buyer_name)
        low = text.casefold()
        if role == "buyer" and any(m in low for m in PROBLEM_MARKERS):
            return True
        if role == "system" and any(m in low for m in
                                    ("спор", "жалоб", "арбитраж")):
            return True
    return False


def chat_transcript(messages: Any, seller_id: Any = None,
                    seller_name: str = "", buyer_name: str = "",
                    limit: int = 40, max_chars: int = 6000) -> str:
    """История чата текстом для промпта: Продавец/Покупатель/Система."""
    labels = {"seller": "Продавец", "buyer": "Покупатель",
              "system": "Система"}
    lines = []
    for message in list(messages or [])[-limit:]:
        role, text = _msg_role_text(message, seller_id, seller_name,
                                    buyer_name)
        text = " ".join(str(text).split())
        if text:
            lines.append(f"{labels.get(role, role)}: {text}")
    return "\n".join(lines)[-max_chars:]


def _ai_prompt(transcript: str) -> str:
    return (
        "Ты анализируешь чат заказа на FunPay. Покупатель не подтвердил "
        "заказ. Определи по чату, чётко ли видно выполнение:\n"
        "list1 — покупатель безусловно забыл подтвердить заказ: услуга "
        "оказана, претензий нет, покупатель молчит или поблагодарил;\n"
        "list2 — ситуация неоднозначная: есть претензии, товар не пришёл, "
        "покупатель задаёт вопросы, или из чата непонятно, оказана ли "
        "услуга. Любое сомнение — list2.\n\n"
        f"Чат:\n{transcript}\n\n"
        'Ответь строго JSON без пояснений вне его: '
        '{"list": 1, "reason": "краткая причина"} или '
        '{"list": 2, "reason": "краткая причина"}'
    )


def _parse_ai_answer(answer: Any) -> tuple[int, str] | None:
    text = str(answer or "").strip()
    if not text:
        return None
    import json as _json
    match = re.search(r"\{.*\}", text, re.S)
    if match:
        try:
            data = _json.loads(match.group(0))
            bucket = int(data.get("list"))
            if bucket in (1, 2):
                return bucket, str(data.get("reason") or "").strip()[:200]
        except (ValueError, TypeError):
            pass
    low = text.casefold()
    if "list1" in low or "list 1" in low or low.startswith("1"):
        return 1, ""
    if "list2" in low or "list 2" in low or low.startswith("2"):
        return 2, ""
    return None


def _g4f_create(prompt: str) -> Any:
    """Запрос к g4f по цепочке моделей (ленивый импорт).

    Модель упала/дала пустой ответ — пробуем следующую; все упали —
    бросаем последнюю ошибку, вызывающий честно уходит в фолбэк.
    """
    import g4f  # noqa: PLC0415
    last_error: Exception | None = None
    for model in AI_MODELS:
        try:
            answer = g4f.ChatCompletion.create(
                model=model,
                messages=[{"role": "user", "content": prompt}])
        except Exception as exc:  # noqa: BLE001 - провайдеры g4f падают
            last_error = exc
            logger.warning("g4f модель %s не ответила: %s: %s", model,
                           type(exc).__name__, str(exc)[:200])
            continue
        if str(answer or "").strip():
            return answer
        logger.warning("g4f модель %s дала пустой ответ", model)
    if last_error is not None:
        raise last_error
    return None


def ai_classify_chat(messages: Any, seller_id: Any = None,
                     seller_name: str = "", buyer_name: str = "",
                     create: Any = None,
                     timeout: float = AI_TIMEOUT_SECONDS,
                     attempts: int = AI_ATTEMPTS,
                     sleep: Any = None) -> tuple[int, str] | None:
    """ИИ-классификация через g4f. None — ИИ недоступен/ответ непонятен."""
    transcript = chat_transcript(messages, seller_id, seller_name,
                                 buyer_name)
    if not transcript:
        return None
    prompt = _ai_prompt(transcript)
    create = create or _g4f_create
    for attempt in range(max(1, attempts)):
        try:
            if timeout:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=1) as pool:
                    answer = pool.submit(create, prompt).result(
                        timeout=timeout)
            else:
                answer = create(prompt)
        except Exception:  # noqa: BLE001 - g4f костыль, падаем в эвристику
            answer = None
        parsed = _parse_ai_answer(answer)
        if parsed is not None:
            return parsed
        if sleep is not None and attempt + 1 < attempts:
            sleep(2)
    return None


def classify_chat_with_ai(messages: Any, seller_id: Any = None,
                          seller_name: str = "", buyer_name: str = "",
                          ai_enabled: bool = True, ai_create: Any = None,
                          sleep: Any = None) -> tuple[int, str]:
    """Эвристика + ИИ. Причина с источником: «эвристика: …»/«ИИ: …».

    Явная проблема → список 2 без ИИ. ИИ вызывается только когда
    эвристика дала список 1: подтверждает его или понижает в список 2.
    ИИ недоступен → результат эвристики.
    """
    if has_explicit_problem(messages, seller_id, seller_name, buyer_name):
        return 2, "эвристика: в чате есть признаки проблемы у покупателя"
    bucket, reason = classify_chat(messages, seller_id, seller_name,
                                   buyer_name)
    if bucket != 1 or not ai_enabled:
        return bucket, f"эвристика: {reason}"
    ai = ai_classify_chat(messages, seller_id, seller_name, buyer_name,
                          create=ai_create, sleep=sleep)
    if ai is None:
        return 1, f"эвристика: {reason} (ИИ недоступен)"
    ai_bucket, ai_reason = ai
    suffix = f" — {ai_reason}" if ai_reason else ""
    if ai_bucket == 1:
        return 1, f"ИИ подтвердил список 1{suffix}"
    return 2, f"ИИ понизил в список 2{suffix}"
