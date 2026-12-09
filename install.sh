#!/usr/bin/env bash
# 🪐 SpaceFunPay — установка одной командой на чистую Ubuntu:
#
#   curl -sSL https://raw.githubusercontent.com/pratokwau/SpaceFunPay/main/install.sh -o install.sh && bash install.sh
#
# Скрипт сам ставит зависимости, скачивает код, создаёт venv и systemd-сервис.
# В консоли спрашивает ТОЛЬКО токен Telegram-бота и ID админа — всё остальное
# настраивается потом прямо в Telegram-боте после /start.
#
# Повторный запуск = ЧИСТАЯ ПЕРЕУСТАНОВКА: старая установка полностью
# сносится (конфиг, товары и данные удаляются), новая ставится с нуля и
# снова спрашивает токен и ID админа. Обновление с сохранением данных —
# кнопкой «🔄 Обновить бота» в самом Telegram-боте.
set -euo pipefail

REPO_URL="${SPACEFUNPAY_REPO:-https://github.com/pratokwau/SpaceFunPay.git}"
SERVICE_NAME="spacefunpay"
SYSTEMD_DIR="${SPACEFUNPAY_SYSTEMD_DIR:-/etc/systemd/system}"
UNIT_FILE="$SYSTEMD_DIR/$SERVICE_NAME.service"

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

# --- защита от сноса не той папки -------------------------------------------
# Повторный запуск сносит старую установку целиком (rm -rf), поэтому путь
# проверяем жёстко и ДО любых изменений на сервере.
INSTALL_DIR="${INSTALL_DIR%/}"
[ -n "$INSTALL_DIR" ] || INSTALL_DIR="/"
validate_install_dir() {
    if [ -z "$INSTALL_DIR" ]; then
        echo "Ошибка: пустой путь установки, ничего не удаляю." >&2
        exit 1
    fi
    case "$INSTALL_DIR" in
        /*) ;;
        *)
            echo "Ошибка: путь установки должен быть абсолютным: $INSTALL_DIR" >&2
            echo "Ничего не удаляю." >&2
            exit 1
            ;;
    esac
    if [ "$INSTALL_DIR" = "/" ] || [ "$INSTALL_DIR" = "/opt" ] || \
       [ "$INSTALL_DIR" = "${HOME:-/nonexistent-home}" ]; then
        echo "Ошибка: опасный путь установки: $INSTALL_DIR" >&2
        echo "Ничего не удаляю." >&2
        exit 1
    fi
    if [ -L "$INSTALL_DIR" ]; then
        echo "Ошибка: $INSTALL_DIR — симлинк, сносить через него не буду." >&2
        echo "Ничего не удаляю." >&2
        exit 1
    fi
    # Существующую папку сносим, только если это точно SpaceFunPay:
    # либо путь оканчивается на spacefunpay, либо внутри маркеры проекта.
    if [ -e "$INSTALL_DIR" ]; then
        case "$INSTALL_DIR" in
            */spacefunpay) ;;
            *)
                if [ ! -f "$INSTALL_DIR/main.py" ] || [ ! -d "$INSTALL_DIR/spacefunpay" ]; then
                    echo "Ошибка: $INSTALL_DIR существует, но не похоже на установку SpaceFunPay" >&2
                    echo "(путь не оканчивается на spacefunpay и нет маркеров main.py + spacefunpay/)." >&2
                    echo "Ничего не удаляю. Если папка правда ваша, укажите SPACEFUNPAY_DIR=.../spacefunpay." >&2
                    exit 1
                fi
                ;;
        esac
    fi
}
validate_install_dir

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

# --- повторы при временных сетевых/DNS сбоях ----------------------------------
# DNS на сервере может на минуту отвалиться (было на практике: git clone падал
# с "Could not resolve host: github.com", а через минуту всё резолвилось).
# Поэтому сетевые шаги повторяем несколько раз с растущей паузой, а не падаем
# с первой попытки. SPACEFUNPAY_RETRY_DELAY_SECONDS — фиксированная пауза
# вместо растущей (нужна тестам, чтобы не ждать по-настоящему).
retry_delay() {
    # $1 — номер неудавшейся попытки (1, 2, 3, …) → пауза 5, 10, 15, … секунд
    if [ -n "${SPACEFUNPAY_RETRY_DELAY_SECONDS:-}" ]; then
        printf '%s' "$SPACEFUNPAY_RETRY_DELAY_SECONDS"
    else
        printf '%s' "$(($1 * 5))"
    fi
}

run_with_retries() {
    # run_with_retries <попыток> <описание> <команда...>
    local attempts="$1" desc="$2"
    shift 2
    local attempt=1 delay
    while true; do
        if "$@"; then
            return 0
        fi
        if [ "$attempt" -ge "$attempts" ]; then
            echo "❌ $desc: не удалось после $attempts попыток." >&2
            return 1
        fi
        delay="$(retry_delay "$attempt")"
        echo "⚠️  $desc: попытка $attempt/$attempts не удалась (сеть/DNS?), повтор через $delay с…"
        sleep "$delay"
        attempt=$((attempt + 1))
    done
}

