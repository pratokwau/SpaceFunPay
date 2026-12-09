#!/usr/bin/env bash
# При первом запуске контейнера записывает в конфиг только токен
# Telegram-бота и ID админа из переменных окружения. Дальше вся настройка —
# в Telegram-боте после /start. Существующий конфиг не перезаписывается.
set -euo pipefail

CONFIG_FILE="/app/configs/config.json"
mkdir -p /app/configs /app/storage /app/goods /app/logs /app/plugins

if [ ! -f "$CONFIG_FILE" ]; then
    if [ -n "${SPACEFUNPAY_TG_TOKEN:-}" ] && [ -n "${SPACEFUNPAY_ADMIN_ID:-}" ]; then
        python -m spacefunpay.setup_wizard --config "$CONFIG_FILE" \
            --token "$SPACEFUNPAY_TG_TOKEN" --admin-id "$SPACEFUNPAY_ADMIN_ID"
    else
        echo "SpaceFunPay: задайте SPACEFUNPAY_TG_TOKEN и SPACEFUNPAY_ADMIN_ID" >&2
        echo "(токен бота от @BotFather и ваш числовой Telegram ID)." >&2
        exit 2
    fi
fi

exec "$@"
