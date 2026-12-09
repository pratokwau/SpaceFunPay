# Благодарности и сторонние компоненты

## FunPayAPI

SpaceFunPay работает поверх библиотеки **FunPayAPI** автора
[sidor0912](https://github.com/sidor0912) — отдельного пакета для
разработчиков из репозитория
[FunPayCardinal](https://github.com/sidor0912/FunPayCardinal)
(папка `FunPayAPI`).

FunPayAPI **не входит** в этот репозиторий и не является разработкой
SpaceFunPay. При установке скрипт `scripts/fetch_funpayapi.sh` скачивает
папку `FunPayAPI` из репозитория автора в локальную папку `./FunPayAPI`
(она в `.gitignore`) — как внешнюю зависимость.

Весь остальной код SpaceFunPay (движок, автовыдача, автоответы,
Telegram-панель, установщик) написан самостоятельно для этого проекта.

## Прочее

- [pyTelegramBotAPI](https://github.com/eternnoir/pyTelegramBotAPI) — Telegram-бот.
- SpaceFunPay не аффилирован с FunPay. Используйте на свой риск и
  соблюдайте правила площадки.
