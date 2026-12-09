"""Консольная часть установки: спрашивает ТОЛЬКО токен Telegram-бота и ID админа.

Всё остальное (golden_key FunPay, user-agent, прокси, модули, автовыдача,
автоответы) настраивается через Telegram-бота после первого /start.

Используется установщиком install.sh::

    python -m spacefunpay.setup_wizard --config configs/config.json \
        --token 123:ABC --admin-id 123456789

Без аргументов — интерактивно задаёт те же два вопроса.
Существующий конфиг не затирается: обновляются только токен и админ,
остальные настройки, товары и данные сохраняются.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from .config import Config

TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")


def validate_token(token: str) -> bool:
    return bool(TOKEN_RE.match((token or "").strip()))


def validate_admin_id(value: str) -> int | None:
    try:
        admin_id = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return admin_id if admin_id > 0 else None


def write_telegram_credentials(config_path: str | Path, token: str, admin_id: int) -> Config:
    config = Config.load(config_path)
    telegram = config.section("telegram")
    telegram["token"] = token.strip()
    admins = [int(i) for i in telegram.get("admin_ids") or []]
    if admin_id not in admins:
        admins.append(admin_id)
    telegram["admin_ids"] = admins
    config.save()
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="spacefunpay-setup",
        description="SpaceFunPay: записать токен Telegram-бота и ID админа в конфиг",
    )
    parser.add_argument("--config", default="configs/config.json")
    parser.add_argument("--token", default=None, help="токен Telegram-бота от @BotFather")
    parser.add_argument("--admin-id", default=None, help="ваш числовой Telegram ID")
    args = parser.parse_args(argv)

    token = args.token
    if token is None:
        print("🪐 SpaceFunPay — установка")
        print("Нужны только две вещи, всё остальное настроите в Telegram-боте.\n")
        token = input("Токен Telegram-бота (от @BotFather): ").strip()
    if not validate_token(token):
        print("Ошибка: токен не похож на токен Telegram-бота (формат 123456:ABC-...).",
              file=sys.stderr)
        return 2

    admin_raw = args.admin_id
    if admin_raw is None:
        admin_raw = input("Ваш числовой Telegram ID (узнать: @userinfobot): ").strip()
    admin_id = validate_admin_id(admin_raw)
    if admin_id is None:
        print("Ошибка: ID админа должен быть положительным числом.", file=sys.stderr)
        return 2

    write_telegram_credentials(args.config, token, admin_id)
    print(f"Готово: конфиг записан в {args.config} (права 600).")
    print("Дальше откройте вашего Telegram-бота и нажмите /start — "
          "он проведёт по настройке FunPay.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
