#!/usr/bin/env bash
# Скачивает библиотеку FunPayAPI (автор: sidor0912, отдельный пакет для
# разработчиков из репозитория FunPayCardinal) в папку ./FunPayAPI.
#
# FunPayAPI НЕ входит в репозиторий SpaceFunPay и не является нашей
# разработкой — это внешняя зависимость, которая ставится при установке,
# как любой pip-пакет. Кредит автору: см. NOTICE.md.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ "${1:-}" = "--if-missing" ] && [ -f FunPayAPI/account.py ]; then
    echo "FunPayAPI уже установлена, пропускаю."
    exit 0
fi

ARCHIVE_URL="https://codeload.github.com/sidor0912/FunPayCardinal/tar.gz/refs/heads/main"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "Скачиваю FunPayAPI (библиотека sidor0912)…"
# Повторы при временных сетевых/DNS сбоях: до 3 попыток с паузой 5/10 с
# (SPACEFUNPAY_RETRY_DELAY_SECONDS — фиксированная пауза, нужна тестам),
# плюс собственные ретраи curl/wget внутри каждой попытки.
download_archive() {
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --retry 3 --retry-delay 5 --retry-all-errors \
            --connect-timeout 15 --max-time 120 \
            "$ARCHIVE_URL" -o "$TMP_DIR/funpayapi.tar.gz"
    elif command -v wget >/dev/null 2>&1; then
        wget -q --tries=3 --waitretry=5 --timeout=30 \
            "$ARCHIVE_URL" -O "$TMP_DIR/funpayapi.tar.gz"
    else
        echo "Ошибка: нужен curl или wget." >&2
        return 1
    fi
}
download_attempt=1
while true; do
    if download_archive; then
        break
    fi
    rm -f "$TMP_DIR/funpayapi.tar.gz"
    if [ "$download_attempt" -ge 3 ]; then
        echo "Ошибка: не удалось скачать FunPayAPI после 3 попыток (сеть/DNS?)." >&2
        exit 1
    fi
    download_delay="${SPACEFUNPAY_RETRY_DELAY_SECONDS:-$((download_attempt * 5))}"
    echo "⚠️  Сеть/DNS ещё не отвечает, повтор скачивания FunPayAPI $((download_attempt + 1))/3 через $download_delay с…"
    sleep "$download_delay"
    download_attempt=$((download_attempt + 1))
done

tar -xzf "$TMP_DIR/funpayapi.tar.gz" -C "$TMP_DIR"
SRC_DIR="$(find "$TMP_DIR" -maxdepth 2 -type d -name FunPayAPI | head -n 1)"
if [ -z "$SRC_DIR" ] || [ ! -f "$SRC_DIR/account.py" ]; then
    echo "Ошибка: в архиве не нашлась папка FunPayAPI." >&2
    exit 1
fi

rm -rf FunPayAPI.new
cp -a "$SRC_DIR" FunPayAPI.new
rm -rf FunPayAPI
mv FunPayAPI.new FunPayAPI
{
    echo "FunPayAPI — внешняя библиотека, автор sidor0912."
    echo "Источник: https://github.com/sidor0912/FunPayCardinal (папка FunPayAPI)"
    echo "Скачано установщиком SpaceFunPay: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > FunPayAPI/.spacefunpay-source
echo "FunPayAPI установлена в ./FunPayAPI"
