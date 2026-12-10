"""Автотикеты в поддержку FunPay по неподтверждённым заказам (1.9.20).

Поддержка (support.funpay.com/tickets/new) требует два списка заказов:
1) покупатели безусловно забыли подтвердить — услуга оказана, чат прямо
   это показывает; ошибка в этом списке = заявка полностью отклонена;
2) неоднозначные ситуации — претензии или из чата не видно, что услуга
   оказана. Поэтому анализатор консервативный: сомнение — список 2.

Форма поддержки парсится динамически из HTML (поля, select-ы, radio,
скрытые CSRF), а не хардкодится: авторизация — cookie golden_key на
.funpay.com, support сам редиректит через /access/jwt (SSO).
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

SUPPORT_NEW_TICKET_URL = "https://support.funpay.com/tickets/new"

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


def build_test_ticket() -> tuple[str, str]:
    """Тестовый тикет Maxim: (поле номера заказа, текст заявки)."""
    text = (
        "Здравствуйте.\n\n"
        "1. Список, где покупатели забыли подтвердить заказы: тест\n\n"
        "2. Список, где ситуации неоднозначные: тест"
    )
    return "тест", text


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


# --- динамический парсер формы поддержки -------------------------------------

class _FormParser(HTMLParser):
    """Формы страницы: controls с подписями (label for / обёртка / рядом)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict[str, Any]] = []
        self._form: dict[str, Any] | None = None
        self._labels: dict[str, str] = {}
        self._label_for: str | None = None
        self._label_text: list[str] = []
        self._label_controls: list[dict[str, Any]] = []
        self._last_label = ""
        self._select: dict[str, Any] | None = None
        self._option: dict[str, Any] | None = None
        self._textarea: dict[str, Any] | None = None
        self._pending_radio: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = dict(attrs)
        if tag == "form":
            self._form = {"action": a.get("action") or "",
                          "method": (a.get("method") or "get").lower(),
                          "enctype": a.get("enctype") or "",
                          "controls": []}
            self.forms.append(self._form)
        elif tag == "label":
            self._label_for = a.get("for")
            self._label_text = []
            self._label_controls = []
        elif tag in ("input", "select", "textarea") and self._form is not None:
            control = {"tag": tag, "name": a.get("name") or "",
                       "id": a.get("id") or "",
                       "type": (a.get("type") or "text").lower(),
                       "value": a.get("value") or "",
                       "checked": "checked" in a,
                       "label": self._last_label, "options": []}
            self._form["controls"].append(control)
            if self._label_text is not None and self._in_label():
                self._label_controls.append(control)
            if tag == "select":
                self._select = control
            elif tag == "textarea":
                self._textarea = control
            elif control["type"] == "radio":
                self._pending_radio = control
        elif tag == "option" and self._select is not None:
            self._option = {"value": a.get("value"), "text": []}

    def _in_label(self) -> bool:
        return self._label_for is not None or bool(self._label_controls) \
            or self._label_text is not None and self._label_open

    _label_open = False

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "label":
            text = " ".join("".join(self._label_text).split())
            if text:
                self._last_label = text
                if self._label_for:
                    self._labels[self._label_for] = text
                for control in self._label_controls:
                    control["label"] = text
            self._label_for = None
            self._label_text = []
            self._label_controls = []
            self._label_open = False
        elif tag == "select":
            self._select = None
        elif tag == "option" and self._select is not None \
                and self._option is not None:
            text = " ".join("".join(self._option["text"]).split())
            value = self._option["value"]
            self._select["options"].append(
                {"value": text if value is None else value, "text": text})
            self._option = None
        elif tag == "textarea":
            self._textarea = None

    def handle_data(self, data: str) -> None:
        if self._option is not None:
            self._option["text"].append(data)
        if self._label_open or self._label_for is not None:
            self._label_text.append(data)
        # Текст сразу после radio — его подпись («Продавец»).
        if self._pending_radio is not None and data.strip():
            if not self._pending_radio.get("radio_label"):
                self._pending_radio["radio_label"] = \
                    " ".join(data.split())
            self._pending_radio = None


