"""1.9.2: уведомления демпинга в General синк-группы."""
from __future__ import annotations

import importlib.util
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "test_v190_harness", Path(__file__).with_name("test_v190.py"))
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
DempingBase = _h.DempingBase
PanelBase = _h.PanelBase
lot = _h.lot
seller = _h.seller

from spacefunpay import __version__  # noqa: E402
from spacefunpay.chat_sync import ChatSyncService  # noqa: E402
from tests.test_v160 import wait_for  # noqa: E402
from tests.test_v161 import OldTopicsBase  # noqa: E402
from spacefunpay.delivery import DeliveryRule, DeliveryService  # noqa: E402
from spacefunpay.schedules import (  # noqa: E402
    Scheduler, format_spec, parse_schedule_input)


class TestDempingGeneral(DempingBase):
    def setUp(self):
        super().setUp()
        self.group = []
        self.native.group_notify = \
            lambda text: self.group.append(text) or True
        self.native.engine.cached_lots = lambda: [{
            "id": 111, "title": "300 gold", "price": 258.44,
            "active": True, "category_name": "Mobile Legends",
            "subcategory_name": "Алмазы", "subcategory_id": 1425}]

    def public(self, competitor_price=250.0):
        return lambda sub: [
            lot(111, 300.0, "300 gold", seller(777)),
            lot(222, competitor_price, "300 gold",
                seller(2, stars=5, username="rival")),
        ]

    def test_version(self):
        self.assertEqual(__version__, "1.9.40")

    def test_auto_change_reports_to_general_with_reason(self):
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native._public_lots = self.public()
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)
        self.assertEqual(len(self.sent), 1)          # цена реально изменена
        self.assertEqual(self.notes, [])             # в личку не дублируем
        self.assertEqual(len(self.group), 1)
        text = self.group[0]
        self.assertIn("Обновил лот:", text)
        self.assertIn("300 gold", text)
        self.assertIn("funpay.com/lots/offer?id=111", text)
        self.assertIn("Mobile Legends → Алмазы", text)
        self.assertIn("Было: 300.00 ₽ → Стало: <b>249.99 ₽</b>", text)
        self.assertIn("Базовая:", text)
        self.assertIn("Из-за конкурента:", text)
        self.assertIn("rival", text)
        self.assertIn("funpay.com/lots/offer?id=222", text)
        self.assertIn("250.00 ₽", text)

    def test_notify_mode_marks_price_untouched(self):
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native._public_lots = self.public()
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.group), 1)
        self.assertIn("Обновил бы лот:", self.group[0])
        self.assertIn("цена на FunPay не тронута", self.group[0])
        # Та же цель вторым циклом — дедуп, General не спамим.
        self.native.price_cycle()
        self.assertEqual(len(self.group), 1)

    def test_many_changes_grouped_into_one_message(self):
        rules = {str(100 + i): self.rule(min_price=10.0)
                 for i in range(7)}
        self.native.save_price_rules(rules)
        self.native.set_setting("price_optimizer", "mode", "auto")
        public = [lot(100 + i, 300.0, "300 gold", seller(777))
                  for i in range(7)]
        public.append(lot(999, 200.0, "300 gold",
                          seller(2, stars=5, username="rival")))
        self.native._public_lots = lambda sub: public
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 7)
        self.assertEqual(len(self.group), 1)         # одно сводное
        self.assertIn("Обновил лотов: 7", self.group[0])
        self.assertIn("offer?id=100", self.group[0])
        self.assertIn("конкурент rival 200.00 ₽", self.group[0])

    def test_fallback_to_admin_without_group(self):
        self.native.group_notify = lambda text: False
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native._public_lots = self.public()
        self.native.price_cycle()
        self.assertEqual(self.group, [])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("Обновил бы лот:", self.notes[0])

    def test_notify_toggle_off_is_silent(self):
        self.native.set_setting("price_optimizer", "notify_admin", False)
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native.set_setting("price_optimizer", "mode", "auto")
        self.native._public_lots = self.public()
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 1)        # цена меняется
        self.assertEqual(self.group, [])             # но тишина
        self.assertEqual(self.notes, [])

    def test_sbp_rate_change_to_general(self):
        coefs = {1425: 1.15}
        self.native.engine.account.calc = lambda _t, sub_id, price=1000: \
            SimpleNamespace(methods=[SimpleNamespace(
                name="СБП (оплата по QR)",
                price=price * coefs[int(sub_id)], currency="₽")])
        self.native.save_price_rules({"111": self.rule(
            min_price=220.0, min_base_price=200.0)})
        self.native.state["sbp_coef"] = {
            "1425": {"coef": 1.10, "at": time.time() - 3700}}
        stats = self.native.refresh_sbp_rates()
        self.assertEqual(stats["notified"], 1)
        self.assertEqual(self.notes, [])
        self.assertEqual(len(self.group), 1)
        self.assertIn("Ставка СБП изменилась", self.group[0])
        self.assertIn("+10.00% → <b>+15.00%</b>", self.group[0])


