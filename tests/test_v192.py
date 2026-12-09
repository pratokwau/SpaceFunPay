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
        self.assertEqual(__version__, "1.9.2")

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
        self.assertIn("цена изменена", text)
        self.assertIn("300 gold", text)
        self.assertIn("#111", text)
        self.assertIn("funpay.com/lots/offer?id=111", text)
        self.assertIn("Mobile Legends → Алмазы", text)
        self.assertIn("СБП: 300.00 → <b>249.99 ₽</b>", text)
        self.assertIn("базовая:", text)
        self.assertIn("конкурент rival — 250.00 ₽", text)
        self.assertIn("шаг 0.01 ₽", text)
        self.assertIn("мин по СБП 216.00 ₽", text)
        self.assertIn("ставка СБП +16.09%", text)

    def test_notify_mode_marks_price_untouched(self):
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native._public_lots = self.public()
        stats = self.native.price_cycle()
        self.assertEqual(stats["changed"], 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.group), 1)
        self.assertIn("изменил бы цену", self.group[0])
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
        self.assertIn("изменено цен — 7", self.group[0])
        self.assertIn("#100", self.group[0])
        self.assertIn("конкурент rival 200.00 ₽", self.group[0])

    def test_fallback_to_admin_without_group(self):
        self.native.group_notify = lambda text: False
        self.native.save_price_rules({"111": self.rule(min_price=216.0)})
        self.native._public_lots = self.public()
        self.native.price_cycle()
        self.assertEqual(self.group, [])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("изменил бы цену", self.notes[0])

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
        self.assertIn("📉 <b>Демпинг цен</b>\n\n", main)
        self.assertIn("⏱ Интервал проверки:", main)
        self.assertIn("🔔 Уведомления:", main)
        self.assertIn("📦 Правил: 1 · активных: 1", main)
        # Один раздел у игры — экран выбора раздела пропущен, сразу лоты.
        self.panel._handle_callback(self.call("nat:demp_game:129:0"))
        section = self.last_text()
        self.assertIn("🎮 <b>Mobile Legends</b>\n📂 <b>Алмазы</b>\n\n",
                      section)
        self.assertIn("📊 Ставка СБП категории: +14.05%\n"
                      "🔁 Перепроверка ставки: раз в час", section)
        self.panel._handle_callback(self.call("nat:demp_rule:52561868"))
        text = self.last_text()
        self.assertIn("📉 <b>Настройки лота #52561868</b>\n\n", text)
        self.assertIn("🏷 💎 1000 + 155 (1155) алмазов", text)
        self.assertIn("\n🎮 Игра: Mobile Legends\n", text)
        self.assertIn("\n📂 Раздел: Алмазы\n", text)
        self.assertIn("\n🖥 Сервер: RU\n", text)
        self.assertIn("\n📦 Количество: 10\n", text)
        self.assertIn("\n\n💵 Цена: 1580.27 ₽\n", text)
        self.assertIn("\n📊 Ставка СБП категории: +14.05%\n", text)
        self.assertIn("\n🛡 Мин. цена по СБП: 1802.30 ₽\n", text)
        self.assertIn("\n💰 Макс. цена по СБП: 99999 ₽\n", text)
        self.assertIn("\n\nУказывай просто цену", text)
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
        self.assertIn("🏷 <b>Мои лоты</b>", self.last_text())
        self.panel._handle_callback(self.call("lot:game:129:0"))
        text = self.last_text()
        self.assertIn("Алмазы", text)
        self.assertIn("Нажмите лот для управления.", text)
        buttons = [t for t, _d in self.last_buttons()]
        self.assertTrue(any("Пересканировать игру" in t for t in buttons))
        self.assertTrue(any("К играм" in t for t in buttons))
        self.panel._handle_callback(self.call("panel:back"))
        self.assertIn("🏷 <b>Мои лоты</b>", self.last_text())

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


if __name__ == "__main__":
    unittest.main()
