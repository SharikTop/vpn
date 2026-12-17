"""Finance analytics: wallets are not cash, audit, periods and permissions."""
import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db
from services import finance, operations


class FinanceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR","DB_PATH","get_current_time"):
            self.addCleanup(setattr,db,key,getattr(db,key))
        db.DATA_DIR = Path(temp.name)
        db.DB_PATH = db.DATA_DIR/"test.db"
        self.now = datetime(2026,12,17,tzinfo=timezone.utc)
        db.get_current_time = lambda:self.now.isoformat(timespec="seconds")
        await db.init_db()
        for uid in (123,456):
            await db.register_user(uid,None,"Test")

    async def test_empty_finances_and_wallet_sources_not_cash(self):
        empty=await finance.summary()
        self.assertEqual(empty["cash"],{})
        self.assertEqual(empty["balance"],0)
        await db.admin_credit_test_balance(1,123,100000,"test")
        await db.purchase_tariff(123,"STANDARD")
        await db.purchase_tariff(123,"STANDARD")
        await operations.debit_test_balance(1,123,10000,"debit")
        deposit=await db.create_deposit(456,25000)
        await db.confirm_deposit(deposit,"fake-provider")
        await db.create_deposit(456,5000)
        await db.purchase_tariff(456,"START")
        data=await finance.summary()
        self.assertEqual(data["cash"],{})
        self.assertEqual(data["wallet"]["purchase"],{"count":2,"sum":60000})
        self.assertEqual(data["wallet"]["test_credit"]["sum"],100000)
        self.assertEqual(data["wallet"]["test_debit"]["sum"],10000)
        self.assertEqual(data["paid_deposits"],(1,25000))
        self.assertEqual(data["pending"],(1,5000))
        self.assertEqual(data["buyers"],1)
        self.assertEqual(data["active"],{"STANDARD":1,"START":1})
        self.assertEqual(data["balance"],55000)

    async def test_cash_periods_and_idempotent_void(self):
        old=await finance.add_entry(1,"expense",10000,"Old VPS","old")
        self.now+=timedelta(days=31)
        mid=await finance.add_entry(1,"expense",20001,"VPS <server>","mid")
        self.now+=timedelta(days=8)
        entry_ids=await asyncio.gather(*(finance.add_entry(1,"income",50099,"Receipt","same") for _ in range(4)))
        self.assertEqual(len(set(entry_ids)),1)
        with self.assertRaises(ValueError):
            await finance.add_entry(1,"income",50100,"Receipt","same")
        self.assertEqual((await finance.summary("7"))["cash"],{"income":{"count":1,"sum":50099}})
        self.assertEqual((await finance.summary("30"))["cash"]["expense"]["sum"],20001)
        self.assertEqual((await finance.summary("all"))["cash"]["expense"]["sum"],30001)
        self.assertTrue(await finance.void_entry(1,mid))
        self.assertFalse(await finance.void_entry(1,mid))
        with self.assertRaises(ValueError):
            await finance.void_entry(1,999)
        await db.init_db()
        self.assertEqual((await finance.summary("all"))["cash"]["expense"]["sum"],10000)
        rows,total=await finance.recent_entries()
        self.assertEqual(total,3)
        self.assertTrue(next(row for row in rows if row[0]==mid)[5])
        self.assertEqual(await db.get_balance(123),0)

    async def test_page_and_validation(self):
        for i in range(finance.PAGE_SIZE+2):
            await finance.add_entry(1,"expense",1,"Cost",str(i))
        first,total=await finance.recent_entries(1)
        second,_=await finance.recent_entries(2)
        self.assertEqual(total,finance.PAGE_SIZE+2)
        self.assertEqual(len(first),finance.PAGE_SIZE)
        self.assertEqual(len(second),2)
        self.assertGreater(first[-1][0],second[0][0])
        for bad in ("0","-1","1.001","1e3","١٢","1000000.01","NaN",""):
            with self.assertRaises(ValueError):
                finance.parse_amount(bad)
        self.assertEqual(finance.parse_amount("300,50"),30050)
        self.assertEqual(finance.parse_amount("0.01"),1)
        for kind,amount,note in (("bad",1,"x"),("expense",0,"x"),("expense",1,""),("income",1,"a"*161)):
            with self.assertRaises(ValueError):
                await finance.add_entry(1,kind,amount,note,"bad")
        with self.assertRaises(ValueError):
            await finance.summary("bad")

    async def test_admin_commands_and_display(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"123"}):
            import bot
            def msg(uid,text,mid=1):
                return SimpleNamespace(from_user=SimpleNamespace(id=uid),
                    chat=SimpleNamespace(type="private",id=uid),text=text,message_id=mid,answer=AsyncMock())
            outsider=msg(456,"/admin_expense 300 VPS CONFIRM")
            await bot.admin_finance_entry_handler(outsider)
            self.assertEqual((await finance.summary())["cash"],{})
            await bot.admin_finance_handler(outsider)
            self.assertEqual(outsider.answer.call_args.args[0],"Команда недоступна.")
            await bot.admin_finance_entry_handler(msg(123,"/admin_expense 300 VPS"))
            self.assertEqual((await finance.summary())["cash"],{})
            owner=msg(123,"/admin_expense 300,50 VPS <test> CONFIRM")
            await bot.admin_finance_entry_handler(owner)
            await bot.admin_finance_entry_handler(owner)
            self.assertEqual((await finance.summary())["cash"]["expense"],{"count":1,"sum":30050})
            screen,kb=await bot.finance_screen()
            self.assertIn("−300,50 ₽",screen)
            self.assertIn("не выручка",screen)
            self.assertIn("owner:finance:7",[btn.callback_data for row in kb.inline_keyboard for btn in row])
            text,_=await bot.ledger_screen(1)
            self.assertIn("VPS &lt;test&gt;",text)
            await bot.admin_finance_void_handler(msg(456,"/admin_finance_void 1 CONFIRM"))
            self.assertIn("expense",(await finance.summary())["cash"])
            await bot.admin_finance_void_handler(msg(123,"/admin_finance_void 1 CONFIRM"))
            self.assertEqual((await finance.summary())["cash"],{})
            cb=SimpleNamespace(data="owner:finance",from_user=SimpleNamespace(id=456),
                               message=SimpleNamespace(chat=SimpleNamespace(type="private",id=456),answer=AsyncMock()),
                               answer=AsyncMock())
            await bot.owner_menu_handler(cb)
            cb.message.answer.assert_not_awaited()
            cb.from_user.id=123
            cb.message.chat.id=123
            await bot.owner_menu_handler(cb)
            cb.message.answer.assert_awaited_once()
