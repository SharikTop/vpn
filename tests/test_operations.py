import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db
from services import operations as ops


class OperationsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR","DB_PATH","get_current_time"):
            self.addCleanup(setattr,db,key,getattr(db,key))
        db.DATA_DIR = Path(temp.name)
        db.DB_PATH = db.DATA_DIR / "test.db"
        self.now = datetime(2026,12,17,tzinfo=timezone.utc)
        db.get_current_time = lambda: self.now.isoformat(timespec="seconds")
        await db.init_db()
        await db.register_user(123,"alpha","<Alpha>")
        await db.register_user(456,"beta","Beta")
        await db.register_user(789,"literal_name","Name")
        await db.admin_credit_test_balance(1,123,100000,"initial")

    async def test_access_extension_revoke_and_no_start_extension(self):
        await db.purchase_tariff(456,"START")
        with self.assertRaises(ValueError):
            await ops.change_access(1,456,7,"start")
        await db.purchase_tariff(123,"STANDARD")
        previous = await db.get_active_subscription(123)
        balance = await db.get_balance(123)
        expiry = await ops.change_access(1,123,7,"extend")
        self.assertEqual(expiry,db.get_datetime_after_days(7,previous["expires_at"]))
        self.assertIsNone(await ops.change_access(1,123,7,"extend"))
        self.assertEqual(balance,await db.get_balance(123))
        self.now += timedelta(days=31)
        self.assertIsNotNone((await db.get_active_subscription(123))["period_id"])
        await ops.change_access(1,123,0,"revoke")
        self.assertIsNone(await db.get_active_subscription(123))
        self.assertEqual(balance,await db.get_balance(123))

    async def test_debit_cannot_overdraw_and_dedup(self):
        self.assertTrue(await ops.debit_test_balance(1,123,10000,"debit"))
        self.assertFalse(await ops.debit_test_balance(1,123,10000,"debit"))
        self.assertEqual(await db.get_balance(123),90000)
        with self.assertRaises(ValueError):
            await ops.debit_test_balance(1,123,100000,"overdraw")
        self.assertEqual(await db.get_balance(123),90000)

    async def test_search_literal_wildcards(self):
        self.assertEqual([x["telegram_id"] for x in await ops.search_users("@alpha")],[123])
        self.assertEqual([x["telegram_id"] for x in await ops.search_users("_")],[789])
        self.assertEqual(await ops.search_users("%"),[])

    async def test_broadcast_confirmation_targeting_and_restart(self):
        await db.purchase_tariff(456,"START")
        bid,count = await ops.draft_broadcast(1,"START","<hello>")
        self.assertEqual(count,1)
        sender = SimpleNamespace(send_message=AsyncMock())
        await ops.broadcast_batch(sender,pause=0)
        sender.send_message.assert_not_awaited()
        self.assertFalse(await ops.confirm_broadcast(2,bid))
        self.assertTrue(await ops.confirm_broadcast(1,bid))
        self.assertFalse(await ops.confirm_broadcast(1,bid))
        await ops.broadcast_batch(sender,pause=0)
        sender.send_message.assert_awaited_once_with(456,"<hello>",parse_mode=None)
        await db.init_db()
        await ops.broadcast_batch(sender,pause=0)
        self.assertEqual(sender.send_message.await_count,1)
        self.assertEqual(await ops.broadcast_status(1,bid),("done",{"sent":1}))
        self.assertIsNone(await ops.broadcast_status(2,bid))
        stale,_ = await ops.draft_broadcast(1,"ALL","Later")
        self.now += timedelta(minutes=16)
        self.assertFalse(await ops.confirm_broadcast(1,stale))

    async def test_traffic_snapshot_and_thresholds(self):
        await db.purchase_tariff(456,"START")
        sub = await db.get_active_subscription(456)
        ident = await db.get_or_create_vpn_client(456,1)
        await db.save_vpn_client_sync(456,1,True,sub["expires_at"],"START")
        row, = await ops.traffic_rows()
        await ops.save_snapshot(ident["client_id"],123)
        await ops.save_snapshot(ident["client_id"],None)
        self.assertEqual((await ops.snapshot(ident["client_id"]))["used"],123)
        sender = SimpleNamespace(send_message=AsyncMock())
        limit = sub["traffic_limit_bytes"]
        for used in (limit//2,limit*8//10,limit*9//10,limit,limit):
            await ops.traffic_alert(sender,row,used)
        self.assertEqual(sender.send_message.await_count,2)
        await ops.change_access(1,456,0,"revoke")
        self.assertEqual(await ops.traffic_rows(),[])

    async def test_backup_integrity_retention_and_permissions(self):
        for _ in range(8):
            path = await ops.make_backup()
        self.assertEqual(len(list(path.parent.glob("*.sqlite3"))),7)
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        with sqlite3.connect(path) as conn:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0],"ok")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],3)

    async def test_new_admin_commands_and_callbacks_reject_nonowner(self):
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"1"}):
            import bot
            msg = SimpleNamespace(text="/admin_revoke 123 CONFIRM",from_user=SimpleNamespace(id=2),
                chat=SimpleNamespace(type="private",id=2),answer=AsyncMock())
            for fn in (bot.admin_access_handler,bot.admin_debit_handler,bot.admin_broadcast_handler,
                       bot.admin_broadcast_send_handler,bot.admin_backup_handler,bot.admin_find_handler):
                await fn(msg)
                self.assertEqual(msg.answer.await_args.args[0],"Команда недоступна.")
            cb=SimpleNamespace(from_user=msg.from_user,data="owner:users",message=msg,answer=AsyncMock())
            msg.answer.reset_mock()
            await bot.owner_menu_handler(cb)
            msg.answer.assert_not_awaited()