class TestSendToGeneral(DempingBase):
    def make_sync(self, group_id=-100123, enabled=True):
        sync = ChatSyncService(self.base, self.config)
        sync.settings["chat_id"] = group_id
        sync.settings["enabled"] = enabled
        sent = []
        bot = SimpleNamespace(send_message=lambda chat_id, text, **kw:
                              sent.append((chat_id, text, kw)))
        sync._main_bot_getter = lambda: bot
        return sync, sent

    def test_general_has_no_thread_id(self):
        sync, sent = self.make_sync()
        self.assertTrue(sync.send_to_general("привет"))
        self.assertEqual(sent, [(-100123, "привет", {})])

    def test_no_group_or_disabled_returns_false(self):
        sync, sent = self.make_sync(group_id=None)
        self.assertFalse(sync.send_to_general("привет"))
        sync, sent = self.make_sync(enabled=False)
        self.assertFalse(sync.send_to_general("привет"))
        self.assertEqual(sent, [])

    def test_send_error_returns_false_not_raise(self):
        sync, _sent = self.make_sync()

        def boom(chat_id, text, **kw):
            raise RuntimeError("chat not found")
        sync._main_bot_getter = lambda: SimpleNamespace(
            send_message=boom)
        self.assertFalse(sync.send_to_general("привет"))


