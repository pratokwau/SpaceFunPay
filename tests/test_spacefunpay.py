"""Тесты SpaceFunPay на фейковом аккаунте FunPay.

Фейки повторяют сигнатуры/атрибуты FunPayAPI (Account.send_message,
get_order, get_lot_fields/save_lot, raise_lots, события Runner'а:
NewOrderEvent.order, NewMessageEvent.message, OrderShortcut/Message поля),
поэтому цепочки «заказ → выдача → сообщение → уведомление» проверяются
целиком, без живого golden_key.

Запуск: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import enum
import json
import sys
import tempfile
import types as pytypes
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Заглушка telebot: панель тестируем без установленной библиотеки.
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

from spacefunpay import templates  # noqa: E402
from spacefunpay.autoresponse import AutoResponseRule, build_reply  # noqa: E402
from spacefunpay.config import Config  # noqa: E402
from spacefunpay.delivery import DeliveryRule, DeliveryService  # noqa: E402
from spacefunpay.engine import EventHandler, FunPayEngine  # noqa: E402
from spacefunpay.plugins import PluginContext, PluginManager  # noqa: E402
from spacefunpay.setup_wizard import validate_admin_id, validate_token, write_telegram_credentials  # noqa: E402
from spacefunpay.storage import GoodsStock, StateStore  # noqa: E402
from spacefunpay.telegram_bot import TelegramPanel  # noqa: E402


class OrderStatuses(enum.Enum):
    PAID = 0
    CLOSED = 1
    REFUNDED = 2


class MessageTypes(enum.Enum):
    NON_SYSTEM = 0
    ORDER_PURCHASED = 1


# Имена классов важны: движок различает события по имени, как в FunPayAPI.
class NewOrderEvent:
    def __init__(self, order):
        self.order = order


class OrderStatusChangedEvent:
    def __init__(self, order):
        self.order = order


class NewMessageEvent:
    def __init__(self, message):
        self.message = message


def make_order(**overrides):
    data = dict(
        id="ABC123",
        description="Steam ключ | Моментальная выдача",
        title="Steam ключ | Моментальная выдача",
        price=199.0,
        sum=199.0,
        currency="₽",
        amount=1,
        buyer_username="buyer_one",
        buyer_id=555,
        chat_id="users-555-777",
        status=OrderStatuses.PAID,
        subcategory=SimpleNamespace(id=42, name="Ключи Steam"),
        subcategory_name="Ключи Steam",
    )
    data.update(overrides)
    return SimpleNamespace(**data)


def make_message(**overrides):
    data = dict(
        id=1001,
        text="привет",
        chat_id="users-555-777",
        chat_name="buyer_one",
        author="buyer_one",
        author_id=555,
        type=MessageTypes.NON_SYSTEM,
        by_bot=False,
    )
    data.update(overrides)
    return SimpleNamespace(**data)


class FakeLotFields:
    def __init__(self, lot_id, active=True):
        self.lot_id = lot_id
        self.active = active

    def renew_fields(self):
        return self


class FakeAccount:
    """Фейк FunPayAPI.Account с теми же методами, что дёргает движок."""

    def __init__(self, order=None):
        self.id = 777
        self.username = "seller_max"
        self.sent = []          # (chat_id, text)
        self._order = order
        self.lot_fields = {}
        self.saved_lots = []
        self.raise_calls = []
        self.categories = []
        self.my_lots_by_sub = {}
        self.raise_wait = 14400
        self.raise_error = None
        self.fail_send = False

    def send_message(self, chat_id, text=None, **kwargs):
        if self.fail_send:
            raise RuntimeError("flood")
        self.sent.append((chat_id, text))
        return SimpleNamespace(id=len(self.sent), text=text, chat_id=chat_id)

    def get_order(self, order_id):
        return self._order

    def get_lot_fields(self, lot_id):
        return self.lot_fields.setdefault(lot_id, FakeLotFields(lot_id))

    def save_lot(self, fields):
        self.saved_lots.append((fields.lot_id, fields.active))

    def raise_lots(self, category_id, subcategories=None, exclude=None):
        self.raise_calls.append(category_id)
        if self.raise_error is not None:
            raise self.raise_error
        return self.raise_wait

    def get_my_subcategory_lots(self, subcategory_id):
        return self.my_lots_by_sub.get(subcategory_id, [])


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "goods").mkdir()
        (self.base / "configs").mkdir()
        self.config = Config.load(self.base / "configs" / "config.json")
        self.state = StateStore(self.base / "storage" / "state.json")
        self.notifications = []

    def tearDown(self):
        self.tmp.cleanup()

    def notifier(self, text, funpay_chat_id=None, kind=None):
        self.notifications.append((text, funpay_chat_id, kind))

    def add_delivery_rule(self, goods=("KEY-1", "KEY-2", "KEY-3"), **rule_kwargs):
        stock = GoodsStock(self.base / "goods" / "steam.txt")
        stock.add(list(goods))
        rule = {
            "name": "Ключи Steam",
            "subcategory_id": 42,
            "description_contains": "Steam",
            "goods_file": "goods/steam.txt",
            "template": "Привет, $username! Заказ #$order_id, товар:\n$goods",
            "enabled": True,
        }
        rule.update(rule_kwargs)
        self.config.section("delivery")["rules"] = [rule]
        self.config.save()
        return stock


class TestConfig(BaseCase):
    def test_defaults_and_problems(self):
        self.assertTrue(self.config.module_enabled("auto_delivery"))
        self.assertIn("не задан funpay.golden_key", self.config.problems())
        self.assertFalse(self.config.is_ready)

    def test_save_load_roundtrip_and_proxy(self):
        self.config.section("funpay")["golden_key"] = "secret-key"
        self.config.section("funpay")["proxy"] = "http://127.0.0.1:8080"
        self.config.section("telegram").update(
            {"token": "123:abc", "admin_ids": [111]})
        self.config.save()
        loaded = Config.load(self.config.path)
        self.assertEqual(loaded.golden_key, "secret-key")
        self.assertEqual(loaded.proxy, {"http": "http://127.0.0.1:8080",
                                        "https": "http://127.0.0.1:8080"})
        self.assertEqual(loaded.notification_chat_ids, [111])  # фолбэк на админов
        mode = oct(self.config.path.stat().st_mode)[-3:]
        self.assertEqual(mode, "600")

    def test_partial_config_merges_defaults(self):
        self.config.path.write_text(json.dumps(
            {"telegram": {"token": "1:x", "admin_ids": [5]}}), encoding="utf-8")
        loaded = Config.load(self.config.path)
        self.assertTrue(loaded.module_enabled("auto_raise"))
        self.assertEqual(loaded.admin_ids, [5])


class TestTemplates(unittest.TestCase):
    def test_render_variables(self):
        text = templates.render(
            "$username купил $lot_name за $price, заказ #$order_id, товар: $goods",
            {"username": "bob", "lot_name": "Ключ", "price": 100,
             "order_id": "X1", "goods": "KEY"})
        self.assertEqual(text, "bob купил Ключ за 100, заказ #X1, товар: KEY")

    def test_unknown_variable_stays_and_dollar_escape(self):
        self.assertEqual(templates.render("$unknown $$ $username", {"username": "a"}),
                         "$unknown $ a")

    def test_variables_in(self):
        self.assertEqual(templates.variables_in("$a $b $a $$"), ["a", "b"])


class TestStock(BaseCase):
    def test_take_add_put_back(self):
        stock = GoodsStock(self.base / "goods" / "a.txt")
        self.assertEqual(stock.add(["K1", " K2 ", "", "K3"]), 3)
        self.assertEqual(stock.count(), 3)
        self.assertEqual(stock.take(2), ["K1", "K2"])
        self.assertEqual(stock.count(), 1)
        # Не хватает — склад не трогаем, частичной выдачи нет.
        self.assertEqual(stock.take(5), [])
        self.assertEqual(stock.count(), 1)
        stock.put_back(["K1"])
        self.assertEqual(stock.peek(2), ["K1", "K3"])


class TestAutoResponse(unittest.TestCase):
    def test_exact_and_contains_case_insensitive(self):
        rules = [
            AutoResponseRule("привет", "Здравствуйте, $username!", "exact"),
            AutoResponseRule("когда выдача", "Сразу после оплаты", "contains"),
            AutoResponseRule("выключено", "нет", "exact", enabled=False),
        ]
        self.assertEqual(build_reply(rules, "  Привет ", {"username": "bob"}),
                         "Здравствуйте, bob!")
        self.assertEqual(build_reply(rules, "а когда выдача будет?"),
                         "Сразу после оплаты")
        self.assertIsNone(build_reply(rules, "выключено"))
        self.assertIsNone(build_reply(rules, "что-то другое"))


class TestDelivery(BaseCase):
    def service(self, rules):
        return DeliveryService(rules, self.base, self.state,
                               out_of_stock_template="Нет товара, $username")

    def test_rule_matching(self):
        rule = DeliveryRule(name="r", goods_file="goods/steam.txt",
                            subcategory_id=42, description_contains="steam")
        self.assertTrue(rule.matches(make_order()))
        self.assertFalse(rule.matches(make_order(
            subcategory=SimpleNamespace(id=9, name="Другое"))))
        self.assertFalse(rule.matches(make_order(description="Origin ключ",
                                                 title="Origin ключ")))

    def test_deliver_amount_and_idempotency(self):
        stock = self.add_delivery_rule()
        rules = [DeliveryRule.from_dict(r)
                 for r in self.config.section("delivery")["rules"]]
        sent = []
        result = self.service(rules).deliver(
            make_order(amount=2), lambda chat, text: sent.append((chat, text)),
            seller="seller_max")
        self.assertEqual(result.status, "delivered")
        self.assertEqual(result.goods, ["KEY-1", "KEY-2"])
        self.assertIn("KEY-1\nKEY-2", sent[0][1])
        self.assertEqual(stock.count(), 1)
        again = self.service(rules).deliver(
            make_order(amount=2), lambda chat, text: sent.append((chat, text)))
        self.assertEqual(again.status, "already_delivered")
        self.assertEqual(stock.count(), 1)

    def test_out_of_stock_and_send_failure(self):
        stock = self.add_delivery_rule(goods=("ONLY-1",))
        rules = [DeliveryRule.from_dict(r)
                 for r in self.config.section("delivery")["rules"]]
        sent = []
        result = self.service(rules).deliver(
            make_order(amount=2), lambda chat, text: sent.append(text))
        self.assertEqual(result.status, "out_of_stock")
        self.assertEqual(stock.count(), 1)
        self.assertIn("Нет товара", sent[0])

        def boom(chat, text):
            raise RuntimeError("flood")

        result = self.service(rules).deliver(make_order(id="ZZ9"), boom)
        self.assertEqual(result.status, "send_failed")
        self.assertEqual(stock.count(), 1)  # товар вернулся на склад


class TestEngineChains(BaseCase):
    def handler(self, account, plugins=None):
        handler = EventHandler(self.config, self.base, self.state,
                               self.notifier, plugins)
        handler.account = account
        return handler

    def test_new_order_full_chain(self):
        """Заказ → автовыдача → сообщение покупателю → уведомления в TG."""
        stock = self.add_delivery_rule(goods=("KEY-1",))
        self.config.section("delivery")["rules"][0]["lot_id"] = 9001
        order = make_order()
        account = FakeAccount(order=order)
        self.handler(account).handle(NewOrderEvent(order))

        self.assertEqual(len(account.sent), 1)
        self.assertEqual(account.sent[0][0], "users-555-777")
        self.assertIn("KEY-1", account.sent[0][1])
        self.assertEqual(stock.count(), 0)
        kinds = [kind for _t, _c, kind in self.notifications]
        self.assertIn("new_order", kinds)
        self.assertIn("delivery", kinds)
        # Склад опустел → лот деактивирован.
        self.assertEqual(account.saved_lots, [(9001, False)])
        self.assertTrue(self.state.is_delivered("ABC123"))

    def test_restore_lot_when_stock_remains(self):
        self.add_delivery_rule(goods=("K1", "K2"))
        self.config.section("delivery")["rules"][0]["lot_id"] = 9002
        order = make_order()
        account = FakeAccount(order=order)
        account.lot_fields[9002] = FakeLotFields(9002, active=False)
        self.handler(account).handle(NewOrderEvent(order))
        self.assertEqual(account.saved_lots, [(9002, True)])

    def test_unpaid_order_not_delivered(self):
        self.add_delivery_rule()
        order = make_order(status=OrderStatuses.REFUNDED)
        account = FakeAccount(order=order)
        self.handler(account).handle(NewOrderEvent(order))
        self.assertEqual(account.sent, [])

    def test_message_autoresponse_and_notification(self):
        self.config.set_module("greeting", False)
        self.config.section("auto_response")["rules"] = [
            {"trigger": "привет", "mode": "exact",
             "response": "Здравствуйте, $username!", "enabled": True}]
        account = FakeAccount()
        self.handler(account).handle(NewMessageEvent(make_message()))
        self.assertEqual(account.sent,
                         [("users-555-777", "Здравствуйте, buyer_one!")])
        self.assertEqual(self.notifications[-1][1], "users-555-777")
        self.assertEqual(self.notifications[-1][2], "new_message")

    def test_own_and_system_messages_ignored(self):
        account = FakeAccount()
        handler = self.handler(account)
        handler.handle(NewMessageEvent(make_message(author_id=777)))
        handler.handle(NewMessageEvent(make_message(
            author_id=0, type=MessageTypes.ORDER_PURCHASED,
            text="Покупатель оплатил заказ")))
        self.assertEqual(account.sent, [])
        self.assertEqual(self.notifications, [])

    def test_greeting_only_once(self):
        self.config.set_module("greeting", True)
        account = FakeAccount()
        handler = self.handler(account)
        handler.handle(NewMessageEvent(make_message(text="здравствуйте")))
        handler.handle(NewMessageEvent(make_message(id=1002, text="ещё вопрос")))
        greetings = [text for _chat, text in account.sent if "Чем могу помочь" in text]
        self.assertEqual(len(greetings), 1)

    def test_order_status_notification(self):
        account = FakeAccount()
        self.handler(account).handle(
            OrderStatusChangedEvent(make_order(status=OrderStatuses.CLOSED)))
        self.assertIn("закрыт", self.notifications[-1][0])


class TestRaise(BaseCase):
    def engine_with_account(self, account):
        engine = FunPayEngine(self.config, self.base, self.state, self.notifier)
        engine.account = account
        engine.handler.account = account
        return engine

    def category(self, cat_id=10, name="Steam", sub_id=42):
        sub = SimpleNamespace(id=sub_id, name="Ключи",
                              type=SimpleNamespace(name="COMMON"))
        return SimpleNamespace(id=cat_id, name=name,
                               get_subcategories=lambda: [sub])

    def test_raise_due_and_cooldown(self):
        account = FakeAccount()
        account.categories = [self.category()]
        account.my_lots_by_sub = {42: [SimpleNamespace(id=1)]}
        engine = self.engine_with_account(account)
        engine.lots_cache.upsert_lots([{
            "id": 1, "title": "Лот", "active": True, "category_id": 10,
            "category_name": "Steam", "subcategory_id": 42,
            "subcategory_name": "Ключи"}])
        self.assertEqual(engine.raise_due_categories(now=1000.0), ["Steam"])
        self.assertEqual(account.raise_calls, [10])
        # Сразу повторно не поднимаем: FunPay дал wait.
        self.assertEqual(engine.raise_due_categories(now=1001.0), [])
        self.assertEqual(account.raise_calls, [10])
        self.assertIn("Лоты подняты", self.notifications[-1][0])

    def test_raise_error_wait_time_respected(self):
        account = FakeAccount()
        account.categories = [self.category()]
        account.my_lots_by_sub = {42: [SimpleNamespace(id=1)]}
        error = RuntimeError("Подождите")
        error.wait_time = 7200
        account.raise_error = error
        engine = self.engine_with_account(account)
        engine.lots_cache.upsert_lots([{
            "id": 1, "title": "Лот", "active": True, "category_id": 10,
            "category_name": "Steam", "subcategory_id": 42,
            "subcategory_name": "Ключи"}])

        self.assertEqual(engine.raise_due_categories(now=0.0), [])
        self.assertEqual(engine.raise_due_categories(now=100.0), [])
        self.assertEqual(account.raise_calls, [10])

    def test_category_without_my_lots_skipped(self):
        account = FakeAccount()
        account.categories = [self.category()]
        account.my_lots_by_sub = {42: []}
        engine = self.engine_with_account(account)
        self.assertEqual(engine.raise_due_categories(now=0.0), [])
        self.assertEqual(account.raise_calls, [])


class TestPlugins(BaseCase):
    def test_loader_and_hooks_and_broken_plugin(self):
        plugins_dir = self.base / "plugins"
        plugins_dir.mkdir()
        (plugins_dir / "good.py").write_text(
            "def on_new_order(ctx, order):\n"
            "    ctx.notify_telegram(f'plugin:{order.id}')\n",
            encoding="utf-8")
        (plugins_dir / "broken.py").write_text(
            "def on_new_order(ctx, order):\n    raise RuntimeError('boom')\n",
            encoding="utf-8")
        (plugins_dir / "_disabled.py").write_text(
            "def on_new_order(ctx, order):\n    ctx.notify_telegram('no')\n",
            encoding="utf-8")
        manager = PluginManager(
            plugins_dir,
            PluginContext(config=self.config, notify_telegram=self.notifier))
        self.assertEqual(sorted(manager.load()), ["broken", "good"])
        manager.emit("on_new_order", make_order())  # не должно падать
        self.assertEqual([t for t, _c, _k in self.notifications], ["plugin:ABC123"])


class TestSetupWizard(BaseCase):
    def test_validation(self):
        self.assertTrue(validate_token("123456789:AAEabcdefghijklmnopqrstuvwxyz0123"))
        self.assertFalse(validate_token("not-a-token"))
        self.assertEqual(validate_admin_id("12345"), 12345)
        self.assertIsNone(validate_admin_id("-5"))
        self.assertIsNone(validate_admin_id("abc"))

    def test_write_preserves_existing_settings(self):
        self.config.section("funpay")["golden_key"] = "keep-me"
        self.config.save()
        write_telegram_credentials(self.config.path,
                                   "123456789:AAEabcdefghijklmnopqrstuvwxyz0123", 42)
        loaded = Config.load(self.config.path)
        self.assertEqual(loaded.golden_key, "keep-me")
        self.assertEqual(loaded.admin_ids, [42])


class FakeBot:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=len(self.sent))

    def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))


class TestTelegramPanel(BaseCase):
    def panel(self):
        engine = FunPayEngine(self.config, self.base, self.state, self.notifier)
        panel = TelegramPanel(self.config, self.base, self.state, engine)
        panel.bot = FakeBot()
        return panel

    def message(self, text, user_id=111, chat_id=111):
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=chat_id),
            from_user=SimpleNamespace(id=user_id), reply_to_message=None)

    def test_status_and_admin_check(self):
        self.config.section("telegram")["admin_ids"] = [111]
        panel = self.panel()
        self.assertTrue(panel._is_admin(111))
        self.assertFalse(panel._is_admin(222))
        self.assertIn("SpaceFunPay", panel.status_text())

    def test_notify_adds_reply_button_and_mapping(self):
        self.config.section("telegram").update(
            {"admin_ids": [111], "notification_chat_ids": [111]})
        panel = self.panel()
        panel.notify("💬 привет", funpay_chat_id="users-1-2", kind="new_message")
        _chat, _text, markup = panel.bot.sent[-1]
        button = markup.keyboard[0][0]
        self.assertTrue(button.callback_data.startswith("reply:"))
        token = button.callback_data.split(":", 1)[1]
        self.assertEqual(panel._reply_tokens[token], "users-1-2")

    def test_pending_add_goods_flow(self):
        self.add_delivery_rule(goods=())
        panel = self.panel()
        panel._pending[111] = {"action": "add_goods", "data": {"rule_index": 0}}
        panel._handle_pending(self.message("NEW-1\nNEW-2"),
                              panel._pending[111])
        stock = GoodsStock(self.base / "goods" / "steam.txt")
        self.assertEqual(stock.count(), 2)
        self.assertNotIn(111, panel._pending)

    def test_pending_manual_rule_then_goods(self):
        panel = self.panel()
        panel._pending[111] = {"action": "manual_rule_name", "data": {}}
        panel._handle_pending(self.message("Ключи Origin"), panel._pending[111])
        panel._handle_pending(self.message("Origin"), panel._pending[111])
        rules = panel._delivery_rules()
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].description_contains, "Origin")
        self.assertEqual(panel._pending[111]["action"], "add_goods")

    def test_pending_autoresponse_flow(self):
        panel = self.panel()
        panel._pending[111] = {"action": "ans_trigger", "data": {}}
        panel._handle_pending(self.message("цена"), panel._pending[111])
        # Выбор режима кнопкой:
        call = SimpleNamespace(
            data="ans:mode:contains", id="1",
            message=SimpleNamespace(chat=SimpleNamespace(id=111), message_id=1),
            from_user=SimpleNamespace(id=111))
        panel._handle_callback(call)
        panel._handle_pending(self.message("Цена указана в лоте"),
                              panel._pending[111])
        rules = panel._answer_rules()
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].mode, "contains")
        self.assertEqual(build_reply(rules, "какая цена?"), "Цена указана в лоте")

    def test_module_toggle_callback(self):
        panel = self.panel()
        self.assertTrue(self.config.module_enabled("auto_raise"))
        call = SimpleNamespace(
            data="mod:auto_raise", id="1",
            message=SimpleNamespace(chat=SimpleNamespace(id=111), message_id=1),
            from_user=SimpleNamespace(id=111))
        panel._handle_callback(call)
        self.assertFalse(Config.load(self.config.path).module_enabled("auto_raise"))


if __name__ == "__main__":
    unittest.main()
