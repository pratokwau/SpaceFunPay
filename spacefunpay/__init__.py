"""SpaceFunPay — бот автоматизации FunPay.

Собственный проект: автовыдача, автоподнятие лотов, автоответы,
вечный онлайн и управление из Telegram. Без рекламы и рассылок.
"""

__version__ = "1.9.0"

PROJECT_NAME = "SpaceFunPay"
GITHUB_URL = "https://github.com/pratokwau/SpaceFunPay"
GITHUB_SHORT = "github.com/pratokwau/SpaceFunPay"

# Описания основного Telegram-бота (лимиты Telegram: short — 120
# символов, description — 512): название проекта + ссылка на GitHub.
MAIN_BOT_SHORT_DESCRIPTION = (
    f"🪐 {PROJECT_NAME} · автоматизация FunPay · {GITHUB_SHORT}"
)
MAIN_BOT_DESCRIPTION = (
    f"🪐 {PROJECT_NAME} — бот автоматизации FunPay: автовыдача, "
    "автоподнятие лотов, автоответы и панель управления в Telegram.\n\n"
    f"GitHub: {GITHUB_URL}"
)

__all__ = [
    "__version__",
    "PROJECT_NAME",
    "GITHUB_URL",
    "GITHUB_SHORT",
    "MAIN_BOT_SHORT_DESCRIPTION",
    "MAIN_BOT_DESCRIPTION",
]
