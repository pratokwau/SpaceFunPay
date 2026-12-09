"""Тесты расширения 1.2.0: паритет с Cardinal, панель, бэкенд, 429."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import types as pytypes
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

# Заглушка telebot для тестов панели без установленной библиотеки.
_telebot = pytypes.ModuleType("telebot")
_telebot_types = pytypes.ModuleType("telebot.types")


class _Button:
    def __init__(self, text, callback_data=None):
        self.text = text
        self.callback_data = callback_data


class _Markup:
    def __init__(self):
        self.keyboard = []

    def row(self, *buttons):
        self.keyboard.append(list(buttons))

    def add(self, *buttons):
        self.keyboard.append(list(buttons))


_telebot_types.InlineKeyboardButton = _Button
_telebot_types.InlineKeyboardMarkup = _Markup
_telebot.types = _telebot_types
sys.modules.setdefault("telebot", _telebot)
sys.modules.setdefault("telebot.types", _telebot_types)

from spacefunpay import templates
from spacefunpay.autoresponse import AutoResponseRule
from spacefunpay.backup import create_backup, restore_backup
from spacefunpay.config import Config
from spacefunpay.delivery import DeliveryRule, DeliveryService
from spacefunpay.engine import EventHandler, FunPayEngine
from spacefunpay.plugins import PluginContext, PluginManager
from spacefunpay.storage import GoodsStock, StateStore
from spacefunpay.system_info import redact, tail_log
from spacefunpay.telegram_bot import TelegramPanel


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        for name in ("configs", "storage", "goods", "logs", "plugins"):
            (self.base / name).mkdir(parents=True, exist_ok=True)
        self.config = Config.load(self.base / "configs" / "config.json")
        self.config.section("telegram").update(
            {"admin_ids": [111], "token": "123:secret-token",
             "notification_chat_ids": [111]})
        self.config.section("funpay")["golden_key"] = "a" * 32
        self.config.save()
        self.state = StateStore(self.base / "storage" / "state.json")
        self.notifications = []

    def tearDown(self):
        self.tmp.cleanup()

    def notifier(self, text, funpay_chat_id=None, kind=None, order_id=None):
        self.notifications.append((text, funpay_chat_id, kind, order_id))


class FakeAccount:
    id = 777
    username = "seller_max"

    def __init__(self):
        self.sent = []
        self.images = []
        self.categories = []
        self.raise_calls = []
        self.raise_wait = 14400
        self.raise_error = None
        self.saved = []
        self.refunds = []
        self.reviews = []
        self.lot_fields_map = {}
        self.my_sub_calls = 0

    def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))
        return SimpleNamespace(id=len(self.sent))

    def send_image(self, chat_id, image_id):
        self.images.append((chat_id, image_id))

    def upload_image(self, data, type_="chat"):
        return 4242

    def raise_lots(self, category_id):
        self.raise_calls.append(category_id)
        if self.raise_error:
            raise self.raise_error
        return self.raise_wait

    def get_my_subcategory_lots(self, sub_id):
        self.my_sub_calls += 1
        return [SimpleNamespace(id=1)] if sub_id == 42 else []

    def get_user(self, user_id):
        raise RuntimeError("no profile lots")

    def get_lot_fields(self, lot_id):
        return self.lot_fields_map[lot_id]

    def save_lot(self, fields):
        self.saved.append(fields)
        return True

    def get_api_balance(self):
        return SimpleNamespace(total_rub=1500, available_rub=None,
                               total_usd=10, available_usd=None,
                               total_eur=None, available_eur=None, deals=300)

    def refund(self, order_id):
        self.refunds.append(order_id)
        return True

    def send_review(self, order_id, text):
        self.reviews.append((order_id, text))

    def get_chats_histories(self, chats):
        return {k: [SimpleNamespace(author="buyer", text="привет")]
                for k in chats}


class TestConfigV120(Base):
    def test_migration_old_config(self):
        path = self.base / "configs" / "old.json"
        path.write_text(json.dumps({
            "funpay": {"golden_key": "b" * 32},
            "telegram": {"token": "t", "admin_ids": [1]},
            "auto_response": {"greeting_text": "Старое приветствие $username",
                              "rules": []},
            "delivery": {"out_of_stock_template": "Старый пустой склад",
                         "rules": []},
            "raise": {"exclude_category_ids": [5]},
        }), encoding="utf-8")
        config = Config.load(path)
        self.assertEqual(config.template("greeting"), "Старое приветствие $username")
        self.assertEqual(config.template("out_of_stock"), "Старый пустой склад")
        self.assertEqual(config.section("raise")["disabled_category_ids"], [5])
        self.assertEqual(config.language, "ru")
        self.assertFalse(config.module_enabled("thank_you"))

    def test_admins_protection(self):
        self.assertTrue(self.config.add_admin(222)[0])
        self.assertFalse(self.config.add_admin(222)[0])
        ok, _ = self.config.remove_admin(111, actor_id=111)
        self.assertFalse(ok)  # себя нельзя
        ok, _ = self.config.remove_admin(222, actor_id=111)
        self.assertTrue(ok)
        ok, _ = self.config.remove_admin(111, actor_id=999)
        self.assertFalse(ok)  # последнего нельзя

    def test_blacklist_and_export_import(self):
        self.config.blacklist_add("BadBuyer")
        self.config.blacklist_add("555")
        self.assertTrue(self.config.is_blacklisted("badbuyer", None))
        self.assertTrue(self.config.is_blacklisted("anyone", 555))
        exported = self.config.export_masked()
        self.assertEqual(exported["funpay"]["golden_key"], "***")
        self.assertEqual(exported["telegram"]["token"], "***")
        ok, _ = self.config.import_data(exported)
        self.assertTrue(ok)
        self.assertEqual(self.config.golden_key, "a" * 32)  # секрет сохранён
        ok, _ = self.config.import_data({"telegram": {"admin_ids": []}})
        self.assertTrue(ok)
        self.assertTrue(self.config.admin_ids)  # импорт не отрезает доступ


class TestStorageV120(Base):
    def test_sales_stats_and_cooldown_and_low_stock(self):
        import time
        now = time.time()
        self.state.record_sale("A1", 100, currency="₽", ts=now)
        self.state.record_sale("A2", 50, currency="₽", ts=now, status="REFUNDED")
        self.state.record_sale("A3", 200, currency="₽", ts=now - 40 * 86400)
        summary = self.state.sales_since(now - 86400)
        self.assertEqual(summary["orders"], 1)
        self.assertEqual(summary["revenue"]["₽"], 100)
        self.state.mark_cooldown("chat1", now=1000)
        self.assertGreater(self.state.cooldown_left("chat1", 60, now=1030), 0)
        self.assertEqual(self.state.cooldown_left("chat1", 60, now=2000), 0)
        self.assertTrue(self.state.low_stock_should_warn("r", 2, 3))
        self.assertFalse(self.state.low_stock_should_warn("r", 2, 3))
        self.assertTrue(self.state.low_stock_should_warn("r", 1, 3))
        self.assertFalse(self.state.low_stock_should_warn("r", 10, 3))
        self.assertTrue(self.state.low_stock_should_warn("r", 3, 3))

    def test_greeting_due(self):
        self.assertTrue(self.state.greeting_due("c1", 2, True, now=1000))
        self.state.mark_greeted("c1", ts=1000)
        self.assertFalse(self.state.greeting_due("c1", 2, True, now=1000 + 10 * 86400))
        self.assertFalse(self.state.greeting_due("c1", 2, False, now=2000))
        self.assertTrue(self.state.greeting_due("c1", 2, False, now=1000 + 3 * 86400))


class TestRulesAndTemplates(Base):
    def test_autoresponse_set_and_templates_aliases(self):
        rule = AutoResponseRule.from_dict(
            {"trigger": "привет|здравствуйте", "response": "hi"})
        self.assertTrue(rule.matches("Здравствуйте"))
        self.assertFalse(rule.matches("пока"))
        text = templates.render(
            "$product $order_title $order_link $category $date_text",
            {"goods": "KEY", "lot_name": "Steam", "order_id": "ABC",
             "subcategory": "Ключи"})
        self.assertIn("KEY Steam https://funpay.com/orders/ABC/", text)

    def test_delivery_infinite_and_multi_off(self):
        order = SimpleNamespace(
            id="O1", title="Steam", description="Steam", buyer_username="b",
            buyer_id=1, price=10, currency="₽", amount=3, chat_id="c",
            subcategory=None)
        sent = []
        rule = DeliveryRule(name="inf", goods_file="goods/inf.txt", template="Товар: $goods", infinite=True)
        service = DeliveryService([rule], self.base, self.state)
        result = service.deliver(order, lambda c, t: sent.append(t), seller="s")
        self.assertEqual(result.status, "delivered")
        self.assertIsNone(result.remaining)

        stock = GoodsStock(self.base / "goods" / "x.txt")
        stock.add(["K1", "K2", "K3"])
        rule2 = DeliveryRule(name="one", template="$goods",
                             goods_file="goods/x.txt", multi_delivery=False)
        order2 = SimpleNamespace(**{**vars(order), "id": "O2"})
        result = DeliveryService([rule2], self.base, self.state).deliver(
            order2, lambda c, t: sent.append(t))
        self.assertEqual(result.goods, ["K1"])
        self.assertEqual(stock.count(), 2)


class TestPluginsV120(Base):
    def manager(self, disabled=None):
        ctx = PluginContext(config=self.config,
                            notify_telegram=lambda text: None)
        return PluginManager(self.base / "plugins", ctx,
                             disabled=lambda: disabled or [])

    def test_metadata_install_disable_delete(self):
        manager = self.manager()
        ok, _ = manager.install("demo.py", (
            '__plugin__ = {"name": "Демо", "version": "2.0", '
            '"description": "Тест", "author": "Max"}\n'
            "def on_new_order(ctx, order):\n    pass\n").encode())
        self.assertTrue(ok)
        info = manager.list_plugins()[0]
        self.assertEqual((info.name, info.version, info.author),
                         ("Демо", "2.0", "Max"))
        self.assertIn("on_new_order", info.hooks)
        ok, _ = manager.install("bad.py", b"def broken(:\n")
        self.assertFalse(ok)
        ok, _ = manager.install("evil.txt", b"def on_start(ctx): pass")
        self.assertFalse(ok)
        disabled_manager = self.manager(disabled=["demo"])
        self.assertEqual(disabled_manager.load(), [])
        self.assertFalse(disabled_manager.list_plugins()[0].enabled)
        self.assertTrue(manager.delete("demo"))
        self.assertEqual(manager.list_plugins(), [])

    def test_noplug_marker(self):
        (self.base / "plugins" / "skip.py").write_text(
            "# noplug\ndef on_start(ctx):\n    pass\n", encoding="utf-8")
        self.assertEqual(self.manager().load(), [])


class TestBackup(Base):
    def test_roundtrip_and_zip_slip(self):
        (self.base / "goods" / "a.txt").write_text("KEY\n", encoding="utf-8")
        payload = create_backup(self.base)
        (self.base / "goods" / "a.txt").write_text("", encoding="utf-8")
        ok, _ = restore_backup(self.base, payload)
        self.assertTrue(ok)
        self.assertEqual((self.base / "goods" / "a.txt").read_text(), "KEY\n")
        evil = io.BytesIO()
        with zipfile.ZipFile(evil, "w") as archive:
            archive.writestr("../evil.txt", "x")
            archive.writestr("goods/ok.txt", "y")
        ok, _ = restore_backup(self.base, evil.getvalue())
        self.assertTrue(ok)
        self.assertFalse((self.base.parent / "evil.txt").exists())


class TestEngineV120(Base):
    def engine(self, account):
        engine = FunPayEngine(self.config, self.base, self.state, self.notifier)
        engine.account = account
        engine.handler.account = account
        engine._sleep = lambda seconds: None
        return engine

    def category(self, cat_id=10, name="Steam", sub_id=42):
        sub = SimpleNamespace(id=sub_id, name="Ключи",
                              type=SimpleNamespace(name="COMMON"))
        return SimpleNamespace(id=cat_id, name=name,
                               get_subcategories=lambda: [sub])

    def test_raise_cache_backoff_and_disabled(self):
        account = FakeAccount()
        account.categories = [self.category(), self.category(11, "Origin", 43)]
        engine = self.engine(account)
        # Категории с лотами берутся из кэша скана, а не обходом trade-страниц.
        engine.lots_cache.upsert_lots([{
            "id": 1, "title": "Лот", "active": True, "category_id": 10,
            "category_name": "Steam", "subcategory_id": 42,
            "subcategory_name": "Ключи"}])
        self.assertEqual(engine.raise_due_categories(now=1000), ["Steam"])
        calls = account.my_sub_calls
        self.assertEqual(calls, 0)  # поднятие вообще не сканирует trade
        # Повторная проверка не дёргает trade-страницы: кэш.
        self.assertEqual(engine.raise_due_categories(now=1001), [])
        self.assertEqual(account.my_sub_calls, calls)
        # 429 -> глобальный бэкофф.
        account.raise_error = RuntimeError("429 Too Many Requests")
        engine._next_raise.clear()
        self.assertEqual(engine.raise_due_categories(now=2000), [])
        self.assertGreater(engine._raise_backoff_until, 2000)
        raised_before = len(account.raise_calls)
        self.assertEqual(engine.raise_due_categories(now=2100), [])
        self.assertEqual(len(account.raise_calls), raised_before)
        # Выключенная категория не поднимается.
        self.config.section("raise")["disabled_category_ids"] = [10]
        engine._raise_backoff_until = 0
        account.raise_error = None
        self.assertEqual(engine.raise_due_categories(now=100000), [])

    def test_lots_balance_refund(self):
        account = FakeAccount()
        fields = SimpleNamespace(id=5, active=True, price=100, amount=3,
                                 renew_fields=lambda: fields)
        account.lot_fields_map[5] = fields
        engine = self.engine(account)
        engine.set_lot_active(5, False)
        engine.set_lot_price(5, 150)
        engine.set_lot_amount(5, 7)
        self.assertEqual((fields.active, fields.price, fields.amount),
                         (False, 150, 7))
        self.assertIn("1500 ₽", engine.balance_text())
        self.assertIn("в сделках 300 ₽", engine.balance_text())
        self.assertEqual(engine.upload_image(b"img", "chat"), 4242)
        engine.refund("ABC")
        self.assertEqual(account.refunds, ["ABC"])

    def test_review_per_star_and_order_confirm_once(self):
        account = FakeAccount()
        handler = EventHandler(self.config, self.base, self.state, self.notifier)
        handler.account = account
        self.config.section("modules")["review_reply"] = True
        self.config.data["review_reply"] = {
            "5": {"enabled": True, "text": "Спасибо, $username!"}}
        review = SimpleNamespace(id=1, order_id="ORD1", buyer_username="buyer",
                                 rating=5, text="отлично")
        handler.on_review(review)
        handler.on_review(review)  # дубль не отвечает второй раз
        self.assertEqual(account.reviews, [("ORD1", "Спасибо, buyer!")])

        self.config.section("modules")["order_confirm_reply"] = True
        self.config.set_template("thank_you", "Спасибо за заказ $order_id")
        order = SimpleNamespace(
            id="ORD2", chat_id="chat9", buyer_username="buyer", buyer_id=1,
            price=10, currency="₽", title="Steam",
            status=SimpleNamespace(name="CLOSED"))
        handler.on_order_status(order)
        handler.on_order_status(order)
        self.assertEqual(len(account.sent), 1)

    def test_feedback_system_message(self):
        account = FakeAccount()
        order = SimpleNamespace(
            buyer_username="buyer",
            review=SimpleNamespace(stars=5, text="супер", order_id="",
                                   author="", author_id=555))
        account.get_order = lambda order_id: order
        handler = EventHandler(self.config, self.base, self.state, self.notifier)
        handler.account = account
        self.config.section("modules")["review_reply"] = True
        self.config.data["review_reply"] = {
            "5": {"enabled": True, "text": "Спасибо за отзыв!"}}
        message = SimpleNamespace(
            author_id=0, author="", chat_id="chat1",
            text="Покупатель buyer оставил отзыв к заказу #ORD777",
            type=SimpleNamespace(name="NEW_FEEDBACK"), by_bot=False,
            initiator_username="buyer", initiator_id=555, id=99)
        handler.on_new_message(message)
        self.assertEqual(account.reviews, [("ORD777", "Спасибо за отзыв!")])

    def test_watermark_photo_sleep_and_blacklist(self):
        account = FakeAccount()
        handler = EventHandler(self.config, self.base, self.state, self.notifier)
        handler.account = account
        self.config.data["watermark"] = "🪐"
        handler.send_to_buyer("chat", "Привет $photo=123 $sleep=0 конец")
        self.assertTrue(account.sent[0][1].startswith("🪐 Привет"))
        self.assertEqual(account.images, [("chat", 123)])
        self.config.blacklist_add("bad")
        self.assertTrue(handler.blacklist_blocks("bad", None, "delivery"))
        self.config.section("blacklist")["block_delivery"] = False
        self.assertFalse(handler.blacklist_blocks("bad", None, "delivery"))

    def test_command_notification(self):
        self.config.set_module("greeting", False)
        account = FakeAccount()
        handler = EventHandler(self.config, self.base, self.state, self.notifier)
        handler.account = account
        self.config.section("auto_response")["rules"] = [{
            "trigger": "цена", "response": "100 ₽", "notify": True,
            "notification_text": "Команда от $username: $message_text"}]
        message = SimpleNamespace(
            author_id=555, author="buyer", chat_id="chat1", text="цена",
            type=SimpleNamespace(name="NON_SYSTEM"), by_bot=False)
        handler.on_new_message(message)
        kinds = [kind for _t, _c, kind, _o in self.notifications]
        self.assertIn("command", kinds)


class FakeBot:
    def __init__(self):
        self.sent = []
        self.documents = []
        self.files = {}

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=len(self.sent))

    def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))

    def send_document(self, chat_id, document, caption=None, visible_file_name=None):
        self.documents.append((chat_id, visible_file_name, document, caption))

    def get_file(self, file_id):
        return SimpleNamespace(file_path=file_id)

    def download_file(self, file_path):
        return self.files[file_path]


class TestPanelV120(Base):
    def panel(self):
        engine = FunPayEngine(self.config, self.base, self.state, self.notifier)
        engine._sleep = lambda seconds: None
        plugins = PluginManager(
            self.base / "plugins",
            PluginContext(config=self.config, notify_telegram=lambda text: None))
        panel = TelegramPanel(self.config, self.base, self.state, engine,
                              plugins)
        panel.bot = FakeBot()
        return panel

    def message(self, text, user_id=111, chat_id=111):
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=chat_id),
            from_user=SimpleNamespace(id=user_id), reply_to_message=None)

    def callbacks(self, panel):
        result = []
        for _chat, _text, markup in panel.bot.sent:
            if markup is None:
                continue
            for row in markup.keyboard or []:
                for button in row:
                    if button.callback_data:
                        result.append(button.callback_data)
        return result

    def test_all_screens_callback_limit(self):
        panel = self.panel()
        panel.show_main_menu(111)
        for screen in (panel._show_delivery, panel._show_answers,
                       panel._show_templates, panel._show_users,
                       panel._show_blacklist, panel._show_settings,
                       panel._show_plugins, panel._show_system,
                       panel._show_raise, panel._show_notify,
                       panel._show_funpay, panel._show_stats):
            screen(111)
        for data in self.callbacks(panel):
            self.assertLessEqual(len(data.encode("utf-8")), 64, data)

    def test_users_blacklist_template_flows(self):
        panel = self.panel()
        panel._callback_users("usr:add", 111, 1, 111)
        panel._handle_pending(self.message("222"), panel._pending[111])
        self.assertIn(222, self.config.admin_ids)
        panel._callback_blacklist("blk:add", 111, 1, 111)
        panel._handle_pending(self.message("BadBuyer"), panel._pending[111])
        self.assertTrue(self.config.is_blacklisted("badbuyer", None))
        panel._callback_templates("tpl:set:greeting", 111, 1, 111)
        panel._handle_pending(self.message("Привет, $username!"),
                              panel._pending[111])
        self.assertEqual(self.config.template("greeting"), "Привет, $username!")

    def test_documents_goods_plugin_config(self):
        panel = self.panel()
        self.config.section("delivery")["rules"] = [{
            "name": "Steam", "goods_file": "goods/steam.txt",
            "template": "$goods"}]
        panel.bot.files["f1"] = b"KEY-1\nKEY-2\n"
        panel._pending[111] = {"action": "goods_file", "data": {"rule_index": 0}}
        doc = SimpleNamespace(
            document=SimpleNamespace(file_id="f1", file_name="goods.txt"),
            chat=SimpleNamespace(id=111), from_user=SimpleNamespace(id=111))
        panel._handle_document(doc)
        self.assertEqual(GoodsStock(self.base / "goods" / "steam.txt").count(), 2)

        panel.bot.files["f2"] = b"def on_start(ctx):\n    pass\n"
        panel._pending[111] = {"action": "plugin_install", "data": {}}
        doc.document = SimpleNamespace(file_id="f2", file_name="demo.py")
        panel._handle_document(doc)
        self.assertTrue((self.base / "plugins" / "demo.py").exists())

        panel._callback_settings("set:export", 111, 1, 111)
        self.assertTrue(panel.bot.documents)
        payload = panel.bot.documents[-1][2]
        self.assertNotIn(b"a" * 32, payload)  # golden_key замаскирован

    def test_logs_redacted(self):
        log = self.base / "logs" / "spacefunpay.log"
        log.write_text("golden_key=" + "a" * 32 + " token 123:secret-token\n",
                       encoding="utf-8")
        text = tail_log(self.base, secrets=["a" * 32, "123:secret-token"])
        self.assertNotIn("a" * 32, text)
        self.assertNotIn("secret-token", text)
        self.assertIn("***", redact("proxy http://user:pass@host:8080"))


if __name__ == "__main__":
    unittest.main()