# --- системные зависимости ---------------------------------------------------
if command -v apt-get >/dev/null 2>&1; then
    echo "Ставлю системные пакеты (python3, venv, git, curl)…"
    run_with_retries 3 "apt-get update" $SUDO apt-get update -qq
    run_with_retries 3 "Установка системных пакетов" \
        $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
        python3 python3-venv python3-pip git curl ca-certificates tar
fi
command -v python3 >/dev/null 2>&1 || { echo "Ошибка: не найден python3." >&2; exit 1; }
command -v git >/dev/null 2>&1 || { echo "Ошибка: не найден git." >&2; exit 1; }

# --- старая установка: полный снос, ставим с нуля ----------------------------
if [ -e "$INSTALL_DIR" ]; then
    echo
    echo "⚠️  Найдена старая установка SpaceFunPay: $INSTALL_DIR"
    echo "⚠️  Она будет ПОЛНОСТЬЮ УДАЛЕНА вместе с конфигом, товарами и данными,"
    echo "⚠️  а новая поставлена с нуля (токен бота и ID админа спрошу заново)."
    echo "⚠️  Обновление с сохранением данных — кнопкой «🔄 Обновить бота» в Telegram."
    echo
    # Сначала останавливаем сервис, чтобы старый процесс не держал файлы
    # и не воскрес по Restart=on-failure посреди переустановки.
    if command -v systemctl >/dev/null 2>&1 && { [ -n "$SUDO" ] || [ "$(id -u)" -eq 0 ]; }; then
        echo "Останавливаю старый сервис $SERVICE_NAME…"
        $SUDO systemctl stop "$SERVICE_NAME" || true
        $SUDO systemctl disable "$SERVICE_NAME" >/dev/null 2>&1 || true
    fi
    if [ -f "$UNIT_FILE" ] && { [ -n "$SUDO" ] || [ "$(id -u)" -eq 0 ]; }; then
        $SUDO rm -f "$UNIT_FILE"
        if command -v systemctl >/dev/null 2>&1; then
            $SUDO systemctl daemon-reload || true
        fi
    fi
    echo "Удаляю старую установку $INSTALL_DIR…"
    $SUDO rm -rf "$INSTALL_DIR"
fi

echo "Скачиваю SpaceFunPay…"
$SUDO mkdir -p "$(dirname "$INSTALL_DIR")"
# Клонирование — до 5 попыток: временный сбой DNS не должен ронять установку.
# Частично созданную папку между попытками удаляем, иначе следующий clone
# упадёт на "already exists and is not an empty directory".
clone_attempt=1
while true; do
    if $SUDO git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"; then
        break
    fi
    $SUDO rm -rf "$INSTALL_DIR"
    if [ "$clone_attempt" -ge 5 ]; then
        echo "❌ Не удалось скачать SpaceFunPay с GitHub после 5 попыток." >&2
        echo "Похоже, на сервере проблемы с сетью или DNS. Проверьте:" >&2
        echo "    getent hosts github.com" >&2
        echo "и запустите команду установки ещё раз, когда сеть заработает." >&2
        echo "Внимание: старая установка, если она была, уже удалена —" >&2
        echo "повторный запуск поставит SpaceFunPay с нуля." >&2
        exit 1
    fi
    clone_delay="$(retry_delay "$clone_attempt")"
    echo "⚠️  Сеть/DNS ещё не отвечает, повтор $((clone_attempt + 1))/5 через $clone_delay с…"
    sleep "$clone_delay"
    clone_attempt=$((clone_attempt + 1))
done

$SUDO mkdir -p "$INSTALL_DIR/configs" "$INSTALL_DIR/storage" \
    "$INSTALL_DIR/goods" "$INSTALL_DIR/logs" "$INSTALL_DIR/plugins"
if [ "$INSTALL_USER" != "root" ]; then
    $SUDO chown -R "$INSTALL_USER" "$INSTALL_DIR"
fi
cd "$INSTALL_DIR"

# --- python-окружение ---------------------------------------------------------
echo "Создаю виртуальное окружение…"
python3 -m venv venv
echo "Ставлю Python-зависимости…"
run_with_retries 3 "Обновление pip" \
    venv/bin/pip install --quiet --retries 3 --timeout 30 --upgrade pip
run_with_retries 3 "Установка Python-зависимостей" \
    venv/bin/pip install --quiet --retries 3 --timeout 30 -r requirements.txt
run_with_retries 3 "Скачивание FunPayAPI" bash scripts/fetch_funpayapi.sh

# --- конфиг: только токен бота и ID админа ------------------------------------
CONFIG_FILE="$INSTALL_DIR/configs/config.json"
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
chmod 600 "$CONFIG_FILE" 2>/dev/null || true
if [ "$INSTALL_USER" != "root" ]; then
    $SUDO chown -R "$INSTALL_USER" "$INSTALL_DIR"
fi

# --- systemd-сервис -------------------------------------------------------------
if command -v systemctl >/dev/null 2>&1 && { [ -n "$SUDO" ] || [ "$(id -u)" -eq 0 ]; }; then
    echo "Создаю systemd-сервис $SERVICE_NAME…"
    $SUDO tee "$UNIT_FILE" >/dev/null <<EOF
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