def parse_support_forms(html_text: str) -> list[dict[str, Any]]:
    parser = _FormParser()
    # label без for: текст внутри — подпись вложенного control.
    parser._label_open = False
    orig_start = parser.handle_starttag

    def start(tag: str, attrs: list) -> None:
        if tag == "label":
            parser._label_open = True
        orig_start(tag, attrs)

    parser.handle_starttag = start  # type: ignore[method-assign]
    parser.feed(html_text or "")
    for form in parser.forms:
        for control in form["controls"]:
            if control["id"] in parser._labels:
                control["label"] = parser._labels[control["id"]]
    return parser.forms


def _control_matches(control: dict[str, Any], *needles: str) -> bool:
    haystack = " ".join(str(control.get(k) or "") for k in
                        ("label", "name", "id", "radio_label")).casefold()
    return any(n.casefold() in haystack for n in needles)


def _select_value(control: dict[str, Any], *needles: str) -> str | None:
    for option in control.get("options") or []:
        if any(n.casefold() in option["text"].casefold() for n in needles):
            return str(option["value"])
    return None


def fill_support_form(form: dict[str, Any], username: str,
                      numbers: str, text: str) -> list[tuple[str, str]]:
    """Заполнить форму заявки. ValueError, если нужных полей нет."""
    data: list[tuple[str, str]] = []
    filled: set[str] = set()
    radios: dict[str, list[dict[str, Any]]] = {}
    for control in form["controls"]:
        if control["type"] == "radio" and control["name"]:
            radios.setdefault(control["name"], []).append(control)
    for control in form["controls"]:
        name = control["name"]
        if not name or control["type"] in ("submit", "button", "file",
                                           "image", "reset"):
            continue
        if control["type"] == "hidden":
            data.append((name, control["value"]))
            continue
        if control["type"] == "checkbox":
            if control["checked"]:
                data.append((name, control["value"] or "on"))
            continue
        if control["type"] == "radio":
            continue  # ниже, одной группой
        if control["tag"] == "select":
            if _control_matches(control, "что привело", "причина",
                                "category", "reason", "type"):
                value = _select_value(control, "проблема с заказом")
                if value is not None:
                    data.append((name, value))
                    filled.add("reason")
                    continue
            if _control_matches(control, "тема", "subject", "topic") \
                    or _select_value(control, "забыл подтвердить") is not None:
                value = _select_value(
                    control, "забыл подтвердить", "забыли подтвердить",
                    "не подтверждает", "не подтвердил")
                if value is not None:
                    data.append((name, value))
                    filled.add("topic")
                    continue
            # Прочий select: значение по умолчанию (первый непустой option
            # или selected в разметке не виден — берём первый).
            options = control.get("options") or []
            if options:
                data.append((name, str(options[0]["value"])))
            continue
        if control["tag"] == "textarea" or _control_matches(
                control, "комментар", "сообщение", "message", "comment",
                "body", "text", "описание"):
            if "text" not in filled:
                data.append((name, text))
                filled.add("text")
                continue
        if _control_matches(control, "номер заказа", "order"):
            data.append((name, numbers))
            filled.add("orders")
            continue
        if _control_matches(control, "ник", "логин", "username", "login",
                            "nick"):
            data.append((name, username))
            filled.add("username")
            continue
        data.append((name, control["value"]))
    for name, group in radios.items():
        chosen = None
        for control in group:
            label = str(control.get("radio_label") or control.get("label")
                        or control.get("value") or "")
            if "продавец" in label.casefold() \
                    or str(control.get("value")).casefold() in (
                        "seller", "продавец"):
                chosen = control
                break
        if chosen is None:
            chosen = next((c for c in group if c["checked"]), group[0])
        else:
            filled.add("seller")
        data.append((name, chosen["value"] or "on"))
    missing = [key for key in ("reason", "username", "orders", "text")
               if key not in filled]
    if missing:
        raise ValueError(
            "форма поддержки не распознана, не нашёл поля: "
            + ", ".join(missing))
    return data


