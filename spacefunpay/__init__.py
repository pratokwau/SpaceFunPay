"""SpaceFunPay — бот автоматизации FunPay.

Собственный проект: автовыдача, автоподнятие лотов, автоответы,
вечный онлайн и управление из Telegram. Без рекламы и рассылок.
"""

__version__ = "1.9.28"

PROJECT_NAME = "SpaceFunPay"
GITHUB_URL = "https://github.com/pratokwau/SpaceFunPay"
GITHUB_SHORT = "github.com/pratokwau/SpaceFunPay"

# Описания основного Telegram-бота (лимиты Telegram: short — 120
# символов, description — 512): название проекта + ссылка на GitHub.
MAIN_BOT_SHORT_DESCRIPTION = (
    f"🪐 {PROJECT_NAME} · автоматизация FunPay · {GITHUB_SHORT}"
)
MAIN_BOT_DESCRIPTION = (
    f"🪐 {PROJECT_NAME} {__version__} — бот автоматизации FunPay.\n\n"
    "Автовыдача, автоподнятие лотов, автоответы на команды, "
    "синхронизация чатов, демпинг цен, вечный онлайн, уведомления "
    "и панель управления в Telegram.\n\n"
    f"GitHub: {GITHUB_URL}"
)

# Языковые варианты описания: старый бот мог выставить описание с
# language_code, и Telegram показывает именно его, а не дефолтное.
BOT_DESCRIPTION_LANGUAGES = (None, "ru", "uk", "en")


def apply_bot_descriptions(bot) -> None:
    """Поставить short description и description во всех языках.

    Сравниваем текущее с нужным по каждому языку и ставим только при
    отличии. Ошибка по одному языку остальные не блокирует.
    """
    for language in BOT_DESCRIPTION_LANGUAGES:
        for getter_name, setter_name, wanted, attr in (
                ("get_my_short_description", "set_my_short_description",
                 MAIN_BOT_SHORT_DESCRIPTION, "short_description"),
                ("get_my_description", "set_my_description",
                 MAIN_BOT_DESCRIPTION, "description")):
            try:
                current = ""
                getter = getattr(bot, getter_name, None)
                if callable(getter):
                    try:
                        result = getter(language_code=language)
                    except TypeError:
                        result = getter()
                    current = str(getattr(result, attr, "") or "")
                if current != wanted:
                    setter = getattr(bot, setter_name)
                    try:
                        setter(wanted, language_code=language)
                    except TypeError:
                        setter(wanted)
            except Exception:  # noqa: BLE001 - описание не роняет старт
                pass

__all__ = [
    "__version__",
    "PROJECT_NAME",
    "GITHUB_URL",
    "GITHUB_SHORT",
    "MAIN_BOT_SHORT_DESCRIPTION",
    "MAIN_BOT_DESCRIPTION",
    "BOT_DESCRIPTION_LANGUAGES",
    "apply_bot_descriptions",
]
