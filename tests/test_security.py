"""Owner authorization, audit atomicity/redaction, isolated SQLite restore."""
import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db
from services import finance, operations, security


class SecurityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,key,getattr(db,key))
        db.DATA_DIR=Path(temp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        await db.init_db()
        await db.register_user(123,None,"Test")

    async def test_audit_success_only_atomic_and_no_sensitive_data(self):
        amounts=await asyncio.gather(*(db.admin_credit_test_balance(1,123,100000,"dup") for _ in range(3)))
        self.assertEqual(sum(amounts),1)
        await db.purchase_tariff(123,"STANDARD")
        await operations.debit_test_balance(1,123,10000,"debit")
        await operations.change_access(1,123,1,"extend")
        await db.set_maintenance(1,True)
        await db.set_maintenance(1,True)
        await db.set_maintenance(1,False)
        await db.create_promo("SECRET_CODE","PREMIUM",5,2,owner_id=1)
        await db.disable_promo("SECRET_CODE",owner_id=1)
        await db.disable_promo("SECRET_CODE",owner_id=1)
        bid,_=await operations.draft_broadcast(1,"ALL","secret broadcast")
        self.assertTrue(await operations.confirm_broadcast(1,bid))
        self.assertFalse(await operations.confirm_broadcast(1,bid))
        entry=await finance.add_entry(1,"expense",1000,"secret financial note","expense")
        await finance.add_entry(1,"expense",1000,"secret financial note","expense")
        await finance.void_entry(1,entry)
        await finance.void_entry(1,entry)
        rows,total,_,_=await security.audit_page()
        self.assertEqual(total,11)
        raw=str(rows)
        for secret in ("SECRET_CODE","secret broadcast","secret financial note"):
            self.assertNotIn(secret,raw)
        before=await db.get_balance(123)
        with patch.object(db,"write_admin_audit",AsyncMock(side_effect=RuntimeError("fail"))):
            with self.assertRaises(RuntimeError):
                await db.admin_credit_test_balance(1,123,100,"failed")
        self.assertEqual(before,await db.get_balance(123))
        self.assertEqual((await security.audit_page())[1],total)
        await db.init_db()
        self.assertEqual((await security.audit_page())[1],total)

    async def test_restore_separate_database_no_change_and_corruption(self):
        await db.admin_credit_test_balance(1,123,50000,"credit")
        await db.purchase_tariff(123,"STANDARD")
        path=await operations.make_backup()
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertEqual(db.DB_PATH.stat().st_mode & 0o777,0o600)
        await db.admin_credit_test_balance(1,123,100,"newer")
        before=db.DB_PATH.read_bytes()
        original=path.read_bytes()
        result=await operations.check_latest_backup()
        self.assertEqual(result["counts"]["users"],1)
        self.assertEqual(result["counts"]["transactions"],2)
        self.assertEqual(result["missing"],[])
        self.assertEqual(db.DB_PATH.read_bytes(),before)
        self.assertEqual(path.read_bytes(),original)
        self.assertFalse(list(path.parent.glob(".restore-check-*")))
        path.write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            await operations.check_latest_backup()
        self.assertEqual(db.DB_PATH.read_bytes(),before)
        self.assertFalse(list(path.parent.glob(".restore-check-*")))

    async def test_old_schema_restore_and_empty_folder(self):
        with self.assertRaises(FileNotFoundError):
            await operations.check_latest_backup()
        path=await operations.make_backup()
        with sqlite3.connect(path) as old:
            old.execute("DROP TABLE admin_audit")
        result=await operations.check_latest_backup()
        self.assertEqual(result["missing"],["admin_audit"])
        symlink=path.parent/"nordkey-99999999T999999999999Z.sqlite3"
        symlink.symlink_to(path)
        self.assertEqual(security.backup_files(path.parent),[path])

    async def test_owner_only_and_identity_match(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"123"}):
            import bot
            def msg(uid,chat_id,text,chat_type="private"):
                return SimpleNamespace(from_user=SimpleNamespace(id=uid),
                    chat=SimpleNamespace(type=chat_type,id=chat_id),text=text,answer=AsyncMock())
            outsider=msg(456,456,"/admin_restore_check CONFIRM")
            forged=msg(123,456,"/admin_restore_check CONFIRM")
            group=msg(123,-42,"/admin_restore_check CONFIRM","group")
            for event in (outsider,forged,group):
                with patch.object(operations,"check_latest_backup",AsyncMock()) as verify:
                    await bot.admin_restore_check_handler(event)
                    verify.assert_not_awaited()
            self.assertFalse(security.private_actor(forged))
            self.assertFalse(security.private_actor(group))
            self.assertFalse(security.private_actor(SimpleNamespace(from_user=outsider.from_user,message=None)))
            await operations.make_backup()
            owner=msg(123,123,"/admin_restore_check CONFIRM")
            await bot.admin_restore_check_handler(owner)
            self.assertIn("успешно восстановлена",owner.answer.call_args.args[0])
            self.assertEqual((await security.last_restore_check())[0],"restore_check_ok")
            screen,kb=await bot.security_screen()
            self.assertIn("пройдена",screen)
            audit,_=await bot.audit_screen()
            self.assertIn("Проверка восстановления пройдена",audit)
            with patch.dict(os.environ,{"ADMIN_TELEGRAM_ID":"9"*10000}):
                self.assertFalse(bot.is_owner(123))
            with patch.dict(os.environ,{"ADMIN_TELEGRAM_ID":"0"}):
                self.assertFalse(bot.is_owner(123))

    async def test_dispatcher_rejects_mismatched_sender_and_private_owner_works(self):
        from aiogram.types import Update
        from aiogram.methods import SendMessage
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"123"}):
            import bot
            def update(chat_id,uid,chat_type="private",update_id=555):
                return Update.model_validate({"update_id":update_id,"message":{
                    "message_id":1,"date":1760000000,"chat":{"id":chat_id,"type":chat_type},
                    "from":{"id":uid,"is_bot":False,"first_name":"test"},"text":"/admin_security"}})
            with patch.object(bot.bot.session,"make_request",AsyncMock(return_value=True)) as sent:
                await bot.dp.feed_update(bot.bot,update(456,123))
                await bot.dp.feed_update(bot.bot,update(-42,123,"group",556))
                sent.assert_not_awaited()
                await bot.dp.feed_update(bot.bot,update(123,123,update_id=557))
                sent.assert_awaited_once()
                self.assertIsInstance(sent.call_args.args[1],SendMessage)
