#!/usr/bin/env bash
# 🪐 SpaceFunPay — установка одной командой на чистую Ubuntu:
#
#   curl -sSL https://raw.githubusercontent.com/pratokwau/SpaceFunPay/main/install.sh -o install.sh && bash install.sh
#
# Скрипт сам ставит зависимости, скачивает код, создаёт venv и systemd-сервис.
# В консоли спрашивает ТОЛЬКО токен Telegram-бота и ID админа — всё остальное
# настраивается потом прямо в Telegram-боте после /start.
#
# Повторный запуск = обновление кода. Существующие конфиги, товары, данные
# и плагины НЕ трогаются.
set -euo pipefail

REPO_URL="${SPACEFUNPAY_REPO:-https://github.com/pratokwau/SpaceFunPay.git}"
SERVICE_NAME="spacefunpay"

# --- кто ставит и куда -------------------------------------------------------
if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
    INSTALL_USER="${SUDO_USER:-root}"
    INSTALL_DIR="${SPACEFUNPAY_DIR:-/opt/spacefunpay}"
elif command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
    INSTALL_USER="$(id -un)"
    INSTALL_DIR="${SPACEFUNPAY_DIR:-/opt/spacefunpay}"
else
    SUDO=""
    INSTALL_USER="$(id -un)"
    INSTALL_DIR="${SPACEFUNPAY_DIR:-$HOME/spacefunpay}"
    echo "⚠️  Нет root и sudo: ставлю в $INSTALL_DIR без systemd-сервиса."
fi

ask() {
    # Вопросы читаем с терминала, чтобы установка работала и при запуске
    # не напрямую из интерактивной оболочки.
    local prompt="$1" answer=""
    if [ -r /dev/tty ]; then
        read -r -p "$prompt" answer < /dev/tty
    else
        read -r -p "$prompt" answer
    fi
    printf '%s' "$answer"
}

echo "🪐 SpaceFunPay — установка в $INSTALL_DIR"

# --- системные зависимости ---------------------------------------------------
if command -v apt-get >/dev/null 2>&1; then
    echo "Ставлю системные пакеты (python3, venv, git, curl)…"
    $SUDO apt-get update -qq
    $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
        python3 python3-venv python3-pip git curl ca-certificates tar >/dev/null
fi
command -v python3 >/dev/null 2>&1 || { echo "Ошибка: не найден python3." >&2; exit 1; }
command -v git >/dev/null 2>&1 || { echo "Ошибка: не найден git." >&2; exit 1; }

# --- код: клон или обновление, данные не трогаем ------------------------------
if [ -d "$INSTALL_DIR/.git" ]; then
    echo "Нашёл существующую установку — обновляю код, конфиги и товары не трогаю."
    $SUDO git -C "$INSTALL_DIR" pull --ff-only
elif [ -f "$INSTALL_DIR/main.py" ]; then
    echo "Папка установки есть, но без git — обновляю код поверх, данные сохраняю."
    TMP_CLONE="$(mktemp -d)"
    git clone --depth 1 "$REPO_URL" "$TMP_CLONE/repo"
    # Копируем только код: configs/, storage/, goods/, logs/ и пользовательские
    # плагины в существующей установке остаются как были.
    (cd "$TMP_CLONE/repo" && tar cf - \
        --exclude='./configs' --exclude='./storage' --exclude='./goods' \
        --exclude='./logs' --exclude='./FunPayAPI' --exclude='./.git' .) \
        | (cd "$INSTALL_DIR" && $SUDO tar xf -)
    rm -rf "$TMP_CLONE"
else
    echo "Скачиваю SpaceFunPay…"
    $SUDO mkdir -p "$(dirname "$INSTALL_DIR")"
    $SUDO git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

$SUDO mkdir -p "$INSTALL_DIR/configs" "$INSTALL_DIR/storage" \
    "$INSTALL_DIR/goods" "$INSTALL_DIR/logs" "$INSTALL_DIR/plugins"
if [ "$INSTALL_USER" != "root" ]; then
    $SUDO chown -R "$INSTALL_USER" "$INSTALL_DIR"
fi
cd "$INSTALL_DIR"