def pick_ticket_form(forms: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Форма новой заявки: та, где есть select причины или поле заказа."""
    best = None
    best_score = -1
    for form in forms:
        score = 0
        for control in form["controls"]:
            if control["tag"] == "select" and _select_value(
                    control, "проблема с заказом"):
                score += 3
            if _control_matches(control, "номер заказа"):
                score += 2
            if control["tag"] == "textarea":
                score += 1
        if score > best_score:
            best, best_score = form, score
    return best if best_score > 0 else None


def submit_support_ticket(golden_key: str, user_agent: str,
                          proxy: dict[str, str] | None, username: str,
                          list1: list[str], list2: list[str],
                          session: Any = None,
                          numbers: str | None = None,
                          text: str | None = None) -> str:
    """Отправить тикет. Возвращает URL/описание результата.

    RuntimeError с причиной при любой неудаче (429, форма не та,
    поддержка вернула ошибки) — заказы при этом не помечаются.
    """
    if session is None:
        import requests
        session = requests.Session()
    session.headers.update({"User-Agent": user_agent or "Mozilla/5.0"})
    session.cookies.set("golden_key", golden_key, domain=".funpay.com")
    kwargs: dict[str, Any] = {"timeout": 30}
    if proxy:
        kwargs["proxies"] = proxy
    response = session.get(SUPPORT_NEW_TICKET_URL, **kwargs)
    if response.status_code == 429:
        raise RuntimeError("support.funpay.com ответил 429 (лимит запросов)")
    if response.status_code != 200:
        raise RuntimeError(
            f"страница заявки ответила {response.status_code}")
    form = pick_ticket_form(parse_support_forms(response.text))
    if form is None:
        raise RuntimeError("форма новой заявки на странице не найдена "
                           "(возможно, нужна повторная авторизация)")
    if numbers is None:
        numbers = order_numbers_field(list1 + list2)
    if text is None:
        text = build_ticket_text(list1, list2)
    try:
        data = fill_support_form(form, username, numbers, text)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    action = urljoin(response.url, form["action"] or response.url)
    headers = {"Referer": response.url}
    if "multipart" in (form.get("enctype") or ""):
        files = [(name, (None, value)) for name, value in data]
        result = session.post(action, files=files, headers=headers,
                              **kwargs)
    else:
        result = session.post(action, data=data, headers=headers, **kwargs)
    if result.status_code == 429:
        raise RuntimeError("support.funpay.com ответил 429 при отправке")
    final_url = str(getattr(result, "url", "") or "")
    body = result.text or ""
    ticket_match = re.search(r"/tickets/(\d+)", final_url)
    if result.status_code in (200, 201) and (
            ticket_match or "заявка создана" in body.casefold()
            or "заявка отправлена" in body.casefold()
            or "обращение создано" in body.casefold()):
        return final_url or "заявка создана"
    errors = re.findall(
        r'class="[^"]*(?:alert-danger|invalid-feedback|error)[^"]*"[^>]*>'
        r"(.*?)</", body, re.S | re.I)
    clean = [" ".join(re.sub(r"<[^>]+>", " ", e).split())
             for e in errors if e.strip()]
    detail = "; ".join(clean[:3]) or \
        f"ответ {result.status_code}, страница {final_url}"
    raise RuntimeError(f"поддержка не приняла заявку: {detail}")


# --- ИИ-анализатор чата через g4f (1.9.21) -----------------------------------
# Идея плагина-консультанта Maxim (g4f + gpt-4o), реализовано нативно.
# ИИ только подтверждает список 1 или понижает в список 2: явная проблема
# по эвристике в список 1 не переводится никогда, при недоступности g4f
# работает чистая эвристика.

AI_MODEL = "gpt-4o"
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
        "Ты анализируешь чат заказа на FunPay. Продавец оказал услугу, "
        "покупатель не подтвердил заказ больше 24 часов. Определи:\n"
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
    """Один запрос к g4f (ленивый импорт: без g4f бот не падает)."""
    import g4f  # noqa: PLC0415
    return g4f.ChatCompletion.create(
        model=AI_MODEL,
        messages=[{"role": "user", "content": prompt}])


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
