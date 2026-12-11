"""Локализация Telegram-панели: русский и английский.

Покрыты навигация и заголовки разделов; длинные подсказки мастера и
редкие экраны могут оставаться на русском — это честно отмечено в README.
Язык хранится в конфиге telegram.language, переключается в панели.
"""
from __future__ import annotations

STRINGS: dict[str, dict[str, str]] = {
    "ru": {
        "menu_title": "🪐 <b>SpaceFunPay — панель управления</b>\nВыберите раздел:",
        "status": "📊 Статус и статистика", "greeting": "👋 Приветствие",
        "orders": "📦 Заказы и отзывы", "demping": "📉 Демпинг цен",
        "delivery": "🚀 Автовыдача", "answers": "💬 Автоответы",
        "templates": "✏️ Шаблоны", "lots": "🏷 Мои лоты и демпинг",
        "stats": "📈 Статистика", "users": "👥 Пользователи",
        "blacklist": "🚫 Чёрный список", "settings": "🛠 Настройки и система",
        "funpay": "🔑 FunPay", "notify": "🔔 Уведомления",
        "raise": "⬆️ Поднятие лотов", "plugins": "🧩 Плагины",
        "system": "🖥 Система и логи", "update": "🔄 Обновить бота",
        "chatsync": "💬 Синхронизация чатов",
        "native": "🧩 Встроенные модули",
        "back": "⬅️ Назад", "to_menu": "⬅️ В меню",
        "language": "🌐 Язык панели",
    },
    "en": {
        "menu_title": "🪐 <b>SpaceFunPay — control panel</b>\nChoose a section:",
        "status": "📊 Status & statistics", "greeting": "👋 Greeting",
        "orders": "📦 Orders & reviews", "demping": "📉 Price demping",
        "delivery": "🚀 Auto-delivery", "answers": "💬 Auto-replies",
        "templates": "✏️ Templates", "lots": "🏷 My lots & demping",
        "stats": "📈 Statistics", "users": "👥 Users",
        "blacklist": "🚫 Blacklist", "settings": "🛠 Settings & system",
        "funpay": "🔑 FunPay", "notify": "🔔 Notifications",
        "raise": "⬆️ Lot raising", "plugins": "🧩 Plugins",
        "system": "🖥 System & logs", "update": "🔄 Update bot",
        "chatsync": "💬 Chat sync",
        "native": "🧩 Built-in modules",
        "back": "⬅️ Back", "to_menu": "⬅️ To menu",
        "language": "🌐 Panel language",
    },
}


def tr(language: str, key: str) -> str:
    table = STRINGS.get(language) or STRINGS["ru"]
    return table.get(key) or STRINGS["ru"].get(key) or key
