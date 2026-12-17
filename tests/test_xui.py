import os
import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from aiohttp import web
from aiogram.types import ReplyKeyboardRemove

from database import db
from services.xui import XUIClient, XUIConfig, XUIConfigError, XUIError, reality_link
from services.vpn import VPNService

PUBLIC_KEYS = {1: "A" * 43, 2: "B" * 43, 3: "C" * 43}


class MockPanel:
    def __init__(self, modern):
        self.modern = modern
        self.clients = {}
        self.add_count = 0
        self.fail_add_after_commit = False
        self.fail_disable = False
        self.events = []
        self.runner = None

    def inbound(self, inbound_id):
        return {
            "id": inbound_id, "protocol": "vless", "enable": True, "port": 440 + inbound_id,
            "settings": json.dumps({"clients": [
                row for target, row in self.clients.values() if target == inbound_id
            ]}),
            "streamSettings": json.dumps({
                "network": "tcp", "security": "reality",
                "realitySettings": {
                    "privateKey": "DO_NOT_LEAK_PRIVATE_KEY",
                    "serverNames": [f"example{inbound_id}.com"], "shortIds": ["12ab"],
                    "settings": {"publicKey": PUBLIC_KEYS[inbound_id], "fingerprint": "chrome", "spiderX": "/"},
                },
            }),
        }

    @staticmethod
    def ok(obj=None):
        return web.json_response({"success": True, "obj": obj})

    async def route(self, request):
        path = request.path.removeprefix("/private")
        if path == "/login":
            result = self.ok()
            result.set_cookie("session", "test-session")
            return result
        if self.modern:
            if request.headers.get("Authorization") != "Bearer dummy-token":
                return web.Response(status=401)
        elif request.cookies.get("session") != "test-session":
            return web.Response(status=401)
        if path.startswith("/panel/api/inbounds/get/"):
            return self.ok(self.inbound(int(path.rsplit("/", 1)[1])))
        if path == "/panel/api/clients/list":
            return self.ok([
                {**row, "id": index, "uuid": row["id"], "inboundIds": [target]}
                for index, (target, row) in enumerate(self.clients.values(), 1)
            ])
        if path.startswith("/panel/api/clients/traffic/") or path.startswith("/panel/api/inbounds/getClientTraffics/"):
            return self.ok({"up": 1024, "down": 2048})
        if path.endswith("/addClient") or path.endswith("/clients/add"):
            body = await request.json()
            if self.modern:
                row, target = body["client"], body["inboundIds"][0]
            else:
                row, target = json.loads(body["settings"])["clients"][0], body["id"]
            self.add_count += 1
            self.clients[row["email"]] = (target, row)
            self.events.append(("add", target))
            if self.fail_add_after_commit:
                self.fail_add_after_commit = False
                return web.Response(status=503)
            return self.ok()
        if "/updateClient/" in path or "/clients/update/" in path:
            body = await request.json()
            if self.modern:
                email = path.rsplit("/", 1)[1]
                target, existing = self.clients[email]
                row = {**existing, **body}
            else:
                row, target = json.loads(body["settings"])["clients"][0], body["id"]
                email = row["email"]
            if row["enable"] is False and self.fail_disable:
                return web.Response(status=503)
            self.clients[email] = (target, row)
            self.events.append(("update" if row["enable"] else "disable", target))
            return self.ok()
        return web.Response(status=404)

    async def start(self):
        app = web.Application()
        app.router.add_route("*", "/private/{tail:.*}", self.route)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/private"

    async def close(self):
        await self.runner.cleanup()


