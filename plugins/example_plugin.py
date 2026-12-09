"""Пример плагина SpaceFunPay.

Установка: пришлите файл .py боту в Telegram (/menu → 🧩 Плагины →
«Добавить плагин») или положите в папку plugins/ и нажмите
«Перезагрузить плагины». Файлы, начинающиеся с "_", не загружаются.

Метаданные ниже показываются в панели. Доступные хуки (любые):
- on_start(ctx)
- on_new_order(ctx, order)
- on_delivery(ctx, order, goods)
- on_low_stock(ctx, rule, remaining)
- on_new_message(ctx, message)
- on_order_status(ctx, order)
- on_review(ctx, review)
- on_raise(ctx, category_name)

ctx.config — конфиг, ctx.account — FunPayAPI.Account,
ctx.send_funpay_message(chat_id, text) — написать покупателю,
ctx.notify_telegram(text) — уведомление админам, ctx.logger — логгер.

Внимание: плагин — код с полным доступом к аккаунту и серверу.
Ставьте только плагины, которым доверяете.
"""

__plugin__ = {
    "name": "Пример плагина",
    "description": "Логирует новые заказы и выдачи.",
    "version": "1.0.0",
    "author": "SpaceFunPay",
}


def on_new_order(ctx, order):
    ctx.logger.info("Плагин: новый заказ %s от %s", order.id, order.buyer_username)


def on_delivery(ctx, order, goods):
    # Например, можно дополнительно поблагодарить покупателя.
    # ctx.send_funpay_message(order.chat_id, "Спасибо за покупку! Буду рад отзыву ⭐")
    ctx.logger.info("Плагин: выдано %d ед. по заказу %s", len(goods), order.id)