class TestDempingScreensFormatting(PanelBase):
    """Экраны демпинга блоками, а не слитным текстом (правка Maxim)."""

    def setUp(self):
        super().setUp()
        self.engine.lots_cache.upsert_lots([{
            "id": 52561868,
            "title": "💎 1000 + 155 (1155) алмазов [⚡️ Пополнение по ID] "
                     "[Только РУ 🇷🇺]",
            "price": 1580.23, "active": True, "amount": 10,
            "category_id": 129, "category_name": "Mobile Legends",
            "subcategory_id": 948, "subcategory_name": "Алмазы",
            "server": "RU", "side": "Пополнение по ID"}])
        self.native.save_price_rules({"52561868": {
            "active": True, "triggers": "1155 алмазов",
            "min_price": 1802.30, "min_base_price": 1580.27,
            "max_price": 99999, "price_step": 0.01, "rounding": 0.01,
            "min_rating": 4, "skip_no_rating": True,
            "outbid_offline": False, "subcategory_id": 948,
            "title": "1155 алмазов"}})
        self.native.state["sbp_coef"] = {
            "948": {"coef": 1.1405, "at": time.time()}}

    def test_rule_screen_blocks(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        main = self.last_text()
        self.assertIn("🏷 <b>Мои лоты и демпинг</b>", main)
        self.assertIn("📉 <b>Демпинг цен</b>", main)
        self.assertIn("⏱ Проверка цен: каждые 1 минуту", main)
        self.assertIn("📊 Проверка ставок СБП: каждые 1 час", main)
        self.assertIn("🔔 Уведомления:", main)
        self.assertIn("📦 Правил демпинга: 1 · активных: 1", main)
        # Один раздел у игры — экран выбора раздела пропущен, сразу лоты.
        self.panel._handle_callback(self.call("nat:demp_game:129:0"))
        section = self.last_text()
        self.assertIn("🎮 <b>Mobile Legends</b>\n📂 <b>Алмазы</b>\n\n",
                      section)
        self.assertIn("📊 Ставка СБП категории: +14.05%\n"
                      "🔁 Перепроверка ставки: каждые 1 час", section)
        self.panel._handle_callback(self.call("nat:demp_rule:52561868"))
        text = self.last_text()
        self.assertIn("📉 <b>Настройки лота #52561868</b>\n\n", text)
        self.assertIn("🏷 💎 1000 + 155 (1155) алмазов", text)
        self.assertIn("\n🎮 Игра: Mobile Legends\n", text)
        self.assertIn("\n📂 Раздел: Алмазы\n", text)
        self.assertIn("\n🖥 Сервер: RU\n", text)
        self.assertIn("\n📦 Количество: 10\n", text)
        self.assertIn("🏷 Цена продажи (базовая): 1580.27 ₽\n", text)
        self.assertIn("\n📊 Ставка СБП категории: +14.05%\n", text)
        self.assertIn("\n🛡 Мин. цена по СБП: 1802.30 ₽\n", text)
        self.assertIn("\n💰 Макс. цена по СБП: 99999 ₽\n", text)
        self.assertIn("\n\nВводи только цену закупа", text)
        self.assertTrue(text.endswith("Выбери параметр ниже."))
        # Слитной строки «цена · ставка · пол» больше нет.
        self.assertNotIn("₽ · ставка СБП", text)

    def test_single_section_skips_choice_in_demping_and_lots(self):
        # У игры один раздел: демпинг сразу открывает лоты раздела,
        # «Назад» возвращает в список игр, а не в пропущенный выбор.
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:demping"))
        self.panel._handle_callback(self.call("nat:demp_game:129:0"))
        text = self.last_text()
        self.assertIn("📂 <b>Алмазы</b>", text)
        self.assertIn("Выбери лот для настройки.", text)
        self.assertTrue(any("#52561868" in t
                            for t, _d in self.last_buttons()))
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("📉 <b>Демпинг цен</b>", self.last_text())
        # «Мои лоты» единообразно: игра с одним разделом — сразу лоты.
        self.panel._handle_callback(self.call("menu:lots"))
        self.assertIn("🏷 <b>Мои лоты и демпинг</b>", self.last_text())
        self.panel._handle_callback(self.call("lot:game:129:0"))
        text = self.last_text()
        self.assertIn("Алмазы", text)
        self.assertIn("Нажмите лот для управления.", text)
        buttons = [t for t, _d in self.last_buttons()]
        self.assertTrue(any("Пересканировать игру" in t for t in buttons))
        self.assertTrue(any("К играм" in t for t in buttons))
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("🏷 <b>Мои лоты и демпинг</b>", self.last_text())

    def test_no_plugins_button_chatsync_is_built_in(self):
        self.panel.show_main_menu(111, fresh=True)
        buttons = self.last_buttons()
        self.assertFalse(any("Плагины" in t or d == "menu:plugins"
                             for t, d in buttons))
        self.assertTrue(any(d == "menu:chatsync" for _t, d in buttons))
        self.panel.chat_sync = SimpleNamespace(
            enabled=True, group_id=-100123, bots=[],
            status=lambda: {"enabled": True, "ready": True,
                            "group_id": -100123, "threads": 5,
                            "bots": 0, "bots_ready": 0, "sync": {}})
        self.panel._handle_callback(self.call("menu:chatsync"))
        self.assertIn("Встроенная функция SpaceFunPay", self.last_text())
        # Старые callback плагинов ведут в главное меню, не падают.
        for data in ("menu:plugins", "plg:add", "plg:info:x"):
            self.panel._handle_callback(self.call(data))
            self.assertIn("панель управления", self.last_text())

    def test_always_online_has_no_toggle(self):
        # Старый конфиг always_online=false игнорируется: тумблера нет,
        # онлайн включён всегда, пока предложения показываются.
        self.config.set_module("always_online", False)
        self.engine.offers_hidden = False
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:funpay"))
        text = self.last_text()
        self.assertIn("Вечный онлайн: ✅ включён всегда", text)
        self.assertIn("Предложения показываются", text)
        self.assertFalse(any(d == "mod:always_online"
                             for _t, d in self.last_buttons()))
        # Скрытые предложения: онлайн выключен режимом торговли.
        self.engine.offers_hidden = True
        self.panel._handle_callback(self.call("menu:funpay"))
        self.assertIn("выключен режимом торговли", self.last_text())
        # Старый callback тумблера конфиг не переключает.
        self.panel._handle_callback(self.call("mod:always_online"))
        self.assertFalse(self.config.module_enabled("always_online"))


class TestTopicBatching(OldTopicsBase):
    def setUp(self):
        super().setUp()
        self.sync.batch_delay = 0.3
        self.sync.threads["42"] = 555
        self.sync._chat_names["42"] = "Buyer"
        self.config.save_seller_command_items([
            {"command": "/готовоамз", "text": "✅ Заказ выполнен!",
             "enabled": True}])

    def send(self, text):
        self.assertTrue(self.sync.handle_telegram_message(
            self.tg_message(text, 555, title="Buyer (42)")))

    def test_batch_one_message_with_command_and_confirmation(self):
        self.send("привет")
        self.send("/готовоамз")
        self.send("спасибо за покупку")
        self.assertTrue(wait_for(
            lambda: len(self.engine.handler.sent) == 1, timeout=3))
        # Одно сообщение FunPay, части через пустую строку, вместо
        # команды — заготовка, сама команда покупателю не ушла.
        self.assertEqual(self.engine.handler.sent, [(
            42, "привет\n\n✅ Заказ выполнен!\n\nспасибо за покупку")])
        # Подтверждение в теме с итоговым текстом.
        self.assertTrue(wait_for(lambda: any(
            "✅ Отправлено покупателю" in m.text
            and "✅ Заказ выполнен!" in m.text
            for m in self.main_bot.sent)))

    def test_separate_batches_after_pause(self):
        self.send("первое")
        self.assertTrue(wait_for(
            lambda: len(self.engine.handler.sent) == 1, timeout=3))
        self.send("второе")
        self.assertTrue(wait_for(
            lambda: len(self.engine.handler.sent) == 2, timeout=3))
        self.assertEqual([t for _c, t in self.engine.handler.sent],
                         ["первое", "второе"])

    def test_photo_flushes_text_first_and_goes_separately(self):
        images = []
        self.engine.upload_image = lambda payload, image_type="chat": 7
        self.engine.send_image_to_buyer = \
            lambda c, i: images.append((c, i)) or True
        self.main_bot.get_file = lambda fid: SimpleNamespace(
            file_path="photos/x.jpg")
        self.main_bot.download_file = lambda path: b"jpeg"
        self.send("смотри фото")
        message = self.tg_message("", 555, title="Buyer (42)")
        message.photo = [SimpleNamespace(file_id="p1", file_size=100)]
        self.assertTrue(self.sync.handle_telegram_message(message))
        self.assertTrue(wait_for(lambda: images == [(42, 7)], timeout=3))
        # Текст ушёл одним сообщением до картинки, не ждал дебаунс.
        self.assertEqual(self.engine.handler.sent, [(42, "смотри фото")])

    def test_batch_failure_honest_error_in_topic(self):
        def boom(chat_id, text, watermark=True):
            raise RuntimeError("слишком часто")
        self.engine.handler.send_to_buyer = boom
        with self.assertLogs("spacefunpay.chat_sync", level="WARNING"):
            self.send("привет")
            self.assertTrue(wait_for(lambda: any(
                "не отправилось" in m.text and "слишком часто" in m.text
                for m in self.main_bot.sent), timeout=3))
        self.assertFalse(any("✅ Отправлено" in m.text
                             for m in self.main_bot.sent))


class TestSchedules(PanelBase):
    def feed(self, text):
        message = SimpleNamespace(
            text=text, chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(message, self.panel._pending[111])

    def test_parse_both_forms(self):
        self.assertEqual(parse_schedule_input("каждые 12 часов"),
                         {"mode": "interval", "seconds": 43200})
        self.assertEqual(parse_schedule_input("каждые 5 минут"),
                         {"mode": "interval", "seconds": 300})
        self.assertEqual(parse_schedule_input("30 секунд"),
                         {"mode": "interval", "seconds": 30})
        self.assertEqual(parse_schedule_input("23:59"),
                         {"mode": "daily", "times": ["23:59"]})
        self.assertEqual(parse_schedule_input("12:00, 23:59"),
                         {"mode": "daily", "times": ["12:00", "23:59"]})
        self.assertEqual(parse_schedule_input("выкл"), {"mode": "off"})
        self.assertIsNone(parse_schedule_input("когда-нибудь"))
        self.assertEqual(format_spec({"mode": "interval", "seconds": 43200}),
                         "каждые 12 часов")

    def test_daily_moscow_and_persistence(self):
        scheduler = Scheduler(self.config)
        # 2026-12-09 20:59 UTC = 23:59 МСК.
        from datetime import datetime, timezone
        moment = datetime(2026, 12, 9, 20, 59,
                          tzinfo=timezone.utc).timestamp()
        scheduler.set_spec("backup", {"mode": "daily", "times": ["23:59"]},
                           now=moment - 3600)
        self.assertFalse(scheduler.due("backup", moment - 60))
        self.assertTrue(scheduler.due_and_mark("backup", moment))
        self.assertFalse(scheduler.due("backup", moment + 60))
        # Переживает рестарт: новый Scheduler читает тот же конфиг.
        self.assertFalse(Scheduler(self.config).due("backup", moment + 60))
        self.assertTrue(Scheduler(self.config).due(
            "backup", moment + 86400))

    def test_interval_applies_to_cycle(self):
        scheduler = self.native.scheduler
        scheduler.set_spec("sbp_rates",
                           {"mode": "interval", "seconds": 900},
                           now=1000.0)
        self.assertFalse(scheduler.due("sbp_rates", 1000 + 899))
        self.assertTrue(scheduler.due("sbp_rates", 1000 + 900))
        # Та же настройка видна как sbp_interval_minutes демпинга.
        self.assertEqual(self.native.settings("price_optimizer")
                         ["sbp_interval_minutes"], 15.0)

    def test_merged_settings_and_time_screen(self):
        self.panel.show_main_menu(111, fresh=True)
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("menu:settings", buttons)
        self.assertNotIn("menu:system", buttons)
        self.panel._handle_callback(self.call("menu:settings"))
        text = self.last_text()
        self.assertIn("Настройки и система", text)
        self.assertIn("Аптайм процесса", text)
        buttons = [d for _t, d in self.last_buttons()]
        for expected in ("set:time", "sys:logs", "sys:restart_confirm",
                         "set:backup"):
            self.assertIn(expected, buttons)
        # Старый callback системы ведёт в объединённый раздел.
        self.panel._handle_callback(self.call("menu:system"))
        self.assertIn("Настройки и система", self.last_text())
        # Экран «Время»: все действия строками с расписанием.
        self.panel._handle_callback(self.call("set:time"))
        text = self.last_text()
        for title in ("Сверка лотов", "Отправка бэкапа",
                      "Проверка ставок СБП", "Демпинг: проверка цен",
                      "Поднятие лотов", "Режим торговли"):
            self.assertIn(title, text)
        self.assertIn("каждые 1 час", text)      # ставки СБП дефолт
        self.assertIn("каждые 1 минуту", text)    # демпинг дефолт
        self.assertIn("выключено", text)          # сверка/бэкап дефолт
        # Назад по стеку в объединённый раздел.
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("Настройки и система", self.last_text())

    def test_time_input_and_shared_sbp_setting(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:settings"))
        self.panel._handle_callback(self.call("set:time"))
        self.panel._handle_callback(self.call("set:time:lots_scan"))
        self.panel._handle_callback(self.call("set:time_interval:lots_scan"))
        self.feed("каждые 12 часов")
        spec = self.native.scheduler.get_spec("lots_scan")
        self.assertEqual(spec, {"mode": "interval", "seconds": 43200.0})
        self.assertIn("каждые 12 часов", self.last_text())
        # Бэкап ежедневно в 23:59.
        self.panel._handle_callback(self.call("panel:back"))
        self.panel._handle_callback(self.call("set:time:backup"))
        self.panel._handle_callback(self.call("set:time_daily:backup"))
        self.feed("23:59")
        self.assertEqual(self.native.scheduler.get_spec("backup"),
                         {"mode": "daily", "times": ["23:59"]})
        # Ставки СБП из «Времени» — та же настройка, что в демпинге.
        self.panel._handle_callback(self.call("panel:back"))
        self.panel._handle_callback(self.call("set:time:sbp_rates"))
        self.panel._handle_callback(self.call("set:time_interval:sbp_rates"))
        self.feed("каждые 15 минут")
        self.assertEqual(self.native.settings("price_optimizer")
                         ["sbp_interval_minutes"], 15.0)
        self.panel._handle_callback(self.call("menu:demping"))
        self.assertIn("📊 Проверка ставок СБП: каждые 15 минут",
                      self.last_text())
        # И наоборот: правка в демпинге видна во «Времени».
        self.panel._handle_callback(self.call("nat:demp_sbp_interval"))
        self.feed("2 часа")
        self.assertEqual(self.native.scheduler.get_spec("sbp_rates")
                         ["seconds"], 7200.0)
        self.panel._handle_callback(self.call("menu:settings"))
        self.panel._handle_callback(self.call("set:time"))
        self.assertIn("Проверка ставок СБП: каждые 2 часа",
                      self.last_text())


class TestOrdersAndBlacklistEditing(PanelBase):
    def feed(self, text):
        message = SimpleNamespace(
            text=text, chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(message, self.panel._pending[111])

    def test_confirm_delay_free_input_recomputes_queue(self):
        self.native.state["confirm_queue"]["42"] = {
            "chat_id": 7, "buyer": "B", "paid_at": 1000.0,
            "due": 1000.0 + 12 * 3600, "title": "lot"}
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:orders"))
        self.panel._handle_callback(self.call("nat:confirm"))
        self.assertIn("Текст:", self.last_text())
        self.panel._handle_callback(self.call("nat:confirm_delay_custom"))
        self.feed("6 часов")
        self.assertEqual(self.native.settings("confirm_reminder")
                         ["delay_hours"], 6.0)
        self.assertEqual(self.native.state["confirm_queue"]["42"]["due"],
                         1000.0 + 6 * 3600)
        self.assertIn("Задержка после оплаты: 6.0 ч", self.last_text())

    def test_review_interval_and_attempts_free_input(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:orders"))
        self.panel._handle_callback(self.call("nat:review"))
        self.panel._handle_callback(self.call("nat:review_interval_custom"))
        self.feed("12 часов")
        self.assertEqual(self.native.settings("review_reminder")
                         ["interval_hours"], 12.0)
        self.panel._handle_callback(self.call("nat:review_attempts_custom"))
        self.feed("5")
        self.assertEqual(self.native.settings("review_reminder")
                         ["attempts"], 5)

    def test_order_message_delays(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:orders"))
        self.panel._handle_callback(self.call("ord:confirm_reply"))
        self.assertIn("Задержка: сразу", str(self.last_buttons()))
        self.panel._handle_callback(
            self.call("ord:delay:confirm_delay_minutes"))
        self.feed("30 минут")
        self.assertEqual(self.config.section("order_messages")
                         ["confirm_delay_minutes"], 30.0)
        self.assertIn("через 30 мин", str(self.last_buttons()))

    def test_blacklist_refund_text_and_stars_editable(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:blacklist"))
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("nat:refund", buttons)
        self.assertIn("blk:add", buttons)
        self.panel._handle_callback(self.call("nat:refund"))
        text = self.last_text()
        self.assertIn("Текст покупателю после авто-возврата", text)
        self.assertIn("чёрном списке", text)
        self.panel._handle_callback(self.call("nat:refund_text"))
        self.feed("Возврат сделан, извините!")
        self.assertEqual(self.native.settings("auto_refund")
                         ["blacklist_message"],
                         "Возврат сделан, извините!")
        self.assertIn("Возврат сделан", self.last_text())
        self.panel._handle_callback(self.call("nat:refund_stars_custom"))
        self.feed("2")
        self.assertEqual(self.native.settings("auto_refund")
                         ["add_blacklist_max_stars"], 2)
        self.panel._handle_callback(self.call("nat:refund_cap"))
        message = SimpleNamespace(
            text="500", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(message, self.panel._pending[111])
        self.assertEqual(self.native.settings("auto_refund")
                         ["blacklist_max_amount"], 500.0)

    def test_templates_removed_old_callbacks_safe(self):
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:answers"))
        self.assertNotIn("Заготовки ответов", self.last_text())
        self.panel._handle_callback(self.call("ans:tpl_list"))
        self.assertIn("Автоответы", self.last_text())
        self.panel._handle_callback(self.call("replytpl:abc"))
        self.assertIn("Автоответы", self.last_text())


class TestDeliveryPhoto(PanelBase):
    def make_rule(self, **kw):
        rule = DeliveryRule(name="🧈 1000 золота", goods_file="",
                            template="Спасибо!", infinite=True, **kw)
        self.config.section("delivery")["rules"] = [rule.to_dict()]
        self.config.save()
        return rule

    def test_rule_photo_sent_on_delivery_and_old_template(self):
        rule = self.make_rule(photo_id=187904134)
        sent = []
        order = SimpleNamespace(
            id="P1", chat_id=42, buyer_username="B", amount=1,
            description="🧈 1000 золота", title="🧈 1000 золота",
            subcategory=SimpleNamespace(id=1, name="Золото"), price=100)
        result = DeliveryService([rule], self.base, self.state).deliver(
            order, lambda chat, text: sent.append(text))
        self.assertEqual(result.status, "delivered")
        self.assertIn("$photo=187904134", sent[0])
        # Старое правило только с $photo= в шаблоне — как раньше, без дубля.
        old = DeliveryRule(name="old", goods_file="",
                           template="$photo=555", infinite=True)
        sent.clear()
        order.id = "P2"
        DeliveryService([old], self.base, self.state).deliver(
            order, lambda chat, text: sent.append(text))
        self.assertEqual(sent, ["$photo=555"])

    def test_upload_registers_number_and_binds_rule(self):
        self.make_rule()
        self.engine.upload_image = lambda data, image_type="chat": 1234567890
        self.panel.show_main_menu(111, fresh=True)
        self.panel._handle_callback(self.call("menu:delivery"))
        buttons = [d for _t, d in self.last_buttons()]
        self.assertIn("del:photos", buttons)
        self.panel._handle_callback(self.call("del:rule:0"))
        text = self.last_text()
        # Экран правила блоками, не слитный.
        self.assertIn("🚀 <b>Правило автовыдачи</b>\n\n🏷 🧈 1000 золота\n\n", text)
        self.assertIn("📦 На складе: ∞ (без файла)\n📷 Фото: не привязано\n\n", text)
        self.assertIn("⏳ Задержка выдачи:", text)
        self.assertNotIn("сек · порог", text)
        self.panel._handle_callback(self.call("del:photo:0"))
        self.panel._handle_callback(self.call("del:photo_upload_rule:0"))
        self.assertEqual(self.panel._pending[111]["action"], "upload_image")
        # Фото пришло документом PNG.
        self.bot.get_file = lambda fid: SimpleNamespace(file_path="x.png")
        self.bot.download_file = lambda path: b"png-bytes"
        message = SimpleNamespace(
            document=SimpleNamespace(file_name="gold.png", file_id="f1"),
            chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.assertTrue(self.panel._handle_document(message))
        texts = [m.text for m in self.bot.sent] + \
            [m.text for m in self.bot.edited]
        self.assertTrue(any("присвоен номер" in t
                            and "photo1234567890" in t for t in texts))
        self.assertEqual(self.config.data["uploaded_photos"][0]["id"],
                         1234567890)
        rule = self.panel._delivery_rules()[0]
        self.assertEqual(rule.photo_id, 1234567890)
        # Список фото и привязка вводом номера.
        self.panel._handle_callback(self.call("del:photos"))
        self.assertIn("photo1234567890", self.last_text())
        self.panel._handle_callback(self.call("del:photo:0"))
        self.panel._handle_callback(self.call("del:photo_number:0"))
        feed = SimpleNamespace(
            text="photo777", chat=SimpleNamespace(id=111),
            from_user=SimpleNamespace(id=111))
        self.panel._handle_pending_extra(feed, self.panel._pending[111])
        self.assertEqual(self.panel._delivery_rules()[0].photo_id, 777)


class TestBotCommandsAndDescriptions(PanelBase):
    def test_commands_own_spacefunpay_all_scopes(self):
        from spacefunpay.telegram_bot import BOT_COMMANDS
        names = [name for name, _d in BOT_COMMANDS]
        for expected in ("menu", "status", "profile", "old_orders",
                         "sras_info", "restart", "check_updates",
                         "update", "setup_sync_chat", "sync_chats",
                         "watch", "history"):
            self.assertIn(expected, names)
        for _name, description in BOT_COMMANDS:
            self.assertNotIn("FPC", description)
            self.assertNotIn("Cardinal", description)
        calls = []
        self.panel.bot.set_my_commands = \
            lambda commands, scope=None: calls.append((commands, scope))
        self.panel.refresh_bot_commands()
        # default + личные + группы (+ админы чатов, если telebot умеет)
        self.assertGreaterEqual(len(calls), 3)
        for commands, _scope in calls:
            self.assertEqual([c.command for c in commands], names)

    def test_sync_bot_descriptions_same_as_main(self):
        from spacefunpay import (MAIN_BOT_DESCRIPTION,
                                 MAIN_BOT_SHORT_DESCRIPTION)
        from spacefunpay.chat_sync import (SYNC_BOT_DESCRIPTION,
                                          SYNC_BOT_SHORT_DESCRIPTION,
                                          ChatSyncService)
        self.assertEqual(SYNC_BOT_SHORT_DESCRIPTION,
                         MAIN_BOT_SHORT_DESCRIPTION)
        self.assertEqual(SYNC_BOT_DESCRIPTION, MAIN_BOT_DESCRIPTION)
        self.assertIn("SpaceFunPay", MAIN_BOT_SHORT_DESCRIPTION)
        self.assertIn("github.com/pratokwau/SpaceFunPay",
                      MAIN_BOT_SHORT_DESCRIPTION)
        set_calls = {}
        fake = SimpleNamespace(
            get_my_short_description=lambda: SimpleNamespace(
                short_description="старое"),
            get_my_description=lambda: SimpleNamespace(
                description="старое"),
            set_my_short_description=lambda v: set_calls.update(short=v),
            set_my_description=lambda v: set_calls.update(full=v))
        ChatSyncService._ensure_bot_descriptions(fake)
        self.assertEqual(set_calls["short"], MAIN_BOT_SHORT_DESCRIPTION)
        self.assertEqual(set_calls["full"], MAIN_BOT_DESCRIPTION)


if __name__ == "__main__":
    unittest.main()