class XUITest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        old_dir, old_path, old_clock = db.DATA_DIR, db.DB_PATH, db.get_current_time
        self.addCleanup(setattr, db, "DATA_DIR", old_dir)
        self.addCleanup(setattr, db, "DB_PATH", old_path)
        self.addCleanup(setattr, db, "get_current_time", old_clock)
        db.DATA_DIR = Path(temp.name)
        db.DB_PATH = db.DATA_DIR / "test.db"
        self.now = datetime(2026, 12, 17, tzinfo=timezone.utc)
        db.get_current_time = lambda: self.now.isoformat()
        await db.init_db()
        await db.init_db()
        await db.register_user(123, None, "Test")
        async with db.db_connection() as conn:
            await conn.execute("UPDATE users SET balance=1000000 WHERE telegram_id=123")
            await conn.commit()

    async def service(self, modern=True):
        panel = MockPanel(modern)
        url = await panel.start()
        self.addAsyncCleanup(panel.close)
        config = XUIConfig(
            url, "vpn.example.com", {"START": 1, "STANDARD": 2, "PREMIUM": 3},
            "modern" if modern else "legacy", token="dummy-token", username="test", password="test",
        )
        service = VPNService(XUIClient(config))
        self.addAsyncCleanup(service.close)
        return service, panel

    async def test_modern_key_and_idempotent_retry(self):
        service, panel = await self.service()
        sub = await db.purchase_tariff(123, "START")
        panel.fail_add_after_commit = True
        with self.assertRaises(XUIError):
            await service.sync_user(123)
        self.assertEqual(await db.get_vpn_pending_users(service.client.config.inbounds), [123])
        link1, link2 = await asyncio.gather(service.sync_user(123), service.sync_user(123))
        self.assertEqual(link1, link2)
        self.assertEqual(panel.add_count, 1)
        link = urlsplit(link1)
        params = parse_qs(link.query)
        self.assertEqual(params["pbk"], [PUBLIC_KEYS[1]])
        self.assertEqual(params["security"], ["reality"])
        self.assertEqual(link.port, 441)
        self.assertNotIn("PRIVATE_KEY", link1)
        target, row = next(iter(panel.clients.values()))
        self.assertEqual(target, 1)
        self.assertEqual(row["expiryTime"], int(datetime.fromisoformat(sub["expires_at"]).timestamp()*1000))
        self.assertEqual(row["totalGB"], 10*1024**3)
        self.assertEqual(row["limitIp"], 1)
        self.assertEqual((await db.get_vpn_clients(123))[0]["traffic_used_bytes"], 3072)
        self.assertEqual(await db.get_vpn_pending_users(service.client.config.inbounds), [])

    async def test_modern_upgrade_disables_old_and_renew_reuses_uuid(self):
        service, panel = await self.service()
        await db.purchase_tariff(123, "START")
        first = await service.sync_user(123)
        self.now += timedelta(days=5)
        await db.purchase_tariff(123, "PREMIUM")
        panel.fail_disable = True
        with self.assertRaises(XUIError):
            await service.sync_user(123)
        self.assertEqual(panel.add_count, 1)
        panel.fail_disable = False
        paid = await service.sync_user(123)
        self.assertNotEqual(first, paid)
        self.assertEqual(panel.events[-2:], [("disable", 1), ("add", 3)])
        renewal = await db.purchase_tariff(123, "PREMIUM")
        self.assertEqual(await service.sync_user(123), paid)
        self.assertEqual(panel.add_count, 2)
        target, row = next((target,row) for target,row in panel.clients.values() if target == 3)
        self.assertEqual(row["expiryTime"],int(datetime.fromisoformat(renewal["expires_at"]).timestamp()*1000))
        self.assertEqual(row["limitIp"],5)
        self.assertEqual(row["totalGB"],0)
        self.assertEqual(await db.get_balance(123),700000)
        self.now += timedelta(days=70)
        self.assertIsNone(await service.sync_user(123))
        self.assertTrue(all(not row["enable"] for _,row in panel.clients.values()))

    async def test_legacy_cookie_and_client_payload(self):
        service, panel = await self.service(False)
        await db.purchase_tariff(123, "STANDARD")
        first = await service.sync_user(123)
        self.assertEqual(urlsplit(first).port,442)
        self.assertEqual(parse_qs(urlsplit(first).query)["pbk"], [PUBLIC_KEYS[2]])
        await db.purchase_tariff(123, "STANDARD")
        self.assertEqual(await service.sync_user(123), first)
        self.assertEqual(panel.add_count,1)
        self.assertEqual(next(iter(panel.clients.values()))[1]["limitIp"], 3)
        self.now += timedelta(days=61)
        await service.sync_user(123)
        self.assertFalse(next(iter(panel.clients.values()))[1]["enable"])

    async def test_configuration_rejects_bad_inbound_ids_and_insecure_remote(self):
        with self.assertRaises(XUIConfigError):
            XUIConfig("https://panel.example.com","vpn.example.com", {"START":1,"STANDARD":1,"PREMIUM":3},"modern",token="x").validate()
        with self.assertRaises(XUIConfigError):
            XUIConfig("http://panel.example.com","vpn.example.com", {"START":1,"STANDARD":2,"PREMIUM":3},"modern",token="x").validate()

    async def test_reality_link_never_falls_back_to_private_key(self):
        panel=MockPanel(True)
        inbound=panel.inbound(1)
        stream=json.loads(inbound["streamSettings"])
        stream["realitySettings"]["settings"].pop("publicKey")
        inbound["streamSettings"]=json.dumps(stream)
        with self.assertRaises(XUIError):
            reality_link(inbound,"test","vpn.example.com")

    async def test_telegram_key_and_keyboard_removed(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        service, panel = await self.service()
        with patch.object(bot, "vpn_service", service):
            message=SimpleNamespace(from_user=SimpleNamespace(id=123),answer=AsyncMock(),chat=SimpleNamespace(type="private",id=123))
            await bot.menu_handler(message)
            self.assertIsInstance(message.answer.await_args_list[0].kwargs["reply_markup"],ReplyKeyboardRemove)
            callback=SimpleNamespace(data="tariff:select:START",from_user=SimpleNamespace(id=123),
                answer=AsyncMock(),message=SimpleNamespace(chat=SimpleNamespace(type="private",id=123),edit_text=AsyncMock()))
            await bot.tariff_select_handler(callback)
            keyboard=callback.message.edit_text.await_args.kwargs["reply_markup"]
            callback.data=keyboard.inline_keyboard[0][0].callback_data
            await bot.tariff_purchase_handler(callback)
            text=callback.message.edit_text.await_args.args[0]
            self.assertIn("vless://",text)
            self.assertIn("Ключ готов",text)
            callback.message.chat.type="group"
            callback.message.edit_text.reset_mock()
            await bot.show_vpn_key(callback)
            callback.message.edit_text.assert_not_awaited()

    async def test_start_concurrent_expiry_and_paid_upgrade_dates(self):
        results = await asyncio.gather(
            db.purchase_tariff(123, "START"),
            db.purchase_tariff(123, "START"), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertEqual(sum(isinstance(r, db.StartAlreadyUsedError) for r in results), 1)
        self.now += timedelta(days=5)
        first = await db.purchase_tariff(123, "STANDARD")
        self.assertEqual(datetime.fromisoformat(first["expires_at"]), self.now + timedelta(days=30))
        extended = await db.purchase_tariff(123, "STANDARD")
        self.assertEqual(datetime.fromisoformat(extended["expires_at"]), self.now + timedelta(days=60))
        self.now += timedelta(days=60)
        self.assertIsNone(await db.get_active_subscription(123))
        with self.assertRaises(db.StartAlreadyUsedError):
            await db.purchase_tariff(123, "START")

    async def test_notices_deduplicate_and_expire(self):
        from services.notices import send_due_notices
        sender = SimpleNamespace(send_message=AsyncMock())
        await db.purchase_tariff(123, "START")
        self.assertEqual(await send_due_notices(sender, pause=0), 0)
        self.now += timedelta(days=27)
        self.assertEqual(await send_due_notices(sender, pause=0), 1)
        self.assertEqual(await send_due_notices(sender, pause=0), 0)
        self.now += timedelta(days=2)
        self.assertEqual(await send_due_notices(sender, pause=0), 1)
        self.assertEqual(await send_due_notices(sender, pause=0), 0)
        self.now += timedelta(days=1)
        self.assertEqual(await send_due_notices(sender, pause=0), 1)
        self.assertEqual(await send_due_notices(sender, pause=0), 0)
        self.assertEqual(sender.send_message.await_count, 3)
        self.assertIsNone(await db.get_active_subscription(123))

    async def test_notice_renewal_skips_old_expiry(self):
        from services.notices import send_due_notices
        sender = SimpleNamespace(send_message=AsyncMock())
        await db.purchase_tariff(123, "STANDARD")
        self.now += timedelta(days=27)
        old = (await db.get_due_subscription_notices())[0]
        self.assertEqual(await send_due_notices(sender, pause=0), 1)
        await db.purchase_tariff(123, "STANDARD")
        self.assertFalse(await db.notice_is_current(old))
        self.now += timedelta(days=3)
        self.assertEqual(await send_due_notices(sender, pause=0), 0)
        self.now += timedelta(days=27)
        self.assertEqual(await send_due_notices(sender, pause=0), 1)

    async def test_admin_only_owner_in_private_chat(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        await db.purchase_tariff(123, "START")
        stats = await db.get_admin_stats()
        self.assertEqual(stats["users"], 1)
        self.assertEqual(stats["active"], {"START": 1})
        message = SimpleNamespace(from_user=SimpleNamespace(id=123),
                                  answer=AsyncMock(), chat=SimpleNamespace(type="private",id=123))
        with patch.dict(os.environ, {"ADMIN_TELEGRAM_ID":"123"}):
            await bot.admin_handler(message)
            self.assertIn("Администрирование", message.answer.await_args.args[0])
            self.assertIn("START: 1", message.answer.await_args.args[0])
            message.from_user.id = 456
            message.chat.id = 456
            await bot.admin_handler(message)
            self.assertEqual(message.answer.await_args.args[0], "Команда недоступна.")
            message.answer.reset_mock()
            message.chat.type = "group"
            message.from_user.id = 123
            await bot.admin_handler(message)
            message.answer.assert_not_awaited()

    async def test_reality_link_rejects_whitespace_in_sni(self):
        inbound = MockPanel(True).inbound(1)
        stream = json.loads(inbound["streamSettings"])
        stream["realitySettings"]["serverNames"] = ["\twww.example.com"]
        inbound["streamSettings"] = json.dumps(stream)
        with self.assertRaises(XUIError):
            reality_link(inbound, "test", "vpn.example.com")

    async def test_admin_user_listing_and_sync_authorization(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        await db.register_user(456, "testuser", "<Test>")
        users, total = await db.get_admin_users(1, 1)
        self.assertEqual(total, 2)
        self.assertEqual(users[0]["telegram_id"], 456)
        service = SimpleNamespace(sync_user=AsyncMock(return_value="vless://DO_NOT_SHOW"))
        message = SimpleNamespace(text="/admin_user 456", from_user=SimpleNamespace(id=123),
                                  answer=AsyncMock(), chat=SimpleNamespace(type="private",id=123))
        with patch.dict(os.environ, {"ADMIN_TELEGRAM_ID":"123"}), patch.object(bot, "vpn_service", service):
            await bot.admin_user_handler(message)
            self.assertIn("&lt;Test&gt;", message.answer.await_args.args[0])
            self.assertNotIn("vless://", message.answer.await_args.args[0])
            message.text = "/admin_sync 456"
            await bot.admin_sync_handler(message)
            service.sync_user.assert_awaited_once_with(456)
            self.assertNotIn("vless://", message.answer.await_args.args[0])
            message.from_user.id = 456
            message.chat.id = 456
            await bot.admin_sync_handler(message)
            self.assertEqual(service.sync_user.await_count, 1)
            self.assertEqual(message.answer.await_args.args[0], "Команда недоступна.")

    async def test_test_credit_is_atomic_and_deduplicated(self):
        before = await db.get_balance(123)
        applied = await asyncio.gather(
            db.admin_credit_test_balance(123, 123, 30000, "123:100"),
            db.admin_credit_test_balance(123, 123, 30000, "123:100")
        )
        self.assertEqual(sorted(applied), [False, True])
        self.assertEqual(await db.get_balance(123), before + 30000)
        tx = await db.get_transactions(123)
        self.assertEqual(tx[0]["transaction_type"], "test_credit")
        async with db.db_connection() as conn:
            cur = await conn.execute("SELECT provider_payment_id FROM transactions WHERE transaction_type='test_credit'")
            self.assertIsNone((await cur.fetchone())[0])

    async def test_promocode_upgrade_extend_and_preserve_start(self):
        service, panel = await self.service()
        await db.purchase_tariff(123, "START")
        await service.sync_user(123)
        self.now += timedelta(days=5)
        await db.create_promo("WELCOME7", "STANDARD", 7, 2)
        old_balance = await db.get_balance(123)
        result = await db.redeem_promo(123, "welcome7")
        self.assertEqual(datetime.fromisoformat(result["expires_at"]), self.now + timedelta(days=7))
        self.assertEqual(await db.get_balance(123), old_balance)
        self.assertTrue(await db.has_used_start(123))
        await service.sync_user(123)
        self.assertEqual(panel.events[-2:], [("disable", 1), ("add", 2)])
        with self.assertRaises(ValueError):
            await db.redeem_promo(123, "WELCOME7")
        await db.create_promo("MORE3", "STANDARD", 3, 1)
        result = await db.redeem_promo(123, "MORE3")
        self.assertEqual(datetime.fromisoformat(result["expires_at"]), self.now + timedelta(days=10))
        await db.create_promo("WRONG3", "PREMIUM", 3, 1)
        with self.assertRaises(ValueError):
            await db.redeem_promo(123, "WRONG3")
        rows = await db.list_promos()
        self.assertEqual(next(row["used"] for row in rows if row["code"] == "WRONG3"), 0)

    async def test_promocode_limited_concurrent_and_disable(self):
        await db.register_user(456, "", "Test2")
        await db.create_promo("LIMIT1", "PREMIUM", 5, 1)
        results = await asyncio.gather(db.redeem_promo(123, "LIMIT1"), db.redeem_promo(456, "LIMIT1"), return_exceptions=True)
        self.assertEqual(sum(isinstance(x, dict) for x in results), 1)
        self.assertEqual(sum(isinstance(x, ValueError) for x in results), 1)
        await db.create_promo("OFFCODE", "STANDARD", 5, 1)
        self.assertTrue(await db.disable_promo("OFFCODE"))
        with self.assertRaises(ValueError):
            await db.redeem_promo(456, "OFFCODE")

    async def test_owner_credit_confirmation_and_flag(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        msg = SimpleNamespace(text="/admin_credit 123 300 CONFIRM",message_id=10,
                 from_user=SimpleNamespace(id=123),chat=SimpleNamespace(type="private",id=123),answer=AsyncMock())
        before = await db.get_balance(123)
        with patch.dict(os.environ, {"ADMIN_TELEGRAM_ID":"123","ADMIN_TEST_CREDIT_ENABLED":"false"}):
            await bot.admin_credit_handler(msg)
        self.assertEqual(await db.get_balance(123), before)
        with patch.dict(os.environ, {"ADMIN_TELEGRAM_ID":"123","ADMIN_TEST_CREDIT_ENABLED":"true"}):
            msg.from_user.id = 456
            msg.chat.id = 456
            await bot.admin_credit_handler(msg)
            self.assertEqual(await db.get_balance(123), before)
            msg.from_user.id = 123
            msg.chat.id = 123
            msg.text = "/admin_credit 123 300"
            await bot.admin_credit_handler(msg)
            self.assertEqual(await db.get_balance(123), before)
            msg.text = "/admin_credit 123 300 CONFIRM"
            await bot.admin_credit_handler(msg)
            self.assertEqual(await db.get_balance(123), before + 30000)

    async def test_referral_stable_token_first_registration_only(self):
        ref = await db.get_referral_summary(123)
        self.assertRegex(ref["token"], r"^[a-f0-9]{32}$")
        self.assertEqual(ref["token"], (await db.get_referral_summary(123))["token"])
        self.assertTrue(await db.register_user(456, "friend", "Friend", ref["token"]))
        self.assertEqual((await db.get_referral_summary(123))["invited"], 1)
        other = await db.get_referral_summary(456)
        self.assertFalse(await db.register_user(456, "friend", "Friend", ref["token"]))
        self.assertFalse(await db.register_user(123, "test", "Test", other["token"]))
        self.assertFalse(await db.register_user(123, "test", "Test", ref["token"]))
        await db.register_user(789, None, "Existing")
        await db.register_user(789, None, "Existing", ref["token"])
        self.assertEqual((await db.get_referral_summary(123))["invited"], 1)
        self.assertEqual((await db.get_referral_summary(456))["invited"], 0)

    async def test_referral_concurrent_registration_attributed_once(self):
        await db.register_user(456, None, "Other")
        a = (await db.get_referral_summary(123))["token"]
        b = (await db.get_referral_summary(456))["token"]
        results = await asyncio.gather(
            db.register_user(999, None, "New", a),
            db.register_user(999, None, "New", b),
        )
        self.assertEqual(sorted(results), [False, True])
        total = (await db.get_referral_summary(123))["invited"] + (await db.get_referral_summary(456))["invited"]
        self.assertEqual(total, 1)

    async def test_referral_no_reward_for_free_or_test_payment(self):
        ref = await db.get_referral_summary(123)
        await db.register_user(456, "friend", "Friend", ref["token"])
        await db.purchase_tariff(456, "START")
        await db.create_promo("TESTREF", "STANDARD", 3, 1)
        await db.redeem_promo(456, "TESTREF")
        await db.admin_credit_test_balance(123, 456, 30000, "123:99")
        await db.purchase_tariff(456, "STANDARD")
        result = await db.get_referral_summary(123)
        self.assertEqual(result["invited"], 1)
        self.assertEqual(result["rewarded"], 0)
        self.assertEqual(result["reward_days"], 0)

    async def test_referral_screen_shares_opaque_link(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        with patch.object(bot.bot, "me", AsyncMock(return_value=SimpleNamespace(username="TestNordKeyBot"))):
            text, keyboard = await bot.referral_screen(123)
            token = (await db.get_referral_summary(123))["token"]
            self.assertIn("https://t.me/TestNordKeyBot?start=ref_" + token, text)
            self.assertIn("Новые бонусы пока отключены", text)
            self.assertIn("https://t.me/share/url?", keyboard.inline_keyboard[0][0].url)

    async def test_profile_layout_escapes_name_and_shows_expiry(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        await db.register_user(123, "testname", "<Nord>")
        await db.purchase_tariff(123, "STANDARD")
        text = await bot.get_profile_text(123)
        self.assertIn("&lt;Nord&gt;", text)
        self.assertIn("@testname", text)
        self.assertIn("💳 <b>Внутренний баланс</b>", text)
        self.assertIn("STANDARD", text)
        self.assertIn("16.01.2027", text)
        self.assertIn("<code>123</code>", text)
        self.assertIn("🎁 Пригласить друга", bot.balance_keyboard().inline_keyboard[1][0].text)

    async def test_referral_notice_registration_dedupe_and_future_reward(self):
        from services.notices import send_referral_notices
        ref = (await db.get_referral_summary(123))["token"]
        await db.register_user(456, "friend", "Friend", ref)
        await db.register_user(456, "friend", "Friend", ref)
        await db.init_db()
        sender = SimpleNamespace(send_message=AsyncMock())
        self.assertEqual(await send_referral_notices(sender, pause=0), 1)
        self.assertEqual(sender.send_message.await_args.args[0], 123)
        self.assertIn("зарегистрировался", sender.send_message.await_args.args[1])
        self.assertNotIn("friend", sender.send_message.await_args.args[1])
        self.assertEqual(await send_referral_notices(sender, pause=0), 0)
        # Имитация будущего подтверждения реальной покупки, не начисление в live.
        now = db.get_current_time()
        async with db.db_connection() as conn:
            await conn.execute("UPDATE referral_invites SET qualified_at=?,awarded_at=?,reward_days=3 WHERE invited_id=456", (now, now))
            await conn.commit()
        self.assertEqual(await send_referral_notices(sender, pause=0), 1)
        self.assertIn("Бонус начислен", sender.send_message.await_args.args[1])
        self.assertIn("+3", sender.send_message.await_args.args[1])
        self.assertEqual(await send_referral_notices(sender, pause=0), 0)
        async with db.db_connection() as conn:
            await conn.execute("UPDATE referral_invites SET reward_days=3 WHERE invited_id=456")
            await conn.commit()
        self.assertEqual(await send_referral_notices(sender, pause=0), 0)

    async def test_referral_notice_retry_and_no_backfill(self):
        from services.notices import send_referral_notices
        ref = (await db.get_referral_summary(123))["token"]
        async with db.db_connection() as conn:
            await conn.execute("DROP TRIGGER notify_referral_registration")
            await conn.commit()
        await db.register_user(456, None, "Old", ref)
        await db.init_db()
        self.assertEqual(await db.get_pending_referral_notices(), [])
        await db.register_user(789, None, "New", ref)
        sender = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("test")))
        self.assertEqual(await send_referral_notices(sender, pause=0), 0)
        self.assertEqual(await db.get_pending_referral_notices(), [])
        self.now += timedelta(seconds=60)
        sender.send_message.side_effect = None
        self.assertEqual(await send_referral_notices(sender, pause=0), 1)


if __name__ == "__main__":
    unittest.main()