# --- python-окружение ---------------------------------------------------------
if [ ! -x venv/bin/python ]; then
    echo "Создаю виртуальное окружение…"
    python3 -m venv venv
fi
echo "Ставлю Python-зависимости…"
venv/bin/pip install --quiet --upgrade pip
venv/bin/pip install --quiet -r requirements.txt
bash scripts/fetch_funpayapi.sh

# --- конфиг: только токен бота и ID админа ------------------------------------
CONFIG_FILE="$INSTALL_DIR/configs/config.json"
if [ -f "$CONFIG_FILE" ] && grep -q '"token": *"[^"]' "$CONFIG_FILE"; then
    echo "Существующий конфиг найден — сохраняю его, вопросы пропускаю."
else
    echo
    echo "Нужны только две вещи. Всё остальное (golden_key FunPay, автовыдача,"
    echo "автоответы и прочее) настроите потом прямо в Telegram-боте."
    echo
    TOKEN=""
    for _ in 1 2 3; do
        TOKEN="$(ask 'Токен Telegram-бота (от @BotFather): ')"
        if printf '%s' "$TOKEN" | grep -Eq '^[0-9]{5,}:[A-Za-z0-9_-]{20,}$'; then
            # Проверка токена через getMe, если есть сеть до Telegram.
            if command -v curl >/dev/null 2>&1; then
                if curl -fsS --max-time 10 "https://api.telegram.org/bot$TOKEN/getMe" >/dev/null 2>&1; then
                    echo "✅ Токен рабочий."
                    break
                else
                    echo "⚠️  Telegram не подтвердил токен (или нет сети). Проверьте и попробуйте ещё раз."
                    TOKEN=""
                    continue
                fi
            fi
            break
        fi
        echo "⚠️  Это не похоже на токен бота (формат 123456:ABC-...)."
        TOKEN=""
    done
    [ -n "$TOKEN" ] || { echo "Ошибка: не удалось получить рабочий токен." >&2; exit 1; }

    ADMIN_ID=""
    for _ in 1 2 3; do
        ADMIN_ID="$(ask 'Ваш числовой Telegram ID (узнать: @userinfobot): ')"
        if printf '%s' "$ADMIN_ID" | grep -Eq '^[0-9]+$'; then
            break
        fi
        echo "⚠️  ID должен быть числом."
        ADMIN_ID=""
    done
    [ -n "$ADMIN_ID" ] || { echo "Ошибка: не удалось получить ID админа." >&2; exit 1; }

    venv/bin/python -m spacefunpay.setup_wizard \
        --config "$CONFIG_FILE" --token "$TOKEN" --admin-id "$ADMIN_ID"
fi
chmod 600 "$CONFIG_FILE" 2>/dev/null || true
if [ "$INSTALL_USER" != "root" ]; then
    $SUDO chown -R "$INSTALL_USER" "$INSTALL_DIR"
fi

# --- systemd-сервис -------------------------------------------------------------
if command -v systemctl >/dev/null 2>&1 && [ -n "$SUDO" -o "$(id -u)" -eq 0 ]; then
    echo "Создаю systemd-сервис $SERVICE_NAME…"
    $SUDO tee "/etc/systemd/system/$SERVICE_NAME.service" >/dev/null <<EOF
[Unit]
Description=SpaceFunPay — бот автоматизации FunPay
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$INSTALL_USER
WorkingDirectory=$INSTALL_DIR
ExecStart=$INSTALL_DIR/venv/bin/python $INSTALL_DIR/main.py --base-dir $INSTALL_DIR
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    $SUDO systemctl daemon-reload
    $SUDO systemctl enable "$SERVICE_NAME" >/dev/null
    $SUDO systemctl restart "$SERVICE_NAME"
    echo "✅ Сервис $SERVICE_NAME запущен и добавлен в автозагрузку."
    echo "   Логи: journalctl -u $SERVICE_NAME -f"
else
    echo "⚠️  systemd недоступен. Запуск вручную:"
    echo "   cd $INSTALL_DIR && venv/bin/python main.py --base-dir $INSTALL_DIR"
fi

echo
echo "🪐 Готово! Откройте вашего Telegram-бота и нажмите /start —"
echo "   он проведёт по настройке FunPay (golden_key и всё остальное) прямо в чате."
