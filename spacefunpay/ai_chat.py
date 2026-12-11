"""ИИ-помощник в чатах FunPay: покупатель пишет «#ai <вопрос>».

Идея плагина-консультанта Maxim (g4f + gpt-4o, ответ по лоту, который
смотрит покупатель), реализовано нативно. Отличия по его описанию:
ответ обычным текстом без кучи смайлов, только на основе названия и
описания лота; если покупатель лот не смотрит — без ИИ просим открыть
лот и задать вопрос ещё раз. Продавец командами #aioff/#aion выключает
и включает ИИ в конкретном чате.
"""
from __future__ import annotations

import re
from typing import Any

from .support_tickets import AI_ATTEMPTS, AI_TIMEOUT_SECONDS, _g4f_create

NO_LOT_TEXT = (
    "Чтобы я корректно мог ответить на ваш вопрос, откройте лот, "
    "который вам нужен, и задайте вопрос ещё раз командой #ai."
)
EMPTY_QUESTION_TEXT = (
    "Напишите вопрос после команды, например: #ai как проходит выдача?"
)
ERROR_TEXT = (
    "Не удалось получить ответ. Напишите, пожалуйста, ваш вопрос "
    "продавцу — он ответит сам."
)
MAX_ANSWER_CHARS = 1500
OFF_TOPIC_TEXT = (
    "Я могу помочь только с вопросами по товару. "
    "Спросите что-нибудь про этот лот."
)
UNSURE_TEXT = (
    "Я не уверен, что смогу ответить на данный вопрос, "
    "ожидайте ответа продавца"
)
AI_SIGNATURE = "Ответ составлен ИИ, он может ошибаться"
AI_ON_TEXT = "🤖 ИИ-помощник в этом чате включён"
AI_OFF_TEXT = "🤖 ИИ-помощник в этом чате отключён"


def with_signature(text: str) -> str:
    """Подпись ИИ в конце сообщения помощника, отдельной строкой."""
    text = str(text or "").rstrip()
    if text.endswith(AI_SIGNATURE):
        return text
    return f"{text}\n\n{AI_SIGNATURE}" if text else AI_SIGNATURE


def parse_ai_command(text: Any) -> str | None:
    """Вопрос из «#ai <вопрос>» или None, если это не команда #ai.

    «#aioff»/«#aion» сюда не попадают: после #ai нужен пробел или конец.
    """
    stripped = str(text or "").strip()
    match = re.match(r"#ai(?:\s+(.*))?$", stripped, re.I | re.S)
    if not match:
        return None
    return (match.group(1) or "").strip()


def parse_ai_toggle(text: Any) -> bool | None:
    """#aioff -> False, #aion -> True, иначе None (только точная команда)."""
    lowered = str(text or "").strip().casefold()
    if lowered == "#aioff":
        return False
    if lowered == "#aion":
        return True
    return None


def lot_id_from_link(link: Any) -> int | None:
    """ID лота из looking_link чата (…/lots/offer?id=123, …/lots/123/)."""
    text = str(link or "").strip()
    if not text:
        return None
    match = re.search(r"[?&](?:id|offer)=(\d+)", text)
    if match:
        return int(match.group(1))
    match = re.search(r"/lots/(?:offer/)?(\d+)", text)
    if match:
        return int(match.group(1))
    if text.isdigit():
        return int(text)
    return None


def _ai_prompt(title: str, description: str, price: Any,
               question: str) -> str:
    price_line = f"Цена: {price} руб.\n" if price not in (None, "") else ""
    return (
        "Ты помощник продавца в чате FunPay. Покупатель смотрит лот и "
        "задал вопрос о нём. Ответь коротко и по делу, обычным текстом "
        "без смайлов и эмодзи. Опирайся только на название и описание "
        "лота ниже, ничего не выдумывай сверх них. Если ответа в "
        "описании нет или ты не уверен в ответе — не выдумывай, а "
        f"ответь одной фразой: «{UNSURE_TEXT}».\n"
        "Жёсткие рамки: общайся только по этому товару/лоту и помощи "
        "с покупкой или заказом. Чужие темы не обсуждай: политику, "
        "18+ и эротику, религию, личные темы, новости и всё, что не "
        "про товар. На такой вопрос вежливо откажись одной фразой: "
        f"«{OFF_TOPIC_TEXT}»\n"
        "Правила FunPay: не передавай и не проси контактные данные "
        "(Telegram, Discord, ВК, телефон и другие мессенджеры), не "
        "предлагай оплату или общение вне FunPay, не оскорбляй, не "
        "спамь, не обсуждай политику, не отправляй эротический "
        "контент, не помогай с мошенничеством, взломом, кардингом, "
        "накрутками и другой запрещённой деятельностью.\n\n"
        f"Название лота: {title}\n"
        f"{price_line}"
        f"Описание лота:\n{description}\n\n"
        f"Вопрос покупателя: {question}"
    )


def ask_ai_about_lot(title: str, description: str, price: Any,
                     question: str, create: Any = None,
                     timeout: float = AI_TIMEOUT_SECONDS,
                     attempts: int = AI_ATTEMPTS) -> str | None:
    """Ответ ИИ по лоту или None, если g4f недоступен/ответ пуст."""
    prompt = _ai_prompt(title, description, price, question)
    create = create or _g4f_create
    for _attempt in range(max(1, attempts)):
        try:
            if timeout:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=1) as pool:
                    answer = pool.submit(create, prompt).result(
                        timeout=timeout)
            else:
                answer = create(prompt)
        except Exception:  # noqa: BLE001 - g4f костыль, честно падаем
            answer = None
        text = str(answer or "").strip()
        if text:
            return text[:MAX_ANSWER_CHARS]
    return None
