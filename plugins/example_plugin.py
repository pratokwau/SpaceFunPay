"""Пример плагина SpaceFunPay.

Скопируйте файл под другим именем в папку plugins/ и перезапустите сервис
(systemctl restart spacefunpay). Файлы, начинающиеся с "_", не загружаются.

Доступные хуки (определяйте любые):
- on_start(ctx)
- on_new_order(ctx, order)
- on_delivery(ctx, order, goods)
- on_new_message(ctx, message)
- on_order_status(ctx, order)
- on_raise(ctx, category_name)

ctx.config — конфиг, ctx.account — FunPayAPI.Account,
ctx.send_funpay_message(chat_id, text) — написать покупателю,
ctx.notify_telegram(text) — уведомление админам, ctx.logger — логгер.

Внимание: плагин — код с полным доступом к аккаунту и серверу.
Ставьте только плагины, которым доверяете.
"""


def on_new_order(ctx, order):
    ctx.logger.info("Плагин: новый заказ %s от %s", order.id, order.buyer_username)


def on_delivery(ctx, order, goods):
    # Например, можно дополнительно поблагодарить покупателя.
    # ctx.send_funpay_message(order.chat_id, "Спасибо за покупку! Буду рад отзыву ⭐")
    ctx.logger.info("Плагин: выдано %d ед. по заказу %s", len(goods), order.id)
