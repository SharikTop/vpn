"""Regression tests for multi-panel routing; no real Telegram or VPN."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db
from services import servers as reg
from services.vpn import VPNService
from services.xui import XUIClient, XUIConfig, XUIConfigError, XUIError
from test_xui import MockPanel


class MetricsPanel(MockPanel):
    async def route(self, request):
        if request.path.endswith("/panel/api/server/status"):
            return self.ok({"cpu": 22.5, "mem":{"current":1,"total":4},"xray":{"state":"running"}})
        return await super().route(request)


class MultiServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR", "DB_PATH"):
            self.addCleanup(setattr, db, key, getattr(db, key))
        db.DATA_DIR = Path(temp.name)
        db.DB_PATH = db.DATA_DIR / "test.db"
        await db.init_db()
        await db.register_user(123, "test", "Test")
        await db.admin_credit_test_balance(1, 123, 300000, "initial")
        self.panels = {}
        self.servers = {}
        for id_, tier in (("primary","basic"), ("de","standard"), ("fi","premium")):
            panel = MetricsPanel(True)
            self.panels[id_] = panel
            url = await panel.start()
            self.addAsyncCleanup(panel.close)
            config = XUIConfig(url, f"{id_}.example.com", {"START":1,"STANDARD":2,"PREMIUM":3}, "modern", token="dummy-token")
            self.servers[id_] = reg.Server(id_, id_, tier, XUIClient(config))
        self.service = VPNService(self.servers["primary"].client, self.servers)
        self.addAsyncCleanup(self.service.close)
        await self.service.initialize()

    async def enable(self, id_):
        await self.service.set_server_enabled(id_, True, 1)

    async def purchase(self, tariff="STANDARD"):
        sub = await db.purchase_tariff(123, tariff)
        link = await self.service.sync_user(123)
        return sub, link

    async def test_switch_same_inbound_ids_and_reuse_uuid(self):
        await self.enable("de")
        sub, old = await self.purchase()
        before_balance = await db.get_balance(123)
        link = await self.service.select_server(123, "de")
        self.assertIn("@de.example.com",link)
        self.assertNotEqual(link, old)
        rows = await db.get_vpn_clients(123)
        self.assertEqual(len(rows),2)
        self.assertEqual({r["inbound_id"] for r in rows},{2})
        self.assertEqual(sum(r["enabled"] for r in rows),1)
        self.assertEqual(next(r for r in rows if r["enabled"])["server_id"],"de")
        self.assertFalse(next(iter(self.panels["primary"].clients.values()))[1]["enable"])
        self.assertEqual(await self.service.pending_users(),[])
        self.assertEqual(await self.service.select_server(123,"primary"),old)
        self.assertEqual(self.panels["primary"].add_count,1)
        self.assertEqual(await db.get_balance(123),before_balance)
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],sub["expires_at"])

    async def test_access_denial_and_start_no_reset(self):
        await self.enable("de")
        await self.enable("fi")
        await self.purchase("START")
        for id_ in ("de", "fi"):
            with self.assertRaises(XUIError):
                await self.service.select_server(123,id_)
        self.assertEqual(await reg.preference(123),"primary")
        self.assertEqual(len(await db.get_vpn_clients(123)),1)
        await db.purchase_tariff(123,"STANDARD")
        await self.service.sync_user(123)
        with self.assertRaises(XUIError):
            await self.service.select_server(123,"fi")
        await self.service.select_server(123,"de")
        self.assertEqual(self.panels["de"].add_count,1)
        self.assertEqual(self.panels["fi"].add_count,0)

    async def test_disable_failure_blocks_new_panel_and_retries(self):
        await self.enable("de")
        await self.purchase()
        self.panels["primary"].fail_disable = True
        with self.assertRaises(XUIError):
            await self.service.select_server(123,"de")
        self.assertEqual(self.panels["de"].add_count,0)
        self.assertEqual(await self.service.pending_users(),[123])
        self.panels["primary"].fail_disable = False
        result = await self.service.sync_user(123)
        self.assertIn("@de.example.com",result)
        self.assertEqual(await self.service.pending_users(),[])

    async def test_timeout_after_add_idempotent(self):
        await self.enable("de")
        await self.purchase()
        self.panels["de"].fail_add_after_commit = True
        with self.assertRaises(XUIError):
            await self.service.select_server(123,"de")
        self.assertEqual(await self.service.pending_users(),[123])
        self.assertIn("@de.example.com",await self.service.sync_user(123))
        self.assertEqual(self.panels["de"].add_count,1)

    async def test_off_fallback_and_revoke(self):
        await self.enable("de")
        await self.purchase()
        await self.service.select_server(123,"de")
        await self.service.set_server_enabled("de",False,1)
        self.assertEqual(await reg.preference(123),"primary")
        with self.assertRaises(XUIError):
            await self.service.select_server(123,"de")
        self.assertEqual(await self.service.pending_users(),[123])
        self.assertIn("@primary.example.com",await self.service.sync_user(123))
        self.assertFalse(next(iter(self.panels["de"].clients.values()))[1]["enable"])
        from services.operations import change_access
        await change_access(1,123,0,"revoke")
        self.assertEqual(await self.service.pending_users(),[123])
        self.assertIsNone(await self.service.sync_user(123))
        self.assertFalse(any(r["enabled"] for r in await db.get_vpn_clients(123)))

    async def test_bad_preflight_keeps_old_key(self):
        await self.enable("de")
        await self.purchase()
        with patch.object(self.servers["de"].client,"inbound",AsyncMock(side_effect=XUIError("Unavailable"))):
            with self.assertRaises(XUIError):
                await self.service.select_server(123,"de")
        self.assertEqual(await reg.preference(123),"primary")
        self.assertTrue(next(iter(self.panels["primary"].clients.values()))[1]["enable"])

    async def test_premium_concurrent_switch_and_restart(self):
        await self.enable("de")
        await self.enable("fi")
        await self.purchase("PREMIUM")
        await asyncio.gather(self.service.select_server(123,"de"), self.service.select_server(123,"fi"))
        self.assertEqual(sum(r["enabled"] for r in await db.get_vpn_clients(123)),1)
        await db.init_db()
        await self.service.initialize()
        self.assertEqual(await reg.preference(123),"fi")
        self.assertIn("fi",await reg.enabled_servers())
        row = await self.service.current_identity(123, await db.get_active_subscription(123))
        self.assertEqual(row["server_id"],"fi")
        self.assertEqual(await self.service.traffic(row),3072)
        with self.assertRaises(XUIConfigError):
            await reg.register_servers({"primary":self.servers["primary"]})
        from services.operations import traffic_rows
        self.assertEqual((await traffic_rows())[0]["server_id"],"fi")

    async def test_metrics_and_disabled_default(self):
        self.assertEqual(await reg.enabled_servers(),{"primary"})
        await self.enable("de")
        h = self.service.health["de"]
        self.assertTrue(h.ok)
        self.assertEqual((h.cpu_percent,h.ram_percent,h.xray_state),(22.5,25,"running"))
        self.assertEqual(reg.parse_metrics({"cpu":101,"mem":{"total":0},"xray":{"state":"unknown"}}),(None,None,None))
        self.assertEqual(reg.parse_metrics({"cpu":20,"sampleAgeMillis":999999}),(None,None,None))
        with self.assertRaises(XUIError):
            await self.service.set_server_enabled("primary",False,1)

    async def test_migration_preserves_primary_uuid(self):
        sub, link = await self.purchase()
        original=(await db.get_vpn_clients(123))[0]
        async with db.db_connection() as conn:
            await conn.execute("ALTER TABLE vpn_clients RENAME TO temp_new")
            await conn.execute("""CREATE TABLE vpn_clients (
              telegram_id INTEGER, inbound_id INTEGER, client_id TEXT UNIQUE, email TEXT UNIQUE,
              enabled INTEGER, synced_expires_at TEXT, synced_tariff_code TEXT,
              traffic_used_bytes INTEGER, updated_at TEXT, PRIMARY KEY(telegram_id,inbound_id))""")
            await conn.execute("""INSERT INTO vpn_clients SELECT telegram_id,inbound_id,client_id,email,enabled,
                synced_expires_at,synced_tariff_code,traffic_used_bytes,updated_at FROM temp_new""")
            await conn.execute("DROP TABLE temp_new")
            await conn.commit()
        await db.init_db()
        await db.init_db()
        self.assertEqual((await db.get_vpn_clients(123))[0],original)
        self.assertEqual(await self.service.sync_user(123),link)
        self.assertEqual(self.panels["primary"].add_count,1)
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],sub["expires_at"])

    async def test_owner_only_and_forged_callback(self):
        await self.purchase("START")
        await self.enable("de")
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"999"}):
            import bot
            with patch.object(bot,"vpn_service",self.service):
                msg=SimpleNamespace(from_user=SimpleNamespace(id=123),chat=SimpleNamespace(type="private",id=123),
                                    text="/admin_server de OFF CONFIRM",answer=AsyncMock())
                await bot.admin_server_handler(msg)
                self.assertIn("de",await reg.enabled_servers())
                cb=SimpleNamespace(from_user=SimpleNamespace(id=123),message=SimpleNamespace(
                    chat=SimpleNamespace(type="private",id=123),edit_text=AsyncMock()),
                    data="server:confirm:de",answer=AsyncMock())
                await bot.server_confirm_handler(cb)
                self.assertNotIn("vless://",cb.message.edit_text.await_args.args[0])
                self.assertEqual(await reg.preference(123),"primary")
                await bot.server_list_handler(cb)
                self.assertIn("START",cb.message.edit_text.await_args.args[0])

    async def test_readonly_manual_check_disabled_panel(self):
        await self.purchase()
        before=await db.get_vpn_clients(123)
        before_balance=await db.get_balance(123)
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"123"}):
            import bot
            with patch.object(bot,"vpn_service",self.service):
                msg=SimpleNamespace(from_user=SimpleNamespace(id=123),chat=SimpleNamespace(type="private",id=123),
                                    text="/admin_server_check de",answer=AsyncMock())
                await bot.admin_server_check_handler(msg)
                self.assertIn("пройдена",msg.answer.call_args.args[0])
                self.assertIn("отключён",msg.answer.call_args.args[0])
                text,_=await bot.preflight_screen()
                self.assertIn("de: панель отвечает",text)
        self.assertEqual(await reg.enabled_servers(),{"primary"})
        self.assertEqual(self.panels["de"].add_count,0)
        self.assertEqual(await db.get_vpn_clients(123),before)
        self.assertEqual(await db.get_balance(123),before_balance)

    async def test_failed_resync_does_not_leave_stale_success_marker(self):
        await self.purchase()
        self.assertEqual(await self.service.pending_users(),[])
        with patch.object(self.servers["primary"].client,"upsert",AsyncMock(side_effect=XUIError("temporary failure"))):
            with self.assertRaises(XUIError):
                await self.service.sync_user(123)
        self.assertEqual(await self.service.pending_users(),[123])
        self.assertTrue(next(iter(self.panels["primary"].clients.values()))[1]["enable"])
        await self.service.sync_user(123)
        self.assertEqual(await self.service.pending_users(),[])
        self.assertEqual(self.panels["primary"].add_count,1)

    async def test_parallel_12_user_switch_mock_panels(self):
        await self.enable("de")
        users=list(range(1000,1012))
        for uid in users:
            await db.register_user(uid,None,"Synthetic")
            await db.admin_credit_test_balance(1,uid,100000,f"switch-{uid}")
            await db.purchase_tariff(uid,"STANDARD")
        semaphore=asyncio.Semaphore(6)
        async def provision_and_switch(uid):
            async with semaphore:
                await self.service.sync_user(uid)
                link=await self.service.select_server(uid,"de")
                self.assertIn("@de.example.com",link)
        await asyncio.gather(*(provision_and_switch(uid) for uid in users))
        for uid in users:
            enabled=[r for r in await db.get_vpn_clients(uid) if r["enabled"]]
            self.assertEqual([r["server_id"] for r in enabled],["de"])
            self.assertEqual(await db.get_balance(uid),70000)
        self.assertEqual(self.panels["primary"].add_count,12)
        self.assertEqual(self.panels["de"].add_count,12)
        self.assertFalse(any(client[1]["enable"] for client in self.panels["primary"].clients.values()))
        self.assertEqual(await self.service.pending_users(),[])

    async def test_config_compatibility_and_distinct_panels(self):
        primary = self.servers["primary"].client.config
        with patch.dict(os.environ, {"XUI_EXTRA_SERVERS":"","XUI_PRIMARY_LABEL":"NL"}):
            result = reg.read_servers(primary)
            self.assertEqual(list(result),["primary"])
            self.assertEqual(result["primary"].label,"NL")
        env = {
            "XUI_EXTRA_SERVERS":"de",
            "XUI_DE_LABEL":"Germany",
            "XUI_DE_TIER":"standard",
            "XUI_DE_PANEL_URL":self.servers["de"].client.config.panel_url,
            "XUI_DE_PUBLIC_HOST":"de.example.com",
            "XUI_DE_API_MODE":"modern",
            "XUI_DE_API_TOKEN":"dummy-token",
            "XUI_DE_INBOUND_START":"1",
            "XUI_DE_INBOUND_STANDARD":"2",
            "XUI_DE_INBOUND_PREMIUM":"3",
        }
        with patch.dict(os.environ,env):
            result = reg.read_servers(primary)
            self.assertEqual(set(result),{"primary","de"})
            self.assertTrue(result["de"].permits("STANDARD"))
            self.assertFalse(result["de"].permits("START"))
            with patch.dict(os.environ,{"XUI_DE_PANEL_URL":primary.panel_url}):
                with self.assertRaises(XUIConfigError):
                    reg.read_servers(primary)

    async def test_rebind_panel_id_is_rejected(self):
        replaced = dict(self.servers)
        replaced["de"] = reg.Server("de","de","standard",self.servers["fi"].client)
        with self.assertRaises(XUIConfigError):
            await reg.register_servers(replaced)
        self.assertEqual(await reg.enabled_servers(),{"primary"})
